---
name: paper-review-studio
description: >-
  Review an academic manuscript by chapter with parallel reviewers, compare
  Markdown and LaTeX versions, annotate PDFs, build redline PDFs, audit claims
  and venue style, or export a standalone PDF. Use for iterative paper editing,
  author feedback and visual review of local manuscripts.
---

# Paper Review Studio

The studio combines chapter-based review with four local views for Markdown, LaTeX, PDF and PRs.

## Prerequisites & Bundled Tools

Run the scripts relative to this skill directory with Python 3.9+ on macOS or Linux. The server uses the standard library, bundled offline KaTeX (MIT) and PDF.js 4.10.38 (Apache-2.0). Standalone Markdown PDF export requires Chrome or Chromium.

- [scripts/init_workspace.py](./scripts/init_workspace.py) — scans manuscript chapters, creates `review_config.json`, snapshots `v1`, and partitions chapters into parallel reviewer groups (`part1`..`part4`).
- [scripts/review_server.py](./scripts/review_server.py) — serves Markdown (`/`), LaTeX (`/en`), PDF (`/pdf`) and proposals (`/prs`). Reads updated version labels on refresh.
- [scripts/latex_diff.py](./scripts/latex_diff.py) — discovers sections from LaTeX inputs, reads simple macros and manages snapshots, source comparisons and redline PDFs.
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

### Optional LaTeX and PDF review

- Set `"language": "auto"`, `"en"` or `"zh"` in `review_config.json`. Missing or invalid values follow the browser. Use **中 / EN** beside the theme button (under **⋯** on small screens) to switch in place. The browser remembers this choice across views and tabs, overriding the workspace default. A link with `?lang=en` or `?lang=zh` takes priority for that page only. Manuscripts, custom labels and notes keep their original text.

- The tabs default to **Markdown | LaTeX | PDF | PRs**. Set `"tab_labels": {"markdown": "Draft", "latex": "Source", "pdf": "Proof", "prs": "Proposals"}` in `review_config.json` to customize the tabs and browser titles. The older `md` alias still works. Set `tab_labels.prs` to rename the PR tab. Omitted or blank entries use the defaults.
- Add `--paper-dir <tex-dir>` and optionally `--page-limit <pages>` at initialization. The initializer saves these settings in `review_config.json`. For existing workspaces, pass `--paper-dir` at launch or set `paper_dir` in the config. Set `venue` and `page_limit` for a venue-specific PDF hint.
- With no LaTeX directory or PDF, use Markdown at `/`. For a standalone PDF, start the server with `--pdf <file>`. The default PDF is `<paper-dir>/main.pdf`. Pass the same `--main-tex <name>` to the server and LaTeX CLI if the entry file differs from `main.tex`.
- At `/en`, check section order, rendered formulas and the Raw LaTeX toggle. Compare two snapshots or a snapshot against `live`. Use `/pdf` to inspect the actual layout, switch between clean and redline PDFs and annotate text, Shift-dragged boxes, Shift-click pins or whole pages.
- Only build trusted projects. A locked rebuild uses TeX Live (`pdflatex` and BibTeX when needed) and replaces the live PDF after success. Redline builds also need `latexdiff`. Existing PDFs, snapshots and text comparisons work without these tools.
- Rebuild before snapshotting when the PDF should match new sources. Styles, classes and images remain shared with the live project. Defaults are `en-v1`, `en-v2` and so on. Customize with `--prefix` or the `snapshot_prefix` config field.

With `paper_dir` configured, run these commands from the skill directory. The second snapshot follows an edit and rebuild.

```bash
python3 scripts/latex_diff.py snapshot --workspace <workspace>
python3 scripts/latex_diff.py snapshot --workspace <workspace> --label "Revised draft"
python3 scripts/latex_diff.py list --workspace <workspace>
python3 scripts/latex_diff.py section-diff --workspace <workspace> --base en-v1 --target en-v2
python3 scripts/latex_diff.py redline --workspace <workspace> --base en-v1 --target live
```

### Optional agent PR review

