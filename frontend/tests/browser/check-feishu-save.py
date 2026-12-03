"""Check Feishu settings and group binding saves in two windows against a disposable HTTP service."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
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


@contextmanager
def test_windows(browser):
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sock:
        app, project, _ = fixture(Path(directory))
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        errors = []
        try:
            yield lambda view, room: open_window(browser, origin, project, room, view, errors)
            assert not errors, errors
        finally:
            for context in browser.contexts:
                context.close()
            server.should_exit = True
            thread.join(timeout=10)


def open_window(browser, origin, project, room, view, errors):
    context = browser.new_context(viewport={"width": 1320, "height": 940}, service_workers="block", reduced_motion="reduce")

    def forward(route):
        url = urlsplit(route.request.url)
        if url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost") or url.port not in (3000, 5173, 8001):
            errors.append(f"Unexpected destination: {url.netloc}")
            return route.abort()
        target = origin + url.path + ("?" + url.query if url.query else "")
        response = route.fetch(url=target, max_redirects=0)
        route.fulfill(response=response)
        response.dispose()

    # Chrome sees its normal URL. Each request goes only to the fixture socket.
    context.route("**/*", forward)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script(f"""localStorage.setItem('modeldesk.view', {json.dumps(view)});
        localStorage.setItem('modeldesk.activeProject', {json.dumps(project)});
        localStorage.setItem('modeldesk.groups.v1:' + {json.dumps(project)}, JSON.stringify({{roomId: {json.dumps(room)}}}));""")
    page.goto(UI)
    return page


def shot(output, locator, name):
    if output:
        locator.screenshot(path=output / (name + ".png"), animations="disabled")


def bindings():
    return {row["chat_id"]: row for row in feishu.store.config(readonly=True)["bindings"]}


def save(page, path, button, *expected_statuses):
    with page.expect_response(lambda response: urlsplit(response.url).path == path and response.request.method == "PUT") as reply:
        button.click()
    assert reply.value.status in expected_statuses, (expected_statuses, reply.value.status, reply.value.text())
    return reply.value


def expand(details):
    if details.get_attribute("open") is None:
        details.locator("summary").click()


def room_editor(page, room_id, name):
    page.get_by_role("combobox", name="打开项目群聊").select_option(room_id)
    page.get_by_role("button", name="飞书机器人", exact=True).click()
    dialog = page.get_by_role("dialog", name="飞书机器人连接")
    dialog.get_by_role("button", name="管理飞书会话绑定").click()
    dialog.get_by_role("button", name=f"编辑 {name}", exact=True).click()
    expand(dialog.locator("details.group-feishu-advanced"))
    return dialog


def check_different_groups(window, output):
    original = bindings()
    room_b = original["oc_group_b"]["room_id"]
    global_page = window("agents", room_b)
    global_page.get_by_role("button", name="飞书远程", exact=True).click()
    form = global_page.locator(".feishu-config-form")
    note = form.get_by_label("飞书会话 1 备注")
    note.fill(NOTE)

    room_page = window("groups", room_b)
    dialog = room_editor(room_page, room_b, "项目群 B")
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
    shot(output, form.get_by_role("alert"), "01-conflict")
    shot(output, note.locator(".."), "02-group-a-draft")

    success = save(global_page, "/api/feishu", form.get_by_role("button", name="保留草稿并重试"), 200)
    expect(global_page.get_by_role("status").filter(has_text="你的草稿已保存")).to_be_visible()
    assert bindings() == {"oc_group_a": {**original["oc_group_a"], "name": NOTE}, "oc_group_b": expected_b}
    assert expected_b in success.json()["config"]["bindings"]
    shot(output, global_page.get_by_role("status").filter(has_text="你的草稿已保存"), "03-retry-saved")
    global_page.reload()
    if not note.count():
        global_page.get_by_role("button", name="飞书远程", exact=True).click()
    expect(note).to_have_value(NOTE)
    shot(output, note.locator(".."), "04-group-a-reopened")
    room_page.reload()
    room_editor(room_page, room_b, "项目群 B")
    expect(sender).to_have_value("ou_editor_b")
    expect(native).to_be_checked()
    expect(natural).not_to_be_checked()
    expect(push).to_be_checked()
    native.scroll_into_view_if_needed()
    shot(output, dialog, "05-group-b-reopened")
    return {"room_write_http": 200, "stale_save_http": 409, "retry_http": 200,
            "conflict_file_unchanged": True, "file_sha256_at_conflict": hashlib.sha256(disk_before).hexdigest(),
            "a_draft_at_conflict": NOTE, "a_after_reload": note.input_value(),
            "b_before": original["oc_group_b"], "b_after_room_save": expected_b, "b_after_retry_and_reload": bindings()["oc_group_b"]}


class GroupAPermissions:
    def __init__(self, window, view, room):
        self.page = window(view, room)
        self.view = view
        self.room = room
        self.open()

    def open(self):
        if self.view == "groups":
            self.form = room_editor(self.page, self.room, "项目群 A")
            self.details = self.form.locator("details.group-feishu-advanced")
            self.senders = self.form.get_by_label("允许的用户 Open ID（可选）")
            self.save_button = self.form.get_by_role("button", name="保存当前群飞书绑定")
            self.path = f"/api/feishu/rooms/{self.room}/binding"
            area = self.form
        else:
            self.page.get_by_role("button", name="飞书远程", exact=True).click()
            self.form = self.page.locator(".feishu-config-form")
            # A scoped save can reorder the bindings. Follow the chat, even after reloading.
            chat = self.page.locator('input[list="modeldesk-feishu-chat-options"][value="oc_group_a"]')
            area = self.form.locator("section.feishu-binding").filter(has=chat)
            self.details = area.locator("details.feishu-binding-advanced")
            self.senders = area.get_by_role("textbox", name=re.compile(r"允许的用户$"))
            self.save_button = self.form.get_by_role("button", name="保存飞书设置", exact=True)
            self.path = "/api/feishu"
            expand(self.details)
        self.native = area.get_by_role("checkbox", name="允许此会话触发", exact=False)

    def submit(self, *statuses):
        return save(self.page, self.path, self.save_button, *statuses)

    def reopen(self):
        self.page.reload()
        self.open()


def resolve_senders(editor, keep_draft, output, name):
    config_file = feishu.store.directory / "config.json"
    before = config_file.read_bytes()
    writes = []
    editor.page.on("request", lambda request: writes.append(request.url) if request.method == "PUT" else None)
    choose_latest = editor.form.get_by_role("button", name="采用冲突项的最新值，保留其他草稿")
    retry = editor.form.get_by_role("button", name="保留草稿并重试")
    for _ in range(2):
        with editor.page.expect_response(lambda r: r.request.method == "GET" and urlsplit(r.url).path == editor.path) as latest:
            retry.click()
        assert latest.value.status == 200
        expect(choose_latest).to_be_enabled()
        expect(editor.form.get_by_role("alert")).to_contain_text("会话 oc_group_a")
        expect(editor.senders).to_have_value("ou_writer")
        assert not writes and config_file.read_bytes() == before
    shot(output, editor.form.get_by_role("alert"), name + "-retry")
    my_draft = editor.senders.input_value()
    choose_latest.click()
    expect(editor.save_button).to_be_enabled()
    expand(editor.details)
    expect(editor.senders).to_have_value("ou_reviewer")
    assert not writes and config_file.read_bytes() == before
    if keep_draft:
        editor.senders.fill(my_draft)
    editor.submit(200)
    return my_draft if keep_draft else "ou_reviewer"


def check_same_permission(window, name, first_view, last_view, output):
    original = bindings()
    room = original["oc_group_a"]["room_id"]
    first = GroupAPermissions(window, first_view, room)
    last = GroupAPermissions(window, last_view, room)
    window_ids = set()
    for editor in (first, last):
        session = editor.page.context.new_cdp_session(editor.page)
        window_ids.add(session.send("Browser.getWindowForTarget")["windowId"])
        session.detach()
    assert len(window_ids) == 2, "Expected two independent Chrome windows"
    expected = dict(original["oc_group_a"])
    for editor in (first, last):
        expect(editor.senders).to_have_value("ou_previous")
    checkbox = name == "same-checkbox"
    if checkbox:
        for editor in (first, last):
            expect(editor.native).not_to_be_checked()
            editor.native.check()
        expected["allow_native"] = True
    else:
        first.senders.fill("ou_reviewer")
        last.senders.fill("ou_writer")
        expected["allowed_sender_ids"] = ["ou_reviewer"]
    first.submit(200)
    assert bindings() == {**original, "oc_group_a": expected}
    config_file = feishu.store.directory / "config.json"
    after_first = config_file.read_bytes()

    if last_view == "groups":
        # Characterize the scoped editor. A future stale-save guard is also a valid outcome.
        response = last.submit(200, 409)
        if response.status == 200:
            expect(last.form.get_by_text("当前群的飞书绑定已保存", exact=False)).to_be_visible()
            expected["allowed_sender_ids"] = ["ou_writer"]
        else:
            expect(last.senders).to_have_value("ou_writer")
            expect(last.form.get_by_role("alert")).to_be_visible()
            assert config_file.read_bytes() == after_first
    else:
        response = last.submit(409)
        assert response.json()["detail"]["code"] == "feishu_stale_config"
        expect(last.form.get_by_role("alert")).to_contain_text("你的草稿仍在这里")
        assert config_file.read_bytes() == after_first
        if checkbox:
            expect(last.native).to_be_checked()
            save(last.page, last.path, last.form.get_by_role("button", name="保留草稿并重试"), 200)
        else:
            winner = resolve_senders(last, name == "keep-draft", output, name)
            expected["allowed_sender_ids"] = [winner]

    assert bindings() == {**original, "oc_group_a": expected}
    for editor in (first, last):
        editor.reopen()
        expect(editor.senders).to_have_value(expected["allowed_sender_ids"][0])
        expect(editor.native).to_be_checked(checked=expected["allow_native"])
    shot(output, last.senders.locator(".."), name + "-reopened")
    return {"case": name, "first_editor": first_view, "last_editor": last_view,
            "stale_save_http": response.status, "group_a_senders": expected["allowed_sender_ids"],
            "group_a_native": expected["allow_native"], "group_b_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    output = parser.parse_args().screenshots
    if output:
        output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        executable = os.getenv("CHROMIUM_EXECUTABLE")
        browser = playwright.chromium.launch(executable_path=executable, channel=None if executable else "chrome")
        try:
            with test_windows(browser) as window:
                result = check_different_groups(window, output)
            result["same_permission"] = []
            for name, first, last in (
                ("keep-saved", "groups", "agents"), ("keep-draft", "groups", "agents"),
                ("same-checkbox", "groups", "agents"), ("two-settings-windows", "agents", "agents"),
                ("two-group-dialogs", "groups", "groups"), ("group-saves-last", "agents", "groups"),
            ):
                with test_windows(browser) as window:
                    observed = check_same_permission(window, name, first, last, output)
                result["same_permission"].append(observed)
                print(f"{name}: HTTP {observed['stale_save_http']}, reopened {observed['group_a_senders']}, native={observed['group_a_native']}")
        finally:
            browser.close()
    if output:
        (output / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print("B saved (200), A's draft survived conflict (409), retry saved A (200), both reopened with the expected values.")


if __name__ == "__main__":
    main()
