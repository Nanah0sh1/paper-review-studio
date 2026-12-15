#!/usr/bin/env python3
"""Export any version snapshot as a standalone Tone UI styled A4 PDF via Headless Chrome + offline KaTeX."""
import argparse
import html
import os
import re
import shutil
import subprocess
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)
import review_server as rs  # reuse exact parser, formatter, and Tone UI emblem

KATEX_DIR = os.path.join(SKILL_ROOT, "assets", "katex")


def find_chrome(explicit=""):
    if explicit:
        return explicit
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise FileNotFoundError(
        "No Chrome/Chromium binary found. Pass --chrome /path/to/chrome."
    )


def render_list_item(raw_line):
    s = raw_line.strip()
    m_num = re.match(r"^(\d+\.)\s+(.*)$", s)
    if m_num:
        marker, body = m_num.group(1), m_num.group(2)
        return (
            f'<div class="md-li md-oli">'
            f'<span class="li-num">{html.escape(marker)}</span>'
            f'<div class="li-body">{rs.format_rich_html(html.escape(body))}</div>'
            f'</div>'
        )
    if s.startswith("- "):
        body = s[2:]
        return (
            f'<div class="md-li md-uli">'
            f'<span class="li-dot" aria-hidden="true"></span>'
            f'<div class="li-body">{rs.format_rich_html(html.escape(body))}</div>'
            f'</div>'
        )
    return f'<p class="md-p">{rs.format_rich_html(html.escape(s))}</p>'


def render_block_clean(b):
    t = b["type"]
    if t == "hr":
        return '<hr class="md-hr">'
    if t == "math":
        return f'<div class="md-math">{html.escape(b["text"])}</div>'
    if t == "table":
        tbl = b["table"]
        if tbl["ncols"] >= 8:
            extra = "md-table-xwide"
        elif tbl["ncols"] >= 6:
            extra = "md-table-wide"
        else:
            extra = ""
        return rs.render_clean_table(tbl, extra)
    if t == "h1":
        return f'<h1 class="md-h1">{rs.format_rich_html(html.escape(b["text"]))}</h1>'
    if t == "h2":
        return f'<h2 class="md-h2">{rs.format_rich_html(html.escape(b["text"]))}</h2>'
    if t == "h3":
        return f'<h3 class="md-h3">{rs.format_rich_html(html.escape(b["text"]))}</h3>'
    if t == "list":
        return render_list_item(b["text"])
    return f'<p class="md-p">{rs.format_rich_html(html.escape(b["text"]))}</p>'


