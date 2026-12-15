#!/usr/bin/env python3
"""Paper Review Studio: Multi-version visual diff + live right-margin annotation server.
Tone UI design system + full Markdown table diffing + offline KaTeX math rendering.
"""
import argparse
import difflib
import html
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(SCRIPT_DIR)
ASSETS_DIR = os.path.join(SKILL_ROOT, "assets")

WORKSPACE = os.getcwd()
PORT = 18765


def load_config(workspace=None):
    ws = workspace or WORKSPACE
    cfg_path = os.path.join(ws, "review_config.json")
    if os.path.isfile(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            return json.load(f)
    # Fallback: auto-discover files in versions/v1
    v1_dir = os.path.join(ws, "versions", "v1")
    chapters = []
    if os.path.isdir(v1_dir):
        for idx, fn in enumerate(sorted(f for f in os.listdir(v1_dir) if f.endswith(".md"))):
            chapters.append({"id": f"ch{idx}", "title": os.path.splitext(fn)[0], "file": fn, "part": "part1"})
    return {
        "title": os.path.basename(ws) or "Paper Review Studio",
        "venue": "Draft",
        "source_dir": "",
        "source_dir_label": "",
        "version_labels": {},
        "chapters": chapters,
    }

# Atomic tokenizer: keeps $...$, $$...$$, \cite{...}, and `...` intact so diffs never break formulas or citations.
TOKEN_RE = re.compile(
    r"\$\$[\s\S]+?\$\$|\$[^$\n]+?\$|\\cite\{[^}]+\}|`[^`\n]+`|\*\*|[A-Za-z0-9_.\-%]+|\s+|.",
    re.S,
)
MATH_SPAN_RE = re.compile(r"\$\$[\s\S]+?\$\$|\$[^$\n]+?\$")
TABLE_SEP_RE = re.compile(r"^\|\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$")


def list_versions(versions_dir=None):
    vdir = versions_dir or os.path.join(WORKSPACE, "versions")
    if not os.path.isdir(vdir):
        return []
    vs = [
        d for d in os.listdir(vdir)
        if re.match(r"^v\d+$", d) and os.path.isdir(os.path.join(vdir, d))
    ]
    vs.sort(key=lambda x: int(x[1:]))
    return vs


def vlabel(v, labels=None):
    if labels and v in labels:
        return labels[v]
    return v


def tokenize(s):
    return TOKEN_RE.findall(s)


def split_md_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def parse_table(lines):
    """Parse consecutive Markdown pipe lines into headers, alignments, and data rows."""
    raw_rows = [split_md_row(l) for l in lines]
    if len(raw_rows) >= 2 and TABLE_SEP_RE.match(lines[1].strip()):
        headers = raw_rows[0]
        sep_cells = raw_rows[1]
        aligns = []
        for sc in sep_cells:
            sc = sc.strip()
            if sc.startswith(":") and sc.endswith(":"):
                aligns.append("center")
            elif sc.endswith(":"):
                aligns.append("right")
            else:
                aligns.append("left")
        rows = raw_rows[2:]
    else:
        headers = raw_rows[0] if raw_rows else []
        aligns = ["left"] * len(headers)
        rows = raw_rows[1:]
    ncols = max([len(headers)] + [len(r) for r in rows] + [1])
    headers = headers + [""] * (ncols - len(headers))
    aligns = aligns + ["left"] * (ncols - len(aligns))
    rows = [r + [""] * (ncols - len(r)) for r in rows]
    return {"headers": headers, "aligns": aligns, "rows": rows, "ncols": ncols}


def parse_markdown_blocks(txt):
    """Parse a Markdown chapter into logical blocks (table, math, heading, hr, list, p)."""
    if not txt:
        return []
    lines = txt.splitlines()
    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        s = lines[i].strip()
        if not s:
            i += 1
            continue

        # Multi-line or single-line display math $$...$$
        if s.startswith("$$"):
            math_lines = [lines[i]]
            if s != "$$" and s.endswith("$$") and len(s) > 4:
                i += 1
            else:
                i += 1
                while i < n:
                    math_lines.append(lines[i])
                    if lines[i].strip().endswith("$$"):
                        i += 1
                        break
                    i += 1
            raw = "\n".join(math_lines)
            blocks.append({"type": "math", "raw": raw, "text": raw})
            continue

        # Markdown table (consecutive pipe lines)
        if s.startswith("|") and s.endswith("|"):
            tbl_lines = []
            while i < n and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                tbl_lines.append(lines[i])
                i += 1
            raw = "\n".join(tbl_lines)
            blocks.append({"type": "table", "raw": raw, "table": parse_table(tbl_lines)})
            continue

        if s == "---":
            blocks.append({"type": "hr", "raw": s, "text": s})
            i += 1
            continue

        if s.startswith("### "):
            blocks.append({"type": "h3", "raw": s, "text": s[4:]})
            i += 1
            continue
        if s.startswith("## "):
            blocks.append({"type": "h2", "raw": s, "text": s[3:]})
            i += 1
            continue
        if s.startswith("# "):
            blocks.append({"type": "h1", "raw": s, "text": s[2:]})
            i += 1
            continue
        if s.startswith("- ") or re.match(r"^\d+\.\s", s):
            blocks.append({"type": "list", "raw": lines[i], "text": lines[i]})
            i += 1
            continue

        blocks.append({"type": "p", "raw": lines[i], "text": lines[i]})
        i += 1
    return blocks


def format_rich_html(escaped_html):
    """Apply safe inline Markdown formatting (code, cite, bold, italic) on already-escaped HTML
    (which may contain <del class="diff-del"> / <ins class="diff-ins">), while protecting KaTeX math spans.
    """
    saved = []

    def stash(m):
        idx = len(saved)
        saved.append(m.group(0))
        return f"\x00M{idx}\x00"

    # Protect math spans first so _ or * inside LaTeX are never altered
    out = MATH_SPAN_RE.sub(stash, escaped_html)

    # Inline code `...` (avoid crossing HTML tags)
    out = re.sub(r"`([^`<>\n]+)`", r'<code class="md-code">\1</code>', out)

    # Citations \cite{...} -> crisp academic bracket chip
    def cite_repl(m):
        keys = [k.strip() for k in m.group(1).split(",") if k.strip()]
        label = ", ".join(keys)
        return f'<span class="md-cite" title="\\cite{{{label}}}">[{label}]</span>'

    out = re.sub(r"\\cite\{([^}<>]+)\}", cite_repl, out)

    # Bold **...** (only when tags inside are balanced)
    def bold_repl(m):
        inner = m.group(1)
        if inner.count("<del") == inner.count("</del>") and inner.count("<ins") == inner.count("</ins>"):
            return f'<strong class="md-strong">{inner}</strong>'
        return m.group(0)

    out = re.sub(r"\*\*((?:(?!\*\*).)+?)\*\*", bold_repl, out, flags=re.S)

    # Italic *...* (avoid crossing tags or starting/ending with space)
    out = re.sub(r"(?<!\*)\*([^*\s<>](?:[^*<>]*?[^*\s<>])?)\*(?!\*)", r"<em>\1</em>", out)

    # Restore math spans verbatim for KaTeX auto-render
    for idx, val in enumerate(saved):
        out = out.replace(f"\x00M{idx}\x00", val)
    return out


def word_diff_inline(old_s, new_s):
    a, b = tokenize(old_s), tokenize(new_s)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    out = []
    added = deleted = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        s_old = html.escape("".join(a[i1:i2]))
        s_new = html.escape("".join(b[j1:j2]))
        if tag == "equal":
            out.append(s_new)
        elif tag == "delete":
            deleted += sum(len(x.strip()) for x in a[i1:i2])
            out.append(f'<del class="diff-del">{s_old}</del>')
        elif tag == "insert":
            added += sum(len(x.strip()) for x in b[j1:j2])
            out.append(f'<ins class="diff-ins">{s_new}</ins>')
        elif tag == "replace":
            deleted += sum(len(x.strip()) for x in a[i1:i2])
            added += sum(len(x.strip()) for x in b[j1:j2])
            out.append(f'<del class="diff-del">{s_old}</del><ins class="diff-ins">{s_new}</ins>')
    return format_rich_html("".join(out)), added, deleted


def word_diff_sbs(old_s, new_s):
    a, b = tokenize(old_s), tokenize(new_s)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    left, right = [], []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        s_old = html.escape("".join(a[i1:i2]))
        s_new = html.escape("".join(b[j1:j2]))
        if tag == "equal":
            left.append(s_old)
            right.append(s_new)
        elif tag == "delete":
            left.append(f'<del class="diff-del">{s_old}</del>')
        elif tag == "insert":
            right.append(f'<ins class="diff-ins">{s_new}</ins>')
        elif tag == "replace":
            left.append(f'<del class="diff-del">{s_old}</del>')
            right.append(f'<ins class="diff-ins">{s_new}</ins>')
    return format_rich_html("".join(left)), format_rich_html("".join(right))


def render_clean_table(tbl, extra_cls=""):
    aligns = tbl["aligns"]
    ths = "".join(
        f'<th style="text-align:{aligns[c]};">{format_rich_html(html.escape(h))}</th>'
        for c, h in enumerate(tbl["headers"])
    )
    trs = []
    for row in tbl["rows"]:
        tds = "".join(
            f'<td style="text-align:{aligns[c]};">{format_rich_html(html.escape(cell))}</td>'
            for c, cell in enumerate(row)
        )
        trs.append(f"<tr>{tds}</tr>")
    cls = f"md-table {extra_cls}".strip()
    return (
        f'<div class="md-table-wrap tone-scrollbar">'
        f'<table class="{cls}"><thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table>'
        f'</div>'
    )


def render_table_diff(old_tbl, new_tbl):
    """Build inline-diff HTML table + SBS left/right HTML tables + added/deleted char counts."""
    tot_add = tot_del = 0
    if old_tbl["ncols"] != new_tbl["ncols"]:
        # Structural column count changed: show full old deleted + full new inserted
        tot_del = sum(len(c) for r in [old_tbl["headers"]] + old_tbl["rows"] for c in r)
        tot_add = sum(len(c) for r in [new_tbl["headers"]] + new_tbl["rows"] for c in r)
        left_html = render_clean_table(old_tbl, "tbl-del")
        right_html = render_clean_table(new_tbl, "tbl-ins")
        inline_html = left_html + '<div style="height:8px"></div>' + right_html
        return inline_html, left_html, right_html, tot_add, tot_del

    ncols = new_tbl["ncols"]
    aligns = new_tbl["aligns"]

    # Header row diff
    inl_ths, l_ths, r_ths = [], [], []
    for c in range(ncols):
        oh, nh = old_tbl["headers"][c], new_tbl["headers"][c]
        if oh == nh:
            fh = format_rich_html(html.escape(nh))
            inl_ths.append(f'<th style="text-align:{aligns[c]};">{fh}</th>')
            l_ths.append(f'<th style="text-align:{aligns[c]};">{fh}</th>')
            r_ths.append(f'<th style="text-align:{aligns[c]};">{fh}</th>')
        else:
            ih, a_c, d_c = word_diff_inline(oh, nh)
            lh, rh = word_diff_sbs(oh, nh)
            tot_add += a_c
            tot_del += d_c
            inl_ths.append(f'<th class="td-mod" style="text-align:{aligns[c]};">{ih}</th>')
            l_ths.append(f'<th class="td-del" style="text-align:{aligns[c]};">{lh}</th>')
            r_ths.append(f'<th class="td-ins" style="text-align:{aligns[c]};">{rh}</th>')

    # Data rows alignment by joined row string
    old_keys = ["\t".join(r) for r in old_tbl["rows"]]
    new_keys = ["\t".join(r) for r in new_tbl["rows"]]
    sm = difflib.SequenceMatcher(None, old_keys, new_keys, autojunk=False)

    inl_trs, l_trs, r_trs = [], [], []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                row = new_tbl["rows"][j1 + k]
                tds = "".join(
                    f'<td style="text-align:{aligns[c]};">{format_rich_html(html.escape(row[c]))}</td>'
                    for c in range(ncols)
                )
                tr = f"<tr>{tds}</tr>"
                inl_trs.append(tr)
                l_trs.append(tr)
                r_trs.append(tr)
        elif tag == "delete":
            for k in range(i1, i2):
                row = old_tbl["rows"][k]
                tot_del += sum(len(c.strip()) for c in row)
                tds = "".join(
                    f'<td style="text-align:{aligns[c]};"><del class="diff-del">{format_rich_html(html.escape(row[c]))}</del></td>'
                    for c in range(ncols)
                )
                inl_trs.append(f'<tr class="tr-del">{tds}</tr>')
                l_trs.append(f'<tr class="tr-del">{tds}</tr>')
        elif tag == "insert":
            for k in range(j1, j2):
                row = new_tbl["rows"][k]
                tot_add += sum(len(c.strip()) for c in row)
                tds = "".join(
                    f'<td style="text-align:{aligns[c]};"><ins class="diff-ins">{format_rich_html(html.escape(row[c]))}</ins></td>'
                    for c in range(ncols)
                )
                inl_trs.append(f'<tr class="tr-ins">{tds}</tr>')
                r_trs.append(f'<tr class="tr-ins">{tds}</tr>')
        elif tag == "replace":
            n_old, n_new = i2 - i1, j2 - j1
            n_pair = min(n_old, n_new)
            for k in range(n_pair):
                orow, nrow = old_tbl["rows"][i1 + k], new_tbl["rows"][j1 + k]
                i_tds, l_tds, r_tds = [], [], []
                for c in range(ncols):
                    oc, nc = orow[c], nrow[c]
                    if oc == nc:
                        fc = format_rich_html(html.escape(nc))
                        i_tds.append(f'<td style="text-align:{aligns[c]};">{fc}</td>')
                        l_tds.append(f'<td style="text-align:{aligns[c]};">{fc}</td>')
                        r_tds.append(f'<td style="text-align:{aligns[c]};">{fc}</td>')
                    else:
                        ic, a_c, d_c = word_diff_inline(oc, nc)
                        lc, rc = word_diff_sbs(oc, nc)
                        tot_add += a_c
                        tot_del += d_c
                        i_tds.append(f'<td class="td-mod" style="text-align:{aligns[c]};">{ic}</td>')
                        l_tds.append(f'<td class="td-del" style="text-align:{aligns[c]};">{lc}</td>')
                        r_tds.append(f'<td class="td-ins" style="text-align:{aligns[c]};">{rc}</td>')
                inl_trs.append(f'<tr class="tr-mod">{"".join(i_tds)}</tr>')
                l_trs.append(f'<tr>{"".join(l_tds)}</tr>')
                r_trs.append(f'<tr>{"".join(r_tds)}</tr>')
            for k in range(n_pair, n_old):
                row = old_tbl["rows"][i1 + k]
                tot_del += sum(len(c.strip()) for c in row)
                tds = "".join(
                    f'<td style="text-align:{aligns[c]};"><del class="diff-del">{format_rich_html(html.escape(row[c]))}</del></td>'
                    for c in range(ncols)
                )
                inl_trs.append(f'<tr class="tr-del">{tds}</tr>')
                l_trs.append(f'<tr class="tr-del">{tds}</tr>')
            for k in range(n_pair, n_new):
                row = new_tbl["rows"][j1 + k]
                tot_add += sum(len(c.strip()) for c in row)
                tds = "".join(
                    f'<td style="text-align:{aligns[c]};"><ins class="diff-ins">{format_rich_html(html.escape(row[c]))}</ins></td>'
                    for c in range(ncols)
                )
                inl_trs.append(f'<tr class="tr-ins">{tds}</tr>')
                r_trs.append(f'<tr class="tr-ins">{tds}</tr>')

    def wrap(ths, trs):
        return (
            f'<div class="md-table-wrap tone-scrollbar">'
            f'<table class="md-table"><thead><tr>{"".join(ths)}</tr></thead><tbody>{"".join(trs)}</tbody></table>'
            f'</div>'
        )

    return wrap(inl_ths, inl_trs), wrap(l_ths, l_trs), wrap(r_ths, r_trs), tot_add, tot_del


def wrap_block_html(btype, inner_html):
    if btype == "h1":
        return f'<div class="md-h1">{inner_html}</div>'
    if btype == "h2":
        return f'<div class="md-h2">{inner_html}</div>'
    if btype == "h3":
        return f'<div class="md-h3">{inner_html}</div>'
    if btype == "hr":
        return '<hr class="md-hr" />'
    if btype == "math":
        return f'<div class="md-math">{inner_html}</div>'
    return inner_html


def render_single_block(blk, wrap_del=False, wrap_ins=False):
    btype = blk["type"]
    if btype == "table":
        cls = "tbl-del" if wrap_del else ("tbl-ins" if wrap_ins else "")
        return render_clean_table(blk["table"], cls)
    if btype == "hr":
        return '<hr class="md-hr" />'
    if btype == "math":
        esc = html.escape(blk["text"])
        if wrap_del:
            return f'<div class="md-math math-del">{esc}</div>'
        if wrap_ins:
            return f'<div class="md-math math-ins">{esc}</div>'
        return f'<div class="md-math">{esc}</div>'
    rich = format_rich_html(html.escape(blk["text"]))
    if wrap_del:
        rich = f'<del class="diff-del">{rich}</del>'
    elif wrap_ins:
        rich = f'<ins class="diff-ins">{rich}</ins>'
    return wrap_block_html(btype, rich)


def build_chapter_blocks(fid, title, fname, part_id, base_v, target_v, dir_label=""):
    vdir = os.path.join(WORKSPACE, "versions")
    p_old = os.path.join(vdir, base_v, fname)
    p_new = os.path.join(vdir, target_v, fname)
    old_exists = os.path.exists(p_old)
    new_exists = os.path.exists(p_new)
    old_txt = open(p_old, encoding="utf-8").read() if old_exists else ""
    new_txt = open(p_new, encoding="utf-8").read() if new_exists else ""

    old_blks = parse_markdown_blocks(old_txt)
    new_blks = parse_markdown_blocks(new_txt)

    old_sigs = [f'{b["type"]}\x00{b["raw"]}' for b in old_blks]
    new_sigs = [f'{b["type"]}\x00{b["raw"]}' for b in new_blks]
    sm = difflib.SequenceMatcher(None, old_sigs, new_sigs, autojunk=False)

    blocks = []
    tot_add = tot_del = 0
    pidx = 0

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                pidx += 1
                b = new_blks[j1 + k]
                rendered = render_single_block(b)
                blocks.append({
                    "pid": f"{fid}-p{pidx}", "kind": "eq", "role": b["type"],
                    "inline": rendered, "left": rendered, "right": rendered,
                    "clean": rendered, "raw_new": b["raw"], "raw_old": b["raw"],
                })
        elif tag == "delete":
            for k in range(i1, i2):
                pidx += 1
                b = old_blks[k]
                tot_del += len(b["raw"].strip())
                rendered = render_single_block(b, wrap_del=True)
                blocks.append({
                    "pid": f"{fid}-p{pidx}", "kind": "del", "role": b["type"],
                    "inline": rendered, "left": rendered, "right": "",
                    "clean": None, "raw_new": "", "raw_old": b["raw"],
                })
        elif tag == "insert":
            for k in range(j1, j2):
                pidx += 1
                b = new_blks[k]
                tot_add += len(b["raw"].strip())
                rendered_ins = render_single_block(b, wrap_ins=True)
                rendered_cln = render_single_block(b)
                blocks.append({
                    "pid": f"{fid}-p{pidx}", "kind": "ins", "role": b["type"],
                    "inline": rendered_ins, "left": "", "right": rendered_ins,
                    "clean": rendered_cln, "raw_new": b["raw"], "raw_old": "",
                })
        elif tag == "replace":
            n_old, n_new = i2 - i1, j2 - j1
            n_pair = min(n_old, n_new)
            for k in range(n_pair):
                pidx += 1
                ob, nb = old_blks[i1 + k], new_blks[j1 + k]
                if ob["type"] == "table" and nb["type"] == "table":
                    inl, ls, rs, a_c, d_c = render_table_diff(ob["table"], nb["table"])
                    tot_add += a_c
                    tot_del += d_c
                    cln = render_single_block(nb)
                    blocks.append({
                        "pid": f"{fid}-p{pidx}", "kind": "mod", "role": "table",
                        "inline": inl, "left": ls, "right": rs,
                        "clean": cln, "raw_new": nb["raw"], "raw_old": ob["raw"],
                    })
                elif ob["type"] == "math" or nb["type"] == "math" or ob["type"] != nb["type"]:
                    # Different block types or display math: render old & new intact so formulas/tables never shatter
                    tot_del += len(ob["raw"].strip())
                    tot_add += len(nb["raw"].strip())
                    ls = render_single_block(ob, wrap_del=True)
                    rs = render_single_block(nb, wrap_ins=True)
                    cln = render_single_block(nb)
                    blocks.append({
                        "pid": f"{fid}-p{pidx}", "kind": "mod", "role": nb["type"],
                        "inline": ls + '<div style="height:6px"></div>' + rs,
                        "left": ls, "right": rs,
                        "clean": cln, "raw_new": nb["raw"], "raw_old": ob["raw"],
                    })
                else:
                    inl_txt, a_c, d_c = word_diff_inline(ob["text"], nb["text"])
                    tot_add += a_c
                    tot_del += d_c
                    l_txt, r_txt = word_diff_sbs(ob["text"], nb["text"])
                    blocks.append({
                        "pid": f"{fid}-p{pidx}", "kind": "mod", "role": nb["type"],
                        "inline": wrap_block_html(nb["type"], inl_txt),
                        "left": wrap_block_html(ob["type"], l_txt),
                        "right": wrap_block_html(nb["type"], r_txt),
                        "clean": render_single_block(nb),
                        "raw_new": nb["raw"], "raw_old": ob["raw"],
                    })
            for k in range(n_pair, n_old):
                pidx += 1
                b = old_blks[i1 + k]
                tot_del += len(b["raw"].strip())
                rendered = render_single_block(b, wrap_del=True)
                blocks.append({
                    "pid": f"{fid}-p{pidx}", "kind": "del", "role": b["type"],
                    "inline": rendered, "left": rendered, "right": "",
                    "clean": None, "raw_new": "", "raw_old": b["raw"],
                })
            for k in range(n_pair, n_new):
                pidx += 1
                b = new_blks[j1 + k]
                tot_add += len(b["raw"].strip())
                rendered_ins = render_single_block(b, wrap_ins=True)
                rendered_cln = render_single_block(b)
                blocks.append({
                    "pid": f"{fid}-p{pidx}", "kind": "ins", "role": b["type"],
                    "inline": rendered_ins, "left": "", "right": rendered_ins,
                    "clean": rendered_cln, "raw_new": b["raw"], "raw_old": "",
                })

    return {
        "fid": fid,
        "title": title,
        "file": f"{dir_label}/{fname}" if dir_label else fname,
        "part": part_id,
        "is_new": (not old_exists) and new_exists,
        "added": tot_add,
        "deleted": tot_del,
        "blocks": blocks,
    }


ICON_PLUS = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M5 12h14"/></svg>'
ICON_MSG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>'
ICON_CLOSE = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg>'
ICON_SUN = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>'
ICON_MOON = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>'
ICON_CHECK = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>'
ICON_ARROW = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 5l7 7-7 7"/></svg>'
ICON_FILE = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/></svg>'

FAVICON_SVG = b'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" fill="none">
  <style>
    .bg { fill: #ffffff; stroke: #d2d1cb; }
    .p1 { fill: #1a1a17; }
    .p2 { fill: #1a1a17; fill-opacity: 0.24; }
    .dot { fill: #cc3a1d; }
    @media (prefers-color-scheme: dark) {
      .bg { fill: #191918; stroke: #43423d; }
      .p1 { fill: #f0f0ec; }
      .p2 { fill: #f0f0ec; fill-opacity: 0.28; }
      .dot { fill: #e5593c; }
    }
  </style>
  <rect class="bg" x="1" y="1" width="30" height="30" rx="8" stroke-width="1.25"/>
  <rect class="p1" x="8.5" y="7.5" width="4.6" height="17" rx="1.6"/>
  <rect class="p2" x="15.2" y="11.5" width="4.6" height="13" rx="1.6"/>
  <circle class="dot" cx="22.8" cy="10.2" r="2.3"/>
</svg>'''

TONE_EMBLEM = '''<svg width="26" height="26" viewBox="0 0 32 32" fill="none" aria-hidden="true">
  <rect x="1" y="1" width="30" height="30" rx="8" fill="var(--tone-bg-surface)" stroke="var(--tone-border-strong)" stroke-width="1"/>
  <rect x="8.5" y="8" width="4.5" height="16" rx="1.6" fill="var(--tone-ink)"/>
  <rect x="15.2" y="11.5" width="4.5" height="12.5" rx="1.6" fill="var(--tone-ink)" fill-opacity="0.24"/>
  <circle cx="22.8" cy="10.2" r="2.2" fill="var(--tone-accent)"/>
</svg>'''


def render_html(base_v, target_v, all_vs):
    cfg = load_config(WORKSPACE)
    doc_title = cfg.get("title", "Paper Review Studio")
    dir_label = cfg.get("source_dir_label", "")
    vlabels = cfg.get("version_labels", {})
    ch_defs = cfg.get("chapters", [])
    chapters = [
        build_chapter_blocks(c["id"], c["title"], c["file"], c.get("part", "part1"), base_v, target_v, dir_label)
        for c in ch_defs
    ]
    meta_map = {}
    nav_items = []
    sec_html = []

    sum_add = sum(c["added"] for c in chapters)
    sum_del = sum(c["deleted"] for c in chapters)
    sum_ch_changed = sum(1 for c in chapters if c["added"] > 0 or c["deleted"] > 0)

    base_opts = "".join(
        f'<option value="{v}" {"selected" if v == base_v else ""}>{html.escape(vlabel(v, vlabels))}</option>'
        for v in all_vs
    )
    target_opts = "".join(
        f'<option value="{v}" {"selected" if v == target_v else ""}>{html.escape(vlabel(v, vlabels))}</option>'
        for v in all_vs
    )

    quick_pairs = []
    for i in range(len(all_vs) - 1):
        a, b = all_vs[i], all_vs[i + 1]
        act = 'data-active="true"' if (base_v == a and target_v == b) else ""
        quick_pairs.append(
            f'<a class="tone-seg-item tone-pressable" {act} href="/?base={a}&target={b}">{a} → {b}</a>'
        )
    if len(all_vs) >= 3:
        a, b = all_vs[0], all_vs[-1]
        act = 'data-active="true"' if (base_v == a and target_v == b) else ""
        quick_pairs.append(
            f'<a class="tone-seg-item tone-pressable" {act} href="/?base={a}&target={b}">{a} → {b} 全量</a>'
        )

    for ch in chapters:
        fid = ch["fid"]
        if ch["is_new"]:
            stat_html = f'<span class="stat-delta stat-add tone-tabular">+{ch["added"]}</span>'
            hdr_stat = f'<span class="meta-chip">新增</span><span class="stat-delta stat-add tone-tabular">+{ch["added"]}</span>'
        elif ch["added"] == 0 and ch["deleted"] == 0:
            stat_html = '<span class="stat-muted">—</span>'
            hdr_stat = '<span class="stat-muted">无改动</span>'
        else:
            parts = []
            if ch["added"] > 0:
                parts.append(f'<span class="stat-delta stat-add tone-tabular">+{ch["added"]}</span>')
            if ch["deleted"] > 0:
                parts.append(f'<span class="stat-delta stat-del tone-tabular">−{ch["deleted"]}</span>')
            stat_html = " ".join(parts)
            hdr_stat = stat_html

        nav_items.append(
            f'<a href="#{fid}" class="nav-item" data-chap="{fid}" data-changed="{1 if (ch["added"] or ch["deleted"]) else 0}">'
            f'  <span class="nav-title">{html.escape(ch["title"])}</span>'
            f'  <span class="nav-right">'
            f'    <span class="nav-annot-cnt tone-tabular" id="cnt-{fid}" style="display:none;"></span>'
            f'    <span class="nav-stat">{stat_html}</span>'
            f'  </span>'
            f'</a>'
        )

        inl_parts, sbs_parts, cln_parts = [], [], []
        for b in ch["blocks"]:
            pid = b["pid"]
            kind = b["kind"]
            role = b["role"]
            meta_map[pid] = {
                "chapter": fid,
                "chapter_title": ch["title"],
                "file": ch["file"],
                "part": ch["part"],
                "base_version": base_v,
                "target_version": target_v,
                "raw_new": b["raw_new"][:300],
                "raw_old": b["raw_old"][:300],
            }
            role_cls = f"role-{role}"
            inl_parts.append(
                f'<div class="block-wrap" data-pid="{pid}" data-kind="{kind}">'
                f'  <div class="para kind-{kind} {role_cls}" data-pid="{pid}">'
                f'    <div class="para-body">{b["inline"]}</div>'
                f'    <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" title="添加批注">{ICON_PLUS}<span>批注</span></button>'
                f'  </div>'
                f'</div>'
            )

            l_cls = {"mod": "cell-mod-old", "del": "cell-del", "ins": "cell-empty", "eq": "cell-eq"}[kind]
            r_cls = {"mod": "cell-mod-new", "ins": "cell-ins", "del": "cell-empty", "eq": "cell-eq"}[kind]
            if role == "table" and kind == "eq":
                # Unchanged wide tables span full width cleanly in SBS too!
                sbs_parts.append(
                    f'<tr data-pid="{pid}" data-kind="{kind}" class="sbs-row role-table-full">'
                    f'  <td colspan="2" class="cell-eq cell-table-full">'
                    f'    <div class="sbs-cell">'
                    f'      <div class="sbs-text">{b["right"]}</div>'
                    f'      <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" title="添加批注">{ICON_PLUS}<span>批注</span></button>'
                    f'    </div>'
                    f'  </td>'
                    f'</tr>'
                )
            else:
                sbs_parts.append(
                    f'<tr data-pid="{pid}" data-kind="{kind}" class="sbs-row {role_cls}">'
                    f'  <td class="{l_cls}"><div class="sbs-text">{b["left"]}</div></td>'
                    f'  <td class="{r_cls}">'
                    f'    <div class="sbs-cell">'
                    f'      <div class="sbs-text">{b["right"]}</div>'
                    f'      <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" title="添加批注">{ICON_PLUS}<span>批注</span></button>'
                    f'    </div>'
                    f'  </td>'
                    f'</tr>'
                )

            if b["clean"] is not None:
                cln_parts.append(
                    f'<div class="block-wrap" data-pid="{pid}" data-kind="{kind}">'
                    f'  <div class="para clean-para {role_cls}" data-pid="{pid}">'
                    f'    <div class="para-body">{b["clean"]}</div>'
                    f'    <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" title="添加批注">{ICON_PLUS}<span>批注</span></button>'
                    f'  </div>'
                    f'</div>'
                )

        ch_changed = 1 if (ch["added"] > 0 or ch["deleted"] > 0) else 0
        sec_html.append(f'''
        <section id="{fid}" class="tone-card chap" data-changed="{ch_changed}">
          <header class="chap-hdr">
            <div class="chap-hdr-left">
              <h2 class="chap-title">{html.escape(ch["title"])}</h2>
              <span class="chap-file">{ICON_FILE}<code>{html.escape(ch["file"])}</code></span>
            </div>
            <div class="chap-hdr-right">{hdr_stat}</div>
          </header>
          <div class="view-sbs">
            <table class="sbs">
              <thead>
                <tr>
                  <th>{html.escape(vlabel(base_v, vlabels))}</th>
                  <th>{html.escape(vlabel(target_v, vlabels))}</th>
                </tr>
              </thead>
              <tbody>{"".join(sbs_parts)}</tbody>
            </table>
          </div>
          <div class="view-inline" style="display:none;">{"".join(inl_parts)}</div>
          <div class="view-clean" style="display:none;">{"".join(cln_parts)}</div>
        </section>
        ''')

    meta_json = json.dumps(meta_map, ensure_ascii=False)
    return f'''<!DOCTYPE html>
<html lang="zh-CN" data-tone-mode="light" data-tone-accent="obsidian">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(doc_title)} · {base_v} → {target_v}</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="/assets/katex/katex.min.css">
<script src="/assets/katex/katex.min.js"></script>
<script src="/assets/katex/auto-render.min.js"></script>
<script>
(function() {{
  try {{
    var m = localStorage.getItem('tone_review_mode') || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    var a = localStorage.getItem('tone_review_accent') || 'obsidian';
    document.documentElement.setAttribute('data-tone-mode', m);
    if (m === 'dark') document.documentElement.classList.add('dark');
    document.documentElement.setAttribute('data-tone-accent', a);
  }} catch (e) {{}}
}})();
</script>
<style>
:root {{
  color-scheme: light;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;

  /* Light Radix Sand Surfaces (90% Restrained Ground) */
  --tone-bg: #f7f7f5;
  --tone-bg-sidebar: #f2f2ef;
  --tone-bg-subtle: #f2f2ef;
  --tone-bg-stage: #eeeeea;
  --tone-bg-surface: #ffffff;
  --tone-bg-card: #ffffff;
  --tone-bg-popover: #ffffff;
  --tone-bg-input: #ffffff;
  --tone-bg-hover: rgba(26, 26, 23, 0.045);
  --tone-bg-selected: rgba(26, 26, 23, 0.065);
  --tone-bg-active: rgba(26, 26, 23, 0.085);
  --tone-scrim: rgba(17, 17, 16, 0.24);
  --tone-rail: rgba(26, 26, 23, 0.068);
  --tone-switch-track: #c9c8c2;

  /* 4-Tier Content Inks */
  --tone-ink: #1a1a17;
  --tone-ink-secondary: #383733;
  --tone-ink-muted: #504f4a;
  --tone-ink-faint: #63625d;

  /* Monochrome Primary CTA */
  --tone-primary: #1a1a17;
  --tone-primary-hover: #2e2e2a;
  --tone-ink-on-primary: #fdfdfc;

  /* 1% Functional Accent (Default: Pure Ink Monochrome — Obsidian) */
  --tone-accent: #1a1a17;
  --tone-accent-solid: #1a1a17;
  --tone-accent-ink: #1a1a17;
  --tone-ink-on-accent: #fdfdfc;
  --tone-accent-soft: #eeeeea;
  --tone-accent-border: #d4d3cd;

  /* Hairlines & Focus */
  --tone-border: #e6e6e1;
  --tone-border-subtle: rgba(26, 26, 23, 0.055);
  --tone-border-strong: #d2d1cb;
  --tone-border-control: #8f8d86;
  --tone-border-control-soft: color-mix(in srgb, var(--tone-border-control) 48%, var(--tone-border-strong));
  --tone-border-hover: #6f6d67;
  --tone-specular-top: none;

  /* Archival Functional Diff Hues (Two-Tier: Soft Row Wash + High-Contrast Word Tokens) */
  --tone-success-ink: #0f5c47;
  --tone-success-soft: #eaf6ef;
  --tone-success-border: #b7e2cc;
  --diff-ins-word-bg: #b7ebd1;
  --diff-ins-word-ink: #094433;
  --diff-ins-word-ring: rgba(15, 92, 71, 0.26);
  --diff-ins-bar: #239675;

  --tone-danger: #ce2d32;
  --tone-danger-ink: #a81c21;
  --tone-danger-soft: #fbecee;
  --tone-danger-border: #f3c2c5;
  --diff-del-word-bg: #f9c5c9;
  --diff-del-word-ink: #841419;
  --diff-del-word-ring: rgba(168, 28, 33, 0.26);
  --diff-del-bar: #d4383d;

  --diff-mod-row-bg: #fbf8ef;
  --diff-mod-bar: #c78a14;

  /* Typography Stack */
  --tone-font-sans: "InterVariable", "Inter", "MiSans VF", "MiSans", "HarmonyOS Sans SC", "OPPO Sans 4.0", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", sans-serif;
  --tone-font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --tone-text-xs: 12px;
  --tone-text-sm: 13px;
  --tone-text-caption: 14px;
  --tone-text-base: 15px;
  --tone-text-lg: 17px;
  --tone-text-xl: 19px;

  /* Apple G² Continuous Squircle & Concentric Radii */
  --tone-radius-sm: 6px;
  --tone-radius-md: 10px;
  --tone-radius-lg: 16px;
  --tone-radius-xl: 22px;
  --tone-radius-pill: 9999px;
  --tone-corner-shape: superellipse(1.75);

  /* Layered Warm-Neutral Shadows */
  --tone-shadow-xs: 0 1px 2px rgba(26, 26, 23, 0.032);
  --tone-shadow-sm: 0 2px 8px -2px rgba(26, 26, 23, 0.06), 0 1px 2px -1px rgba(26, 26, 23, 0.035);
  --tone-shadow-card: 0 1px 2px rgba(26, 26, 23, 0.045), 0 4px 12px -2px rgba(26, 26, 23, 0.03);
  --tone-shadow-popover: 0 10px 28px -6px rgba(26, 26, 23, 0.11), 0 2px 6px -1px rgba(26, 26, 23, 0.04);
  --tone-input-trough: inset 0 1px 2px rgba(26, 26, 23, 0.04), 0 1px 1px rgba(26, 26, 23, 0.02);
  --tone-shadow-input-focus: 0 0 0 3px color-mix(in srgb, var(--tone-accent) 16%, transparent);
  --tone-shadow-focus: 0 0 0 2px var(--tone-bg), 0 0 0 4px var(--tone-accent), 0 0 0 6px color-mix(in srgb, var(--tone-accent) 18%, transparent);
  --tone-bevel-primary: 0 1px 2px rgba(26, 26, 23, 0.08);

  /* 3-Primitive Overlay Glass Tokens (Light) */
  --tone-glass-bar-bg: rgba(247, 247, 245, 0.86);
  --tone-glass-bar-blur: 18px;
  --tone-glass-bar-saturate: 140%;
  --tone-glass-bar-border: var(--tone-rail);
  --tone-glass-bar-shadow: 0 1px 0 rgba(26, 26, 23, 0.045);

  --tone-glass-floating-bg: rgba(255, 255, 255, 0.78);
  --tone-glass-floating-fill: linear-gradient(180deg, rgba(255, 255, 255, 0.42) 0%, rgba(255, 255, 255, 0.08) 44%, rgba(255, 255, 255, 0) 76%, rgba(255, 255, 255, 0.18) 100%);
  --tone-glass-floating-blur: 18px;
  --tone-glass-floating-saturate: 170%;
  --tone-glass-floating-border: rgba(26, 26, 23, 0.08);
  --tone-glass-floating-shadow: inset 0 1px 0 0 rgba(255, 255, 255, 0.72), inset 0 0 0 1px rgba(255, 255, 255, 0.28), 0 20px 48px rgba(26, 26, 23, 0.105), 0 3px 10px rgba(26, 26, 23, 0.045);
  --tone-glass-specular: rgba(255, 255, 255, 0.92);
  --tone-glass-specular-mid: rgba(255, 255, 255, 0.22);
  --tone-glass-specular-bottom: rgba(255, 255, 255, 0.62);

  --tone-glass-pill-bg: rgba(255, 255, 255, 0.72);
  --tone-glass-pill-fill: linear-gradient(180deg, rgba(255, 255, 255, 0.92) 0%, rgba(255, 255, 255, 0.35) 50%, rgba(26, 26, 23, 0.03) 100%);
  --tone-glass-pill-border: rgba(26, 26, 23, 0.09);
  --tone-glass-pill-shadow: 0 5px 14px -4px rgba(26, 26, 23, 0.11), 0 1px 2.5px rgba(26, 26, 23, 0.06), inset 0 1.5px 2px rgba(255, 255, 255, 0.96), inset 0 -1px 1.5px rgba(26, 26, 23, 0.05);

  /* Motion */
  --tone-dur-press-in: 90ms;
  --tone-dur-micro: 110ms;
  --tone-dur-control: 160ms;
  --tone-dur-press-out: 200ms;
  --tone-dur-sheet: 300ms;
  --tone-ease-out: cubic-bezier(0.23, 1, 0.32, 1);
  --tone-ease-drawer: cubic-bezier(0.32, 0.72, 0, 1);
  --tone-ease-press-release: cubic-bezier(0.22, 1.04, 0.36, 1);

  --tone-z-header: 30;
  --tone-z-modal: 50;
  --tone-z-popover: 60;
  --tone-z-toast: 70;
}}

.dark,
[data-tone-mode="dark"] {{
  color-scheme: dark;
  --tone-bg: #111110;
  --tone-bg-sidebar: #141413;
  --tone-bg-subtle: #141413;
  --tone-bg-stage: #222220;
  --tone-bg-surface: #191918;
  --tone-bg-card: #191918;
  --tone-bg-popover: #1e1e1c;
  --tone-bg-input: #141413;
  --tone-bg-hover: rgba(240, 240, 236, 0.065);
  --tone-bg-selected: rgba(238, 238, 236, 0.1);
  --tone-bg-active: rgba(240, 240, 236, 0.12);
  --tone-scrim: rgba(0, 0, 0, 0.58);
  --tone-rail: rgba(240, 240, 236, 0.075);
  --tone-switch-track: #3d3c37;

  --tone-ink: #f0f0ec;
  --tone-ink-secondary: #d2d0c9;
  --tone-ink-muted: #b3b1a9;
  --tone-ink-faint: #929088;

  --tone-primary: #f0f0ec;
  --tone-primary-hover: #ddddd8;
  --tone-ink-on-primary: #111110;

  --tone-accent: #eeeeec;
  --tone-accent-solid: #eeeeec;
  --tone-accent-ink: #eeeeec;
  --tone-ink-on-accent: #111110;
  --tone-accent-soft: rgba(238, 238, 236, 0.1);
  --tone-accent-border: rgba(238, 238, 236, 0.22);

  --tone-border: #252522;
  --tone-border-subtle: rgba(240, 240, 236, 0.06);
  --tone-border-strong: #43423d;
  --tone-border-control: #696760;
  --tone-border-control-soft: color-mix(in srgb, var(--tone-border-control) 48%, var(--tone-border-strong));
  --tone-border-hover: #84827a;
  --tone-specular-top: inset 0 1px 0 rgba(255, 255, 255, 0.055);

  --tone-success-ink: #3ee2b4;
  --tone-success-soft: rgba(31, 168, 128, 0.14);
  --tone-success-border: rgba(41, 163, 131, 0.36);
  --diff-ins-word-bg: rgba(41, 195, 150, 0.36);
  --diff-ins-word-ink: #b8fae2;
  --diff-ins-word-ring: rgba(62, 226, 180, 0.45);
  --diff-ins-bar: #29a383;

  --tone-danger: #c6292e;
  --tone-danger-ink: #ff9592;
  --tone-danger-soft: rgba(229, 72, 77, 0.15);
  --tone-danger-border: rgba(229, 72, 77, 0.36);
  --diff-del-word-bg: rgba(239, 83, 90, 0.38);
  --diff-del-word-ink: #ffd6d5;
  --diff-del-word-ring: rgba(255, 149, 146, 0.48);
  --diff-del-bar: #e5484d;

  --diff-mod-row-bg: rgba(255, 197, 61, 0.08);
  --diff-mod-bar: #d99b18;

  --tone-shadow-xs: 0 1px 2px rgba(0, 0, 0, 0.28);
  --tone-shadow-sm: 0 2px 8px rgba(0, 0, 0, 0.36);
  --tone-shadow-card: 0 1px 2px rgba(0, 0, 0, 0.36), 0 6px 16px -4px rgba(0, 0, 0, 0.28);
  --tone-shadow-popover: 0 16px 38px -10px rgba(0, 0, 0, 0.62);
  --tone-input-trough: inset 0 1px 2px rgba(0, 0, 0, 0.3);
  --tone-shadow-input-focus: 0 0 0 3px color-mix(in srgb, var(--tone-accent) 22%, transparent);
  --tone-shadow-focus: 0 0 0 2px var(--tone-bg), 0 0 0 4px var(--tone-accent), 0 0 0 6px color-mix(in srgb, var(--tone-accent) 22%, transparent);
  --tone-bevel-primary: 0 1px 2px rgba(0, 0, 0, 0.34);

  --tone-glass-bar-bg: rgba(17, 17, 16, 0.84);
  --tone-glass-bar-border: var(--tone-rail);
  --tone-glass-bar-shadow: 0 1px 0 rgba(240, 240, 236, 0.05);

  --tone-glass-floating-bg: rgba(21, 21, 20, 0.8);
  --tone-glass-floating-fill: linear-gradient(180deg, rgba(255, 255, 255, 0.035) 0%, rgba(255, 255, 255, 0.008) 38%, rgba(255, 255, 255, 0) 100%);
  --tone-glass-floating-saturate: 145%;
  --tone-glass-floating-border: rgba(240, 240, 236, 0.14);
  --tone-glass-floating-shadow: inset 0 1px 0 0 rgba(255, 255, 255, 0.1), inset 0 0 0 1px rgba(255, 255, 255, 0.05), 0 20px 48px rgba(0, 0, 0, 0.38), 0 4px 12px rgba(0, 0, 0, 0.22);
  --tone-glass-specular: rgba(255, 255, 255, 0.24);
  --tone-glass-specular-mid: rgba(255, 255, 255, 0.06);
  --tone-glass-specular-bottom: rgba(255, 255, 255, 0.1);

  --tone-glass-pill-bg: rgba(44, 44, 41, 0.72);
  --tone-glass-pill-fill: linear-gradient(180deg, rgba(255, 255, 255, 0.09) 0%, rgba(255, 255, 255, 0.02) 48%, rgba(0, 0, 0, 0.14) 100%);
  --tone-glass-pill-border: rgba(240, 240, 236, 0.16);
  --tone-glass-pill-shadow: 0 8px 20px -6px rgba(0, 0, 0, 0.56), 0 2px 4px rgba(0, 0, 0, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.2);
}}

[data-tone-accent="terracotta"] {{ --tone-accent: #cc3a1d; --tone-accent-solid: #cc3a1d; --tone-accent-ink: #b83217; --tone-ink-on-accent: #ffffff; }}
[data-tone-mode="dark"][data-tone-accent="terracotta"] {{ --tone-accent: #e5593c; --tone-accent-solid: #d44426; --tone-accent-ink: #ff8c73; --tone-ink-on-accent: #ffffff; }}
[data-tone-accent="cobalt"] {{ --tone-accent: #0070cc; --tone-accent-solid: #0070cc; --tone-accent-ink: #005eb0; --tone-ink-on-accent: #ffffff; }}
[data-tone-mode="dark"][data-tone-accent="cobalt"] {{ --tone-accent: #3b9eff; --tone-accent-solid: #0070cc; --tone-accent-ink: #70b8ff; --tone-ink-on-accent: #ffffff; }}
[data-tone-accent="forest"] {{ --tone-accent: #1a7e64; --tone-accent-solid: #1a7e64; --tone-accent-ink: #156f57; --tone-ink-on-accent: #ffffff; }}
[data-tone-mode="dark"][data-tone-accent="forest"] {{ --tone-accent: #29a383; --tone-accent-solid: #1a7e64; --tone-accent-ink: #4cc3a3; --tone-ink-on-accent: #ffffff; }}

*, *::before, *::after {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; text-autospace: normal; text-spacing-trim: trim-start; }}
body {{
  margin: 0;
  font-family: var(--tone-font-sans);
  font-size: var(--tone-text-base);
  font-weight: 400;
  line-height: 1.78;
  background-color: var(--tone-bg);
  color: var(--tone-ink);
  font-synthesis-weight: none;
}}
::selection {{
  background: color-mix(in srgb, var(--tone-accent) 18%, transparent);
  color: var(--tone-ink);
}}
code {{
  font-family: var(--tone-font-mono);
  font-feature-settings: "zero" 1, "ss03" 1;
  letter-spacing: 0;
  text-autospace: no-autospace;
}}
.tone-tabular {{ font-variant-numeric: tabular-nums lining-nums; }}

/* Scrollbars */
.tone-no-scrollbar {{ scrollbar-width: none; -ms-overflow-style: none; }}
.tone-no-scrollbar::-webkit-scrollbar {{ display: none; }}
.tone-scrollbar {{ scrollbar-width: thin; scrollbar-color: transparent transparent; }}
.tone-scrollbar:hover {{ scrollbar-color: var(--tone-border-strong) transparent; }}
.tone-scrollbar::-webkit-scrollbar {{ width: 6px; height: 6px; }}
.tone-scrollbar::-webkit-scrollbar-track {{ background: transparent; }}
.tone-scrollbar::-webkit-scrollbar-thumb {{ background: transparent; border-radius: 9999px; }}
.tone-scrollbar:hover::-webkit-scrollbar-thumb {{ background: var(--tone-border-strong); }}

/* Tactile Press & Glass Primitives */
.tone-pressable {{
  transition:
    transform var(--tone-dur-press-out) var(--tone-ease-press-release),
    background-color var(--tone-dur-micro) var(--tone-ease-out),
    border-color var(--tone-dur-micro) var(--tone-ease-out),
    color var(--tone-dur-micro) var(--tone-ease-out),
    box-shadow var(--tone-dur-micro) var(--tone-ease-out),
    opacity var(--tone-dur-micro) var(--tone-ease-out);
}}
.tone-pressable:active:not(:disabled) {{
  transform: scale(0.98);
  transition-duration: var(--tone-dur-press-in);
  transition-timing-function: var(--tone-ease-out);
}}

.tone-glass-bar {{
  background-color: var(--tone-glass-bar-bg);
  border-bottom: 1px solid var(--tone-glass-bar-border);
  box-shadow: var(--tone-glass-bar-shadow);
  -webkit-backdrop-filter: blur(var(--tone-glass-bar-blur)) saturate(var(--tone-glass-bar-saturate));
  backdrop-filter: blur(var(--tone-glass-bar-blur)) saturate(var(--tone-glass-bar-saturate));
}}

.tone-glass-floating {{
  position: relative;
  isolation: isolate;
  background-color: var(--tone-glass-floating-bg);
  background-image: var(--tone-glass-floating-fill);
  border: 1px solid var(--tone-glass-floating-border);
  box-shadow: var(--tone-glass-floating-shadow);
  -webkit-backdrop-filter: blur(var(--tone-glass-floating-blur)) saturate(var(--tone-glass-floating-saturate));
  backdrop-filter: blur(var(--tone-glass-floating-blur)) saturate(var(--tone-glass-floating-saturate));
}}
.tone-glass-floating::before {{
  content: "";
  position: absolute;
  inset: 0;
  border-radius: inherit;
  padding: 1px;
  pointer-events: none;
  z-index: 2;
  background: linear-gradient(135deg, var(--tone-glass-specular) 0%, var(--tone-glass-specular-mid) 34%, transparent 54%, var(--tone-glass-specular-bottom) 100%);
  -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
  -webkit-mask-composite: xor;
  mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
  mask-composite: exclude;
}}

.tone-seg {{ display: inline-flex; align-items: center; gap: 2px; padding: 2px; }}
.tone-seg-item {{
  display: inline-flex; align-items: center; justify-content: center; gap: 5px;
  height: 32px; padding: 0 12px;
  border: 1px solid transparent; border-radius: var(--tone-radius-pill); corner-shape: round;
  background: transparent; color: var(--tone-ink-secondary);
  font-family: var(--tone-font-sans); font-size: var(--tone-text-sm); font-weight: 500;
  text-decoration: none; cursor: pointer; white-space: nowrap; user-select: none;
}}
@media (hover: hover) {{
  .tone-seg-item:hover:not([data-active="true"]) {{ color: var(--tone-ink); background-color: var(--tone-bg-hover); }}
}}
.tone-seg-item[data-active="true"] {{
  color: var(--tone-ink);
  background-color: var(--tone-glass-pill-bg);
  background-image: var(--tone-glass-pill-fill);
  border-color: var(--tone-glass-pill-border);
  box-shadow: var(--tone-glass-pill-shadow);
  -webkit-backdrop-filter: blur(6px) saturate(165%);
  backdrop-filter: blur(6px) saturate(165%);
}}

.tone-btn {{
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  height: 34px; padding: 0 14px;
  border: 1px solid transparent; border-radius: var(--tone-radius-md); corner-shape: var(--tone-corner-shape);
  font-family: var(--tone-font-sans); font-size: var(--tone-text-sm); font-weight: 500; line-height: 1.25;
  cursor: pointer; white-space: nowrap; user-select: none;
  background-color: var(--tone-primary); color: var(--tone-ink-on-primary); box-shadow: var(--tone-bevel-primary);
}}
.tone-btn:focus-visible {{ outline: none; box-shadow: var(--tone-shadow-focus); }}
@media (hover: hover) {{
  .tone-btn[data-variant="primary"]:hover {{ background-color: var(--tone-primary-hover); }}
}}
.tone-btn[data-variant="secondary"] {{
  background-color: var(--tone-bg-surface); color: var(--tone-ink);
  border-color: var(--tone-border-strong); box-shadow: var(--tone-shadow-xs);
}}
@media (hover: hover) {{
  .tone-btn[data-variant="secondary"]:hover {{ background-color: var(--tone-bg-hover); border-color: var(--tone-border-control); }}
}}
.tone-glass-floating .tone-btn[data-variant="secondary"] {{
  background-color: var(--tone-bg-subtle); border-color: var(--tone-border); box-shadow: none;
}}
.tone-btn[data-variant="ghost"] {{ background-color: transparent; color: var(--tone-ink-secondary); box-shadow: none; }}
@media (hover: hover) {{
  .tone-btn[data-variant="ghost"]:hover {{ background-color: var(--tone-bg-hover); color: var(--tone-ink); }}
}}
.tone-btn[data-size="icon"] {{ width: 32px; height: 32px; padding: 0; }}

.tone-field {{
  border: 1px solid var(--tone-border-control-soft);
  border-radius: var(--tone-radius-md); corner-shape: var(--tone-corner-shape);
  background-color: var(--tone-bg-input); color: var(--tone-ink);
  box-shadow: var(--tone-input-trough); font-family: var(--tone-font-sans);
  transition: border-color var(--tone-dur-micro) var(--tone-ease-out), box-shadow var(--tone-dur-micro) var(--tone-ease-out);
}}
.tone-field:hover {{ border-color: var(--tone-border-control); }}
.tone-field:focus {{ outline: none; border-color: var(--tone-accent); box-shadow: var(--tone-shadow-input-focus); }}

.tone-switch-wrap {{
  display: inline-flex; align-items: center; gap: 8px;
  cursor: pointer; user-select: none; font-size: var(--tone-text-sm); color: var(--tone-ink-secondary);
}}
.tone-switch {{
  position: relative; display: inline-flex; align-items: center;
  width: 40px; height: 22px; padding: 2px; border: 0;
  border-radius: var(--tone-radius-pill); corner-shape: round;
  background-color: var(--tone-switch-track);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--tone-border-control) 40%, transparent), var(--tone-input-trough);
  cursor: pointer; transition: background-color var(--tone-dur-control) var(--tone-ease-out);
}}
.tone-switch[aria-checked="true"] {{ background-color: var(--tone-accent-solid); box-shadow: none; }}
.tone-switch:focus-visible {{ outline: none; box-shadow: var(--tone-shadow-focus); }}
.tone-switch-thumb {{
  display: block; width: 18px; height: 18px; border-radius: var(--tone-radius-pill); corner-shape: round;
  background-color: #ffffff;
  box-shadow: 0 1px 3px rgba(26, 26, 23, 0.22), 0 0.5px 1px rgba(26, 26, 23, 0.1);
  transform: translate3d(0, 0, 0); transition: transform 320ms var(--tone-ease-press-release);
}}
[data-tone-mode="dark"] .tone-switch[aria-checked="true"] .tone-switch-thumb {{ background-color: var(--tone-ink-on-accent); }}
.tone-switch[aria-checked="true"] .tone-switch-thumb {{ transform: translate3d(18px, 0, 0); }}

/* Layout Shell */
.shell {{ display: flex; min-height: 100vh; }}
aside.sidebar {{
  width: 252px; flex-shrink: 0; position: sticky; top: 0; height: 100vh;
  display: flex; flex-direction: column;
  background-color: var(--tone-bg-sidebar); border-right: 1px solid var(--tone-border);
}}
.sb-brand {{ display: flex; align-items: center; gap: 10px; padding: 18px 18px 14px; }}
.sb-brand-title {{ font-size: var(--tone-text-base); font-weight: 600; color: var(--tone-ink); line-height: 1.25; }}
.sb-brand-ver {{ font-family: var(--tone-font-mono); font-size: var(--tone-text-xs); color: var(--tone-ink-muted); margin-top: 2px; }}

.sb-summary {{
  display: flex; align-items: center; gap: 12px; margin: 0 14px 12px; padding: 10px 12px;
  border-radius: var(--tone-radius-md); corner-shape: var(--tone-corner-shape);
  background-color: var(--tone-bg-surface); border: 1px solid var(--tone-border);
  box-shadow: var(--tone-shadow-xs), var(--tone-specular-top);
  font-size: var(--tone-text-xs); color: var(--tone-ink-muted);
}}
.sb-summary-val {{ font-weight: 600; color: var(--tone-ink); }}
.sb-nav {{ flex: 1; overflow-y: auto; padding: 4px 10px 16px; }}
.nav-item {{
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 7px 10px; margin-bottom: 2px;
  border-radius: var(--tone-radius-md); corner-shape: var(--tone-corner-shape);
  text-decoration: none; color: var(--tone-ink-secondary);
  font-size: var(--tone-text-caption); font-weight: 400;
  transition: background-color var(--tone-dur-micro) var(--tone-ease-out), color var(--tone-dur-micro) var(--tone-ease-out);
}}
@media (hover: hover) {{
  .nav-item:hover {{ background-color: var(--tone-bg-hover); color: var(--tone-ink); }}
}}
.nav-item.active {{ background-color: var(--tone-bg-selected); color: var(--tone-ink); font-weight: 500; }}
.nav-title {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.nav-right {{ display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0; font-size: var(--tone-text-xs); }}
.nav-stat {{ display: inline-flex; align-items: center; gap: 5px; }}
.stat-delta {{ font-size: var(--tone-text-xs); font-weight: 500; }}
.stat-add {{ color: var(--tone-success-ink); }}
.stat-del {{ color: var(--tone-danger-ink); }}
.stat-muted {{ color: var(--tone-ink-faint); font-size: var(--tone-text-xs); }}
.nav-annot-cnt {{
  display: inline-flex; align-items: center; gap: 3px; padding: 1px 7px;
  border-radius: var(--tone-radius-pill); background-color: var(--tone-bg-surface);
  border: 1px solid var(--tone-border-strong); color: var(--tone-ink); font-size: var(--tone-text-xs); font-weight: 500;
}}

.sb-footer {{
  padding: 12px 14px; border-top: 1px solid var(--tone-border);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}}
.accent-dots {{ display: inline-flex; align-items: center; gap: 6px; }}
.accent-dot {{
  width: 18px; height: 18px; border-radius: var(--tone-radius-pill); corner-shape: round;
  border: 1.5px solid transparent; padding: 2px; background: transparent; cursor: pointer;
  display: inline-flex; align-items: center; justify-content: center;
}}
.accent-dot span {{ width: 10px; height: 10px; border-radius: var(--tone-radius-pill); display: block; }}
.accent-dot[data-active="true"] {{ border-color: var(--tone-ink); }}

/* Main Column */
.main-col {{ flex: 1; min-width: 0; display: flex; flex-direction: column; }}
.topbar {{
  position: sticky; top: 0; z-index: var(--tone-z-header);
  padding: 10px clamp(18px, 2.5vw, 32px);
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
}}
.tb-group {{ display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
.tb-divider {{ width: 1px; height: 18px; background-color: var(--tone-border); margin: 0 2px; }}
select.vsel {{ height: 32px; padding: 0 10px; font-size: var(--tone-text-sm); cursor: pointer; }}
.arrow-sep {{ display: inline-flex; color: var(--tone-ink-faint); }}

.stage-grid {{
  display: flex;
  align-items: flex-start;
  gap: 20px;
  width: 100%;
  max-width: 1620px;
  margin: 0 auto;
  padding: 24px clamp(16px, 2vw, 28px) 96px;
}}
.content-well {{ flex: 1; min-width: 0; }}
aside.margin-rail {{
  width: 288px;
  flex-shrink: 0;
  position: relative;
  min-height: 200px;
  transition: width 200ms var(--tone-ease-out), opacity 180ms var(--tone-ease-out);
}}
aside.margin-rail.empty {{
  width: 0;
  min-height: 0;
  margin-left: -20px;
  overflow: hidden;
  opacity: 0;
  pointer-events: none;
}}
@media (max-width: 1180px) {{
  aside.margin-rail {{ display: none; }}
}}

/* Chapter Card */
.tone-card {{
  background-color: var(--tone-bg-card); border: 1px solid var(--tone-border);
  border-radius: var(--tone-radius-lg); corner-shape: var(--tone-corner-shape);
  box-shadow: var(--tone-shadow-card), var(--tone-specular-top);
}}
.chap {{ padding: 22px 26px 24px; margin-bottom: 24px; scroll-margin-top: 76px; }}
.chap-hdr {{
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
  padding-bottom: 14px; margin-bottom: 16px; border-bottom: 1px solid var(--tone-border);
}}
.chap-hdr-left {{ display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }}
.chap-title {{ margin: 0; font-size: var(--tone-text-xl); font-weight: 600; color: var(--tone-ink); line-height: 1.3; }}
.chap-file {{ display: inline-flex; align-items: center; gap: 5px; font-size: var(--tone-text-xs); color: var(--tone-ink-muted); }}
.chap-hdr-right {{ display: inline-flex; align-items: center; gap: 8px; }}
.meta-chip {{
  display: inline-flex; align-items: center; padding: 2px 8px; border-radius: var(--tone-radius-pill);
  background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border);
  color: var(--tone-ink-secondary); font-size: var(--tone-text-xs); font-weight: 500;
}}

/* Prose & Typography */
.block-wrap {{ margin-bottom: 6px; }}
.para {{
  position: relative; padding: 8px 76px 8px 12px;
  border-radius: var(--tone-radius-md); corner-shape: var(--tone-corner-shape);
  word-break: break-word; font-size: var(--tone-text-base); color: var(--tone-ink);
  transition: background-color var(--tone-dur-micro) var(--tone-ease-out);
}}
.para.kind-eq {{ background: transparent; color: var(--tone-ink-secondary); }}
.para.kind-mod {{ background-color: var(--diff-mod-row-bg); box-shadow: inset 3px 0 0 var(--diff-mod-bar); padding-left: 15px; }}
.para.kind-ins {{ background-color: var(--tone-success-soft); box-shadow: inset 3px 0 0 var(--diff-ins-bar); padding-left: 15px; }}
.para.kind-del {{ background-color: var(--tone-danger-soft); box-shadow: inset 3px 0 0 var(--diff-del-bar); padding-left: 15px; }}
.para.role-table {{ padding-right: 12px; }}
.para.role-table .note-trigger {{ top: -6px; right: 6px; }}
.clean-para {{ padding: 6px 76px 6px 8px; color: var(--tone-ink); }}
.clean-para.role-table {{ padding-right: 8px; }}

.md-h1 {{ font-size: 20px; font-weight: 600; color: var(--tone-ink); margin: 4px 0 4px; line-height: 1.35; }}
.md-h2 {{ font-size: 17px; font-weight: 600; color: var(--tone-ink); margin: 12px 0 2px; line-height: 1.4; }}
.md-h3 {{ font-size: 15px; font-weight: 600; color: var(--tone-ink); margin: 8px 0 2px; line-height: 1.45; }}
.md-hr {{ border: 0; border-top: 1px solid var(--tone-border); margin: 10px 0; }}
.md-strong {{ font-weight: 600; color: var(--tone-ink); }}
.md-code {{
  font-size: 13px; padding: 1px 6px;
  border-radius: var(--tone-radius-sm);
  background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border);
  color: var(--tone-ink);
}}
.md-cite {{
  font-family: var(--tone-font-mono);
  font-size: 12px;
  color: var(--tone-ink-muted);
  background-color: var(--tone-bg-subtle);
  border: 1px solid var(--tone-border);
  padding: 0 5px;
  margin: 0 1px;
  border-radius: 5px;
  white-space: nowrap;
}}

/* Display Math Blocks (KaTeX) */
.md-math {{
  padding: 12px 16px;
  margin: 6px 0;
  border-radius: var(--tone-radius-md);
  background-color: var(--tone-bg-subtle);
  border: 1px solid var(--tone-border);
  overflow-x: auto;
  text-align: center;
}}
.md-math.math-del {{
  background-color: var(--tone-danger-soft);
  border-color: var(--tone-danger-border);
}}
.md-math.math-ins {{
  background-color: var(--tone-success-soft);
  border-color: var(--tone-success-border);
}}
.katex {{ font-size: 1.04em; color: inherit; }}
.katex-display {{ margin: 0.3em 0; overflow-x: auto; overflow-y: hidden; }}

/* Parsed Academic Markdown Tables (Tone UI Horizontal-Hairline Surface, Zero Vertical Lines) */
.md-table-wrap {{
  width: 100%;
  overflow-x: auto;
  margin: 6px 0;
  border-radius: var(--tone-radius-md);
  border: 1px solid var(--tone-border);
  background-color: var(--tone-bg-surface);
}}
table.md-table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  line-height: 1.55;
  font-variant-numeric: tabular-nums lining-nums;
}}
table.md-table th {{
  padding: 9px 11px;
  font-weight: 600;
  color: var(--tone-ink);
  background-color: var(--tone-bg-subtle);
  border-bottom: 1px solid var(--tone-border-strong);
  white-space: normal;
  word-break: break-word;
}}
table.md-table td {{
  padding: 8px 11px;
  color: var(--tone-ink-secondary);
  border-bottom: 1px solid var(--tone-border-subtle);
  vertical-align: top;
  white-space: normal;
  word-break: break-word;
}}
table.md-table tbody tr:last-child td {{ border-bottom: 0; }}
table.md-table.tbl-del td, table.md-table.tbl-del th {{ background-color: var(--tone-danger-soft); color: var(--diff-del-word-ink); }}
table.md-table.tbl-ins td, table.md-table.tbl-ins th {{ background-color: var(--tone-success-soft); color: var(--diff-ins-word-ink); }}
table.md-table tr.tr-ins td {{ background-color: var(--tone-success-soft); }}
table.md-table tr.tr-del td {{ background-color: var(--tone-danger-soft); }}
table.md-table tr.tr-mod td.td-mod {{ background-color: var(--diff-mod-row-bg); }}
table.md-table td.td-del, table.md-table th.td-del {{ background-color: var(--tone-danger-soft); }}
table.md-table td.td-ins, table.md-table th.td-ins {{ background-color: var(--tone-success-soft); }}

/* Compact table sizing inside 50%-width SBS cells */
table.sbs table.md-table {{ font-size: 12.5px; line-height: 1.48; }}
table.sbs table.md-table th, table.sbs table.md-table td {{ padding: 6px 8px; }}
table.sbs td.cell-table-full {{ padding: 10px 6px; }}

/* Hover-Reveal Note Trigger */
.note-trigger {{
  position: absolute; top: 7px; right: 8px;
  display: inline-flex; align-items: center; gap: 4px;
  height: 26px; padding: 0 9px;
  border-radius: var(--tone-radius-sm); corner-shape: var(--tone-corner-shape);
  border: 1px solid var(--tone-border-strong); background-color: var(--tone-bg-surface);
  color: var(--tone-ink-secondary); font-family: var(--tone-font-sans);
  font-size: var(--tone-text-xs); font-weight: 500; cursor: pointer; opacity: 0;
  box-shadow: var(--tone-shadow-xs); z-index: 3;
}}
.para:hover .note-trigger, .sbs-cell:hover .note-trigger, .note-trigger:focus-visible {{ opacity: 1; }}
@media (hover: none), (pointer: coarse) {{ .note-trigger {{ opacity: 0.72; }} }}
.note-trigger:hover {{ border-color: var(--tone-border-control); color: var(--tone-ink); background-color: var(--tone-bg-hover); }}
.note-trigger:focus-visible {{ outline: none; box-shadow: var(--tone-shadow-focus); }}

/* High-Contrast Word-Level Diff Tokens */
del.diff-del {{
  background-color: var(--diff-del-word-bg);
  color: var(--diff-del-word-ink);
  box-shadow: inset 0 0 0 1px var(--diff-del-word-ring);
  text-decoration: line-through;
  text-decoration-thickness: 1.5px;
  padding: 1px 4px;
  margin: 0 1px;
  border-radius: 4px;
}}
ins.diff-ins {{
  background-color: var(--diff-ins-word-bg);
  color: var(--diff-ins-word-ink);
  box-shadow: inset 0 0 0 1px var(--diff-ins-word-ring);
  text-decoration: none;
  font-weight: 500;
  padding: 1px 4px;
  margin: 0 1px;
  border-radius: 4px;
}}

/* Side-by-Side Outer Comparison Table */
table.sbs {{ width: 100%; border-collapse: collapse; table-layout: fixed; }}
table.sbs > thead > tr > th {{
  text-align: left; font-size: var(--tone-text-sm); font-weight: 500;
  color: var(--tone-ink-secondary); padding: 8px 14px 10px;
  border-bottom: 1px solid var(--tone-border-strong); width: 50%;
}}
table.sbs > tbody > tr > td {{
  vertical-align: top; padding: 11px 14px;
  border-bottom: 1px solid var(--tone-border-subtle);
  font-size: var(--tone-text-caption); line-height: 1.76;
  word-break: break-word; color: var(--tone-ink-secondary);
}}
table.sbs > tbody > tr:last-child > td {{ border-bottom: 0; }}
table.sbs > tbody > tr > td:first-child:not([colspan]) {{ padding-right: 18px; }}
table.sbs > tbody > tr > td:last-child:not([colspan]) {{ padding-left: 18px; }}
.sbs-cell {{ position: relative; padding-right: 68px; min-height: 24px; }}
.sbs-row.role-table .sbs-cell, .sbs-row.role-table-full .sbs-cell {{ padding-right: 0; }}
.sbs-row.role-table .note-trigger, .sbs-row.role-table-full .note-trigger {{ top: -4px; right: 4px; }}
table.sbs > tbody > tr > td.cell-mod-old {{ background-color: var(--tone-danger-soft); box-shadow: inset 3px 0 0 var(--diff-del-bar); color: var(--tone-ink); }}
table.sbs > tbody > tr > td.cell-mod-new {{ background-color: var(--tone-success-soft); box-shadow: inset 3px 0 0 var(--diff-ins-bar); color: var(--tone-ink); }}
table.sbs > tbody > tr > td.cell-del {{ background-color: var(--tone-danger-soft); box-shadow: inset 3px 0 0 var(--diff-del-bar); color: var(--tone-ink); }}
table.sbs > tbody > tr > td.cell-ins {{ background-color: var(--tone-success-soft); box-shadow: inset 3px 0 0 var(--diff-ins-bar); color: var(--tone-ink); }}
table.sbs > tbody > tr > td.cell-empty {{ background-color: var(--tone-bg-subtle); }}

/* Changes-Only Filter */
body.only-changes [data-kind="eq"] {{ display: none !important; }}
body.only-changes .chap[data-changed="0"] {{ display: none !important; }}
body.only-changes .nav-item[data-changed="0"] {{ opacity: 0.48; }}

/* Right-Margin Floating Annotation Card (Google Docs / Tone UI Style — Never Expands Document Flow) */
.margin-card {{
  position: absolute;
  left: 0;
  right: 0;
  padding: 11px 13px;
  background-color: var(--tone-bg-card);
  border: 1px solid var(--tone-border);
  border-radius: var(--tone-radius-md);
  corner-shape: var(--tone-corner-shape);
  box-shadow: var(--tone-shadow-card), var(--tone-specular-top);
  font-size: var(--tone-text-sm);
  color: var(--tone-ink);
  white-space: normal;
  cursor: pointer;
  transition:
    top 180ms var(--tone-ease-out),
    border-color var(--tone-dur-micro) var(--tone-ease-out),
    box-shadow var(--tone-dur-micro) var(--tone-ease-out),
    transform var(--tone-dur-micro) var(--tone-ease-out);
}}
.margin-card::before {{
  content: "";
  position: absolute;
  left: -14px;
  top: 18px;
  width: 14px;
  height: 1px;
  background-color: var(--tone-border-strong);
  opacity: 0.65;
  transition: background-color var(--tone-dur-micro) var(--tone-ease-out), opacity var(--tone-dur-micro) var(--tone-ease-out);
}}
.margin-card:hover,
.margin-card.active {{
  border-color: var(--tone-border-control);
  box-shadow: var(--tone-shadow-sm), var(--tone-specular-top);
  transform: translateX(-2px);
  z-index: 4;
}}
.margin-card:hover::before,
.margin-card.active::before {{
  background-color: var(--tone-accent);
  opacity: 1;
}}
.annot-linked {{
  box-shadow: inset 0 0 0 1.5px var(--tone-accent) !important;
  border-radius: var(--tone-radius-sm);
}}
.has-annot-dot {{
  position: absolute;
  top: 10px;
  right: 8px;
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 1px 6px;
  border-radius: var(--tone-radius-pill);
  background-color: var(--tone-bg-subtle);
  border: 1px solid var(--tone-border-strong);
  color: var(--tone-ink-secondary);
  font-size: 12px;
  font-weight: 500;
  line-height: 1.4;
  pointer-events: none;
  transition: opacity var(--tone-dur-micro) var(--tone-ease-out);
}}
.para:hover .has-annot-dot,
.sbs-cell:hover .has-annot-dot {{ opacity: 0; }}
.annot-hdr {{ display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 6px; }}
.annot-hdr-left {{ display: inline-flex; align-items: center; gap: 6px; min-width: 0; color: var(--tone-ink); font-weight: 500; }}
.annot-tag {{
  display: inline-flex; align-items: center; padding: 1px 7px; border-radius: var(--tone-radius-pill);
  background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border);
  color: var(--tone-ink-secondary); font-size: var(--tone-text-xs); font-weight: 500; white-space: nowrap;
}}
.annot-meta {{ font-size: var(--tone-text-xs); color: var(--tone-ink-faint); white-space: nowrap; }}
.annot-actions {{ display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; }}
.annot-act-btn {{
  border: 0; background: transparent; padding: 2px 5px; font-family: var(--tone-font-sans);
  font-size: var(--tone-text-xs); font-weight: 500; color: var(--tone-ink-muted); cursor: pointer; border-radius: var(--tone-radius-sm);
}}
.annot-act-btn:hover {{ color: var(--tone-ink); background-color: var(--tone-bg-hover); }}
.annot-act-btn.del:hover {{ color: var(--tone-danger-ink); }}
.annot-quote {{
  font-size: var(--tone-text-xs); color: var(--tone-ink-muted);
  background-color: var(--tone-bg-subtle); border-left: 2px solid var(--tone-border-control);
  padding: 4px 8px; border-radius: 0 var(--tone-radius-sm) var(--tone-radius-sm) 0;
  margin-bottom: 6px; line-height: 1.5;
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
}}
.annot-text {{ white-space: pre-wrap; word-break: break-word; color: var(--tone-ink); line-height: 1.55; font-size: 13.5px; }}

/* Overlays */
#sel-bubble {{
  position: fixed; z-index: var(--tone-z-popover); display: none;
  align-items: center; gap: 6px; height: 34px; padding: 0 14px;
  border-radius: var(--tone-radius-pill); corner-shape: round;
  color: var(--tone-ink); font-size: var(--tone-text-sm); font-weight: 500; cursor: pointer; user-select: none;
}}
.modal-scrim {{
  position: fixed; inset: 0; z-index: var(--tone-z-modal);
  background-color: var(--tone-scrim); display: none; align-items: center; justify-content: center; padding: 20px;
}}
.modal-panel {{ width: 540px; max-width: 100%; border-radius: var(--tone-radius-xl); corner-shape: var(--tone-corner-shape); padding: 22px 24px; }}
.modal-hdr {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 14px; }}
.modal-hdr h3 {{ margin: 0; font-size: var(--tone-text-lg); font-weight: 600; color: var(--tone-ink); }}
.tag-row {{ display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 12px; }}
.tag-chip {{
  height: 28px; padding: 0 11px; border-radius: var(--tone-radius-pill); corner-shape: round;
  border: 1px solid var(--tone-border-strong); background-color: var(--tone-bg-surface);
  color: var(--tone-ink-secondary); font-family: var(--tone-font-sans); font-size: var(--tone-text-xs); font-weight: 500; cursor: pointer;
}}
.tag-chip[data-active="true"] {{ background-color: var(--tone-primary); border-color: var(--tone-primary); color: var(--tone-ink-on-primary); }}
textarea#note-input {{ width: 100%; min-height: 112px; padding: 12px 14px; font-size: var(--tone-text-caption); line-height: 1.65; resize: vertical; }}
.modal-foot {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 14px; }}
.kbd-hint {{ display: inline-flex; align-items: center; gap: 4px; font-size: var(--tone-text-xs); color: var(--tone-ink-muted); }}
kbd {{
  font-family: var(--tone-font-mono); font-size: 12px; padding: 1px 6px;
  border-radius: var(--tone-radius-sm); border: 1px solid var(--tone-border-strong);
  background-color: var(--tone-bg-subtle); color: var(--tone-ink-secondary);
}}

.drawer-scrim {{
  position: fixed; inset: 0; z-index: var(--tone-z-modal);
  background-color: var(--tone-scrim); opacity: 0; pointer-events: none;
  transition: opacity 220ms var(--tone-ease-out);
}}
.drawer-scrim.open {{ opacity: 1; pointer-events: auto; }}
.drawer {{
  position: fixed; top: 12px; right: 12px; bottom: 12px; width: 400px; max-width: calc(100vw - 24px);
  z-index: calc(var(--tone-z-modal) + 1); border-radius: var(--tone-radius-xl); corner-shape: var(--tone-corner-shape);
  display: flex; flex-direction: column;
  transform: translate3d(calc(100% + 24px), 0, 0); transition: transform var(--tone-dur-sheet) var(--tone-ease-drawer);
}}
.drawer.open {{ transform: translate3d(0, 0, 0); }}
.drawer-hdr {{ padding: 16px 18px; border-bottom: 1px solid var(--tone-border); display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.drawer-title {{ font-size: var(--tone-text-base); font-weight: 600; color: var(--tone-ink); }}
.drawer-body {{ flex: 1; overflow-y: auto; padding: 14px 16px; }}
.drawer-item {{
  padding: 12px 14px; background-color: var(--tone-bg-subtle); border: 1px solid var(--tone-border);
  border-radius: var(--tone-radius-md); corner-shape: var(--tone-corner-shape); margin-bottom: 10px;
  cursor: pointer; font-size: var(--tone-text-sm);
  transition: border-color var(--tone-dur-micro) var(--tone-ease-out), background-color var(--tone-dur-micro) var(--tone-ease-out);
}}
.drawer-item:hover {{ border-color: var(--tone-border-control); background-color: var(--tone-bg-surface); }}
.empty-well {{
  padding: 28px 18px; border-radius: var(--tone-radius-lg); corner-shape: var(--tone-corner-shape);
  background-color: var(--tone-bg-subtle); color: var(--tone-ink-muted); font-size: var(--tone-text-sm); text-align: center; line-height: 1.65;
}}

.toast {{
  position: fixed; right: 22px; bottom: 22px; z-index: var(--tone-z-toast);
  display: inline-flex; align-items: center; gap: 7px; padding: 10px 16px;
  border-radius: var(--tone-radius-pill); corner-shape: round;
  font-size: var(--tone-text-sm); font-weight: 500; color: var(--tone-ink);
  opacity: 0; transform: translate3d(0, 10px, 0); pointer-events: none;
  transition: opacity 180ms var(--tone-ease-out), transform 220ms var(--tone-ease-out);
}}
.toast.show {{ opacity: 1; transform: translate3d(0, 0, 0); }}

@media (max-width: 960px) {{ aside.sidebar {{ display: none; }} }}
@media (prefers-reduced-motion: reduce) {{ *, *::before, *::after {{ transition-duration: 0.01ms !important; scroll-behavior: auto !important; }} }}
</style>
</head>
<body>
<div class="shell">
  <aside class="sidebar">
    <div class="sb-brand">
      {TONE_EMBLEM}
      <div>
        <div class="sb-brand-title">{html.escape(doc_title)}</div>
        <div class="sb-brand-ver">{base_v} → {target_v}</div>
      </div>
    </div>

    <div class="sb-summary tone-tabular">
      <span><span class="sb-summary-val">{sum_ch_changed}</span> 章变动</span>
      <span class="stat-add">+{sum_add}</span>
      <span class="stat-del">−{sum_del}</span>
    </div>

    <nav class="sb-nav tone-no-scrollbar" id="sb-nav">
      {"".join(nav_items)}
    </nav>

    <div class="sb-footer">
      <div class="accent-dots" role="group" aria-label="主题色">
        <button class="accent-dot" data-accent="obsidian" onclick="setAccent('obsidian')" title="墨黑 Obsidian"><span style="background:#1a1a17"></span></button>
        <button class="accent-dot" data-accent="terracotta" onclick="setAccent('terracotta')" title="陶土 Terracotta"><span style="background:#cc3a1d"></span></button>
        <button class="accent-dot" data-accent="cobalt" onclick="setAccent('cobalt')" title="钴蓝 Cobalt"><span style="background:#0070cc"></span></button>
        <button class="accent-dot" data-accent="forest" onclick="setAccent('forest')" title="松林 Forest"><span style="background:#1a7e64"></span></button>
      </div>
      <button class="tone-btn tone-pressable" data-variant="ghost" data-size="icon" id="mode-toggle" onclick="toggleTheme()" title="切换亮/暗色">
        <span id="icon-theme">{ICON_MOON}</span>
      </button>
    </div>
  </aside>

  <div class="main-col">
    <header class="topbar tone-glass-bar">
      <div class="tb-group">
        <div class="tone-seg" role="navigation" aria-label="快捷版本对">
          {"".join(quick_pairs)}
        </div>
        <span class="tb-divider"></span>
        <select id="sel-base" class="tone-field vsel" onchange="goCompare()" aria-label="基准版本">{base_opts}</select>
        <span class="arrow-sep">{ICON_ARROW}</span>
        <select id="sel-target" class="tone-field vsel" onchange="goCompare()" aria-label="目标版本">{target_opts}</select>
      </div>

      <div class="tb-group">
        <div class="tone-seg" role="tablist" aria-label="阅读模式">
          <button class="tone-seg-item tone-pressable" type="button" id="btn-sbs" onclick="setMode('sbs')">并排对照</button>
          <button class="tone-seg-item tone-pressable" type="button" id="btn-inline" onclick="setMode('inline')">行内修订</button>
          <button class="tone-seg-item tone-pressable" type="button" id="btn-clean" onclick="setMode('clean')">纯净 {target_v}</button>
        </div>
        <span class="tb-divider"></span>
        <label class="tone-switch-wrap">
          <button type="button" role="switch" aria-checked="false" id="sw-changes" class="tone-switch" onclick="toggleOnlyChanges()">
            <span class="tone-switch-thumb"></span>
          </button>
          <span>仅看改动</span>
        </label>
        <button class="tone-btn tone-pressable" type="button" data-variant="secondary" onclick="toggleDrawer()">
          {ICON_MSG}
          <span>批注</span>
          <span class="tone-tabular" id="total-cnt">0</span>
        </button>
      </div>
    </header>

    <div class="stage-grid">
      <main class="content-well" id="content-well">
        {"".join(sec_html)}
      </main>
      <aside class="margin-rail empty" id="margin-rail" aria-label="右侧边栏批注"></aside>
    </div>
  </div>
</div>

<div id="sel-bubble" class="tone-glass-floating tone-pressable">{ICON_MSG}<span>批注选中</span></div>

<div id="modal-bg" class="modal-scrim" onclick="if(event.target===this) closeComposer()">
  <div class="modal-panel tone-glass-floating" role="dialog" aria-modal="true" aria-labelledby="modal-title">
    <div class="modal-hdr">
      <h3 id="modal-title">添加批注</h3>
      <button class="tone-btn tone-pressable" type="button" data-variant="ghost" data-size="icon" onclick="closeComposer()" aria-label="关闭">{ICON_CLOSE}</button>
    </div>
    <div id="modal-quote" class="annot-quote" style="display:none;"></div>
    <div class="tag-row" id="tag-row">
      <button type="button" class="tag-chip tone-pressable" data-tag="意见/建议" data-active="true">意见/建议</button>
      <button type="button" class="tag-chip tone-pressable" data-tag="改回原版">改回原版</button>
      <button type="button" class="tag-chip tone-pressable" data-tag="写法不顺">写法不顺</button>
      <button type="button" class="tag-chip tone-pressable" data-tag="逻辑存疑">逻辑存疑</button>
      <button type="button" class="tag-chip tone-pressable" data-tag="太啰嗦/删减">太啰嗦/删减</button>
      <button type="button" class="tag-chip tone-pressable" data-tag="需要补充">需要补充</button>
    </div>
    <textarea id="note-input" class="tone-field" placeholder="写下修改意见或批注..."></textarea>
    <div class="modal-foot">
      <span class="kbd-hint"><kbd>⌘</kbd><kbd>↵</kbd><span>保存</span></span>
      <div class="tb-group">
        <button class="tone-btn tone-pressable" type="button" data-variant="secondary" onclick="closeComposer()">取消</button>
        <button class="tone-btn tone-pressable" type="button" data-variant="primary" onclick="submitNote()">保存批注</button>
      </div>
    </div>
  </div>
</div>

<div id="drawer-scrim" class="drawer-scrim" onclick="toggleDrawer(false)"></div>
<aside id="drawer" class="drawer tone-glass-floating" aria-label="批注列表">
  <div class="drawer-hdr">
    <span class="drawer-title">批注列表</span>
    <button class="tone-btn tone-pressable" type="button" data-variant="ghost" data-size="icon" onclick="toggleDrawer(false)" aria-label="关闭">{ICON_CLOSE}</button>
  </div>
  <div id="drawer-body" class="drawer-body tone-scrollbar"></div>
</aside>

<div id="toast" class="toast tone-glass-floating">{ICON_CHECK}<span id="toast-msg">已保存</span></div>

<script>
const META = {meta_json};
const TARGET_V = "{target_v}";
const ICON_SUN = `{ICON_SUN}`;
const ICON_MOON = `{ICON_MOON}`;
const ICON_MSG = `{ICON_MSG}`;
let ANNOTATIONS = [];
let activePid = null;
let activeQuote = "";
let editingId = null;
let selectedTag = "意见/建议";
let toastTimer = null;

function showToast(msg) {{
  const t = document.getElementById('toast');
  document.getElementById('toast-msg').textContent = msg;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 2000);
}}

function syncThemeUI() {{
  const m = document.documentElement.getAttribute('data-tone-mode') || 'light';
  const a = document.documentElement.getAttribute('data-tone-accent') || 'obsidian';
  document.documentElement.classList.toggle('dark', m === 'dark');
  document.getElementById('icon-theme').innerHTML = m === 'dark' ? ICON_SUN : ICON_MOON;
  document.querySelectorAll('.accent-dot').forEach(el => {{
    el.setAttribute('data-active', el.dataset.accent === a ? 'true' : 'false');
  }});
}}

function toggleTheme() {{
  const cur = document.documentElement.getAttribute('data-tone-mode') || 'light';
  const next = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-tone-mode', next);
  localStorage.setItem('tone_review_mode', next);
  syncThemeUI();
}}

function setAccent(a) {{
  document.documentElement.setAttribute('data-tone-accent', a);
  localStorage.setItem('tone_review_accent', a);
  syncThemeUI();
}}

function goCompare() {{
  const b = document.getElementById('sel-base').value;
  const t = document.getElementById('sel-target').value;
  window.location.href = `/?base=${{encodeURIComponent(b)}}&target=${{encodeURIComponent(t)}}`;
}}

function setMode(mode) {{
  localStorage.setItem('prs_diff_mode', mode);
  ['sbs', 'inline', 'clean'].forEach(m => {{
    const el = document.getElementById('btn-' + m);
    if (el) el.setAttribute('data-active', m === mode ? 'true' : 'false');
  }});
  document.querySelectorAll('.view-sbs').forEach(d => d.style.display = mode === 'sbs' ? 'block' : 'none');
  document.querySelectorAll('.view-inline').forEach(d => d.style.display = mode === 'inline' ? 'block' : 'none');
  document.querySelectorAll('.view-clean').forEach(d => d.style.display = mode === 'clean' ? 'block' : 'none');
  requestAnimationFrame(layoutMarginNotes);
}}

function toggleOnlyChanges(force) {{
  const sw = document.getElementById('sw-changes');
  const next = typeof force === 'boolean' ? force : sw.getAttribute('aria-checked') !== 'true';
  sw.setAttribute('aria-checked', next ? 'true' : 'false');
  document.body.classList.toggle('only-changes', next);
  localStorage.setItem('prs_only_changes', next ? '1' : '0');
  requestAnimationFrame(layoutMarginNotes);
}}

async function loadAnnotations() {{
  try {{
    const r = await fetch('/api/annotations');
    if (r.ok) ANNOTATIONS = await r.json();
  }} catch (e) {{}}
  renderAnnotations();
}}

async function persistAnnotations(msg) {{
  const r = await fetch('/api/annotations', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify(ANNOTATIONS)
  }});
  if (r.ok) showToast(msg || '已保存');
}}

function escapeHtml(s) {{
  return (s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}}

function getVisibleAnchor(pid) {{
  const mode = localStorage.getItem('prs_diff_mode') || 'sbs';
  const viewCls = mode === 'sbs' ? '.view-sbs' : (mode === 'inline' ? '.view-inline' : '.view-clean');
  const el = document.querySelector(`${{viewCls}} [data-pid="${{pid}}"]`);
  if (el && el.offsetParent !== null) return el;
  return null;
}}

function highlightPid(pid, on) {{
  document.querySelectorAll('.annot-linked').forEach(el => el.classList.remove('annot-linked'));
  if (!on || !pid) return;
  const target = getVisibleAnchor(pid);
  if (target) target.classList.add('annot-linked');
}}

function layoutMarginNotes() {{
  const rail = document.getElementById('margin-rail');
  if (!rail) return;
  const cards = Array.from(rail.querySelectorAll('.margin-card'));
  if (!cards.length) {{
    rail.classList.add('empty');
    rail.style.minHeight = '0px';
    return;
  }}
  rail.classList.remove('empty');
  const railRect = rail.getBoundingClientRect();
  const positioned = [];
  cards.forEach(card => {{
    const anchor = getVisibleAnchor(card.dataset.pid);
    if (!anchor) {{
      card.style.display = 'none';
      return;
    }}
    card.style.display = 'block';
    const top = Math.max(0, anchor.getBoundingClientRect().top - railRect.top);
    positioned.push({{ card, idealTop: top }});
  }});
  if (!positioned.length) {{
    rail.classList.add('empty');
    rail.style.minHeight = '0px';
    return;
  }}
  positioned.sort((a, b) => a.idealTop - b.idealTop);
  let cursor = 0;
  positioned.forEach(item => {{
    const y = Math.max(item.idealTop, cursor);
    item.card.style.top = y + 'px';
    cursor = y + item.card.offsetHeight + 10;
  }});
  rail.style.minHeight = (cursor + 40) + 'px';
}}

function renderAnnotations() {{
  const rail = document.getElementById('margin-rail');
  rail.innerHTML = '';
  document.querySelectorAll('.has-annot-dot').forEach(el => el.remove());

  const byChap = {{}};
  const byPid = {{}};
  ANNOTATIONS.forEach(a => {{
    byChap[a.chapter] = (byChap[a.chapter] || 0) + 1;
    byPid[a.pid] = (byPid[a.pid] || 0) + 1;
    const cardHtml = `
      <div class="margin-card" data-id="${{a.id}}" data-pid="${{a.pid}}"
           onmouseenter="highlightPid('${{a.pid}}', true)"
           onmouseleave="highlightPid('${{a.pid}}', false)"
           onclick="jumpTo('${{a.pid}}')">
        <div class="annot-hdr">
          <span class="annot-hdr-left">
            <span class="annot-tag">${{escapeHtml(a.tag)}}</span>
            <span class="annot-meta tone-tabular">${{escapeHtml(a.updated_at || '')}}</span>
          </span>
          <span class="annot-actions" onclick="event.stopPropagation()">
            <button type="button" class="annot-act-btn" onclick="editNote('${{a.id}}')">编辑</button>
            <button type="button" class="annot-act-btn del" onclick="deleteNote('${{a.id}}')">删除</button>
          </span>
        </div>
        ${{a.selected_quote ? `<div class="annot-quote">“${{escapeHtml(a.selected_quote)}}”</div>` : ''}}
        <div class="annot-text">${{escapeHtml(a.comment)}}</div>
      </div>`;
    rail.insertAdjacentHTML('beforeend', cardHtml);
  }});

  Object.entries(byPid).forEach(([pid, cnt]) => {{
    document.querySelectorAll(`.para[data-pid="${{pid}}"], tr[data-pid="${{pid}}"] .sbs-cell`).forEach(host => {{
      host.insertAdjacentHTML('beforeend', `<span class="has-annot-dot tone-tabular">${{ICON_MSG}}<span>${{cnt}}</span></span>`);
    }});
  }});

  if (typeof renderMathInElement === 'function') {{
    renderMathInElement(rail, {{
      delimiters: [{{ left: '$$', right: '$$', display: false }}, {{ left: '$', right: '$', display: false }}],
      throwOnError: false, strict: false
    }});
  }}

  document.getElementById('total-cnt').textContent = ANNOTATIONS.length;
  document.querySelectorAll('.nav-annot-cnt').forEach(el => {{ el.style.display = 'none'; }});
  Object.entries(byChap).forEach(([ch, cnt]) => {{
    const el = document.getElementById('cnt-' + ch);
    if (el && cnt > 0) {{ el.textContent = cnt; el.style.display = 'inline-flex'; }}
  }});

  const db = document.getElementById('drawer-body');
  if (!ANNOTATIONS.length) {{
    db.innerHTML = '<div class="empty-well">暂无未处理批注。<br>划选任意文本或悬停段落点击「批注」添加。</div>';
  }} else {{
    db.innerHTML = ANNOTATIONS.map(a => `
      <div class="drawer-item" onclick="jumpTo('${{a.pid}}')">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
          <span style="font-weight:500;color:var(--tone-ink);">${{escapeHtml(a.chapter_title)}}</span>
          <span class="annot-tag">${{escapeHtml(a.tag)}}</span>
        </div>
        ${{a.selected_quote ? `<div class="annot-quote">“${{escapeHtml(a.selected_quote)}}”</div>` : ''}}
        <div style="color:var(--tone-ink-secondary);line-height:1.6;">${{escapeHtml(a.comment)}}</div>
      </div>`).join('');
    if (typeof renderMathInElement === 'function') {{
      renderMathInElement(db, {{
        delimiters: [{{ left: '$$', right: '$$', display: false }}, {{ left: '$', right: '$', display: false }}],
        throwOnError: false, strict: false
      }});
    }}
  }}
  requestAnimationFrame(layoutMarginNotes);
}}

function jumpTo(pid) {{
  toggleDrawer(false);
  const el = getVisibleAnchor(pid) || document.querySelector(`[data-pid="${{pid}}"]`);
  if (el) {{
    el.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    highlightPid(pid, true);
    setTimeout(() => highlightPid(pid, false), 1400);
  }}
}}

function openComposer(pid, quote) {{
  activePid = pid;
  activeQuote = quote || '';
  editingId = null;
  const m = META[pid] || {{}};
  document.getElementById('modal-title').textContent = `添加批注 · ${{m.chapter_title || pid}}`;
  const qEl = document.getElementById('modal-quote');
  if (activeQuote) {{ qEl.textContent = '“' + activeQuote + '”'; qEl.style.display = 'block'; }}
  else {{ qEl.style.display = 'none'; }}
  document.getElementById('note-input').value = '';
  setTag('意见/建议');
  document.getElementById('modal-bg').style.display = 'flex';
  setTimeout(() => document.getElementById('note-input').focus(), 30);
}}

function editNote(id) {{
  const a = ANNOTATIONS.find(x => x.id === id);
  if (!a) return;
  activePid = a.pid;
  activeQuote = a.selected_quote || '';
  editingId = id;
  document.getElementById('modal-title').textContent = `编辑批注 · ${{a.chapter_title}}`;
  const qEl = document.getElementById('modal-quote');
  if (activeQuote) {{ qEl.textContent = '“' + activeQuote + '”'; qEl.style.display = 'block'; }}
  else {{ qEl.style.display = 'none'; }}
  document.getElementById('note-input').value = a.comment;
  setTag(a.tag || '意见/建议');
  document.getElementById('modal-bg').style.display = 'flex';
  setTimeout(() => document.getElementById('note-input').focus(), 30);
}}

function closeComposer() {{ document.getElementById('modal-bg').style.display = 'none'; }}
function setTag(t) {{
  selectedTag = t;
  document.querySelectorAll('.tag-chip').forEach(p => p.setAttribute('data-active', p.dataset.tag === t ? 'true' : 'false'));
}}
document.querySelectorAll('.tag-chip').forEach(p => p.addEventListener('click', () => setTag(p.dataset.tag)));

async function submitNote() {{
  const txt = document.getElementById('note-input').value.trim();
  if (!txt) return;
  const now = new Date().toLocaleTimeString('zh-CN', {{ hour12: false }});
  const m = META[activePid] || {{}};
  if (editingId) {{
    const a = ANNOTATIONS.find(x => x.id === editingId);
    if (a) {{ a.comment = txt; a.tag = selectedTag; a.updated_at = now; }}
  }} else {{
    ANNOTATIONS.push({{
      id: 'n_' + Date.now() + '_' + Math.random().toString(36).slice(2, 6),
      pid: activePid,
      chapter: m.chapter,
      chapter_title: m.chapter_title,
      file: m.file,
      carbon_part: m.part,
      base_version: m.base_version,
      target_version: m.target_version,
      selected_quote: activeQuote,
      para_new_preview: m.raw_new,
      para_old_preview: m.raw_old,
      tag: selectedTag,
      comment: txt,
      updated_at: now
    }});
  }}
  closeComposer();
  renderAnnotations();
  await persistAnnotations('批注已保存');
}}

async function deleteNote(id) {{
  ANNOTATIONS = ANNOTATIONS.filter(x => x.id !== id);
  renderAnnotations();
  await persistAnnotations('批注已删除');
}}

function toggleDrawer(force) {{
  const d = document.getElementById('drawer');
  const s = document.getElementById('drawer-scrim');
  const open = typeof force === 'boolean' ? force : !d.classList.contains('open');
  d.classList.toggle('open', open);
  s.classList.toggle('open', open);
}}

document.getElementById('note-input').addEventListener('keydown', e => {{
  if (e.isComposing) return;
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') submitNote();
}});
document.addEventListener('keydown', e => {{
  if (e.key === 'Escape') {{
    if (document.getElementById('modal-bg').style.display === 'flex') closeComposer();
    else if (document.getElementById('drawer').classList.contains('open')) toggleDrawer(false);
  }}
}});

const bubble = document.getElementById('sel-bubble');
let pendingSel = null;
document.addEventListener('mouseup', e => {{
  if (e.target.closest('#sel-bubble') || document.getElementById('modal-bg').style.display === 'flex') return;
  const sel = window.getSelection();
  const txt = sel ? sel.toString().trim() : '';
  if (txt.length >= 2) {{
    let node = sel.anchorNode;
    while (node && node.nodeType !== 1) node = node.parentNode;
    const wrap = node ? node.closest('[data-pid]') : null;
    if (wrap) {{
      const rect = sel.getRangeAt(0).getBoundingClientRect();
      pendingSel = {{ pid: wrap.dataset.pid, quote: txt.slice(0, 220) }};
      bubble.style.left = Math.min(window.innerWidth - 140, Math.max(12, rect.left + rect.width / 2 - 54)) + 'px';
      bubble.style.top = Math.max(12, rect.top - 42) + 'px';
      bubble.style.display = 'inline-flex';
      return;
    }}
  }}
  bubble.style.display = 'none';
}});

bubble.addEventListener('mousedown', e => {{
  e.preventDefault();
  bubble.style.display = 'none';
  if (pendingSel) openComposer(pendingSel.pid, pendingSel.quote);
}});

/* Scroll-spy active chapter highlight */
const navLinks = new Map();
document.querySelectorAll('.nav-item').forEach(el => navLinks.set(el.dataset.chap, el));
const observer = new IntersectionObserver(entries => {{
  const visible = entries.filter(e => e.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
  if (visible.length) {{
    const id = visible[0].target.id;
    navLinks.forEach((el, k) => el.classList.toggle('active', k === id));
  }}
}}, {{ rootMargin: '-80px 0px -65% 0px', threshold: 0.01 }});
document.querySelectorAll('section.chap').forEach(sec => observer.observe(sec));

/* Render all LaTeX formulas via local KaTeX */
if (typeof renderMathInElement === 'function') {{
  renderMathInElement(document.getElementById('content-well'), {{
    delimiters: [
      {{ left: '$$', right: '$$', display: true }},
      {{ left: '$', right: '$', display: false }}
    ],
    throwOnError: false,
    strict: false
  }});
}}

/* Keep right-margin notes aligned on resize / reflow */
window.addEventListener('resize', () => requestAnimationFrame(layoutMarginNotes));
if (typeof ResizeObserver !== 'undefined') {{
  new ResizeObserver(() => requestAnimationFrame(layoutMarginNotes)).observe(document.getElementById('content-well'));
}}

syncThemeUI();
setMode(localStorage.getItem('prs_diff_mode') || 'sbs');
if (localStorage.getItem('prs_only_changes') === '1') toggleOnlyChanges(true);
loadAnnotations();
</script>
</body>
</html>'''


MIME_MAP = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".svg": "image/svg+xml",
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            vs = list_versions()
            qs = parse_qs(parsed.query)
            default_base = vs[-2] if len(vs) >= 2 else (vs[0] if vs else "v1")
            default_target = vs[-1] if vs else "v1"
            base_v = qs.get("base", [default_base])[0]
            target_v = qs.get("target", [default_target])[0]
            if base_v not in vs:
                base_v = default_base
            if target_v not in vs:
                target_v = default_target
            body = render_html(base_v, target_v, vs).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path in ("/favicon.svg", "/favicon.ico"):
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(FAVICON_SVG)))
            self.end_headers()
            self.wfile.write(FAVICON_SVG)
        elif parsed.path.startswith("/assets/"):
            rel = parsed.path[len("/assets/"):]
            full = os.path.realpath(os.path.join(ASSETS_DIR, rel))
            if not full.startswith(os.path.realpath(ASSETS_DIR) + os.sep) or not os.path.isfile(full):
                self.send_error(404)
                return
            ext = os.path.splitext(full)[1].lower()
            ctype = MIME_MAP.get(ext, "application/octet-stream")
            data = open(full, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif parsed.path == "/api/annotations":
            ap = os.path.join(WORKSPACE, "user_annotations.json")
            data = open(ap, "rb").read() if os.path.exists(ap) else b"[]"
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/api/annotations":
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            parsed = json.loads(raw.decode("utf-8"))
            ap = os.path.join(WORKSPACE, "user_annotations.json")
            with open(ap, "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=2)
            resp = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
        else:
            self.send_error(404)


def main():
    global WORKSPACE, PORT
    ap = argparse.ArgumentParser(description="Run Paper Review Studio local web server.")
    ap.add_argument("--workspace", required=True, help="Review workspace directory containing review_config.json.")
    ap.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1).")
    ap.add_argument("--port", type=int, default=18765, help="Port to listen on (default: 18765).")
    args = ap.parse_args()

    WORKSPACE = os.path.abspath(args.workspace)
    PORT = args.port
    annot_path = os.path.join(WORKSPACE, "user_annotations.json")
    os.makedirs(WORKSPACE, exist_ok=True)
    if not os.path.exists(annot_path):
        with open(annot_path, "w", encoding="utf-8") as f:
            f.write("[]\n")

    srv = ThreadingHTTPServer((args.host, PORT), Handler)
    print(
        f"Paper Review Studio listening on http://{args.host}:{PORT}/ "
        f"(workspace={WORKSPACE}, versions={list_versions()})",
        flush=True,
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
