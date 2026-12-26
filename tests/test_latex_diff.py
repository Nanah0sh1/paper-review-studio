"""Run with python3 -m unittest discover -s tests. Real builds skip without TeX."""
import json
import shutil
import subprocess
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

        def compile_stub(directory, main_tex, **kwargs):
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

        def compile_stub(directory, *args, **kwargs):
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


class CompilerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache = self.root / "cache"
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.calls = []

    def engine(self, args, directory):
        self.calls.append(args)
        (directory / "main.aux").write_bytes(b"\\relax\n")
        if "-draftmode" not in args:
            (directory / "main.pdf").write_bytes(b"%PDF-test")
        return "done"

    def compile(self, engine=None, **kwargs):
        with patch.object(latex, "_run", side_effect=engine or self.engine):
            return latex.compile_pdf(self.stage, "main.tex", synctex=False, warm_cache=self.cache, **kwargs)

    def test_draft_switch_retry_and_real_error(self):
        def unsupported(args, directory):
            if "-draftmode" in args:
                self.calls.append(args)
                raise subprocess.CalledProcessError(1, args, stderr="unrecognized option '-draftmode'")
            return self.engine(args, directory)

        self.compile(unsupported)
        self.assertEqual(["-draftmode" in c for c in self.calls], [True, False, False])
        self.assertFalse(any("-synctex=1" in c for c in self.calls))
        error = subprocess.CalledProcessError(1, "pdflatex", output="Undefined control sequence")
        with patch.object(latex, "_run", side_effect=error) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                latex.compile_pdf(self.stage, "main.tex", warm_cache=self.cache)
        self.assertEqual(["-draftmode" in c.args[0] for c in run.call_args_list], [False, True])
        self.assertFalse((self.cache / "meta.json").exists())

    def test_each_warning_in_log_prevents_fast_exit(self):
        self.compile()
        for warning in ("Rerun to get cross-references right", "Label(s) may have changed",
                        "Citation(s) may have changed", "Rerun to get outlines right",
                        "Rerun to get citations correct", "There were undefined references",
                        "There were undefined citations", "Reference 'item' undefined",
                        "Citation 'item' undefined", "Package example Warning: Please Rerun",
                        "No file main.aux.", "No file main.bbl.", "No file main.toc.", "No file main.out."):
            with self.subTest(warning=warning):
                self.calls.clear()

                def engine(args, directory):
                    (directory / "main.log").write_text("" if self.calls else warning)
                    return self.engine(args, directory)

                self.compile(engine)
                self.assertEqual(len(self.calls), 2)
                self.assertFalse(any("-draftmode" in c for c in self.calls))

    def test_extra_final_passes_are_bounded_and_unstable_result_is_not_cached(self):
        def engine(args, directory):
            self.engine(args, directory)
            (directory / "main.aux").write_text(str(len(self.calls)))
            return "Rerun to get outlines right"

        self.compile(engine)
        self.assertEqual(["-draftmode" in c for c in self.calls], [True, True, False, False, False])
        self.assertFalse(self.cache.exists())

    def test_cold_last_pass_aux_change_and_stable_recovery(self):
        def engine(args, directory):
            log = self.engine(args, directory)
            if "-draftmode" not in args:
                (directory / "main.aux").write_text("\\newlabel{example}{{1}{2}}\n")
            return log

        self.compile(engine)
        self.assertEqual(["-draftmode" in c for c in self.calls], [True, False, False])
        self.assertIn("{2}", (self.cache / "main.aux").read_text())

    def test_failed_cache_publication_preserves_whole_previous_generation(self):
        self.compile()
        original = {p.name: p.read_bytes() for p in self.cache.iterdir()}
        rename = Path.rename

        def fail_new(path, dest):
            if dest == self.cache and path.name == "new":
                raise OSError("Interrupted publication")
            return rename(path, dest)

        with patch.object(Path, "rename", fail_new), self.assertRaises(OSError):
            latex._save_warm(self.cache, {Path("main.aux"): b"new"}, {"job": "other"})
        self.assertEqual({p.name: p.read_bytes() for p in self.cache.iterdir()}, original)
        self.assertFalse(list(self.root.glob(".warm_*")))

    def test_later_warm_failure_discards_all_outputs_before_cold_retry(self):
        self.compile()
        (self.stage / "figure.pdf").write_bytes(b"figure")
        self.calls.clear()

        def engine(args, directory):
            if not self.calls:
                (directory / "main.custom").write_bytes(b"partial")
                self.engine(args, directory)
                return "Rerun to get outlines right"
            if len(self.calls) == 1:
                self.calls.append(args)
                raise subprocess.CalledProcessError(1, args)
            if len(self.calls) == 2:
                self.assertEqual(list(directory.iterdir()), [directory / "figure.pdf"])
                self.assertFalse((self.cache / "meta.json").exists())
            return self.engine(args, directory)

        self.compile(engine)
        self.assertEqual(["-draftmode" in c for c in self.calls], [False, False, True, False])

    def test_cache_links_metadata_and_invalid_output(self):
        self.compile()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "foreign.aux").write_text("external")
        (self.cache / "nested").symlink_to(outside)
        (self.cache / "leak.aux").symlink_to(outside / "foreign.aux")
        (self.cache / "other.tex").write_text("ignored")
        self.compile()
        self.assertEqual({p.name for p in self.stage.iterdir()}, {"main.aux", "main.pdf"})
        (self.cache / "part").mkdir()
        (self.cache / "part/item.aux").write_text("cached")
        (self.stage / "part").symlink_to(outside)
        self.compile()
        self.assertFalse((outside / "item.aux").exists())
        meta = self.cache / "meta.json"
        for value in ("{", '{"main_tex":"other.tex","job":"main"}', '{"main_tex":"main.tex","job":"other"}'):
            meta.write_text(value)
            self.calls.clear()
            self.compile()
            self.assertIn("-draftmode", self.calls[0])

        def invalid(args, directory):
            self.engine(args, directory)
            (directory / "main.pdf").write_bytes(b"broken")
            return "done"

        with self.assertRaisesRegex(ValueError, "PDF"):
            self.compile(invalid)
        self.assertFalse(meta.exists())
        with patch.object(latex, "_run", side_effect=self.engine):
            latex.compile_pdf(self.stage, "main.tex", warm_cache=self.cache)
        self.assertFalse(meta.exists(), "Missing SyncTeX must not seed a warm build")