def build_print_html(workspace, ver):
    cfg = rs.load_config(workspace)
    ver_dir = os.path.join(workspace, "versions", ver)
    if not os.path.isdir(ver_dir):
        raise FileNotFoundError(f"Version directory not found: {ver_dir}")

    doc_title = cfg.get("title", "Manuscript")
    venue = cfg.get("venue", "Draft")
    dir_label = cfg.get("source_dir_label", "")
    ver_label = cfg.get("version_labels", {}).get(ver, ver)
    chapters = cfg.get("chapters", [])

    sections = []
    toc_items = []
    total_chars = 0

    for ch in chapters:
        fid, title, fname = ch["id"], ch["title"], ch["file"]
        path = os.path.join(ver_dir, fname)
        if not os.path.exists(path):
            continue
        txt = open(path, encoding="utf-8").read()
        total_chars += len(re.sub(r"\s+", "", txt))
        blocks = rs.parse_markdown_blocks(txt)

        body_html = []
        for idx, b in enumerate(blocks):
            if idx == 0 and b["type"] == "h1":
                continue
            body_html.append(render_block_clean(b))

        first_h1 = (
            rs.format_rich_html(html.escape(blocks[0]["text"]))
            if (blocks and blocks[0]["type"] == "h1")
            else html.escape(title)
        )
        file_display = f"{dir_label}/{fname}" if dir_label else fname
        toc_items.append(f'<span class="toc-chip">{html.escape(title)}</span>')
        sections.append(f'''
        <section class="tone-card chap" id="{html.escape(fid)}">
          <header class="chap-hdr">
            <div class="chap-hdr-left">
              <h1 class="chap-title">{first_h1}</h1>
            </div>
            <span class="chap-file"><code>{html.escape(file_display)}</code></span>
          </header>
          <div class="chap-body">
            {"".join(body_html)}
          </div>
        </section>
        ''')

    katex_css = f"file://{os.path.join(KATEX_DIR, 'katex.min.css')}"
    katex_js = f"file://{os.path.join(KATEX_DIR, 'katex.min.js')}"
    auto_js = f"file://{os.path.join(KATEX_DIR, 'auto-render.min.js')}"
    footer_left = f"{doc_title} · {ver}".replace('"', '\\"')

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{html.escape(doc_title)} · {html.escape(ver_label)}</title>
<link rel="stylesheet" href="{katex_css}">
<script src="{katex_js}"></script>
<script src="{auto_js}"></script>
<style>
:root {{
  --tone-bg: #f7f7f5;
  --tone-bg-subtle: #f2f2ef;
  --tone-bg-surface: #ffffff;
  --tone-bg-card: #ffffff;
  --tone-ink: #1a1a17;
  --tone-ink-secondary: #383733;
  --tone-ink-muted: #504f4a;
  --tone-ink-faint: #63625d;
  --tone-accent: #1a1a17;
  --tone-border: #e6e6e1;
  --tone-border-subtle: rgba(26, 26, 23, 0.06);
  --tone-border-strong: #d2d1cb;
  --tone-font-sans: "InterVariable", "Inter", "MiSans VF", "MiSans", "HarmonyOS Sans SC", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", sans-serif;
  --tone-font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}

@page {{
  size: A4 portrait;
  margin: 13mm 12mm 15mm 12mm;
  background: #f7f7f5;
  @bottom-left {{
    content: "{footer_left}";
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
    font-size: 8.5pt;
    color: #63625d;
  }}
  @bottom-right {{
    content: counter(page) " / " counter(pages);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 8.5pt;
    color: #63625d;
  }}
}}

* {{
  box-sizing: border-box;
  -webkit-print-color-adjust: exact !important;
  print-color-adjust: exact !important;
}}

html, body {{
  margin: 0;
  padding: 0;
  background-color: var(--tone-bg);
  color: var(--tone-ink);
  font-family: var(--tone-font-sans);
  font-size: 13px;
  line-height: 1.66;
  -webkit-font-smoothing: antialiased;
}}

.doc-wrap {{ width: 100%; max-width: 100%; margin: 0 auto; }}

.masthead {{
  background-color: var(--tone-bg-surface);
  border: 1px solid var(--tone-border);
  border-radius: 14px;
  padding: 18px 22px 16px;
  margin-bottom: 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.mh-top {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; }}
.mh-brand {{ display: flex; align-items: center; gap: 11px; }}
.mh-title {{ font-size: 18px; font-weight: 600; color: var(--tone-ink); letter-spacing: -0.01em; line-height: 1.25; }}
.mh-sub {{ font-size: 12px; color: var(--tone-ink-muted); margin-top: 2px; }}
.mh-badge {{
  display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px;
  background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border-strong);
  font-family: var(--tone-font-mono); font-size: 11px; color: var(--tone-ink-secondary); white-space: nowrap;
}}
.mh-toc {{ display: flex; flex-wrap: wrap; gap: 6px; padding-top: 8px; border-top: 1px solid var(--tone-border); }}
.toc-chip {{
  font-size: 11px; color: var(--tone-ink-muted); background-color: var(--tone-bg-subtle);
  border: 1px solid var(--tone-border); border-radius: 6px; padding: 2px 7px;
}}

.tone-card.chap {{
  background-color: var(--tone-bg-card); border: 1px solid var(--tone-border);
  border-radius: 14px; padding: 18px 22px 20px; margin-bottom: 14px;
}}
.chap-hdr {{
  display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
  padding-bottom: 10px; margin-bottom: 12px; border-bottom: 1px solid var(--tone-border);
  break-after: avoid; page-break-after: avoid;
}}
.chap-title {{ margin: 0; font-size: 17px; font-weight: 600; color: var(--tone-ink); line-height: 1.3; }}
.chap-file {{ font-family: var(--tone-font-mono); font-size: 10.5px; color: var(--tone-ink-faint); white-space: nowrap; }}

.md-h1 {{ font-size: 16.5px; font-weight: 600; color: var(--tone-ink); margin: 14px 0 6px; line-height: 1.35; break-after: avoid; page-break-after: avoid; }}
.md-h2 {{ font-size: 15px; font-weight: 600; color: var(--tone-ink); margin: 15px 0 6px; padding-top: 4px; line-height: 1.4; break-after: avoid; page-break-after: avoid; }}
.md-h3 {{ font-size: 13px; font-weight: 600; color: var(--tone-ink); margin: 12px 0 5px; line-height: 1.45; break-after: avoid; page-break-after: avoid; }}
.md-p {{ margin: 0 0 8px; color: var(--tone-ink-secondary); text-align: left; word-break: break-word; orphans: 3; widows: 3; }}
.md-hr {{ border: 0; border-top: 1px solid var(--tone-border); margin: 12px 0; }}
.md-strong {{ font-weight: 600; color: var(--tone-ink); }}
em {{ font-style: italic; }}

.md-li {{ display: flex; align-items: flex-start; gap: 8px; margin: 0 0 6px 4px; color: var(--tone-ink-secondary); text-align: left; break-inside: avoid; }}
.li-dot {{ width: 5px; height: 5px; border-radius: 999px; background-color: var(--tone-ink-muted); margin-top: 9px; flex-shrink: 0; }}
.li-num {{ font-family: var(--tone-font-mono); font-size: 12px; font-weight: 600; color: var(--tone-ink); min-width: 18px; margin-top: 1px; flex-shrink: 0; }}
.li-body {{ flex: 1; min-width: 0; }}

.md-code {{
  font-family: var(--tone-font-mono); font-size: 11.5px; padding: 0.5px 5px;
  border-radius: 5px; background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border); color: var(--tone-ink);
}}
.md-cite {{
  font-family: var(--tone-font-mono); font-size: 10.5px; color: var(--tone-ink-muted);
  background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border);
  padding: 0 4px; margin: 0 1px; border-radius: 4px; overflow-wrap: anywhere;
}}

