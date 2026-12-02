"""Todo Kanban board API backed by transactional SQLite persistence."""
import copy
import hashlib
import json
import logging
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterable
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from .attachments import secret_text
from .state_db import (
    DEFAULT_DB_PATH,
    StateDB,
    default_db,
    is_default_location,
    validate_no_symlink,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/todo", tags=["todo"])

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "todo"
DEFAULT_BOARD_FILE = ROOT / "data" / "todo" / "board.json"
BOARD_FILE = DEFAULT_BOARD_FILE
DEFAULT_GROUP_TASKS_DIR = ROOT / "data" / "group-tasks"
DEFAULT_MUSE_TASKS_DIR = ROOT / "data" / "muse"
GROUP_TASKS_DIR = DEFAULT_GROUP_TASKS_DIR
MUSE_TASKS_DIR = DEFAULT_MUSE_TASKS_DIR
SCHEMA_VERSION = 2
MAX_ACTIVE_TASKS = 2000
VALID_EXTERNAL_PLATFORMS = {"workbench", "group", "feishu", "fleet", "muse"}
ACTIVE_SOURCE_LANES = {"todo", "doing"}
BoardStatus = Literal["todo", "doing", "blocked", "review", "done"]

_lock = threading.RLock()
# Retained only as a module attribute for legacy test compatibility (patch/reset).
_cache: dict | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db() -> StateDB:
    if is_default_location(BOARD_FILE, DEFAULT_BOARD_FILE):
        return default_db()
    try:
        validate_no_symlink(BOARD_FILE)
        return StateDB(BOARD_FILE.with_suffix(".sqlite3"), enforce_cross_store_fks=False)
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"看板数据文件损坏，请检查 {BOARD_FILE}。原始错误：{exc}",
        ) from exc


def _migrate_v1_to_v2(data: dict) -> dict:
    """Migrate schema v1 board data to v2 by adding external_source=None to existing tasks."""
    if data.get("schema_version", 1) < 2:
        for task in data.get("tasks", []):
            if "external_source" not in task:
                task["external_source"] = None
        data["schema_version"] = SCHEMA_VERSION
    return data


def _normalize_task(raw: dict) -> dict:
    task = copy.deepcopy(raw)
    if "external_source" not in task:
        task["external_source"] = None
    synced = bool(task.get("external_source"))
    task.setdefault("status_mode", "source" if synced else "manual")
    if synced:
        task.setdefault("source_status", task.get("status"))
        task.setdefault(
            "source_active",
            not task.get("archived") and task["source_status"] in ACTIVE_SOURCE_LANES,
        )
    task.setdefault("room_id", None)
    return task


def _read_legacy_board_file() -> dict | None:
    if BOARD_FILE.is_symlink():
        raise HTTPException(
            status_code=500,
            detail=f"看板数据文件损坏，请检查 {BOARD_FILE}。",
        )
    if not BOARD_FILE.exists():
        return None
    try:
        raw = BOARD_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"看板数据文件损坏，请检查 {BOARD_FILE}。原始错误：{exc}",
        ) from exc
    if not isinstance(data, dict) or "tasks" not in data or not isinstance(data["tasks"], list):
        raise HTTPException(status_code=500, detail="看板数据格式无效，缺少 tasks 字段")
    data = _migrate_v1_to_v2(data)
    data["tasks"] = [_normalize_task(task) for task in data["tasks"]]
    return data


def _ensure_migrated(db: StateDB, *, write: bool) -> dict | None:
    """Import legacy board.json non-destructively on first access before migration.

    When reading the production default location before Phase 2 migration creates
    data/modeldesk.sqlite3, returns the parsed legacy board without mutating data/.
    """
    if db.exists():
        return None
    legacy = _read_legacy_board_file()
    if legacy is None:
        return None
    if is_default_location(BOARD_FILE, DEFAULT_BOARD_FILE) and not write:
        return legacy
    try:
        with db.connect(write=True) as conn:
            task_ids = set()
            for task in legacy["tasks"]:
                task_ids.add(task["id"])
                db.upsert_todo_task(task, conn=conn)
            for task_id, record in sorted((legacy.get("manual_creations") or {}).items()):
                if task_id in task_ids and isinstance(record, dict):
                    db.upsert_todo_meta("manual_creation", task_id, record, _now_iso(), conn=conn)
            for task_id, event in sorted((legacy.get("manual_status_events") or {}).items()):
                if task_id in task_ids and isinstance(event, dict):
                    ts = str(event.get("changed_at") or _now_iso())
                    db.upsert_todo_meta("manual_status_event", task_id, event, ts, conn=conn)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"看板数据写入失败：{exc}") from exc
    return None


