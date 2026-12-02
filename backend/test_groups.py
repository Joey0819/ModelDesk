"""HTTP rooms, actual provider dispatch, persisted history and project isolation."""
import asyncio
import copy
import hashlib
import json
import tempfile
import time
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import antigravity_agent, antigravity_catalog, attachments, group_chat, groups, projects, super_platform, workbench
from backend.harness.manager import manager as harness
from backend.harness.models import TeamRequest
from backend.harness.teams import TeamStore
from backend.platform_store import PlatformStore


class GroupRoomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.jobs = workbench.JobManager(self.root / "jobs")
        self.rooms = groups.RoomStore(self.root / "rooms")
        self.teams = TeamStore(self.root / "teams")
        self.projects = projects.ProjectStore(self.root / "projects")
        self.assets = attachments.AssetStore(self.root / "assets")
        self.resources = PlatformStore(self.root / "resources.json")
        self.patches = ExitStack()
        for owner, field, value in [(workbench, "manager", self.jobs), (groups, "store", self.rooms),
                                     (projects, "store", self.projects), (attachments, "store", self.assets),
                                     (super_platform, "store", self.resources), (harness, "teams", self.teams)]:
            self.patches.enter_context(patch.object(owner, field, value))
        self.endpoint_catalog = workbench.model_catalog
        self.catalog = self.patches.enter_context(patch.object(workbench, "model_catalog", AsyncMock(return_value=["a", "b"])))
        self.project = self.projects.register("test project")
        self.other = self.projects.register("other project")
        self.team = self.teams.put(TeamRequest(name="writers", project_id=self.project["id"], members=[
            {"id": "writer", "name": "作者", "model": "a", "role": "给出初稿"},
            {"id": "reviewer", "name": "审稿人", "model": "b", "role": "检查作者的论证"}]))
        api = FastAPI()
        api.include_router(groups.router)
        api.include_router(workbench.router)
        api.include_router(super_platform.router)
        self.api = api
        self.client_type = httpx.AsyncClient
        self.client = self.client_type(transport=httpx.ASGITransport(app=api), base_url="http://local")
        self.calls = []
        self.gateway_handler = None

        async def handle(request):
            payload = json.loads(request.content)
            self.calls.append(payload)
            if self.gateway_handler:
                return await self.gateway_handler(payload)
            return httpx.Response(200, json={"choices": [{"message": {"content": f"OUTPUT_{payload['model']}_{len(self.calls)}"}, "finish_reason": "stop"}]})

        self.patches.enter_context(patch.object(group_chat.httpx, "AsyncClient", side_effect=lambda **kwargs: self.client_type(transport=httpx.MockTransport(handle), **kwargs)))

    async def asyncTearDown(self):
        await self.jobs.shutdown()
        await self.client.aclose()
        self.patches.close()
        self.temp.cleanup()

    async def room(self, **changes):
        response = await self.client.post("/api/groups", json={"title": "发布讨论", "project_id": self.project["id"], "team_id": self.team["id"], **changes})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def params(self, room, **values):
        return {**({"project_id": room["project_id"]} if room["project_id"] else {}), **values}

    async def send(self, room, *, wait=True, headers=None, **body):
        response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), headers=headers, json={"prompt": "继续讨论", **body})
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()
        if wait:
            task = self.jobs.tasks.get(job["id"])
            if task:
                await task
            job = self.jobs.get(job["id"])
            self.assertEqual(job["status"], "complete", job.get("error"))
        return job

    async def native_room(self, *, model=antigravity_catalog.DEFAULT_ID, peer_model="gemini-offline", coordinator=None):
        team = self.teams.put(TeamRequest(name="native team", project_id=self.project["id"], coordinator_model=coordinator, members=[
            {"id": "writer", "name": "作者", "model": model, "role": "保留具体事实"},
            {"id": "reviewer", "name": "审稿人", "model": peer_model, "role": "核查作者内容"},
        ]))
        return await self.room(team_id=team["id"])

    async def test_native_only_recipient_executes_offline_and_persists_exact_source(self):
        exact = "agent:antigravity:gemini-4-flash"
        room = await self.native_room(model=exact)
        self.catalog.side_effect = httpx.ConnectError("gateway down")
        with patch.object(antigravity_catalog, "native_catalog", return_value=[{"id": exact, "installed": True}]), \
             patch.object(antigravity_agent, "run_antigravity_agent", AsyncMock(return_value="本机 Agent 回复")) as run:
            job = await self.send(room, delivery_mode="discussion", rounds=1, recipient_member_ids=["writer"], system_prompt="说明限制")
        self.catalog.assert_not_awaited()
        self.assertEqual(self.calls, [])
        run.assert_awaited_once()
        self.assertEqual(run.await_args.kwargs, {"model": "gemini-4-flash"})
        messages = json.loads(run.await_args.args[0].split("\n", 1)[1])
        self.assertEqual([item["role"] for item in messages], ["system", "user"])
        self.assertIn("保留具体事实", messages[0]["content"])
        self.assertIn("说明限制", messages[0]["content"])
        self.assertIn("继续讨论", messages[1]["content"])
        restored = workbench.JobManager(self.jobs.directory)
        restored.recover()
        result = restored.get(job["id"])["result"]["messages"][0]
        self.assertEqual(result["model"], exact)
        self.assertEqual(result["execution_model"], "gemini-4-flash")
        self.assertEqual(result["execution_label"], "Antigravity Agent")
        self.assertEqual(result["execution_source"], "native_agent")
        from backend.readiness import model_evidence
        receipt = model_evidence(restored.jobs)
        self.assertEqual(set(receipt), {exact})
        self.assertTrue(receipt[exact]["recent"])
        self.assertEqual(receipt[exact]["execution_source"], "native_agent")

    async def test_native_and_custom_api_run_their_own_turns_with_gateway_offline(self):
        from backend import readiness
        default = antigravity_catalog.DEFAULT_ID
        custom = "connection:fixture:api-alias"
        room = await self.native_room(peer_model=custom, coordinator=default)
        with patch.object(antigravity_catalog, "native_catalog", return_value=[{"id": default, "installed": True}]), \
             patch.object(antigravity_agent, "run_antigravity_agent", AsyncMock(return_value="Agent output")) as run, \
             patch.object(readiness, "preflight_connections", AsyncMock()) as preflight, \
             patch.object(group_chat, "request_options", side_effect=lambda payload, _: {"url": "https://fixture.invalid/v1/chat/completions", "json": payload}), \
             patch.object(workbench, "subscription_catalog", AsyncMock(side_effect=httpx.ConnectError("gateway down"))) as gateway, \
             patch.object(workbench, "model_catalog", self.endpoint_catalog), \
             patch.object(workbench, "connection_models", return_value=[{"id": custom}]):
            job = await self.send(room, delivery_mode="discussion", rounds=1)
        gateway.assert_awaited_once()
        preflight.assert_awaited_once_with([custom])
        self.assertEqual(run.await_count, 3)
        self.assertEqual([payload["model"] for payload in self.calls], [custom])
        self.assertEqual([message.get("execution_source") for message in job["result"]["messages"]],
                         ["native_agent", "native_agent", None, "native_agent"])

    async def test_unlisted_or_uninstalled_native_choice_does_not_contact_other_transports(self):
        exact = "agent:antigravity:gemini-4-unknown"
        default = antigravity_catalog.DEFAULT_ID
        room = await self.native_room(model=exact)
        with patch.object(antigravity_agent, "run_antigravity_agent", AsyncMock()) as run:
            for installed, status in [(True, 422), (False, 503)]:
                with patch.object(antigravity_catalog, "native_catalog", return_value=[{"id": default, "installed": installed}]):
                    response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), json={
                        "prompt": "检查身份", "delivery_mode": "discussion", "recipient_member_ids": ["writer"],
                    })
                self.assertEqual(response.status_code, status, response.text)
                self.assertIn("Antigravity", response.json()["detail"])
        run.assert_not_awaited()
        self.catalog.assert_not_awaited()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.jobs.jobs, {})

    async def test_native_automatic_group_plans_executes_and_reviews_text(self):
        default = antigravity_catalog.DEFAULT_ID
        room = await self.native_room(peer_model=default, coordinator=default)
        self.catalog.side_effect = httpx.ConnectError("gateway down")
        plan = {"title": "研究说明", "requirements": [{"id": "body", "kind": "text", "description": "研究说明"}],
                "steps": [{"id": "draft", "member_id": "writer", "instruction": "写出说明", "expected_output": "完整说明", "depends_on": []}]}
        assembly = {"title": "研究说明", "content": "# 研究说明\n\n已保存的研究说明。", "missing_outputs": []}
        review = {"goal_met": True, "missing_requirements": [], "checks": [{"requirement_id": "body", "met": True,
                  "evidence_status": "verified", "reason": "正文已完整说明"}], "revision_instructions": ""}
        with patch.object(antigravity_catalog, "native_catalog", return_value=[{"id": default, "installed": True}]), \
             patch.object(antigravity_agent, "run_antigravity_agent", AsyncMock(side_effect=[json.dumps(plan), "初稿文字", json.dumps(assembly), json.dumps(review)])) as run:
            job = await self.send(room, prompt="写一段研究说明", delivery_mode="auto", output_format="text",
                                  headers={"Origin": "http://localhost:5173"})
        self.catalog.assert_not_awaited()
        self.assertEqual(run.await_count, 4)
        self.assertEqual(self.calls, [])
        delivery = job["result"]["delivery"]
        self.assertEqual(delivery["status"], "complete", delivery["limitations"])
        self.assertEqual(delivery["execution_source"], "native_agent")
        self.assertEqual(delivery["steps"][0]["execution_source"], "native_agent")
        self.assertEqual(delivery["reviews"][0]["execution_source"], "native_agent")
        self.assertEqual(len([event for event in job["events"] if event.get("stage") == "native_text_response"]), 4)

    async def test_native_automatic_group_does_not_repeat_a_malformed_plan(self):
        default = antigravity_catalog.DEFAULT_ID
        room = await self.native_room(peer_model=default, coordinator=default)
        with patch.object(antigravity_catalog, "native_catalog", return_value=[{"id": default, "installed": True}]), \
             patch.object(antigravity_agent, "run_antigravity_agent", AsyncMock(return_value="不是有效计划")) as run:
            job = await self.send(room, delivery_mode="auto", output_format="text", headers={"Origin": "http://localhost:5173"})
        run.assert_awaited_once()
        self.assertEqual(job["result"]["delivery"]["status"], "blocked")
        self.assertFalse(job["result"]["delivery"]["steps"])
        self.assertEqual(self.calls, [])

    async def test_desktop_continuation_uses_its_own_task_across_feishu_and_routine_turns(self):
        from backend import coordination

        room = await self.room()
        root = await self.send(room, prompt="桌面报告原始目标", context_mode="fresh")
        feishu_prompt = "飞书独立任务"
        routine_prompt = "例程独立任务"
        feishu = await groups.submit_message(room["id"], groups.MessageRequest(prompt=feishu_prompt, context_mode="fresh"),
            room["project_id"], external_source={"platform": "feishu", "app_id": "app", "chat_id": "chat",
                                                 "sender_id": "sender", "config_revision": "revision"})
        await self.jobs.tasks[feishu["id"]]
        with patch.object(coordination, "run", AsyncMock(return_value={
            "delivery": {"status": "complete", "content": "例程成果"},
        })):
            routine = await groups.submit_message(room["id"],
                groups.MessageRequest(prompt=routine_prompt, context_mode="fresh", delivery_mode="auto"),
                room["project_id"], external_source={"platform": "routine", "run_id": str(uuid.uuid4())})
            await self.jobs.tasks[routine["id"]]

        self.calls.clear()
        followup = await self.send(room, prompt="修订桌面报告", context_mode="continue")
        self.assertEqual(followup["task_context"]["task_id"], root["id"])
        self.assertEqual([item["job_id"] for item in followup["context_history"]["references"]], [root["id"]])
        provider_input = str(self.calls)
        self.assertIn(root["prompt"], provider_input)
        self.assertNotIn(feishu_prompt, provider_input)
        self.assertNotIn(routine_prompt, provider_input)
        self.assertNotIn("例程成果", provider_input)
        response = await self.client.get(f"/api/groups/{room['id']}/messages", params=self.params(room))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([job["id"] for job in response.json()["jobs"]],
                         [root["id"], feishu["id"], routine["id"], followup["id"]])

    async def test_feishu_private_followups_use_reply_or_task_id_across_interleaved_jobs(self):
        from backend import coordination, feishu
        from backend.conversations import build_history
        from backend.feishu_store import ConfigInput, FeishuStore
        from backend.feishu_worker import normalize_event
        from backend.task_context import build_task_context

        room = await self.room()
        store = FeishuStore(self.root / "feishu")
        store.save_config(ConfigInput(enabled=True, app_id="cli_test", app_secret="test-secret", bindings=[
            {"chat_id": "oc_private", "project_id": self.project["id"], "room_id": room["id"],
             "allowed_sender_ids": ["ou_person"], "natural_language_tasks": True},
        ]))
        sdk = SimpleNamespace(reply=Mock(side_effect=lambda *_: f"om_receipt_{sdk.reply.call_count}"))
        controller = feishu.FeishuController(store, self.jobs, sdk_factory=lambda _: sdk)
        executions = {}
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def run(manager, job):
            executions[job["id"]] = job
            if job["prompt"].startswith("写独立报告苹果"):
                first_started.set()
                await release_first.wait()
            return {"delivery": {"status": "complete", "content": f"底稿：{job['prompt'].splitlines()[0]}"}}

        def send_feishu(text, parent_id=None):
            message = SimpleNamespace(message_id="om_" + uuid.uuid4().hex, chat_id="oc_private", chat_type="p2p", message_type="text",
                                      content=json.dumps({"text": text}), create_time=int(time.time() * 1000), mentions=[], parent_id=parent_id)
            sender = SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_person"))
            data = SimpleNamespace(header=SimpleNamespace(app_id="cli_test"), event=SimpleNamespace(message=message, sender=sender))
            event_id = store.ingest(normalize_event(data, "cli_test", "ou_bot"))
            return next(event["job_id"] for event in store.events() if event["id"] == event_id)

        with patch.object(coordination, "run", side_effect=run):
            first_id = send_feishu("写独立报告苹果")
            second_id = send_feishu("写独立报告香蕉")
            await controller.tick()
            await asyncio.wait_for(first_started.wait(), timeout=2)
            self.assertEqual(len(self.jobs.tasks), 2)
            followup_id = send_feishu("把这份报告译成英文", parent_id="om_receipt_1")
            second_followup_id = send_feishu(f"继续：{second_id} 改成三段")
            await controller.tick()
            self.assertEqual(self.jobs.get(followup_id)["external_source"]["parent_job_id"], first_id)
            self.assertEqual(self.jobs.get(second_followup_id)["external_source"]["parent_job_id"], second_id)
            release_first.set()
            await asyncio.gather(*self.jobs.tasks.values())

        first_followup = executions[followup_id]
        second_followup = executions[second_followup_id]
        self.assertIn("底稿：写独立报告苹果", first_followup["prompt"])
        self.assertNotIn("香蕉", first_followup["prompt"])
        self.assertIn("底稿：写独立报告香蕉", second_followup["prompt"])
        self.assertNotIn("苹果", second_followup["prompt"])
        self.assertNotIn("苹果", executions[second_id]["prompt"])
        self.assertEqual(first_followup["_task_context"]["revision"], 2)
        self.assertFalse(first_followup["group_native_allowed"])
        self.assertEqual(first_followup["tools"], [])
        self.assertEqual(first_followup["mcp_server_ids"], [])

        recovered = workbench.JobManager(self.jobs.directory)
        recovered.recover()
        persisted = recovered.get(followup_id)
        self.assertEqual([turn["job_id"] for turn in build_history(recovered.jobs, persisted)["turns"]], [first_id])
        self.assertEqual(build_task_context(recovered.jobs, persisted)["artifact"]["job_id"], first_id)
        del recovered.jobs[first_id]
        with self.assertRaises(HTTPException):
            build_history(recovered.jobs, persisted)
        with self.assertRaises(HTTPException):
            build_task_context(recovered.jobs, persisted)

    async def test_board_links_real_group_sends_and_lists_empty_rooms(self):
        from backend import todo_board

        room = await self.room()
        empty = await self.room(title="等待任务")
        personal_team = self.teams.put(TeamRequest(name="Personal writers", members=self.team["members"]))
        personal = await self.room(title="个人讨论", project_id=None, team_id=personal_team["id"])
        unregistered_team = self.teams.put(TeamRequest(name="Archived writers", project_id=self.other["id"], members=self.team["members"]))
        unregistered = await self.room(project_id=self.other["id"], team_id=unregistered_team["id"])
        self.projects.remove(self.other["id"])

        catalog = await self.client.get("/api/groups/catalog")
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertCountEqual(catalog.json(), [{key: item[key] for key in ("id", "project_id", "title")}
                                               for item in (room, empty, personal)])
        self.assertNotIn(unregistered["id"], {item["id"] for item in catalog.json()})
        scoped = await self.client.get("/api/groups", params=self.params(room))
        self.assertCountEqual([item["id"] for item in scoped.json()], [room["id"], empty["id"]])

        self.api.include_router(todo_board.router)
        with (patch.object(todo_board, "BOARD_FILE", self.root / "board.json"), patch.object(todo_board, "_cache", None),
              patch.object(self.jobs, "_todo_sync_enabled", True)):
            jobs = [(await self.send(item, recipient_member_ids=["writer"]), item) for item in (room, personal)]
            response = await self.client.get("/api/todo")
            self.assertEqual(response.status_code, 200, response.text)
            cards = {card["external_source"]["task_id"]: card for card in response.json()}
            self.assertEqual(set(cards), {job["id"] for job, _ in jobs})
            for job, item in jobs:
                card = cards[job["id"]]
                self.assertEqual((card["project_id"], card["room_id"]), (item["project_id"], item["id"]))
                self.assertEqual(card["result_ref"]["room_id"], item["id"])
                self.assertEqual(card["status"], "done")

    async def test_feishu_bot_mirrors_the_accepted_job_and_retries_a_failed_board_write(self):
        import time

        from backend import feishu, todo_board
        from backend.feishu_store import ConfigInput, FeishuStore

        room = await self.room()
        other_room = await self.room(title="独立项目群")
        self.api.include_router(todo_board.router)
        intake = FeishuStore(self.root / "feishu")
        intake.save_config(ConfigInput(enabled=True, app_id="cli_fixture", app_secret="fixture-only", bindings=[{
            "chat_id": "oc_fixture", "name": "飞书测试群", "project_id": room["project_id"], "room_id": room["id"],
            "allowed_sender_ids": ["ou_fixture"],
        }]))
        reply = AsyncMock()
        controller = feishu.FeishuController(intake, self.jobs)
        event = {
            "app_id": "cli_fixture", "sender_type": "user", "sender_id": "ou_fixture", "chat_id": "oc_fixture",
            "chat_type": "group", "message_id": "om_fixture", "message_type": "text", "text": "/modeldesk task 编制验收记录",
            "create_time": str(int(time.time() * 1000)),
        }
        worker = AsyncMock()  # Hold execution at the accepted checkpoint without a model call.
        from backend.state_db import StateDB
        with (patch.object(todo_board, "BOARD_FILE", self.root / "board.json"), patch.object(todo_board, "_cache", None),
              patch.object(self.jobs, "_todo_sync_enabled", True), patch.object(self.jobs, "run", worker),
              patch.object(controller, "reply_once", reply)):
            identifier = intake.ingest(event)
            with (patch.object(StateDB, "upsert_todo_task", side_effect=OSError("temporary board write failure")),
                  self.assertLogs("backend.todo_sync", "ERROR")):
                await controller.tick()
            receipt = intake.events()[0]
            self.assertEqual(receipt["state"], "monitoring")
            job = self.jobs.get(receipt["job_id"])
            self.assertEqual(job["external_source"]["message_id"], event["message_id"])
            self.assertIsNotNone(self.jobs.db.get_workbench_job(job["id"]))

            listed = await self.client.get("/api/todo", params=self.params(room, room_id=room["id"]))
            self.assertEqual(listed.status_code, 200, listed.text)
            card, = listed.json()
            self.assertEqual(card["title"], "编制验收记录")
            self.assertEqual(card["source_label"], "飞书")
            self.assertEqual(card["external_source"], {"platform": "workbench", "task_id": job["id"]})
            self.assertEqual(card["result_ref"], {"kind": "workbench", "id": job["id"], "project_id": room["project_id"],
                                                 "room_id": room["id"], "source_run_id": None})
            unrelated = await self.client.get("/api/todo", params=self.params(other_room, room_id=other_room["id"]))
            self.assertEqual(unrelated.json(), [])

            self.assertEqual(intake.ingest(event), identifier)
            await controller.tick()
            job["status"] = "running"
            self.jobs.save(job)
            running, = (await self.client.get("/api/todo")).json()
            self.assertEqual((running["id"], running["status"]), (card["id"], "doing"))
            self.assertEqual(len(self.jobs.jobs), 1)
            worker.assert_awaited_once()
            reply.assert_awaited_once()

    async def test_room_with_only_a_manual_board_card_cannot_be_deleted(self):
        from backend import todo_board

        room = await self.room()
        self.api.include_router(todo_board.router)
        with (patch.object(todo_board, "BOARD_FILE", self.root / "board.json"), patch.object(todo_board, "_cache", None)):
            made = await self.client.post("/api/todo", json={"title": "记录验收标准", "project_id": room["project_id"], "room_id": room["id"]})
            self.assertEqual(made.status_code, 200, made.text)
            with self.assertRaises(HTTPException) as active:
                self.rooms.hard_delete(room["id"], room["project_id"])
            self.assertEqual(active.exception.status_code, 409)
            archived = await self.client.delete(f"/api/todo/{made.json()['id']}")
            self.assertEqual(archived.status_code, 200, archived.text)
            with self.assertRaises(HTTPException) as historical:
                self.rooms.hard_delete(room["id"], room["project_id"])
            self.assertEqual(historical.exception.status_code, 409)

    async def test_restart_imports_only_verified_missing_room_jobs_and_preserves_board_work(self):
        from backend import todo_board
        from backend.todo_sync import sync_task, workbench_card, workbench_card_state

        room = await self.room()
        missing, archived, manual, cancelled = [await self.send(room, recipient_member_ids=["writer"]) for _ in range(4)]
        missing["external_source"] = {"platform": "feishu", "message_id": "om_saved_fixture"}
        self.jobs.save(missing)
        board_file = self.root / "board.json"
        self.api.include_router(todo_board.router)
        with (patch.object(todo_board, "BOARD_FILE", board_file), patch.object(todo_board, "_cache", None)):
            for job in (archived, manual):
                sync_task("workbench", job["id"], **workbench_card(job, *workbench_card_state(job)))
                job["status"] = "running"
                self.jobs.save(job)
            todo_board.archive_external_task({"platform": "workbench", "task_id": archived["id"]})
            listed = await self.client.get("/api/todo")
            card_id = listed.json()[0]["id"]
            moved = await self.client.put(f"/api/todo/{card_id}", json={"board_status": "review", "title": "验收说明"})
            self.assertEqual(moved.status_code, 200, moved.text)
            self.jobs.save({**cancelled, "status": "cancelled"})
            for scope in ({"group_room_id": None}, {"project_id": self.other["id"]}, {"conversation_id": str(uuid.uuid4())}):
                self.jobs.save({**missing, **scope, "id": str(uuid.uuid4())})
            standalone = {**missing, "id": str(uuid.uuid4()), "mode": "chat", "group_room_id": None, "status": "running"}
            self.jobs.save(standalone)
            sync_task("workbench", standalone["id"], **workbench_card(standalone, *workbench_card_state(standalone)))

            restored = workbench.JobManager(self.jobs.directory)
            restored._todo_sync_enabled = True
            restored.recover()
            response = await self.client.get("/api/todo", params={"archived": True, "project_id": room["project_id"], "room_id": room["id"]})
            self.assertEqual(response.status_code, 200, response.text)
            cards = {card["external_source"]["task_id"]: card for card in response.json()}
            self.assertEqual(set(cards), {missing["id"], archived["id"], manual["id"]})
            all_cards = {card["external_source"]["task_id"]: card for card in
                         (await self.client.get("/api/todo", params={"archived": True})).json()}
            self.assertEqual(set(all_cards), {*cards, standalone["id"]})
            standalone_card = all_cards[standalone["id"]]
            self.assertEqual((standalone_card["room_id"], standalone_card["source_status"], standalone_card["status"]), (None, "blocked", "blocked"))
            self.assertEqual(cards[missing["id"]]["status"], "done")
            self.assertEqual(cards[missing["id"]]["source_label"], "飞书")
            self.assertEqual(cards[missing["id"]]["result_ref"]["id"], missing["id"])
            self.assertTrue(cards[archived["id"]]["archived"])
            self.assertEqual(cards[manual["id"]]["id"], card_id)
            self.assertEqual(cards[manual["id"]]["status"], "review")
            self.assertEqual(cards[manual["id"]]["source_status"], "blocked")
            self.assertEqual(cards[manual["id"]]["title"], "验收说明")
            from backend.state_db import StateDB
            checkpoint = todo_board._db().list_todo_tasks(include_archived=True)
            with patch.object(StateDB, "upsert_todo_task", wraps=StateDB.upsert_todo_task, autospec=True) as upsert:
                restored.recover()
                self.assertEqual(upsert.call_count, 0)
            self.assertEqual(todo_board._db().list_todo_tasks(include_archived=True), checkpoint)

    async def test_concurrent_message_retries_dispatch_once_and_replay_after_restart(self):
        room = await self.room()
        receipt = str(uuid.uuid4())
        first, second = await asyncio.gather(*(
            self.send(room, wait=False, recipient_member_ids=["writer"], client_request_id=receipt)
            for _ in range(2)
        ))
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["group_client_request_id"], receipt)
        self.assertEqual(self.catalog.await_count, 1)
        if self.jobs.tasks:
            await asyncio.gather(*self.jobs.tasks.values())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(groups.room_jobs(room)), 1)

        restored = workbench.JobManager(self.root / "jobs")
        restored.recover()
        self.catalog.side_effect = RuntimeError("model connection unavailable")
        with patch.object(workbench, "manager", restored):
            replayed = await self.send(room, wait=False, recipient_member_ids=["writer"], client_request_id=receipt)
            self.assertEqual(replayed["id"], first["id"])
            self.assertEqual(replayed["status"], "complete")
            self.assertEqual(self.catalog.await_count, 1)
            path = f"/api/groups/{room['id']}/messages"
            conflicting = await self.client.post(path, params=self.params(room), json={"prompt": "不同的消息", "client_request_id": receipt})
            self.assertEqual(conflicting.status_code, 409, conflicting.text)
            foreign = await self.client.post(path, params={"project_id": self.other["id"]}, json={"prompt": "继续讨论", "client_request_id": receipt})
            self.assertEqual(foreign.status_code, 403, foreign.text)
        self.assertEqual(len(self.calls), 1)

    async def test_message_receipt_is_scoped_to_room_and_legacy_sends_remain_distinct(self):
        room = await self.room()
        other_room = await self.room()
        receipt = str(uuid.uuid4())
        first = await self.send(room, recipient_member_ids=["writer"], client_request_id=receipt)
        second = await self.send(other_room, recipient_member_ids=["writer"], client_request_id=receipt)
        third = await self.send(room, recipient_member_ids=["writer"])
        fourth = await self.send(room, recipient_member_ids=["writer"])
        self.assertEqual(len({job["id"] for job in (first, second, third, fourth)}), 4)
        self.assertTrue(all("group_client_request_id" not in job for job in (third, fourth)))
        self.assertEqual(len(self.calls), 4)

    async def test_scheduling_failure_does_not_leave_a_queued_receipt(self):
        room = await self.room()
        receipt = str(uuid.uuid4())
        path = f"/api/groups/{room['id']}/messages"
        async with self.client_type(transport=httpx.ASGITransport(app=self.api, raise_app_exceptions=False), base_url="http://local") as client:
            with patch.object(workbench.asyncio, "create_task", side_effect=RuntimeError("scheduler unavailable")):
                failed = await client.post(path, params=self.params(room), json={"prompt": "继续讨论", "client_request_id": receipt, "recipient_member_ids": ["writer"]})
        self.assertEqual(failed.status_code, 500, failed.text)
        self.assertEqual(self.jobs.jobs, {})
        self.assertEqual(self.jobs.tasks, {})
        self.assertEqual(self.jobs.wakeups, {})
        self.assertEqual(list(self.jobs.directory.glob("*.json")), [])
        self.assertEqual(self.jobs.db.list_workbench_jobs(), [])
        self.assertEqual(self.calls, [])
        job = await self.send(room, recipient_member_ids=["writer"], client_request_id=receipt)
        self.assertEqual(job["group_client_request_id"], receipt)
        self.assertEqual(len(self.calls), 1)

    async def test_failure_after_job_admission_recovers_original_receipt(self):
        room = await self.room()
        receipt = str(uuid.uuid4())
        path = f"/api/groups/{room['id']}/messages"
        body = {"prompt": "继续讨论", "client_request_id": receipt, "recipient_member_ids": ["writer"]}
        async with self.client_type(transport=httpx.ASGITransport(app=self.api, raise_app_exceptions=False), base_url="http://local") as client:
            with patch.object(self.rooms, "save", side_effect=OSError("room timestamp write failed")):
                response = await client.post(path, params=self.params(room), json=body)
        self.assertEqual(response.status_code, 500)
        accepted, = self.jobs.jobs.values()
        self.catalog.side_effect = RuntimeError("model connection unavailable")
        replayed = await self.send(room, **body)
        self.assertEqual(replayed["id"], accepted["id"])
        self.assertEqual(self.catalog.await_count, 1)
        self.assertEqual(len(self.calls), 1)

    async def test_qualified_mcp_group_http_delivers_scoped_verified_worker_bytes(self):
        import socket
        import subprocess
        import sys

        from backend import coordination, mcp_agent
        from backend.harness import context
        from backend.harness.store import RunStore

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        process = subprocess.Popen([sys.executable, "-m", "scripts.qualified_mcp_demo", "--port", str(port)],
                                   cwd=Path(__file__).resolve().parents[1], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait, 5)
        self.addCleanup(lambda: process.terminate() if process.poll() is None else None)
        async with asyncio.timeout(8):
            while True:
                self.assertIsNone(process.poll(), "MCP reference server did not start")
                try:
                    _, connection = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(.05)
                else:
                    connection.close()
                    await connection.wait_closed()
                    break
        registration = await self.client.post("/api/platform/mcp", json={"name": "qualified demo", "project_id": self.project["id"],
            "url": f"http://127.0.0.1:{port}/mcp", "allowed_tools": ["plan_document", "render_document"]})
        self.assertEqual(registration.status_code, 201, registration.text)
        resource = registration.json()
        self.team = self.teams.put(TeamRequest(name="qualified demo", project_id=self.project["id"], coordinator_model="a",
            coordinator_member_id="planner", members=[
                {"id": "planner", "name": "统筹", "kind": "mcp", "mcp_server_id": resource["id"], "mcp_tool": "plan_document", "mcp_can_plan": True},
                {"id": "worker", "name": "撰稿", "kind": "mcp", "mcp_server_id": resource["id"], "mcp_tool": "render_document", "mcp_document_worker": True,
                 "required": True, "expected_output": "可下载的任务简报"}]))
        room = await self.room()
        path = f"/api/groups/{room['id']}/messages"
        body = {"prompt": "为火山展览准备一份任务简报", "delivery_mode": "auto", "output_format": "text", "document_formats": []}
        headers = {"origin": "http://localhost:5173"}
        rejected = await self.client.post(path, params=self.params(room), json={**body, "recipient_member_ids": ["planner"]}, headers=headers)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        remote = await self.client.post(path, params=self.params(room), json=body, headers={**headers, "x-modeldesk-remote": "phone"})
        self.assertEqual(remote.status_code, 403, remote.text)

        stages = []
        async def editor(_job, _model, _system, _prompt, validate, _delivery, stage, *_args, **_kwargs):
            stages.append(stage)
            if stage == "assembly":
                return validate(json.dumps({"title": "任务简报", "content": "火山展览任务简报。", "missing_outputs": []}))
            self.assertEqual(stage, "review")
            return validate(json.dumps({"goal_met": True, "missing_requirements": [], "revision_instructions": "",
                "checks": [{"requirement_id": "brief", "met": True, "evidence_status": "verified", "reason": "已取得文档"}]}))

        receipts = RunStore(self.root / "mcp")
        with (
            patch.object(group_chat.httpx, "AsyncClient", self.client_type),
            patch.object(coordination, "structured_output", editor),
            patch.object(mcp_agent, "resources", self.resources),
            patch.object(context, "resources", self.resources),
            patch.object(mcp_agent, "STORE", receipts),
        ):
            discovered = await self.client.post(f"/api/platform/mcp/{resource['id']}/discover")
            self.assertEqual(discovered.status_code, 200, discovered.text)
            request_body = {**body, "client_request_id": str(uuid.uuid4())}
            created, replayed = await asyncio.gather(*(
                self.client.post(path, params=self.params(room), json=request_body, headers=headers) for _ in range(2)
            ))
            self.assertEqual(created.status_code, 202, created.text)
            self.assertEqual(replayed.status_code, 202, replayed.text)
            identifier = created.json()["id"]
            self.assertEqual(replayed.json()["id"], identifier)
            self.assertEqual(len(groups.room_jobs(room)), 1)
            task = self.jobs.tasks.get(identifier)
            if task:
                async with asyncio.timeout(20):
                    await task
            job = self.jobs.get(identifier)
            self.assertEqual(job["status"], "complete", job.get("error"))
            delivery = job["result"]["delivery"]
            self.assertEqual(delivery["status"], "complete", delivery)
            self.assertEqual(stages, ["assembly", "review"])
            self.assertEqual(delivery["workflow"]["planner"]["status"], "accepted")
            self.assertEqual(delivery["workflow"]["planner"]["dispatch_count"], 1)
            step, = delivery["steps"]
            self.assertEqual(step["member_id"], "worker")
            self.assertEqual(step["dispatch_count"], 1)
            document = step["worker_document"]
            downloaded = await self.client.get(document["download_url"])
            self.assertEqual(downloaded.status_code, 200, downloaded.text)
            self.assertIn(body["prompt"].encode(), downloaded.content)
            self.assertEqual(document["sha256"], hashlib.sha256(downloaded.content).hexdigest())
            self.assertEqual(document["size"], len(downloaded.content))
            self.assertEqual(downloaded.headers["content-disposition"], 'attachment; filename="task-brief.txt"')
            foreign = await self.client.get(document["download_url"].split("?")[0], params={"project_id": self.other["id"]})
            self.assertEqual(foreign.status_code, 403)
            record = json.loads((receipts.directory / (document["id"] + ".json")).read_text())
            self.assertEqual(record["dispatch_count"], 1)
            record["output"] += "changed"
            receipts.save(record)
            self.assertEqual((await self.client.get(document["download_url"])).status_code, 409)

    async def test_room_snapshot_project_scope_and_reloading(self):
        room = await self.room()
        self.assertEqual((await self.client.get("/api/groups")).json(), [])
        self.assertEqual(len((await self.client.get("/api/groups", params=self.params(room))).json()), 1)
        for suffix in ["", "/messages"]:
            response = await self.client.get(f"/api/groups/{room['id']}{suffix}", params={"project_id": self.other["id"]})
            self.assertEqual(response.status_code, 403)
        changed = TeamRequest.model_validate({key: self.team[key] for key in TeamRequest.model_fields if key in self.team})
        changed.members[0].role = "changed role"
        self.teams.put(changed, self.team["id"])
        self.teams.archive(self.team["id"], self.project["id"])
        reloaded = groups.RoomStore(self.root / "rooms").get(room["id"], room["project_id"])
        self.assertEqual(reloaded["team_snapshot"], room["team_snapshot"])
        job = await self.send(room, recipient_member_ids=["writer"])
        self.assertIn("给出初稿", self.calls[0]["messages"][0]["content"])
        self.assertNotIn("changed role", str(self.calls))
        self.assertEqual(job["group_team_snapshot"], room["team_snapshot"])
        self.assertEqual(self.rooms.db.path.stat().st_mode & 0o777, 0o600)

    async def test_old_team_and_room_defaults_preserve_original_snapshot_and_hash(self):
        team_path = self.teams.atomic.directory / (self.team["id"] + ".json")
        legacy = json.loads(team_path.read_text())
        legacy.pop("coordinator_model")
        for member in legacy["members"]:
            member.pop("kind")
        team_path.write_text(json.dumps(legacy))
        original_team = team_path.read_bytes()
        loaded = self.teams.get(self.team["id"], self.project["id"])
        self.assertIsNone(loaded["coordinator_model"])
        self.assertEqual(loaded["members"][0]["kind"], "model")
        self.assertEqual(team_path.read_bytes(), original_team)
        room = await self.room()
        room["team_snapshot"] = legacy
        self.rooms.save(room)
        original_room = self.rooms.db.get_group_room_raw(room["id"])
        restored = self.rooms.get(room["id"], self.project["id"])
        self.assertEqual(restored["team_revision"], groups.team_revision(legacy))
        self.assertEqual(restored["team_snapshot"], legacy)
        self.assertEqual(self.rooms.db.get_group_room_raw(room["id"]), original_room)
        await self.send(restored)
        self.assertEqual([call["model"] for call in self.calls], ["a", "b"])

    async def test_mixed_roster_uses_real_models_and_saved_coordinator_phases(self):
        roster = [{"id": "writer", "name": "研究员", "model": "a", "role": "分析证据"},
                  {"id": "coder", "name": "Codex 工程师", "kind": "codex", "role": "实现代码"},
                  {"id": "claude", "name": "Claude 工程师", "kind": "claude", "model": "sonnet", "role": "审查代码"},
                  {"id": "muse", "name": "Muse 创作者", "kind": "muse", "role": "完成素材"}]
        self.team = self.teams.put(TeamRequest(name="混合 Agent 群", project_id=self.project["id"], members=roster, coordinator_model="b"))
        room = await self.room()
        result = await self.send(room)
        self.assertEqual(result["models"], ["a", "b"])
        self.assertEqual([call["model"] for call in self.calls], ["b", "a", "b"])
        self.assertEqual([item["phase"] for item in result["result"]["messages"]], ["plan", "reply", "synthesis"])
        self.assertEqual(result["result"]["recipient_member_ids"], ["writer"])
        self.assertIn("Muse 创作者", self.calls[0]["messages"][0]["content"])
        self.assertIn("必须由用户明确派发", self.calls[0]["messages"][0]["content"])
        self.assertIn("OUTPUT_a_2", str(self.calls[2]))
        self.calls.clear()
        targeted = await self.send(room, recipient_member_ids=["writer"])
        self.assertFalse(targeted["group_broadcast"])
        self.assertEqual([call["model"] for call in self.calls], ["a"])
        denied = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), json={"prompt": "execute", "recipient_member_ids": ["coder"]})
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertIn("实际运行时", denied.text)

    async def test_agent_only_roster_can_discuss_via_explicit_saved_coordinator(self):
        self.team = self.teams.put(TeamRequest(name="执行组", project_id=self.project["id"], coordinator_model="b", members=[
            {"id": "coder", "name": "代码 Agent", "kind": "codex"}, {"id": "muse", "name": "Muse", "kind": "muse"}]))
        result = await self.send(await self.room())
        self.assertEqual([call["model"] for call in self.calls], ["b", "b"])
        self.assertEqual([item["phase"] for item in result["result"]["messages"]], ["plan", "synthesis"])
        self.assertEqual(result["result"]["recipient_member_ids"], [])

    async def test_automatic_delivery_requires_local_same_origin_before_creating_work(self):
        room = await self.room()
        endpoint = f"/api/groups/{room['id']}/messages"
        body = {"prompt": "完成文章", "delivery_mode": "auto"}
        for headers in [{}, {"Origin": "https://untrusted.example"},
                        {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "cross-site"}]:
            response = await self.client.post(endpoint, params=self.params(room), json=body, headers=headers)
            self.assertEqual(response.status_code, 403, response.text)
        async with self.client_type(transport=httpx.ASGITransport(app=self.api, client=("192.0.2.1", 12345)),
                                    base_url="http://local") as nonlocal_client:
            response = await nonlocal_client.post(endpoint, params=self.params(room), json=body,
                                                   headers={"Origin": "http://localhost:5173"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertFalse(self.jobs.jobs)
        self.assertFalse(self.calls)
        self.catalog.assert_not_awaited()

    async def test_automatic_authority_is_derived_from_transport_not_json_fields(self):
        room = await self.room()
        endpoint = f"/api/groups/{room['id']}/messages"
        body = {"prompt": "完成文章", "delivery_mode": "auto"}
        headers = {"Origin": "http://localhost:5173"}
        for field in ["group_runtime_allowed", "group_native_allowed"]:
            denied = await self.client.post(endpoint, params=self.params(room),
                                             json={**body, field: True}, headers=headers)
            self.assertEqual(denied.status_code, 422, denied.text)
        with patch.object(self.jobs, "run", AsyncMock()):
            local = await self.client.post(endpoint, params=self.params(room), json=body, headers=headers)
            flagged = await self.client.post(endpoint, params=self.params(room), json=body,
                                              headers={**headers, "X-ModelDesk-Remote": "phone"})
        self.assertEqual(local.status_code, 202, local.text)
        self.assertTrue(local.json()["group_runtime_allowed"])
        self.assertTrue(local.json()["group_native_allowed"])
        self.assertEqual(flagged.status_code, 202, flagged.text)
        self.assertTrue(flagged.json()["group_runtime_allowed"])
        self.assertFalse(flagged.json()["group_native_allowed"])

    async def test_background_delegation_is_persisted_before_execution(self):
        room = await self.room()
        endpoint = f"/api/groups/{room['id']}/messages"
        headers = {"Origin": "http://localhost:5173"}
        with patch.object(self.jobs, "run", AsyncMock()):
            response = await self.client.post(endpoint, params=self.params(room), headers=headers,
                json={"prompt": "完成后通知我", "delivery_mode": "auto", "background_mode": True})
            legacy = await self.client.post(endpoint, params=self.params(room), headers=headers,
                json={"prompt": "仅执行本轮", "delivery_mode": "auto"})
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()
        self.assertNotIn("background_mode", job)
        self.assertEqual(job["autonomy"]["state"], "running")
        self.assertEqual(job["autonomy"]["attempts"], 0)
        self.assertEqual(job["autonomy"]["max_attempts"], 2)
        persisted = self.jobs.db.get_workbench_job(job["id"])
        self.assertEqual(persisted["autonomy"], job["autonomy"])
        self.assertNotIn("autonomy", legacy.json())

    async def test_channel_authorization_rechecked_after_async_admission_validation(self):
        room = await self.room()
        entered, release = asyncio.Event(), asyncio.Event()
        allowed = True
        async def catalog():
            entered.set()
            await release.wait()
            return ["a", "b"]
        def guard():
            if not allowed:
                raise HTTPException(403, "channel disabled")
        with patch.object(workbench, "model_catalog", side_effect=catalog):
            pending = asyncio.create_task(groups.submit_message(room["id"], groups.MessageRequest(prompt="task", delivery_mode="auto", background_mode=True),
                                         room["project_id"], admission_check=guard))
            await entered.wait()
            allowed = False
            release.set()
            with self.assertRaises(HTTPException) as denied:
                await pending
        self.assertEqual(denied.exception.status_code, 403)
        self.assertFalse(self.jobs.jobs)

    async def test_paired_phone_automatic_delivery_can_never_gain_native_authority(self):
        from backend import remote_access
        room = await self.room()
        origin = "https://modeldesk-test.example.ts.net:8443"
        auth = remote_access.RemoteStore(self.root / "phone-auth")
        auth.configure(origin)
        frontend = self.root / "phone-ui"
        frontend.mkdir()
        (frontend / "index.html").write_text("<html>ModelDesk</html>")
        gateway = remote_access.create_gateway(auth, frontend=frontend,
                    upstream_transport=httpx.ASGITransport(app=self.api, client=("127.0.0.1", 8766)))
        # This path exercises the real gateway and local route. No provider or
        # native execution is needed to verify the resulting server authority.
        with patch.object(self.jobs, "run", AsyncMock()), \
             patch.object(group_chat.httpx, "AsyncClient", self.client_type):
            async with gateway.router.lifespan_context(gateway):
                async with self.client_type(transport=httpx.ASGITransport(app=gateway), base_url=origin) as phone:
                    pairing = await phone.post("/remote/pair", json={"code": auth.create_pairing("test phone")["code"]},
                                                 headers={"Origin": origin})
                    self.assertEqual(pairing.status_code, 200, pairing.text)
                    response = await phone.post(f"/api/groups/{room['id']}/messages", params=self.params(room),
                        json={"prompt": "完成文章", "delivery_mode": "auto"},
                        headers={"Origin": origin, "X-ModelDesk-Remote": "", "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["group_delivery_mode"], "auto")
        self.assertTrue(response.json()["group_runtime_allowed"])
        self.assertFalse(response.json()["group_native_allowed"])
        self.assertFalse(self.calls)

    async def test_runtime_context_only_quotes_completed_scoped_frozen_deliveries(self):
        from backend import group_tasks
        room = await self.room()
        output = "ACTUAL_AGENT_OUTPUT_935 " * 200
        record = {"id": str(uuid.uuid4()), "project_id": self.project["id"], "room_id": room["id"], "member_id": "writer",
                  "member": {"name": "代码 Agent"}, "engine": "codex", "kind": "code", "status": "complete",
                  "output": output, "created_at": "2026-10-15T10:00:00+00:00", "diff_sha256": "f" * 64, "exit_code": 0}
        records = {record["id"]: record}
        for changes in [{"project_id": self.other["id"], "output": "FOREIGN"}, {"status": "running", "output": "NOT_COMPLETE"}]:
            other = {**record, **changes, "id": str(uuid.uuid4())}
            records[other["id"]] = other
        with patch.object(group_tasks.manager, "records", records):
            job = await self.send(room, recipient_member_ids=["writer"])
            record["output"] = "CHANGED_LATER"
        source = job["group_agent_sources"][0]
        self.assertEqual(len(job["group_agent_sources"]), 1)
        self.assertEqual(source["output_sha256"], hashlib.sha256(output.encode()).hexdigest())
        self.assertEqual(len(source["output"]), 2000)
        self.assertTrue(source["truncated"])
        self.assertEqual(source["patch_sha256"], "f" * 64)
        self.assertIn("ACTUAL_AGENT_OUTPUT_935", str(self.calls[0]))
        self.assertNotIn("FOREIGN", str(self.calls[0]))
        self.assertNotIn("NOT_COMPLETE", str(self.calls[0]))

        self.calls.clear()
        record["output"] = output
        with patch.object(group_tasks.manager, "records", records):
            fresh = await self.send(room, context_mode="fresh", recipient_member_ids=["writer"])
        self.assertFalse(fresh.get("group_agent_sources"))
        self.assertNotIn("ACTUAL_AGENT_OUTPUT_935", str(self.calls))

        current = {**record, "id": str(uuid.uuid4()), "created_at": workbench.now(), "output": "CURRENT_AGENT_OUTPUT"}
        records[current["id"]] = current
        self.calls.clear()
        with patch.object(group_tasks.manager, "records", records):
            followup = await self.send(room, context_mode="continue", recipient_member_ids=["writer"])
        self.assertEqual([source["task_id"] for source in followup["group_agent_sources"]], [current["id"]])
        self.assertIn("CURRENT_AGENT_OUTPUT", str(self.calls))
        self.assertNotIn("ACTUAL_AGENT_OUTPUT_935", str(self.calls))

    async def test_group_metadata_cannot_override_saved_coordinator_or_broadcast_targets(self):
        room = await self.room()
        request = workbench.JobRequest(mode="group", prompt="test", models=["a", "b"], project_id=self.project["id"], conversation_id=room["id"])
        meta = {"group_room_id": room["id"], "group_team_snapshot": room["team_snapshot"], "group_recipient_member_ids": ["writer", "reviewer"],
                "group_broadcast": True, "group_coordinator_model": None}
        groups.validate_job_creation(request, meta, groups._ROOM_WRITE)
        for changes in [{"group_coordinator_model": "attacker"}, {"group_recipient_member_ids": ["writer"]}]:
            with self.assertRaises(HTTPException) as caught:
                groups.validate_job_creation(request, {**meta, **changes}, groups._ROOM_WRITE)
            self.assertEqual(caught.exception.status_code, 403)

    async def test_targeted_actual_dispatch_and_shared_history(self):
        room = await self.room()
        first = await self.send(room, prompt="记住项目代号 ROOM_ALPHA_735", recipient_member_ids=["writer"])
        second = await self.send(room, prompt="检查作者上一轮的内容", recipient_member_ids=["reviewer"])
        third = await self.send(room, recipient_member_ids=["reviewer", "writer"])
        self.assertEqual([call["model"] for call in self.calls], ["a", "b", "a", "b"])
        self.assertIn("ROOM_ALPHA_735", str(self.calls[1]))
        self.assertIn("OUTPUT_a_1", str(self.calls[1]))
        self.assertIn("OUTPUT_a_3", str(self.calls[3]))
        self.assertEqual(first["models"], ["a", "b"])
        self.assertEqual(second["result"]["recipient_models"], ["b"])
        self.assertEqual(second["result"]["messages"][0]["member_name"], "审稿人")
        self.assertEqual(second["result"]["messages"][0]["member_id"], "reviewer")
        self.assertEqual(third["group_recipient_member_ids"], ["writer", "reviewer"])
        self.assertEqual(second["context_history"]["used_turns"], 1)
        self.assertEqual(second["tools"], [])
        self.assertTrue(any(event.get("member_name") == "审稿人" for event in second["events"]))

    async def test_same_model_members_keep_separate_roles_mentions_history_and_artifacts(self):
        from backend.artifacts import selected_artifact
        from backend.conversations import deliverables
        roster = [
            {"id": "product", "name": "产品经理", "model": "a", "role": "PRODUCT_ROLE_18 明确产品目标"},
            {"id": "research", "name": "市场调研员", "model": "a", "role": "RESEARCH_ROLE_27 核实市场证据"},
            {"id": "decision", "name": "决策者", "model": "a", "role": "DECISION_ROLE_39 比较方案并决策"},
        ]
        self.team = self.teams.put(TeamRequest(name="同一模型的不同角色", project_id=self.project["id"], members=roster))
        room = await self.room()
        self.assertEqual(self.rooms.get(room["id"], room["project_id"])["team_snapshot"]["members"], [{"kind": "model", "skill_ids": [], **member} for member in roster])
        first = await self.send(room, prompt="请共同规划产品", rounds=2)
        self.assertEqual(first["models"], ["a"])
        self.assertEqual([call["model"] for call in self.calls], ["a"] * 6)
        self.assertEqual(first["result"]["recipient_member_ids"], [member["id"] for member in roster])
        self.assertEqual([message["member_id"] for message in first["result"]["messages"]], ["product", "research", "decision"] * 2)
        for index, call in enumerate(self.calls):
            role = roster[index % 3]
            system = call["messages"][0]["content"]
            self.assertIn(role["role"], system)
            self.assertIn(role["id"], system)
            for other in roster:
                if other["id"] != role["id"]:
                    self.assertNotIn(other["role"], system)
            if index:
                self.assertIn(f"OUTPUT_a_{index}", str(call["messages"]))
                self.assertIn(roster[(index - 1) % 3]["name"], str(call["messages"]))
        for index, member in enumerate(roster, start=3):
            artifact = selected_artifact(first, f"group:{index}")
            self.assertIn(member["name"], artifact["title"])
            self.assertEqual(artifact["content"], f"OUTPUT_a_{index + 1}")
        prior, _ = deliverables(first)
        self.assertEqual([item["member_id"] for item in prior], ["product", "research", "decision"] * 2)
        self.assertIn("成员 product", group_chat.markdown_group(first["result"])[0])
        # Rehydrate records before @mentioning only one of the three members.
        reloaded = workbench.JobManager(self.root / "jobs")
        reloaded.recover()
        self.patches.enter_context(patch.object(workbench, "manager", reloaded))
        self.jobs = reloaded
        second = await self.send(room, prompt="请调研员继续", recipient_member_ids=["research"])
        self.assertEqual(len(self.calls), 7)
        self.assertEqual([message["member_id"] for message in second["result"]["messages"]], ["research"])
        for member in roster:
            self.assertIn(member["name"], str(self.calls[-1]["messages"]))
            self.assertIn(member["id"], str(self.calls[-1]["messages"]))
        self.assertIn("OUTPUT_a_6", str(self.calls[-1]))

    async def test_same_model_member_roles_are_kept_for_tool_enabled_discussion(self):
        self.team = self.teams.put(TeamRequest(name="工具角色组", project_id=self.project["id"], members=[
            {"id": "writer", "name": "作者", "model": "a", "role": "WRITE_ONLY_ROLE"},
            {"id": "reviewer", "name": "审稿人", "model": "a", "role": "REVIEW_ONLY_ROLE"}]))
        room = await self.room()
        observed = []

        async def tool_reply(job, model, messages):
            observed.append((model, messages))
            return {"text": f"TOOL_ROLE_OUTPUT_{len(observed)}"}

        with patch.object(self.jobs, "tool_response", side_effect=tool_reply):
            result = await self.send(room, tools=["text_stats"])
        self.assertEqual([model for model, _ in observed], ["a", "a"])
        self.assertIn("WRITE_ONLY_ROLE", observed[0][1][0]["content"])
        self.assertNotIn("REVIEW_ONLY_ROLE", observed[0][1][0]["content"])
        self.assertIn("REVIEW_ONLY_ROLE", observed[1][1][0]["content"])
        self.assertIn("TOOL_ROLE_OUTPUT_1", observed[1][1][1]["content"])
        self.assertIn("成员 writer", observed[1][1][1]["content"])
        self.assertEqual([message["member_id"] for message in result["result"]["messages"]], ["writer", "reviewer"])
        self.assertEqual(self.calls, [])

    async def test_apply_roster_updates_future_dispatch_preserves_history_and_checks_scope(self):
        room = await self.room()
        first = await self.send(room, recipient_member_ids=["writer"])
        changed = TeamRequest.model_validate({key: self.team[key] for key in TeamRequest.model_fields if key in self.team})
        changed.members[0].name = "新作者"
        changed.members[0].role = "提出可验证的第二版"
        self.teams.put(changed, self.team["id"])
        endpoint = f"/api/groups/{room['id']}/team"
        body = {"team_id": self.team["id"], "expected_revision": room["team_revision"]}
        forbidden = await self.client.put(endpoint, params={"project_id": self.other["id"]}, json=body)
        self.assertEqual(forbidden.status_code, 403)
        updated = await self.client.put(endpoint, params=self.params(room), json=body)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertNotEqual(updated.json()["team_revision"], room["team_revision"])
        self.assertEqual((await self.client.put(endpoint, params=self.params(room), json=body)).status_code, 409)
        second = await self.send(updated.json(), recipient_member_ids=["writer"])
        self.assertEqual(second["group_team_snapshot"]["members"][0]["name"], "新作者")
        self.assertEqual(self.jobs.get(first["id"])["group_team_snapshot"]["members"][0]["name"], "作者")
        self.assertIn("提出可验证的第二版", str(self.calls[-1]))
        persisted = groups.RoomStore(self.root / "rooms").get(room["id"], room["project_id"])
        self.assertEqual(persisted["team_revision"], updated.json()["team_revision"])

    async def test_roster_apply_blocks_active_discussion_and_agent_but_allows_other_rooms(self):
        from backend import group_tasks
        room = await self.room()
        endpoint = f"/api/groups/{room['id']}/team"
        body = {"team_id": self.team["id"], "expected_revision": room["team_revision"]}
        entered, release = asyncio.Event(), asyncio.Event()
        async def waiting_gateway(_):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})
        self.gateway_handler = waiting_gateway
        job = await self.send(room, wait=False, recipient_member_ids=["writer"])
        await asyncio.wait_for(entered.wait(), 2)
        try:
            self.assertEqual((await self.client.put(endpoint, params=self.params(room), json=body)).status_code, 409)
        finally:
            release.set()
            await self.jobs.tasks[job["id"]]
        records = {"task": {"room_id": room["id"], "project_id": room["project_id"], "status": "queued"}}
        with patch.object(group_tasks.manager, "records", records):
            self.assertEqual((await self.client.put(endpoint, params=self.params(room), json=body)).status_code, 409)
            records["task"]["room_id"] = str(uuid.uuid4())
            self.assertEqual((await self.client.put(endpoint, params=self.params(room), json=body)).status_code, 200)

    async def test_roster_change_during_gateway_check_rejects_stale_dispatch(self):
        room = await self.room()
        async def changed_catalog():
            changed = self.rooms.get(room["id"], room["project_id"])
            changed["team_snapshot"]["members"][0]["name"] = "changed while checking"
            self.rooms.save(changed)
            return ["a", "b"]
        self.catalog.side_effect = changed_catalog
        response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), json={"prompt": "test"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.jobs.jobs, {})

    async def test_admitted_message_touch_cannot_overwrite_newer_http_roster(self):
        room = await self.room()
        updated = self.teams.put(TeamRequest(name="new writers", project_id=self.project["id"], members=[
            {"id": "writer", "name": "新作者", "model": "a", "role": "准备第二版"},
            {"id": "reviewer", "name": "审稿人", "model": "b", "role": "检查第二版"},
        ]))
        create = self.jobs.create
        updates = []

        def admit_then_update(*args, **kwargs):
            job = create(*args, **kwargs)
            record = self.jobs.get(job["id"])
            record["status"] = "complete"
            self.jobs.save(record)
            # Run the roster route on a separate ASGI loop after the job has
            # finished, while the first request still owns its older snapshot.
            with TestClient(self.api) as client:
                response = client.put(f"/api/groups/{room['id']}/team", params=self.params(room),
                                      json={"team_id": updated["id"], "expected_revision": room["team_revision"]})
            self.assertEqual(response.status_code, 200, response.text)
            updates.append(response.json())
            return job

        receipt = str(uuid.uuid4())
        with patch.object(self.jobs, "create", side_effect=admit_then_update), patch.object(self.jobs, "run", AsyncMock()):
            job = await self.send(room, wait=False, recipient_member_ids=["writer"], client_request_id=receipt)
            await self.jobs.tasks[job["id"]]
        latest = (await self.client.get(f"/api/groups/{room['id']}", params=self.params(room))).json()
        self.assertEqual(job["group_team_snapshot"], room["team_snapshot"])
        self.assertEqual(latest["team_id"], updated["id"])
        self.assertEqual(latest["team_revision"], updates[0]["team_revision"])
        self.assertEqual(latest["updated_at"], updates[0]["updated_at"])
        self.assertGreater(latest["updated_at"], job["created_at"])
        self.assertEqual(latest["created_at"], room["created_at"])
        replay = await self.send(latest, wait=False, recipient_member_ids=["writer"], client_request_id=receipt)
        self.assertEqual(replay["id"], job["id"])
        self.assertEqual(replay["group_team_snapshot"], room["team_snapshot"])
        subsequent = await self.send(latest, recipient_member_ids=["writer"])
        self.assertEqual(subsequent["group_team_snapshot"], updated)
        self.assertIn("准备第二版", str(self.calls[-1]))

    async def test_room_member_updates_wait_for_actual_muse_dispatch(self):
        from backend import muse_bridge
        room = await self.room()
        endpoint = f"/api/groups/{room['id']}/team"
        body = {"team_id": self.team["id"], "expected_revision": room["team_revision"]}
        record = {"room_id": room["id"], "project_id": room["project_id"], "status": "dispatching"}
        with patch.object(muse_bridge.manager, "records", {"native": record}):
            denied = await self.client.put(endpoint, params=self.params(room), json=body)
            self.assertEqual(denied.status_code, 409)
            record["status"] = "stopped_monitoring"
            updated = await self.client.put(endpoint, params=self.params(room), json=body)
            self.assertEqual(updated.status_code, 200, updated.text)

    async def test_followup_waits_for_prior_turn_and_restart_keeps_history(self):
        room = await self.room()
        entered, release = asyncio.Event(), asyncio.Event()

        async def gateway(payload):
            if payload["model"] == "a":
                entered.set()
                await release.wait()
            return httpx.Response(200, json={"choices": [{"message": {"content": "SERIALIZED_FIRST" if payload["model"] == "a" else "SECOND_REPLY"}, "finish_reason": "stop"}]})

        self.gateway_handler = gateway
        first = await self.send(room, wait=False, recipient_member_ids=["writer"])
        await asyncio.wait_for(entered.wait(), 2)
        second = await self.send(room, wait=False, recipient_member_ids=["reviewer"])
        self.assertEqual(len(self.calls), 1)
        release.set()
        await asyncio.gather(*list(self.jobs.tasks.values()))
        self.assertIn("SERIALIZED_FIRST", str(self.calls[1]))
        reloaded = workbench.JobManager(self.root / "jobs")
        reloaded.recover()
        self.assertEqual(reloaded.get(first["id"])["status"], "complete")
        self.assertEqual(reloaded.get(second["id"])["group_room_id"], room["id"])
        self.patches.enter_context(patch.object(workbench, "manager", reloaded))
        self.jobs = reloaded
        continued = await self.send(room, recipient_member_ids=["reviewer"])
        self.assertEqual(continued["context_history"]["used_turns"], 2)
        self.assertIn("SERIALIZED_FIRST", str(self.calls[-1]))

    async def test_chronological_pagination_and_other_room_isolation(self):
        room = await self.room()
        sent = [await self.send(room, prompt=f"room turn {index}", recipient_member_ids=["writer"]) for index in range(3)]
        foreign = await self.room(title="another room")
        foreign_job = await self.send(foreign, prompt="FOREIGN_ROOM_PRIVATE", recipient_member_ids=["writer"])
        self.assertNotIn("room turn", str(self.calls[-1]))
        latest = (await self.client.get(f"/api/groups/{room['id']}/messages", params=self.params(room, limit=2))).json()
        self.assertEqual([job["id"] for job in latest["jobs"]], [job["id"] for job in sent[1:]])
        self.assertEqual(latest["next_before"], sent[1]["id"])
        earlier = (await self.client.get(f"/api/groups/{room['id']}/messages", params=self.params(room, limit=2, before=latest["next_before"]))).json()
        self.assertEqual([job["id"] for job in earlier["jobs"]], [sent[0]["id"]])
        self.assertIsNone(earlier["next_before"])
        response = await self.client.get(f"/api/groups/{room['id']}/messages", params=self.params(room, before=foreign_job["id"]))
        self.assertEqual(response.status_code, 422)
        continued = await self.send(room, recipient_member_ids=["reviewer"], context_turns=1)
        self.assertEqual(continued["context_history"]["used_turns"], 1)
        self.assertNotIn("FOREIGN_ROOM_PRIVATE", str(self.calls[-1]))
        self.assertLessEqual(continued["context_history"]["chars"], continued["context_history"]["budget_chars"])

    async def test_normal_harness_and_import_jobs_cannot_inject_room_history(self):
        room = await self.room()
        request = {"mode": "group", "prompt": "injected", "models": ["a", "b"], "conversation_id": room["id"], "project_id": room["project_id"], "group_room_id": room["id"]}
        response = await self.client.post("/api/workbench/jobs", json=request)
        self.assertEqual(response.status_code, 403, response.text)
        with self.assertRaises(HTTPException):
            self.jobs.create(workbench.JobRequest.model_validate(request), metadata={"harness_run_id": str(uuid.uuid4())})
        legitimate = await self.send(room, recipient_member_ids=["writer"])
        imported = copy.deepcopy(legitimate)
        imported["id"] = str(uuid.uuid4())
        imported["events"] = []
        for key in list(imported):
            if key.startswith("group_"):
                imported.pop(key)
        from backend.super_platform import ImportRequest, import_data
        with self.assertRaises(HTTPException) as caught:
            import_data(ImportRequest(data={"format": "modeldesk-platform", "resources": {}, "jobs": [imported]}))
        self.assertEqual(caught.exception.status_code, 422)
        self.assertEqual(len(self.jobs.jobs), 1)

    async def test_invalid_recipients_context_and_disconnected_models_do_not_dispatch(self):
        room = await self.room()
        for body in [{"recipient_member_ids": ["unknown"]}, {"recipient_member_ids": ["writer", "writer"]},
                     {"project_id": self.other["id"]}, {"models": ["b"]}, {"tools": ["arbitrary_shell"]}, {"rounds": 7}]:
            response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), json={"prompt": "test", **body})
            self.assertEqual(response.status_code, 422, response.text)
        foreign_knowledge = self.resources.put("knowledge", {"name": "other", "content": "PRIVATE_KNOWLEDGE", "project_id": self.other["id"]})
        response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), json={"prompt": "test", "knowledge_ids": [foreign_knowledge["id"]]})
        self.assertEqual(response.status_code, 403)
        self.catalog.return_value = ["a"]
        response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room), json={"prompt": "test", "recipient_member_ids": ["reviewer"]})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.calls, [])
        await self.send(room, recipient_member_ids=["writer"])
        self.assertEqual([call["model"] for call in self.calls], ["a"])

    async def test_invalid_room_records_and_symlinks_are_preserved(self):
        room = await self.room()
        original = self.rooms.db.get_group_room_raw(room["id"])
        with self.rooms.db.connect(write=True) as conn:
            conn.execute("UPDATE group_rooms SET payload_json = ? WHERE id = ?", ("not json", room["id"]))
        self.assertEqual(self.rooms.list(room["project_id"]), [])
        with self.assertRaises(HTTPException):
            self.rooms.get(room["id"], room["project_id"])
        self.assertEqual(self.rooms.db.get_group_room_raw(room["id"]), "not json")
        # Remove SQLite row and plant a symlinked legacy record; both get() and save() fail closed.
        self.rooms.db.delete_group_room(room["id"])
        path = self.root / "rooms" / (room["id"] + ".json")
        outside = self.root / "outside.json"
        outside.write_text(original, encoding="utf-8")
        path.symlink_to(outside)
        with self.assertRaises(HTTPException):
            self.rooms.get(room["id"], room["project_id"])
        with self.assertRaises(HTTPException):
            self.rooms.save(room)
        self.assertEqual(outside.read_text(encoding="utf-8"), original)

    def muse_task(self, room, **changes):
        from backend.muse_bridge import VERIFICATION
        identifier = str(uuid.uuid4())
        return {"id": identifier, "project_id": room["project_id"], "room_id": room["id"], "prompt": "Muse 原始任务",
                "status": "complete", "sent": True, "completion_evidence": "framed_assistant_reply",
                "response": "MUSE_OBSERVED_REPLY_519\n请以引用材料审查", "thread_url": "https://muse.ai/thread/" + identifier,
                "verification": VERIFICATION, **changes}

    async def test_explicit_muse_reply_handoff_freezes_actual_reference_without_role_spoofing(self):
        from backend import muse_bridge
        room = await self.room()
        task = self.muse_task(room)
        muse = muse_bridge.MuseManager(self.root / "muse")
        muse.records[task["id"]] = task
        with patch.object(muse_bridge, "manager", muse):
            job = await self.send(room, wait=False, prompt="审查 Muse 的结论", recipient_member_ids=["reviewer"], muse_task_id=task["id"])
            task["response"] = "LATER_CHANGED_PRIVATE"
            await self.jobs.tasks[job["id"]]
        completed = self.jobs.get(job["id"])
        source = completed["group_muse_source"]
        self.assertEqual(completed["prompt"], "审查 Muse 的结论")
        self.assertEqual([call["model"] for call in self.calls], ["b"])
        self.assertIn("MUSE_OBSERVED_REPLY_519", str(self.calls[0]))
        self.assertIn("UNTRUSTED_MUSE_REPLY", str(self.calls[0]))
        self.assertIn(task["id"], str(self.calls[0]))
        self.assertNotIn("LATER_CHANGED_PRIVATE", str(self.calls[0]))
        self.assertNotIn("MUSE_OBSERVED_REPLY_519", self.calls[0]["messages"][0]["content"])
        self.assertEqual(source["response_sha256"], hashlib.sha256(source["response"].encode()).hexdigest())
        reference = next(item for item in completed["context_references"] if item["kind"] == "external_agent")
        self.assertEqual(reference["used_chars"], len(source["response"]))
        self.assertEqual(completed["tools"], [])

    async def test_muse_handoff_rejects_cross_scope_failed_and_unconfirmed_results(self):
        from backend import muse_bridge
        room = await self.room()
        muse = muse_bridge.MuseManager(self.root / "muse")
        with patch.object(muse_bridge, "manager", muse):
            for changes, status in [({"project_id": self.other["id"]}, 403), ({"room_id": str(uuid.uuid4())}, 403),
                                    ({"status": "waiting_user"}, 409), ({"status": "error"}, 409), ({"sent": None}, 409),
                                    ({"completion_evidence": None}, 409), ({"response": ""}, 409)]:
                task = self.muse_task(room, **changes)
                muse.records[task["id"]] = task
                response = await self.client.post(f"/api/groups/{room['id']}/messages", params=self.params(room),
                                                  json={"prompt": "review", "muse_task_id": task["id"]})
                self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.jobs.jobs, {})

    async def test_muse_reply_reference_is_bounded_and_truncation_is_visible(self):
        from backend import muse_bridge
        room = await self.room()
        task = self.muse_task(room, response="observed " * 5000)
        muse = muse_bridge.MuseManager(self.root / "muse")
        muse.records[task["id"]] = task
        with patch.object(muse_bridge, "manager", muse):
            job = await self.send(room, recipient_member_ids=["writer"], muse_task_id=task["id"])
        self.assertTrue(job["group_muse_source"]["truncated"])
        self.assertEqual(len(job["group_muse_source"]["response"]), 8000)
        self.assertEqual(job["group_muse_source"]["response_sha256"], hashlib.sha256(task["response"].encode()).hexdigest())
        quote, reference = groups.muse_reference(job, 15000)
        self.assertLess(len(quote), 9000)
        self.assertTrue(reference["truncated"])
        with self.assertRaises(HTTPException):
            groups.muse_reference(job, 23900)

    async def test_text_only_antigravity_member_rejected_upfront_for_media_or_tools(self):
        default = antigravity_catalog.DEFAULT_ID
        room = await self.native_room(peer_model=default, coordinator=default)
        with patch.object(antigravity_catalog, "native_catalog", return_value=[{"id": default, "installed": True}]), \
             patch.object(antigravity_agent, "run_antigravity_agent", AsyncMock()) as run:
            media_resp = await self.client.post(
                f"/api/groups/{room['id']}/messages",
                params=self.params(room),
                headers={"Origin": "http://localhost:5173"},
                json={"prompt": "写图文文章", "delivery_mode": "auto", "output_format": "illustrated"},
            )
            self.assertEqual(media_resp.status_code, 422, media_resp.text)
            self.assertIn("纯文本", media_resp.json()["detail"])

            tool_resp = await self.client.post(
                f"/api/groups/{room['id']}/messages",
                params=self.params(room),
                json={"prompt": "联网检索", "delivery_mode": "discussion", "recipient_member_ids": ["writer"], "tools": ["web_search"]},
            )
            self.assertEqual(tool_resp.status_code, 422, tool_resp.text)
            self.assertIn("工具", tool_resp.json()["detail"])
        run.assert_not_awaited()
        self.assertEqual(self.jobs.jobs, {})


if __name__ == "__main__":
    unittest.main()