.md-math {{
  padding: 10px 14px; margin: 8px 0 10px; border-radius: 10px;
  background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border);
  text-align: center; break-inside: avoid; page-break-inside: avoid;
}}
.katex {{ font-size: 1.02em; color: var(--tone-ink); }}
.katex-display {{ margin: 0.15em 0; }}

.md-table-wrap {{
  width: 100%; margin: 6px 0 12px; border-radius: 10px;
  border: 1px solid var(--tone-border); background-color: var(--tone-bg-surface);
  overflow: hidden; break-inside: avoid; page-break-inside: avoid;
}}
table.md-table {{ width: 100%; border-collapse: collapse; font-size: 11.5px; line-height: 1.48; font-variant-numeric: tabular-nums lining-nums; }}
table.md-table th {{ padding: 7px 8px; font-weight: 600; color: var(--tone-ink); background-color: var(--tone-bg-subtle); border-bottom: 1px solid var(--tone-border-strong); word-break: break-word; }}
table.md-table td {{ padding: 6px 8px; color: var(--tone-ink-secondary); border-bottom: 1px solid var(--tone-border-subtle); vertical-align: top; word-break: break-word; }}
table.md-table tbody tr:last-child td {{ border-bottom: 0; }}
table.md-table tr {{ break-inside: avoid; page-break-inside: avoid; }}
table.md-table .md-code {{ font-size: 10.5px; padding: 0 3.5px; white-space: nowrap; }}

