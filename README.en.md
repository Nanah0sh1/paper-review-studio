# Paper Review Studio

[简体中文](./README.md) | **English** [![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Paper Review Studio is a local workspace for reviewing academic papers with AI agents. Compare Markdown and LaTeX drafts word by word, annotate PDFs and review proposed edits before they reach the manuscript.

Use it as an agent skill or run the four views (**Markdown · LaTeX · PDF · PRs**) in a desktop or mobile browser. KaTeX and PDF.js work offline. The interface supports English and Simplified Chinese.

## Recommended Workflow

Keep **Agent Chat** and **Paper Review Studio** side by side: iterate on arguments and wording in chat, and inspect the actual diff, context and PDF layout in the browser.

**PRs are opt-in.** Agents create or update a PR only when you explicitly ask, and merging always requires your confirmation.

### Polish a paper in one PR

```mermaid
flowchart TD
  A["Discuss edits in agent chat"] -->|"Request a PR"| B["Review diff in Studio"]
  B -->|"Refine wording or leave notes"| C["Iterate in chat or edit in place"]
  C -->|"Update the same PR"| B
  B -->|"Text settled"| D["Check Redline and Preview PDFs"]
  D -->|"Approve"| E["Merge once"]
```

1. **[Open one PR](#review-an-agent-proposal).** Ask your agent to submit agreed edits as a Studio PR without touching `paper/`. Keep the returned link open (e.g., `/prs/pr-001`) across revisions instead of creating a new snapshot for every small pass.
2. **Read changes in context.** In **Files Changed**, press `[` and `]` to step through the word-level diff, or switch to **Source** for line numbers, citations and equations.
3. **Refine in chat or directly in the PR.**
   - Discuss larger rewrites in chat and ask the agent to update the same PR, then refresh the tab (your reading position stays put).
   - For small wording fixes, double-click any paragraph **inside the PR** to edit in place—LaTeX opens in **Visual** mode by default so ordinary text like `15%` escapes automatically while citations, references and math stay locked as chips.
   - For batched feedback, leave inline notes, click **Request Changes → Copy feedback**, and paste it back into chat.
4. **Verify layout and merge once.** For LaTeX projects, build **Redline PDF** and **Preview PDF** in the PR sandbox to check page limits, overflow and unresolved references. Confirm the selected files and click **Merge** (three-way merge preserves non-overlapping live edits, and compile failures roll back automatically).

### Edit a live draft directly

For an early draft, save a snapshot and ask the agent to edit the live files. Compare the snapshot with `live` in Markdown (`/`) or LaTeX (`/en`). Check the rebuilt PDF at `/pdf` and bring open notes back to chat. **Saving on `/` or `/en` updates both the live file and the latest snapshot.** Take a fresh snapshot before a web edit if you want to preserve the previous one.

## What's new in v2

- **Markdown · `/`** — Compare arbitrary versions from a sticky toolbar. Step through changes with `[` and `]`, search with `⌘K`, `Ctrl+K` or `/`, and keep your place across side-by-side, inline and clean reading modes. Wide tables scroll horizontally, pin the first column and can stack at full width.
- **LaTeX · `/en`** — Review sections in manuscript order, switch between formatted text and Raw LaTeX, inspect formulas with offline KaTeX and save snapshots. The viewer recognizes simple zero-argument preamble macros.
- **PDF · `/pdf`** — Compare clean and `latexdiff` redline PDFs. Offline PDF.js renders HiDPI pages with selectable text. Highlight text across two columns, Shift-drag a region, Shift-click a pin or attach a page note. Margin cards follow the selected version. The drawer keeps notes from all versions.
- **PRs · `/prs`** — [Review explicitly requested proposals](#review-an-agent-proposal), return inline feedback and merge selected files.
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
│   ├── review_server.py          # Local Markdown, LaTeX, PDF and PR review server
│   ├── ui_i18n.py                # English and Simplified Chinese interface messages
│   ├── submit_pr.py              # Submit or revise a local proposal on request
│   ├── pr_engine.py              # Proposal storage, review, preview builds and merges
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
git clone https://github.com/Nanah0sh1/paper-review-studio.git ~/.agents/skills/paper-review-studio

# Or Antigravity global config directory
git clone https://github.com/Nanah0sh1/paper-review-studio.git ~/.gemini/config/skills/paper-review-studio

# Or project-local
git clone https://github.com/Nanah0sh1/paper-review-studio.git .agents/skills/paper-review-studio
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

Set `"language": "auto"`, `"en"` or `"zh"` in `review_config.json`. Missing or invalid values follow the browser. Use **中 / EN** beside the theme button (under **⋯** on small screens) to switch in place. The browser remembers this choice across views and tabs, overriding the workspace default. A link with `?lang=en` or `?lang=zh` takes priority for that page only. Manuscripts, custom labels and notes keep their original text.

The default tabs are **Markdown | LaTeX | PDF | PRs**. To rename them and their browser titles, add `"tab_labels": {"markdown": "Draft", "latex": "Source", "pdf": "Proof", "prs": "Proposals"}` to `review_config.json` and refresh. The older `md` alias still works. Set `tab_labels.prs` to rename the PR tab. Omitted or blank labels keep their defaults.

For an existing workspace, supply the directory at launch. The server accepts `--host` (loopback only), `--port`, `--main-tex` (default `main.tex`) and `--pdf` (default `<paper-dir>/main.pdf`). Use `--pdf ./draft.pdf` alone to annotate an existing PDF. Markdown-only workspaces support proposals without PDF previews.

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

### Review an agent proposal

**Agents may submit or revise a PR only on explicit request.** Reviewing, drafting, compiling and taking snapshots do not authorize submission. Merging requires separate approval. The proposal stays in the local workspace. No Git commit, push or hosting account is involved.

Keep proposed files outside the live tree. From the skill directory, submit the complete new text for each changed file, using paths relative to the live source root. For example, to propose a change to `sections/intro.tex` and then revise the same proposal after feedback, run the following commands at the respective review stages.

```bash
python3 scripts/submit_pr.py --workspace ./review --paper-dir ./draft \
  --title "Clarify the introduction" --author "Editor" --session "review-1" \
  --summary-file ./candidate/summary.md --file sections/intro.tex=./candidate/intro.tex

python3 scripts/submit_pr.py --workspace ./review --paper-dir ./draft \
  --pr pr-001 --note "Limit the claim to survey respondents" --stdin-json < ./candidate/revision.json
```

For a one-sentence example file, `revision.json` could contain `{"files":{"sections/intro.tex":"Most respondents preferred the new format.\n"}}`. For each file already in the PR, edit its latest candidate text. Omitted files retain their proposals. A `null` value proposes deletion. The CLI also accepts `--patch` for a unified diff and `--dir` for a tree of text files. Use the same root for submission and the server. If `paper_dir` is configured, both use it by default. In a Markdown-only workspace the server uses `source_dir`, so pass that directory explicitly as `--paper-dir` to the CLI. Set `--base-url` for a nondefault server address.

Open `/prs` to filter or search by title, author or file. The navigation badge counts open proposals and those awaiting changes. Open `/prs/<id>`, for example `/prs/pr-001`, to compare the current draft with the proposed result. Use `[` and `]` to step through changes. On a phone, open ☰ to select files. Add a note on a rendered block or a numbered source line, then resolve or reopen it. **Request Changes** prepares Markdown in the interface language. Click **Copy feedback** to copy it. The Markdown feedback includes open notes and a revision command. Check local workspace paths before sharing it.

On an open PR or one awaiting changes, double-click a rendered paragraph or choose **Edit** to edit it in place. In **Source** mode, double-click a non-deleted line to open **Edit File** at that line. An ambiguous block opens the full candidate. **⌘/Ctrl+Enter** saves a revision under the original author with an optional note. **Esc** cancels. A stale save keeps your draft for comparison. Use **Resolve Conflict** to reconcile the three versions and remove the conflict markers. Saving a resolution updates that file’s PR base to the checked live version. Only **Merge** changes the live files. Restoring a file to its base withdraws its change. Close the PR to withdraw the last change.

For trusted LaTeX sources, **Redline PDF** runs `latexdiff` against the current draft. **Preview PDF** compiles the selected candidate and reports pages, change in page count, overfull boxes and unresolved references or citations. Both use disposable build directories and the bundled offline PDF.js viewer. The build directory isolates outputs but is not a security boundary for untrusted TeX.

Opening or refreshing either PDF tab on an active PR restores your reading position and builds only if the current sources, revision and selection have no valid cache. If a build fails, the revision stays saved. Check the log and retry manually. **Shift+⌘/Ctrl+Enter** saves and rebuilds the sandbox redline.

In either PDF tab, click **Download PDF** beside **PDF ↗** to save the displayed file. The filename includes the PR ID, revision and PDF type, for example `Example_pr-001_rev2_redline.pdf`.

**Merge** rechecks the revision and selected files. A three-way merge preserves non-overlapping live edits. Overlapping edits block the affected files, which start unchecked. Merging a subset ends the PR and lists skipped files. By default the merge synchronizes the latest existing snapshot. Choose a new labeled snapshot to preserve that version. With automatic PDF rebuild enabled, a compile failure rolls the merge back and shows the log. Merged and closed proposals retain historical diffs. A closed proposal can be reopened.

The loopback JSON API accepts `POST /api/prs` with a title and files map. Read `GET /api/prs/<id>` for the revision, diffs, comments and cached previews. The `feedback` endpoint accepts `"lang": "en"` (default) or `"lang": "zh"`. Post to `update`, `preview`, `merge`, `request-changes`, `feedback`, `close` or `reopen` below that path. Pass `expected_rev` to `update` or `merge` to reject stale revisions with HTTP 409. Use `selected_files` to limit the merge or preview. Merge conflicts also return HTTP 409. A failed rebuild returns HTTP 422 with `rolled_back` and `log`. Replace the `comments` array at `/api/prs/<id>/comments` using the returned `ETag` in `If-Match` or the `expected_etag` field. On HTTP 412 reconcile the latest notes before resaving your draft.

Read `GET /api/prs/<id>/source?file=<path>` for the candidate text, revision and SHA-256. Send `file`, `expected_rev`, `expected_etag`, `mode` and `content` to `POST /api/prs/<id>/edit`. Use `file` for complete text, `block` with the returned half-open Unicode character offsets `start` and `end`, or `resolve_conflict` with `expected_live_sha256`. Optional fields include `note` and `rebuild_preview` (`redline` or `preview`). Check `preview.ok` separately from the save result. On HTTP 409 or 412 compare the latest source before retrying.

For isolated end-to-end checks with Chrome, Node, TeX Live, `latexdiff` and `pdfinfo` installed, run `uv run --with playwright tests/i18n_browser.py`, `uv run --with playwright tests/pr_workflow_browser.py`, `uv run --with playwright tests/pr_edit_browser.py`, `uv run --with playwright tests/pdf_edit_browser.py` and `uv run --with playwright tests/pdf_highlights_browser.py`. Each test uses temporary files and shuts down its own server.

### Edit the live manuscript

Select text in `/pdf` or a PR’s Preview or Redline PDF and click **Highlight**, then use **Highlights N** to jump, remove marks or copy the remaining list. After a rebuild, the live PDF and full PR preview keep unchanged text highlighted across line and page breaks and clear edited or deleted passages automatically.

Double-click text in `/pdf` or an active PR’s **Preview PDF** or **Redline PDF**. On mobile, select text and tap **Edit**. Clean PDFs use SyncTeX when available. Redlines and PDFs without a current map use text matching. In the **Visual** editor, press **⌘/Ctrl+Enter** to save and rebuild at the same page, zoom and scroll position. Live edits sync the latest snapshot. Earlier snapshots are read-only. PR edits create a sandbox revision and can add a previously untouched section to the proposal.

On `/en` and active PRs, ordinary LaTeX paragraphs open in **Visual** by default. Type `15%` as written. The editor escapes special characters and keeps citations, references, math and macros in locked chips. Double-click a chip to select its LaTeX in **Source**. The editor remembers your mode. Complex blocks and whole files open as source.

Double-click paragraph text to edit in place, or tap **Edit**. In Side by Side, the base stays visible on the left. Drag to select text for annotation. For a whole file, use **Edit Chapter** on `/` or **Edit Section** on `/en`. The editor loads the current source from the configured `source_dir` or `paper_dir`. If a historical block no longer has a unique match, the editor opens the full live file for manual review. Saving updates that file in both the live draft and the latest snapshot, if one exists. Earlier snapshots stay read-only. Create a new snapshot before editing to preserve the current one.

Saving keeps the selected comparison unless the target is historical. In that case the old target becomes the base and the latest snapshot becomes the target. Without an explicit comparison, `/` and `/en` show the last two snapshots when sources match, or latest → `live` when external edits are pending.

Use **⌘/Ctrl+Enter** to save or **Esc** to cancel. On `/`, **Save Snapshot** copies all configured Markdown chapters to the next `vN` and updates the workspace labels. On `/en`, **Save & Rebuild PDF** (**Shift+⌘/Ctrl+Enter**) also updates the live and latest PDFs on success. A separate rebuild from `/pdf` updates the latest PDF only if the TeX and bibliography sources match. A failed build leaves the source saved, keeps the previous PDF and displays the compiler log in the open editor. A successful build links to both PDF views.

Each edit checks the SHA-256 ETag of the complete file. If another writer changes it, the editor keeps your draft and shows the disk version. Load that version, merge your draft and save again before leaving the page.

For client integrations, read `GET /api/md/source?chapter=<id>` or `GET /api/en/source?section=<id>`. Send the returned ETag in `If-Match` or `expected_etag` with JSON to `POST /api/md/edit` or `POST /api/en/edit`. Include the same `chapter` or `section`, replacement `content`, and `mode` (`file` or `block`). Block edits require `expected_block_text` and the returned half-open Unicode character offsets `raw_start` and `raw_end`. Markdown also accepts one-based inclusive `start_line` and `end_line`. Missing preconditions return HTTP 428. A stale revision or block returns HTTP 412 with current content and ETag. For LaTeX, set `rebuild: true` and check `saved` and `build.ok` separately. To capture a Markdown snapshot, post `{}` or a JSON object with a `label` to `/api/md/snapshot`.

Run the parser, cache and editing tests with `python3 -m unittest discover -s tests`. They require only the Python standard library.

---

## Credits & License

- Visual design tokens inspired by [ToneNote / Tone UI](https://github.com/realchendahuang/tonenote) (Radix Sand palette & restraint-first typography).
- Math rendering powered by bundled [KaTeX](https://katex.org/) (MIT License).
- PDF rendering uses [PDF.js 4.10.38](https://github.com/mozilla/pdf.js) ([Apache-2.0](./assets/pdfjs/LICENSE)). The bundled [CMaps](./assets/pdfjs/cmaps/LICENSE) and [standard fonts](./assets/pdfjs/standard_fonts/) include their own license notices.
- Paper Review Studio is released under the [MIT + No Capture License (MITNC-1.1)](./LICENSE) (`LicenseRef-MITNC-1.1`, source-available license, not OSI Open Source).
