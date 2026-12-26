"""Loopback HTTP integration tests. All writes go to a disposable review workspace."""
import hashlib
import http.client
import json
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import latex_diff, review_server as server


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve()
        self.draft = self.ws / "draft"
        self.draft.mkdir()
        self.config = dict(source_dir="draft", chapters=[dict(id="one", file="one.md", title="First")],
                           page_limit=3, tab_labels={"markdown": "Text", "prs": "<Proposals & reviews>"})
        (self.ws / "review_config.json").write_text(json.dumps(self.config))
        self.one = self.draft / "one.md"
        self.one.write_text("First\nSecond\nThird\n")
        settings = patch.multiple(server, WORKSPACE=str(self.ws), PAPER_DIR=None, MAIN_TEX="main.tex", PDF_PATH=None)
        settings.start()
        self.addCleanup(settings.stop)
        srv = server.StudioServer(("127.0.0.1", 0), server.UnifiedHandler)
        self.port = srv.server_port
        self.addCleanup(srv.server_close)
        thread = threading.Thread(target=srv.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(srv.shutdown)
        self.key = "/api/prs/pr-001"

    def call(self, path, data=None, status=200, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            if data is None:
                conn.request("GET", path, headers=headers)
            else:
                headers.setdefault("Content-Type", "application/json")
                conn.request("POST", path, json.dumps(data), headers=headers)
            response = conn.getresponse()
            body = response.read()
            self.headers = response.headers
            self.assertEqual(response.status, status, (path, body[:1000]))
            if self.headers.get_content_type() == "application/json":
                return json.loads(body)
            return body
        finally:
            conn.close()

    def create(self, files=None):
        result = self.call("/api/prs", dict(title="Clarify text", files=files or {"one.md": "Updated\n"},
                                            author="Editor", source_session="test-session"), 201)
        self.assertEqual(result["url"], "/prs/pr-001")
        self.assertEqual(result["pr"]["current_rev"], 1)
        return result["pr"]

    def test_tabs_and_strict_ids(self):
        self.assertEqual(server.tab_labels({}), dict(markdown="Markdown", latex="LaTeX", pdf="PDF", prs="PRs"))
        self.assertEqual(self.call("/api/prs")["counts"]["all"], 0)
        self.create()
        for path in ("/", "/pdf", "/en", "/prs", "/prs/pr-001"):
            page = self.call(path).decode()
            self.assertIn("<span>Text</span>", page)
            self.assertIn("&lt;Proposals &amp; reviews&gt;", page)
            self.assertNotIn("<Proposals & reviews>", page)
            self.assertIn('class="pr-count">1</small>', page)
        for part in ("pr-1", "pr-999", "pr-000", "pr-001;test", "PR-001", "pr-001%2f..", "pr-001/other"):
            for prefix in ("/prs/", "/api/prs/"):
                self.call(prefix + part, status=404)
        self.call(self.key + "/unknown", {}, 404)
        self.call("/api/prs/pr-999/merge", {}, 404)

    def test_pr_position_namespace(self):
        self.create()

        def namespace(page):
            self.assertNotIn(str(self.ws), page)
            return re.search(r'data-workspace="([a-f0-9]{16})"', page)[1]

        key = namespace(self.call("/prs").decode())
        self.assertEqual(key, namespace(self.call("/prs/pr-001").decode()))
        with patch.object(server, "WORKSPACE", str(self.draft)):
            self.assertNotEqual(key, namespace(server.render_pr_html("pr-001")))

    def test_same_origin_and_validation(self):
        self.create()
        for suffix in ("", "/pr-001/preview", "/pr-001/merge", "/pr-001/close", "/pr-001/reopen",
                       "/pr-001/request-changes", "/pr-001/comments", "/pr-001/feedback", "/pr-001/update",
                       "/pr-001/edit"):
            for h in (dict(Host="invalid"), dict(Origin="null"), {"Sec-Fetch-Site": "cross-site"}):
                self.call("/api/prs" + suffix, {}, 403, **h)
        self.call("/api/prs", {}, 415, **{"Content-Type": "text/plain"})
        self.call("/api/prs", [], 400)
        self.call("/api/prs", {"title": "Invalid", "files": {"../x": "x"}}, 400)
        for data in ({"selected_files": []}, {"selected_files": ["other"]}, {"rebuild_pdf": "false"},
                     {"expected_rev": True}, {"snapshot_label": []}, {"sync_latest": 0}):
            self.call(self.key + "/merge", data, 400)
        self.call(self.key + "/preview", {"mode": "unknown"}, 400)
        self.assertEqual(self.call(self.key)["pr"]["status"], "open")

    def source(self, name="one.md"):
        return self.call(self.key + "/source?file=" + name)

    def edit(self, src, text, status=200, **kwargs):
        data = dict(file=src["file"], expected_rev=src["rev"], expected_etag=src["etag"],
                    mode="file", content=text)
        return self.call(self.key + "/edit", dict(data, **kwargs), status)

    def test_edit_boundary(self):
        self.create({"one.md": "Updated", "gone.md": "New"})
        for query in ("", "?file=", "?file=one.md&file=gone.md", "?file=../one.md", "?file=two.md",
                      "?file=.%2Fone.md", "?file=%2Fone.md", "?file=main.pdf", "?file=one.md%00"):
            self.call(self.key + "/source" + query, status=400)
        src = self.source()
        for fields in (dict(file="../one.md"), dict(file="two.md"), dict(content=None), dict(note=[]),
                       dict(mode="unknown"), dict(mode="block", start=0, end=3), dict(rebuild_preview=True)):
            self.edit(src, "Other", 400, **fields)
        self.call(self.key + "/edit", {}, 400)
        self.call("/api/prs/pr-999/edit", dict(file="one.md", mode="file", content="Other",
                                               expected_etag=src["etag"], expected_rev=1), 409)
        head = self.ws / "prs/pr-001/head/one.md"
        head.unlink()
        head.symlink_to(self.one)
        self.call(self.key + "/source?file=one.md", status=400)
        self.edit(src, "Other", 400)
        self.assertEqual(self.one.read_text(), "First\nSecond\nThird\n")

    def test_edit_block_stale_and_read_only(self):
        before = self.one.read_bytes()
        (self.draft / "delete.md").write_text("Original")
        text = "# Heading\r\n\r\nSecond 🌱\r\n\r\nThird\r\n"
        self.create({"one.md": text, "delete.md": None})
        deleted = self.source("delete.md")
        self.assertFalse(deleted["editable"])
        self.edit(deleted, "Other", 400)
        src = self.source()
        self.assertEqual((src["pr_id"], src["kind"], src["status"], src["action"], src["editable"]),
                         ("pr-001", "markdown", "open", "modify", True))
        self.assertEqual(src["etag"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(src["live_sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(self.headers["ETag"], '"'+src["etag"]+'"')
        self.edit(src, text, 400)
        block = src["blocks"][1]
        result = self.edit(src, "Replaced", mode="block", start=block["start"], end=block["end"],
                           author="Different", rebuild_preview="redline")
        self.assertNotIn("preview", result)
        self.assertEqual(result["pr"], result["detail"]["pr"])
        self.assertEqual((result["pr"]["current_rev"], result["pr"]["author"]), (2, "Editor"))
        fresh = self.source()
        self.assertEqual(fresh["content"], text.replace("Second 🌱", "Replaced"))
        self.assertEqual((self.ws / "prs/pr-001/base/one.md").read_bytes(), before)
        self.assertEqual(self.one.read_bytes(), before)
        for fields in (dict(expected_rev=1), dict(expected_etag=src["etag"])):
            stale = self.edit(fresh, "Other", 412, **fields)
            self.assertTrue(stale["conflict"])
            self.assertEqual((stale["current_rev"], stale["current_etag"]), (2, fresh["etag"]))
        self.call(self.key + "/close", {})
        self.assertFalse(self.source()["editable"])
        self.edit(fresh, "Other", 409)
        self.call(self.key + "/reopen", {})
        self.call(self.key + "/merge", dict(expected_rev=2))
        self.assertFalse(self.source()["editable"])
        self.edit(fresh, "Other", 409)

    def test_edit_conflict_and_withdraw(self):
        self.create({"one.md": "New\n", "two.md": "Second\n"})
        self.one.write_text("External\n")
        src = self.source()
        self.assertEqual(src["conflict_status"], "conflict")
        self.assertIn("<<<<<<<", src["conflict_text"])
        fields = dict(mode="resolve_conflict", expected_live_sha256=src["live_sha256"])
        self.edit(src, src["conflict_text"], 400, **fields)
        self.one.write_text("Latest\n")
        self.edit(src, "Resolved\n", 412, **fields)
        fields["expected_live_sha256"] = self.source()["live_sha256"]
        result = self.edit(src, "Resolved\n", **fields)
        self.assertEqual(result["detail"]["overall_status"], "clean")
        self.assertEqual((self.ws / "prs/pr-001/base/one.md").read_text(), "Latest\n")
        self.assertEqual(self.one.read_text(), "Latest\n")
        self.assertTrue(self.edit(self.source(), "Latest\n")["removed_file"])
        self.edit(src, "Stale", 412)
        (self.draft / "two.md").write_text("Collision")
        src = self.source("two.md")
        last = self.edit(src, "Collision", 400, mode="resolve_conflict", expected_live_sha256=src["live_sha256"])
        self.assertIn("Close the PR", last["error"])
        self.assertEqual(self.source("two.md")["rev"], 3)

    @unittest.skipUnless(all(shutil.which(c) for c in ("pdflatex", "pdfinfo", "latexdiff")), "Requires TeX tools")
    def test_file_edit_preview_cache_and_merge(self):
        server.PAPER_DIR, server.PDF_PATH = self.draft, self.draft / "main.pdf"
        main = self.draft / "main.tex"
        original = "\\documentclass{article}\n\\begin{document}\nFirst.\n\\end{document}\n"
        main.write_text(original)
        latex_diff.rebuild_pdf(self.ws, self.draft, main.name, server.PDF_PATH)
        before = server.PDF_PATH.read_bytes()
        self.create({main.name: original.replace("First", "Second")})
        old = self.call(self.key + "/preview", dict(mode="preview"))["pdf_url"]
        for rev, mode in enumerate(("redline", "preview"), 2):
            candidate = original.replace("First", "Revised " + str(rev))
            result = self.edit(self.source(main.name), candidate, note="Reviewed", rebuild_preview=mode)
            self.assertEqual((result["pr"]["author"], result["pr"]["current_rev"]), ("Editor", rev))
            self.assertEqual(result["pr"]["revisions"][-1]["note"], "Reviewed")
            self.assertEqual((self.ws / "prs/pr-001/base/main.tex").read_text(), original)
            self.call(old, status=404)
            preview = result["preview"]
            self.assertEqual((preview["ok"], preview["rev"], preview["mode"]), (True, rev, mode))
            self.assertNotIn("pdf_path", preview)
            old = preview["pdf_url"]
            self.assertEqual(preview["download_url"], old + "&download=1")
            cached = result["detail"]["cached_previews"][mode]
            self.assertEqual(cached["pdf_url"], old)
            self.assertEqual(cached["download_url"], preview["download_url"])
            content = self.call(old)
            self.assertTrue(content.startswith(b"%PDF-"))
            self.assertEqual(self.call(cached["download_url"]), content)
            self.assertEqual(self.headers["Content-Disposition"],
                             f'attachment; filename="paper_pr-001_rev{rev}_{mode}.pdf"')
            self.assertEqual((main.read_text(), server.PDF_PATH.read_bytes()), (original, before))
        self.assertTrue(self.call(self.key + "/merge", dict(expected_rev=3))["merge_info"]["pdf_rebuilt"])
        self.assertEqual(main.read_text(), candidate)
        self.assertNotEqual(server.PDF_PATH.read_bytes(), before)

    def test_review_lifecycle(self):
        self.create()
        data = self.call(self.key)
        self.assertFalse(data["has_latex"])
        self.assertEqual(data["page_limit"], 3)
        self.assertEqual(data["cached_previews"], {})
        self.assertTrue(data["files"]["one.md"]["rendered_blocks"])
        self.call(self.key + "/preview", {"mode": "preview"}, 422)
        self.call(self.key + "/request-changes", {"note": "Revise"})
        self.assertEqual(self.call("/api/prs")["counts"],
                         dict(active=1, open=0, changes_requested=1, closed=0, merged=0, all=1))
        payload = dict(files={"one.md": "New\n"}, expected_rev=1)
        updated = self.call(self.key + "/update", payload)["pr"]
        self.assertEqual((updated["status"], updated["current_rev"]), ("open", 2))
        self.call(self.key + "/update", payload, 409)
        self.call(self.key + "/merge", {"expected_rev": 1}, 409)
        self.call(self.key + "/close", {"reason": "Later"})
        self.assertEqual(self.call("/api/prs")["counts"]["closed"], 1)
        self.call(self.key + "/merge", {}, 409)
        self.call(self.key + "/reopen", {})
        self.call(self.key + "/reopen", {}, 409)
        self.call(self.key + "/merge", {"expected_rev": 2})
        self.assertEqual(self.call("/api/prs")["counts"]["merged"], 1)
        self.assertEqual(self.call(self.key)["overall_status"], "historical")
        self.call(self.key + "/merge", {}, 409)

    def test_etag_and_feedback(self):
        self.create()
        url = self.key + "/comments"
        tag = self.call(url)["etag"]
        self.assertEqual(tag, self.headers["ETag"])
        self.assertEqual(tag, self.call(self.key)["comments_etag"])
        comment = dict(file="one.md", side="right", line=1, body="Please explain.")
        self.call(url, dict(comments=[comment]), 428)
        saved = self.call(url, [comment], **{"If-Match": tag})
        self.assertNotEqual(tag, self.headers["ETag"])
        self.assertEqual(self.call("/api/prs")["prs"][0]["open_comments"], 1)
        for data, headers in ((dict(comments=[], expected_etag=tag), {}), ([], {"If-Match": tag})):
            current = self.call(url, data, 412, **headers)
            self.assertEqual(current["comments"], saved["comments"])
            self.assertEqual(self.headers["ETag"], saved["etag"])
        self.call(url, dict(comments=[], expected_etag=tag), 400, **{"If-Match": saved["etag"]})
        def feedback():
            return self.call(self.key + "/feedback", dict(note="Revise", base_url="http://localhost"))["markdown"]
        for part in ("Revise", "Please explain.", "/prs/pr-001", "submit_pr.py --pr pr-001"):
            self.assertIn(part, feedback())
        saved["comments"][0]["status"] = "resolved"
        self.call(url, dict(comments=saved["comments"], expected_etag=saved["etag"]))
        self.assertNotIn("Please explain.", feedback())

    def test_three_way_and_selective_merge(self):
        self.create({"one.md": "Edited\nSecond\nThird\n", "two.md": "Added\n"})
        self.one.write_text("First\nSecond\nLive\n")
        self.assertEqual(self.call("/api/prs")["prs"][0]["overall_status"], "auto_mergeable")
        other = self.draft / "two.md"
        other.write_text("Collision\n")
        self.assertIn("<<<<<<<", self.call(self.key)["files"]["two.md"]["conflict_text"])
        self.assertEqual(self.call(self.key + "/merge", {}, 409)["conflicts"], ["two.md"])
        result = self.call(self.key + "/merge", dict(selected_files=["one.md"]))
        self.assertEqual(result["merge_info"]["skipped_files"], ["two.md"])
        self.assertEqual(result["merge_info"]["merge_strategy"], "three-way")
        self.assertEqual(other.read_text(), "Collision\n")
        self.assertEqual(self.one.read_text(), "Edited\nSecond\nLive\n")

    def test_markdown_versions(self):
        server.snapshot_markdown()
        self.create()
        self.assertEqual(self.call(self.key)["latest_snapshot"], "v1")
        self.assertTrue(self.call(self.key + "/merge", {})["merge_info"]["synced_latest"])
        self.call("/api/prs", dict(title="Second", files={"one.md": "Another"}), 201)
        result = self.call("/api/prs/pr-002/merge", dict(create_snapshot=True, snapshot_label="New"))
        self.assertEqual(result["merge_info"]["created_snapshot"], "v2")
        self.assertEqual((self.ws / "versions/v1/one.md").read_text(), "Updated\n")
        self.assertEqual((self.ws / "versions/v2/one.md").read_text(), "Another")
        self.assertEqual(server.load_config()["version_labels"]["v2"], "New")

    def test_horizontal_box_count_excludes_vertical_boxes(self):
        stats = server.pr_engine._compile_stats("Overfull \\vbox\nOverfull \\hbox\n")
        self.assertEqual(stats["overfull_count"], 1)

    def test_preview_pdf_disposition(self):
        self.create()
        config = dict(self.config, title='  Sample / "Draft" 试稿\r\n')
        (self.ws / "review_config.json").write_text(json.dumps(config))
        for mode in ("preview", "redline"):
            name = f"{mode}_{'a' * 64}.pdf"
            pdf = b"%PDF-1.4\n% " + mode.encode() + b"\n%%EOF\n"
            (self.ws / "prs/pr-001/preview" / name).write_bytes(pdf)
            for query, disposition in (("", "inline"), ("&download=0", "inline"), ("&download=1", "attachment")):
                with self.subTest(mode=mode, query=query):
                    body = self.call(self.key + "/pdf?file=" + name + query)
                    self.assertEqual(body, pdf)
                    self.assertEqual(self.headers["Content-Type"], "application/pdf")
                    self.assertEqual(self.headers["Content-Length"], str(len(pdf)))
                    self.assertEqual(self.headers["Content-Disposition"],
                                     f'{disposition}; filename="Sample-Draft_pr-001_rev1_{mode}.pdf"')

    def test_preview_boundary(self):
        self.create()
        path = self.key + "/pdf?file="
        name = "preview_" + "1" * 64 + ".pdf"
        for part in ("../main.pdf", "%2e%2e%2f" + name, name + "%00", name + "&file=" + name, "a.pdf"):
            self.call(path + part, status=400)
            self.call(path + part + "&download=1", status=400)
        self.call(path + name, status=404)
        folder = self.ws / "prs/pr-001/preview"
        (folder / name).symlink_to(self.one)
        self.call(path + name, status=404)
        (folder / name).unlink()
        folder.rmdir()
        folder.symlink_to(self.draft)
        (self.draft / name).write_bytes(b"%PDF-")
        self.call(path + name, status=404)

    @unittest.skipUnless(shutil.which("pdflatex") and shutil.which("pdfinfo"), "Requires TeX and pdfinfo")
    def test_custom_entry_preview_cache_and_real_rollback(self):
        server.PAPER_DIR, server.MAIN_TEX, server.PDF_PATH = self.draft, "article.tex", self.draft / "proof.pdf"
        main = self.draft / server.MAIN_TEX
        original = "\\documentclass{article}\n\\begin{document}\nFirst.\n\\end{document}\n"
        main.write_text(original)
        latex_diff.rebuild_pdf(self.ws, self.draft, main.name, server.PDF_PATH)
        before = server.PDF_PATH.read_bytes()
        self.create({main.name: original.replace("First", "Second"), "other.md": "Text"})
        block = self.source(main.name)["blocks"][0]
        rendered = self.call(self.key)["files"][main.name]["rendered_blocks"][0]
        self.assertEqual(rendered["new_raw"], "Second.")
        self.assertEqual((rendered["start"], rendered["end"]), (block["start"], block["end"]))
        url = self.key + "/preview"
        args = dict(mode="preview", selected_files=[main.name])
        self.call(url, dict(args, expected_rev=2), 409)
        result = self.call(url, args)
        self.assertNotIn("pdf_path", result)
        self.assertEqual(result["download_url"], result["pdf_url"] + "&download=1")
        self.assertFalse(result["cached"])
        self.assertEqual((result["base_pages"], result["pages"], result["page_delta"], result["page_limit"]),
                         (1, 1, 0, 3))
        self.assertTrue(self.call(result["pdf_url"]).startswith(b"%PDF-"))
        self.assertEqual(self.headers["Content-Type"], "application/pdf")
        self.assertEqual(self.headers["Cache-Control"], "no-store")
        self.assertTrue(self.call(url, args)["cached"])
        self.assertFalse(self.call(url, dict(args, force=True))["cached"])
        query = self.key + "?selected_files=article.tex"
        self.assertEqual(self.call(query)["cached_previews"]["preview"]["pdf_url"], result["pdf_url"])
        self.assertFalse(self.call(self.key)["cached_previews"])
        (self.draft / "extra.sty").write_text("% updated")
        self.assertFalse(self.call(query)["cached_previews"])
        warning = original.replace("First", r"See \ref{missing} and \cite{absent}")
        self.call(self.key + "/update", dict(files={main.name: warning}))
        for report in (self.call(url, args), self.call(query)["cached_previews"]["preview"]):
            self.assertEqual((report["undefined_refs"], report["undefined_cites"]), (1, 1))
            self.assertIn("missing", report["log"])
            self.assertIn("absent", report["log"])
        self.call(self.key + "/update", dict(files={main.name: original.replace("First", r"\BrokenCommand")}))
        self.assertIn("Undefined control sequence", self.call(url, args, 422)["log"])
        result = self.call(self.key + "/merge", {}, 422)
        self.assertTrue(result["rolled_back"])
        self.assertIn("Undefined control sequence", result["log"])
        self.assertEqual(main.read_text(), original)
        self.assertFalse((self.draft / "other.md").exists())
        self.assertEqual(server.PDF_PATH.read_bytes(), before)
        saved = self.edit(self.source(main.name), original.replace("First", r"\UnknownCommand"),
                          rebuild_preview="preview")
        self.assertTrue(saved["ok"])
        self.assertFalse(saved["preview"]["ok"])
        self.assertIn("Undefined control sequence", saved["preview"]["log"])
        self.assertEqual(self.source(main.name)["rev"], saved["pr"]["current_rev"])
        self.assertEqual((main.read_text(), server.PDF_PATH.read_bytes()), (original, before))
