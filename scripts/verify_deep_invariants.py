#!/usr/bin/env python3
"""Read-only deep invariant auditor and in-process replay benchmark for ModelDesk.

Verifies five structural invariants without mutating anything under data/:
  (a) 0 unprojected complete-vs-partial/blocked contradictions via public_job_summary
      across live workbench jobs (data/modeldesk.sqlite3 when present, else data/workbench/*.json);
  (b) 0 active duplicate/contradicting child-run Todo cards after in-memory/scratch
      repair_workbench_delivery_cards simulation;
  (c) SQLite WAL + PRAGMA foreign_key_check clean + orphan FK rejection across StateDB
      (modeldesk.sqlite3), RoutineStore, FeishuStore, and RemoteStore;
  (d) list_jobs() serialized payload over live workbench jobs < 200 KB with 0 _-keys;
  (e) SQLite WAL/DB checkpoint bytes written / final job bytes < 3.0x when replaying
      a 58-event delivery run.

Usage:
    .venv/bin/python scripts/verify_deep_invariants.py
    .venv/bin/python scripts/verify_deep_invariants.py --json
"""
import asyncio
import copy
import json
import shutil
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend import group_delivery, todo_board, workbench
from backend.feishu_store import FeishuStore
from backend.remote_access import RemoteStore
from backend.routine_store import RoutineStore
from backend.state_db import StateDB

DATA_DIR = REPO_ROOT / "data"
MAX_LIST_JOBS_BYTES = 200 * 1024
MAX_WRITE_AMPLIFICATION = 3.0


