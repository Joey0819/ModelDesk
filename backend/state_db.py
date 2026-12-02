"""Pure-stdlib SQLite persistence layer for ModelDesk's core domain stores.

This module is intentionally a zero-dependency leaf (Python standard library
only, zero backend.* imports) so every store can share one WAL-enabled,
foreign-key-enforcing SQLite database without introducing circular imports.
"""

from contextlib import closing, contextmanager
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "data" / "modeldesk.sqlite3"
PLATFORM_KINDS = ("prompts", "knowledge", "memories", "agents", "flows", "mcp")
ACTIVE_TODO_SOURCE_LANES = frozenset({"todo", "doing"})
SKILL_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
_MACOS_SYSTEM_SYMLINKS = {
    "/var": "private/var",
    "/tmp": "private/tmp",
    "/etc": "private/etc",
}
_DEFAULT_DB_LOCK = threading.Lock()
_DEFAULT_DB: "StateDB | None" = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _encode_json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def _nullable_id(value) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _is_allowed_system_symlink(path: Path) -> bool:
    """Allow only macOS top-level OS directory aliases (/var -> private/var, etc.)."""
    if os.name != "posix":
        return False
    expected = _MACOS_SYSTEM_SYMLINKS.get(str(path))
    if not expected:
        return False
    try:
        return os.readlink(path).lstrip("/") == expected
    except OSError:
        return False


def validate_no_symlink(path: Path, *, check_sidecars: bool = False) -> None:
    """Fail closed with ValueError if path, any parent directory, or SQLite sidecar is a symlink."""
    target = Path(path)
    candidates = [target, *target.parents]
    for candidate in candidates:
        if candidate.is_symlink() and not _is_allowed_system_symlink(candidate):
            raise ValueError(f"符号链接路径被拒绝：{candidate}")
    if check_sidecars:
        base = str(target)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(base + suffix)
            if sidecar.is_symlink():
                raise ValueError(f"符号链接路径被拒绝：{sidecar}")


def is_default_location(path: Path | None, default_path: Path) -> bool:
    """Return True when path is None or resolves to default_path without symlink indirection."""
    if path is None:
        return True
    candidate = Path(path)
    try:
        validate_no_symlink(candidate)
    except ValueError:
        return False
    return candidate.resolve() == default_path.resolve()


def _ensure_private_dirs(directory: Path) -> None:
    validate_no_symlink(directory)
    missing = []
    current = Path(directory)
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for folder in reversed(missing):
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)


