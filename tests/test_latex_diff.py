"""Run with python3 -m unittest discover -s tests. No TeX installation required."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import latex_diff as latex


class RevisionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.workspace = Path(scratch.name).resolve()
        self.paper = self.workspace / "source"
        self.paper.mkdir()
        self.main = self.paper / "article.tex"

    def snapshot(self, **kwargs):
        return latex.snapshot_en_version(self.workspace, self.paper, main_tex=self.main.name, **kwargs)

    def compare(self, base="live"):
        return latex.build_en_section_diff(self.workspace, self.paper, base, "live", self.main.name)["sections"]

    def test_revision_order_titles_and_macro_changes(self):
        self.main.write_text(r"""
            \newcommand{\project}{First}
            \renewcommand{\project}{Second}
            \begin{document}
            % \input{ignored}
            \input{z.tex} % \include{ignored}
            \include{a}
            \end{document}
        """)
        (self.paper / "z.tex").write_text(r"\section{\textbf{About} \project} A \project{} paper.")
        (self.paper / "a.tex").write_text(r"\section*{Notes} Previous text.")
        first = self.snapshot()
        self.assertEqual(first["label"], "en-v1 · Initial LaTeX Snapshot")
        self.main.write_text(self.main.read_text().replace("Second", "Third"))
        sections = self.compare(first["id"])
        self.assertEqual([s["title"] for s in sections], ["§1 About Third", "Notes"])
        block = sections[0]["blocks"][-1]
        self.assertIn("Second", block["sbs"]["left"])
        self.assertIn("Third", block["clean"])
        self.assertIn(r"\project", block["raw"]["right"])

    def test_fallback_discovery(self):
        self.main.write_text(r"\begin{document}Body\end{document}")
        self.assertEqual(self.compare()[0]["file"], "article.tex")
        (self.paper / "02_more-notes.tex").write_text("Notes")
        (self.paper / "01_intro.tex").write_text(r"\begin{abstract}Summary\end{abstract}")
        self.assertEqual([s["title"] for s in self.compare()], ["Abstract", "More notes"])
        directory = self.paper / "sections"
        directory.mkdir()
        (directory / "part.tex").write_text(r"\section[Short]{Full title}")
        self.assertEqual([s["title"] for s in self.compare()], ["§1 Full title"])

    def test_custom_ids_and_removed_sections(self):
        self.main.write_text(r"\input{one}")
        (self.paper / "one.tex").write_text("Removed text")
        first = self.snapshot(prefix="draft-", label="Checkpoint")
        self.assertEqual((first["id"], first["label"]), ("draft-1", "Checkpoint"))
        self.main.write_text(r"\input{two}")
        (self.paper / "two.tex").write_text("Added text")
        sections = self.compare(first["id"])
        self.assertEqual([s["blocks"][0]["status"] for s in sections], ["insert", "delete"])
        with self.assertRaises(ValueError):
            self.snapshot(prefix="../")
        with self.assertRaises(ValueError):
            self.compare("../source")

    def test_external_change_during_rebuild_keeps_previous_pdf(self):
        self.main.write_text(r"\begin{document}Before\end{document}")
        previous = self.paper / "main.pdf"
        previous.write_bytes(b"%PDF-previous")

        def compile_stub(directory, main_tex):
            self.main.write_text(r"\begin{document}After\end{document}")
            pdf = directory / "article.pdf"
            pdf.write_bytes(b"%PDF-stale")
            return pdf, "done"

        with patch.object(latex, "compile_pdf", side_effect=compile_stub):
            with self.assertRaisesRegex(ValueError, "Sources changed"):
                latex.rebuild_pdf(self.workspace, self.paper, self.main.name, previous)
        self.assertEqual(previous.read_bytes(), b"%PDF-previous")

    def test_cache_tracks_assets_inside_workspace_and_retains_last_good_pdf(self):
        self.main.write_text(r"\documentclass{article}\begin{document}Body\end{document}")
        style = self.paper / "local.sty"
        style.write_text("first")
        self.snapshot()

        def build():
            return latex.build_redline_pdf(self.workspace, self.paper, "en-v1", "live", main_tex=self.main.name)

        def compile_stub(directory, *args):
            (directory / "redline.pdf").write_bytes(b"%PDF-test")
            return 1

        with patch.object(latex, "_compile", side_effect=compile_stub):
            initial = build()
            self.assertTrue(initial["ok"])
            self.assertTrue(build()["cached"])
        style.write_text("revised")
        with patch.object(latex, "_compile", side_effect=FileNotFoundError("Missing compiler")):
            self.assertFalse(build()["ok"])
        self.assertEqual(Path(initial["pdf_path"]).read_bytes(), b"%PDF-test")
