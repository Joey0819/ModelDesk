"""Resolve saved roles by actual output capability, including legacy image roles.

Pure leaf module (stdlib only) so every planner, router, and store can enforce
structural modality and tool capability contracts without adding import cycles.
"""
import re

_ANTIGRAVITY_PREFIX = "agent:antigravity"
_GEMINI_SLUG = re.compile(r"gemini-[a-z0-9][a-z0-9._-]{0,94}")

IMAGE_OUTPUT_RE = re.compile(
    r"图文并茂|配图|生图|插图|海报|绘图|画图|出图|生成图片|图片交付|原创图片"
    r"|\b(?:illustrated|generate\s+images?|image\s+outputs?|image\s+generation|visual\s+assets?)\b",
    re.I,
)
VIDEO_OUTPUT_RE = re.compile(
    r"生成视频|制作视频|短视频|动画视频|视频交付|配视频|原创视频|渲染视频"
    r"|\b(?:generate\s+videos?|video\s+outputs?|render\s+videos?|make\s+a\s+video)\b",
    re.I,
)
TOOL_REQUIREMENT_RE = re.compile(
    r"\bmcp\b|调用工具|使用工具|工具调用|联网搜索|网页抓取"
    r"|\b(?:web_search|web_fetch|mcp_call|tool\s+calls?)\b",
    re.I,
)


def image_model(model):
    leaf = (model or '').split(':')[-1].split('/')[-1].lower()
    return bool(re.match(r'gpt-image(?:-|$)|dall-e(?:-|$)|grok.*image|gemini.*image', leaf))


def member_kind(member):
    kind = member.get('kind', 'model')
    return 'image' if kind == 'model' and image_model(member.get('model')) else kind


def is_text_only_model(model):
    """Return True for runtimes structurally restricted to plain text (no images/video/tools)."""
    if not isinstance(model, str):
        return False
    value = model.strip()
    if value == _ANTIGRAVITY_PREFIX:
        return True
    if value.startswith(_ANTIGRAVITY_PREFIX + ":"):
        slug = value[len(_ANTIGRAVITY_PREFIX) + 1:]
        return bool(_GEMINI_SLUG.fullmatch(slug)) and not image_model(slug)
    return False


def member_capabilities(member):
    """Return the structural modality and tool contract for a team member."""
    kind = member_kind(member)
    model = str(member.get("model") or "").strip()
    skills = list(member.get("skill_ids") or [])
    if kind == "image":
        return {
            "kind": "image",
            "text_only": False,
            "outputs": frozenset({"image"}),
            "inputs": frozenset({"text"}),
            "supports_images": True,
            "supports_video": False,
            "supports_tools": False,
        }
    if kind == "muse":
        return {
            "kind": "muse",
            "text_only": False,
            "outputs": frozenset({"text", "image", "video"}),
            "inputs": frozenset({"text", "image"}),
            "supports_images": True,
            "supports_video": True,
            "supports_tools": True,
        }
    if kind in {"codex", "claude"}:
        has_video = kind == "codex" and "lemo-opuscar" in skills
        return {
            "kind": kind,
            "text_only": False,
            "outputs": frozenset({"text", "code", "video"} if has_video else {"text", "code"}),
            "inputs": frozenset({"text", "code"}),
            "supports_images": False,
            "supports_video": has_video,
            "supports_tools": True,
        }
    if kind == "mcp":
        return {
            "kind": "mcp",
            "text_only": False,
            "outputs": frozenset({"text", "document"}),
            "inputs": frozenset({"text"}),
            "supports_images": False,
            "supports_video": False,
            "supports_tools": True,
        }
    text_only = bool(member.get("text_only")) or is_text_only_model(model)
    if text_only:
        return {
            "kind": "model",
            "text_only": True,
            "outputs": frozenset({"text"}),
            "inputs": frozenset({"text"}),
            "supports_images": False,
            "supports_video": False,
            "supports_tools": False,
        }
    return {
        "kind": "model",
        "text_only": False,
        "outputs": frozenset({"text"}),
        "inputs": frozenset({"text", "image"}),
        "supports_images": True,
        "supports_video": False,
        "supports_tools": True,
    }


def required_outputs_from_text(*texts, output_format="auto"):
    """Infer required non-text output kinds from explicit format and task/routine text."""
    needed = set()
    if output_format == "illustrated":
        needed.add("image")
    elif output_format == "video":
        needed.add("video")
    if output_format == "text":
        return needed
    combined = "\n".join(str(item) for item in texts if isinstance(item, str) and item.strip())
    if combined:
        if IMAGE_OUTPUT_RE.search(combined):
            needed.add("image")
        if VIDEO_OUTPUT_RE.search(combined):
            needed.add("video")
    return needed