def _copy_sqlite_bundle(src_db: Path, dst_db: Path) -> None:
    """Copy a SQLite DB and any WAL/SHM sidecars into scratch without touching src."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_db, dst_db)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(src_db) + suffix)
        if sidecar.is_file() and not sidecar.is_symlink():
            shutil.copy2(sidecar, Path(str(dst_db) + suffix))


def _load_json_dir(directory: Path) -> dict[str, dict]:
    records: dict[str, dict] = {}
    if not directory.is_dir():
        return records
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("id"), str) and payload["id"]:
            records[payload["id"]] = payload
    return records


def _load_live_state() -> tuple[dict[str, dict], list[dict], dict[str, dict], dict[str, dict], str]:
    """Read live state from data/modeldesk.sqlite3 when present, else legacy JSON dirs."""
    db_src = DATA_DIR / "modeldesk.sqlite3"
    if db_src.is_file() and not db_src.is_symlink():
        with tempfile.TemporaryDirectory(prefix="verify_live_read_") as tmp:
            dst = Path(tmp) / "modeldesk.sqlite3"
            _copy_sqlite_bundle(db_src, dst)
            db = StateDB(dst, enforce_cross_store_fks=True)
            jobs = {item["id"]: item for item in db.list_workbench_jobs() if isinstance(item.get("id"), str)}
            tasks = db.list_todo_tasks(include_archived=True)
            group_records = {item["id"]: item for item in db.list_group_tasks() if isinstance(item.get("id"), str)}
            muse_records = {item["id"]: item for item in db.list_muse_tasks() if isinstance(item.get("id"), str)}
        return jobs, tasks, group_records, muse_records, "sqlite"

    jobs = _load_json_dir(DATA_DIR / "workbench")
    board_src = DATA_DIR / "todo" / "board.json"
    if board_src.is_file() and not board_src.is_symlink():
        raw_board = json.loads(board_src.read_text(encoding="utf-8"))
        tasks = raw_board.get("tasks", [])
    else:
        tasks = []
    group_records = _load_json_dir(DATA_DIR / "group-tasks")
    muse_records = _load_json_dir(DATA_DIR / "muse")
    return jobs, tasks, group_records, muse_records, "json"


def _count_underscore_keys(value) -> int:
    count = 0
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).startswith("_"):
                count += 1
            count += _count_underscore_keys(item)
    elif isinstance(value, list):
        for item in value:
            count += _count_underscore_keys(item)
    return count


def _is_raw_outcome_contradiction(job: dict) -> bool:
    if job.get("status") != "complete":
        return False
    result = job.get("result")
    if not isinstance(result, dict):
        return False
    delivery = result.get("delivery")
    if isinstance(delivery, dict):
        delivery_status = delivery.get("status")
        validation = delivery.get("validation")
        validation_status = validation.get("status") if isinstance(validation, dict) else None
        if delivery_status in {"blocked", "partial", "planning", "working", "assembling"}:
            return True
        if validation_status in {"needs_revision", "unavailable"}:
            return True
    return bool(result.get("partial_failure") or result.get("partial"))


def _expected_outcome(job: dict) -> str:
    return workbench.canonical_outcome_status(job)


def verify_outcome_projection(jobs: dict[str, dict]) -> dict:
    raw_contradictions = 0
    unprojected_contradictions = 0
    schema_missing = 0
    for job in jobs.values():
        if _is_raw_outcome_contradiction(job):
            raw_contradictions += 1
        summary = workbench.public_job_summary(job)
        if summary.get("schema_version") != 1:
            schema_missing += 1
        outcome = summary.get("outcome_status")
        if outcome != _expected_outcome(job):
            unprojected_contradictions += 1
            continue
        if _is_raw_outcome_contradiction(job) and outcome == "complete":
            unprojected_contradictions += 1
    passed = unprojected_contradictions == 0 and schema_missing == 0
    return {
        "ok": passed,
        "jobs_scanned": len(jobs),
        "before_raw_contradictions": raw_contradictions,
        "after_unprojected_contradictions": unprojected_contradictions,
        "schema_missing": schema_missing,
    }


def _active_child_cards(tasks: list[dict], jobs: dict[str, dict], group_records: dict[str, dict], muse_records: dict[str, dict]) -> list[str]:
    found = []
    for task in tasks:
        if task.get("archived"):
            continue
        source = task.get("external_source") or {}
        platform = source.get("platform")
        task_id = source.get("task_id")
        if platform == "group":
            record = group_records.get(task_id) or {}
            parent = record.get("parent_job_id")
            ref = task.get("result_ref") if isinstance(task.get("result_ref"), dict) else {}
            if parent and (parent in jobs or ref.get("source_run_id") in jobs):
                found.append(f"group:{task_id}")
        elif platform == "muse":
            record = muse_records.get(task_id) or {}
            parent = record.get("parent_job_id")
            if parent and parent in jobs:
                found.append(f"muse:{task_id}")
    return found


def _active_standalone_cards(tasks: list[dict], group_records: dict[str, dict], muse_records: dict[str, dict]) -> set[str]:
    found = set()
    for task in tasks:
        if task.get("archived"):
            continue
        source = task.get("external_source") or {}
        platform = source.get("platform")
        task_id = source.get("task_id")
        if platform == "group" and not (group_records.get(task_id) or {}).get("parent_job_id"):
            found.add(f"group:{task_id}")
        elif platform == "muse" and not (muse_records.get(task_id) or {}).get("parent_job_id"):
            found.add(f"muse:{task_id}")
    return found


def verify_todo_dedup(
    jobs: dict[str, dict],
    before_tasks: list[dict],
    group_records: dict[str, dict],
    muse_records: dict[str, dict],
) -> dict:
    before_child = _active_child_cards(before_tasks, jobs, group_records, muse_records)
    before_standalone = _active_standalone_cards(before_tasks, group_records, muse_records)

    with tempfile.TemporaryDirectory(prefix="verify_todo_dedup_") as tmp:
        scratch_dir = Path(tmp) / "todo"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        scratch_board = scratch_dir / "board.json"
        scratch_db = StateDB(scratch_board.with_suffix(".sqlite3"), enforce_cross_store_fks=False)
        with scratch_db.connect(write=True) as conn:
            for task in before_tasks:
                scratch_db.upsert_todo_task(task, conn=conn)
            for item in group_records.values():
                scratch_db.upsert_group_task(item, conn=conn)
            for item in muse_records.values():
                scratch_db.upsert_muse_task(item, conn=conn)
        with (
            patch.object(todo_board, "DATA_DIR", scratch_dir),
            patch.object(todo_board, "BOARD_FILE", scratch_board),
            patch.object(todo_board, "_cache", None),
            patch.object(todo_board, "GROUP_TASKS_DIR", Path(tmp) / "empty-group-tasks"),
            patch.object(todo_board, "MUSE_TASKS_DIR", Path(tmp) / "empty-muse"),
        ):
            todo_board.repair_workbench_delivery_cards(jobs)
            repaired_once = todo_board._db().list_todo_tasks(include_archived=True)
            # Second pass must be idempotent.
            todo_board.repair_workbench_delivery_cards(jobs)
            repaired_twice = todo_board._db().list_todo_tasks(include_archived=True)

    after_child = _active_child_cards(repaired_once, jobs, group_records, muse_records)
    after_standalone = _active_standalone_cards(repaired_once, group_records, muse_records)
    preserved_total = len(repaired_once) == len(before_tasks)
    preserved_standalone = before_standalone == after_standalone
    idempotent = repaired_once == repaired_twice
    passed = len(after_child) == 0 and preserved_total and preserved_standalone and idempotent
    return {
        "ok": passed,
        "total_cards": len(before_tasks),
        "before_active_child_cards": len(before_child),
        "after_active_child_cards": len(after_child),
        "standalone_cards_preserved": len(after_standalone),
        "non_destructive": preserved_total,
        "idempotent": idempotent,
    }


def _check_store_pragmas(conn: sqlite3.Connection) -> tuple[str, int, int]:
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    fk_errors = len(conn.execute("PRAGMA foreign_key_check").fetchall())
    return journal_mode, foreign_keys, fk_errors


def _verify_state_db_orphan_rejection(db: StateDB) -> bool:
    ts = "2026-12-02T00:00:00+00:00"
    orphan_project = str(uuid.uuid4())
    orphan_room = str(uuid.uuid4())
    rejected = 0
    for op in (
        lambda: db.upsert_group_room({
            "id": str(uuid.uuid4()), "project_id": orphan_project, "team_id": str(uuid.uuid4()),
            "title": "Orphan room", "updated_at": ts,
        }),
        lambda: db.upsert_todo_task({
            "id": str(uuid.uuid4()), "project_id": orphan_project, "room_id": None,
            "status": "todo", "position": 0, "archived": False, "updated_at": ts,
        }),
        lambda: db.upsert_todo_task({
            "id": str(uuid.uuid4()), "project_id": None, "room_id": orphan_room,
            "status": "todo", "position": 0, "archived": False, "updated_at": ts,
        }),
        lambda: db.upsert_workbench_job({
            "id": str(uuid.uuid4()), "project_id": orphan_project, "mode": "chat",
            "status": "queued", "created_at": ts, "updated_at": ts,
        }),
    ):
        try:
            op()
        except sqlite3.IntegrityError:
            rejected += 1
    return rejected == 4


def verify_sqlite_stores() -> dict:
    results = {}
    all_ok = True
    with tempfile.TemporaryDirectory(prefix="verify_sqlite_") as tmp:
        root = Path(tmp)

        # 0. Fresh StateDB (modeldesk.sqlite3) + WAL + FK + orphan FK rejection
        s_fresh = StateDB(root / "fresh_modeldesk.sqlite3", enforce_cross_store_fks=True)
        ts = "2026-12-02T00:00:00+00:00"
        pid, rid = str(uuid.uuid4()), str(uuid.uuid4())
        s_fresh.upsert_project({"id": pid, "name": "Audit", "path": str(root), "managed": True, "updated_at": ts})
        s_fresh.upsert_group_room({
            "id": rid, "project_id": pid, "team_id": str(uuid.uuid4()),
            "title": "Audit room", "schema_version": 1, "team_snapshot": {"members": []},
            "created_at": ts, "updated_at": ts,
        })
        s_fresh.upsert_todo_task({
            "id": str(uuid.uuid4()), "project_id": pid, "room_id": rid,
            "status": "todo", "position": 0, "archived": False, "updated_at": ts,
        })
        with s_fresh.connect(write=False) as conn:
            jm, fk, fkc = _check_store_pragmas(conn)
        fk_enforced = _verify_state_db_orphan_rejection(s_fresh)
        ok = jm == "wal" and fk == 1 and fkc == 0 and fk_enforced
        all_ok = all_ok and ok
        results["state_db_fresh"] = {
            "ok": ok, "journal_mode": jm, "foreign_keys": fk,
            "fk_violations": fkc, "fk_enforced": fk_enforced,
        }

        # 1. Fresh RoutineStore + FK enforcement check
        r_fresh = RoutineStore(root / "fresh_routines.sqlite3")
        r_fresh.create(
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            {"name": "Audit routine", "goal": "Verify WAL and FK"},
            "rev-1",
            str(uuid.uuid4()),
            now=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        with r_fresh._connect() as conn:
            jm, fk, fkc = _check_store_pragmas(conn)
        fk_enforced = False
        try:
            with r_fresh._connect(write=True) as conn:
                conn.execute(
                    """INSERT INTO routine_occurrences
                       (id, routine_id, project_id, room_id, occurrence_key, kind, created_at,
                        scheduled_at, updated_at, spec, team_revision, routine_revision, status)
                       VALUES (?, ?, '', ?, 'manual:orphan', 'manual', '2026-01-01T00:00:00+00:00',
                               '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '{}', 'rev', 1, 'pending')""",
                    (str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())),
                )
        except sqlite3.IntegrityError:
            fk_enforced = True
        ok = jm == "wal" and fk == 1 and fkc == 0 and fk_enforced
        all_ok = all_ok and ok
        results["routine_store_fresh"] = {"ok": ok, "journal_mode": jm, "foreign_keys": fk, "fk_violations": fkc, "fk_enforced": fk_enforced}

        # 2. Fresh FeishuStore (+ read-only observed_chat_types)
        f_fresh = FeishuStore(root / "fresh_feishu")
        with f_fresh.db() as conn:
            jm, fk, fkc = _check_store_pragmas(conn)
        ro_map = f_fresh.observed_chat_types("cli_test", ["oc_test"])
        ok = jm == "wal" and fk == 1 and fkc == 0 and ro_map == {}
        all_ok = all_ok and ok
        results["feishu_store_fresh"] = {"ok": ok, "journal_mode": jm, "foreign_keys": fk, "fk_violations": fkc}

        # 3. Fresh RemoteStore
        rm_fresh = RemoteStore(root / "fresh_remote")
        with rm_fresh.db() as conn:
            jm, fk, fkc = _check_store_pragmas(conn)
        ok = jm == "wal" and fk == 1 and fkc == 0
        all_ok = all_ok and ok
        results["remote_store_fresh"] = {"ok": ok, "journal_mode": jm, "foreign_keys": fk, "fk_violations": fkc}

        # 4. Read-only copies of real data/*.sqlite3 opened through each store
        for label, src, opener in [
            ("state_db_data_copy", DATA_DIR / "modeldesk.sqlite3", "state_db"),
            ("routine_store_data_copy", DATA_DIR / "routines.sqlite3", "routine"),
            ("feishu_store_data_copy", DATA_DIR / "feishu" / "receipts.sqlite3", "feishu"),
            ("remote_store_data_copy", DATA_DIR / "remote-access" / "auth.sqlite3", "remote"),
        ]:
            if not src.is_file() or src.is_symlink():
                continue
            fk_enforced_copy = None
            if opener == "state_db":
                dst = root / "copy_modeldesk.sqlite3"
                _copy_sqlite_bundle(src, dst)
                store = StateDB(dst, enforce_cross_store_fks=True)
                with store.connect(write=False) as conn:
                    jm, fk, fkc = _check_store_pragmas(conn)
                fk_enforced_copy = _verify_state_db_orphan_rejection(store)
            elif opener == "routine":
                dst = root / "copy_routines.sqlite3"
                _copy_sqlite_bundle(src, dst)
                store = RoutineStore(dst)
                with store._connect() as conn:
                    jm, fk, fkc = _check_store_pragmas(conn)
            elif opener == "feishu":
                sub = root / "copy_feishu"
                _copy_sqlite_bundle(src, sub / "receipts.sqlite3")
                store = FeishuStore(sub)
                with store.db() as conn:
                    jm, fk, fkc = _check_store_pragmas(conn)
            else:
                sub = root / "copy_remote"
                _copy_sqlite_bundle(src, sub / "auth.sqlite3")
                store = RemoteStore(sub)
                with store.db() as conn:
                    jm, fk, fkc = _check_store_pragmas(conn)
            ok = jm == "wal" and fk == 1 and fkc == 0 and (fk_enforced_copy is not False)
            all_ok = all_ok and ok
            entry = {"ok": ok, "journal_mode": jm, "foreign_keys": fk, "fk_violations": fkc}
            if fk_enforced_copy is not None:
                entry["fk_enforced"] = fk_enforced_copy
            results[label] = entry

    return {"ok": all_ok, "stores": results}


