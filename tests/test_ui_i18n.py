"""Language negotiation and HTML contracts with synthetic loopback requests."""
import json
import re
import tempfile
import threading
import unittest
from pathlib import Path
from string import Formatter
from unittest.mock import patch
from urllib.request import Request, urlopen

from scripts import pr_engine, review_server as server, ui_i18n


ROUTES = ("/", "/en", "/pdf", "/prs", "/prs/pr-001")
CJK = re.compile(r"[\u4e00-\u9fff]")


class CatalogTests(unittest.TestCase):
    def test_complete_pairs(self):
        en, zh = ui_i18n.CATALOG["en"], ui_i18n.CATALOG["zh"]
        self.assertEqual(en.keys(), zh.keys())
        self.assertEqual(en.keys(), ui_i18n.MESSAGES.keys())
        formatter = Formatter()

        def fields(value):
            return sorted(field for _, field, _, _ in formatter.parse(value) if field is not None)

        for key in en:
            with self.subTest(key=key):
                self.assertEqual(len(ui_i18n.MESSAGES[key]), 2)
                self.assertTrue(en[key].strip() and zh[key].strip())
                self.assertNotRegex(en[key], CJK)
                self.assertEqual(fields(en[key]), fields(zh[key]))
                for field in fields(en[key]):
                    self.assertRegex(field, r"^[A-Za-z_]\w*$")

    def test_language_preferences(self):
        for header, expected in [
            ("", "en"), ("ZH-hans-CN,zh;q=0.9", "zh"), ("en-US,zh;q=0.8", "en"),
            ("fr,zh-TW;q=0.7", "zh"), ("zh;q=0,en", "en"), ("zh;q=0.4,en;q=0.8", "en"),
            ("es, *", "en"), ("zh;q=oops,en", "en")
        ]:
            with self.subTest(header=header):
                self.assertEqual(ui_i18n.resolve_language({}, {}, header), expected)


class PageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name).resolve()
        self.draft = self.ws / "draft"
        self.draft.mkdir()
        self.config = dict(title="Example", chapters=[dict(id="one", title="First", file="one.md")],
                           source_dir="draft", paper_dir="draft", venue="Workshop", page_limit=8)
        self.configure()
        (self.draft / "one.md").write_text("# First\n\nSome sample text.\n")
        (self.draft / "main.tex").write_text(
            r"\documentclass{article}\begin{document}\section{Sample}Text.\end{document}")
        pr_engine.create_pr(self.ws, self.draft, "Draft changes", {"one.md": "Revised text.\n"})
        settings = patch.multiple(server, WORKSPACE=str(self.ws), PAPER_DIR=self.draft,
                                  MAIN_TEX="main.tex", PDF_PATH=self.draft / "main.pdf")
        settings.start()
        self.addCleanup(settings.stop)
        srv = server.StudioServer(("127.0.0.1", 0), server.UnifiedHandler)
        self.base = f"http://127.0.0.1:{srv.server_port}"
        self.addCleanup(srv.server_close)
        thread = threading.Thread(target=srv.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(srv.shutdown)

    def configure(self, **options):
        (self.ws / "review_config.json").write_text(json.dumps({**self.config, **options}))

    def get(self, path, header=""):
        request = Request(self.base + path, headers={"Accept-Language": header})
        with urlopen(request, timeout=5) as response:
            return response.read().decode()

    def test_english_html_including_scripts(self):
        for path in ROUTES:
            with self.subTest(path=path):
                page = self.get(path, "en-US,en;q=0.9")
                self.assertNotRegex(page, CJK)
                self.assertIn('<html lang="en"', page)
                self.assertIn('aria-label="Switch to Simplified Chinese"', page)
                self.assertIn(" · Paper Review</title>", page)

    def test_live_config_and_query_priority(self):
        for config, header, query, lang in [
            ({}, "zh-CN,zh", "", "zh-CN"),
            (dict(language="auto"), "en-GB", "", "en"),
            (dict(language="bad"), "zh-Hans", "?lang=other", "zh-CN"),
            (dict(language=["zh"]), "en", "", "en"),
            (dict(language="zh"), "en", "", "zh-CN"),
            (dict(language="en"), "zh", "?lang=auto", "en"),
            (dict(language="en"), "en", "?other=42&lang=zh", "zh-CN"),
            (dict(language="zh"), "zh", "?lang=en&other=42", "en"),
        ]:
            self.configure(**config)
            for path in ROUTES:
                with self.subTest(path=path, config=config, query=query):
                    page = self.get(path + query, header)
                    self.assertIn(f'<html lang="{lang}"', page)
                    if lang == "zh-CN":
                        self.assertIn(" · 论文审阅</title>", page)
                        self.assertIn('aria-label="切换到英文"', page)
                    else:
                        self.assertNotRegex(page, CJK)

    def test_user_labels_and_text_are_opaque(self):
        self.configure(tab_labels={"md": "样例 & Edit"}, version_labels={"live": "版本 A"},
                       title="自定义标题", chapters=[dict(id="one", title="标题", file="one.md")])
        (self.draft / "one.md").write_text('正文 <span data-i18n="edit"></span>\n')
        for lang in ("en", "zh"):
            page = self.get("/?base=live&target=live&lang=" + lang)
            for text in ("样例 &amp; Edit", "版本 A", "自定义标题", "标题", "正文 &lt;span"):
                self.assertIn(text, page)
            self.assertIn('value="live" selected>版本 A</option>', page)

    def test_snapshot_defaults_and_explicit_labels(self):
        server.snapshot_markdown()
        server.latex_diff.snapshot_en_version(self.ws, self.draft)
        self.assertIn("v1 · Markdown 快照", self.get("/?lang=zh"))
        self.assertIn("en-v1 · 初始 LaTeX 快照", self.get("/en?lang=zh"))
        # Identical prose explicitly entered as a label must stay as entered.
        server.snapshot_markdown("v2 · Markdown Snapshot")
        server.latex_diff.snapshot_en_version(self.ws, self.draft, "en-v2 · LaTeX Snapshot")
        self.assertIn("v2 · Markdown Snapshot", self.get("/?lang=zh"))
        self.assertIn("en-v2 · LaTeX Snapshot", self.get("/en?lang=zh"))
        cfg = server.load_config()
        cfg["version_labels"]["v1"] = "Edited label"
        self.configure(**cfg)
        self.assertIn("Edited label", self.get("/?lang=zh"))

    def test_unavailable_views(self):
        with patch.multiple(server, PAPER_DIR=None, PDF_PATH=None):
            for path in ("/en", "/pdf"):
                self.assertNotRegex(self.get(path + "?lang=en"), CJK)
                self.assertIn("请使用 --paper-dir", self.get(path + "?lang=zh"))

    def test_feedback_uses_ui_language_and_preserves_comments(self):
        tag = pr_engine.get_pr_comments(self.ws, "pr-001")["etag"]
        comment = dict(file="one.md", body="原文 Edit", quote="Example", line=1, side="right")
        pr_engine.save_pr_comments(self.ws, "pr-001", [comment], tag)
        for lang, heading in [(None, "Reviewer note"), ("en", "Reviewer note"), ("zh", "审阅意见")]:
            payload = {"note": "Review this"}
            if lang:
                payload["lang"] = lang
            req = Request(self.base + "/api/prs/pr-001/feedback", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
            with urlopen(req, timeout=5) as response:
                markdown = json.load(response)["markdown"]
            self.assertEqual(markdown, pr_engine.export_review_feedback(self.ws, "pr-001", **payload))
            for text in (heading, "原文 Edit", "Draft changes", "Review this", "> Example"):
                self.assertIn(text, markdown)

