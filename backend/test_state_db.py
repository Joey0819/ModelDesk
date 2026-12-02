"""Comprehensive tests for pure-stdlib StateDB, FK enforcement, safety, and migration."""
import ast
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from backend import (
    group_tasks,
    groups,
    muse_bridge,
    platform_store,
    projects,
    skill_library,
    state_db,
    todo_board,
    workbench,
)
from backend.state_db import DEFAULT_DB_PATH, StateDB, default_db, migrate_data_dir


class StateDBCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="test_state_db_")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_state_db_is_pure_stdlib_leaf(self):
        source = Path(state_db.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("backend"), alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "state_db must have zero relative backend imports")
                self.assertFalse((node.module or "").startswith("backend"), node.module)

    def test_pragmas_permissions_and_lazy_creation(self):
        db_path = self.root / "private_dir" / "modeldesk.sqlite3"
        db = StateDB(db_path, enforce_cross_store_fks=True)
        # Lazy: __init__ and read-only calls on absent DB must not touch disk.
        self.assertFalse(db_path.exists())
        self.assertEqual(db.list_projects(), {})
        self.assertFalse(db_path.exists())

        db.initialize()
        self.assertTrue(db_path.is_file())
        self.assertEqual(db_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(db_path.stat().st_mode & 0o777, 0o600)

        with db.connect(write=True) as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            fk_check = conn.execute("PRAGMA foreign_key_check").fetchall()
        self.assertEqual(journal_mode, "wal")
        self.assertEqual(synchronous, 1)  # NORMAL
        self.assertEqual(foreign_keys, 1)
        self.assertEqual(busy_timeout, 5000)
        self.assertEqual(fk_check, [])

    def test_symlink_rejection_fails_closed(self):
        real_dir = self.root / "real"
        real_dir.mkdir()
        real_file = real_dir / "real.sqlite3"
        real_file.write_bytes(b"")

        # 1. Symlinked DB file
        link_file = self.root / "link.sqlite3"
        link_file.symlink_to(real_file)
        with self.assertRaises(ValueError):
            StateDB(link_file)

        # 2. Symlinked parent directory
        link_dir = self.root / "link_dir"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        with self.assertRaises(ValueError):
            StateDB(link_dir / "state.sqlite3")

        # 3. Symlinked grandparent directory
        with self.assertRaises(ValueError):
            StateDB(link_dir / "nested" / "state.sqlite3")

        # 4. Symlinked WAL sidecar planted after construction
        ok_path = self.root / "safe" / "state.sqlite3"
        db = StateDB(ok_path)
        db.initialize()
        wal_path = Path(str(ok_path) + "-wal")
        if wal_path.exists():
            wal_path.unlink()
        outside_wal = self.root / "outside-wal"
        outside_wal.write_bytes(b"")
        wal_path.symlink_to(outside_wal)
        with self.assertRaises(ValueError):
            with db.connect(write=True):
                pass

    def test_cross_store_fk_enforcement_orphan_rejection_and_upsert_safety(self):
        db = StateDB(self.root / "fk.sqlite3", enforce_cross_store_fks=True)
        project_id = str(uuid.uuid4())
        room_id = str(uuid.uuid4())
        orphan_project = str(uuid.uuid4())
        orphan_room = str(uuid.uuid4())
        ts = "2026-12-02T00:00:00+00:00"

        # Insert valid project + room + children
        db.upsert_project({
            "id": project_id, "name": "P1", "path": str(self.root), "managed": True, "updated_at": ts,
        })
        db.upsert_group_room({
            "id": room_id, "project_id": project_id, "team_id": str(uuid.uuid4()),
            "title": "Room 1", "schema_version": 1, "team_snapshot": {"members": []},
            "created_at": ts, "updated_at": ts,
        })
        plat_id = str(uuid.uuid4())
        todo_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())
        gt_id = str(uuid.uuid4())
        muse_id = str(uuid.uuid4())
        db.upsert_platform_resource("prompts", {"id": plat_id, "project_id": project_id, "archived": False, "updated_at": ts})
        db.upsert_todo_task({"id": todo_id, "project_id": project_id, "room_id": room_id, "status": "todo", "position": 0, "archived": False, "updated_at": ts})
        db.upsert_workbench_job({"id": job_id, "project_id": project_id, "conversation_id": room_id, "mode": "group", "status": "complete", "created_at": ts, "updated_at": ts})
        db.upsert_group_task({"id": gt_id, "project_id": project_id, "room_id": room_id, "status": "complete", "updated_at": ts})
        db.upsert_muse_task({"id": muse_id, "project_id": project_id, "room_id": room_id, "status": "complete", "updated_at": ts})

        # Updating parent project/room via ON CONFLICT DO UPDATE must NOT trigger ON DELETE SET NULL!
        db.upsert_project({
            "id": project_id, "name": "P1-renamed", "path": str(self.root), "managed": True, "updated_at": ts,
        })
        db.upsert_group_room({
            "id": room_id, "project_id": project_id, "team_id": str(uuid.uuid4()),
            "title": "Room 1 renamed", "schema_version": 1, "team_snapshot": {"members": []},
            "created_at": ts, "updated_at": ts,
        })
        with db.connect(write=False) as conn:
            self.assertEqual(conn.execute("SELECT project_id, room_id FROM todo_tasks WHERE id = ?", (todo_id,)).fetchone()[:], (project_id, room_id))
            self.assertEqual(conn.execute("SELECT project_id FROM workbench_jobs WHERE id = ?", (job_id,)).fetchone()[0], project_id)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        # Orphan FKs must be rejected with sqlite3.IntegrityError on EVERY referencing table.
        orphan_ops = [
            lambda: db.upsert_platform_resource("prompts", {"id": str(uuid.uuid4()), "project_id": orphan_project, "archived": False, "updated_at": ts}),
            lambda: db.upsert_group_room({"id": str(uuid.uuid4()), "project_id": orphan_project, "team_id": str(uuid.uuid4()), "title": "Bad", "updated_at": ts}),
            lambda: db.upsert_todo_task({"id": str(uuid.uuid4()), "project_id": orphan_project, "room_id": None, "status": "todo", "position": 0, "archived": False, "updated_at": ts}),
            lambda: db.upsert_todo_task({"id": str(uuid.uuid4()), "project_id": project_id, "room_id": orphan_room, "status": "todo", "position": 0, "archived": False, "updated_at": ts}),
            lambda: db.upsert_workbench_job({"id": str(uuid.uuid4()), "project_id": orphan_project, "mode": "chat", "status": "queued", "created_at": ts, "updated_at": ts}),
            lambda: db.upsert_group_task({"id": str(uuid.uuid4()), "project_id": orphan_project, "room_id": room_id, "status": "queued", "updated_at": ts}),
            lambda: db.upsert_group_task({"id": str(uuid.uuid4()), "project_id": project_id, "room_id": orphan_room, "status": "queued", "updated_at": ts}),
            lambda: db.upsert_muse_task({"id": str(uuid.uuid4()), "project_id": orphan_project, "room_id": room_id, "status": "queued", "updated_at": ts}),
            lambda: db.upsert_muse_task({"id": str(uuid.uuid4()), "project_id": project_id, "room_id": orphan_room, "status": "queued", "updated_at": ts}),
        ]
        for idx, op in enumerate(orphan_ops):
            with self.subTest(case=idx):
                with self.assertRaises(sqlite3.IntegrityError):
                    op()

        # Deleting project sets referencing project_id columns to NULL cleanly.
        self.assertTrue(db.delete_project(project_id))
        with db.connect(write=False) as conn:
            self.assertIsNone(conn.execute("SELECT project_id FROM group_rooms WHERE id = ?", (room_id,)).fetchone()[0])
            self.assertIsNone(conn.execute("SELECT project_id FROM todo_tasks WHERE id = ?", (todo_id,)).fetchone()[0])
            self.assertIsNone(conn.execute("SELECT project_id FROM workbench_jobs WHERE id = ?", (job_id,)).fetchone()[0])
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_atomic_transaction_rollback_and_nan_rejection(self):
        db = StateDB(self.root / "tx.sqlite3", enforce_cross_store_fks=False)
        p1, p2 = str(uuid.uuid4()), str(uuid.uuid4())
        ts = "2026-12-02T00:00:00+00:00"
        with self.assertRaises(RuntimeError):
            with db.connect(write=True) as conn:
                db.upsert_project({"id": p1, "name": "Before fail", "path": "/tmp/a", "managed": False, "updated_at": ts}, conn=conn)
                raise RuntimeError("boom mid-tx")
        self.assertIsNone(db.get_project(p1))

        # NaN rejected via allow_nan=False
        with self.assertRaises(ValueError):
            db.upsert_project({"id": p2, "name": "NaN", "path": "/tmp/b", "managed": False, "updated_at": ts, "score": float("nan")})
        self.assertIsNone(db.get_project(p2))

    def test_migrate_data_dir_round_trip_parity_and_safe_cleanup(self):
        data_dir = self.root / "data"
        ts = "2026-12-02T00:00:00+00:00"
        project_id = str(uuid.uuid4())
        team_id = str(uuid.uuid4())
        room_id = str(uuid.uuid4())
        plat_id = str(uuid.uuid4())
        todo_id = str(uuid.uuid4())
        job_id = str(uuid.uuid4())
        gt_id = str(uuid.uuid4())
        muse_id = str(uuid.uuid4())

        # Populate all 8 legacy JSON stores + preserved non-record artifacts
        (data_dir / "projects" / "snapshots").mkdir(parents=True)
        (data_dir / "projects" / "registry.json").write_text(json.dumps({
            project_id: {"id": project_id, "name": "Demo", "path": str(self.root), "managed": True, "created_at": ts, "updated_at": ts},
        }), encoding="utf-8")
        snapshot_file = data_dir / "projects" / "snapshots" / f"{uuid.uuid4()}.json"
        snapshot_file.write_text('{"keep":"snapshot"}', encoding="utf-8")

        (data_dir / "platform" / "native-memory").mkdir(parents=True)
        (data_dir / "platform" / "resources.json").write_text(json.dumps({
            "prompts": {plat_id: {"id": plat_id, "name": "P", "content": "hi", "project_id": project_id, "archived": False, "updated_at": ts}},
            "knowledge": {}, "memories": {}, "agents": {}, "flows": {}, "mcp": {},
        }), encoding="utf-8")

        (data_dir / "groups").mkdir(parents=True)
        (data_dir / "groups" / f"{room_id}.json").write_text(json.dumps({
            "id": room_id, "schema_version": 1, "project_id": project_id, "team_id": team_id,
            "title": "Main Room", "team_snapshot": {"id": team_id, "project_id": project_id, "members": []},
            "created_at": ts, "updated_at": ts,
        }), encoding="utf-8")
        corrupt_room = data_dir / "groups" / f"{uuid.uuid4()}.json"
        corrupt_room.write_text("{broken json", encoding="utf-8")

        (data_dir / "todo").mkdir(parents=True)
        (data_dir / "todo" / "board.json").write_text(json.dumps({
            "schema_version": 2,
            "tasks": [{
                "id": todo_id, "title": "Ship SQLite", "status": "doing", "status_mode": "manual",
                "position": 0, "project_id": project_id, "room_id": room_id, "archived": False,
                "external_source": None, "created_at": ts, "updated_at": ts,
            }],
            "manual_creations": {todo_id: {"request_sha256": "a" * 64}},
            "manual_status_events": {todo_id: {"id": todo_id, "status": "doing", "changed_at": ts}},
        }), encoding="utf-8")

        (data_dir / "workbench" / "attachment-inputs").mkdir(parents=True)
        (data_dir / "workbench" / ".worker.lock").write_text("12345", encoding="utf-8")
        (data_dir / "workbench" / "attachment-inputs" / "keep.txt").write_text("asset", encoding="utf-8")
        (data_dir / "workbench" / f"{job_id}.json").write_text(json.dumps({
            "schema_version": 1, "id": job_id, "project_id": project_id, "conversation_id": room_id,
            "mode": "group", "status": "complete", "created_at": ts, "updated_at": ts,
            "result": {"delivery": {"status": "partial"}}, "_last_delivery_emit": {"transient": True},
        }), encoding="utf-8")

        (data_dir / "group-tasks" / "workspaces").mkdir(parents=True)
        (data_dir / "group-tasks" / f"{gt_id}.json").write_text(json.dumps({
            "schema_version": 1, "id": gt_id, "project_id": project_id, "room_id": room_id,
            "parent_job_id": job_id, "status": "complete", "updated_at": ts,
        }), encoding="utf-8")

        (data_dir / "muse").mkdir(parents=True)
        (data_dir / "muse" / f"{muse_id}.json").write_text(json.dumps({
            "schema_version": 1, "id": muse_id, "project_id": project_id, "room_id": room_id,
            "parent_job_id": job_id, "status": "complete", "updated_at": ts,
        }), encoding="utf-8")

        skill_dir = data_dir / "skills" / "lemo-opuscar"
        (skill_dir / "reference" / "styles" / "noir").mkdir(parents=True)
        ref_file = skill_dir / "reference" / "styles" / "noir" / "STYLE.md"
        ref_file.write_text("# Noir style", encoding="utf-8")
        instructions = "Direct film carefully."
        (skill_dir / "manifest.json").write_text(json.dumps({
            "id": "lemo-opuscar", "name": "Lemo", "instructions": instructions,
            "renderer": "canvas-film", "sha256": hashlib.sha256(instructions.encode()).hexdigest(),
        }), encoding="utf-8")

        # First run: non-destructive
        first = migrate_data_dir(data_dir, remove_migrated_json=False)
        self.assertTrue(first["parity_ok"])
        self.assertEqual(first["foreign_key_errors"], [])
        self.assertEqual(first["removed_files"], [])
        self.assertEqual(first["counts"], {
            "projects": 1, "platform_resources": 1, "group_rooms": 1, "todo_tasks": 1,
            "workbench_jobs": 1, "group_tasks": 1, "muse_tasks": 1, "skills": 1,
        })
        self.assertEqual(len(first["skipped"]["group_rooms"]), 1)
        self.assertTrue((data_dir / "projects" / "registry.json").exists())

        # Second run with remove_migrated_json=True: idempotent + removes ONLY migrated JSON records
        second = migrate_data_dir(data_dir, remove_migrated_json=True)
        self.assertTrue(second["parity_ok"])
        self.assertEqual(second["counts"], first["counts"])
        self.assertFalse((data_dir / "projects" / "registry.json").exists())
        self.assertFalse((data_dir / "platform" / "resources.json").exists())
        self.assertFalse((data_dir / "groups" / f"{room_id}.json").exists())
        self.assertFalse((data_dir / "todo" / "board.json").exists())
        self.assertFalse((data_dir / "workbench" / f"{job_id}.json").exists())
        self.assertFalse((data_dir / "group-tasks" / f"{gt_id}.json").exists())
        self.assertFalse((data_dir / "muse" / f"{muse_id}.json").exists())
        self.assertFalse((skill_dir / "manifest.json").exists())

        # Preserved non-record files + corrupt files stay intact!
        self.assertTrue(snapshot_file.is_file())
        self.assertTrue((data_dir / "workbench" / ".worker.lock").is_file())
        self.assertTrue((data_dir / "workbench" / "attachment-inputs" / "keep.txt").is_file())
        self.assertTrue(ref_file.is_file())
        self.assertTrue(corrupt_room.is_file())
        self.assertEqual(corrupt_room.read_text(encoding="utf-8"), "{broken json")

        # Verify SQLite contents directly
        db = StateDB(data_dir / "modeldesk.sqlite3", enforce_cross_store_fks=True)
        self.assertEqual(db.get_project(project_id)["name"], "Demo")
        self.assertEqual(db.get_workbench_job(job_id)["id"], job_id)
        self.assertNotIn("_last_delivery_emit", db.get_workbench_job(job_id))
        self.assertEqual(db.get_todo_meta("manual_creation", todo_id)["request_sha256"], "a" * 64)
        self.assertEqual(db.get_group_task(gt_id)["parent_job_id"], job_id)
        self.assertEqual(db.get_muse_task(muse_id)["parent_job_id"], job_id)
        self.assertEqual(db.get_skill_raw("lemo-opuscar")[0], hashlib.sha256(instructions.encode()).hexdigest())

    def test_migrate_data_dir_fails_closed_on_orphan_fk_without_removing_json(self):
        data_dir = self.root / "orphan_data"
        ts = "2026-12-02T00:00:00+00:00"
        (data_dir / "groups").mkdir(parents=True)
        room_id = str(uuid.uuid4())
        room_file = data_dir / "groups" / f"{room_id}.json"
        room_file.write_text(json.dumps({
            "id": room_id, "schema_version": 1, "project_id": str(uuid.uuid4()), "team_id": str(uuid.uuid4()),
            "title": "Orphan Room", "team_snapshot": {"members": []}, "created_at": ts, "updated_at": ts,
        }), encoding="utf-8")
        with self.assertRaises(sqlite3.IntegrityError):
            migrate_data_dir(data_dir, remove_migrated_json=True)
        self.assertTrue(room_file.exists())

    def test_default_and_isolated_store_bindings(self):
        from unittest.mock import patch
        shared = default_db()
        self.assertEqual(shared.path, DEFAULT_DB_PATH)
        self.assertTrue(shared.enforce_cross_store_fks)
        self.assertIs(projects.store.db, shared)
        self.assertIs(platform_store.store.db, shared)
        self.assertIs(groups.store.db, shared)
        self.assertIs(workbench.manager.db, shared)
        self.assertIs(group_tasks.manager.db, shared)
        self.assertIs(muse_bridge.manager.db, shared)
        with (
            patch.object(todo_board, "BOARD_FILE", todo_board.DEFAULT_BOARD_FILE),
            patch.object(skill_library, "DIRECTORY", skill_library.DEFAULT_DIRECTORY),
        ):
            self.assertIs(todo_board._db(), shared)
            self.assertIs(skill_library._db(), shared)
        with (
            patch.object(todo_board, "BOARD_FILE", self.root / "board.json"),
            patch.object(skill_library, "DIRECTORY", self.root / "skills"),
        ):
            self.assertIsNot(todo_board._db(), shared)
            self.assertFalse(todo_board._db().enforce_cross_store_fks)
            self.assertIsNot(skill_library._db(), shared)
            self.assertFalse(skill_library._db().enforce_cross_store_fks)

        # Isolated constructors use isolated SQLite DBs with enforce_cross_store_fks=False
        p = projects.ProjectStore(self.root / "p")
        pl = platform_store.PlatformStore(self.root / "res.json")
        r = groups.RoomStore(self.root / "r")
        w = workbench.JobManager(self.root / "w")
        gt = group_tasks.TaskManager(self.root / "gt")
        m = muse_bridge.MuseManager(self.root / "m")
        for s in (p, pl, r, w, gt, m):
            self.assertIsNot(s.db, shared)
            self.assertFalse(s.db.enforce_cross_store_fks)


if __name__ == "__main__":
    unittest.main()