def _uuid_value(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise ValueError("项目或群聊 ID 格式无效") from exc


def _lane(tasks: list[dict], status: str, excluding: str | None = None) -> list[dict]:
    return sorted(
        (task for task in tasks if task["id"] != excluding and task.get("status") == status and not task.get("archived")),
        key=lambda task: task.get("position") or 0,
    )


def _lane_end(tasks: list[dict], status: str, excluding: str | None = None) -> int:
    lane = _lane(tasks, status, excluding)
    return (lane[-1].get("position") or 0) + 1 if lane else 0


def _apply_board_status(tasks: list[dict], task: dict, status: str) -> None:
    if task.get("status") != status:
        task.update(status=status, position=_lane_end(tasks, status, task["id"]))


# --- Pydantic models ---


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: uuid.UUID | None = None
    title: str
    description: str = ""
    status: BoardStatus = "todo"
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    assignee: str = ""
    due_date: Optional[str] = None
    tags: list[str] = []
    project_id: Optional[str] = None
    room_id: Optional[str] = None
    position: int = 0
    # external_source is intentionally absent: the sync key is written only by
    # todo_sync. Accepting it over HTTP let any caller pre-claim (platform,
    # task_id) and hijack, split or orphan the mirrored card.

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("标题不能为空")
        if len(v) > 200:
            raise ValueError("标题不能超过 200 个字符")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", v):
            raise ValueError("标题包含非法控制字符")
        if secret_text(v):
            raise ValueError("标题包含疑似凭据信息")
        return v

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: str) -> str:
        if len(v) > 4000:
            raise ValueError("描述不能超过 4000 个字符")
        return v

    @field_validator("assignee")
    @classmethod
    def validate_assignee(cls, v: str) -> str:
        if len(v) > 100:
            raise ValueError("负责人名称不能超过 100 个字符")
        return v

    @field_validator("due_date")
    @classmethod
    def validate_due_date(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
            raise ValueError("截止日期格式必须为 YYYY-MM-DD")
        try:
            parts = v.split("-")
            datetime(int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            raise ValueError("截止日期不是有效日期")
        return v

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: list[str]) -> list[str]:
        if len(v) > 20:
            raise ValueError("标签数量不能超过 20 个")
        for tag in v:
            if len(tag) > 100:
                raise ValueError("单个标签不能超过 100 个字符")
        return v

    @field_validator("project_id", "room_id")
    @classmethod
    def validate_project_id(cls, v: Optional[str]) -> Optional[str]:
        return _uuid_value(v)


class TaskUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[BoardStatus] = None
    board_status: Optional[BoardStatus] = None
    status_mode: Optional[Literal["source"]] = None
    follow_source: bool = False
    priority: Optional[Literal["low", "medium", "high", "urgent"]] = None
    assignee: Optional[str] = None
    due_date: Optional[str] = None
    tags: Optional[list[str]] = None
    project_id: Optional[str] = None
    room_id: Optional[str] = None
    position: Optional[int] = None
    archived: Optional[bool] = None
    # See TaskCreate: the sync key must not be rewritable over HTTP, otherwise a
    # PUT can detach a live card and make the next sync create a duplicate.

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("标题不能为空")
        if len(v) > 200:
            raise ValueError("标题不能超过 200 个字符")
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", v):
            raise ValueError("标题包含非法控制字符")
        if secret_text(v):
            raise ValueError("标题包含疑似凭据信息")
        return v

    @field_validator("description")
    @classmethod
    def validate_description(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if len(v) > 4000:
            raise ValueError("描述不能超过 4000 个字符")
        return v

    @field_validator("assignee")
    @classmethod
    def validate_assignee(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if len(v) > 100:
            raise ValueError("负责人名称不能超过 100 个字符")
        return v

    @field_validator("due_date")
    @classmethod
    def validate_due_date(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if v == "":
            return None
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
            raise ValueError("截止日期格式必须为 YYYY-MM-DD")
        try:
            parts = v.split("-")
            datetime(int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            raise ValueError("截止日期不是有效日期")
        return v

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        if len(v) > 20:
            raise ValueError("标签数量不能超过 20 个")
        for tag in v:
            if len(tag) > 100:
                raise ValueError("单个标签不能超过 100 个字符")
        return v

    @field_validator("project_id", "room_id")
    @classmethod
    def validate_project_id(cls, v: Optional[str]) -> Optional[str]:
        return _uuid_value(v)

    @model_validator(mode="after")
    def validate_placement(self):
        if self.board_status is not None and (self.follow_source or self.status_mode == "source"):
            raise ValueError("不能同时更改看板列和恢复跟随来源")
        return self


class ReorderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str]
    status: BoardStatus
    position_start: int = 0


class MoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    status: BoardStatus
    anchor_id: str | None = None
    placement: Literal["before", "after"] = "after"
    from_status: BoardStatus | None = None


# --- Internal upsert / archive for todo_sync (not HTTP) ---


def _external_identity(source: dict | None) -> tuple[str | None, str | None]:
    return (source.get("platform"), source.get("task_id")) if source else (None, None)


def _apply_source_scope(task: dict, project_id: str | None, room_id: str | None) -> None:
    task.update(project_id=project_id, room_id=room_id)


def _mirror_external_task(
    lane_end_fn,
    task: dict | None,
    external_source: dict,
    title: str,
    status: str,
    description: str = "",
    source_label: str = "",
    project_id: str | None = None,
    result_ref: dict | None = None,
    *,
    room_id: str | None = None,
    preserve_board_state: bool = False,
    source_active: bool | None = None,
) -> tuple[dict, bool]:
    from .result_refs import card_result_ref

    platform, task_id = _external_identity(external_source)
    # HTTP callers cannot supply this identity.
    if platform not in VALID_EXTERNAL_PLATFORMS:
        raise ValueError(f"unsupported external platform: {platform}")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("external_source.task_id is required")
    if status not in {"todo", "doing", "blocked", "review", "done"}:
        raise ValueError(f"unsupported board status: {status}")
    previous = copy.deepcopy(task) if task is not None else None
    now = _now_iso()
    if task is None:
        task = {
            "id": str(uuid.uuid4()),
            "status": status,
            "status_mode": "source",
            "priority": "medium",
            "assignee": "",
            "due_date": None,
            "tags": [source_label] if source_label else [],
            "source_label": source_label,
            "position": lane_end_fn(status, None),
            "created_at": now,
            "archived": False,
            "external_source": {"platform": platform, "task_id": task_id},
        }
    task["source_active"] = status in ACTIVE_SOURCE_LANES if source_active is None else source_active
    if task["source_active"]:
        task["archived"] = False
    if not task.get("archived") and task["status_mode"] == "source":
        if task.get("status") != status:
            task.update(status=status, position=lane_end_fn(status, task["id"]))
    task["source_status"] = status
    if previous is None or not preserve_board_state:
        # The board can be seen outside the source app, so screen titles before mirroring.
        safe_title = "（来源标题含疑似凭据，已隐藏）" if secret_text(title) else title[:200]
        task.update(title=safe_title, description=description[:4000])
    if source_label:
        task["source_label"] = source_label
    _apply_source_scope(task, project_id, room_id)
    candidate = task.get("result_ref") if result_ref is None else result_ref
    if candidate is not None:
        task["result_ref"] = card_result_ref(task, candidate)
    changed = task != previous
    if changed:
        task["updated_at"] = now
    return task, changed


def upsert_external_task(
    external_source: dict,
    title: str,
    status: str,
    description: str = "",
    source_label: str = "",
    project_id: Optional[str] = None,
    result_ref: dict | None = None,
    *,
    room_id: str | None = None,
    source_active: bool | None = None,
) -> dict:
    """Mirror source state while preserving any manual board placement."""
    platform, ext_id = _external_identity(external_source)
    if platform not in VALID_EXTERNAL_PLATFORMS:
        raise ValueError(f"unsupported external platform: {platform}")
    if not isinstance(ext_id, str) or not ext_id:
        raise ValueError("external_source.task_id is required")
    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        with db.connect(write=True) as conn:
            matches = db.find_todo_by_external(platform, ext_id, conn=conn)
            task = next((t for t in matches if not t.get("archived")), matches[0] if matches else None)
            if task is None and db.count_active_todo_tasks(conn=conn) >= MAX_ACTIVE_TASKS:
                logger.warning(
                    "todo_board: active task limit reached (%d), skipping sync for %s/%s",
                    MAX_ACTIVE_TASKS, platform, ext_id,
                )
                return {}
            task, changed = _mirror_external_task(
                lambda lane, excluding: db.todo_lane_end(lane, excluding, conn=conn),
                task,
                external_source,
                title,
                status,
                description,
                source_label,
                project_id,
                result_ref,
                room_id=room_id,
                source_active=source_active,
            )
            if changed:
                db.upsert_todo_task(task, conn=conn)
            return task


def backfill_external_tasks(cards: Iterable[dict]) -> int:
    """Recover validated source snapshots, in priority order, using one SQLite transaction."""
    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        with db.connect(write=True) as conn:
            tasks = db.list_todo_tasks(include_archived=True, conn=conn)
            index = {}
            for task in tasks:
                key = _external_identity(task.get("external_source"))
                if key[0] is not None and (key not in index or index[key].get("archived")):
                    index[key] = task
            seen = set()
            active_count = sum(1 for t in tasks if not t.get("archived", False))
            changed_tasks: dict[str, dict] = {}
            candidates = []
            for snapshot in cards:
                key = _external_identity(snapshot.get("external_source"))
                if key in seen:
                    continue
                seen.add(key)
                task = index.get(key)
                if snapshot["status"] == "archived":
                    if task is not None and (not task.get("archived") or task.get("source_active")):
                        active_count -= int(not task.get("archived"))
                        task.update(archived=True, source_active=False, updated_at=_now_iso())
                        changed_tasks[task["id"]] = task
                    continue
                candidates.append((snapshot, task))

            def _next_lane_pos(lane_status: str, excluding: str | None) -> int:
                return _lane_end(tasks, lane_status, excluding)

            for snapshot, task in candidates:
                if task is None and active_count >= MAX_ACTIVE_TASKS:
                    continue
                was_visible = task is not None and not task.get("archived")
                is_new = task is None
                saved, changed = _mirror_external_task(
                    _next_lane_pos, task, **snapshot, preserve_board_state=True
                )
                if is_new:
                    tasks.append(saved)
                if changed:
                    changed_tasks[saved["id"]] = saved
                if not was_visible and not saved.get("archived"):
                    active_count += 1
            for task in changed_tasks.values():
                db.upsert_todo_task(task, conn=conn)
            return len(changed_tasks)


def archive_external_task(external_source: dict) -> Optional[dict]:
    """Archive (soft-delete) a synced card by its external_source key.

    Returns the archived task dict, or None if not found.
    """
    platform = external_source["platform"]
    task_id = external_source["task_id"]
    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        with db.connect(write=True) as conn:
            matches = db.find_todo_by_external(platform, task_id, conn=conn)
            target = next(
                (t for t in matches if not t.get("archived", False) or t.get("source_active")),
                None,
            )
            if target is None:
                return None
            target.update(archived=True, source_active=False, updated_at=_now_iso())
            db.upsert_todo_task(target, conn=conn)
            return target


def _read_child_record(directory: Path, task_id: str | None) -> dict | None:
    if not isinstance(task_id, str) or not task_id:
        return None
    try:
        checked = str(uuid.UUID(task_id))
    except ValueError:
        return None
    if directory.is_symlink():
        return None
    path = directory / f"{checked}.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else None
    except (ValueError, OSError):
        return None


def _lookup_child_record_in_db(db: StateDB, platform: str, task_id: str) -> dict | None:
    if not db.exists():
        return None
    try:
        if platform == "group":
            return db.get_group_task(task_id)
        if platform == "muse":
            return db.get_muse_task(task_id)
    except (ValueError, sqlite3.Error, OSError):
        return None
    return None


def _lookup_child_record(
    platform: str,
    task_id: str | None,
    group_records: dict | None,
    muse_records: dict | None,
    *,
    board_db: StateDB | None = None,
) -> dict | None:
    if not isinstance(task_id, str) or not task_id:
        return None
    if platform == "group":
        if group_records is not None:
            return group_records.get(task_id)
        if board_db is not None:
            found = _lookup_child_record_in_db(board_db, "group", task_id)
            if found is not None:
                return found
        if is_default_location(GROUP_TASKS_DIR, DEFAULT_GROUP_TASKS_DIR):
            found = _lookup_child_record_in_db(default_db(), "group", task_id)
            if found is not None:
                return found
        else:
            local_db_path = GROUP_TASKS_DIR / "state.sqlite3"
            if local_db_path.is_file() and not local_db_path.is_symlink():
                try:
                    found = _lookup_child_record_in_db(StateDB(local_db_path, enforce_cross_store_fks=False), "group", task_id)
                    if found is not None:
                        return found
                except ValueError:
                    pass
        return _read_child_record(GROUP_TASKS_DIR, task_id)
    if platform == "muse":
        if muse_records is not None:
            return muse_records.get(task_id)
        if board_db is not None:
            found = _lookup_child_record_in_db(board_db, "muse", task_id)
            if found is not None:
                return found
        if is_default_location(MUSE_TASKS_DIR, DEFAULT_MUSE_TASKS_DIR):
            found = _lookup_child_record_in_db(default_db(), "muse", task_id)
            if found is not None:
                return found
        else:
            local_db_path = MUSE_TASKS_DIR / "state.sqlite3"
            if local_db_path.is_file() and not local_db_path.is_symlink():
                try:
                    found = _lookup_child_record_in_db(StateDB(local_db_path, enforce_cross_store_fks=False), "muse", task_id)
                    if found is not None:
                        return found
                except ValueError:
                    pass
        return _read_child_record(MUSE_TASKS_DIR, task_id)
    return None


def repair_workbench_delivery_cards(
    jobs: dict,
    *,
    group_records: dict | None = None,
    muse_records: dict | None = None,
) -> None:
    """Correct older cards from the source records recovered at startup."""
    from .result_refs import card_result_ref, workbench_result_ref
    from .todo_sync import STATUS_MAP, workbench_card_state, workbench_source_active

    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        with db.connect(write=True) as conn:
            tasks = db.list_todo_tasks(include_archived=True, conn=conn)
            for task in tasks:
                before = copy.deepcopy(task)
                source = task.get("external_source") or {}
                platform = source.get("platform")
                if platform in {"group", "muse"}:
                    if not task.get("archived") or task.get("source_active"):
                        record = _lookup_child_record(
                            platform,
                            source.get("task_id"),
                            group_records,
                            muse_records,
                            board_db=db,
                        )
                        parent_job_id = record.get("parent_job_id") if isinstance(record, dict) else None
                        result_ref = task.get("result_ref")
                        source_run_id = result_ref.get("source_run_id") if isinstance(result_ref, dict) else None
                        if parent_job_id and (parent_job_id in jobs or (platform == "group" and source_run_id in jobs)):
                            task.update(archived=True, source_active=False, updated_at=_now_iso())
                    if task != before:
                        db.upsert_todo_task(task, conn=conn)
                    continue
                if platform != "workbench":
                    continue
                job = jobs.get(source.get("task_id"))
                if job is None:
                    continue
                source_ref = workbench_result_ref(job)
                _apply_source_scope(task, source_ref["project_id"], source_ref["room_id"])
                task["result_ref"] = card_result_ref(task, source_ref)
                status, detail = workbench_card_state(job)
                lane = STATUS_MAP.get(status)
                if lane == "archived":
                    if not task.get("archived") or task.get("source_active"):
                        task.update(archived=True, source_active=False, updated_at=_now_iso())
                elif lane:
                    active = workbench_source_active(job)
                    if (lane, active) != (task.get("source_status"), task.get("source_active")) or (active and task.get("archived")):
                        task.update(source_status=lane, source_active=active, updated_at=_now_iso())
                        if active:
                            task["archived"] = False
                        if job.get("status") == "complete" and lane in {"review", "blocked"}:
                            task["description"] = detail
                        if task["status_mode"] == "source" and not task.get("archived"):
                            _apply_board_status(tasks, task, lane)
                if task != before:
                    db.upsert_todo_task(task, conn=conn)


def repair_group_task_result_refs(records: dict) -> None:
    from .result_refs import card_result_ref, group_task_result_ref

    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        with db.connect(write=True) as conn:
            tasks = db.list_todo_tasks(include_archived=True, conn=conn)
            for task in tasks:
                source = task.get("external_source") or {}
                item = records.get(source.get("task_id")) if source.get("platform") == "group" else None
                if item:
                    before = copy.deepcopy(task)
                    ref = group_task_result_ref(item)
                    _apply_source_scope(task, ref["project_id"], ref["room_id"])
                    task["result_ref"] = card_result_ref(task, ref)
                    if task != before:
                        db.upsert_todo_task(task, conn=conn)


# --- Endpoints ---


@router.get("")
def list_tasks(archived: bool = False, project_id: str | None = None, room_id: str | None = None):
    try:
        project = _uuid_value(None if project_id == "none" else project_id)
        room = _uuid_value(room_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    from .workbench import manager
    manager.retry_todo_sync()
    with _lock:
        db = _db()
        fallback = _ensure_migrated(db, write=False)
        if fallback is not None:
            return [
                task for task in fallback["tasks"]
                if (archived or not task.get("archived"))
                and (project_id is None or task.get("project_id") == project)
                and (room is None or task.get("room_id") == room)
            ]
        return db.list_todo_tasks(
            include_archived=archived,
            project_id=project,
            filter_project=(project_id is not None),
            room_id=room,
        )


def has_room_cards(project_id: str | None, room_id: str) -> bool:
    """Check all cards, including archives, before deleting a room."""
    with _lock:
        db = _db()
        fallback = _ensure_migrated(db, write=False)
        if fallback is not None:
            return any(
                task.get("project_id") == project_id and task.get("room_id") == room_id
                for task in fallback["tasks"]
            )
        return db.has_todo_room_cards(project_id, room_id)


def _room_store():
    from .groups import store
    return store


def _validate_room_scope(store, room_id: str, project_id: str | None) -> None:
    try:
        store.get(room_id, project_id)
    except HTTPException as exc:
        if exc.status_code in {403, 404}:
            raise HTTPException(422, "群聊不存在或不属于所选项目") from exc
        raise


def _card_creation_event(task, request):
    """Only an intentional creation through a trusted board can trigger group work."""
    if request is None or not task["room_id"] or not task["tags"]:
        return None
    from .remote_access import require_local
    try:
        require_local(request)
    except HTTPException:
        return None
    remote = request.headers.get("x-modeldesk-remote")
    if remote not in (None, "phone"):
        return None
    event = {key: task[key] for key in ("id", "project_id", "room_id", "title", "created_at")}
    event["tags"] = [tag for tag in task["tags"] if tag.strip() and not secret_text(tag)]
    event["description"] = "待办描述含疑似凭据，自动化仅使用标题。" if secret_text(task["description"]) else task["description"]
    event["local"] = remote is None
    return event if event["tags"] else None


def _card_status_event(task, request, changed_at):
    """Record a trusted manual column entry for board_status routines."""
    if request is None or not task.get("room_id") or task.get("external_source") or task.get("archived"):
        return None
    from .remote_access import require_local
    try:
        require_local(request)
    except HTTPException:
        return None
    remote = request.headers.get("x-modeldesk-remote")
    if remote not in (None, "phone"):
        return None
    return {
        "event_id": str(uuid.uuid4()),
        "id": task["id"],
        "project_id": task.get("project_id"),
        "room_id": task["room_id"],
        "title": task["title"],
        "status": task["status"],
        "changed_at": changed_at,
        "tags": [tag for tag in (task.get("tags") or []) if tag.strip() and not secret_text(tag)],
        "description": "待办描述含疑似凭据，自动化仅使用标题。" if secret_text(task.get("description") or "") else (task.get("description") or ""),
        "local": remote is None,
    }


def _record_status_event_tx(db: StateDB, conn: sqlite3.Connection, task: dict, request, changed_at: str) -> None:
    event = _card_status_event(task, request, changed_at)
    if not event:
        return
    db.upsert_todo_meta("manual_status_event", task["id"], event, changed_at, conn=conn)
    db.prune_todo_meta("manual_status_event", keep=200, conn=conn)


def _retire_card_event_tx(db: StateDB, conn: sqlite3.Connection, task_id: str) -> None:
    record = db.get_todo_meta("manual_creation", task_id, conn=conn)
    if record and "event" in record:
        trimmed = {key: value for key, value in record.items() if key != "event"}
        if trimmed:
            db.upsert_todo_meta("manual_creation", task_id, trimmed, _now_iso(), conn=conn)
        else:
            db.delete_todo_meta("manual_creation", task_id, conn=conn)
    db.delete_todo_meta("manual_status_event", task_id, conn=conn)


def routine_card_events() -> list[dict]:
    """Return the original create-time inputs. Ordinary edits and mirrored jobs emit nothing."""
    with _lock:
        db = _db()
        fallback = _ensure_migrated(db, write=False)
        if fallback is not None:
            records = fallback.get("manual_creations", {})
            return [
                copy.deepcopy(records[task["id"]]["event"])
                for task in fallback["tasks"]
                if not task.get("external_source")
                and not task.get("archived")
                and records.get(task["id"], {}).get("event")
            ]
        records = db.list_todo_meta("manual_creation")
        return [copy.deepcopy(record["event"]) for record in records.values() if record.get("event")]


def routine_status_events() -> list[dict]:
    """Return trusted manual column-entry snapshots for board_status routines."""
    with _lock:
        db = _db()
        fallback = _ensure_migrated(db, write=False)
        if fallback is not None:
            events = fallback.get("manual_status_events", {})
            return [
                copy.deepcopy(events[task["id"]])
                for task in fallback["tasks"]
                if not task.get("external_source")
                and not task.get("archived")
                and events.get(task["id"])
            ]
        events = db.list_todo_meta("manual_status_event")
        return [copy.deepcopy(event) for event in events.values()]


@router.post("")
def create_task(body: TaskCreate, request: Request = None):
    rooms = _room_store() if body.room_id else None
    # Room deletion takes these locks in the same order.
    with (rooms.lock if rooms is not None else nullcontext()), _lock:
        if body.room_id:
            _validate_room_scope(rooms, body.room_id, body.project_id)
        db = _db()
        _ensure_migrated(db, write=True)
        try:
            with db.connect(write=True) as conn:
                record = {}
                if body.client_request_id:
                    from .dispatch_receipts import scoped_task_id
                    identifier = scoped_task_id("todo", body.project_id, body.room_id, body.client_request_id)
                    original = body.model_dump(mode="json", exclude={"client_request_id"})
                    if "position" not in body.model_fields_set:
                        original.pop("position")
                    encoded = json.dumps(original, sort_keys=True, ensure_ascii=False).encode()
                    record["request_sha256"] = hashlib.sha256(encoded).hexdigest()
                    previous = db.get_todo_task(identifier, conn=conn)
                    if previous:
                        saved = db.get_todo_meta("manual_creation", identifier, conn=conn) or {}
                        if (saved.get("request_sha256") != record["request_sha256"]
                                or (previous.get("project_id"), previous.get("room_id")) != (body.project_id, body.room_id)):
                            raise HTTPException(409, "此创建回执对应的内容或任务归属已变更，请查看原卡片")
                        return previous
                else:
                    identifier = str(uuid.uuid4())
                if db.count_active_todo_tasks(conn=conn) >= MAX_ACTIVE_TASKS:
                    raise HTTPException(
                        status_code=422,
                        detail=f"活跃任务数已达上限（{MAX_ACTIVE_TASKS}），请归档或删除部分任务后再创建",
                    )
                now = _now_iso()
                position = (
                    body.position
                    if "position" in body.model_fields_set
                    else db.todo_lane_end(body.status, conn=conn)
                )
                task = {
                    "id": identifier,
                    "title": body.title,
                    "description": body.description,
                    "status": body.status,
                    "status_mode": "manual",
                    "priority": body.priority,
                    "assignee": body.assignee,
                    "due_date": body.due_date,
                    "tags": body.tags,
                    "project_id": body.project_id,
                    "room_id": body.room_id,
                    "position": position,
                    "created_at": now,
                    "updated_at": now,
                    "archived": False,
                    "external_source": None,
                }
                db.upsert_todo_task(task, conn=conn)
                event = _card_creation_event(task, request)
                if event:
                    record["event"] = event
                if record:
                    db.upsert_todo_meta("manual_creation", identifier, record, now, conn=conn)
                _record_status_event_tx(db, conn, task, request, now)
                return task
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=500, detail=f"看板数据写入失败：{exc}") from exc


@router.put("/{task_id}")
def update_task(task_id: str, body: TaskUpdate, request: Request):
    if body.archived:
        from .workbench import manager
        manager.retry_todo_sync()
    rooms = _room_store() if body.room_id else None
    with (rooms.lock if rooms is not None else nullcontext()), _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        try:
            with db.connect(write=True) as conn:
                target = db.get_todo_task(task_id, conn=conn)
                if target is None:
                    raise HTTPException(status_code=404, detail="任务不存在")
                updates = body.model_dump(exclude_unset=True)
                ext = target.get("external_source")
                status = updates.pop("status", None)
                board_status = updates.pop("board_status", None)
                status_mode = updates.pop("status_mode", None)
                follow_source = updates.pop("follow_source", False) or status_mode == "source"
                if ext:
                    # Older editors echo status without expressing a move. An explicit
                    # board_status changes the column only; synced scope is read only.
                    status = None
                    for field in ("project_id", "room_id"):
                        if field in updates and updates.pop(field) != target.get(field):
                            raise HTTPException(409, "同步任务的项目和群聊由来源管理")
                else:
                    if follow_source:
                        raise HTTPException(422, "只有同步任务可以恢复跟随来源")
                    project = updates.get("project_id", target.get("project_id"))
                    project_changed = project != target.get("project_id")
                    room = updates.get("room_id", None if project_changed else target.get("room_id"))
                    if room and (project_changed or room != target.get("room_id")):
                        _validate_room_scope(rooms or _room_store(), room, project)
                    if project_changed:
                        updates["room_id"] = room
                if not updates and not (status or board_status or follow_source):
                    return target
                old = copy.deepcopy(target)
                if updates.get("archived"):
                    _check_card_archival(target)
                if follow_source:
                    source_status = target["source_status"]
                    if target.get("status") != source_status:
                        target.update(status=source_status, position=db.todo_lane_end(source_status, task_id, conn=conn))
                    target["status_mode"] = "source"
                elif board_status or status:
                    requested = board_status or status
                    if requested != target["status"]:
                        target.update(status=requested, position=db.todo_lane_end(requested, task_id, conn=conn))
                        target["status_mode"] = "manual"
                target.update(updates)
                if target == old:
                    return target
                target["updated_at"] = _now_iso()
                db.upsert_todo_task(target, conn=conn)
                if target.get("archived") or (old.get("project_id"), old.get("room_id")) != (target.get("project_id"), target.get("room_id")):
                    _retire_card_event_tx(db, conn, task_id)
                if not ext and not target.get("archived") and target.get("status") != old.get("status"):
                    _record_status_event_tx(db, conn, target, request, target["updated_at"])
                return target
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=500, detail=f"看板数据写入失败：{exc}") from exc


@router.delete("/{task_id}")
def delete_task(task_id: str):
    """Archive a card without changing the original execution."""
    from .workbench import manager
    manager.retry_todo_sync()
    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        try:
            with db.connect(write=True) as conn:
                target = db.get_todo_task(task_id, conn=conn)
                if target is None:
                    raise HTTPException(status_code=404, detail="任务不存在")
                _check_card_archival(target)
                if target.get("archived"):
                    return target
                target["archived"] = True
                target["updated_at"] = _now_iso()
                db.upsert_todo_task(target, conn=conn)
                _retire_card_event_tx(db, conn, task_id)
                return target
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=500, detail=f"看板数据写入失败：{exc}") from exc


def _check_card_archival(task: dict) -> None:
    if task.get("external_source") and task.get("source_active"):
        raise HTTPException(409, "来源任务仍在执行或排队。请在任务来源停止执行，或等待任务结束后再归档。")


@router.post("/move")
def move_task(body: MoveRequest, request: Request = None):
    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        try:
            with db.connect(write=True) as conn:
                target = db.get_todo_task(body.id, conn=conn)
                if target is None or target.get("archived"):
                    raise HTTPException(404, "任务不存在或已归档")
                if body.from_status is not None and target["status"] != body.from_status:
                    raise HTTPException(409, "任务的看板列已变更，请刷新后重试")
                old_status = target["status"]
                old_lane = db.list_todo_lane(body.status, conn=conn)
                lane = [card for card in old_lane if card["id"] != target["id"]]
                insert_at = len(lane)
                if body.anchor_id is not None:
                    anchor = next((index for index, card in enumerate(lane) if card["id"] == body.anchor_id), None)
                    if anchor is None:
                        raise HTTPException(409, "目标位置已变更，请刷新后重试")
                    insert_at = anchor + (body.placement == "after")
                lane.insert(insert_at, target)
                if [card["id"] for card in lane] == [card["id"] for card in old_lane] and target["status"] == body.status:
                    return target
                if target["status"] != body.status:
                    target.update(status=body.status, status_mode="manual")
                # Include hidden cards when assigning ranks, but change only the moved
                # card's lane and mode. Hidden cards retain their relative order.
                target["updated_at"] = _now_iso()
                for index, card in enumerate(lane):
                    changed = card["id"] == target["id"] or card.get("position") != index
                    card["position"] = index
                    if changed:
                        db.upsert_todo_task(card, conn=conn)
                if not target.get("external_source") and target["status"] != old_status:
                    _record_status_event_tx(db, conn, target, request, target["updated_at"])
                return target
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=500, detail=f"看板数据写入失败：{exc}") from exc


@router.post("/reorder")
def reorder_tasks(body: ReorderRequest):
    with _lock:
        db = _db()
        _ensure_migrated(db, write=True)
        try:
            with db.connect(write=True) as conn:
                loaded: dict[str, dict] = {}
                # A column payload may include a synced card whose source already
                # moved it. Reject the stale reorder before changing any positions.
                for tid in body.ids:
                    task = loaded.get(tid) or db.get_todo_task(tid, conn=conn)
                    if task is None:
                        raise HTTPException(status_code=422, detail=f"任务 {tid} 不存在")
                    if task.get("external_source") and task.get("status") != body.status:
                        raise HTTPException(status_code=409, detail="任务的看板列已变更，请刷新后重试。")
                    loaded[tid] = task
                # The board is one global board: cards from different project scopes
                # legitimately share a status column, and the UI drags the whole column
                # at once. Positions are assigned across scopes in the order the user saw.
                now = _now_iso()
                for idx, tid in enumerate(body.ids):
                    task = loaded[tid]
                    task["status"] = body.status
                    task["position"] = body.position_start + idx
                    task["updated_at"] = now
                    db.upsert_todo_task(task, conn=conn)
                return {"ok": True, "reordered": len(body.ids)}
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(status_code=500, detail=f"看板数据写入失败：{exc}") from exc