**Create or update a PR only on explicit request.** A critique, a wording question, approval of a sentence or “leave the files alone” does not authorize submission. Never merge without separate permission. During PR review, keep the live manuscript and its snapshots untouched. The live editing and snapshot steps below apply only to a direct editing workflow.

Follow the [recommended workflow](./README.md#recommended-workflow) for sentence-level review.

1. **Discuss first.** Quote the disputed sentence and explain the specific problem. Check the cited passage or the numerator and denominator against the evidence. If you cannot verify them, say so. Offer the smallest useful rewrite alongside the original. Treat “why did you change this?” as a request for reasons. Once the author has chosen PR review, offer a specific action such as “Replace only this phrase in the introduction and update the same PR.” Show the replacement first. If chat supports buttons, make that an optional button and leave room for discussion.
2. **Coordinate the edit.** Keep parallel reviewers read-only. Assign one writer per shared file. Check related passages, tables and bibliography entries, but flag changes outside the agreed scope for the author.
3. **Revise the same PR when asked.** Read the latest candidate for each affected file via `GET /api/prs/<id>/source?file=<path>`. For a file newly entering the PR, start from the current live text. Match the quoted passage in context and preserve intervening edits. Submit only the affected files as complete texts. If another session may write concurrently, read all candidates at the same revision. Send that number as `expected_rev` to the HTTP `update` endpoint and reconcile stale text before retrying. The CLI does not check an expected revision.
4. **Report the actual result.** Return the same review link, the revision number from the response and the exact wording or location that changed. Keep the PR summary current when its scope changes. Ask the author to refresh that tab. Do not predict the next revision number or create a manuscript snapshot for each edit.

#### Submission and review controls

- Keep candidate texts outside the live manuscript. Run `python3 scripts/submit_pr.py --workspace <workspace> --paper-dir <live-root> --title "Clarify wording" --file chapter.md=<candidate-file>`. Use the server's `paper_dir`, or its `source_dir` for Markdown-only review. The CLI also accepts `--patch` or `--stdin-json` with a `files` map of complete texts and `null` deletions.
- On `/prs/<id>`, the author can quote a phrase directly in chat or use **Request Changes** and **Copy feedback** for multiple notes. For an authorized CLI update, use `scripts/submit_pr.py --pr <id>` with the same workspace and source root. Add a short `--note` describing this revision. Omitted files keep their current proposals.
- On an active PR, double-click paragraph text or tap **Edit** to edit in place. Double-click a non-deleted source line to open **Edit File** at that line. **Resolve Conflict** opens the three-way text. Remove the markers and save to rebase that file against the checked live version. Each save records a revision and optional note, preserves the submitting author and leaves live files untouched until **Merge**. On a stale save, compare the retained draft with the latest candidate.
- For trusted LaTeX projects, inspect changes in **Redline PDF** and check the clean **Preview PDF** against the page limit. Check overflow and unresolved references. Rebuild both sandbox PDFs for the final revision and file selection. **Shift+⌘/Ctrl+Enter** in a PR editor saves and rebuilds the sandbox redline.
- Merge preserves disjoint edits via a three-way merge and blocks overlapping edits. A selective merge finishes the proposal and lists skipped files. The default synchronizes the latest snapshot. Choose a new snapshot to keep the prior version intact. With automatic PDF rebuild enabled, compile failure rolls back the merge. Recheck conflicts after HTTP 409 and reconcile stale comments after HTTP 412.
- See the [CLI examples and HTTP contract](./README.md#review-an-agent-proposal) for revision payloads and verification.

### Manual editing during review

- On `/en` and active PRs, eligible LaTeX paragraphs default to **Visual**. Type ordinary text such as `15%` directly. Double-click a locked citation, reference, math or macro chip to select its source in **Source**. The editor remembers the mode and uses source for complex blocks and whole files.

- On `/` or `/en`, double-click paragraph text to edit in place or tap **Edit**. Drag to annotate. Use the chapter or section header for a full source file. **⌘/Ctrl+Enter** saves to the live draft and **Esc** cancels. When starting from a snapshot, check the comparison hint. If a block moved or changed and cannot be matched uniquely, locate it in the full live file.
- Saves on `/` and `/en` also update the edited file in the latest snapshot. Create a new snapshot before editing to preserve the current one. Earlier snapshots are read-only. On `/`, use **Save Snapshot** to capture the live Markdown chapters as the next version. On HTTP 412, keep the editor open and merge the draft with the latest disk text before saving again.
- On `/en`, **Shift+⌘/Ctrl+Enter** saves and compiles. If the build fails, the source is already saved and the previous PDF remains available. Correct the error in the open editor, rebuild, then check the clean PDF and redline links.

### Stage 1: Partitioned Parallel PC Review (Pass 1 — Structure & Venue Fit)

Read `review_config.json` to see the `part1`..`part4` chapter grouping (typically: Part 1 = Abstract/Intro/Background, Part 2 = Threat Model/System Design, Part 3 = Evaluation, Part 4 = Discussion/Related Work/Conclusion/Ethics).

1. Launch **one dedicated read-only reviewer agent per part in parallel** (prefer Paseo `create_agent` with a high-reasoning model, or `invoke_subagent`).
2. Keep each reviewer's conversation ID mapped to its part (`part1` → agent A, `part2` → agent B, etc.) so later annotation rounds **reuse the same persistent reviewer** with full chapter context.
3. Use **Prompt Template 1 (Section PC Critique)** from [references/review-prompts.md](./references/review-prompts.md). Instruct reviewers to benchmark against real accepted papers from the target venue, stay strictly read-only, and return concrete line-referenced edits.
4. Wait for reviewers to finish without polling. Group their findings by chapter and discuss disputed claims with the author. For critique alone, stop at recommendations. For an explicitly requested PR, follow [Optional agent PR review](#optional-agent-pr-review) throughout the remaining passes. If the author requests live edits, apply the agreed changes and snapshot `v2`.

```bash
python3 <skill-dir>/scripts/snapshot_version.py \
  --workspace <path/to/review_workspace> \
  --label "v2 · First Full PC Revision"
```

---

### Stage 2: Visual Diff & Author Margin Annotation Loop (Pass 2)

1. Invite the user to open/refresh `http://127.0.0.1:18765/` (defaults to the latest two versions, or latest → `live` for external edits).
2. Use the sticky version picker, `[` / `]` for changes and `⌘K` / `Ctrl+K` / `/` for search. Reading position follows mode changes. Scroll wide tables with the first column pinned or stack both versions. Select text or use a paragraph button to annotate. Resolve, reopen, filter or copy notes as Markdown.
3. When the user says they finished annotating (e.g. "看下我的批注" / "check my notes"):
   - Read the relevant workspace files. Markdown uses `user_annotations.json`, LaTeX uses `en_annotations.json`, and PDF uses `pdf_annotations.json`. Match notes to their comparison or PDF version. If an ETag conflict returns HTTP 412, reconcile the latest notes before retrying.
   - Group annotations by `part` / `chapter`.
   - Route each group back to its **existing section reviewer** using **Prompt Template 2 (Author Annotation Evaluation)** from [references/review-prompts.md](./references/review-prompts.md).
   - Separate items into:
     - **Unanimous accepts** (reviewer fully agrees with author) — ready to apply immediately.
     - **Compromises / Risk trade-offs** (reviewer flags a concrete PC objection) — present clearly to the user for a final call.
4. Check citation keys and metric definitions across chapters. For a PR, keep approved revisions in that proposal. For direct editing, apply approved changes to the live files and snapshot the next version while archiving handled annotations.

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

After applying each sweep, run an automated regex check across all chapters to verify **zero residual banned/drifted terms** and **zero missing BibTeX keys**, then snapshot a new version only in the live editing workflow.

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

- **Keep historical snapshots read-only.** Let the server synchronize live web edits to the latest snapshot. Capture external revisions as new versions.
- **Keep section reviewers strictly read-only** — only the coordinator edits live manuscript files, preventing merge conflicts and preserving cross-chapter consistency.
- **No-prior rule for second opinions** — when consulting an outside model, provide raw manuscript text and the design question without leaking prior conclusions.
- **Archive handled Markdown annotations** with `--archive-annotations`. LaTeX and PDF notes remain in their own files.