def _ensure_private_file(path: Path) -> None:
    validate_no_symlink(path, check_sidecars=True)
    _ensure_private_dirs(path.parent)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _harden_sidecars(path: Path) -> None:
    base = str(path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(base + suffix)
        if sidecar.exists() and not sidecar.is_symlink():
            try:
                os.chmod(sidecar, 0o600)
            except OSError:
                pass


def _canonical_outcome_status(job: dict) -> str:
    """Mirror workbench.canonical_outcome_status without importing backend.workbench."""
    status = job.get("status") or "queued"
    if status != "complete":
        return status
    result = job.get("result")
    if not isinstance(result, dict):
        return "complete"
    delivery = result.get("delivery")
    if isinstance(delivery, dict):
        delivery_status = delivery.get("status")
        validation = delivery.get("validation")
        validation_status = validation.get("status") if isinstance(validation, dict) else None
        if delivery_status == "blocked":
            return "blocked"
        if delivery_status == "partial" or validation_status in {"needs_revision", "unavailable"}:
            return "partial"
        if delivery_status in {"planning", "working", "assembling"}:
            return "running"
    if result.get("partial_failure") or result.get("partial"):
        return "partial"
    return "complete"


def _normalize_todo_task(raw: dict) -> dict:
    task = copy.deepcopy(raw)
    if "external_source" not in task:
        task["external_source"] = None
    synced = bool(task.get("external_source"))
    task.setdefault("status_mode", "source" if synced else "manual")
    if synced:
        task.setdefault("source_status", task.get("status"))
        task.setdefault(
            "source_active",
            not task.get("archived") and task["source_status"] in ACTIVE_TODO_SOURCE_LANES,
        )
    task.setdefault("room_id", None)
    return task


def _schema_sql(enforce_cross_store_fks: bool) -> str:
    fk_projects = "REFERENCES projects(id) ON DELETE SET NULL" if enforce_cross_store_fks else ""
    fk_rooms = "REFERENCES group_rooms(id) ON DELETE SET NULL" if enforce_cross_store_fks else ""
    return f"""
    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        path TEXT NOT NULL,
        managed INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS platform_resources (
        kind TEXT NOT NULL,
        id TEXT NOT NULL,
        project_id TEXT {fk_projects},
        archived INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (kind, id)
    );
    CREATE INDEX IF NOT EXISTS idx_platform_resources_kind_updated
        ON platform_resources (kind, archived, updated_at DESC);
    CREATE INDEX IF NOT EXISTS idx_platform_resources_project
        ON platform_resources (project_id);

    CREATE TABLE IF NOT EXISTS group_rooms (
        id TEXT PRIMARY KEY,
        project_id TEXT {fk_projects},
        team_id TEXT NOT NULL,
        title TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_group_rooms_project_updated
        ON group_rooms (project_id, updated_at DESC, id DESC);

    CREATE TABLE IF NOT EXISTS todo_tasks (
        id TEXT PRIMARY KEY,
        project_id TEXT {fk_projects},
        room_id TEXT {fk_rooms},
        status TEXT NOT NULL,
        position INTEGER NOT NULL,
        archived INTEGER NOT NULL,
        external_platform TEXT,
        external_id TEXT,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_todo_tasks_scope
        ON todo_tasks (archived, project_id, room_id, status, position);
    CREATE INDEX IF NOT EXISTS idx_todo_tasks_external
        ON todo_tasks (external_platform, external_id);

    CREATE TABLE IF NOT EXISTS todo_metadata (
        namespace TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES todo_tasks(id) ON DELETE CASCADE,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (namespace, task_id)
    );
    CREATE INDEX IF NOT EXISTS idx_todo_metadata_ns_updated
        ON todo_metadata (namespace, updated_at ASC);

    CREATE TABLE IF NOT EXISTS workbench_jobs (
        id TEXT PRIMARY KEY,
        project_id TEXT {fk_projects},
        conversation_id TEXT,
        mode TEXT NOT NULL,
        status TEXT NOT NULL,
        outcome_status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_workbench_jobs_created
        ON workbench_jobs (created_at DESC, id DESC);
    CREATE INDEX IF NOT EXISTS idx_workbench_jobs_project
        ON workbench_jobs (project_id, created_at DESC);

    CREATE TABLE IF NOT EXISTS group_tasks (
        id TEXT PRIMARY KEY,
        project_id TEXT {fk_projects},
        room_id TEXT {fk_rooms},
        parent_job_id TEXT,
        status TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_group_tasks_scope
        ON group_tasks (project_id, room_id, updated_at DESC);

    CREATE TABLE IF NOT EXISTS muse_tasks (
        id TEXT PRIMARY KEY,
        project_id TEXT {fk_projects},
        room_id TEXT {fk_rooms},
        parent_job_id TEXT,
        status TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_muse_tasks_scope
        ON muse_tasks (project_id, room_id, updated_at DESC);

    CREATE TABLE IF NOT EXISTS skills (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        renderer TEXT,
        updated_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    );
    """


class StateDB:
    """Unified WAL-backed SQLite database for ModelDesk's 8 core stores."""

    def __init__(self, db_path: Path | str, *, enforce_cross_store_fks: bool = True):
        self.path = Path(db_path)
        self.enforce_cross_store_fks = bool(enforce_cross_store_fks)
        validate_no_symlink(self.path, check_sidecars=True)
        self._init_lock = threading.Lock()
        self._initialized = False

    def exists(self) -> bool:
        validate_no_symlink(self.path, check_sidecars=True)
        return self.path.is_file()

    def _apply_pragmas(self, conn: sqlite3.Connection, *, write: bool) -> None:
        if write:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")

    def _ensure_initialized(self) -> None:
        validate_no_symlink(self.path, check_sidecars=True)
        if self._initialized and self.path.is_file():
            return
        with self._init_lock:
            if self._initialized and self.path.is_file():
                return
            _ensure_private_file(self.path)
            with closing(sqlite3.connect(str(self.path), timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                self._apply_pragmas(conn, write=True)
                conn.executescript(_schema_sql(self.enforce_cross_store_fks))
                conn.commit()
            _harden_sidecars(self.path)
            self._initialized = True

    def initialize(self) -> None:
        """Explicitly create the database file and schema if absent."""
        self._ensure_initialized()

    @contextmanager
    def connect(self, *, write: bool = True):
        """Yield a SQLite connection. Writable connections wrap an atomic transaction."""
        validate_no_symlink(self.path, check_sidecars=True)
        if write:
            self._ensure_initialized()
            with closing(sqlite3.connect(str(self.path), timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                self._apply_pragmas(conn, write=True)
                with conn:
                    yield conn
            _harden_sidecars(self.path)
        else:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            with closing(sqlite3.connect(str(self.path), timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                self._apply_pragmas(conn, write=False)
                yield conn

    def _run_read(self, conn, fn, default):
        if conn is not None:
            return fn(conn)
        if not self.exists():
            return default()
        with self.connect(write=False) as opened:
            try:
                return fn(opened)
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    return default()
                raise

    def _run_write(self, conn, fn):
        if conn is not None:
            return fn(conn)
        with self.connect(write=True) as opened:
            return fn(opened)

    # ── Projects ──────────────────────────────────────────────────────

    def list_projects(self, *, conn: sqlite3.Connection | None = None) -> dict[str, dict]:
        def _query(c):
            rows = c.execute("SELECT id, payload_json FROM projects ORDER BY rowid ASC").fetchall()
            return {row["id"]: json.loads(row["payload_json"]) for row in rows}

        return self._run_read(conn, _query, dict)

    def get_project(self, project_id: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
        def _query(c):
            row = c.execute("SELECT payload_json FROM projects WHERE id = ?", (project_id,)).fetchone()
            return json.loads(row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def upsert_project(self, item: dict, *, conn: sqlite3.Connection | None = None) -> None:
        payload = _encode_json(item)
        params = (
            item["id"],
            str(item.get("name") or ""),
            str(item.get("path") or ""),
            int(bool(item.get("managed", False))),
            str(item.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO projects (id, name, path, managed, updated_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       name = excluded.name,
                       path = excluded.path,
                       managed = excluded.managed,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    def delete_project(self, project_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _exec(c):
            cur = c.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            return cur.rowcount > 0

        return self._run_write(conn, _exec)

    # ── Platform Resources ────────────────────────────────────────────

    def list_platform_resources(
        self,
        kind: str | None = None,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict:
        def _query(c):
            if kind is not None:
                rows = c.execute(
                    "SELECT id, payload_json FROM platform_resources WHERE kind = ? ORDER BY updated_at DESC, id ASC",
                    (kind,),
                ).fetchall()
                return {row["id"]: json.loads(row["payload_json"]) for row in rows}
            grouped = {k: {} for k in PLATFORM_KINDS}
            rows = c.execute(
                "SELECT kind, id, payload_json FROM platform_resources ORDER BY kind ASC, updated_at DESC, id ASC"
            ).fetchall()
            for row in rows:
                grouped.setdefault(row["kind"], {})[row["id"]] = json.loads(row["payload_json"])
            return grouped

        return self._run_read(
            conn,
            _query,
            (lambda: {}) if kind is not None else (lambda: {k: {} for k in PLATFORM_KINDS}),
        )

    def get_platform_resource(
        self,
        kind: str,
        resource_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict | None:
        def _query(c):
            row = c.execute(
                "SELECT payload_json FROM platform_resources WHERE kind = ? AND id = ?",
                (kind, resource_id),
            ).fetchone()
            return json.loads(row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def upsert_platform_resource(
        self,
        kind: str,
        item: dict,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        payload = _encode_json(item)
        params = (
            kind,
            item["id"],
            _nullable_id(item.get("project_id")),
            int(bool(item.get("archived", False))),
            str(item.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO platform_resources (kind, id, project_id, archived, updated_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(kind, id) DO UPDATE SET
                       project_id = excluded.project_id,
                       archived = excluded.archived,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    def delete_platform_resource(
        self,
        kind: str,
        resource_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        def _exec(c):
            cur = c.execute(
                "DELETE FROM platform_resources WHERE kind = ? AND id = ?",
                (kind, resource_id),
            )
            return cur.rowcount > 0

        return self._run_write(conn, _exec)

    # ── Group Rooms ───────────────────────────────────────────────────

    def list_group_rooms_raw(self, *, conn: sqlite3.Connection | None = None) -> list[tuple[str, str]]:
        def _query(c):
            rows = c.execute(
                "SELECT id, payload_json FROM group_rooms ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            return [(row["id"], row["payload_json"]) for row in rows]

        return self._run_read(conn, _query, list)

    def get_group_room_raw(self, room_id: str, *, conn: sqlite3.Connection | None = None) -> str | None:
        def _query(c):
            row = c.execute("SELECT payload_json FROM group_rooms WHERE id = ?", (room_id,)).fetchone()
            return row["payload_json"] if row else None

        return self._run_read(conn, _query, lambda: None)

    def has_group_room(self, room_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _query(c):
            row = c.execute("SELECT 1 FROM group_rooms WHERE id = ? LIMIT 1", (room_id,)).fetchone()
            return row is not None

        return self._run_read(conn, _query, lambda: False)

    def upsert_group_room(self, item: dict, *, conn: sqlite3.Connection | None = None) -> None:
        payload = _encode_json(item)
        params = (
            item["id"],
            _nullable_id(item.get("project_id")),
            str(item.get("team_id") or ""),
            str(item.get("title") or ""),
            str(item.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO group_rooms (id, project_id, team_id, title, updated_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       project_id = excluded.project_id,
                       team_id = excluded.team_id,
                       title = excluded.title,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    def delete_group_room(self, room_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _exec(c):
            cur = c.execute("DELETE FROM group_rooms WHERE id = ?", (room_id,))
            return cur.rowcount > 0

        return self._run_write(conn, _exec)

    # ── Todo Tasks & Metadata ─────────────────────────────────────────

    def list_todo_tasks(
        self,
        *,
        include_archived: bool = True,
        project_id: str | None = None,
        filter_project: bool = False,
        room_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict]:
        def _query(c):
            clauses = []
            params = []
            if not include_archived:
                clauses.append("archived = 0")
            if filter_project:
                if project_id is None:
                    clauses.append("project_id IS NULL")
                else:
                    clauses.append("project_id = ?")
                    params.append(project_id)
            if room_id is not None:
                clauses.append("room_id = ?")
                params.append(room_id)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = c.execute(
                f"SELECT payload_json FROM todo_tasks{where} ORDER BY rowid ASC",
                params,
            ).fetchall()
            return [_normalize_todo_task(json.loads(row["payload_json"])) for row in rows]

        return self._run_read(conn, _query, list)

    def get_todo_task(self, task_id: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
        def _query(c):
            row = c.execute("SELECT payload_json FROM todo_tasks WHERE id = ?", (task_id,)).fetchone()
            return _normalize_todo_task(json.loads(row["payload_json"])) if row else None

        return self._run_read(conn, _query, lambda: None)

    def find_todo_by_external(
        self,
        platform: str,
        external_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict]:
        def _query(c):
            rows = c.execute(
                """SELECT payload_json FROM todo_tasks
                   WHERE external_platform = ? AND external_id = ?
                   ORDER BY rowid ASC""",
                (platform, external_id),
            ).fetchall()
            return [_normalize_todo_task(json.loads(row["payload_json"])) for row in rows]

        return self._run_read(conn, _query, list)

    def count_active_todo_tasks(self, *, conn: sqlite3.Connection | None = None) -> int:
        def _query(c):
            row = c.execute("SELECT COUNT(*) FROM todo_tasks WHERE archived = 0").fetchone()
            return int(row[0])

        return self._run_read(conn, _query, lambda: 0)

    def list_todo_lane(
        self,
        status: str,
        excluding_id: str | None = None,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict]:
        def _query(c):
            if excluding_id is not None:
                rows = c.execute(
                    """SELECT payload_json FROM todo_tasks
                       WHERE status = ? AND archived = 0 AND id != ?
                       ORDER BY position ASC, rowid ASC""",
                    (status, excluding_id),
                ).fetchall()
            else:
                rows = c.execute(
                    """SELECT payload_json FROM todo_tasks
                       WHERE status = ? AND archived = 0
                       ORDER BY position ASC, rowid ASC""",
                    (status,),
                ).fetchall()
            return [_normalize_todo_task(json.loads(row["payload_json"])) for row in rows]

        return self._run_read(conn, _query, list)

    def todo_lane_end(
        self,
        status: str,
        excluding_id: str | None = None,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        def _query(c):
            if excluding_id is not None:
                row = c.execute(
                    "SELECT MAX(position) FROM todo_tasks WHERE status = ? AND archived = 0 AND id != ?",
                    (status, excluding_id),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT MAX(position) FROM todo_tasks WHERE status = ? AND archived = 0",
                    (status,),
                ).fetchone()
            return (int(row[0]) + 1) if row and row[0] is not None else 0

        return self._run_read(conn, _query, lambda: 0)

    def has_todo_room_cards(
        self,
        project_id: str | None,
        room_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        def _query(c):
            if project_id is None:
                row = c.execute(
                    "SELECT 1 FROM todo_tasks WHERE project_id IS NULL AND room_id = ? LIMIT 1",
                    (room_id,),
                ).fetchone()
            else:
                row = c.execute(
                    "SELECT 1 FROM todo_tasks WHERE project_id = ? AND room_id = ? LIMIT 1",
                    (project_id, room_id),
                ).fetchone()
            return row is not None

        return self._run_read(conn, _query, lambda: False)

    def upsert_todo_task(self, task: dict, *, conn: sqlite3.Connection | None = None) -> None:
        source = task.get("external_source") or {}
        ext_platform = source.get("platform") if isinstance(source, dict) else None
        ext_id = source.get("task_id") if isinstance(source, dict) else None
        payload = _encode_json(task)
        params = (
            task["id"],
            _nullable_id(task.get("project_id")),
            _nullable_id(task.get("room_id")),
            str(task.get("status") or "todo"),
            int(task.get("position") or 0),
            int(bool(task.get("archived", False))),
            ext_platform if isinstance(ext_platform, str) and ext_platform else None,
            ext_id if isinstance(ext_id, str) and ext_id else None,
            str(task.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO todo_tasks (
                       id, project_id, room_id, status, position, archived,
                       external_platform, external_id, updated_at, payload_json
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       project_id = excluded.project_id,
                       room_id = excluded.room_id,
                       status = excluded.status,
                       position = excluded.position,
                       archived = excluded.archived,
                       external_platform = excluded.external_platform,
                       external_id = excluded.external_id,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    def delete_todo_task(self, task_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _exec(c):
            cur = c.execute("DELETE FROM todo_tasks WHERE id = ?", (task_id,))
            return cur.rowcount > 0

        return self._run_write(conn, _exec)

    def clear_todo_tasks(self, *, conn: sqlite3.Connection | None = None) -> None:
        def _exec(c):
            c.execute("DELETE FROM todo_metadata")
            c.execute("DELETE FROM todo_tasks")

        self._run_write(conn, _exec)

    def get_todo_meta(
        self,
        namespace: str,
        task_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> dict | None:
        def _query(c):
            row = c.execute(
                "SELECT payload_json FROM todo_metadata WHERE namespace = ? AND task_id = ?",
                (namespace, task_id),
            ).fetchone()
            return json.loads(row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def list_todo_meta(self, namespace: str, *, conn: sqlite3.Connection | None = None) -> dict[str, dict]:
        def _query(c):
            rows = c.execute(
                """SELECT m.task_id, m.payload_json
                   FROM todo_metadata AS m
                   JOIN todo_tasks AS t ON t.id = m.task_id
                   WHERE m.namespace = ? AND t.archived = 0 AND t.external_platform IS NULL
                   ORDER BY t.rowid ASC""",
                (namespace,),
            ).fetchall()
            return {row["task_id"]: json.loads(row["payload_json"]) for row in rows}

        return self._run_read(conn, _query, dict)

    def upsert_todo_meta(
        self,
        namespace: str,
        task_id: str,
        payload: dict,
        updated_at: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        encoded = _encode_json(payload)

        def _exec(c):
            c.execute(
                """INSERT INTO todo_metadata (namespace, task_id, updated_at, payload_json)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(namespace, task_id) DO UPDATE SET
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                (namespace, task_id, updated_at, encoded),
            )

        self._run_write(conn, _exec)

    def delete_todo_meta(
        self,
        namespace: str,
        task_id: str,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        def _exec(c):
            c.execute(
                "DELETE FROM todo_metadata WHERE namespace = ? AND task_id = ?",
                (namespace, task_id),
            )

        self._run_write(conn, _exec)

    def prune_todo_meta(
        self,
        namespace: str,
        keep: int = 200,
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        def _exec(c):
            c.execute(
                """DELETE FROM todo_metadata
                   WHERE namespace = ?
                     AND task_id NOT IN (
                         SELECT task_id FROM todo_metadata
                         WHERE namespace = ?
                         ORDER BY updated_at DESC, task_id DESC
                         LIMIT ?
                     )""",
                (namespace, namespace, keep),
            )

        self._run_write(conn, _exec)

    # ── Workbench Jobs ────────────────────────────────────────────────

    def list_workbench_jobs_raw(self, *, conn: sqlite3.Connection | None = None) -> list[tuple[str, str]]:
        def _query(c):
            rows = c.execute(
                "SELECT id, payload_json FROM workbench_jobs ORDER BY created_at DESC, id DESC"
            ).fetchall()
            return [(row["id"], row["payload_json"]) for row in rows]

        return self._run_read(conn, _query, list)

    def list_workbench_jobs(self, *, conn: sqlite3.Connection | None = None) -> list[dict]:
        return [json.loads(payload) for _, payload in self.list_workbench_jobs_raw(conn=conn)]

    def get_workbench_job(self, job_id: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
        def _query(c):
            row = c.execute("SELECT payload_json FROM workbench_jobs WHERE id = ?", (job_id,)).fetchone()
            return json.loads(row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def has_workbench_job(self, job_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _query(c):
            row = c.execute("SELECT 1 FROM workbench_jobs WHERE id = ? LIMIT 1", (job_id,)).fetchone()
            return row is not None

        return self._run_read(conn, _query, lambda: False)

    def upsert_workbench_job(self, job: dict, *, conn: sqlite3.Connection | None = None) -> int:
        payload = _encode_json(job)
        timestamp = _now_iso()
        created_at = str(job.get("created_at") or timestamp)
        updated_at = str(job.get("updated_at") or created_at)
        outcome = str(job.get("outcome_status") or _canonical_outcome_status(job))
        params = (
            job["id"],
            _nullable_id(job.get("project_id")),
            _nullable_id(job.get("conversation_id")),
            str(job.get("mode") or ""),
            str(job.get("status") or "queued"),
            outcome,
            created_at,
            updated_at,
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO workbench_jobs (
                       id, project_id, conversation_id, mode, status,
                       outcome_status, created_at, updated_at, payload_json
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       project_id = excluded.project_id,
                       conversation_id = excluded.conversation_id,
                       mode = excluded.mode,
                       status = excluded.status,
                       outcome_status = excluded.outcome_status,
                       created_at = excluded.created_at,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)
        return len(payload.encode("utf-8"))

    def delete_workbench_job(self, job_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _exec(c):
            cur = c.execute("DELETE FROM workbench_jobs WHERE id = ?", (job_id,))
            return cur.rowcount > 0

        return self._run_write(conn, _exec)

    # ── Group Tasks ───────────────────────────────────────────────────

    def list_group_tasks_raw(self, *, conn: sqlite3.Connection | None = None) -> list[tuple[str, str]]:
        def _query(c):
            rows = c.execute(
                "SELECT id, payload_json FROM group_tasks ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            return [(row["id"], row["payload_json"]) for row in rows]

        return self._run_read(conn, _query, list)

    def list_group_tasks(self, *, conn: sqlite3.Connection | None = None) -> list[dict]:
        return [json.loads(payload) for _, payload in self.list_group_tasks_raw(conn=conn)]

    def get_group_task(self, task_id: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
        def _query(c):
            row = c.execute("SELECT payload_json FROM group_tasks WHERE id = ?", (task_id,)).fetchone()
            return json.loads(row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def has_group_task(self, task_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _query(c):
            row = c.execute("SELECT 1 FROM group_tasks WHERE id = ? LIMIT 1", (task_id,)).fetchone()
            return row is not None

        return self._run_read(conn, _query, lambda: False)

    def upsert_group_task(self, item: dict, *, conn: sqlite3.Connection | None = None) -> None:
        payload = _encode_json(item)
        params = (
            item["id"],
            _nullable_id(item.get("project_id")),
            _nullable_id(item.get("room_id")),
            _nullable_id(item.get("parent_job_id")),
            str(item.get("status") or ""),
            str(item.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO group_tasks (
                       id, project_id, room_id, parent_job_id, status, updated_at, payload_json
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       project_id = excluded.project_id,
                       room_id = excluded.room_id,
                       parent_job_id = excluded.parent_job_id,
                       status = excluded.status,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    # ── Muse Tasks ────────────────────────────────────────────────────

    def list_muse_tasks_raw(self, *, conn: sqlite3.Connection | None = None) -> list[tuple[str, str]]:
        def _query(c):
            rows = c.execute(
                "SELECT id, payload_json FROM muse_tasks ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            return [(row["id"], row["payload_json"]) for row in rows]

        return self._run_read(conn, _query, list)

    def list_muse_tasks(self, *, conn: sqlite3.Connection | None = None) -> list[dict]:
        return [json.loads(payload) for _, payload in self.list_muse_tasks_raw(conn=conn)]

    def get_muse_task(self, task_id: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
        def _query(c):
            row = c.execute("SELECT payload_json FROM muse_tasks WHERE id = ?", (task_id,)).fetchone()
            return json.loads(row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def has_muse_task(self, task_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _query(c):
            row = c.execute("SELECT 1 FROM muse_tasks WHERE id = ? LIMIT 1", (task_id,)).fetchone()
            return row is not None

        return self._run_read(conn, _query, lambda: False)

    def upsert_muse_task(self, task: dict, *, conn: sqlite3.Connection | None = None) -> None:
        payload = _encode_json(task)
        params = (
            task["id"],
            _nullable_id(task.get("project_id")),
            _nullable_id(task.get("room_id")),
            _nullable_id(task.get("parent_job_id")),
            str(task.get("status") or ""),
            str(task.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO muse_tasks (
                       id, project_id, room_id, parent_job_id, status, updated_at, payload_json
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       project_id = excluded.project_id,
                       room_id = excluded.room_id,
                       parent_job_id = excluded.parent_job_id,
                       status = excluded.status,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    # ── Skills ────────────────────────────────────────────────────────

    def list_skills_raw(self, *, conn: sqlite3.Connection | None = None) -> list[tuple[str, str, str]]:
        def _query(c):
            rows = c.execute(
                "SELECT id, sha256, payload_json FROM skills ORDER BY id ASC"
            ).fetchall()
            return [(row["id"], row["sha256"], row["payload_json"]) for row in rows]

        return self._run_read(conn, _query, list)

    def get_skill_raw(self, skill_id: str, *, conn: sqlite3.Connection | None = None) -> tuple[str, str] | None:
        def _query(c):
            row = c.execute(
                "SELECT sha256, payload_json FROM skills WHERE id = ?",
                (skill_id,),
            ).fetchone()
            return (row["sha256"], row["payload_json"]) if row else None

        return self._run_read(conn, _query, lambda: None)

    def upsert_skill(self, item: dict, *, conn: sqlite3.Connection | None = None) -> None:
        payload = _encode_json(item)
        params = (
            item["id"],
            str(item.get("name") or ""),
            str(item.get("sha256") or ""),
            item.get("renderer"),
            str(item.get("updated_at") or _now_iso()),
            payload,
        )

        def _exec(c):
            c.execute(
                """INSERT INTO skills (id, name, sha256, renderer, updated_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       name = excluded.name,
                       sha256 = excluded.sha256,
                       renderer = excluded.renderer,
                       updated_at = excluded.updated_at,
                       payload_json = excluded.payload_json""",
                params,
            )

        self._run_write(conn, _exec)

    def delete_skill(self, skill_id: str, *, conn: sqlite3.Connection | None = None) -> bool:
        def _exec(c):
            cur = c.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
            return cur.rowcount > 0

        return self._run_write(conn, _exec)

    # ── Non-destructive single-store legacy JSON importers ────────────

    def import_legacy_projects(
        self,
        registry_path: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        path = Path(registry_path)
        if not path.exists() or path.is_symlink() or path.parent.is_symlink():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return 0
        if not isinstance(raw, dict):
            return 0
        items = [
            item
            for key, item in sorted(raw.items())
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] == key
        ]
        if not items:
            return 0

        def _exec(c):
            imported = 0
            for item in items:
                if not overwrite and self.get_project(item["id"], conn=c) is not None:
                    continue
                self.upsert_project(item, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_platform_resources(
        self,
        resources_path: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        path = Path(resources_path)
        if not path.exists() or path.is_symlink() or path.parent.is_symlink():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return 0
        if not isinstance(raw, dict):
            return 0
        entries = []
        for kind in PLATFORM_KINDS:
            bucket = raw.get(kind)
            if not isinstance(bucket, dict):
                continue
            for key, item in sorted(bucket.items()):
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] == key:
                    entries.append((kind, item))
        if not entries:
            return 0

        def _exec(c):
            imported = 0
            for kind, item in entries:
                if not overwrite and self.get_platform_resource(kind, item["id"], conn=c) is not None:
                    continue
                self.upsert_platform_resource(kind, item, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_group_rooms(
        self,
        groups_dir: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        directory = Path(groups_dir)
        if not directory.is_dir() or directory.is_symlink():
            return 0
        items = []
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                room = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(room, dict) or str(uuid.UUID(str(room.get("id")))) != path.stem:
                    continue
                if room.get("schema_version") != 1 or not isinstance(room.get("team_snapshot"), dict):
                    continue
                items.append(room)
            except (ValueError, TypeError, KeyError, OSError):
                continue
        if not items:
            return 0

        def _exec(c):
            imported = 0
            for room in items:
                if not overwrite and self.has_group_room(room["id"], conn=c):
                    continue
                self.upsert_group_room(room, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_todo_board(
        self,
        board_path: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        path = Path(board_path)
        if not path.exists() or path.is_symlink() or path.parent.is_symlink():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return 0
        if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
            return 0
        tasks = [
            _normalize_todo_task(item)
            for item in raw["tasks"]
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
        ]
        manual_creations = raw.get("manual_creations") if isinstance(raw.get("manual_creations"), dict) else {}
        manual_status_events = (
            raw.get("manual_status_events") if isinstance(raw.get("manual_status_events"), dict) else {}
        )
        if not tasks and not manual_creations and not manual_status_events:
            return 0

        def _exec(c):
            imported = 0
            task_ids = set()
            for task in tasks:
                task_ids.add(task["id"])
                if not overwrite and self.get_todo_task(task["id"], conn=c) is not None:
                    continue
                self.upsert_todo_task(task, conn=c)
                imported += 1
            for task_id, record in sorted(manual_creations.items()):
                if task_id in task_ids and isinstance(record, dict):
                    if overwrite or self.get_todo_meta("manual_creation", task_id, conn=c) is None:
                        self.upsert_todo_meta("manual_creation", task_id, record, _now_iso(), conn=c)
            for task_id, event in sorted(manual_status_events.items()):
                if task_id in task_ids and isinstance(event, dict):
                    if overwrite or self.get_todo_meta("manual_status_event", task_id, conn=c) is None:
                        ts = str(event.get("changed_at") or _now_iso())
                        self.upsert_todo_meta("manual_status_event", task_id, event, ts, conn=c)
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_workbench_jobs(
        self,
        workbench_dir: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        directory = Path(workbench_dir)
        if not directory.is_dir() or directory.is_symlink():
            return 0
        items = []
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or str(uuid.UUID(str(job.get("id")))) != path.stem:
                    continue
                job.pop("_last_delivery_emit", None)
                items.append(job)
            except (ValueError, TypeError, KeyError, OSError):
                continue
        if not items:
            return 0

        def _exec(c):
            imported = 0
            for job in items:
                if not overwrite and self.has_workbench_job(job["id"], conn=c):
                    continue
                self.upsert_workbench_job(job, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_group_tasks(
        self,
        tasks_dir: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        directory = Path(tasks_dir)
        if not directory.is_dir() or directory.is_symlink():
            return 0
        items = []
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(item, dict) or str(uuid.UUID(str(item.get("id")))) != path.stem:
                    continue
                items.append(item)
            except (ValueError, TypeError, KeyError, OSError):
                continue
        if not items:
            return 0

        def _exec(c):
            imported = 0
            for item in items:
                if not overwrite and self.has_group_task(item["id"], conn=c):
                    continue
                self.upsert_group_task(item, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_muse_tasks(
        self,
        muse_dir: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        directory = Path(muse_dir)
        if not directory.is_dir() or directory.is_symlink():
            return 0
        items = []
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(task, dict) or str(uuid.UUID(str(task.get("id")))) != path.stem:
                    continue
                items.append(task)
            except (ValueError, TypeError, KeyError, OSError):
                continue
        if not items:
            return 0

        def _exec(c):
            imported = 0
            for task in items:
                if not overwrite and self.has_muse_task(task["id"], conn=c):
                    continue
                self.upsert_muse_task(task, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)

    def import_legacy_skills(
        self,
        skills_dir: Path,
        *,
        conn: sqlite3.Connection | None = None,
        overwrite: bool = False,
    ) -> int:
        directory = Path(skills_dir)
        if not directory.is_dir() or directory.is_symlink():
            return 0
        items = []
        for folder in sorted(directory.iterdir()):
            if not folder.is_dir() or folder.is_symlink() or not SKILL_ID_PATTERN.fullmatch(folder.name):
                continue
            manifest = folder / "manifest.json"
            if manifest.is_symlink() or not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if (
                    not isinstance(data, dict)
                    or data.get("id") != folder.name
                    or not isinstance(data.get("instructions"), str)
                    or hashlib.sha256(data["instructions"].encode()).hexdigest() != data.get("sha256")
                ):
                    continue
                items.append(data)
            except (ValueError, TypeError, KeyError, OSError):
                continue
        if not items:
            return 0

        def _exec(c):
            imported = 0
            for item in items:
                if not overwrite and self.get_skill_raw(item["id"], conn=c) is not None:
                    continue
                self.upsert_skill(item, conn=c)
                imported += 1
            return imported

        return self._run_write(conn, _exec)


def default_db() -> StateDB:
    """Return the shared production StateDB singleton (lazy, never touches disk on creation)."""
    global _DEFAULT_DB
    if _DEFAULT_DB is None:
        with _DEFAULT_DB_LOCK:
            if _DEFAULT_DB is None:
                _DEFAULT_DB = StateDB(DEFAULT_DB_PATH, enforce_cross_store_fks=True)
    return _DEFAULT_DB


def migrate_data_dir(
    data_dir: Path | str,
    *,
    db_path: Path | str | None = None,
    remove_migrated_json: bool = False,
) -> dict:
    """Deterministically migrate legacy JSON stores in data_dir into unified SQLite StateDB.

    Imports in foreign-key dependency order (projects -> group_rooms -> remaining tables),
    verifies PRAGMA foreign_key_check == [] and exact per-record parity, and only removes
    migrated JSON record files when remove_migrated_json=True and parity passes.
    """
    base = Path(data_dir)
    validate_no_symlink(base)
    target = Path(db_path) if db_path is not None else (base / "modeldesk.sqlite3")
    db = StateDB(target, enforce_cross_store_fks=True)

    migrated_files: list[Path] = []
    skipped: dict[str, list[str]] = {
        "projects": [],
        "platform_resources": [],
        "group_rooms": [],
        "todo_tasks": [],
        "workbench_jobs": [],
        "group_tasks": [],
        "muse_tasks": [],
        "skills": [],
    }

    expected_projects: dict[str, dict] = {}
    expected_platform: dict[tuple[str, str], dict] = {}
    expected_rooms: dict[str, dict] = {}
    expected_todos: dict[str, dict] = {}
    expected_todo_meta: dict[tuple[str, str], dict] = {}
    expected_jobs: dict[str, dict] = {}
    expected_group_tasks: dict[str, dict] = {}
    expected_muse_tasks: dict[str, dict] = {}
    expected_skills: dict[str, dict] = {}

    # 1. Projects (projects/registry.json — never projects/snapshots/*.json)
    proj_file = base / "projects" / "registry.json"
    if proj_file.is_symlink() or (base / "projects").is_symlink():
        skipped["projects"].append(str(proj_file))
    elif proj_file.is_file():
        raw_projects = json.loads(proj_file.read_text(encoding="utf-8"))
        if not isinstance(raw_projects, dict):
            raise ValueError("projects/registry.json must be a JSON object")
        for key, item in sorted(raw_projects.items()):
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] == key:
                expected_projects[key] = item
            else:
                skipped["projects"].append(str(key))
        if not skipped["projects"]:
            migrated_files.append(proj_file)

    # 2. Group rooms (groups/*.json)
    groups_dir = base / "groups"
    if groups_dir.is_symlink():
        skipped["group_rooms"].append(str(groups_dir))
    elif groups_dir.is_dir():
        for path in sorted(groups_dir.glob("*.json")):
            if path.is_symlink():
                skipped["group_rooms"].append(str(path))
                continue
            try:
                room = json.loads(path.read_text(encoding="utf-8"))
                if (
                    not isinstance(room, dict)
                    or str(uuid.UUID(str(room.get("id")))) != path.stem
                    or room.get("schema_version") != 1
                    or not isinstance(room.get("team_snapshot"), dict)
                ):
                    skipped["group_rooms"].append(str(path))
                    continue
                expected_rooms[room["id"]] = room
                migrated_files.append(path)
            except (ValueError, TypeError, KeyError, OSError):
                skipped["group_rooms"].append(str(path))

    # 3. Platform resources (platform/resources.json — never platform/native-memory/)
    plat_file = base / "platform" / "resources.json"
    if plat_file.is_symlink() or (base / "platform").is_symlink():
        skipped["platform_resources"].append(str(plat_file))
    elif plat_file.is_file():
        raw_plat = json.loads(plat_file.read_text(encoding="utf-8"))
        if not isinstance(raw_plat, dict):
            raise ValueError("platform/resources.json must be a JSON object")
        for kind in PLATFORM_KINDS:
            bucket = raw_plat.get(kind, {})
            if not isinstance(bucket, dict):
                skipped["platform_resources"].append(kind)
                continue
            for key, item in sorted(bucket.items()):
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] == key:
                    expected_platform[(kind, key)] = item
                else:
                    skipped["platform_resources"].append(f"{kind}:{key}")
        if not skipped["platform_resources"]:
            migrated_files.append(plat_file)

    # 4. Todo board (todo/board.json)
    todo_file = base / "todo" / "board.json"
    if todo_file.is_symlink() or (base / "todo").is_symlink():
        skipped["todo_tasks"].append(str(todo_file))
    elif todo_file.is_file():
        raw_todo = json.loads(todo_file.read_text(encoding="utf-8"))
        if not isinstance(raw_todo, dict) or not isinstance(raw_todo.get("tasks"), list):
            raise ValueError("todo/board.json must be a JSON object with a tasks list")
        for idx, item in enumerate(raw_todo["tasks"]):
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                normalized = _normalize_todo_task(item)
                expected_todos[normalized["id"]] = normalized
            else:
                skipped["todo_tasks"].append(f"task[{idx}]")
        for task_id, record in sorted((raw_todo.get("manual_creations") or {}).items()):
            if task_id in expected_todos and isinstance(record, dict):
                expected_todo_meta[("manual_creation", task_id)] = record
        for task_id, event in sorted((raw_todo.get("manual_status_events") or {}).items()):
            if task_id in expected_todos and isinstance(event, dict):
                expected_todo_meta[("manual_status_event", task_id)] = event
        if not skipped["todo_tasks"]:
            migrated_files.append(todo_file)

    # 5. Workbench jobs (workbench/*.json — never .worker.lock, attachment-inputs/, etc.)
    wb_dir = base / "workbench"
    if wb_dir.is_symlink():
        skipped["workbench_jobs"].append(str(wb_dir))
    elif wb_dir.is_dir():
        for path in sorted(wb_dir.glob("*.json")):
            if path.is_symlink():
                skipped["workbench_jobs"].append(str(path))
                continue
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or str(uuid.UUID(str(job.get("id")))) != path.stem:
                    skipped["workbench_jobs"].append(str(path))
                    continue
                job.pop("_last_delivery_emit", None)
                expected_jobs[job["id"]] = job
                migrated_files.append(path)
            except (ValueError, TypeError, KeyError, OSError):
                skipped["workbench_jobs"].append(str(path))

    # 6. Group tasks (group-tasks/*.json — never workspaces/)
    gt_dir = base / "group-tasks"
    if gt_dir.is_symlink():
        skipped["group_tasks"].append(str(gt_dir))
    elif gt_dir.is_dir():
        for path in sorted(gt_dir.glob("*.json")):
            if path.is_symlink():
                skipped["group_tasks"].append(str(path))
                continue
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(item, dict) or str(uuid.UUID(str(item.get("id")))) != path.stem:
                    skipped["group_tasks"].append(str(path))
                    continue
                expected_group_tasks[item["id"]] = item
                migrated_files.append(path)
            except (ValueError, TypeError, KeyError, OSError):
                skipped["group_tasks"].append(str(path))

    # 7. Muse tasks (muse/*.json)
    muse_dir = base / "muse"
    if muse_dir.is_symlink():
        skipped["muse_tasks"].append(str(muse_dir))
    elif muse_dir.is_dir():
        for path in sorted(muse_dir.glob("*.json")):
            if path.is_symlink():
                skipped["muse_tasks"].append(str(path))
                continue
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(task, dict) or str(uuid.UUID(str(task.get("id")))) != path.stem:
                    skipped["muse_tasks"].append(str(path))
                    continue
                expected_muse_tasks[task["id"]] = task
                migrated_files.append(path)
            except (ValueError, TypeError, KeyError, OSError):
                skipped["muse_tasks"].append(str(path))

    # 8. Skills (skills/*/manifest.json — never skills/*/reference/)
    skills_dir = base / "skills"
    if skills_dir.is_symlink():
        skipped["skills"].append(str(skills_dir))
    elif skills_dir.is_dir():
        for folder in sorted(skills_dir.iterdir()):
            if not folder.is_dir() or folder.is_symlink() or not SKILL_ID_PATTERN.fullmatch(folder.name):
                continue
            manifest = folder / "manifest.json"
            if manifest.is_symlink():
                skipped["skills"].append(str(manifest))
                continue
            if not manifest.is_file():
                continue
            try:
                skill = json.loads(manifest.read_text(encoding="utf-8"))
                if (
                    not isinstance(skill, dict)
                    or skill.get("id") != folder.name
                    or not isinstance(skill.get("instructions"), str)
                    or hashlib.sha256(skill["instructions"].encode()).hexdigest() != skill.get("sha256")
                ):
                    skipped["skills"].append(str(manifest))
                    continue
                expected_skills[skill["id"]] = skill
                migrated_files.append(manifest)
            except (ValueError, TypeError, KeyError, OSError):
                skipped["skills"].append(str(manifest))

    # Write all records in strict FK order inside one atomic transaction.
    with db.connect(write=True) as conn:
        for item in expected_projects.values():
            db.upsert_project(item, conn=conn)
        for room in expected_rooms.values():
            db.upsert_group_room(room, conn=conn)
        for (kind, _), item in expected_platform.items():
            db.upsert_platform_resource(kind, item, conn=conn)
        for task in expected_todos.values():
            db.upsert_todo_task(task, conn=conn)
        for (ns, task_id), meta_payload in expected_todo_meta.items():
            ts = str(meta_payload.get("changed_at") or _now_iso())
            db.upsert_todo_meta(ns, task_id, meta_payload, ts, conn=conn)
        for job in expected_jobs.values():
            db.upsert_workbench_job(job, conn=conn)
        for item in expected_group_tasks.values():
            db.upsert_group_task(item, conn=conn)
        for task in expected_muse_tasks.values():
            db.upsert_muse_task(task, conn=conn)
        for skill in expected_skills.values():
            db.upsert_skill(skill, conn=conn)

        fk_rows = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
        if fk_rows:
            raise ValueError(f"Foreign key check failed during migration: {fk_rows}")

    # Independent read-back parity verification on a fresh connection.
    parity_ok = True
    with db.connect(write=False) as conn:
        fk_errors = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
        if fk_errors:
            parity_ok = False
        stored_projects = db.list_projects(conn=conn)
        for pid, expected in expected_projects.items():
            if stored_projects.get(pid) != expected:
                parity_ok = False
        stored_rooms = {rid: json.loads(raw) for rid, raw in db.list_group_rooms_raw(conn=conn)}
        for rid, expected in expected_rooms.items():
            if stored_rooms.get(rid) != expected:
                parity_ok = False
        stored_platform = db.list_platform_resources(conn=conn)
        for (kind, rid), expected in expected_platform.items():
            if stored_platform.get(kind, {}).get(rid) != expected:
                parity_ok = False
        stored_todos = {t["id"]: t for t in db.list_todo_tasks(include_archived=True, conn=conn)}
        for tid, expected in expected_todos.items():
            if stored_todos.get(tid) != expected:
                parity_ok = False
        stored_jobs = {jid: json.loads(raw) for jid, raw in db.list_workbench_jobs_raw(conn=conn)}
        for jid, expected in expected_jobs.items():
            if stored_jobs.get(jid) != expected:
                parity_ok = False
        stored_gt = {tid: json.loads(raw) for tid, raw in db.list_group_tasks_raw(conn=conn)}
        for tid, expected in expected_group_tasks.items():
            if stored_gt.get(tid) != expected:
                parity_ok = False
        stored_muse = {tid: json.loads(raw) for tid, raw in db.list_muse_tasks_raw(conn=conn)}
        for tid, expected in expected_muse_tasks.items():
            if stored_muse.get(tid) != expected:
                parity_ok = False
        stored_skills = {sid: json.loads(raw) for sid, _, raw in db.list_skills_raw(conn=conn)}
        for sid, expected in expected_skills.items():
            if stored_skills.get(sid) != expected:
                parity_ok = False

    if not parity_ok:
        raise ValueError("Migration parity verification failed; legacy JSON files preserved untouched")

    removed_files: list[str] = []
    if remove_migrated_json and parity_ok and not fk_errors:
        for path in migrated_files:
            if path.is_file() and not path.is_symlink():
                path.unlink()
                removed_files.append(str(path.relative_to(base)))

    return {
        "db_path": str(target),
        "counts": {
            "projects": len(expected_projects),
            "platform_resources": len(expected_platform),
            "group_rooms": len(expected_rooms),
            "todo_tasks": len(expected_todos),
            "workbench_jobs": len(expected_jobs),
            "group_tasks": len(expected_group_tasks),
            "muse_tasks": len(expected_muse_tasks),
            "skills": len(expected_skills),
        },
        "skipped": skipped,
        "foreign_key_errors": fk_errors,
        "parity_ok": parity_ok,
        "removed_files": removed_files,
    }