def verify_list_jobs_payload(jobs: dict[str, dict]) -> dict:
    sorted_jobs = sorted(jobs.values(), key=lambda item: item.get("created_at", ""), reverse=True)[:100]
    raw_before = [{k: v for k, v in job.items() if k not in {"events", "result"}} for job in sorted_jobs]
    before_bytes = len(json.dumps(raw_before, ensure_ascii=False).encode("utf-8"))
    before_underscore = _count_underscore_keys(raw_before)

    with tempfile.TemporaryDirectory(prefix="verify_list_jobs_") as tmp:
        scratch = workbench.JobManager(Path(tmp) / "workbench")
        scratch.jobs = copy.deepcopy(jobs)
        with patch.object(workbench, "manager", scratch):
            listed = asyncio.run(workbench.list_jobs())
            # Also verify get_job strips _-keys without mutating in-memory resume snapshots.
            snapshot_job = next(
                (j for j in scratch.jobs.values() if any(str(k).startswith("_") for k in j)),
                None,
            )
            get_job_underscore = 0
            in_memory_preserved = True
            if snapshot_job is not None:
                before_internal = {k: copy.deepcopy(v) for k, v in snapshot_job.items() if str(k).startswith("_")}
                fetched = asyncio.run(workbench.get_job(snapshot_job["id"]))
                get_job_underscore = _count_underscore_keys(fetched)
                after_internal = {k: v for k, v in scratch.jobs[snapshot_job["id"]].items() if str(k).startswith("_")}
                in_memory_preserved = before_internal == after_internal

    after_bytes = len(json.dumps(listed, ensure_ascii=False).encode("utf-8"))
    after_underscore = _count_underscore_keys(listed)
    passed = (
        after_bytes < MAX_LIST_JOBS_BYTES
        and after_underscore == 0
        and get_job_underscore == 0
        and in_memory_preserved
    )
    return {
        "ok": passed,
        "jobs_returned": len(listed),
        "before_bytes": before_bytes,
        "before_kb": round(before_bytes / 1024, 1),
        "before_underscore_keys": before_underscore,
        "after_bytes": after_bytes,
        "after_kb": round(after_bytes / 1024, 1),
        "after_underscore_keys": after_underscore,
        "get_job_underscore_keys": get_job_underscore,
        "in_memory_internal_keys_preserved": in_memory_preserved,
    }


