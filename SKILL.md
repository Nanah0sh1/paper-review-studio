---
name: paper-review-studio
description: >-
  Multi-agent, chapter-partitioned academic paper review, iterative visual diffing,
  live margin annotation, and standalone PDF export workflow for top-tier venues
  (USENIX Security, IEEE S&P, CCS, NDSS, NeurIPS, ICML, ICLR, OSDI, SOSP).
  Use when the user wants to polish a multi-chapter Markdown manuscript with parallel
  section reviewers, inspect version-to-version diffs in a local web UI with right-margin
  annotations, run anti-hyperbole or venue-idiom audits, or export a clean styled PDF.
---

# Paper Review Studio

A structured, multi-version academic manuscript refinement loop combining **parallel chapter-partitioned PC reviewers** with a **local Tone UI visual diff & right-margin annotation web app** and **standalone A4 PDF export**.

## Prerequisites & Bundled Tools

All helper scripts live relative to this skill directory (Python 3 standard library only; zero `pip` installs required for the web server; Chrome/Chromium required only for PDF export):

- [scripts/init_workspace.py](./scripts/init_workspace.py) — scans manuscript chapters, creates `review_config.json`, snapshots `v1`, and partitions chapters into parallel reviewer groups (`part1`..`part4`).
- [scripts/review_server.py](./scripts/review_server.py) — local HTTP server with Tone UI design system (Light/Dark + 4 accents), arbitrary `vA → vB` side-by-side / inline / clean diff, full Markdown table & cell-level diffing, bundled offline KaTeX math rendering (`assets/katex/`), and Google-Docs-style right-margin annotations persisted to `user_annotations.json`. Hot-reloads `review_config.json` on every page refresh.
- [scripts/snapshot_version.py](./scripts/snapshot_version.py) — snapshots live manuscript files into `versions/vN/`, updates version labels, and optionally archives handled annotations.
- [scripts/export_pdf.py](./scripts/export_pdf.py) — exports any version snapshot to a standalone Tone UI styled A4 PDF via Headless Chrome + bundled offline KaTeX.
- [references/review-prompts.md](./references/review-prompts.md) — ready-to-use prompt templates for all 5 review passes.

---

## End-to-End Workflow

### Stage 0: Initialize Workspace & Launch Visual Review Server

Choose a scratch/working directory (never pollute the manuscript git tree unless the user wants it tracked):

```bash
python3 <skill-dir>/scripts/init_workspace.py \
  --source <path/to/paper_dir> \
  --workspace <path/to/review_workspace> \
  --title "<Paper Short Title>" \
  --venue "<Target Venue, e.g. USENIX Security>" \
  --v1-label "v1 · Initial Draft" \
  --parts 4
```

Start the local review server detached in the background:

```bash
nohup python3 <skill-dir>/scripts/review_server.py \
  --workspace <path/to/review_workspace> \
  --port 18765 > <path/to/review_workspace>/server.log 2>&1 < /dev/null &
```

Verify health:

```bash
curl -sS -o /dev/null -w "HTTP %{http_code}\n" http://127.0.0.1:18765/
```

Tell the user the local URL (`http://127.0.0.1:18765/`). Keep this server running across the whole session — `review_server.py` reloads `review_config.json` dynamically on every page refresh, so new versions appear automatically without restarting.

---

### Stage 1: Partitioned Parallel PC Review (Pass 1 — Structure & Venue Fit)

Read `review_config.json` to see the `part1`..`part4` chapter grouping (typically: Part 1 = Abstract/Intro/Background, Part 2 = Threat Model/System Design, Part 3 = Evaluation, Part 4 = Discussion/Related Work/Conclusion/Ethics).

1. Launch **one dedicated read-only reviewer agent per part in parallel** (prefer Paseo `create_agent` with a high-reasoning model, or `invoke_subagent`).
2. Keep each reviewer's conversation ID mapped to its part (`part1` → agent A, `part2` → agent B, etc.) so later annotation rounds **reuse the same persistent reviewer** with full chapter context.
3. Use **Prompt Template 1 (Section PC Critique)** from [references/review-prompts.md](./references/review-prompts.md). Instruct reviewers to benchmark against real accepted papers from the target venue, stay strictly read-only, and return concrete line-referenced edits.
4. Wait reactively for all reviewers to complete (do not poll in a loop). Synthesize their findings cleanly by chapter, get user approval on major structural changes, apply edits to the live manuscript files, and snapshot `v2`:

