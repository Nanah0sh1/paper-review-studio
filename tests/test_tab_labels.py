"""Render all review pages against an isolated workspace without starting a server."""
import html
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import review_server as server


class TabLabelTests(unittest.TestCase):
    def test_labels_on_all_views(self):
        defaults = ("Markdown", "LaTeX", "PDF")
        cases = [
            ({}, defaults),
            ({"tab_labels": {"md": "  Draft  ", "latex": "  "}}, ("Draft", "LaTeX", "PDF")),
            ({"tab_labels": {"md": "", "latex": None, "pdf": ""}}, defaults),
            ({"tab_labels": {"md": "正文", "latex": 'A & "B"', "pdf": "</title><b>"}},
             ("正文", 'A & "B"', "</title><b>")),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            tex = workspace / "tex"
            tex.mkdir()
            (tex / "main.tex").write_text(r"\begin{document}Example\end{document}")
            with patch.multiple(server, WORKSPACE=str(workspace), PAPER_DIR=tex,
                                MAIN_TEX="main.tex", PDF_PATH=tex / "main.pdf"):
                for overrides, expected in cases:
                    cfg = dict(title="Example", venue="Workshop", page_limit=8, chapters=[], **overrides)
                    (workspace / "review_config.json").write_text(json.dumps(cfg))
                    pages = {
                        "/": server.render_html("v1", "v1", ["v1"]),
                        "/en": server.render_en_html({}),
                        "/pdf": server.render_pdf_html(),
                        "/prs": server.render_pr_html(),
                    }
                    labels = dict(zip(pages, map(html.escape, (*expected, "PRs"))))
                    for route, page in pages.items():
                        with self.subTest(route=route, config=overrides):
                            switches = re.findall(r'<nav class="tone-seg studio-switch"[^>]*>(.*?)</nav>', page)
                            self.assertTrue(switches)
                            for switch in switches:
                                links = re.findall(r'href="([^"]+)"[^>]*><span>([^<]*)</span>', switch)
                                self.assertEqual(links, list(labels.items()))
                                self.assertIn(f'href="{route}" data-active="true" aria-current="page"', switch)
                            title = re.search(r"<title>(.*?)</title>", page).group(1)
                            self.assertEqual(title.split(" · ")[:2], ["Example", labels[route]])
                            if route == "/pdf":
                                self.assertIn("Workshop body limit: 8 pages", page)