def validate_team_capabilities(
    team_snapshot,
    *,
    selected_member_ids=None,
    output_format="auto",
    tools=(),
    mcp_server_ids=(),
    required_outputs=None,
    require_tools=False,
    require_media_producer=False,
):
    """Validate team/member capability compatibility structurally before dispatch.

    Returns a list of structured issue dicts; an empty list means compatible.
    """
    snapshot = team_snapshot or {}
    members = list(snapshot.get("members") or [])
    selected_set = set(selected_member_ids) if selected_member_ids is not None else None
    selected_members = [m for m in members if selected_set is None or m.get("id") in selected_set]
    caps_by_id = {m.get("id"): member_capabilities(m) for m in members if m.get("id") is not None}
    coordinator_model = snapshot.get("coordinator_model")

    needed = set(required_outputs or ())
    if output_format == "illustrated":
        needed.add("image")
    elif output_format == "video":
        needed.add("video")

    issues = []
    seen = set()

    def add_issue(code, message, member=None):
        member_id = member.get("id") if isinstance(member, dict) else None
        key = (code, member_id)
        if key in seen:
            return
        seen.add(key)
        issues.append({
            "code": code,
            "member_id": member_id,
            "member_name": member.get("name") if isinstance(member, dict) else None,
            "message": message,
        })

    # 1. Member role-contract expected_output compatibility.
    for member in selected_members:
        expected = str(member.get("expected_output") or "").strip()
        if not expected:
            continue
        caps = caps_by_id[member["id"]]
        label = member.get("name") or member.get("id") or "成员"
        if (expected.lower() == "image" or IMAGE_OUTPUT_RE.search(expected)) and "image" not in caps["outputs"]:
            add_issue(
                "incompatible_role_output",
                f"{label} 不支持图片产出，不能承担图片交付角色",
                member,
            )
        if (expected.lower() == "video" or VIDEO_OUTPUT_RE.search(expected)) and "video" not in caps["outputs"]:
            add_issue(
                "incompatible_role_output",
                f"{label} 不支持视频产出，不能承担视频交付角色",
                member,
            )

    # 2. Text-only members cannot sit downstream of image/video producers.
    for member in selected_members:
        caps = caps_by_id[member["id"]]
        if not caps["text_only"]:
            continue
        label = member.get("name") or member.get("id") or "成员"
        for pred_id in member.get("after_member_ids") or []:
            pred_caps = caps_by_id.get(pred_id)
            if pred_caps and ({"image", "video"} & pred_caps["outputs"]):
                pred_name = next((item.get("name", pred_id) for item in members if item.get("id") == pred_id), pred_id)
                add_issue(
                    "text_only_downstream_of_media",
                    f"{label} 仅支持纯文本，不能排在媒体成员 {pred_name} 之后接收图片或视频交接",
                    member,
                )

    # 3. Text-only members / coordinators cannot accept tools or MCP calls.
    needs_tools = bool(tools) or bool(mcp_server_ids) or bool(require_tools)
    if needs_tools:
        for member in selected_members:
            if caps_by_id[member["id"]]["text_only"]:
                label = member.get("name") or member.get("id") or "成员"
                add_issue(
                    "text_only_unsupported_tools",
                    f"{label} 仅支持纯文本，无法接收工具或 MCP 消息；请更换支持工具的模型或取消工具选择",
                    member,
                )
        if coordinator_model and is_text_only_model(coordinator_model) and (
            selected_set is None or len(selected_members) > 1 or bool(mcp_server_ids)
        ):
            add_issue(
                "text_only_coordinator_unsupported_tools",
                "统筹模型仅支持纯文本，无法协调工具或 MCP 调用；请更换支持工具的统筹模型",
            )

    # 4. Media outputs vs text-only coordinators, text-only members, and media producers.
    has_media_member = any(bool({"image", "video"} & caps_by_id[m["id"]]["outputs"]) for m in selected_members)
    if (needed or (has_media_member and output_format != "text")) and coordinator_model and is_text_only_model(coordinator_model):
        add_issue(
            "text_only_coordinator_for_media",
            "统筹模型仅支持纯文本，不能协调或核验包含图片/视频的交付；请更换支持多模态的统筹模型",
        )

    if "image" in needed:
        image_producers = [m for m in selected_members if "image" in caps_by_id[m["id"]]["outputs"]]
        for member in selected_members:
            if caps_by_id[member["id"]]["text_only"]:
                label = member.get("name") or member.get("id") or "成员"
                add_issue(
                    "text_only_incompatible_with_image",
                    f"{label} 仅支持纯文本，无法参与需要图片输出或接收配图的流程；请更换支持多模态的模型或移除图片要求",
                    member,
                )
        if require_media_producer and not image_producers:
            add_issue(
                "missing_image_capability",
                "任务要求图片交付或配图，但当前群成员中没有支持生图的角色；请添加绘图或 Muse 成员",
            )

    if "video" in needed:
        video_producers = [m for m in selected_members if "video" in caps_by_id[m["id"]]["outputs"]]
        for member in selected_members:
            if caps_by_id[member["id"]]["text_only"]:
                label = member.get("name") or member.get("id") or "成员"
                add_issue(
                    "text_only_incompatible_with_video",
                    f"{label} 仅支持纯文本，无法参与需要视频输出的流程；请更换支持媒体的成员或移除视频要求",
                    member,
                )
        if require_media_producer and not video_producers:
            add_issue(
                "missing_video_capability",
                "任务要求视频交付，但当前群成员中没有支持视频产出的角色（Muse 或带视频技能的 Codex）",
            )

    return issues


def validate_routine_capabilities(room, spec):
    """Validate a routine specification against the room's frozen team capabilities."""
    goal = str((spec or {}).get("goal") or "")
    process = str((spec or {}).get("process") or "")
    checks = str((spec or {}).get("checks") or "")
    required_outputs = required_outputs_from_text(goal, process, checks)
    require_tools = bool(TOOL_REQUIREMENT_RE.search("\n".join(filter(None, (goal, process)))))
    return validate_team_capabilities(
        (room or {}).get("team_snapshot") or {},
        required_outputs=required_outputs,
        require_tools=require_tools,
        require_media_producer=bool(required_outputs),
    )


def assert_team_capabilities(team_snapshot, **kwargs):
    """Raise ValueError with a concise Chinese explanation when capabilities conflict."""
    issues = validate_team_capabilities(team_snapshot, **kwargs)
    if issues:
        raise ValueError("；".join(item["message"] for item in issues))


def assert_routine_capabilities(room, spec):
    """Raise ValueError when a routine spec is structurally incompatible with the room team."""
    issues = validate_routine_capabilities(room, spec)
    if issues:
        raise ValueError("；".join(item["message"] for item in issues))
