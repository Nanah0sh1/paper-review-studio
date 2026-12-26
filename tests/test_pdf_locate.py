"""Loopback reverse search using a disposable two-column document."""
import json
import shutil
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from scripts import latex_diff as latex, review_server as server

if __package__:
    from . import test_pr_server
else:
    import test_pr_server


class LocateTests(unittest.TestCase):
    call = test_pr_server.ServerTests.call
    create = test_pr_server.ServerTests.create

    def setUp(self):
        test_pr_server.ServerTests.setUp(self)
        server.PAPER_DIR, server.PDF_PATH = self.draft, self.draft / "main.pdf"
        (self.draft / "main.tex").write_text(r"""\documentclass[twocolumn]{article}
\begin{document}
\input{sample}
\input{other}
\end{document}
""")
        self.sample = self.draft / "sample.tex"
        self.sample.write_text(r"""Alpha first example.

\vspace{250pt}

Bravo second example.

\newpage

Charlie third example.

\vspace{250pt}

Delta final example.

""")
        self.other = self.draft / "other.tex"
        self.other.write_text("An efficient flow -- Example at 12.4\\%.\n\n")
        self.change = self.sample.read_text().replace("first", "blue")
        self.point = dict(page=1, x=80, y=135, quote="Alpha first example.")
        self.route = "/api/pdf/locate"

    def test_text_match_and_readonly(self):
        self.call(self.route, self.point, 403, Origin="null")
        self.call(self.route, dict(self.point, x=-1), 400)
        self.call(self.route, dict(self.point, y="NaN"), 400)
        for _ in range(2):
            self.call("/api/en/snapshot", {})
        for mode in ("clean", "redline"):
            data = dict(self.point, mode=mode, ver="en-v1", target="en-v1")
            self.assertEqual(self.call(self.route, data)["reason"], "readonly")
            hit = self.call(self.route, dict(data, ver="en-v2", target="en-v2",
                                             quote="An eﬃcient ﬂow — Example at 12.4%."))
            self.assertEqual((hit["file"], hit["method"]), ("other.tex", "text_match"))
            self.assertEqual(hit["raw_text"], self.other.read_text().strip())
        with patch.object(server, "PAPER_DIR", None):
            self.assertEqual(self.call(self.route, self.point)["reason"], "no_source")
        self.assertEqual(self.call(self.route, dict(self.point, quote=""))["reason"], "not_found")
        self.other.write_text("Alpha first example.\n\nAnother entry.")
        self.assertEqual(self.call(self.route, self.point)["reason"], "not_found")
        self.other.write_text("Orange Alpha first example.")
        hit = self.call(self.route, dict(self.point, context="Orange Alpha first example."))
        self.assertEqual(hit["file"], "other.tex")

    def test_nested_input_and_snapshot_changed_while_open(self):
        self.sample.write_text("\\input{nested/example}\n")
        nested = self.draft / "nested/example.tex"
        nested.parent.mkdir()
        nested.write_text("Nested example at 12.4\\%.\n")
        self.call("/api/en/snapshot", {})
        hit = self.call(self.route, dict(self.point, ver="en-v1", quote="Nested example"))
        self.assertEqual(hit["file"], "nested/example.tex")
        data = dict(mode="block", section=hit["section"], expected_etag=hit["etag"],
                    raw_start=hit["raw_start"], raw_end=hit["raw_end"], pdf_version="en-v1",
                    expected_block_text=hit["raw_text"], content="Updated example.")
        self.call("/api/en/snapshot", {})
        stale = self.call("/api/en/edit", data, 412)
        self.assertEqual(stale["content"], nested.read_text())
        self.call("/api/en/edit", dict(data, pdf_version="en-v2"))
        self.assertEqual(nested.read_text(), "Updated example.\n")
        self.assertEqual(nested.read_bytes(), (self.ws/"en_versions/en-v2/nested/example.tex").read_bytes())
        self.assertNotEqual(nested.read_bytes(), (self.ws/"en_versions/en-v1/nested/example.tex").read_bytes())

    def test_section_hint_and_macro_fallback(self):
        for path, title in ((self.sample, "First"), (self.other, "Last")):
            path.write_text("\\section{" + title + "}\n\nIdentical example.\n")
        data = dict(self.point, quote="Identical example.")
        self.assertEqual(self.call(self.route, data)["reason"], "not_found")
        with patch.object(latex, "reverse_sync", return_value=("main.tex", 1)):
            hit = self.call(self.route, dict(data, section="2 Last"))
            self.assertEqual((hit["file"], hit["method"]), ("other.tex", "text_match"))

    def test_unsupported_switch_retry(self):
        rejected = subprocess.CalledProcessError(1, "pdflatex", stderr="unknown option -synctex=1")
        commands = []

        def wrapper(args, directory):
            commands.append(tuple(args))
            if "-synctex=1" in args:
                raise rejected
            if "-draftmode" not in args:
                (directory / "main.pdf").write_bytes(b"%PDF-Example")
            return "done"

        with patch.object(latex, "_run", side_effect=wrapper):
            self.assertEqual(latex.compile_pdf(self.draft, "main.tex")[1], "done")
        self.assertEqual(len(commands), 3)
        for i, command in enumerate(commands):
            self.assertEqual("-draftmode" in command, i == 0)
            self.assertEqual("-synctex=1" in command, i == 1)
            self.assertIn("-no-shell-escape", command)
            self.assertIn("-interaction=nonstopmode", command)
            self.assertIn("-halt-on-error", command)
        broken = subprocess.CalledProcessError(1, "pdflatex", stderr="Undefined control sequence")
        with patch.object(latex, "_run", side_effect=broken) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                latex.compile_pdf(self.draft, "main.tex")
            run.assert_called_once()

    def test_conflict_and_inactive(self):
        self.create({"sample.tex": self.change})
        data = dict(self.point, mode="preview", quote="Alpha blue example.")
        route = self.key + "/locate"
        self.call(route, data, 403, **{"Sec-Fetch-Site": "cross-site"})
        self.call(route, dict(data, file="../sample.pdf"), 400)
        self.sample.write_text("Changed elsewhere.")
        self.assertEqual(self.call(route, data)["reason"], "conflict")
        self.assertEqual(self.call(route, dict(data, quote="Changed elsewhere."))["reason"], "conflict")
        self.call(self.key + "/close", {})
        self.assertEqual(self.call(route, data)["reason"], "readonly")
        self.call(self.key + "/reopen", {})
        self.sample.write_text(self.change.replace("blue", "first"))
        self.call(self.key + "/merge", {"rebuild_pdf": False})
        self.assertEqual(self.call(route, data)["reason"], "readonly")

    def test_new_file_revision_checks_live_etag(self):
        self.create({"sample.tex": self.change})
        self.call(self.key + "/request-changes", {"note": "Example"})
        route = self.key + "/locate"
        def locate():
            return self.call(route, dict(self.point, mode="redline", quote="Example at 12.4%"))
        hit = locate()
        self.assertEqual(hit["method"], "text_match")
        src = self.call(self.key + "/source?file=other.tex")
        self.assertEqual(hit["etag"], src["etag"])
        data = dict(file=hit["file"], expected_rev=hit["rev"], expected_etag=hit["etag"],
                    mode="block", start=hit["start"], end=hit["end"], content="Example at 19\\%.")
        self.other.write_text(self.other.read_text().replace("An", "The"))
        self.call(self.key + "/edit", data, 412)
        before = {p.name: p.read_bytes() for p in self.draft.iterdir()}
        hit = locate()
        saved = self.call(self.key + "/edit", dict(data, expected_etag=hit["etag"], end=hit["end"]))
        self.assertEqual(saved["pr"]["current_rev"], 2)
        self.assertEqual((self.ws / "prs/pr-001/base/other.tex").read_bytes(), before["other.tex"])
        self.assertEqual((self.ws / "prs/pr-001/head/other.tex").read_text(), "Example at 19\\%.\n\n")
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.draft.iterdir()})

    def test_path_jail(self):
        root = self.ws / "removed"
        (self.draft / "linked.tex").symlink_to(self.sample)
        for name in ("../draft/sample.tex", "sample.bbl", "sample.sty", "sample.cls",
                     "linked.tex", "/outside/sample.tex", str(self.ws / "other.tex")):
            self.assertIsNone(latex._sync_input(name, root, self.draft), name)
        self.assertEqual(latex._sync_input(str(root / "sample.tex"), root, self.draft), "sample.tex")
        self.assertTrue(latex._is_output(Path("sample.synctex.gz")))
        companion = self.ws / "sample.synctex.gz"
        companion.write_bytes(b"Example")
        for value in (str(self.ws / "sample.tex"), "sample.bbl", "../sample.tex", "linked.tex"):
            fake = subprocess.CompletedProcess([], 0, stdout=f"Input:{value}\nLine:1\nColumn:-1\n")
            with patch.object(latex.shutil, "which", return_value="synctex"), \
                    patch.object(latex.subprocess, "run", return_value=fake):
                self.assertIsNone(latex.reverse_sync(self.ws / "sample.pdf", {}, self.draft, 1, 80, 135))
        self.create({"sample.tex": self.change})
        self.call(self.key + "/source?file=linked.tex", status=400)
        self.call(self.key + "/source?file=../other.tex", status=400)
        self.call(self.key + "/source?file=main.synctex.gz", status=400)

    @unittest.skipUnless(all(shutil.which(t) for t in ("pdflatex", "pdftotext", "synctex")), "TeX tools")
    def test_offline_reverse_sync(self):
        self.call("/api/pdf/rebuild", {})
        self.sample.write_text(self.sample.read_text().replace("Alpha", "Amber"))
        with patch.object(latex, "_run", wraps=latex._run) as run:
            self.call("/api/pdf/rebuild", {})
        run.assert_called_once()
        self.assertIn("-synctex=1", run.call_args.args[0])
        self.assertNotIn("-draftmode", run.call_args.args[0])
        self.assertFalse(list(self.draft.glob("*.synctex*")))
        self.create({"sample.tex": self.change.replace("Alpha", "Amber")})
        result = self.call(self.key + "/preview", dict(mode="preview"))
        filename = result["pdf_url"].split("=")[1]
        preview = self.ws / "prs/pr-001/preview" / filename
        self.assertNotIn("synctex_root", json.dumps(self.call(self.key)))
        self.assertNotIn("synctex_root", result)
        for route, pdf, meta, options in (
                (self.route, server.PDF_PATH, self.ws / "live_synctex/live.json", {}),
                (self.key+"/locate", preview, preview.with_suffix(".json"), dict(mode="preview", file=filename))):
            info = json.loads(meta.read_bytes())
            self.assertFalse(Path(info["synctex_root"]).exists())
            companion = meta.with_suffix(".synctex.gz")
            self.assertTrue(companion.is_file())
            # Measure actual PDF ink independently of SyncTeX and of the browser.
            xml = subprocess.check_output(["pdftotext", "-bbox", pdf, "-"])
            words = {n.text: n.attrib for n in ET.fromstring(xml).iter() if n.tag.endswith("}word")}
            for word, line in (("Amber", 1), ("Bravo", 5), ("Charlie", 9), ("Delta", 13)):
                pos = words[word]
                x, y = [(float(pos[c+"Min"]) + float(pos[c+"Max"]))/2 for c in "xy"]
                point = dict(options, page=1, x=x, y=y, quote=word)
                hit = self.call(route, point)
                self.assertEqual((hit["method"], hit["file"], hit["start_line"], hit["end_line"]),
                                 ("synctex", "sample.tex", line, line), hit)
                self.assertEqual(hit["content"][hit["start"]:hit["end"]], hit["expected_block_text"])
            with patch.object(latex.shutil, "which", return_value=None):
                self.assertEqual(self.call(route, point)["method"], "text_match")
            companion.unlink()
            self.assertEqual(self.call(route, point)["method"], "text_match")

    @unittest.skipUnless(shutil.which("pdflatex") and shutil.which("synctex"), "TeX tools")
    def test_external_and_stale(self):
        subprocess.run(["pdflatex", "-no-shell-escape", "-synctex=1", "-halt-on-error", "main.tex"],
                       cwd=self.draft, check=True, capture_output=True)
        self.assertEqual(self.call(self.route, self.point)["method"], "synctex")
        self.call("/api/pdf/rebuild", {})
        self.sample.write_text("\n" + self.sample.read_text())
        hit = self.call(self.route, self.point)
        self.assertEqual((hit["method"], hit["start_line"]), ("text_match", 2))
