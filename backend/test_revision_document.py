import hashlib
import unittest

from backend.revision_document import apply_review_edits, article_recovery_context, restored_article


class RestoredArticleTests(unittest.TestCase):
    def test_edit_only_literal_non_overlapping_prose_and_preserve_figures_and_sources(self):
        text = "# A title\n\nA paragraph and another thought.\n\n![Fig](/api/media/test)\n\n图 1｜题注\n\n[Study](https://example.org)"
        corrected = apply_review_edits(text, [{"before": "A paragraph", "after": "Two related findings"},
                                             {"before": "another thought", "after": "a measured result"}])
        self.assertEqual(corrected, text.replace("A paragraph", "Two related findings").replace("another thought", "a measured result"))
        for edits in ([{"before": a, "after": b}] for a, b in (
                ("A title", "Changed"), ("题注", "Changed"), ("Study", "X](https://other.example/"),
                ("/api/media/test", "/api/media/other"), ("paragraph", "x\n\n# heading"), ("absent", "invented"))):
            with self.assertRaises(ValueError):
                apply_review_edits(text, edits)
        with self.assertRaises(ValueError):
            apply_review_edits(text, [{"before": "A paragraph", "after": "New"}, {"before": "paragraph", "after": "Part"}])

    def setUp(self):
        self.source = "source"
        self.old = [dict(id=f"old-{i}", job_id=self.source, kind="image", sha256=str(i) * 64, slot_id=f"role-art-{i}",
                         url=f"/original/{i}.png", caption=f"第 {i} 核心章节配图：主题{i}") for i in (1, 2)]
        self.new = [{**a, "id": f"copy-{i}", "slot_id": f"reuse-{i}", "url": f"/current/{i}.png"}
                    for i, a in enumerate(self.old, 1)]
        def doc(text, **kw):
            return dict(content=text, content_sha256=hashlib.sha256(text.encode()).hexdigest(), **kw)
        self.memory = dict(revision_source_job_id=self.source, reference_media=self.old,
                           artifact=doc("# 原稿\n\n原有内容", job_id=self.source),
                           working_drafts=[doc("# 审核后的文章\n\n第一部分\n\n图 1｜训练与作答\n\n第二部分\n\n图 2｜核算\n\n参考来源",
                                               content_format="article_markdown")])

    def test_verified_pictures_go_before_corresponding_captions_even_if_copies_are_reversed(self):
        title, body = restored_article(self.memory, self.new[::-1])
        self.assertEqual(title, "审核后的文章")
        self.assertIn("(/current/1.png)\n\n图 1｜训练与作答", body)
        self.assertIn("(/current/2.png)\n\n图 2｜核算", body)
        self.assertIn("参考来源", body)
        self.assertIsNone(restored_article(self.memory, self.new[:1]))
        self.assertIsNone(restored_article({**self.memory, "revision_source_job_id": "other"}, self.new))

    def test_existing_source_links_are_rebound_without_duplicating_images(self):
        text = "# Existing article\n\n![First](/original/1.png)\n\nMiddle\n\n{{media:role-art-2}}"
        self.memory.update(working_drafts=[], artifact=dict(job_id=self.source, content=text,
                           content_sha256=hashlib.sha256(text.encode()).hexdigest()))
        title, body = restored_article(self.memory, self.new)
        self.assertEqual(title, "Existing article")
        self.assertEqual(body.count("!["), 2)
        self.assertTrue(body.index("/current/1.png") < body.index("Middle") < body.index("/current/2.png"))
        self.memory["artifact"]["content"] += " modified after receipt"
        self.assertIsNone(restored_article(self.memory, self.new))

    def test_resume_upgrades_only_the_same_immutable_review_from_the_same_room(self):
        step_text = "```html\n<article><h1>Reviewed</h1><p>Real article</p></article>\n```"
        digest = hashlib.sha256(step_text.encode()).hexdigest()
        step = dict(id="review", member_id="editor", kind="model", output_kind="text", status="complete",
                    output=step_text, output_sha256=digest)
        source = dict(id=self.source, project_id="project", group_room_id="room", conversation_id="room",
                      result={"delivery": {"steps": [step]}})
        frozen = dict(step_id="review", member_id="editor", content="Reviewed\nReal article", source_sha256=digest)
        memory = {**self.memory, "project_id": "project", "room_id": "room", "working_drafts": [frozen]}
        result = article_recovery_context(memory, {self.source: source})
        self.assertEqual(result["working_drafts"][0]["content_format"], "article_markdown")
        self.assertEqual(memory["working_drafts"], [frozen])
        for changed in ({"project_id": "other"}, {"conversation_id": "other"}, {"group_room_id": "other"}):
            self.assertIs(article_recovery_context(memory, {self.source: {**source, **changed}}), memory)
        step.update(output=step_text.replace("Reviewed", "Changed"))
        self.assertEqual(article_recovery_context(memory, {self.source: source})["working_drafts"], [frozen])