table.md-table.md-table-wide {{ font-size: 10px; line-height: 1.42; }}
table.md-table.md-table-wide th, table.md-table.md-table-wide td {{ padding: 5px 5px; }}
table.md-table.md-table-wide .md-code {{ font-size: 9.2px; padding: 0 3px; }}

table.md-table.md-table-xwide {{ font-size: 8.4px; line-height: 1.38; table-layout: auto; }}
table.md-table.md-table-xwide th, table.md-table.md-table-xwide td {{ padding: 4.5px 2px; }}
table.md-table.md-table-xwide th:first-child, table.md-table.md-table-xwide td:first-child {{ white-space: nowrap; padding-left: 5px; }}
table.md-table.md-table-xwide th:last-child, table.md-table.md-table-xwide td:last-child {{ white-space: nowrap; padding-right: 5px; }}
table.md-table.md-table-xwide .md-code {{ font-size: 8px; padding: 0 2px; border: 0; border-radius: 3px; letter-spacing: -0.02em; }}
</style>
</head>
<body>
<div class="doc-wrap">
  <header class="masthead">
    <div class="mh-top">
      <div class="mh-brand">
        {rs.TONE_EMBLEM}
        <div>
          <div class="mh-title">{html.escape(doc_title)}</div>
          <div class="mh-sub">{html.escape(ver_label)} · {len(sections)} sections · {total_chars:,} chars</div>
        </div>
      </div>
      <span class="mh-badge">{html.escape(ver)} · {html.escape(venue)}</span>
    </div>
    <div class="mh-toc">{"".join(toc_items)}</div>
  </header>
  {"".join(sections)}
</div>
<script>
if (typeof renderMathInElement === 'function') {{
  renderMathInElement(document.body, {{
    delimiters: [
      {{left: '$$', right: '$$', display: true}},
      {{left: '$', right: '$', display: false}}
    ],
    throwOnError: false,
    strict: false
  }});
}}
</script>
</body>
</html>
'''


def main():
    ap = argparse.ArgumentParser(description="Export a version snapshot as a Tone UI A4 PDF.")
    ap.add_argument("--workspace", required=True, help="Review workspace directory containing review_config.json.")
    ap.add_argument("--version", default="", help="Version to export (default: latest vN).")
    ap.add_argument("--output", default="", help="Output PDF path (default: <workspace>/<title>_<version>.pdf).")
    ap.add_argument("--chrome", default="", help="Explicit path to Chrome/Chromium executable.")
    args = ap.parse_args()

    ws = os.path.abspath(args.workspace)
    vs = rs.list_versions(os.path.join(ws, "versions"))
    if not vs:
        print(f"No version snapshots found in {ws}/versions", file=sys.stderr)
        sys.exit(1)
    ver = args.version.strip() or vs[-1]

    cfg = rs.load_config(ws)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", cfg.get("title", "Manuscript")).strip("_") or "Manuscript"
    out_pdf = os.path.abspath(args.output) if args.output else os.path.join(ws, f"{safe_name}_{ver}.pdf")
    os.makedirs(os.path.dirname(out_pdf), exist_ok=True)

    html_path = os.path.join(ws, f".print_{ver}.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(build_print_html(ws, ver))

    chrome = find_chrome(args.chrome)
    cmd = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--allow-file-access-from-files",
        "--no-pdf-header-footer",
        f"--print-to-pdf={out_pdf}",
        f"file://{html_path}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.exists(out_pdf):
        print("Chrome PDF export failed:", res.returncode, res.stderr, file=sys.stderr)
        sys.exit(1)
    size_kb = os.path.getsize(out_pdf) / 1024.0
    print(f"Exported: {out_pdf} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