def _build_58_event_snapshots(jobs: dict[str, dict]) -> tuple[list[dict], str]:
    """Use a real 58-delivery-event run from live workbench if present; else build a realistic 58-event run."""
    candidates = []
    for job in jobs.values():
        del_events = [e for e in job.get("events", []) if isinstance(e, dict) and e.get("type") == "delivery" and isinstance(e.get("delivery"), dict)]
        if len(del_events) == 58:
            candidates.append((len(json.dumps(del_events, ensure_ascii=False)), job["id"], del_events))
    if candidates:
        candidates.sort(reverse=True)
        _, source_id, del_events = candidates[0]
        # Reconstruct full delivery snapshots at each tick (works whether stored events are full or delta).
        snapshots = []
        acc = {}
        for event in del_events:
            acc = {**acc, **copy.deepcopy(event["delivery"])}
            snapshots.append(copy.deepcopy(acc))
        # Ensure only the final snapshot is terminal so this models a single 58-event delivery run.
        for snap in snapshots[:-1]:
            if snap.get("status") in {"complete", "partial", "blocked"}:
                snap["status"] = "working"
        if snapshots[-1].get("status") not in {"complete", "partial", "blocked"}:
            snapshots[-1]["status"] = "complete"
        return snapshots, f"workbench/{source_id[:8]}"

    # Fallback synthetic 58-event delivery run
    snapshots = []
    delivery = {
        "status": "planning",
        "title": "深度研究交付报告",
        "content": "",
        "model": "gpt-6.1-sol",
        "steps": [],
        "limitations": [],
        "sources": [],
        "media": [],
        "media_tasks": [],
        "versions": [],
        "reviews": [],
        "workflow": {"revision": 1, "elapsed_seconds": 0, "budget_seconds": 1200, "resume_count": 0},
    }
    snapshots.append(copy.deepcopy(delivery))
    delivery["status"] = "working"
    for index in range(1, 57):
        delivery["workflow"]["revision"] = index + 1
        delivery["workflow"]["elapsed_seconds"] = index * 5
        if index <= 12:
            delivery["steps"].append({
                "id": f"step-{index}",
                "member_id": f"member-{index % 3}",
                "status": "complete",
                "output": f"步骤 {index} 完整执行输出：" + ("真实调研记录与数据证据。" * 180),
            })
        elif index <= 28:
            delivery["media_tasks"].append({
                "slot_id": f"img-{index}",
                "status": "complete",
                "prompt": f"第 {index} 张配图说明 " * 20,
            })
        elif index <= 40:
            delivery["media"].append({
                "id": str(uuid.uuid4()),
                "slot_id": f"img-{index}",
                "kind": "image",
                "sha256": f"{index:064x}",
            })
        elif index == 45:
            delivery["status"] = "assembling"
            delivery["content"] = "# 完整交付正文\n\n" + ("这是完整的结构化分析正文内容。" * 400)
            delivery["versions"].append({"number": 1, "content": delivery["content"]})
        elif index == 50:
            delivery["reviews"].append({"status": "passed", "summary": "事实与证据核查通过。" * 30})
            delivery["validation"] = {"status": "passed", "mechanical_checks": [{"id": "body", "met": True}]}
        snapshots.append(copy.deepcopy(delivery))
    delivery["workflow"]["revision"] = 58
    delivery["status"] = "complete"
    snapshots.append(copy.deepcopy(delivery))
    return snapshots, "synthetic-58"


