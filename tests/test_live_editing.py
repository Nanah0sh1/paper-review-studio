"""Regression tests for source edits. No running server or TeX installation required."""
import hashlib
import json
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from scripts import latex_diff as latex
from scripts import review_server as server


class EditingTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.ws = Path(scratch.name).resolve()
        self.live = self.ws / "draft"
        self.live.mkdir()
        self.md = self.live / "one.md"
        self.md.write_bytes(b"First\r\n\r\nSecond\r\n")
        self.config = self.ws / "review_config.json"
        self.configure("draft")
        self.tex = self.live / "article.tex"
        self.pdf = self.live / "main.pdf"
        self.tex.write_text("\\begin{document}\nOld\n\\end{document}\n")
        settings = patch.multiple(server, WORKSPACE=str(self.ws), PAPER_DIR=self.live,
                                  MAIN_TEX=self.tex.name, PDF_PATH=self.pdf)
        settings.start()
        self.addCleanup(settings.stop)

    def configure(self, source):
        self.config.write_text(json.dumps({
            "source_dir": source, "chapters": [{"id": "ch0", "title": "First", "file": self.md.name}],
        }))

    def snapshot_tex(self):
        return latex.snapshot_en_version(self.ws, self.live, main_tex=self.tex.name)

    def test_build_storage_is_not_editable(self):
        for name in ("build_cache/live/item.tex", "sub/.warm_preview/item.tex"):
            path = self.live / name
            path.parent.mkdir(parents=True)
            path.write_text("Example")
            with self.assertRaises(PermissionError):
                server.live_path(self.live, name, (".tex",))

    def assert_manifest(self, first, pages):
        entries = json.loads((self.ws / "en_versions/manifest.json").read_bytes())["versions"]
        self.assertEqual(entries[0], first)
        self.assertEqual(entries[1]["pages"], pages)
        for entry in entries:
            for name, digest in entry["files_sha256"].items():
                data = (self.ws / "en_versions" / entry["id"] / name).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
        self.assertIn("main.pdf", entries[1]["files_sha256"])

    def test_edit_latest_tex_rebuild_and_redline(self):
        self.tex.write_text(r"\begin{document}\input{sections/summary}\end{document}")
        name = "sections/summary.tex"
        section = self.live / name
        section.parent.mkdir()
        section.write_text("First")
        first = self.snapshot_tex()
        section.write_text("Second")
        self.snapshot_tex()

        def compile_stub(directory, paper, workspace, main, base, target, **kwargs):
            (directory / "redline.pdf").write_bytes(target[name])
            return 1

        def rebuild_stub(directory, main, **kwargs):
            pdf = directory / "article.pdf"
            pdf.write_bytes(b"%PDF-" + (directory / name).read_bytes())
            return pdf, "Output written on article.pdf (2 pages, 123 bytes)."

        def redline():
            return server.redline_report("en-v1", "en-v2")

        with patch.object(latex, "_compile", side_effect=compile_stub), \
                patch.object(latex, "compile_pdf", side_effect=rebuild_stub):
            self.assertTrue(redline()["ok"])
            self.assertTrue(redline()["cached"])
            payload = dict(section=latex.section_id(name), content="Updated", rebuild=True,
                           target="en-v1", path="../en-v1/article.tex")
            status, result = server.save_source("section", payload, server.etag(section.read_bytes()))
            self.assertEqual((status, result["latest"], result["build"]["pages"]), (200, "en-v2", 2))
            for folder in (self.live, self.ws / "en_versions/en-v2"):
                self.assertEqual((folder / name).read_bytes(), b"Updated")
                self.assertEqual((folder / "main.pdf").read_bytes(), b"%PDF-Updated")
            self.assert_manifest(first, 2)
            self.assertIn(name, server.latex_versions()[-2]["files_sha256"])
            self.assertFalse((self.ws / "en_versions/en-v1/main.pdf").exists())
            refreshed = redline()
            self.assertFalse(refreshed["cached"])
            self.assertEqual(Path(refreshed["pdf_path"]).read_bytes(), b"Updated")
            self.assertTrue(redline()["cached"])

    def test_markdown_edit_updates_latest_only(self):
        before = self.md.read_bytes()
        server.snapshot_markdown()
        server.snapshot_markdown()
        payload = dict(chapter="ch0", content="Edited", start_line=1, end_line=1,
                       expected_block_text="First", target="v1", file="../v1/one.md")
        status, result = server.save_source("chapter", payload, server.etag(before))
        self.assertEqual((status, result["latest"]), (200, "v2"))
        self.assertEqual(self.md.read_bytes(), b"Edited\r\n\r\nSecond\r\n")
        self.assertEqual((self.ws / "versions/v2/one.md").read_bytes(), self.md.read_bytes())
        self.assertEqual(server.save_source("chapter", payload, server.etag(before))[0], 412)
        self.assertEqual((self.ws / "versions/v1/one.md").read_bytes(), before)

    def test_standalone_pdf_only_syncs_matching_tex_and_bib(self):
        self.tex.write_text(r"\begin{document}Text\bibliography{refs}\end{document}")
        bib = self.live / "refs.bib"
        bib.write_text("One")
        first = self.snapshot_tex()
        self.snapshot_tex()
        saved = self.ws / "en_versions/en-v2/main.pdf"
        with patch.object(latex, "rebuild_pdf", return_value="Output written on article.pdf (3 pages)."):
            self.pdf.write_bytes(b"%PDF-Matching")
            self.assertTrue(server.rebuild_live_pdf()["ok"])
            self.assertEqual(saved.read_bytes(), self.pdf.read_bytes())
            self.pdf.write_bytes(b"%PDF-External")
            self.assertEqual(server.latex_pair(server.latex_versions(), {}), ("en-v1", "en-v2"))
            for path in (bib, self.tex):
                before = path.read_bytes()
                path.write_bytes(before + b" updated")
                self.assertEqual(server.latex_pair(server.latex_versions(), {}), ("en-v2", "live"))
                self.assertTrue(server.rebuild_live_pdf()["ok"])
                self.assertEqual(saved.read_bytes(), b"%PDF-Matching")
                path.write_bytes(before)
        self.assert_manifest(first, 3)
        self.assertFalse((self.ws / "en_versions/en-v1/main.pdf").exists())

    def test_bare_routes_show_external_edits_and_respect_explicit_pairs(self):
        for _ in range(2):
            server.snapshot_markdown()
            self.snapshot_tex()

        def check(route, base, target):
            handler = object.__new__(server.UnifiedHandler)
            handler.path = route
            handler.headers = {}
            with patch.object(handler, "_local_request", return_value=True), \
                    patch.object(handler, "_send_bytes") as send:
                handler.do_GET()
            page = send.call_args.args[0].decode()
            for key, version in [("base", base), ("target", target)]:
                options = re.search(f'<select[^>]*id="sel-{key}"[^>]*>(.*?)</select>', page, re.S)
                self.assertRegex(options[1], rf'<option value="{re.escape(version)}" selected(?:\s[^>]*)?>')

        for route, path, key, prefix in [("/en", self.tex, "section", "en-"), ("/", self.md, "chapter", "")]:
            a, b = prefix + "v1", prefix + "v2"
            check(route, a, b)
            path.write_bytes(b"External")
            check(route, b, "live")
            check(f"{route}?base={a}&target={b}", a, b)
            payload = {key: path.name, "content": "From editor"}
            self.assertEqual(server.save_source(key, payload, server.etag(path.read_bytes()))[0], 200)
            check(route, a, b)

    def test_snapshot_sync_rejects_symlinks_and_rolls_back_manifest_failure(self):
        for _ in range(2):
            server.snapshot_markdown()
            self.snapshot_tex()
        before = self.md.read_bytes()
        latest = self.ws / "versions/v2/one.md"
        latest.unlink()
        latest.symlink_to(self.ws / "versions/v1/one.md")
        with self.assertRaises(PermissionError):
            server.save_source("chapter", dict(chapter="ch0", content="no"), server.etag(before))
        self.assertEqual(latest.read_bytes(), before)
        self.assertEqual(self.md.read_bytes(), before)
        before = self.tex.read_bytes()
        with patch.object(latex, "_write_json", side_effect=OSError("manifest write failed")):
            with self.assertRaises(OSError):
                server.save_source("section", dict(section=self.tex.name, content="no"), server.etag(before))
        self.assertEqual(self.tex.read_bytes(), before)
        for version in ("en-v1", "en-v2"):
            self.assertEqual((self.ws / "en_versions" / version / self.tex.name).read_bytes(), before)

    def test_markdown_line_spans_and_exact_replacement(self):
        text = ("# 🧪\r\n\r\n  Paragraph\r\ncontinued\r\n- Item\r\n  more\r\n"
                "| A | B |\r\n| --- | --- |\r\n| X | Y |\r\n"
                "~~~py\r\n\r\n# example\r\n~~~\r\n$$\r\nx+y\r\n$$\r\n")
        self.md.write_bytes(text.encode())
        blocks = server.parse_markdown_blocks(text)
        self.assertEqual([(b["type"], b["start_line"], b["end_line"]) for b in blocks], [
            ("h1", 1, 1), ("p", 3, 4), ("list", 5, 6), ("table", 7, 9),
            ("code", 10, 13), ("math", 14, 16),
        ])
        for b in blocks:
            self.assertEqual(text[b["raw_start"]:b["raw_end"]], b["raw"])
        self.md.chmod(0o640)
        payload = dict(chapter="ch0", start_line=3, end_line=4, content="Changed",
                       expected_block_text="  Paragraph\r\ncontinued")
        status, response = server.save_source("chapter", payload, server.etag(text.encode()))
        self.assertEqual(status, 200)
        self.assertEqual(self.md.read_bytes(), text.replace(blocks[1]["raw"], "Changed").encode())
        self.assertEqual(response["etag"], server.etag(self.md.read_bytes()))
        self.assertEqual(self.md.stat().st_mode & 0o777, 0o640)

    def test_duplicate_tex_in_document_body_with_comments(self):
        text = (r"\newcommand{\example}{Same}" "\r\n" r"\begin{document}" "\r\n"
                "% Same 🧪\r\n\\section{Title}\r\n  Same % keep\r\n\r\n  Same\r\n"
                "\\[ x+y \\]\r\n\\begin{table}\r\n\\toprule\r\n\\end{table}\r\n"
                "\\end{document}\r\n")
        self.tex.write_bytes(text.encode())
        blocks = list(latex.section_blocks(text, main=True))
        self.assertEqual([b.kind for b in blocks], ["section", "paragraph", "paragraph", "equation", "table"])
        for b in blocks:
            self.assertEqual(text[b.raw_start:b.raw_end], b.raw)
            self.assertEqual(b.start_line, 1 + text.count("\n", 0, b.raw_start))
            self.assertEqual(b.end_line, 1 + text.count("\n", 0, b.raw_end))
        block = blocks[1]
        payload = dict(section=self.tex.name, content="New", expected_block_text=block.raw, **block.span())
        status, _ = server.save_source("section", payload, server.etag(text.encode()))
        self.assertEqual(status, 200)
        self.assertEqual(self.tex.read_bytes(), text.replace("Same %", "New %").encode())

    def test_stale_span_and_concurrent_saves(self):
        before = self.md.read_bytes()
        revision = server.etag(before)
        payload = dict(chapter="ch0", content="invalid", expected_block_text="First", start_line=3, end_line=3)
        status, response = server.save_source("chapter", payload, revision)
        self.assertEqual((status, response["content"]), (412, before.decode()))

        def save(text):
            return server.save_source("chapter", dict(chapter="ch0", content=text), revision)

        with ThreadPoolExecutor(2) as workers:
            results = sorted(workers.map(save, ["A", "B"]), key=lambda r: r[0])
        self.assertEqual([status for status, _ in results], [200, 412])
        self.assertEqual(results[1][1]["content"], self.md.read_text())
        self.assertEqual(results[1][1]["etag"], results[0][1]["etag"])

    def test_snapshot_publication_and_rollback(self):
        before = self.md.read_bytes()
        self.assertEqual(server.snapshot_markdown()["id"], "v1")
        self.md.write_text("Revised")
        old = self.config.read_bytes()
        with patch.object(server, "atomic_save", side_effect=OSError("config write failed")):
            with self.assertRaises(OSError):
                server.snapshot_markdown()
        self.assertEqual(self.config.read_bytes(), old)
        self.assertEqual(server.list_versions(), ["v1"])
        self.assertEqual(server.snapshot_markdown("Draft")["id"], "v2")
        self.assertEqual((self.ws / "versions/v1/one.md").read_bytes(), before)
        self.assertEqual((self.ws / "versions/v2/one.md").read_text(), "Revised")
        self.assertEqual(server.load_config()["version_labels"]["v2"], "Draft")

    def test_allowlist_read_only_and_snapshot_aliases(self):
        server.snapshot_markdown()
        archived = self.ws / "versions/v1"
        for name in ("../one.md", self.md.as_posix(), "extra.md"):
            with self.assertRaises(FileNotFoundError):
                server.find_source("chapter", name)
        self.md.chmod(0o444)
        with self.assertRaises(PermissionError):
            server.save_source("chapter", dict(chapter="ch0", content="no"), server.etag(self.md.read_bytes()))
        self.md.unlink()
        self.md.symlink_to(archived / self.md.name)
        self.assertFalse(server.source_files("chapter"))
        self.configure("versions/v1")
        self.assertFalse(server.source_files("chapter"))
        archived_tex = self.ws / "en_versions/en-v1"
        archived_tex.mkdir(parents=True)
        (archived_tex / self.tex.name).write_bytes(self.tex.read_bytes())
        with patch.multiple(server, PAPER_DIR=archived_tex, PDF_PATH=archived_tex / self.pdf.name):
            self.assertFalse(server.source_files("section"))
            self.assertFalse(server.can_rebuild())

    def test_failed_build_preserves_repair_range_after_reparse(self):
        first = self.snapshot_tex()
        self.pdf.write_bytes(b"%PDF-previous")
        previous = self.snapshot_tex()
        block, = latex.section_blocks(self.tex.read_text(), main=True)
        bad = "\\section{unfinished\n\n\\textbf{<draft>"
        payload = dict(section=self.tex.name, content=bad, rebuild=True, expected_block_text=block.raw,
                       raw_start=block.raw_start, raw_end=block.raw_end)
        with patch.object(server, "rebuild_latex_pdf", return_value={"ok": False, "error": "unfinished"}):
            status, report = server.save_source("section", payload, server.etag(self.tex.read_bytes()))
        self.assertEqual(status, 200)
        self.assertTrue(report["saved"])
        self.assertFalse(report["build"]["ok"])
        latest = self.ws / "en_versions/en-v2"
        self.assertEqual((latest / self.tex.name).read_bytes(), self.tex.read_bytes())
        self.assertEqual((latest / "main.pdf").read_bytes(), b"%PDF-previous")
        self.assert_manifest(first, previous["pages"])
        # The broken revision remains viewable even after reloading.
        diff = latex.build_en_section_diff(self.ws, self.live, "live", "live", self.tex.name)
        self.assertIn("&lt;draft&gt;", diff["sections"][0]["blocks"][-1]["clean"])
        payload.update(content="Fixed", expected_block_text=bad, raw_end=report["raw_end"], rebuild=False)
        self.assertEqual(server.save_source("section", payload, report["etag"])[0], 200)
        self.assertEqual(self.tex.read_text(), "\\begin{document}\nFixed\n\\end{document}\n")
        self.assertEqual((latest / self.tex.name).read_bytes(), self.tex.read_bytes())
        self.assert_manifest(first, previous["pages"])
