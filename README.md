# Paper Review Studio

A reusable agent skill and local review studio for Markdown drafts, LaTeX revisions and annotated PDFs. Reviewers can work by chapter, compare saved versions and return margin notes to the author.

## What's new in v2

- **Markdown · `/`** — Compare arbitrary versions from a sticky toolbar. Step through changes with `[` and `]`, search with `⌘K`, `Ctrl+K` or `/`, and keep your place across side-by-side, inline and clean reading modes. Wide tables scroll horizontally, pin the first column and can stack at full width.
- **LaTeX · `/en`** — Review sections in manuscript order, switch between formatted text and Raw LaTeX, inspect formulas with offline KaTeX and save snapshots. The viewer recognizes simple zero-argument preamble macros.
- **PDF · `/pdf`** — Compare clean and `latexdiff` redline PDFs. Offline PDF.js renders HiDPI pages with selectable text. Highlight text across two columns, Shift-drag a region, Shift-click a pin or attach a page note. Margin cards follow the selected version. The drawer keeps notes from all versions.
- **Annotations** — Edit, resolve, reopen, filter and copy notes as Markdown. Each view uses its own workspace file (`user_annotations.json`, `en_annotations.json`, `pdf_annotations.json`). Atomic saves and ETags protect concurrent edits. A stale save gets HTTP 412 so you can review the latest notes before retrying.
- **Review workflow** — [SKILL.md](./SKILL.md) and the [review prompts](./references/review-prompts.md) cover parallel section review, annotation triage, claim strength, venue style and independent second opinions.

## Requirements

Python 3.9+ on macOS or Linux runs the loopback server and source comparisons with the standard library. KaTeX and PDF.js ship locally. Viewing an existing PDF works offline without TeX.

For trusted LaTeX projects, install TeX Live with `pdflatex`, the packages your paper uses and BibTeX if needed. Redlines additionally require `latexdiff`. Missing tools produce an error in the build view. A failed rebuild leaves the last good PDF intact. Poppler's `pdfinfo` is optional for page counts. Standalone Markdown PDF export uses Chrome or Chromium.

## Repository Layout

```text
paper-review-studio/
├── SKILL.md                      # Agent skill instructions (Antigravity / Claude Code / Codex / Paseo)
├── scripts/
│   ├── init_workspace.py         # Scan manuscript, generate review_config.json & v1 snapshot
│   ├── snapshot_version.py       # Snapshot live manuscript to vN & archive handled annotations
│   ├── review_server.py          # Local Markdown, LaTeX and PDF review server
│   ├── latex_diff.py             # LaTeX snapshots, section diffs and redline PDFs
│   └── export_pdf.py             # Standalone Tone UI A4 PDF exporter (Headless Chrome + KaTeX)
├── assets/
│   ├── pdfjs/                    # Offline PDF.js, worker, CMaps and standard fonts
│   └── katex/                    # Bundled offline KaTeX CSS, JS, and fonts
├── tests/                        # Standard-library LaTeX regression tests
└── references/
    └── review-prompts.md         # 5-pass PC reviewer & rebuttal prompt templates
```

---

## Install as an Agent Skill

Clone into your global or project skills directory:

```bash
# Global (Antigravity / Claude Code / Codex)
git clone https://github.com/Chengxin-Xu/paper-review-studio.git ~/.agents/skills/paper-review-studio

# Or Antigravity global config directory
git clone https://github.com/Chengxin-Xu/paper-review-studio.git ~/.gemini/config/skills/paper-review-studio

# Or project-local
git clone https://github.com/Chengxin-Xu/paper-review-studio.git .agents/skills/paper-review-studio
```

---

## Standalone CLI Quickstart

Run these commands from the skill directory. Leave the server in its own terminal while you edit and snapshot the manuscript.

```bash
# 1. Initialize a review workspace from a directory of chapter .md files
python3 scripts/init_workspace.py \
  --source ./paper \
  --workspace ./.review-studio \
  --title "MyPaper" \
  --venue "USENIX Security" \
  --v1-label "v1 · Initial Draft"

# 2. Launch the local visual diff & annotation server
python3 scripts/review_server.py --workspace ./.review-studio --port 18765
# Open http://127.0.0.1:18765/

# 3. After revising your manuscript, snapshot v2 (and optionally archive handled notes)
python3 scripts/snapshot_version.py \
  --workspace ./.review-studio \
  --label "v2 · First PC Revision" \
  --archive-annotations
# Refresh http://127.0.0.1:18765/ to view v1 → v2 side-by-side!

# 4. Export any version as a standalone Tone UI A4 PDF (requires Chrome/Chromium)
python3 scripts/export_pdf.py \
  --workspace ./.review-studio \
  --version v2 \
  --output ./paper/MyPaper_v2.pdf
```

---

### Add LaTeX or an existing PDF

For a new workspace, add `--paper-dir ./tex --page-limit 10` to `init_workspace.py`. Both flags are optional. You can also set `paper_dir`, `venue` and `page_limit` in `review_config.json`. Relative config paths resolve from the workspace. The PDF page-limit hint appears only when a limit is set.

The default tabs are **Markdown | LaTeX | PDF**. To rename them and their browser titles, add `"tab_labels": {"md": "Draft", "latex": "Source", "pdf": "Proof"}` to `review_config.json` and refresh. Omitted or blank labels keep their defaults.