def verify_replay_write_amplification(jobs: dict[str, dict]) -> dict:
    snapshots, fixture_source = _build_58_event_snapshots(jobs)
    assert len(snapshots) == 58

    # Compute unthrottled full-snapshot baseline in memory (exact BEFORE model).
    baseline_events = []
    baseline_job = {
        "schema_version": 1,
        "id": str(uuid.uuid4()),
        "conversation_id": str(uuid.uuid4()),
        "mode": "group",
        "prompt": "58-event delivery replay benchmark",
        "models": ["gpt-6.1-sol"],
        "chairman": "gpt-6.1-sol",
        "rounds": 1,
        "status": "running",
        "created_at": "2026-12-02T00:00:00+00:00",
        "updated_at": "2026-12-02T00:00:00+00:00",
        "result": None,
        "error": None,
        "events": baseline_events,
    }
    baseline_written = 0
    for seq, snap in enumerate(snapshots, 1):
        baseline_job["result"] = {"delivery": snap}
        baseline_events.append({"type": "delivery", "job_id": baseline_job["id"], "seq": seq, "delivery": snap})
        baseline_written += len(json.dumps(baseline_job, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    baseline_final_bytes = len(json.dumps(baseline_job, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    before_amp = baseline_written / baseline_final_bytes

    # Run actual production SQLite code path (group_delivery.progress + JobManager.emit/save) in scratch dir.
    payload_write_sizes: list[int] = []
    sqlite_disk_deltas: list[int] = []

    with tempfile.TemporaryDirectory(prefix="verify_replay_") as tmp:
        mgr = workbench.JobManager(Path(tmp) / "workbench")
        mgr.db.initialize()
        db_path = mgr.db.path
        wal_path = Path(str(db_path) + "-wal")

        def _sqlite_sizes() -> tuple[int, int]:
            return (
                db_path.stat().st_size if db_path.exists() else 0,
                wal_path.stat().st_size if wal_path.exists() else 0,
            )

        real_persist = mgr._persist_job

        def counting_persist(identifier, value):
            db_before, wal_before = _sqlite_sizes()
            payload_bytes = real_persist(identifier, value)
            db_after, wal_after = _sqlite_sizes()
            payload_write_sizes.append(payload_bytes)
            sqlite_disk_deltas.append(max(0, db_after - db_before) + max(0, wal_after - wal_before))
            return payload_bytes

        job_id = str(uuid.uuid4())
        ts = "2026-12-02T00:00:00+00:00"
        job = {
            "schema_version": 1,
            "id": job_id,
            "conversation_id": str(uuid.uuid4()),
            "mode": "group",
            "prompt": "58-event delivery replay benchmark",
            "models": ["gpt-6.1-sol"],
            "chairman": "gpt-6.1-sol",
            "rounds": 1,
            "status": "queued",
            "outcome_status": "queued",
            "created_at": ts,
            "updated_at": ts,
            "result": None,
            "error": None,
            "events": [],
            "group_delivery_mode": "auto",
        }
        mgr.jobs[job_id] = job
        mgr.wakeups[job_id] = asyncio.Event()

        with patch.object(mgr, "_persist_job", side_effect=counting_persist):
            mgr.save(job, sync_board=False)
            job["status"] = "running"
            mgr.emit(job, "started", sync_board=False, mode="group")
            result = {"messages": [], "partial_failure": False}
            for snap in snapshots:
                group_delivery.progress(mgr, job, result, copy.deepcopy(snap))
            job["status"] = "complete"
            job["result"] = result
            mgr.emit(job, "complete", sync_board=False, result=result)

        no_json_dual_write = not (mgr.directory / f"{job_id}.json").exists()
        persisted = mgr.db.get_workbench_job(job_id)
        final_bytes = len(json.dumps(persisted, ensure_ascii=False, allow_nan=False).encode("utf-8"))

    # Verify delta replay fidelity and absence of transient cache key.
    emitted_deliveries = [e["delivery"] for e in persisted["events"] if e.get("type") == "delivery"]
    all_have_status = all(isinstance(d, dict) and "status" in d for d in emitted_deliveries)
    replayed = {}
    for delta in emitted_deliveries:
        replayed = {**replayed, **delta}
    replay_matches = replayed == snapshots[-1]
    no_transient_key = "_last_delivery_emit" not in persisted

    payload_written = sum(payload_write_sizes)
    sqlite_written = sum(sqlite_disk_deltas)
    total_written = max(payload_written, sqlite_written)
    amplification = total_written / final_bytes if final_bytes else 0.0
    passed = (
        len(emitted_deliveries) == 58
        and all_have_status
        and replay_matches
        and no_transient_key
        and no_json_dual_write
        and amplification < MAX_WRITE_AMPLIFICATION
    )
    return {
        "ok": passed,
        "fixture_source": fixture_source,
        "delivery_events": len(emitted_deliveries),
        "before_final_bytes": baseline_final_bytes,
        "before_total_written_bytes": baseline_written,
        "before_amplification": round(before_amp, 2),
        "after_checkpoint_writes": len(payload_write_sizes),
        "after_final_bytes": final_bytes,
        "after_payload_written_bytes": payload_written,
        "after_sqlite_db_wal_written_bytes": sqlite_written,
        "after_total_written_bytes": total_written,
        "after_amplification": round(amplification, 2),
        "delta_replay_matches": replay_matches,
        "all_delivery_events_have_status": all_have_status,
        "no_transient_key_persisted": no_transient_key,
        "no_json_dual_write": no_json_dual_write,
    }


def main() -> int:
    as_json = "--json" in sys.argv
    jobs, todo_tasks, group_records, muse_records, data_source = _load_live_state()
    report = {
        "data_source": data_source,
        "outcome_projection": verify_outcome_projection(jobs),
        "todo_dedup": verify_todo_dedup(jobs, todo_tasks, group_records, muse_records),
        "sqlite_stores": verify_sqlite_stores(),
        "list_jobs_payload": verify_list_jobs_payload(jobs),
        "replay_write_amplification": verify_replay_write_amplification(jobs),
    }
    all_ok = all(section["ok"] for key, section in report.items() if isinstance(section, dict))
    report["ok"] = all_ok

    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"=== ModelDesk Deep Invariants Audit (source={data_source}) ===")
        a = report["outcome_projection"]
        print(
            f"[{'PASS' if a['ok'] else 'FAIL'}] (a) Outcome projection: "
            f"{a['before_raw_contradictions']} raw contradictions -> "
            f"{a['after_unprojected_contradictions']} unprojected across {a['jobs_scanned']} jobs"
        )
        b = report["todo_dedup"]
        print(
            f"[{'PASS' if b['ok'] else 'FAIL'}] (b) Todo child-card dedup: "
            f"{b['before_active_child_cards']} active child cards -> {b['after_active_child_cards']} "
            f"(total={b['total_cards']} non-destructive={b['non_destructive']}, "
            f"standalone_preserved={b['standalone_cards_preserved']}, idempotent={b['idempotent']})"
        )
        c = report["sqlite_stores"]
        store_summary = ", ".join(
            f"{name}={info['journal_mode']}/fk={info['foreign_keys']}/err={info['fk_violations']}"
            + (f"/orphan_rej={info['fk_enforced']}" if "fk_enforced" in info else "")
            for name, info in c["stores"].items()
        )
        print(f"[{'PASS' if c['ok'] else 'FAIL'}] (c) SQLite WAL & FK: {store_summary}")
        d = report["list_jobs_payload"]
        print(
            f"[{'PASS' if d['ok'] else 'FAIL'}] (d) list_jobs() payload: "
            f"{d['before_kb']} KB ({d['before_underscore_keys']} _-keys) -> "
            f"{d['after_kb']} KB ({d['after_underscore_keys']} _-keys, "
            f"get_job _-keys={d['get_job_underscore_keys']}, in_memory_preserved={d['in_memory_internal_keys_preserved']})"
        )
        e = report["replay_write_amplification"]
        print(
            f"[{'PASS' if e['ok'] else 'FAIL'}] (e) 58-event delivery replay ({e['fixture_source']}): "
            f"{e['before_amplification']}x ({e['before_total_written_bytes'] // 1024} KB / {e['before_final_bytes'] // 1024} KB) -> "
            f"{e['after_amplification']}x (sqlite={e['after_sqlite_db_wal_written_bytes'] // 1024} KB, "
            f"payload={e['after_payload_written_bytes'] // 1024} KB / {e['after_final_bytes'] // 1024} KB, "
            f"writes={e['after_checkpoint_writes']}, replay_exact={e['delta_replay_matches']}, no_json={e['no_json_dual_write']})"
        )
        print(f"Overall: {'PASS' if all_ok else 'FAIL'}")

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
