import copy
import hashlib
import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image
from fastapi import HTTPException

from backend import coordination, delivery_media, group_delivery, role_images, task_context, task_handoff, workbench


def turn(index, prompt, **extra):
    return dict(id=str(uuid.uuid4()), created_at=f"2026-10-28T01:{index:02d}:00Z", mode="group",
                project_id=None, conversation_id="room", group_room_id="room", status="complete",
                prompt=prompt, **extra)


class TaskMemoryTests(unittest.TestCase):
    def test_rework_opens_the_routine_article_and_its_own_images_even_after_other_work(self):
        from backend.conversations import build_history
        def step(identifier, text):
            return dict(id=identifier, kind="model", status="complete", output_kind="text", output=text,
                        output_sha256=hashlib.sha256(text.encode()).hexdigest(), member_id=identifier)
        draft = step("writer", "# Why does AI pause?\nReal article")
        review = step("editor", '''```html
<article><h1>Reviewed title</h1><h2>阶梯计费</h2><p>100 × 10 + 40 × 8</p>
<figure><svg><title>内部标题</title><desc>折前一千三百二十元，实付一千二百二十元。</desc><text>排版用文字</text></svg>
<figcaption>图 1｜满减看折前</figcaption><button>下载 PNG</button></figure>
<h2>资料来源</h2><p><a href="https://arxiv.org/abs/2501.12948">DeepSeek-R1 技术报告</a></p></article>
<script>exportImage()</script>
```''')
        corrupt = {**draft, "id": "tampered", "output": "another article"}
        original = turn(1, "每周科普文章", external_source={"platform": "routine"}, group_context_mode="fresh",
                        result={"delivery": {"status": "blocked", "content": "", "steps": [draft, review, corrupt]}})
        image_id = str(uuid.uuid4())
        original["result"]["delivery"]["media"] = [dict(id=image_id, job_id=original["id"], project_id=None,
                                                        sha256="a" * 64, kind="image")]
        wrong = turn(0, "private", external_source={"platform": "feishu"}, result=original["result"])
        other_room = {**original, "id": str(uuid.uuid4()), "created_at": "2026-10-28T01:02:00Z",
                      "group_room_id": "another", "conversation_id": "another", "group_title": "Same"}
        other_project = {**original, "id": str(uuid.uuid4()), "project_id": "other", "group_title": "Same"}
        newer = turn(4, "unrelated later work", group_context_mode="fresh",
                     result={"delivery": {"content": "an entirely different article", "status": "complete"}})
        jobs = {j["id"]: j for j in (wrong, original, other_room, other_project, newer)}
        rework = turn(3, "I couldn't see any text and the picture ,rework")
        task_context.bind_revision_source(jobs, rework)
        self.assertEqual(rework["group_revision_source_id"], original["id"])
        rework["created_at"] = "2026-10-28T01:05:00Z"  # Replay it after the newer job.
        context = task_context.build_task_context(jobs, rework)
        self.assertEqual(context["revision_source_job_id"], original["id"])
        self.assertEqual(context["artifact"]["content"], draft["output"])
        self.assertEqual(context["artifact"]["status"], "working_draft")
        self.assertEqual([item["id"] for item in context["reference_media"]], [image_id])
        self.assertEqual(len(context["working_drafts"]), 1)
        working = context["working_drafts"][0]
        self.assertEqual(working["source_sha256"], review["output_sha256"])
        self.assertEqual(working["content_sha256"], hashlib.sha256(working["content"].encode()).hexdigest())
        self.assertEqual(working["content_format"], "article_markdown")
        self.assertEqual(working["content"], "# Reviewed title\n\n## 阶梯计费\n\n100 × 10 + 40 × 8\n\n"
                         "图 1｜满减看折前\n\n读图说明：折前一千三百二十元，实付一千二百二十元。\n\n"
                         "## 资料来源\n\n[DeepSeek-R1 技术报告](<https://arxiv.org/abs/2501.12948>)")
        self.assertNotIn("content", task_context.context_summary(context)["working_drafts"][0])
        self.assertEqual([item["job_id"] for item in build_history(jobs, rework)["metadata"]["references"]], [original["id"]])
        for unowned in (other_room, other_project, wrong):
            with self.assertRaises(HTTPException):
                task_context.bind_revision_source(jobs, {**rework, "group_revision_source_id": unowned["id"]})
        for changes in ({"external_source": {"platform": "feishu"}}, {"group_context_mode": "fresh"}):
            with self.assertRaises(HTTPException):
                task_context.bind_revision_source(jobs, {**rework, **changes})
        self.assertEqual(task_context.task_records(jobs, {**rework, "group_context_mode": "fresh"}), [])

    def test_saved_html_preserves_readable_links_and_excludes_unsafe_targets(self):
        review = '''```html
<article>
<h4>
  References
</h4>
<p>See <a href="http://example.org/paper(1)?v=2&amp;lang=en"><em>Paper</em> [1]</a> for details.</p>
<p><a href="javascript:ignored">script scheme</a>, <a href="data:text/plain,ignored">data scheme</a>,
<a href="//example.org">network path</a>, <a href="/paper">relative path</a>,
<a href="https://user:secret@example.org/paper">credentials</a>, <a href="https://@example.org/empty">empty user</a>,
<a href="https://example.org/control&#9;character">controls</a>, <a href="https://[broken">malformed URL</a>.</p>
<svg><a href="https://example.org/svg">unreadable figure text</a></svg>
<script>hidden script</script><style>hidden style</style><button>download</button><pre><code>source code</code></pre>
<img src="https://example.org/remote.png">
</article>
```'''
        job = {"result": {"delivery": {"steps": [dict(kind="model", status="complete", output=review,
               output_sha256=hashlib.sha256(review.encode()).hexdigest())]}}}
        content = task_context.saved_drafts(job)[0]["content"]
        self.assertEqual(content, "#### References\n\nSee [Paper \\[1\\]](<http://example.org/paper(1)?v=2&lang=en>) for details.\n\n"
                         "script scheme, data scheme, network path, relative path, credentials, empty user, controls, malformed URL.")

    def test_saved_html_with_no_readable_article_does_not_restore_raw_html(self):
        review = "```html\n<article><script>hidden</script><svg>hidden figure</svg></article>\n```"
        job = {"result": {"delivery": {"steps": [dict(kind="model", status="complete", output=review,
               output_sha256=hashlib.sha256(review.encode()).hexdigest())]}}}
        self.assertEqual(task_context.saved_drafts(job), [])

    def test_short_rework_without_existing_work_requires_a_draft_before_generation(self):
        request = turn(1, "I couldn't see any text and the picture ,rework")
        with self.assertRaises(HTTPException) as error:
            task_context.bind_revision_source({}, request)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIsNone(task_context.bind_revision_source({}, {**request, "attachment_ids": ["provided"]}))

    def test_document_preferences_survive_first_run_failure_and_reset_at_task_boundary(self):
        initial = turn(0, "写报告", group_context_mode="fresh", group_document_formats=["docx", "pdf"], group_document_layout="compact")
        initial["status"] = "error"
        followup = turn(1, "继续完成")
        context = task_context.build_task_context({initial["id"]: initial}, followup)
        self.assertIsNone(context["artifact"])
        self.assertEqual(context["document_preferences"]["formats"], ["docx", "pdf"])
        self.assertEqual(context["document_preferences"]["layout"], "compact")
        followup["group_document_formats"] = []
        self.assertEqual(task_context.build_task_context({initial["id"]: initial}, followup)["document_preferences"]["formats"], [])
        followup.pop("group_document_formats")
        followup["group_context_mode"] = "fresh"
        self.assertNotIn("document_preferences", task_context.build_task_context({initial["id"]: initial}, followup))

    def test_long_outputs_failures_and_turn_limit_do_not_evict_requests(self):
        initial = turn(0, "原始要求：七章，20条实践，不编造经历", group_context_mode="fresh",
            result={"delivery": {"title": "文章", "status": "complete", "content": "完整底稿" * 4000, "media": []}})
        changes = [turn(i, "保留全部正文，只补图片 " + str(i)) for i in range(1, 15)]
        changes[2]["status"] = "error"
        current = turn(20, "改为蓝色封面", context_turns=1)
        foreign = turn(19, "OTHER_ROOM_SECRET"); foreign["group_room_id"] = "another"
        jobs = {j["id"]: j for j in [initial, *changes, foreign, current]}
        context = task_context.build_task_context(jobs, current)
        self.assertEqual(len(context["requests"]), 16)
        self.assertEqual(context["task_id"], initial["id"])
        self.assertEqual(context["artifact"]["content"], initial["result"]["delivery"]["content"])
        self.assertNotIn("OTHER_ROOM_SECRET", task_context.quote_task_context(context))
        self.assertIn("只补图片 3", task_context.quote_task_context(context))
        self.assertNotIn("content", task_context.context_summary(context)["artifact"])
        with tempfile.TemporaryDirectory() as tmp:
            manager = workbench.JobManager(Path(tmp))
            for job in jobs.values():
                job["events"] = []
                manager.jobs[job["id"]] = job
                manager.save(job)
            recovered = workbench.JobManager(Path(tmp)); recovered.recover()
            self.assertEqual(context, task_context.build_task_context(recovered.jobs, current))

    def test_new_task_boundary_scope_and_current_correction(self):
        old = turn(0, "OLD_TOPIC")
        root = turn(1, "NEW_TOPIC 90秒", group_context_mode="fresh")
        changed = turn(2, "改成60秒")
        current = turn(3, "继续")
        jobs = {j["id"]: j for j in [old, root, changed]}
        context = task_context.build_task_context(jobs, current)
        self.assertEqual([item["prompt"] for item in context["requests"]], ["NEW_TOPIC 90秒", "改成60秒", "继续"])
        current["group_context_mode"] = "fresh"
        self.assertEqual(len(task_context.build_task_context(jobs, current)["requests"]), 1)
        current["group_context_mode"] = "continue"; current["project_id"] = str(uuid.uuid4())
        self.assertEqual(len(task_context.build_task_context(jobs, current)["requests"]), 1)

    def test_oversize_requirements_fail_explicitly_instead_of_forgetting(self):
        job = turn(1, "原始要求" * 16000)
        with self.assertRaisesRegex(HTTPException, "60000"):
            task_context.build_task_context({}, job)

    def test_partial_edit_retains_last_complete_baseline(self):
        old = turn(0, 'WRITE', result={'delivery': {'status': 'complete', 'content': 'FULL_BODY'}})
        failed = turn(1, 'EDIT', result={'delivery': {'status': 'partial', 'content': 'INCOMPLETE_EDIT'}})
        context = task_context.build_task_context({old['id']: old, failed['id']: failed}, turn(2, 'CONTINUE'))
        self.assertEqual(context['artifact']['content'], 'INCOMPLETE_EDIT')
        self.assertEqual(context['baseline_artifact']['content'], 'FULL_BODY')
        self.assertNotIn('content', task_context.context_summary(context)['baseline_artifact'])

    def test_same_35k_body_after_failed_export_uses_lossless_baseline_reference(self):
        body = "已完成的正文。" * 5000
        self.assertEqual(len(body), 35000)
        first = turn(0, "完成报告", group_context_mode="fresh", result={"delivery": {
            "title": "原始报告", "status": "complete", "content": body,
            "task_spec": {"requirements": [{"id": "body", "description": "完整正文"}]}}})
        retry = turn(1, "补 PDF", result={"delivery": {"title": "报告与 PDF", "status": "partial", "content": body,
            "limitations": ["PDF 文件未生成"], "task_spec": {"documents": {"formats": ["pdf"], "layout": "report"}}}})
        current = turn(2, "继续完成")
        jobs = {item["id"]: item for item in (first, retry)}
        context = task_context.build_task_context(jobs, current)
        latest, baseline = context["artifact"], context["baseline_artifact"]
        self.assertEqual(latest["content"], body)
        self.assertEqual(latest["status"], "partial")
        self.assertEqual(latest["missing_outputs"], ["PDF 文件未生成"])
        self.assertEqual(baseline["job_id"], first["id"])
        self.assertEqual(baseline["title"], "原始报告")
        self.assertEqual(baseline["status"], "complete")
        self.assertEqual(baseline["requirements"][0]["id"], "body")
        self.assertNotIn("content", baseline)
        self.assertEqual(baseline["content_ref"], {"artifact": "artifact", "job_id": retry["id"], "content_sha256": latest["content_sha256"]})
        self.assertEqual(baseline["content_sha256"], latest["content_sha256"])
        self.assertLess(len(task_context.encoded(context)), task_context.MAX_CONTEXT_CHARS)
        self.assertEqual(task_context.quote_task_context(context).count(body), 1)
        self.assertIn("旧稿完成不代表新任务", task_context.quote_task_context(context))
        summary = task_context.context_summary(context)
        self.assertEqual(summary["baseline_artifact"], baseline)
        self.assertNotIn("content", summary["artifact"])
        # Durable JSON round-trip retains the binding and full source bytes.
        restored = json.loads(json.dumps(context, ensure_ascii=False))
        self.assertEqual(restored, context)
        self.assertEqual(jobs[retry["id"]]["result"]["delivery"]["content"], body)

    def test_baseline_dedup_is_exact_and_never_borrows_from_another_task(self):
        body = "完整底稿。" * 4000
        original = turn(0, "写文章", group_context_mode="fresh", result={"delivery": {"status": "complete", "content": body}})
        changed = turn(1, "改一字", result={"delivery": {"status": "partial", "content": body + "改"}})
        foreign = turn(2, "他人项目", result={"delivery": {"status": "complete", "content": body + "改"}})
        foreign["project_id"] = "another-project"
        context = task_context.build_task_context({item["id"]: item for item in (original, changed, foreign)}, turn(3, "继续"))
        self.assertEqual(context["baseline_artifact"]["content"], body)
        self.assertNotIn("content_ref", context["baseline_artifact"])
        self.assertEqual(context["baseline_artifact"]["job_id"], original["id"])
        fresh = turn(4, "新任务", group_context_mode="fresh")
        fresh_context = task_context.build_task_context({item["id"]: item for item in (original, changed)}, fresh)
        self.assertNotIn("baseline_artifact", fresh_context)
        self.assertIsNone(fresh_context["artifact"])

    def test_media_survives_failed_summary_and_later_text_only_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = delivery_media.DeliveryMediaStore(Path(tmp).resolve() / "media")
            raw = io.BytesIO(); Image.new("RGB", (8, 8), "blue").save(raw, format="PNG")
            other_raw = io.BytesIO(); Image.new("RGB", (8, 8), "red").save(other_raw, format="PNG")
            original, failed, edited, current = [turn(i, prompt) for i, prompt in enumerate(
                ["Write an illustrated article", "Add another picture", "Only edit the title", "Keep both pictures"])]
            first = store.save_bytes(original, raw.getvalue(), kind="image", provider="fixture", slot_id="cover")
            second = store.save_bytes(failed, other_raw.getvalue(), kind="image", provider="fixture", slot_id="chapter")
            original["result"] = {"delivery": {"status": "complete", "content": "Original article", "media": [first]}}
            failed.update(status="error", result={"delivery": {"status": "partial", "content": "", "media": [second]}})
            edited["result"] = {"delivery": {"status": "complete", "content": "New title and article", "media": []}}
            jobs = {item["id"]: item for item in [original, failed, edited]}
            context = task_context.build_task_context(jobs, current)
            self.assertEqual(context["artifact"]["content"], "New title and article")
            self.assertEqual([asset["id"] for asset in context["reference_media"]], [second["id"], first["id"]])
            with patch.object(delivery_media, "store", store):
                copied = task_context.reuse_media(current, [second["id"], first["id"]], context, jobs, {"media": []})
                self.assertEqual([store.read(current, asset["id"])[1] for asset in copied], [other_raw.getvalue(), raw.getvalue()])

    def test_media_inventory_obeys_boundary_and_rejects_foreign_ownership(self):
        old, start, foreign, current = [turn(i, prompt) for i, prompt in enumerate(["OLD", "NEW", "OTHER", "Continue"])]
        start["group_context_mode"] = "fresh"
        foreign["conversation_id"] = "another-conversation"
        for item in [old, start, foreign]:
            item["result"] = {"delivery": {"content": "", "media": [{"id": item["id"], "job_id": item["id"],
                "project_id": None, "kind": "image", "sha256": "a" * 64}]}}
        start["result"]["delivery"]["media"].append({"id": "foreign-owned", "job_id": old["id"], "kind": "image"})
        context = task_context.build_task_context({item["id"]: item for item in [old, start, foreign]}, current)
        self.assertEqual([asset["id"] for asset in context["reference_media"]], [start["id"]])
        self.assertEqual(len(context["warnings"]), 1)
        self.assertIsNone(context["artifact"])
        self.assertIn("正文汇总失败前", task_context.quote_task_context(context))

    def test_twenty_reuses_keep_two_unique_images_and_verified_baseline_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "media"
            store = delivery_media.DeliveryMediaStore(root)
            original = turn(0, "Write an illustrated article", group_context_mode="fresh")
            originals = []
            for color in ["blue", "red"]:
                raw = io.BytesIO(); Image.new("RGB", (8, 8), color).save(raw, format="PNG")
                originals.append(store.save_bytes(original, raw.getvalue(), kind="image", provider="fixture", slot_id=color))
            body = "\n".join(f"![illustration]({asset['url']})" for asset in originals)
            original["result"] = {"delivery": {"status": "complete", "content": body, "media": originals}}
            jobs = {original["id"]: original}
            with patch.object(delivery_media, "store", store):
                for index in range(1, 21):
                    current = turn(index, f"Keep both pictures, edit paragraph {index}")
                    context = task_context.build_task_context(jobs, current)
                    self.assertEqual(len(context["reference_media"]), 2)
                    delivery = {"status": "complete", "content": body, "media": []}
                    task_context.reuse_media(current, [item["id"] for item in context["reference_media"]], context, jobs, delivery)
                    current["result"] = {"delivery": delivery}
                    jobs[current["id"]] = current
                failed = turn(21, "Revise conclusion", result={"delivery": {"status": "partial", "content": "Incomplete draft"}})
                jobs[failed["id"]] = failed
                next_turn = turn(22, "Keep complete baseline and original pictures")
                context = task_context.build_task_context(jobs, next_turn)
                self.assertEqual(len(context["requests"]), 23)
                self.assertLess(len(task_context.encoded(context)), 16000)
                self.assertEqual(context["baseline_artifact"]["content"], body)
                self.assertEqual(len(context["reference_media"]), 2)
                self.assertEqual({alias["id"] for alias in context["reference_media_aliases"]}, {asset["id"] for asset in originals})
                delivery = {"media": []}
                selected = [item["id"] for item in context["reference_media"]]
                copies = task_context.reuse_media(next_turn, selected, context, jobs, delivery)
                self.assertEqual(len(delivery["media_reuse_origins"]), 2)
                for origin in delivery["media_reuse_origins"]:
                    self.assertEqual(origin["source_job_id"], original["id"])
                    self.assertIn(origin["source_asset_id"], {asset["id"] for asset in originals})
                    self.assertEqual(origin["sha256"], next(asset["sha256"] for asset in copies if asset["id"] == origin["asset_id"]))
                self.assertEqual(task_context.reuse_media(next_turn, selected, context, jobs, delivery), copies)
                self.assertEqual(len(delivery["media_reuse_origins"]), 2)
                source = originals[0]
                (root / original["id"] / source["id"] / source["name"]).write_bytes(b"changed original")
                with self.assertRaisesRegex(ValueError, "素材副本不可用"):
                    task_context.reuse_media(next_turn, selected, context, jobs, {"media": []})

    def test_media_reuse_cannot_cross_conversation_or_new_task_boundary(self):
        old, fresh, current = turn(0, "OLD"), turn(1, "NEW", group_context_mode="fresh"), turn(2, "Continue")
        asset = {"id": "image", "job_id": old["id"]}
        context = {"reference_media": [asset]}
        jobs = {old["id"]: old, fresh["id"]: fresh}
        with patch.object(delivery_media.store, "read") as read:
            with self.assertRaisesRegex(ValueError, "任务记忆边界"):
                task_context.reuse_media(current, ["image"], context, jobs, {"media": []})
            jobs.pop(fresh["id"])
            old["conversation_id"] = "other"
            with self.assertRaisesRegex(ValueError, "任务记忆边界"):
                task_context.reuse_media(current, ["image"], context, jobs, {"media": []})
            read.assert_not_called()

    def test_media_reuse_is_exact_scoped_and_detects_changed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = delivery_media.DeliveryMediaStore(Path(tmp).resolve() / "media")
            raw = io.BytesIO(); Image.new("RGB", (8, 8), "blue").save(raw, format="PNG")
            old, new = turn(0, "cover"), turn(1, "more pictures")
            source = store.save_bytes(old, raw.getvalue(), kind="image", provider="fixture", slot_id="cover")
            context = {"reference_media": [source]}; delivery = {"media": []}
            with patch.object(delivery_media, "store", store):
                copied = task_context.reuse_media(new, [source["id"]], context, {old["id"]: old}, delivery)
                self.assertEqual(copied[0]["sha256"], source["sha256"])
                self.assertEqual(copied[0]["job_id"], new["id"])
                self.assertEqual(task_context.reuse_media(new, [source["id"]], context, {old["id"]: old}, delivery), copied)
                with self.assertRaises(ValueError):
                    task_context.reuse_media(new, ["unknown"], context, {old["id"]: old}, delivery)
                old["group_room_id"] = "foreign"
                with self.assertRaises(ValueError):
                    task_context.reuse_media(new, [source["id"]], context, {old["id"]: old}, delivery)


class HandoffAndBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_compaction_preserves_exact_user_changes_and_freezes_dispatch(self):
        member = {"id": "m", "name": "Muse", "role": "导演"}
        step = {"kind": "muse", "instruction": "实际生成60秒视频", "expected_output": "MP4"}
        job = {"_task_context": {"sha256": "context-hash", "requests": [{"prompt": "原始主题是纸船"}, {"prompt": "改成60秒无声"}]}}
        delivery = {"model": "ruler", "task_spec": {"goal": "继续"}}
        provider = AsyncMock(return_value=("已确认脚本与真实素材", False))
        with patch.object(group_delivery, "model_output", provider):
            result = await task_handoff.prepare_handoff(job, member, step, "very long background " * 2000, delivery, lambda: None)
            self.assertIn("原始主题是纸船", result); self.assertIn("改成60秒无声", result)
            self.assertLessEqual(len(result), 22000)
            self.assertTrue(step["handoff"]["background_compacted"])
            step["dispatch_prompt"] = result
            self.assertEqual(await task_handoff.prepare_handoff(job, member, step, "different", delivery, lambda: None), result)
            self.assertEqual(provider.await_count, 1)

    async def test_seven_distinct_slots_retry_only_missing_images(self):
        member = {"id": "artist", "name": "绘图者", "model": "gpt-image-2.5"}
        step = {"id": "chapters", "image_count": 7}
        delivery = {"model": "ruler", "media": [], "media_tasks": []}
        raw = json.dumps({"images": [{"caption": f"第{i}章", "prompt": f"chapter-{i} 独立画面"} for i in range(1, 8)]})
        calls = []
        async def generate(job, prompt, on_attempt=None, **options):
            calls.append(options["slot_id"])
            if len(calls) == 3:
                raise RuntimeError("暂时失败")
            return {"id": options["slot_id"], "kind": "image", "sha256": options["slot_id"], "provider": "fixture", **options}
        def read(job, identifier):
            return next(item for item in delivery["media"] if item["id"] == identifier), b"bytes"
        with patch.object(group_delivery, "model_output", AsyncMock(return_value=(raw, False))) as briefing, \
             patch.object(role_images, "generate_image", side_effect=generate), patch.object(role_images.store, "read", side_effect=read):
            with self.assertRaises(RuntimeError):
                await role_images.execute_images({}, member, step, "每章一图", delivery, lambda: None)
            self.assertEqual(len(delivery["media"]), 2)
            await role_images.execute_images({}, member, step, "每章一图", delivery, lambda: None)
            self.assertEqual(len(delivery["media"]), 7)
            self.assertEqual(calls.count("role-chapters-1"), 1)
            self.assertEqual(calls.count("role-chapters-2"), 1)
            self.assertEqual(calls.count("role-chapters-3"), 2)
            self.assertEqual(briefing.await_count, 1)
            self.assertEqual(len({item["caption"] for item in delivery["media"]}), 7)

    def test_default_count_never_rewrites_seven_chapters_and_cover_reuse(self):
        members = [{"id": "artist", "name": "绘图者", "kind": "image", "model": "gpt-image-2.5"}]
        raw = {"title": "七章文章", "requirements": [{"id": "chapters", "kind": "image", "count": 7, "description": "每章一图"},
            {"id": "cover", "kind": "image", "count": 1, "description": "保留封面"}],
            "reuse_media_ids": ["cover"], "steps": [{"id": "draw", "member_id": "artist", "instruction": "绘制七章", "expected_output": "七张图片", "output_kind": "image"}]}
        contract = {"images": 2, "videos": 0, "provider": "auto"}
        parsed = coordination.parse_plan(json.dumps(raw), members, contract, "auto", "每章一张图，保留封面", [{"id": "cover", "kind": "image"}])
        self.assertEqual(contract["images"], 8)
        self.assertEqual(parsed["steps"][0]["image_count"], 7)
        before = copy.deepcopy(contract)
        raw["requirements"][0]["count"] = 20
        with self.assertRaises(ValueError):
            coordination.parse_plan(json.dumps(raw), members, contract, "auto", "继续", [{"id": "cover", "kind": "image"}])
        self.assertEqual(before, contract)