@unittest.skipUnless(all(shutil.which(tool) for tool in ("pdflatex", "bibtex", "pdftotext")), "TeX tools")
class IncrementalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve()
        self.cache = self.ws / "build_cache/live"
        self.paper = self.ws / "draft"
        self.paper.mkdir()
        self.main = self.paper / "main.tex"
        self.pdf = self.paper / "main.pdf"
        self.main.write_text(r"""\documentclass{article}
\usepackage{hyperref}
\begin{document}
\tableofcontents
\section{Start}
Details on page \pageref{detail}.
\include{parts/detail}
\bibliographystyle{plain}
\bibliography{references}
\end{document}
""")
        self.section = self.paper / "parts/detail.tex"
        self.section.parent.mkdir()
        self.section.write_text("\\section{Details}\\label{detail}\nBlue text. See \\cite{first}.\n")
        self.refs = self.paper / "references.bib"
        self.refs.write_text("@misc{first,title={Oranges}}\n@misc{second,title={Apples}}\n")

    def build(self):
        with patch.object(latex, "_run", wraps=latex._run) as run:
            log = latex.rebuild_pdf(self.ws, self.paper, "main.tex", self.pdf)
        self.commands = [c.args[0] for c in run.call_args_list]
        self.stats = json.loads((self.cache / "meta.json").read_text())
        self.assertNotIn("undefined", log.lower())
        self.assertTrue(self.pdf.read_bytes().startswith(b"%PDF-"))
        self.assertTrue(latex._valid_synctex(self.ws / "live_synctex/live.synctex.gz"))
        return subprocess.check_output(["pdftotext", self.pdf, "-"], text=True)

    def test_prose_citations_bibliography_and_missing_bbl(self):
        initial = self.build()
        self.assertIn("Oranges", initial)
        self.assertNotIn("Apples", initial)
        self.assertEqual([c[0] for c in self.commands], ["pdflatex", "bibtex", "pdflatex", "pdflatex"])
        for i in (0, 2):
            self.assertIn("-draftmode", self.commands[i])
            self.assertNotIn("-synctex=1", self.commands[i])
        self.assertNotIn("-draftmode", self.commands[-1])
        self.assertIn("-synctex=1", self.commands[-1])
        for name in ("main.aux", "main.bbl", "main.out", "main.toc", "parts/detail.aux"):
            self.assertTrue((self.cache / name).is_file(), name)
        self.section.write_text(self.section.read_text().replace("Blue", "Green"))
        self.assertIn("Green text", self.build())
        self.assertEqual(len(self.commands), 1)
        self.assertIn("-synctex=1", self.commands[0])
        self.assertTrue(self.stats["warm_hit"])
        self.assertFalse(self.stats["bibtex_ran"])

        def check_bib(expected):
            self.assertIn(expected, self.build())
            self.assertTrue(self.stats["warm_hit"])
            self.assertTrue(self.stats["bibtex_ran"])
            self.assertEqual(self.commands[1], ["bibtex", "main"])
            self.assertIn("-draftmode", self.commands[2])
            self.assertIn("-synctex=1", self.commands[-1])

        self.section.write_text(self.section.read_text() + "Also \\cite{second}.\n")
        check_bib("Apples")
        previous = self.stats["bib_hash"]
        self.refs.write_text(self.refs.read_text().replace("Apples", "Grapes"))
        check_bib("Grapes")
        self.assertNotEqual(previous, self.stats["bib_hash"])
        (self.cache / "main.bbl").unlink()
        check_bib("Grapes")
        bbl = self.cache / "main.bbl"
        bbl.write_text(bbl.read_text().replace("Grapes", "Pears"))
        check_bib("Grapes")
        latex.snapshot_en_version(self.ws, self.paper)
        for root in (self.paper, self.ws / "en_versions"):
            self.assertFalse([p for p in root.rglob("*") if latex._is_output(p.relative_to(root))])

    def test_shifted_page_and_label_match_cold_text(self):
        source = r"""\documentclass{article}
\begin{document}
See section \ref{target} on page \pageref{target}.
\section{Target}\label{target}
Example.
\end{document}
"""
        self.main.write_text(source)
        self.assertIn("section 1 on page 1", self.build())
        self.main.write_text(source.replace(r"\section{Target}", r"\section{Extra}\newpage\section{Target}"))
        warm = self.build()
        self.assertIn("section 2 on page 2", warm)
        self.assertTrue(self.stats["warm_hit"])
        self.assertFalse(self.stats["bibtex_ran"])
        self.assertGreaterEqual(len(self.commands), 2)
        self.assertTrue(all("-synctex=1" in c for c in self.commands))
        self.cache.rename(self.ws / "previous")
        self.assertEqual(self.build(), warm)

    def test_corrupt_nested_aux_retries_without_seeds(self):
        initial = self.build()
        (self.cache / "parts/detail.aux").write_text("\\undefinedcachedcommand\n")
        self.assertEqual(self.build(), initial)
        self.assertFalse(self.stats["warm_hit"])
        self.assertIn("-synctex=1", self.commands[0])
        self.assertIn("-draftmode", self.commands[1])
        self.assertNotIn("undefinedcachedcommand", (self.cache / "parts/detail.aux").read_text())
        self.assertEqual(self.build(), initial)
        self.assertEqual(len(self.commands), 1)
