# Paper Review Studio

A reusable agent skill and local visual studio for **multi-agent, chapter-partitioned academic paper polishing**, targeting top-tier venues (USENIX Security, IEEE S&P, CCS, NDSS, NeurIPS, ICML, ICLR, OSDI, SOSP).

Instead of dumping an entire manuscript into one overwhelmed context window or reviewing blind git diffs in a terminal, **Paper Review Studio** pairs **parallel section-dedicated PC reviewers** with a **local Tone UI multi-version visual diff & right-margin annotation web app** and **standalone A4 PDF export**.

---

## Highlights

- **Chapter-Partitioned Parallel PC Reviewers** — Automatically partitions chapters into balanced parts (`part1`..`part4`), assigns one persistent read-only reviewer per part, and routes author margin notes back to the exact reviewer that owns each chapter.
- **Multi-Pass Specialized Audits** — Built-in prompt library for:
  1. **Structure & Venue Fit** (benchmarking against real accepted papers)
  2. **Author Annotation Triage** (pragmatic PC risk trade-offs & compromises)
  3. **Anti-Hyperbole & Objective Tone** (stripping dramatic verbs and unsupported modifiers)
  4. **Venue Idiom, Terminology & Grammar** (catching cross-discipline loanwords, translationese, and syntax bugs)
  5. **Independent No-Prior Second Opinion & Rebuttal**
- **Tone UI Local Visual Diff & Annotation App** (`scripts/review_server.py`) — Pure Python stdlib server, zero `pip` dependencies:
  - Arbitrary version comparison (`v1 → v2`, `v4 → v5`, `v1 → v6`, etc.) with **Side-by-Side**, **Inline**, and **Clean** modes + "Only Changes" filter.
  - **Hot-reloads** `review_config.json` on refresh — snapshot a new `vN` and refresh without restarting the server.
  - **Full Markdown table & cell-level diffing** (no raw pipe text).
  - **100% Offline KaTeX** bundled in `assets/katex/` — crisp `$...$` and `$$...$$` math rendering with zero CDN dependency.
  - **Google-Docs-style Right-Margin Annotation Rail** — highlight any phrase or click `+ 批注` to attach categorized notes persisted live to `user_annotations.json` without distorting side-by-side rows.
  - Light / Dark mode + 4 accent presets + adaptive SVG favicon.
- **Standalone Tone UI A4 PDF Export** (`scripts/export_pdf.py`) — Exports any version snapshot to a clean, print-ready A4 PDF via Headless Chrome + bundled offline KaTeX, including automatic wide-table fitting and page numbering.

---

## Repository Layout

```text
paper-review-studio/
├── SKILL.md                      # Agent skill instructions (Antigravity / Claude Code / Codex / Paseo)
├── scripts/
│   ├── init_workspace.py         # Scan manuscript, generate review_config.json & v1 snapshot
│   ├── snapshot_version.py       # Snapshot live manuscript to vN & archive handled annotations
│   ├── review_server.py          # Tone UI multi-version visual diff + live margin annotation server
│   └── export_pdf.py             # Standalone Tone UI A4 PDF exporter (Headless Chrome + KaTeX)
├── assets/
│   └── katex/                    # Bundled offline KaTeX CSS, JS, and fonts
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

You can also run the visual diff studio and PDF exporter directly without an agent:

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
- Released under the [MIT License](./LICENSE).