```bash
python3 <skill-dir>/scripts/snapshot_version.py \
  --workspace <path/to/review_workspace> \
  --label "v2 · First Full PC Revision"
```

---

### Stage 2: Visual Diff & Author Margin Annotation Loop (Pass 2)

1. Invite the user to open/refresh `http://127.0.0.1:18765/` (defaults to the latest two versions, e.g. `v1 → v2`).
2. The user reviews the side-by-side diff, highlights text or clicks `+ 批注` on any paragraph/table, and saves annotations directly into `<workspace>/user_annotations.json`.
3. When the user says they finished annotating (e.g. "看下我的批注" / "check my notes"):
   - Read `<workspace>/user_annotations.json`.
   - Group annotations by `part` / `chapter`.
   - Route each group back to its **existing section reviewer** using **Prompt Template 2 (Author Annotation Evaluation)** from [references/review-prompts.md](./references/review-prompts.md).
   - Separate items into:
     - **Unanimous accepts** (reviewer fully agrees with author) — ready to apply immediately.
     - **Compromises / Risk trade-offs** (reviewer flags a concrete PC objection) — present clearly to the user for a final call.
4. Apply approved edits to the live manuscript files, run consistency checks (e.g. BibTeX citation verification, cross-section metric parity), and snapshot the next version while archiving handled annotations:

```bash
python3 <skill-dir>/scripts/snapshot_version.py \
  --workspace <path/to/review_workspace> \
  --label "v3 · Author Annotation Revisions" \
  --archive-annotations
```

Repeat Stage 2 as needed (`v3 → v4 → ...`).

---

### Stage 3: Specialized Parallel Polish Sweeps (Pass 3 & Pass 4)

Once structure and claims are locked, run two fast, targeted parallel sweeps across the same 4 section reviewers (read-only first, then batch-apply after user confirmation):

1. **Anti-Hyperbole & Objective Tone Audit** — use **Prompt Template 3** from [references/review-prompts.md](./references/review-prompts.md) to strip exaggerated modifiers, unsupported degree adverbs, dramatic verbs, and subjective self-praise while preserving rigorous technical qualifiers.
2. **Venue Idiom, Terminology & Grammar Audit** — use **Prompt Template 4** from [references/review-prompts.md](./references/review-prompts.md) to eliminate cross-discipline loanwords (e.g. medical RCT terms in systems security), translationese, verb-object mismatches, logical circularities, and terminology drift across chapters.

After applying each sweep, run an automated regex check across all chapters to verify **zero residual banned/drifted terms** and **zero missing BibTeX keys**, then snapshot a new version (`v5`, `v6`, ...).

---

### Stage 4 (Optional): Independent Second-Opinion Debate

For high-stakes structural decisions (e.g. RQ organization, narrative arc, moving a weak baseline to the appendix):

1. Spawn a fresh, independent reviewer on a **different model family** with **zero prior** (never reveal the other reviewer's verdict or your own preference) using **Prompt Template 5** in [references/review-prompts.md](./references/review-prompts.md).
2. If the user disagrees with a reviewer's recommendation, send the user's structured rebuttal back to the reviewer and ask it to concede or counter-argue strictly on PC-meeting grounds.

---

### Stage 5 (Optional): Export Standalone Styled PDF

When the user wants to read or share a clean standalone PDF of any version:

```bash
python3 <skill-dir>/scripts/export_pdf.py \
  --workspace <path/to/review_workspace> \
  --version v6 \
  --output <path/to/output.pdf>
```

**Always visually verify** the exported PDF before presenting it: render representative pages (cover/page 1, math-heavy page, widest table page, final page) with `pdftoppm -png -r 130` and inspect them to confirm zero table clipping, proper KaTeX rendering, and clean pagination.

---

## Core Discipline Rules

- **Never overwrite previous snapshots** unless the user explicitly asks to fold edits into the current version; new versions let the user compare any `vA → vB` pair in the UI.
- **Keep section reviewers strictly read-only** — only the coordinator edits live manuscript files, preventing merge conflicts and preserving cross-chapter consistency.
- **No-prior rule for second opinions** — when consulting an outside model, provide raw manuscript text and the design question without leaking prior conclusions.
- **Archive handled annotations** via `--archive-annotations` so old notes never linger on newer versions.
