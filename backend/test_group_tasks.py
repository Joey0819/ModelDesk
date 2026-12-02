"""Real Git snapshots, durable subprocess lifecycle, scope and CLI boundaries."""
import asyncio
import copy
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import httpx
import psutil
from fastapi import FastAPI, HTTPException

from backend import group_tasks as tasks, groups, projects
from backend.harness.models import TeamRequest
from backend.harness.teams import TeamStore


CAPABILITIES = {"engines": [{"id": engine, "label": engine, "available": True, "authenticated": True,
                            "isolation": "test_process"} for engine in ["codex", "claude"]]}
LOCAL_HEADERS = {"Origin": "http://localhost:5173"}
FIXTURE_WORKER = [sys.executable, "-c", """
import json
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Fixture complete'}}))
print(json.dumps({'type': 'result', 'result': 'Fixture complete'}))
"""]


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "original"
        self.repo.mkdir()
        tasks.local_git(self.repo, "init", "-q", "--template=", "--initial-branch=main")
        (self.repo / "hello.py").write_text('print("hello")\n')
        tasks.local_git(self.repo, "add", ".")
        tasks.local_git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "initial", "--no-gpg-sign")
        self.projects = projects.ProjectStore(self.root / "projects")
        self.project = self.projects.register("test", str(self.repo), instructions="Give explicit test evidence")
        self.rooms = groups.RoomStore(self.root / "rooms")
        self.teams = TeamStore(self.root / "teams")
        self.patches = [patch.object(projects, "store", self.projects), patch.object(groups, "store", self.rooms),
                        patch.object(tasks, "engine_status", AsyncMock(return_value=CAPABILITIES))]
        for p in self.patches:
            p.start()
        self.team = self.teams.put(TeamRequest(name="test", project_id=self.project["id"], members=[
            {"id": "writer", "name": "Writer", "model": "gpt-test", "role": "implement"},
            {"id": "reviewer", "name": "Reviewer", "model": "claude-test", "role": "review"}]))
        self.room = self.rooms.create(groups.RoomRequest(title="test", project_id=self.project["id"], team_id=self.team["id"]), self.teams)
        self.manager = tasks.TaskManager(self.root / "tasks")

    async def asyncTearDown(self):
        await self.manager.shutdown()
        for p in self.patches:
            p.stop()
        self.temp.cleanup()

    def request(self, **changes):
        return tasks.TaskRequest(project_id=self.project["id"], room_id=self.room["id"], member_id="writer", engine="codex", prompt="Implement greeting", **changes)

    async def run_task(self, request=None, script=None):
        script = script or '''import pathlib, json
pathlib.Path('hello.py').write_text('print("changed")\\n')
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Changed greeting; no tests run.'}}))
print(json.dumps({'type':'turn.completed'}))
'''
        with patch.object(tasks, "worker_command", return_value=[sys.executable, "-c", script]):
            item = await self.manager.create(request or self.request())
            await self.manager.tasks[item["id"]]
        return self.manager.get(item["id"], self.project["id"], self.room["id"])

    async def test_receipt_coalesces_concurrent_http_dispatches_and_replays_after_restart(self):
        api = FastAPI()
        api.include_router(tasks.router)
        body = self.request(client_request_id=uuid.uuid4()).model_dump(mode="json", exclude_none=True)
        other = self.rooms.create(groups.RoomRequest(title="other", project_id=self.project["id"], team_id=self.team["id"]), self.teams)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local", headers=LOCAL_HEADERS) as client:
            with (patch.object(tasks, "manager", self.manager), patch.object(tasks, "worker_command", return_value=FIXTURE_WORKER) as worker,
                  patch.object(tasks, "engine_status", AsyncMock(return_value=CAPABILITIES)) as probe):
                original, retry = await asyncio.gather(*(client.post("/api/group-tasks", json=body) for _ in range(2)))
                self.assertEqual(original.status_code, 202, original.text)
                self.assertEqual(retry.status_code, 202, retry.text)
                task_id = original.json()["id"]
                self.assertEqual(retry.json()["id"], task_id)
                self.assertEqual(retry.json()["client_request_id"], body["client_request_id"])
                self.assertNotIn("_dispatch_request_sha256", original.json())
                self.assertEqual(probe.await_count, 1)
                if work := self.manager.tasks.get(task_id):
                    await work
                self.assertEqual(worker.call_count, 1)
                self.assertEqual(self.manager.get(task_id, body["project_id"], body["room_id"])["status"], "complete")
                self.assertEqual(len(self.manager.records), 1)

                claude_body = {**body, "engine": "claude", "client_request_id": str(uuid.uuid4())}
                independent, retries_claude = await asyncio.gather(*(client.post("/api/group-tasks", json=claude_body) for _ in range(2)))
                another_room = await client.post("/api/group-tasks", json={**body, "room_id": other["id"]})
                self.assertEqual(independent.status_code, 202, independent.text)
                self.assertEqual(retries_claude.status_code, 202, retries_claude.text)
                self.assertEqual(independent.json()["id"], retries_claude.json()["id"])
                self.assertEqual(another_room.status_code, 202, another_room.text)
                self.assertEqual(len({task_id, independent.json()["id"], another_room.json()["id"]}), 3)
                await asyncio.gather(*list(self.manager.tasks.values()))
                self.assertEqual(worker.call_count, 3)
                self.assertEqual(self.manager.records[independent.json()["id"]]["status"], "complete")

            (self.repo / "hello.py").write_text('print("uncommitted edit")\n')
            restored = tasks.TaskManager(self.root / "tasks")
            restored.recover()
            with (patch.object(tasks, "manager", restored), patch.object(tasks, "worker_command") as worker,
                  patch.object(tasks, "engine_status", AsyncMock(side_effect=AssertionError("replay probed the engine")))):
                recovered = await client.post("/api/group-tasks", json=body)
                self.assertEqual(recovered.status_code, 202, recovered.text)
                self.assertEqual(recovered.json()["id"], task_id)
                self.assertEqual(recovered.json()["status"], "complete")
                self.assertIn("Fixture complete", recovered.json()["output"])
                conflicting = await client.post("/api/group-tasks", json={**body, "prompt": "Different task"})
                self.assertEqual(conflicting.status_code, 409, conflicting.text)
                foreign = await client.post("/api/group-tasks", json={**body, "project_id": str(uuid.uuid4())})
                self.assertEqual(foreign.status_code, 403, foreign.text)
                disallowed = await client.post("/api/group-tasks", json=body, headers={"Origin": "https://untrusted.example"})
                self.assertEqual(disallowed.status_code, 403, disallowed.text)
                scope = {key: body[key] for key in ("project_id", "room_id")}
                history = await client.get("/api/group-tasks", params=scope)
                self.assertEqual(history.status_code, 200, history.text)
                saved = next(task for task in history.json() if task["id"] == task_id)
                self.assertEqual(saved["client_request_id"], body["client_request_id"])
                self.assertNotIn("_dispatch_request_sha256", saved)
                detail = await client.get(f"/api/group-tasks/{task_id}", params=scope)
                export = await client.get(f"/api/group-tasks/{task_id}/export", params={**scope, "format": "json"})
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(export.status_code, 200, export.text)
                self.assertNotIn("_dispatch_request_sha256", detail.json())
                self.assertNotIn("_dispatch_request_sha256", export.json())
                self.assertEqual(restored.tasks, {})
                worker.assert_not_called()

    async def test_http_dispatch_can_retry_after_schedule_or_checkpoint_failure(self):
        api = FastAPI()
        api.include_router(tasks.router)
        body = self.request(client_request_id=uuid.uuid4()).model_dump(mode="json", exclude_none=True)
        transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://local", headers=LOCAL_HEADERS) as client:
            with patch.object(tasks, "manager", self.manager), patch.object(tasks, "worker_command", return_value=FIXTURE_WORKER) as worker:
                for target, attribute in [(tasks.asyncio, "create_task"), (self.manager.store, "save")]:
                    with patch.object(target, attribute, side_effect=OSError("injected admission failure")):
                        failed = await client.post("/api/group-tasks", json=body)
                    self.assertEqual(failed.status_code, 500, failed.text)
                    self.assertEqual(self.manager.records, {})
                    self.assertEqual(self.manager.tasks, {})
                    self.assertEqual(list(self.manager.directory.glob("*.json")), [])
                    self.assertEqual(self.manager.db.list_group_tasks(), [])
                    worker.assert_not_called()
                retry = await client.post("/api/group-tasks", json=body)
                self.assertEqual(retry.status_code, 202, retry.text)
                self.assertEqual(retry.json()["client_request_id"], body["client_request_id"])
                await self.manager.tasks[retry.json()["id"]]
                self.assertEqual(worker.call_count, 1)

    async def test_recovered_queued_receipt_is_interrupted_and_never_scheduled_again(self):
        request = self.request(client_request_id=uuid.uuid4())
        # Keep the durable queued checkpoint without letting the fixture's
        # worker start, as if the service stopped immediately after admission.
        with patch.object(self.manager, "execute", AsyncMock()) as execute:
            admitted = await self.manager.create(request)
            await self.manager.shutdown()
            execute.assert_not_awaited()
        restored = tasks.TaskManager(self.root / "tasks")
        restored.recover()
        with patch.object(tasks, "engine_status", AsyncMock(side_effect=AssertionError("recovery probed the engine"))):
            replay = await restored.create(request)
        self.assertEqual(replay["id"], admitted["id"])
        self.assertEqual(replay["status"], "interrupted")
        self.assertEqual(restored.tasks, {})

    async def test_existing_unreadable_receipt_checkpoint_blocks_http_redispatch(self):
        request = self.request(client_request_id=uuid.uuid4())
        admitted = await self.run_task(request)
        corrupt = '{"status":"complete", "torn":'
        with self.manager.db.connect(write=True) as conn:
            conn.execute("UPDATE group_tasks SET payload_json = ? WHERE id = ?", (corrupt, admitted["id"]))
        restored = tasks.TaskManager(self.root / "tasks")
        restored.recover()
        self.assertEqual(restored.records, {})

        api = FastAPI()
        api.include_router(tasks.router)
        try:
            with (patch.object(tasks, "manager", restored), patch.object(restored, "execute", AsyncMock()) as worker,
                  patch.object(tasks, "engine_status", AsyncMock(return_value=CAPABILITIES)) as probe):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local", headers=LOCAL_HEADERS) as client:
                    body = request.model_dump(mode="json")
                    retry = await client.post("/api/group-tasks", json=body)
                    self.assertEqual(retry.status_code, 409, retry.text)
                    self.assertEqual(retry.json()["detail"]["code"], "dispatch_receipt_unverified")
                    with restored.db.connect(write=False) as conn:
                        saved_raw = conn.execute("SELECT payload_json FROM group_tasks WHERE id = ?", (admitted["id"],)).fetchone()[0]
                    self.assertEqual(saved_raw, corrupt)
                    with restored.db.connect(write=True) as conn:
                        conn.execute("DELETE FROM group_tasks WHERE id = ?", (admitted["id"],))
                    checkpoint = self.manager.directory / (admitted["id"] + ".json")
                    missing_target = self.root / "unavailable-checkpoint.json"
                    checkpoint.symlink_to(missing_target)
                    retry = await client.post("/api/group-tasks", json=body)
                    self.assertEqual(retry.status_code, 409, retry.text)
                    self.assertTrue(checkpoint.is_symlink())
                    self.assertEqual(checkpoint.readlink(), missing_target)
                    checkpoint.unlink()
                    incomplete = dict(admitted)
                    incomplete.pop("_dispatch_request_sha256")
                    restored.db.upsert_group_task(incomplete)
                    restored.recover()
                    history = await client.get("/api/group-tasks", params={"project_id": body["project_id"], "room_id": body["room_id"]})
                    self.assertNotIn("client_request_id", history.json()[0])
                    retry = await client.post("/api/group-tasks", json=body)
                    self.assertEqual(retry.json()["detail"]["code"], "dispatch_receipt_unverified")
                probe.assert_not_awaited()
                worker.assert_not_awaited()
                self.assertEqual(set(restored.records), {admitted["id"]})
                self.assertEqual(restored.tasks, {})
        finally:
            await restored.shutdown()

    async def test_http_retry_after_checkpoint_write_error_leaves_durable_evidence(self):
        request = self.request(client_request_id=uuid.uuid4())
        save = self.manager.store.save

        def save_then_fail(item):
            save(item)
            raise OSError("injected failure after checkpoint was written")

        api = FastAPI()
        api.include_router(tasks.router)
        transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://local", headers=LOCAL_HEADERS) as client:
            body = request.model_dump(mode="json")
            with patch.object(tasks, "manager", self.manager), patch.object(self.manager, "execute", AsyncMock()) as worker:
                with patch.object(self.manager.store, "save", side_effect=save_then_fail):
                    failed = await client.post("/api/group-tasks", json=body)
                self.assertEqual(failed.status_code, 500, failed.text)
                rows = self.manager.db.list_group_tasks_raw()
                self.assertEqual(len(rows), 1)
                checkpoint_id, before = rows[0]
                retry = await client.post("/api/group-tasks", json=body)
                self.assertEqual(retry.status_code, 409, retry.text)
                self.assertEqual(self.manager.db.list_group_tasks_raw(), [(checkpoint_id, before)])
                worker.assert_not_awaited()
            restored = tasks.TaskManager(self.manager.directory)
            restored.recover()
            with patch.object(tasks, "manager", restored):
                recovered = await client.post("/api/group-tasks", json=body)
                self.assertEqual(recovered.status_code, 202, recovered.text)
                self.assertEqual(recovered.json()["id"], checkpoint_id)
                self.assertEqual(recovered.json()["status"], "interrupted")
                self.assertEqual(restored.tasks, {})

    async def test_real_subprocess_frozen_patch_leaves_source_clean(self):
        item = await self.run_task()
        self.assertEqual(item["status"], "complete", item["error"])
        self.assertEqual(item["changed_files"], [{"path": "hello.py", "status": "modified"}])
        self.assertEqual(item["patch_sha256"], item["diff_sha256"])
        self.assertIn('+print("changed")', self.manager.read_patch(item["id"], self.project["id"]))
        self.assertEqual((self.repo / "hello.py").read_text(), 'print("hello")\n')
        self.assertFalse(tasks.local_git(self.repo, "status", "--porcelain"))
        self.assertIn("Give explicit test evidence", item["project_context"])
        workspace = self.manager.task_directory(item["id"]) / "repo"
        self.assertFalse(tasks.local_git(workspace, "remote"))
        self.assertNotEqual(tasks.local_git(workspace, "rev-parse", "HEAD").strip().decode(), item["base_sha"])
        self.assertEqual(self.manager.db.path.stat().st_mode & 0o777, 0o600)

    async def test_board_result_survives_reload_and_exports_the_scoped_patch(self):
        from backend import todo_board, workbench

        origin_id = str(uuid.uuid4())
        project_id, room_id = self.project["id"], self.room["id"]
        other = self.rooms.create(groups.RoomRequest(title="other", project_id=project_id, team_id=self.team["id"]), self.teams)
        jobs = workbench.JobManager(self.root / "workbench")
        jobs.jobs[origin_id] = {"id": origin_id, "mode": "group", "project_id": project_id, "group_room_id": other["id"]}
        with patch.object(workbench, "manager", jobs):
            with self.assertRaises(HTTPException) as crossed:
                await self.manager.create(self.request(source_run_id=origin_id))
            self.assertEqual(crossed.exception.status_code, 403)
            jobs.jobs[origin_id]["group_room_id"] = room_id
            original = await self.run_task(self.request(source_run_id=origin_id))
        self.assertEqual(original["status"], "complete", original["error"])
        task_id = original["id"]
        expected_ref = {"kind": "group_agent", "id": task_id, "project_id": project_id,
                        "room_id": room_id, "source_run_id": origin_id}
        board_path = self.root / "board.json"
        reloaded = tasks.TaskManager(self.root / "tasks")
        api = FastAPI()
        api.include_router(todo_board.router)
        api.include_router(tasks.router)
        with (patch.object(todo_board, "BOARD_FILE", board_path), patch.object(todo_board, "_cache", None),
              patch.object(tasks, "manager", reloaded)):
            self.manager._sync_to_todo(original)
            board_tasks = todo_board._db().list_todo_tasks(include_archived=True)
            self.assertEqual(board_tasks[0]["result_ref"], expected_ref)
            self.assertEqual(board_tasks[0]["room_id"], room_id)
            legacy_card = dict(board_tasks[0])
            legacy_card.pop("result_ref")  # Simulate a legacy mirrored card on restart.
            legacy_card.pop("room_id")
            todo_board._db().upsert_todo_task(legacy_card)
            todo_board.repair_group_task_result_refs(reloaded.records)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://local") as client:
                result = await client.get("/api/todo")
                self.assertEqual(result.json()[0]["result_ref"], expected_ref)
                self.assertEqual(result.json()[0]["room_id"], room_id)
                resource = f"/api/group-tasks/{task_id}"
                scope = {"project_id": project_id, "room_id": room_id}
                self.assertEqual((await client.get(resource, params=scope)).json()["result_ref"], expected_ref)
                export = await client.get(resource + "/export", params=scope)
                self.assertEqual(export.status_code, 200, export.text)
                self.assertIn("Changed greeting; no tests run.", export.text)
                self.assertIn('+print("changed")', export.text)
                self.assertEqual((await client.get(resource + "/export", params={**scope, "room_id": other["id"]})).status_code, 403)
                todo_board._db().clear_todo_tasks()
                reloaded._todo_sync_enabled = True
                reloaded.recover()
                restored = (await client.get("/api/todo", params=scope)).json()
                self.assertEqual(len(restored), 1)
                self.assertEqual(restored[0]["result_ref"], expected_ref)

    async def test_member_change_during_engine_probe_rejects_stale_assignment(self):
        async def changing_engine_status():
            room = self.rooms.get(self.room["id"], self.project["id"])
            room["team_snapshot"]["members"][0]["name"] = "Changed member"
            self.rooms.save(room)
            return CAPABILITIES
        with patch.object(tasks, "engine_status", changing_engine_status):
            with self.assertRaises(HTTPException) as caught:
                await self.manager.create(self.request())
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.manager.records, {})
        self.assertEqual(self.manager.tasks, {})

    async def test_typed_cli_member_binds_engine_and_supports_default_cli_model(self):
        room = self.rooms.get(self.room["id"], self.project["id"])
        room["team_snapshot"]["members"][0].update(kind="codex", model=None)
        self.rooms.save(room)
        with self.assertRaises(HTTPException) as caught:
            await self.manager.create(self.request().model_copy(update={"engine": "claude"}))
        self.assertEqual(caught.exception.status_code, 422)
        self.assertFalse(self.manager.records)
        item = await self.run_task()
        self.assertEqual(item["status"], "complete", item["error"])
        self.assertIsNone(item["engine_model"])
        self.assertEqual(item["member"]["kind"], "codex")
        room["team_snapshot"]["members"][0].update(kind="muse")
        self.rooms.save(room)
        with self.assertRaises(HTTPException) as caught:
            await self.manager.create(self.request())
        self.assertIn("Muse 原生任务", str(caught.exception.detail))

    def test_typed_cli_explicit_model_is_one_argument_and_preserves_restrictions(self):
        with patch.object(tasks.shutil, "which", side_effect=lambda name: "/usr/local/bin/" + name):
            codex = tasks.worker_command("codex", "code", self.repo, "gpt-test")
            claude = tasks.worker_command("claude", "review", self.repo, "sonnet")
        self.assertEqual(codex[codex.index("--model") + 1], "gpt-test")
        self.assertIn('shell_environment_policy.inherit="none"', codex)
        self.assertIn('shell_environment_policy.set={PATH=' + json.dumps(str(tasks.python_runtime() / "bin") + ":/usr/bin:/bin:/usr/sbin:/sbin") + '}', codex)
        self.assertEqual(claude[claude.index("--model") + 1], "sonnet")
        self.assertIn("--safe-mode", claude)
        self.assertEqual(claude[claude.index("--tools") + 1], "Read,Glob,Grep")

    async def test_review_exact_patch_distinct_member_and_readonly_detection(self):
        source = await self.run_task()
        request = tasks.TaskRequest(project_id=self.project["id"], room_id=self.room["id"], member_id="reviewer", engine="codex", kind="review", source_task_id=source["id"], prompt="Check defects")
        with self.assertRaises(HTTPException) as error:
            await self.manager.create(request.model_copy(update={"member_id": "writer"}))
        self.assertEqual(error.exception.status_code, 422)
        script = "import json, pathlib; assert 'changed' in pathlib.Path('hello.py').read_text(); print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'PASS'}}))"
        review = await self.run_task(request, script)
        self.assertEqual(review["status"], "complete", review["error"])
        self.assertEqual(review["review_of_patch_sha256"], source["diff_sha256"])
        failed = await self.run_task(request)
        # Default fake script rewrites identical content; force a real alteration.
        changed = await self.run_task(request, script.replace("print(json.dumps", "pathlib.Path('new.txt').write_text('change'); print(json.dumps"))
        self.assertEqual(failed["status"], "complete")
        self.assertEqual(changed["status"], "error")
        self.assertIn("只读", changed["error"])

    async def test_saved_member_model_reviews_exact_patch_without_cli(self):
        source = await self.run_task()
        request = tasks.TaskRequest(project_id=self.project["id"], room_id=self.room["id"], member_id="reviewer", engine="member_model", kind="review",
                                    source_task_id=source["id"], prompt="Review independently", client_request_id=uuid.uuid4())
        capability = {"engines": [{"id": "member_model", "label": "成员模型", "available": True, "authenticated": True, "isolation": "no_tools_readonly_model", "models": ["claude-test"]}]}
        captured = []
        async def handle(http_request):
            captured.append(json.loads(http_request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "PASS. The change is straightforward; tests were not run."}, "finish_reason": "stop"}]})
        original_client = httpx.AsyncClient
        with patch.object(tasks, "engine_status", AsyncMock(return_value=capability)), patch.object(tasks, "worker_command") as cli, patch.object(tasks.httpx, "AsyncClient", side_effect=lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs)):
            review, replay = await asyncio.gather(self.manager.create(request), self.manager.create(request))
            self.assertEqual(replay["id"], review["id"])
            await self.manager.tasks[review["id"]]
        result = self.manager.get(review["id"], self.project["id"])
        self.assertEqual(result["status"], "complete", result["error"])
        self.assertEqual(len(captured), 1)
        self.assertEqual(result["engine_model"], "claude-test")
        self.assertEqual(captured[0]["model"], "claude-test")
        self.assertIn(source["diff_sha256"], captured[0]["messages"][1]["content"])
        self.assertIn('print(\\"changed\\")', captured[0]["messages"][1]["content"])
        self.assertNotIn("tools", captured[0])
        cli.assert_not_called()
        self.assertEqual(result["review_of_patch_sha256"], source["diff_sha256"])
        (self.manager.task_directory(source["id"]) / "changes.patch").unlink()
        replay = await self.manager.create(request)
        self.assertEqual(replay["id"], review["id"])
        self.assertEqual(replay["status"], "complete")

    async def test_member_review_rejects_truncated_response(self):
        source = await self.run_task()
        request = tasks.TaskRequest(project_id=self.project["id"], room_id=self.room["id"], member_id="reviewer", engine="member_model", kind="review", source_task_id=source["id"], prompt="Review")
        capability = {"engines": [{"id": "member_model", "label": "成员模型", "available": True, "authenticated": True, "isolation": "no_tools_readonly_model", "models": ["claude-test"]}]}
        original_client = httpx.AsyncClient
        async def handle(_):
            return httpx.Response(200, json={"choices": [{"message": {"content": "PASS"}, "finish_reason": "length"}]})
        with patch.object(tasks, "engine_status", AsyncMock(return_value=capability)), patch.object(tasks.httpx, "AsyncClient", side_effect=lambda **kwargs: original_client(transport=httpx.MockTransport(handle), **kwargs)):
            review = await self.manager.create(request)
            await self.manager.tasks[review["id"]]
        result = self.manager.get(review["id"], self.project["id"])
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["output"])

    async def test_dirty_and_non_root_projects_are_rejected(self):
        (self.repo / "unsaved.txt").write_text("user work")
        with self.assertRaises(HTTPException) as error:
            await self.manager.create(self.request())
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual((self.repo / "unsaved.txt").read_text(), "user work")
        sub = self.repo / "sub"
        sub.mkdir()
        with self.assertRaises(HTTPException):
            tasks.source_repository({"path": str(sub)})

    async def test_python_test_cache_is_omitted_from_frozen_patch(self):
        script = "import pathlib, runpy, json; pathlib.Path('new.py').write_text('VALUE = 42\\n'); import new; print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Imported new module'}}))"
        item = await self.run_task(script=script)
        self.assertEqual(item["status"], "complete", item["error"])
        self.assertEqual(item["changed_files"], [{"path": "new.py", "status": "added"}])
        self.assertNotIn("__pycache__", item["diff"])

    async def test_cross_project_and_room_scope(self):
        item = await self.run_task()
        with self.assertRaises(HTTPException) as error:
            self.manager.get(item["id"], str(uuid.uuid4()), self.room["id"])
        self.assertEqual(error.exception.status_code, 403)
        with self.assertRaises(HTTPException):
            self.manager.get(item["id"], self.project["id"], str(uuid.uuid4()))
        with self.assertRaises(HTTPException):
            await self.manager.create(self.request().model_copy(update={"member_id": "imposter"}))

    async def test_tampered_patch_and_baseline_cannot_be_reviewed(self):
        item = await self.run_task()
        directory = self.manager.task_directory(item["id"])
        (directory / "changes.patch").write_text("tampered")
        with self.assertRaises(HTTPException):
            self.manager.read_patch(item["id"], self.project["id"])
        (directory / "changes.patch").write_text(item["diff"])
        (directory / "baseline/hello.py").write_text("different")
        request = tasks.TaskRequest(project_id=self.project["id"], room_id=self.room["id"], member_id="reviewer", engine="codex", kind="review", source_task_id=item["id"], prompt="review")
        review = await self.run_task(request)
        self.assertEqual(review["status"], "error")
        self.assertIn("快照已变化", review["error"])

    async def test_symlink_and_binary_changes_do_not_create_mergeable_patch(self):
        scripts = ["import pathlib; pathlib.Path('escape').symlink_to('/etc/hosts')", "import pathlib; pathlib.Path('binary').write_bytes(b'\\0abc')"]
        suffix = "; import json; print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'done'}}))"
        for script in scripts:
            item = await self.run_task(script=script + suffix)
            self.assertEqual(item["status"], "error")
            self.assertIsNone(item["patch_sha256"])

    async def test_restart_marks_active_interrupted_without_replay(self):
        item = await self.run_task()
        self.manager.records[item["id"]]["status"] = "running"
        self.manager.save(self.manager.records[item["id"]])
        checkpoint = self.manager.db.list_group_tasks_raw()
        reloaded = tasks.TaskManager(self.manager.directory)
        self.assertEqual(reloaded.get(item["id"], self.project["id"])["status"], "running")
        self.assertEqual(self.manager.db.list_group_tasks_raw(), checkpoint)
        reloaded.recover()
        self.assertEqual(reloaded.get(item["id"], self.project["id"])["status"], "interrupted")
        self.assertFalse(reloaded.tasks)
        self.assertEqual(len([e for e in reloaded.records[item["id"]]["events"] if e["type"] == "running"]), 1)

    async def test_cancel_terminates_real_process(self):
        script = "import time; time.sleep(60)"
        with patch.object(tasks, "worker_command", return_value=[sys.executable, "-c", script]):
            item = await self.manager.create(self.request())
            for _ in range(100):
                if item["id"] in self.manager.processes:
                    break
                await asyncio.sleep(.02)
            process = self.manager.processes[item["id"]]
            cancelled = await self.manager.cancel(item["id"], self.project["id"], self.room["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNotNone(process.returncode)
        with self.assertRaises(ProcessLookupError):
            os.kill(process.pid, 0)

    async def test_cancel_terminates_detached_tool_child(self):
        script = '''import subprocess, sys, pathlib, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pathlib.Path('child.pid').write_text(str(child.pid))
time.sleep(60)
'''
        child = None
        try:
            with patch.object(tasks, "worker_command", return_value=[sys.executable, "-c", script]):
                item = await self.manager.create(self.request())
                pidfile = self.manager.task_directory(item["id"]) / "repo/child.pid"
                for _ in range(200):
                    if pidfile.exists():
                        break
                    await asyncio.sleep(.02)
                child = psutil.Process(int(pidfile.read_text()))
                process = self.manager.processes[item["id"]]
                self.assertNotEqual(os.getpgid(child.pid), os.getpgid(process.pid))
                cancelled = await self.manager.cancel(item["id"], self.project["id"], self.room["id"])
            self.assertEqual(cancelled["status"], "cancelled", cancelled["error"])
            self.assertIsNotNone(process.returncode)
            self.assertFalse(tasks.process_alive(child))
            self.assertFalse(self.manager.process_monitors)
        finally:
            if child and tasks.process_alive(child):
                child.kill()

    async def test_completed_cli_cleans_reparented_tool_before_freezing(self):
        script = '''import subprocess, sys, pathlib, time, json
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pathlib.Path('child.pid').write_text(str(child.pid))
time.sleep(.5)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Finished; no tests run'}}))
'''
        child = None
        try:
            item = await self.run_task(script=script)
            self.assertEqual(item["status"], "complete", item["error"])
            pidfile = self.manager.task_directory(item["id"]) / "repo/child.pid"
            try:
                child = psutil.Process(int(pidfile.read_text()))
            except psutil.NoSuchProcess:
                pass
            self.assertTrue(child is None or not tasks.process_alive(child))
        finally:
            if child and tasks.process_alive(child):
                child.kill()

    async def test_http_mutations_reject_foreign_origin(self):
        app = FastAPI()
        app.include_router(tasks.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://local") as client:
            with patch.object(tasks, "manager", self.manager):
                for headers in [{}, {"Origin": "https://attacker.invalid"}, {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "cross-site"}]:
                    response = await client.post("/api/group-tasks", json=self.request().model_dump(mode="json"), headers=headers)
                    self.assertEqual(response.status_code, 403)
        self.assertFalse(self.manager.records)

    def test_command_and_environment_are_closed(self):
        with patch.object(tasks.shutil, "which", side_effect=lambda name: "/usr/local/bin/" + name):
            codex = tasks.worker_command("codex", "code", self.repo)
        self.assertIn("--ignore-user-config", codex)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", codex)
        profile = next(value for value in codex if value.startswith("permissions.modeldesk="))
        self.assertIn('\":root\" = \"deny\"', profile)
        self.assertIn("enabled=false", profile)
        self.assertIn('\".git\" = \"read\"', profile)
        with patch.object(tasks.shutil, "which", side_effect=lambda name: "/usr/local/bin/" + name):
            claude = tasks.worker_command("claude", "review", self.repo)
        self.assertIn("--restricted", claude)
        self.assertIn("--safe-mode", claude)
        self.assertEqual(claude[claude.index("--tools") + 1], "Read,Glob,Grep")
        self.assertNotIn("Bash", str(claude))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "private", "GITHUB_TOKEN": "private", "NODE_OPTIONS": "injection"}):
            env = tasks.worker_environment()
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("NODE_OPTIONS", env)

    def test_runtime_scope_rejects_root_missing_and_escaping_interpreter(self):
        for prefix in ["/", str(self.root / "missing")]:
            with patch.object(tasks.sys, "base_prefix", prefix), self.assertRaises(ValueError):
                tasks.codex_profile("code")
        runtime = self.root / "runtime"
        (runtime / "bin").mkdir(parents=True)
        (runtime / "bin/python3").symlink_to(Path(sys.executable).resolve())
        with patch.object(tasks.sys, "base_prefix", str(runtime)), self.assertRaises(ValueError):
            tasks.codex_profile("review")

    def test_runtime_does_not_import_user_path_or_broaden_workspace_permissions(self):
        with patch.dict(os.environ, {"PATH": "/untrusted-python:/usr/bin"}), patch.object(tasks.shutil, "which", return_value="/usr/local/bin/codex"):
            command = tasks.worker_command("codex", "code", self.repo)
        self.assertNotIn("/untrusted-python", str(command))
        for kind, access in [("code", "write"), ("review", "read")]:
            profile = tasks.codex_profile(kind)
            self.assertEqual(profile["filesystem"][str(tasks.python_runtime())], "read")
            self.assertEqual(profile["filesystem"][":workspace_roots"]["."], access)
            self.assertEqual(profile["filesystem"][":root"], "deny")
            self.assertFalse(profile["network"]["enabled"])


if __name__ == "__main__":
    unittest.main()
