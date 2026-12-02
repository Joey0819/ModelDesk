"""Edit two Feishu groups in independent Chrome windows against a disposable HTTP service."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from backend import feishu, groups, projects, workbench
from backend.harness.models import TeamRequest
from backend.harness.teams import TeamStore

UI = "http://localhost:3000"
NOTE = "A 群：发布前请审稿人复核"


def fixture(root):
    projects.store = projects.ProjectStore(root / "projects")
    groups.store = groups.RoomStore(root / "groups")
    workbench.manager = workbench.JobManager(root / "jobs")
    project = projects.store.register("飞书协作测试", str(root))
    teams = TeamStore(root / "teams")
    team = teams.put(TeamRequest(name="编辑团队", project_id=project["id"], members=[
        {"id": "writer", "name": "作者", "model": "fixture-writer"},
        {"id": "editor", "name": "审稿人", "model": "fixture-editor"},
    ]))
    rooms = [groups.store.create(groups.RoomRequest(project_id=project["id"], team_id=team["id"], title="项目群 " + name), teams)
             for name in ("A", "B")]
    feishu.store = feishu.FeishuStore(root / "feishu")
    feishu.controller = feishu.FeishuController(feishu.store, workbench.manager)
    feishu.controller.restart_worker = AsyncMock()
    feishu.controller.status.update(state="connected", reason=None)
    feishu.store.save_config(feishu.ConfigInput(enabled=True, app_id="cli_fixture", app_secret="fixture-only", bindings=[
        {"room_id": room["id"], "project_id": project["id"], "chat_id": chat, "name": room["title"],
         "allowed_sender_ids": ["ou_previous"], "natural_language_tasks": True}
        for room, chat in zip(rooms, ("oc_group_a", "oc_group_b"))
    ]))
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=[UI], allow_headers=["*"], allow_methods=["*"])
    app.include_router(feishu.router)
    app.include_router(groups.router)
    app.add_api_route("/api/workbench/projects", lambda: [project])
    app.add_api_route("/api/workbench/projects/{pid}", lambda pid: projects.store.get(pid))
    app.add_api_route("/api/workbench/status", lambda: {"gateway": {"online": True}, "models": [], "providers": [], "tools": {}})
    app.add_api_route("/api/skills", lambda: {"installed": [], "available": []})
    app.add_api_route("/api/readiness", lambda: {"agents": []})
    app.add_api_route("/api/{path:path}", lambda path: {"jobs": []} if path.endswith("/jobs") else [])
    app.mount("/", StaticFiles(directory=ROOT / "frontend/dist", html=True))
    return app, project["id"], rooms[1]["id"]


def check(browser, origin, project, room_b, output):
    errors = []

    def window(view):
        context = browser.new_context(viewport={"width": 1320, "height": 940}, service_workers="block", reduced_motion="reduce")

        def forward(route):
            url = urlsplit(route.request.url)
            if url.hostname not in ("127.0.0.1", "localhost") or url.port not in (3000, 5173, 8001):
                errors.append(f"Unexpected destination: {url.netloc}")
                return route.abort()
            target = origin + url.path + ("?" + url.query if url.query else "")
            response = route.fetch(url=target, max_redirects=0)
            route.fulfill(response=response)
            response.dispose()

        # Chrome sees its normal desktop URL. Every network request goes only
        # to this process's bound socket, even if a real installation is open.
        context.route("**/*", forward)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script(f"""localStorage.setItem('modeldesk.view', {json.dumps(view)});
            localStorage.setItem('modeldesk.activeProject', {json.dumps(project)});
            localStorage.setItem('modeldesk.groups.v1:' + {json.dumps(project)}, JSON.stringify({{roomId: {json.dumps(room_b)}}}));""")
        page.goto(UI)
        return page

    def shot(locator, name):
        if output:
            locator.screenshot(path=output / (name + ".png"), animations="disabled")

    def bindings():
        return {row["chat_id"]: row for row in feishu.store.config(readonly=True)["bindings"]}

    def save(page, path, button, status):
        with page.expect_response(lambda response: urlsplit(response.url).path == path and response.request.method == "PUT") as reply:
            button.click()
        assert reply.value.status == status, (status, reply.value.status, reply.value.text())
        return reply.value

    global_page = window("agents")
    global_page.get_by_role("button", name="飞书远程", exact=True).click()
    form = global_page.locator(".feishu-config-form")
    note = form.get_by_label("飞书会话 1 备注")
    note.fill(NOTE)
    original = bindings()

    room_page = window("groups")
    dialog = room_page.get_by_role("dialog", name="飞书机器人连接")

    def open_b():
        room_page.get_by_role("combobox", name="打开项目群聊").select_option(room_b)
        room_page.get_by_role("button", name="飞书机器人", exact=True).click()
        dialog.get_by_role("button", name="管理飞书会话绑定").click()
        dialog.get_by_role("button", name="编辑 项目群 B", exact=True).click()
        details = dialog.locator("details.group-feishu-advanced")
        if details.get_attribute("open") is None:
            details.locator("summary").click()

    open_b()
    sender = dialog.get_by_label("允许的用户 Open ID（可选）")
    native = dialog.get_by_role("checkbox", name="允许此会话触发", exact=False)
    natural = dialog.get_by_role("checkbox", name="直接用自然语言派发任务")
    push = dialog.get_by_role("checkbox", name="将本群在桌面端", exact=False)
    sender.fill("ou_editor_b")
    native.check()
    natural.uncheck()
    push.check()
    save(room_page, f"/api/feishu/rooms/{room_b}/binding", dialog.get_by_role("button", name="保存当前群飞书绑定"), 200)
    expected_b = {**original["oc_group_b"], "allowed_sender_ids": ["ou_editor_b"], "allow_native": True,
                  "natural_language_tasks": False, "push_group_results": True}
    assert bindings() == {**original, "oc_group_b": expected_b}
    config_file = feishu.store.directory / "config.json"
    disk_before = config_file.read_bytes()

    with global_page.expect_response(lambda response: urlsplit(response.url).path == "/api/feishu/rooms") as refreshed:
        global_page.get_by_role("button", name="刷新连接状态").click()
    assert expected_b in refreshed.value.json()["config"]["bindings"]
    conflict = save(global_page, "/api/feishu", form.get_by_role("button", name="保存飞书设置"), 409)
    assert conflict.json()["detail"]["code"] == "feishu_stale_config"
    expect(form.get_by_role("alert")).to_contain_text("你的草稿仍在这里")
    expect(note).to_have_value(NOTE)
    assert config_file.read_bytes() == disk_before
    shot(form.get_by_role("alert"), "01-conflict")
    shot(note.locator(".."), "02-group-a-draft")

    success = save(global_page, "/api/feishu", form.get_by_role("button", name="保留草稿并重试"), 200)
    expect(global_page.get_by_role("status").filter(has_text="你的草稿已保存")).to_be_visible()
    assert bindings() == {"oc_group_a": {**original["oc_group_a"], "name": NOTE}, "oc_group_b": expected_b}
    assert expected_b in success.json()["config"]["bindings"]
    shot(global_page.get_by_role("status").filter(has_text="你的草稿已保存"), "03-retry-saved")
    global_page.reload()
    if not note.count():
        global_page.get_by_role("button", name="飞书远程", exact=True).click()
    expect(note).to_have_value(NOTE)
    shot(note.locator(".."), "04-group-a-reopened")
    room_page.reload()
    open_b()
    expect(sender).to_have_value("ou_editor_b")
    expect(native).to_be_checked()
    expect(natural).not_to_be_checked()
    expect(push).to_be_checked()
    native.scroll_into_view_if_needed()
    shot(dialog, "05-group-b-reopened")
    assert not errors, errors
    return {"room_write_http": 200, "stale_save_http": 409, "retry_http": 200,
            "conflict_file_unchanged": True, "file_sha256_at_conflict": hashlib.sha256(disk_before).hexdigest(),
            "a_draft_at_conflict": NOTE, "a_after_reload": note.input_value(),
            "b_before": original["oc_group_b"], "b_after_room_save": expected_b, "b_after_retry_and_reload": bindings()["oc_group_b"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    output = parser.parse_args().screenshots
    if output:
        output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sock, sync_playwright() as playwright:
        app, project, room_b = fixture(Path(directory))
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            executable = os.getenv("CHROMIUM_EXECUTABLE")
            browser = playwright.chromium.launch(executable_path=executable, channel=None if executable else "chrome")
            try:
                result = check(browser, f"http://127.0.0.1:{sock.getsockname()[1]}", project, room_b, output)
            finally:
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    if output:
        (output / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print("B saved (200), A's draft survived conflict (409), retry saved A (200), both reopened with the expected values.")


if __name__ == "__main__":
    main()