For an existing workspace, supply the directory at launch. The server accepts `--host` (loopback only), `--port`, `--main-tex` (default `main.tex`) and `--pdf` (default `<paper-dir>/main.pdf`). Use `--pdf ./draft.pdf` alone to annotate an existing PDF. With no paper directory or PDF, only Markdown appears.

```bash
python3 scripts/review_server.py --workspace ./.review-studio --paper-dir ./tex
```

The LaTeX CLI prints JSON. In a second terminal, run the following from the skill directory. Omit `--paper-dir` if configured in the workspace.

```bash
python3 scripts/latex_diff.py snapshot --workspace ./.review-studio --paper-dir ./tex
# Edit the sources and rebuild the PDF before saving the next revision.
python3 scripts/latex_diff.py snapshot --workspace ./.review-studio --paper-dir ./tex --label "Revised draft"
python3 scripts/latex_diff.py list --workspace ./.review-studio --paper-dir ./tex
python3 scripts/latex_diff.py section-diff --workspace ./.review-studio --paper-dir ./tex --base en-v1 --target en-v2
python3 scripts/latex_diff.py redline --workspace ./.review-studio --paper-dir ./tex --base en-v1 --target live
```

Use the same `--main-tex` throughout for a different entry file. The parser follows uncommented `\input{...}` and `\include{...}` in order. Without these it tries sorted `sections/*.tex`, then other top-level TeX files, then the entry file's document body.

Snapshot IDs default to `en-v1`, `en-v2` and so on. Set `snapshot_prefix` in the config or pass `--prefix rev-` to `snapshot` for IDs like `rev-1`. Snapshots in `en_versions/` capture TeX sources, referenced bibliographies and the current PDF if present. For a custom PDF, pass `--pdf` to `snapshot` as well. Redlines in `en_diffs/` use the project's current classes, styles and graphics. Keep those resources available. Use `redline --force` to bypass the cache.

### Edit the live manuscript

Hover over a block and choose **编辑**, or use **编辑整章** on `/` and **编辑整节 .tex** on `/en`. The editor loads the current source from the configured `source_dir` or `paper_dir`. Saving from a historical comparison switches to that snapshot → `live`. If a historical block no longer has a unique match, the editor opens the full live file for manual review. Historical snapshots stay read-only.

Use **⌘/Ctrl+Enter** to save or **Esc** to cancel. On `/`, **保存快照** copies all configured Markdown chapters to the next `vN` and updates the workspace labels. On `/en`, **保存并重编 PDF** (**Shift+⌘/Ctrl+Enter**) also rebuilds the live PDF. A failed build leaves the source saved, keeps the previous PDF and displays the compiler log in the open editor. A successful build links to both PDF views.

Each edit checks the SHA-256 ETag of the complete file. If another writer changes it, the editor keeps your draft and shows the disk version. Load that version, merge your draft and save again before leaving the page.

For client integrations, read `GET /api/md/source?chapter=<id>` or `GET /api/en/source?section=<id>`. Send the returned ETag in `If-Match` or `expected_etag` with JSON to `POST /api/md/edit` or `POST /api/en/edit`. Include the same `chapter` or `section`, replacement `content`, and `mode` (`file` or `block`). Block edits require `expected_block_text` and the returned half-open Unicode character offsets `raw_start` and `raw_end`. Markdown also accepts one-based inclusive `start_line` and `end_line`. Missing preconditions return HTTP 428. A stale revision or block returns HTTP 412 with current content and ETag. For LaTeX, set `rebuild: true` and check `saved` and `build.ok` separately. To capture a Markdown snapshot, post `{}` or a JSON object with a `label` to `/api/md/snapshot`.

Run the parser, cache and editing tests with `python3 -m unittest discover -s tests`. They require only the Python standard library.

## Workflow Overview（中文简述）

1. **初始化与起服务**：用 `init_workspace.py` 扫描论文各章节生成 `v1` 快照，启动本地 Tone UI 审稿网页（支持任意版本并排 diff、Markdown 表格单元格级 diff、离线 KaTeX 公式、右侧 Google Docs 风格批注栏）。
2. **分节并行 PC 评审**：按 `review_config.json` 自动切分的 4 个 Part，并行派出 4 个只读评审代理，对标目标顶会录用论文给出结构、方法与实验意见；确认修改后打 `v2`。
3. **可视化批注与闭环裁决**：作者在网页直接划词批注，主控代理读取 `user_annotations.json` 并按章节回派给对应的原审稿代理评估风险与折中方案；拍板修改后归档旧批注并打 `v3`。
4. **全稿降调与术语精校**：对定型结构并行执行“去夸张修饰词”与“顶会地道术语/语病”两轮专项扫稿，分别打 `v4 / v5`。
5. **一键导出 PDF**：随时用 `export_pdf.py` 导出任意版本的 Tone UI 风格 A4 PDF 离线通读或发给合作者。

---

## Credits & License

- Visual design tokens inspired by [ToneNote / Tone UI](https://github.com/realchendahuang/tonenote) (Radix Sand palette & restraint-first typography).
- Math rendering powered by bundled [KaTeX](https://katex.org/) (MIT License).
- PDF rendering uses [PDF.js 4.10.38](https://github.com/mozilla/pdf.js) ([Apache-2.0](./assets/pdfjs/LICENSE)). The bundled [CMaps](./assets/pdfjs/cmaps/LICENSE) and [standard fonts](./assets/pdfjs/standard_fonts/) include their own license notices.
- Paper Review Studio is released under the [MIT License](./LICENSE).
