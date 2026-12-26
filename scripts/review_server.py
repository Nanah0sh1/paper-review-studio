#!/usr/bin/env python3
"""Local Paper Review Studio for Markdown, LaTeX and PDF review."""
import argparse
import difflib
import hashlib
import html
import io
import json
import os
import shutil
import re
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

if __package__:
    from . import latex_diff, pr_engine, ui_i18n
else:
    import latex_diff
    import pr_engine
    import ui_i18n


PAPER_DIR = PDF_PATH = None
MAIN_TEX = "main.tex"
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


_MD_FENCE = re.compile(r"(\x60{3,}|~{3,})")
_MD_LIST = re.compile(r"(?:[-*+]|\d+[.)])\s+")
_MD_HEADING = re.compile(r"(#{1,6})\s+(.+)")


def parse_markdown_blocks(txt):
    """Keep original line endings and indentation; offsets exclude the final separator."""
    rows = txt.splitlines(keepends=True)
    lines = [row.rstrip("\r\n") for row in rows]
    offsets = [0]
    for row in rows:
        offsets.append(offsets[-1] + len(row))

    def kind(line):
        s = line.strip()
        if not s:
            return None
        if _MD_FENCE.match(s):
            return "code"
        if s.startswith("$$"):
            return "math"
        if s.startswith("|") and s.endswith("|"):
            return "table"
        if s == "---":
            return "hr"
        heading = _MD_HEADING.match(s)
        if heading:
            return f"h{len(heading[1])}"
        return "list" if _MD_LIST.match(s) else "p"

    blocks = []
    i = 0
    while i < len(lines):
        first = i
        typ = kind(lines[i])
        i += 1
        if not typ:
            continue
        s = lines[first].strip()
        if typ == "code":
            fence = _MD_FENCE.match(s)[1]
            while i < len(lines):
                i += 1
                closing = lines[i - 1].strip()
                if len(closing) >= len(fence) and not closing.strip(fence[0]):
                    break
        elif typ == "math" and not (len(s) > 4 and s.endswith("$$")):
            while i < len(lines):
                i += 1
                if lines[i - 1].strip().endswith("$$"):
                    break
        elif typ == "table":
            while i < len(lines) and kind(lines[i]) == "table":
                i += 1
        elif typ in ("p", "list"):
            while i < len(lines) and kind(lines[i]) == "p":
                if typ == "list" and not lines[i][0].isspace():
                    break
                i += 1
        start, end = offsets[first], offsets[i - 1] + len(lines[i - 1])
        raw = txt[start:end]
        block = dict(type=typ, raw=raw, text=raw, raw_start=start, raw_end=end,
                     start_line=first + 1, end_line=i)
        if typ == "table":
            block["table"] = parse_table(lines[first:i])
        elif typ.startswith("h") and typ != "hr":
            block["text"] = _MD_HEADING.match(s)[2]
        blocks.append(block)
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
    if btype in ("h3", "h4", "h5", "h6"):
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
    if btype == "code":
        cls = "diff-del" if wrap_del else "diff-ins" if wrap_ins else ""
        return f'<pre class="md-code-block {cls}"><code>{html.escape(blk["raw"])}</code></pre>'
    rich = format_rich_html(html.escape(blk["text"]))
    if wrap_del:
        rich = f'<del class="diff-del">{rich}</del>'
    elif wrap_ins:
        rich = f'<ins class="diff-ins">{rich}</ins>'
    return wrap_block_html(btype, rich)


def build_chapter_blocks(fid, title, fname, part_id, base_v, target_v, dir_label="", live_path=None):
    vdir = os.path.join(WORKSPACE, "versions")
    p_old = live_path if base_v == "live" else Path(vdir, base_v, fname)
    p_new = live_path if target_v == "live" else Path(vdir, target_v, fname)
    old_exists = bool(p_old and p_old.is_file())
    new_exists = bool(p_new and p_new.is_file())
    old_txt = p_old.read_bytes().decode("utf-8") if old_exists else ""
    new_txt = p_new.read_bytes().decode("utf-8") if new_exists else ""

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
                elif ob["type"] in ("math", "code") or ob["type"] != nb["type"]:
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

    # The aligned target side consumes each target block exactly once, in order.
    targets = iter(new_blks)
    for block in blocks:
        if block["kind"] != "del":
            block["source"] = next(targets)
    return {
        "etag": etag(new_txt.encode()),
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


MIME_MAP = {
    ".mjs": "application/javascript; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".pdf": "application/pdf",
    ".bcmap": "application/octet-stream",
    ".pfb": "application/octet-stream",
    ".ttf": "font/ttf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
}


ANNOTATION_FILES = {
    "/api/annotations": "user_annotations.json",
    "/api/en-annotations": "en_annotations.json",
    "/api/pdf-annotations": "pdf_annotations.json",
}
ANNOTATION_LOCK = threading.Lock()
BUILD_LOCK = threading.Lock()
MAX_ANNOTATION_BYTES = 8 * 1024 * 1024


def read_notes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b"[]\n"


def etag(data):
    return '"' + hashlib.sha256(data).hexdigest() + '"'


def atomic_save(path, data, check_disk=None):
    # Stage on the destination filesystem and recheck edit preconditions before publication.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            if path.exists():
                os.fchmod(tmp.fileno(), path.stat().st_mode & 0o777)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            if check_disk:
                check_disk()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


# Source names are always rediscovered on the server. A request supplies an
# identifier, never a filesystem location or a version directory.
SOURCE_ROUTES = {"/api/md/source": "chapter", "/api/en/source": "section"}
EDIT_ROUTES = {"/api/md/edit": "chapter", "/api/en/edit": "section"}
_FILE_LOCKS = {}
_LOCK_GUARD = threading.Lock()
_FAILED_SPANS = {}
CONFLICT = "The file changed on disk. Your draft was retained. Review the latest source before saving."


def source_lock(path):
    with _LOCK_GUARD:
        return _FILE_LOCKS.setdefault(path, threading.Lock())


def live_path(root, name, suffixes):
    relative = Path(name)
    if (relative.is_absolute() or ".." in relative.parts or relative.suffix.lower() not in suffixes
            or relative.as_posix() != name or "\\" in name):
        raise ValueError("Invalid source filename")
    root = Path(root).resolve(strict=True)
    path = root / relative
    resolved = path.resolve(strict=True)
    if resolved != path or not resolved.is_relative_to(root) or not resolved.is_file():
        raise PermissionError("Source must be a regular, non-symlinked project file")
    workspace = Path(WORKSPACE).resolve()
    if (latex_diff._cache_path(relative)
            or (workspace != root and workspace.is_relative_to(root) and resolved.is_relative_to(workspace))
            or any(resolved.is_relative_to((workspace / folder).resolve())
                   for folder in ("versions", "en_versions", "prs", "en_diffs", "live_synctex"))):
        raise PermissionError("Review storage is read-only")
    return resolved


def writable(path):
    return all(p.stat().st_mode & 0o222 and os.access(p, os.W_OK) for p in (path, path.parent))


def source_files(key, cfg=None):
    cfg = load_config() if cfg is None else cfg
    if key == "chapter":
        if not cfg.get("source_dir"):
            return {}
        root = Path(WORKSPACE) / Path(cfg["source_dir"]).expanduser()
        entries = {ch["id"]: ch["file"] for ch in cfg.get("chapters", [])}
        suffixes = (".md", ".markdown")
    else:
        if not editable_main():
            return {}
        root = PAPER_DIR
        entries = latex_diff.section_files(root, MAIN_TEX)
        suffixes = (".tex",)
    result = {}
    for ident, name in entries.items():
        try:
            path = live_path(root, name, suffixes)
        except (OSError, ValueError, RuntimeError):
            continue  # An unavailable file must not make historical review unusable.
        result[ident] = (name, path)
    return result


def find_source(key, ident):
    if not isinstance(ident, str) or not ident:
        raise ValueError(f"Missing {key}")
    files = source_files(key)
    matches = [(uid, name, path) for uid, (name, path) in files.items() if ident in (uid, name)]
    if not matches and key == "section" and editable_main():
        # PDF pages can also contain the entry body or nested inputs which do
        # not have their own navigation card. Keep the manuscript allowlist.
        for name in latex_diff._sources(PAPER_DIR, MAIN_TEX)[0]:
            if name.endswith(".tex") and ident == latex_diff.section_id(name):
                matches.append((ident, name, live_path(PAPER_DIR, name, (".tex",))))
    if len(matches) != 1:
        raise FileNotFoundError("Unknown or unavailable live source")
    return matches[0]


def edit_anchor(block, raw, file_etag):
    if not block:
        return None
    return dict(**edit_span(block), raw=raw, etag=file_etag)


def edit_span(block):
    return {k: block[k] for k in ("raw_start", "raw_end", "start_line", "end_line")}


def source_blocks_for_edit(key, name, text):
    if key == "chapter":
        for b in parse_markdown_blocks(text):
            yield dict(kind=b["type"], raw=b["raw"], **edit_span(b))
    else:
        try:
            for b in latex_diff.section_blocks(text, name == MAIN_TEX):
                yield dict(kind=b.kind, raw=b.raw, **b.span())
        except ValueError:
            # An unfinished TeX group can still be fixed with the full-file editor.
            return


def source_data(key, source, data):
    uid, name, path = source
    content = data.decode("utf-8")
    return {key: uid, "file": name, "etag": etag(data), "content": content,
            "writable": writable(path), "blocks": list(source_blocks_for_edit(key, name, content))}


class SourceConflict(Exception):
    pass


def patch_source(key, name, path, data, payload):
    """All offsets are Unicode character offsets, never browser UTF-16 indices."""
    text = data.decode("utf-8")
    replacement = payload.get("content")
    if not isinstance(replacement, str):
        raise ValueError("Expected string content")
    coords = ("raw_start", "raw_end", "start_line", "end_line")
    partial = any(k in payload for k in (*coords, "expected_block_text"))
    mode = payload.get("mode", "block" if partial else "file")
    if mode == "file" and not partial:
        return replacement.encode(), None
    if mode != "block" or not isinstance(payload.get("expected_block_text"), str):
        raise ValueError("A block edit requires its exact expected_block_text")
    keys = [k for k in coords if k in payload]
    if (not (set(coords[:2]) <= set(keys) or (key == "chapter" and set(coords[2:]) <= set(keys)))
            or any(type(payload[k]) is not int for k in keys)):
        raise ValueError("Incomplete or invalid block coordinates")
    # After a bad TeX edit the parser may no longer recognize the original block.
    # Permit only the last saved range at that exact revision for a repair.
    failed = _FAILED_SPANS.get(path)
    if failed and failed == (etag(data), payload.get("raw_start"), payload.get("raw_end")):
        _, start, end = failed
    else:
        matches = [b for b in source_blocks_for_edit(key, name, text)
                   if all(b[k] == payload[k] for k in keys)]
        if len(matches) != 1:
            raise SourceConflict
        start, end = matches[0]["raw_start"], matches[0]["raw_end"]
    if text[start:end] != payload["expected_block_text"]:
        raise SourceConflict
    new_data = (text[:start] + replacement + text[end:]).encode()
    return new_data, (start, start + len(replacement))


@contextmanager
def latest_snapshot(key):
    """Select the only mutable snapshot under the same lock as snapshot creation."""
    tex = key == "section"
    root = Path(WORKSPACE).resolve() / ("en_versions" if tex else "versions")
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise PermissionError("Invalid snapshot directory")
    if not root.exists():
        yield None, None
        return
    with latex_diff._locked(root):
        manifest = None
        if tex:
            path = root / "manifest.json"
            if path.is_symlink():
                raise PermissionError("Invalid snapshot manifest")
            manifest = latex_diff._read_json(path) if path.exists() else {"versions": []}
            ids = [entry["id"] for entry in manifest["versions"]]
        else:
            ids = list_versions(root)
        if not ids:
            yield None, None
            return
        latest = ids[-1]
        if (latest == "live" or not re.fullmatch(r"[A-Za-z0-9_-]+", latest)
                or latest in ids[:-1]):
            raise ValueError("Invalid latest snapshot")
        directory = root / latest
        if directory.is_symlink() or not directory.is_dir():
            raise PermissionError("Invalid latest snapshot directory")
        if tex and not isinstance(manifest["versions"][-1].get("files_sha256"), dict):
            raise ValueError("Invalid snapshot hashes")
        yield directory, manifest


def sync_latest(directory, manifest, name, data, pages=None):
    """Called only with a locked, server-selected directory and a validated live filename."""
    dest = directory / name
    if Path(name).is_absolute() or ".." in Path(name).parts or dest.resolve() != dest:
        raise PermissionError("Invalid snapshot destination")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if manifest is None:
        atomic_save(dest, data)
        return
    entry = manifest["versions"][-1]
    entry["files_sha256"][name] = hashlib.sha256(data).hexdigest()
    if name == "main.pdf":
        entry["pages"] = pages
    previous = dest.read_bytes() if dest.exists() else None
    atomic_save(dest, data)
    try:
        latex_diff._write_json(directory.parent / "manifest.json", manifest)
    except OSError:
        if previous is None:
            dest.unlink()
        else:
            atomic_save(dest, previous)
        raise


def save_source(key, payload, expected):
    uid, name, path = source = find_source(key, payload.get(key))
    rebuild = payload.get("rebuild", False)
    if type(rebuild) is not bool or (rebuild and (key != "section" or not can_rebuild())):
        raise ValueError("A live LaTeX build is unavailable for this source")
    # Serialize every TeX write with builds and snapshots, including save-only edits.
    # Take the versions lock before the file lock, as in snapshot_markdown.
    build_lock = BUILD_LOCK if key == "section" else nullcontext()
    with build_lock, latest_snapshot(key) as (directory, manifest), source_lock(path):
        def current():
            if find_source(key, uid) != source or not writable(path):
                raise PermissionError("Live source unavailable or read-only")
            return path.read_bytes()

        try:
            data = current()
            version = payload.get("pdf_version", "live")
            if (expected != etag(data) or (key == "section" and version != "live"
                    and (not directory or version != directory.name))):
                raise SourceConflict
            updated, span = patch_source(key, name, path, data, payload)

            def check_disk():
                if current() != data:
                    raise SourceConflict

            atomic_save(path, updated, check_disk)
            if directory:
                try:
                    sync_latest(directory, manifest, name, updated)
                except (OSError, ValueError, RuntimeError):
                    # Do not undo a third-party edit made during a failed sync.
                    if path.read_bytes() == updated:
                        atomic_save(path, data)
                    raise
        except SourceConflict:
            return 412, dict(ok=False, saved=False, error=CONFLICT, **source_data(key, source, current()))
        _FAILED_SPANS.pop(path, None)
        result = dict(ok=True, saved=True, etag=etag(updated), file=name,
                      latest=directory.name if directory else None)
        if rebuild:
            report = rebuild_latex_pdf()
            report["pages"] = report.get("meta", {}).get("pages")
            result["build"] = report
            if report["ok"] and directory:
                sync_latest(directory, manifest, "main.pdf", PDF_PATH.read_bytes(), report["pages"])
            if not report["ok"] and span:
                _FAILED_SPANS[path] = (result["etag"], *span)
                result.update(raw_start=span[0], raw_end=span[1])
        return 200, result


def next_md_version(versions):
    return "v" + str(1 + max((int(v[1:]) for v in versions if re.fullmatch(r"v[0-9]+", v)), default=0))


def markdown_pair(versions, sources, query):
    """Compare configured chapters byte-for-byte, including new or missing files."""
    snapshots = [v for v in versions if v != "live"]
    if not snapshots:
        fallback = "live" if "live" in versions else "v1"
        return fallback, fallback
    latest = snapshots[-1]
    base = snapshots[-2] if len(snapshots) > 1 else latest
    if "live" in versions and "base" not in query and "target" not in query:
        directory = Path(WORKSPACE) / "versions" / latest
        for chapter in load_config().get("chapters", []):
            name = chapter["file"]
            saved = directory / name
            source = sources.get(chapter["id"])
            if (bool(source) != saved.is_file()
                    or (source and source[1].read_bytes() != saved.read_bytes())):
                return latest, "live"
    a, b = query.get("base", [base])[0], query.get("target", [latest])[0]
    return (a if a in versions else base), (b if b in versions else latest)


def snapshot_markdown(label=None):
    """Stage all chapters together and publish the config only after the directory exists."""
    workspace = Path(WORKSPACE).resolve()
    root = workspace / "versions"
    root.mkdir(exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise PermissionError("Invalid versions directory")
    if label is not None and not isinstance(label, str):
        raise ValueError("Expected a string label")
    with latex_diff._locked(root), ExitStack() as locks:
        config_path = workspace / "review_config.json"
        original = config_path.read_bytes()
        cfg = json.loads(original)
        files = source_files("chapter", cfg)
        if not files or len(files) != len(cfg["chapters"]):
            raise ValueError("Cannot snapshot an incomplete manuscript")
        for path in sorted({path for _, path in files.values()}):
            locks.enter_context(source_lock(path))
        version = next_md_version(p.name for p in root.iterdir())
        title = label or f"{version} · Markdown Snapshot"
        cfg.setdefault("version_labels", {})[version] = title
        if not label:
            cfg.setdefault("default_version_labels", []).append(version)
        with tempfile.TemporaryDirectory(dir=root, prefix=".snapshot-") as scratch:
            staged = Path(scratch) / version
            for uid, (name, path) in files.items():
                if find_source("chapter", uid) != (uid, name, path):
                    raise ValueError("Chapter list changed during snapshot")
                dest = staged / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(path.read_bytes())
            final = root / version
            staged.rename(final)
            try:
                if config_path.read_bytes() != original:
                    raise ValueError("Workspace configuration changed during snapshot")
                atomic_save(config_path, (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode())
            except BaseException:
                final.rename(staged)
                raise
        return dict(id=version, label=title)


def valid_rect(rect):
    if not isinstance(rect, dict):
        return False
    coords = [rect.get(k) for k in ("x", "y", "w", "h")]
    if not all(type(v) in (int, float) and 0 <= v <= 1 for v in coords):
        return False
    x, y, w, h = coords
    return w > 0 and h > 0 and x + w <= 1 + 1e-12 and y + h <= 1 + 1e-12


def validate_notes(notes, pdf):
    if not isinstance(notes, list):
        raise ValueError("Expected a JSON array")
    seen = set()
    for note in notes:
        if not isinstance(note, dict):
            raise ValueError("Expected annotation objects")
        # The Markdown renderer uses these identifiers in inline event handlers.
        for key in ("id", "pid"):
            if key in note and not (isinstance(note[key], str) and re.fullmatch(r"[\w.:-]+", note[key])):
                raise ValueError(f"Invalid {key}")
        if "id" not in note or note["id"] in seen:
            raise ValueError("Missing or duplicate annotation ID")
        seen.add(note["id"])
        for field in ("comment", "tag", "quote", "section", "updated_at", "chapter_title", "selected_quote",
                      "pdf_context"):
            if not isinstance(note.get(field, ""), str):
                raise ValueError(f"Invalid {field}")
        if not pdf:
            continue
        if type(note.get("page")) is not int or note["page"] < 1:
            raise ValueError("Expected a positive page number")
        if not isinstance(note.get("resolved", False), bool):
            raise ValueError("Invalid annotation status")
        kind = note.get("kind")
        rects = note.get("rects", [])
        box = note.get("box")
        if kind not in ("text", "box", "page"):
            raise ValueError("Invalid annotation kind")
        if not isinstance(rects, list) or (kind == "text" and not rects) or not all(map(valid_rect, rects)):
            raise ValueError("Invalid text rectangles")
        if (kind == "box" or box is not None) and not valid_rect(box):
            raise ValueError("Invalid region")


def has_source():
    return PAPER_DIR is not None and (PAPER_DIR / MAIN_TEX).is_file()


def editable_main():
    if not has_source():
        return False
    try:
        live_path(PAPER_DIR, MAIN_TEX, (".tex",))
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def can_rebuild():
    return editable_main() and PDF_PATH in (PAPER_DIR / "main.pdf", PAPER_DIR / Path(MAIN_TEX).with_suffix(".pdf"))


def latex_versions():
    if not has_source():
        raise ValueError("Set --paper-dir and --main-tex to review LaTeX sources.")
    versions = latex_diff.list_en_versions(WORKSPACE, PAPER_DIR, MAIN_TEX, PDF_PATH)
    if len(versions) > 1:
        versions[-1]["differs_from_latest"] = source_hashes(versions[-1]) != source_hashes(versions[-2])
    return versions


def source_hashes(version):
    return {k: v for k, v in version["files_sha256"].items() if k.endswith((".tex", ".bib"))}


def download_slug():
    title = load_config().get("title") or ""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-_") or "paper"


def get_pdf_meta(path=None, pages=None):
    path = Path(path or PDF_PATH)
    meta = {
        "exists": False,
        "path": path.name,
        "can_rebuild": path == PDF_PATH and can_rebuild(),
        "mtime": 0, "mtime_str": "", "size_bytes": 0, "pages": 0,
    }
    try:
        st = path.stat()
    except FileNotFoundError:
        return meta
    meta["exists"] = True
    meta["mtime"] = st.st_mtime
    meta["mtime_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
    meta["size_bytes"] = st.st_size
    if pages:
        return dict(meta, pages=pages)
    try:
        out = subprocess.check_output(
            ["pdfinfo", str(path)], text=True, errors="replace", stderr=subprocess.DEVNULL, timeout=5,
        )
        pages = re.search(r"^Pages:\s+(\d+)", out, re.M)
        if pages:
            meta["pages"] = int(pages[1])
    except (OSError, subprocess.SubprocessError):
        pass  # PDF.js supplies the definitive count once loaded.
    return meta


def latex_pair(versions, query):
    ids = [entry["id"] for entry in versions]
    # The backend lists snapshots oldest first, then the virtual live revision.
    base, target = ids[-3:-1] if len(ids) >= 3 else (ids[0], "live")
    if "base" not in query and "target" not in query and versions[-1].get("differs_from_latest"):
        return ids[-2], "live"
    base = query.get("base", [base])[0]
    target = query.get("target", [target])[0]
    if base not in ids or target not in ids:
        raise ValueError("Unknown LaTeX version")
    return base, target


def redline_report(base, target, force=False):
    if not has_source():
        raise ValueError("LaTeX sources required for redline")
    if type(force) is not bool:
        raise ValueError("force must be a boolean")
    for ver in (base, target):
        latex_diff.get_en_version_dir(WORKSPACE, PAPER_DIR, ver, MAIN_TEX)
    return latex_diff.build_redline_pdf(WORKSPACE, PAPER_DIR, base, target, force, MAIN_TEX)


def highlight_revision(path, version):
    """Only a clean live PDF or its synchronized latest copy can retire marks."""
    if not path or not path.is_file():
        return None
    if version != "live":
        with latest_snapshot("section") as (latest, _):
            if (not latest or latest.name != version or not PDF_PATH.is_file()
                    or path.read_bytes() != PDF_PATH.read_bytes()):
                return None
    stat = path.stat()
    return f"{version}:{stat.st_mtime_ns}:{stat.st_size}"


def selected_pdf(query):
    """Resolve the same validated revision for metadata, inline reads and downloads."""
    mode = query.get("mode", ["clean"])[0]
    if mode == "clean":
        ver = query.get("ver", ["live"])[0]
        if ver != "live" and not has_source():
            raise ValueError("No LaTeX snapshots available")
        path = PDF_PATH if ver == "live" else (
            latex_diff.get_en_version_dir(WORKSPACE, PAPER_DIR, ver, MAIN_TEX) / "main.pdf")
        return path, f"{download_slug()}_{ver}.pdf", dict(mode=mode, ver=ver)
    if mode != "redline":
        raise ValueError("Invalid PDF mode")
    if "base" in query and "target" in query:
        base, target = query["base"][0], query["target"][0]
    else:
        base, target = latex_pair(latex_versions(), query)
    report = redline_report(base, target)
    path = Path(report["pdf_path"]) if report["ok"] else None
    return path, f"{download_slug()}_{base}_to_{target}_redline.pdf", dict(report, mode=mode)


def live_sync_pair(path, files):
    """Only use a map for the actual displayed PDF and current manuscript."""
    cache = Path(WORKSPACE).resolve() / "live_synctex"
    try:
        if not path.is_file():
            return None, None
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        meta = cache / "live.json"
        if meta.resolve() == meta and meta.is_file():
            info = latex_diff._read_json(meta)
            if info.get("pdf_sha256") == digest:
                if info.get("sources") == latex_diff._hashes(files):
                    return cache / "live.pdf", info
                return None, None
        # An external build has no studio metadata. Reject older companions
        # and any source written after the PDF.
        companion = PDF_PATH.with_suffix(".synctex.gz")
        if (companion.is_file() and PDF_PATH.is_file()
                and (path == PDF_PATH or hashlib.sha256(PDF_PATH.read_bytes()).hexdigest() == digest)
                and companion.stat().st_mtime >= PDF_PATH.stat().st_mtime - 2
                and all((PAPER_DIR / n).stat().st_mtime <= PDF_PATH.stat().st_mtime for n in files)):
            return PDF_PATH, {}
    except (OSError, ValueError, AttributeError, RuntimeError):
        pass
    return None, None


def pdf_location(data, pr_id=None):
    def unavailable(reason):
        lang = "zh" if data.get("lang") == "zh" else "en"
        message = ui_i18n.translate(lang, "pdfEdit." + reason)
        return dict(ok=False, reason=reason, message=message)

    if not editable_main() or (not pr_id and not can_rebuild()):
        return unavailable("no_source")
    mode = data.get("mode", "clean")
    if mode not in (("preview", "redline") if pr_id else ("clean", "redline")):
        raise ValueError("Invalid PDF mode")
    page, x, y = (data.get(k) for k in ("page", "x", "y"))
    if (type(page) is not int or not 1 <= page <= 1000000
            or any(type(n) not in (int, float) or not 0 <= n <= 1000000 for n in (x, y))):
        raise ValueError("Invalid PDF coordinates")
    point = dict(page=page, x=x, y=y)
    for key in ("quote", "context", "section", "word"):
        value = data.get(key, "")
        if not isinstance(value, str):
            raise ValueError("Expected PDF text")
        point[key] = value[:512]
    if pr_id:
        filename = data.get("file")
        if filename is not None and (not isinstance(filename, str) or not PR_PDF.fullmatch(filename)
                                     or not filename.startswith(mode + "_")):
            raise ValueError("Invalid preview filename")
        hit = pr_engine.locate_pr(WORKSPACE, PAPER_DIR, pr_id, MAIN_TEX, PDF_PATH, mode, filename, point)
        return unavailable(hit) if isinstance(hit, str) else dict(hit, ok=True)

    version = data.get("ver" if mode == "clean" else "target", "live")
    with latest_snapshot("section") as (directory, _):
        latest = directory.name if directory else None
        if version != "live" and (not latest or version != latest):
            return unavailable("readonly")
        path = PDF_PATH if version == "live" else directory / "main.pdf"
        try:
            files = latex_diff._sources(PAPER_DIR, MAIN_TEX)[0]
        except (ValueError, OSError):
            return unavailable("no_source")
        sources = {}
        for name, raw in files.items():
            if name.endswith(".tex"):
                try:
                    live_path(PAPER_DIR, name, (".tex",))
                except (OSError, ValueError, RuntimeError):
                    continue
                sources[name] = raw.decode()
        pdf, info = live_sync_pair(path, files) if mode == "clean" else (None, None)
    hit = latex_diff.locate_pdf_source(PAPER_DIR, MAIN_TEX, sources, pdf=pdf, info=info, **point)
    if not hit:
        return unavailable("not_found")
    if not writable(PAPER_DIR / hit["file"]):
        return unavailable("readonly")
    return dict(hit, ok=True, section=hit["section_id"], latest=latest, etag=etag(files[hit["file"]]))


def rebuild_live_pdf():
    """A separate rebuild must not attach unrelated external edits to a snapshot."""
    with latest_snapshot("section") as (directory, manifest):
        report = rebuild_latex_pdf()
        if report["ok"] and directory:
            live = latex_diff._sources(PAPER_DIR, MAIN_TEX)[0]
            if (latex_diff._hashes(live) == source_hashes(manifest["versions"][-1])
                    and live == latex_diff._sources(directory, MAIN_TEX)[0]):
                sync_latest(directory, manifest, "main.pdf", PDF_PATH.read_bytes(), report["meta"]["pages"])
        return report


def rebuild_latex_pdf():
    """Called under BUILD_LOCK. Only publish the PDF after a successful final pass."""
    try:
        log = latex_diff.rebuild_pdf(WORKSPACE, PAPER_DIR, MAIN_TEX, PDF_PATH)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return latex_diff.build_error(exc)
    # TeX Live reports the count even when Poppler's pdfinfo is unavailable.
    pages = re.search(r"Output written on .*?\((\d+) pages?[,\)]", log, re.S)
    return {
        "ok": True, "meta": get_pdf_meta(pages=int(pages[1]) if pages else None),
        "overfull_hbox": log.count("Overfull \\hbox"),
        "undefined_refs": len(re.findall(r"LaTeX Warning: Reference .* undefined", log)),
        "undefined_cites": len(re.findall(r"LaTeX Warning: Citation .* undefined", log)),
    }


# Runs in the Markdown script's global scope and the PDF module's lexical scope.
THEME_SYNC = """
window.addEventListener('storage', ({key, newValue}) => {
  if (!newValue) return;
  if (key === 'tone_review_mode') document.documentElement.dataset.toneMode = newValue;
  else if (key === 'tone_review_accent') document.documentElement.dataset.toneAccent = newValue;
  else return;
  syncThemeUI();
});
"""


TAB_ROUTES = {"/": "markdown", "/en": "latex", "/pdf": "pdf", "/prs": "prs"}
ACTIVE_PR = ("open", "changes_requested")


def tab_labels(cfg):
    """HTML-safe labels shared by the switcher and browser titles."""
    custom = cfg.get("tab_labels")
    custom = custom if isinstance(custom, dict) else {}
    labels = dict(markdown="Markdown", latex="LaTeX", pdf="PDF", prs="PRs")
    for key, default in labels.items():
        value = custom.get(key, custom.get("md") if key == "markdown" else None)
        labels[key] = html.escape(value.strip() if isinstance(value, str) and value.strip() else default)
    return labels


def pr_list():
    if not (Path(WORKSPACE) / "prs").exists():
        return []
    return pr_engine.list_prs(WORKSPACE)


def pr_counts(prs):
    counts = dict(open=0, changes_requested=0, merged=0, closed=0, all=len(prs))
    for pr in prs:
        counts[pr["status"]] += 1
    counts["active"] = sum(counts[key] for key in ACTIVE_PR)
    return counts


def studio_switch(active, labels=None):
    labels = labels or tab_labels(load_config())
    try:
        count = pr_counts(pr_list())["active"]
    except (ValueError, OSError):
        count = 0  # A missing proposal must not disable manuscript review.
    tabs = []
    for path, key in TAB_ROUTES.items():
        current = ' data-active="true" aria-current="page"' if active == path else ""
        badge = f'<small class="pr-count">{count or ""}</small>' if key == "prs" else ""
        tabs.append(f'<a class="tone-seg-item tone-pressable" href="{path}"{current}>'
                    f'<span>{labels[key]}</span>{badge}</a>')
    return '<nav class="tone-seg studio-switch" data-i18n-aria-label="views">' + "".join(tabs) + "</nav>"


SWITCH_STYLE = """
.studio-switch.tone-seg { display:grid; grid-template-columns:1.45fr 1fr .75fr 1fr; margin:12px;
  background:var(--tone-rail); padding:2.5px; gap:2px; border-radius:99px; flex-shrink:0; }
.studio-switch .tone-seg-item { display:flex; align-items:center; gap:3px; min-width:0; font-size:12px;
  height:31px; padding:6px 1px; border-radius:99px; color:var(--tone-ink-muted);
  white-space:nowrap; justify-content:center; text-decoration:none; }
.studio-switch a span { overflow:hidden; text-overflow:ellipsis; }
.studio-switch a[data-active=true], .studio-switch a:hover { font-weight:600; color:var(--tone-ink);
  background:var(--tone-bg-surface); border:none; box-shadow:0 1px 2px rgba(0,0,0,.08); }
.pr-count { padding:0 4px; border-radius:10px; background:var(--tone-ink); color:var(--tone-bg-surface);
  font:600 10px/16px system-ui; }
.pr-count:empty { display:none }
@media (min-width:961px) and (max-width:1250px) {
  .sidebar .studio-switch { margin-inline:5px }
  .sidebar .studio-switch a { font-size:11px }
}
"""

BADGE_CLIENT = """
function showActiveCount(n) {
  document.querySelectorAll('.studio-switch .pr-count').forEach(el => el.textContent = n || '');
}
async function refreshActiveCount() {
  if (document.hidden) return;
  try {
    const r = await fetch('/api/prs?counts=1');
    if (r.ok) showActiveCount((await r.json()).counts.active);
  } catch {} // Keep the last known count when offline.
}
window.addEventListener('focus', refreshActiveCount);
window.addEventListener('pageshow', e => { if (e.persisted) refreshActiveCount(); });
document.addEventListener('visibilitychange', refreshActiveCount);
setInterval(refreshActiveCount, 20000);
"""


SNAPSHOT_CLIENT = r"""
async function saveSnapshot(button) {
  const label = prompt(UI.t('snapshotPrompt'), '');
  if (label === null) return;
  button.disabled = true;
  UI.set(button,'saving');
  try {
    const response = await fetch('/api/en/snapshot', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({label:label.trim()})
    });
    const result = await response.json();
    if (!response.ok || !result.ok) throw new Error(result.error || '');
    return result.version;
  } catch (err) {
    showToast(UI.text('snapshotFailed', {detail:err.message ? ' · ' + err.message : ''}));
  } finally {
    button.disabled = false;
    UI.set(button,'snapshot');
  }
}
"""


# Manuscript views share the same compact navigation, touch targets and selection actions.
MOBILE_STYLE = """
.topbar .mobile-nav, .topbar .mobile-more, .nav-close, .nav-backdrop,
#sel-bubble .sel-preview, #sel-bubble .sel-dismiss { display:none; }
.modal-hdr .lang-toggle { margin-left:auto; margin-right:6px; }
.modal-hdr h3 { overflow-wrap:anywhere; min-width:0; }
.drawer-hdr { flex-wrap:wrap; }
#sel-bubble button { border:0; background:none; color:inherit; padding:0; cursor:pointer; font:inherit; }
#sel-bubble .sel-action { display:inline-flex; align-items:center; gap:6px; white-space:nowrap; }
@media (max-width:960px) {
  .topbar .mobile-nav, .nav-close { display:inline-flex; flex:none; }
  .topbar .mobile-nav, .nav-close, .sidebar :is(button,.tone-seg-item,.nav-item) {
    min-height:36px; min-width:36px; }
  .topbar .mobile-nav { font-size:18px; }
  .nav-close { margin-left:auto; }
  .sb-brand > div { min-width:0; overflow-wrap:anywhere; }
  body.nav-open { overflow:hidden; }
  aside.sidebar { display:none; position:fixed; z-index:55; inset:0 auto auto 0; width:min(320px,86vw);
    height:100dvh; box-shadow:var(--tone-shadow-popover); padding-bottom:env(safe-area-inset-bottom);
    overflow:auto; overscroll-behavior:contain; }
  aside.sidebar > * { flex-shrink:0; }
  aside.sidebar .sb-nav { min-height:96px; }
  body.nav-open aside.sidebar { display:flex; animation:slide-nav .18s ease-out; }
  body.nav-open .nav-backdrop { display:block; position:fixed; inset:0; background:var(--tone-scrim); z-index:54; }
  .sidebar .studio-switch a { white-space:normal; overflow-wrap:anywhere; height:auto; }
  @keyframes slide-nav { from { transform:translateX(-100%); } }
}
@media (pointer:coarse), (max-width:720px) {
  #sel-bubble { top:auto !important; left:50% !important; transform:translateX(-50%);
    bottom:calc(14px + env(safe-area-inset-bottom)); width:min(440px,100vw - 24px);
    height:auto; padding:6px 7px 6px 16px; gap:10px; z-index:48; border-radius:28px;
    background:var(--tone-bg-surface); border:1px solid var(--tone-border-strong);
    box-shadow:var(--tone-shadow-popover); color:var(--tone-ink); font-size:14px; }
  #sel-bubble .sel-preview { display:block; flex:1; font-size:13px; overflow:hidden;
    white-space:nowrap; text-overflow:ellipsis; color:var(--tone-ink-muted); }
  #sel-bubble .sel-action { border-radius:20px; background:var(--tone-primary);
    color:var(--tone-ink-on-primary); min-height:38px; padding-inline:14px; }
  #sel-bubble .sel-dismiss { display:block; width:36px; height:36px; flex:none; }
  #sel-bubble :is(svg,.sel-action span:not([data-i18n])) { display:none; }
  #sel-bubble .sel-action::before { content:"+"; }
  .pdf-page-stage { touch-action:manipulation; }
}
@media (max-width:720px) {
  body { -webkit-text-size-adjust:100%; }
  body:has(dialog[open], .drawer.open, .modal-scrim.open, .modal-scrim[style*="flex"]) { overflow:hidden; }
  aside.sidebar { max-height:85dvh; border-bottom-right-radius:20px; }
  :is(input,textarea,select), .edit-mirror { font-size:16px !important; }
  :is(button,select,input,.tone-btn,.tone-seg-item,.tone-switch-wrap) { min-height:36px; min-width:36px; }
  :is(button,.tone-btn,.tone-seg-item) { touch-action:manipulation; }
  body header.topbar { height:52px; min-height:52px; flex:none; flex-wrap:nowrap; display:grid;
    grid-template-columns:38px minmax(0,1fr) auto 38px; padding:5px 9px; gap:6px; overflow:visible;
    align-items:center; white-space:nowrap; }
  body header.topbar > .tb-group { min-width:0; justify-content:center; flex-wrap:nowrap; }
  body header.topbar .tone-btn:is(.mobile-nav,.mobile-more) { display:inline-flex; width:38px;
    height:38px; font-size:19px; padding:0; border:0; background:none; box-shadow:none; }
  body header.topbar .tone-btn.mobile-more { font-size:24px; }
  body header.topbar > .tb-group:has(> .tb-divider:only-child) { display:none; }
  body header.topbar .tone-btn:has(#total-cnt) { gap:5px; padding:0 10px; font-size:13px;
    border-radius:18px; white-space:nowrap; }
  body header.topbar .tone-btn:has(#total-cnt) svg { display:none; }
  body header.topbar #md-pair { padding:0 9px; min-width:0; max-width:100%; height:38px;
    font-size:14px; gap:4px; border-radius:12px; }
  #md-pair span { overflow:hidden; text-overflow:ellipsis; }
  #md-pair svg { flex:none; }
  .topbar .tone-seg:has(#mode-clean) { padding:2px; border-radius:24px; }
  body header.topbar :is(#mode-clean,#mode-redline) { height:36px; font-size:14px;
    padding:0 clamp(9px,3vw,18px); border-radius:22px; }
  .topbar :is(.tb-divider,kbd), .kbd-hint, #mobile-tools kbd { display:none; }
  .topbar #md-versions, .topbar #md-find { left:8px; right:8px; width:auto; max-width:none;
    max-height:75dvh; overflow:auto; overscroll-behavior:contain; }
  #md-find #md-query { width:0; min-width:0; flex:1; }
  #md-versions .tone-seg-item { white-space:normal; height:auto; overflow-wrap:anywhere; }
  #mobile-tools { position:fixed; inset:auto 0 0; width:min(100vw,500px); margin:0 auto;
    max-width:100vw; max-height:85dvh; padding:14px 18px calc(18px + env(safe-area-inset-bottom));
    overflow:auto; overscroll-behavior:contain; background:var(--tone-bg-surface); color:var(--tone-ink);
    border:1px solid var(--tone-border); border-radius:24px 24px 0 0; box-shadow:var(--tone-shadow-popover); }
  #mobile-tools[open] { display:grid; gap:14px; animation:sheet-up .18s ease-out; }
  @keyframes sheet-up { from { transform:translateY(24px); opacity:.4; } }
  #mobile-tools::backdrop { background:var(--tone-scrim); backdrop-filter:blur(3px); }
  #mobile-tools .tools-head, #mobile-tools .tools-row, #mobile-tools .tb-group {
    display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px; }
  #mobile-tools .tools-head { font-size:16px; }
  #mobile-tools .tools-row + .tools-row { border-top:1px solid var(--tone-border); padding-top:14px; }
  #mobile-tools .tools-row > *, #mobile-tools .tb-group > * { flex:1; min-width:0; }
  #mobile-tools .tools-row > :is(.tone-seg,.tb-group), #mobile-tools #pdf-ver { flex:1 0 100%; }
  #mobile-tools .tone-seg { display:flex; background:var(--tone-rail); border-radius:24px; padding:3px; }
  #mobile-tools .tone-seg-item { flex:1; font-size:14px; padding:0 5px; height:38px; border-radius:20px; }
  #mobile-tools .tone-btn, #mobile-tools select { height:40px; border-radius:11px;
    font-size:14px; padding-inline:9px; white-space:nowrap; text-decoration:none; }
  #mobile-tools .tools-row .lang-toggle { flex:0 0 62px; }
  #mobile-tools .tools-row:has(.lang-toggle) { justify-content:flex-end; }
  #mobile-tools .tone-btn[data-size=icon] { flex:none; width:40px; }
  #mobile-tools .tone-switch-wrap { justify-content:center; }
  #mobile-tools .tone-switch { width:44px; padding:4px; min-height:26px; }
  #mobile-tools .tone-switch::before { content:""; position:absolute; inset:-6px 0; }
  #mobile-tools .md-step { justify-content:space-between; flex:2; }
  #mobile-tools [hidden] { display:none; }
  #mobile-tools #redline-controls span { flex:none; }
  #mobile-tools #btn-redline { flex-basis:100%; }
  #mobile-tools button:disabled { opacity:.45; }
  .modal-scrim { padding:10px; }
  .modal-panel, .drawer, dialog.edit-panel { max-height:85dvh; max-width:calc(100vw - 20px);
    padding-bottom:calc(14px + env(safe-area-inset-bottom)); overflow:auto; overscroll-behavior:contain; }
  .modal-panel { padding-inline:14px; overflow-wrap:anywhere; }
  .modal-panel > * { flex-shrink:0; }
  .modal-foot { justify-content:flex-end; }
  #modal-quote { max-height:18dvh; }
  .drawer { inset:auto 0 0 auto; width:min(100vw,440px); max-width:100vw; height:85dvh;
    border-radius:20px 20px 0 0; }
  .drawer-hdr, .drawer-subbar, .md-filter-bar { flex-wrap:wrap; padding-inline:12px; }
  .drawer-body { min-height:0; }
  .drawer-body > * { flex-shrink:0; }
  .drawer .annot-hdr { flex-wrap:wrap; }
  #toast { left:12px; right:12px; bottom:calc(14px + env(safe-area-inset-bottom));
    max-width:calc(100vw - 24px); white-space:normal; transform:none; text-align:center; justify-content:center; }
  #toast-msg { white-space:normal; }
  .stage-grid:has(.content-well) { padding:10px 8px 70px; }
  body .content-well .chap { padding:14px 10px; border-radius:16px; }
  .chap-hdr { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:6px;
    padding-bottom:10px; margin-bottom:8px; }
  .chap-hdr-left { flex-direction:column; gap:4px; }
  .chap-title { font-size:17px; overflow-wrap:anywhere; }
  .chap-hdr-right { grid-column:1 / -1; font-size:12px; }
  .chap-hdr .file-edit { padding-inline:8px; }
  body .content-well .para:not(.role-table) { padding:7px 40px 7px 8px; min-height:44px;
    font-size:16px; line-height:1.78; overflow-wrap:anywhere; }
  body .content-well .para:has(.edit-trigger):not(.role-table,.role-h1,.role-h2,.role-h3,.role-section,.role-subsection) {
    min-height:76px; }
  body .content-well .para:is(.role-h1,.role-h2,.role-h3,.role-section,.role-subsection) {
    padding-right:78px; min-height:46px; }
  .content-well :is(.note-trigger,.edit-trigger) { opacity:1; width:36px; padding:0; border:0;
    box-shadow:none; background:none; font-size:12px; color:var(--tone-ink-muted); }
  .content-well .para :is(.note-trigger,.edit-trigger) { right:0; top:2px; }
  .content-well .para .edit-trigger { top:38px; }
  .content-well .para:is(.role-h1,.role-h2,.role-h3,.role-section,.role-subsection,.role-table) .edit-trigger {
    top:2px; right:38px; }
  .content-well .para:has(.has-annot-dot):not(.role-table) { padding-bottom:38px; }
  .content-well .para .has-annot-dot { top:auto; bottom:0; right:0; height:36px; }
  .content-well .para:has(.has-annot-dot) .edit-trigger { top:2px; right:38px; }
  body .content-well .para:has(.has-annot-dot):not(.role-table) { padding-right:78px; min-height:78px; }
  .content-well .para.role-table { padding:40px 0 5px; }
  .content-well .role-table .has-annot-dot { top:0; bottom:auto; right:76px; }
  .content-well .md-table-tools { height:36px; }
  .content-well :is(pre,.katex-display) { max-width:100%; overflow-x:auto; }
  .edit-panel, dialog.edit-panel { padding-inline:10px; min-width:0; }
  #scrollport .stage-grid { --stage-pad:8px; padding-block:10px 60px; }
  .pdf-page-hdr { position:sticky; left:8px; width:min(100%,100vw - 18px); }
  .pdf-annot-badge { min-height:0; min-width:0; }
  .pdf-annot-badge::after { content:""; position:absolute; inset:-10px; }
}
"""


POSITION_CLIENT = r"""
// Ignore boot-time scroll and lifecycle events until the initial anchor is in place.
let restoringPosition = true;
function readPosition(key) {
  try { return JSON.parse(localStorage.getItem(key)); }
  catch { return null; }
}

function trackReadingPosition(save, ...scrollers) {
  let timer, lastSave = -150;
  function flush() {
    clearTimeout(timer);
    timer = null;
    if (!restoringPosition) {
      lastSave = performance.now();
      save();
    }
  }
  function schedule() {
    if (restoringPosition || timer) return;
    const remaining = 150 - (performance.now() - lastSave);
    if (remaining > 0) timer = setTimeout(flush, remaining);
    else flush();
  }
  // A document listener also tracks nested scrollports mounted after startup.
  for (const el of scrollers) el.addEventListener('scroll', schedule, {passive:true, capture:el===document});
  window.addEventListener('pagehide', flush);
  document.addEventListener('visibilitychange', () => { if (document.hidden) flush(); });
  return flush;
}
"""


MOBILE_CLIENT = r"""
const phone = matchMedia('(max-width:720px)');
const coarse = matchMedia('(pointer:coarse)');
const touchUI = () => phone.matches || coarse.matches;

// Native touch selection menus stay above the text. The annotation action
// remains reachable below it, including after a handle is dragged.
function selectionActions(read, commit, dismiss) {
  const bar = document.getElementById('sel-bubble');
  const preview = document.createElement('span');
  preview.className = 'sel-preview';
  const close = document.createElement('button');
  close.className = 'sel-dismiss';
  UI.attr(close,'aria-label','clearSelection');
  close.textContent = '✕';
  bar.prepend(preview);
  bar.append(close);
  bar.onmousedown = e => e.preventDefault();
  bar.querySelector('.sel-action').onclick = commit;
  close.onclick = () => {
    dismiss();
    getSelection()?.removeAllRanges();
  };
  let timer;
  document.addEventListener('selectionchange', () => {
    if (!touchUI()) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      dismiss();
      if (!document.querySelector('#mobile-tools[open],.nav-open,.shell[inert],.edit-panel')) read();
    }, 140);
  });
  return quote => {
    if (touchUI()) document.getElementById('toast').classList.remove('show');
    preview.textContent = quote.replace(/\s+/g,' ').slice(0,72);
  };
}

function mobileControls(pdf, linkRedline = false) {
  const $ = id => document.getElementById(id);
  const bar = document.querySelector('header.topbar');
  const side = document.querySelector('aside.sidebar');
  const tablet = matchMedia('(max-width:960px)');
  side.id = 'studio-nav';
  bar.insertAdjacentHTML('afterbegin', '<button class="tone-btn mobile-nav" data-variant="ghost" data-size="icon" ' + UI.attrs("aria-label","nav") + ' aria-controls="studio-nav" aria-expanded="false">☰</button>');
  bar.insertAdjacentHTML('beforeend', '<button class="tone-btn mobile-more" data-variant="ghost" data-size="icon" ' + UI.attrs("aria-label","more") + ' aria-controls="mobile-tools" aria-expanded="false">⋯</button>');
  side.querySelector('.sb-brand').insertAdjacentHTML('beforeend',
    '<button class="tone-btn nav-close" data-size="icon" data-variant="ghost" ' + UI.attrs("aria-label","navClose") + '>✕</button>');
  const theme = $(pdf ? 'theme-btn' : 'mode-toggle');
  const language = $('lang-toggle');
  bar.querySelector(':scope > .tb-group:last-of-type').append(language, theme);
  // These overlays make the main toolbar inert.
  for (const header of document.querySelectorAll('.modal-hdr, .drawer-hdr')) {
    header.lastElementChild.before(UI.button());
  }
  const nav = bar.querySelector('.mobile-nav'), more = bar.querySelector('.mobile-more');
  const back = document.createElement('div');
  back.className = 'nav-backdrop';
  side.before(back);
  function showNav(open) {
    document.body.classList.toggle('nav-open', open);
    nav.setAttribute('aria-expanded', open);
    document.querySelector('.main-col').inert = open;
    (open ? side.querySelector('.nav-close') : nav).focus({preventScroll:true});
  }
  nav.onclick = () => showNav(true);
  back.onclick = () => showNav(false);
  side.addEventListener('click', e => {
    if (tablet.matches && e.target.closest('.nav-close, a, .page-chip, .outline-item')) showNav(false);
  }, true);
  tablet.addEventListener('change', () => { if (!tablet.matches) showNav(false); });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && document.body.classList.contains('nav-open')) showNav(false);
  });

  const sheet = document.createElement('dialog');
  sheet.id = 'mobile-tools';
  sheet.setAttribute('aria-labelledby','tools-title');
  sheet.innerHTML = '<div class="tools-head"><strong id="tools-title" data-i18n="more">' + UI.t("more") + '</strong>' +
    '<button class="tone-btn" data-variant="ghost" data-size="icon" ' + UI.attrs("aria-label","moreClose") + '>✕</button></div>';
  document.body.append(sheet);
  more.onclick = () => {
    sheet.showModal();
    more.setAttribute('aria-expanded', true);
  };
  sheet.onclose = () => more.setAttribute('aria-expanded', false);
  // Close before dispatching a command so search can focus the live input.
  sheet.addEventListener('click', e => {
    const bounds = sheet.getBoundingClientRect();
    const outside = e.target === sheet && (e.clientY < bounds.top || e.clientX < bounds.left || e.clientX > bounds.right);
    if (outside || e.target.closest('a,button:not([onclick^="stepZoom"])')) sheet.close();
  }, true);
  sheet.onchange = e => { if (e.target === $('zoom-select')) sheet.close(); };

  // Move actual toolbar elements, preserving handlers, selected values and
  // disabled states. Mark their slots for restoration on rotation or resize.
  const slots = new Map();
  function group(...controls) {
    const row = document.createElement('div');
    row.className = 'tools-row';
    for (const control of controls.filter(Boolean)) {
      const slot = document.createComment('toolbar');
      control.before(slot);
      slots.set(control, slot);
      row.append(control);
    }
    if (row.childElementCount) sheet.append(row);
    return row;
  }
  function adapt() {
    if (pdf) {
      UI.set($('mode-clean'), phone.matches ? 'clean' : 'pdf.modeClean');
      UI.set($('mode-redline'), phone.matches ? 'redline' : 'pdf.modeRedline');
    }
    if (!phone.matches) {
      sheet.close();
      for (const [control, slot] of slots) {
        if (sheet.contains(control)) slot.replaceWith(control);
        else slot.remove();
      }
      slots.clear();
      sheet.querySelectorAll('.tools-row').forEach(row => row.remove());
      return;
    }
    if (slots.size) return;
    group(language, theme);
    if (pdf) {
      group($('clean-controls'), $('redline-controls'));
      group($('tool-text').parentElement);
      const zoom = $('zoom-select');
      group(zoom.previousElementSibling, zoom, zoom.nextElementSibling);
      group($('pdf-download'));
    } else {
      group($('btn-inline').parentElement, $('en-raw'), $('sw-changes').parentElement);
      group(bar.querySelector('.md-step'), $('md-search'));
      const actions = group($('md-snapshot'), $('en-snapshot')?.parentElement);
      if (linkRedline) {
        actions.insertAdjacentHTML('beforeend',
          '<a class="tone-btn" data-variant="secondary" href="/pdf?mode=redline">' + UI.html("redlineLink") + '</a>');
        if (!actions.isConnected) sheet.append(actions);
      }
    }
  }
  // Let the intermediate-width snapshot controls settle before collecting them.
  phone.addEventListener('change', () => requestAnimationFrame(adapt));
  adapt();
}
"""


MD_STYLE = r"""
/* Shared text review tools and reading layout. */
html { scroll-behavior:auto; overflow-anchor:none; }
.chap, .content-well button, .margin-card { scroll-margin-top:var(--md-offset,68px); }
aside.sidebar { width:256px; }
.sb-brand { padding:14px 14px 10px; border-bottom:1px solid var(--tone-border); }
.sb-brand-title { font-size:14px; }
.sb-brand-ver { font-size:11.5px; }
.nav-item { gap:5px; }
.nav-title { white-space:normal; overflow-wrap:anywhere; }
.nav-stat { font-variant-numeric:tabular-nums; }
.topbar { padding:9px clamp(14px,2vw,28px); gap:12px; }
.topbar .tb-group { gap:8px; }
.topbar .tone-seg-item { padding-inline:10px; }
.topbar .tone-btn { padding-inline:11px; }
.topbar .tone-btn[data-size=icon] { padding:0; }
.topbar .tone-seg, .md-filters { border-radius:99px; background-color:var(--tone-rail); }
.topbar .tone-switch-wrap { margin-inline:6px; }
.topbar button:disabled, .md-table-tools button:disabled { opacity:.38; cursor:default; }
.md-popover { position:absolute; top:calc(100% + 5px); padding:14px; border:1px solid var(--tone-border);
  background:var(--tone-bg-popover); box-shadow:var(--tone-shadow-popover); border-radius:14px; }
#md-versions { left:14px; width:min(592px,100vw - 28px); display:grid; gap:12px; }
#md-versions .tone-seg { background:none; display:flex; flex-wrap:wrap; }
#md-versions .tone-seg-item { padding-inline:8px; font-size:12px; }
#md-versions label { font-size:12px; color:var(--tone-ink-muted); display:grid;
  grid-template-columns:40px minmax(0,1fr); align-items:center; gap:4px; }
#md-versions select { width:100%; min-width:0; }
#md-versions .tb-divider, #md-versions .arrow-sep { display:none; }
#md-versions[hidden], #md-find[hidden], [hidden].md-table-tools, [hidden].md-step { display:none; }
.md-step, #md-find, .md-filter-bar, .md-table-tools { display:flex; align-items:center; gap:4px; }
.md-step { padding-inline:2px; }
#md-step-count, #md-result, #md-filter-count { font-size:12px; white-space:nowrap; color:var(--tone-ink-muted); }
#md-step-count { text-align:center; min-width:72px; }
#md-find { right:14px; max-width:calc(100vw - 28px); padding:8px; }
#md-find input { width:230px; min-width:0; height:34px; padding:0 10px; font-size:14px; }
#md-find button { flex-shrink:0; }
#md-result { margin-inline:5px; }
::highlight(md-hits) { background:rgba(250,196,28,.32); color:inherit; }
::highlight(md-hit) { background:#ffbc42; color:#231b06; }
.md-current, .annot-linked { outline:2px solid var(--tone-accent); outline-offset:2px; }
.md-current { outline-color:color-mix(in srgb,var(--tone-accent) 55%,transparent); }
.md-cite, .chap-file code { white-space:normal; overflow-wrap:anywhere; }
.chap-file, .chap-hdr-left, .chap { min-width:0; max-width:100%; }
.sbs-cell { padding-right:44px; }
.para .note-trigger, .sbs-cell .note-trigger { padding:0; width:27px; justify-content:center; right:4px; }
.note-trigger span { display:none; }
.sbs-row.role-table .note-trigger, .sbs-row.role-table-full .note-trigger, .para.role-table .note-trigger {
  top:0; right:4px; }
.para.role-table, .role-table .sbs-cell, .role-table-full .sbs-cell { padding-top:26px; }
body[data-md-mode=clean] :is(.nav-stat,.sb-summary,.chap-hdr-right,.chap-file,.tone-switch-wrap,.md-step,.tb-divider) {
  display:none; }
body[data-md-mode=clean] .chap { max-width:980px; margin-inline:auto; }
.clean-para:not(.role-table) { max-width:810px; padding:6px 44px; margin:auto; font-size:16px; line-height:1.92; }
.view-inline .para:not(.role-table) { max-width:900px; margin:auto; line-height:1.88; }
.md-empty { padding:28px; text-align:center; color:var(--tone-ink-muted); }

/* Keep short measurements and identifiers intact inside a local scroll area. */
.md-table-wrap { position:relative; scrollbar-width:thin; scrollbar-color:var(--tone-border-control-soft) transparent;
  overscroll-behavior-inline:contain; }
table.md-table :is(td,th) { word-break:normal; min-width:5em; overflow-wrap:normal; }
table.md-table td .md-code { white-space:nowrap; padding:0 3px; font-size:inherit; }
.md-wide .md-table { min-width:var(--md-table-min); }
.md-wide table.md-table :is(th,td):first-child { min-width:7em; }
.md-wide table.md-table tr > :nth-child(2) { min-width:8em; }
.md-wide table.md-table tr > :first-child {
  position:sticky; left:0; z-index:1; background-color:var(--tone-bg-surface);
  box-shadow:1px 0 var(--tone-border);
}
.md-wide table.md-table tr > th:first-child { background-color:var(--tone-bg-subtle); }
.md-wide :is(.tbl-ins tr, .tr-ins) > :first-child,
.md-wide tr > .td-ins:first-child { background:linear-gradient(var(--tone-success-soft) 0 0),var(--tone-bg-surface); }
.md-wide :is(.tbl-del tr, .tr-del) > :first-child,
.md-wide tr > .td-del:first-child { background:linear-gradient(var(--tone-danger-soft) 0 0),var(--tone-bg-surface); }
.md-table-tools { height:26px; font-size:12px; color:var(--tone-ink-muted); user-select:none; }
.sbs-cell .md-table-tools, .para .md-table-tools { position:absolute; top:0; left:6px; right:40px; }
.md-table-tools button { padding:0 6px; height:24px; background:none; border-radius:5px; color:inherit;
  font:inherit; border:0; cursor:pointer; display:flex; align-items:center; }
.md-table-tools button[hidden] { display:none; }
.md-table-tools button:hover:not(:disabled) { background:var(--tone-bg-hover); color:var(--tone-ink); }
.md-table-tools button:last-child { margin-left:auto; }
table.sbs:has(.md-expanded), table.sbs:has(.md-expanded) > :is(tbody,thead) { display:block; }
table.sbs:has(.md-expanded) > :is(tbody,thead) > tr {
  display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); }
table.sbs:has(.md-expanded) > thead > tr > th { width:auto; }
table.sbs:has(.md-expanded) > tbody > tr > td { min-width:0; }
table.sbs:has(.md-expanded) > tbody > tr > td[colspan], tr.md-expanded > td { grid-column:1 / -1; }
.md-expanded > td::before { content:attr(data-version); display:block; font-size:12px; font-weight:600; }
.md-expanded .md-table-tools { display:flex; }
.md-table-wrap:focus-visible { outline:2px solid var(--tone-accent); outline-offset:1px; }

/* Annotation controls, linked cards and accessible overlays. */
aside.margin-rail { transition:none; }
.margin-card { transition:border-color .15s, box-shadow .15s; }
.margin-card.active, .drawer-item.active { border-color:var(--tone-accent); }
.has-annot-dot, .para:hover .has-annot-dot, .sbs-cell:hover .has-annot-dot {
  pointer-events:auto; opacity:1; cursor:pointer; font-family:inherit; right:3px; top:8px; }
.para:has(.has-annot-dot) .note-trigger, .sbs-cell:has(.has-annot-dot) .note-trigger { top:35px; }
:is(.role-table,.role-table-full) .has-annot-dot { top:1px; right:38px; }
:is(.role-table,.role-table-full) :is(.sbs-cell,.para):has(.has-annot-dot) .note-trigger,
.para.role-table:has(.has-annot-dot) .note-trigger { top:0; }
:is(.sbs-cell,.para):has(.has-annot-dot) .md-table-tools { right:80px; }
.md-context { display:flex; justify-content:space-between; gap:8px; margin-bottom:6px;
  font-size:11.5px; line-height:1.5; color:var(--tone-ink-muted); overflow-wrap:anywhere; }
.md-context span:last-child { flex-shrink:0; }
.md-resolved .annot-tag { color:var(--tone-success-ink); background:var(--tone-success-soft); }
.md-resolved .annot-text { color:var(--tone-ink-muted); }
.drawer-item .annot-quote, #modal-quote { -webkit-line-clamp:unset; overflow:auto; max-height:120px; }
.drawer-title { flex:1; }
.md-filter-bar { justify-content:space-between; padding:12px 16px 0; }
.md-filters .tone-seg-item { font-size:12px; padding:0 9px; height:28px; }
.drawer-body { overscroll-behavior:contain; }
#modal-bg { z-index:65; }
.modal-panel { max-height:94dvh; overflow:auto; }
#toast.md-error svg { display:none; }
#toast.md-error { color:var(--tone-danger-ink); }
@media (max-width:1520px) {
  .topbar { gap:6px; padding-inline:10px; }
  .topbar .tb-group { gap:4px; }
  .topbar .tone-seg-item, .topbar .tone-btn { font-size:12px; padding-inline:6px; }
  .topbar .tone-switch-wrap { margin-inline:1px; font-size:12px; }
  .topbar kbd { display:none; }
}
@media (max-width:1140px) {
  aside.sidebar { width:220px; }
  .stage-grid { padding:14px 12px 60px; }
  .chap { padding:16px; }
}
@media (max-width:720px) {
  .view-sbs { overflow-x:auto; }
  .content-well table.sbs > tbody > tr > td:not([colspan]) { padding:8px 6px; font-size:16px; }
  .content-well .sbs-row:not(.role-table,.role-table-full) .sbs-cell:has(.note-trigger) {
    padding:0 0 38px; }
  .content-well .sbs-row:not(.role-table,.role-table-full) .sbs-cell :is(.edit-trigger,.note-trigger,.has-annot-dot) {
    top:auto !important; bottom:0; }
  .content-well .sbs-cell .edit-trigger { right:38px; }
  .content-well .sbs-cell .has-annot-dot { right:78px; }
}
"""


EDIT_STYLE = """
.md-code-block { white-space:pre-wrap; overflow-wrap:anywhere; margin:0; font:13px/1.65 var(--tone-font-mono); }
.chap-hdr .file-edit { height:28px; font-size:12px; padding:0 10px; margin-left:auto; }
.para .edit-trigger, .sbs-cell .edit-trigger {
  position:absolute; top:6px; right:35px; z-index:3; opacity:0; transition:opacity .12s;
  height:26px; padding:0 7px; font-size:12px; color:var(--tone-ink-secondary); }
:is(.para,.sbs-cell):hover .edit-trigger, .edit-trigger:focus-visible { opacity:1; }
@media (hover:none) { .para .edit-trigger, .sbs-cell .edit-trigger { opacity:1; } }
:is(.role-table,.role-table-full) .edit-trigger, .para.role-table .edit-trigger { top:0; }
:is(.para,.sbs-cell):has(.edit-trigger) .md-table-tools { right:90px; }
:is(.para,.sbs-cell):has(.edit-trigger):has(.has-annot-dot) .md-table-tools { right:130px; }
:is(.role-table,.role-table-full) .has-annot-dot, .para.role-table .has-annot-dot { right:84px; }
.sbs-row:not(.role-table,.role-table-full) .sbs-cell:has(.edit-trigger),
.para:not(.role-table):has(.edit-trigger) { padding-right:82px; }
#md-snapshot { white-space:nowrap; }
#md-versions { max-height:75vh; overflow:auto; }
"""


EDIT_PANEL_STYLE = """
.edit-panel {
  color:var(--tone-ink); background:var(--tone-bg-surface); border:1px solid var(--tone-border-control);
  box-shadow:var(--tone-shadow-card); padding:14px; margin:8px 0 14px; border-radius:14px;
  font:13px/1.55 var(--tone-font-sans); text-align:left; min-width:0; overflow-wrap:anywhere; }
.edit-panel[hidden], .edit-panel [hidden] { display:none !important; }
dialog.edit-panel { margin:auto; width:min(900px,94vw); max-height:92dvh; padding:20px; }
dialog.edit-panel::backdrop { background:var(--tone-scrim); backdrop-filter:blur(3px); }
.edit-head, .edit-foot { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.edit-head strong { font-weight:600; font-size:14px; }
.edit-file, .edit-keys { color:var(--tone-ink-muted); font-size:12px; }
.edit-keys { margin-right:auto; }
.edit-hint { color:var(--tone-ink-secondary); margin-top:3px; }
.edit-panel .edit-body { position:relative; margin:12px 0; overflow:hidden; border-radius:9px;
  background:var(--tone-bg-input); border:1px solid var(--tone-border-control); }
.edit-panel .edit-body:focus-within { border-color:var(--tone-accent); box-shadow:var(--tone-shadow-focus); }
.edit-panel textarea, .edit-mirror {
  display:block; width:100%; padding:12px 14px 12px 56px; font:14px/23px var(--tone-font-mono);
  tab-size:4; white-space:pre-wrap; overflow-wrap:break-word; word-break:normal;
  text-align:left; letter-spacing:normal; border:0; margin:0; box-sizing:border-box; }
.edit-panel textarea { min-height:95px; max-height:46vh; color:var(--tone-ink); background:transparent;
  outline:none; resize:none; overflow-y:auto; }
dialog.edit-panel textarea { min-height:42vh; max-height:59vh; }
.edit-mirror { position:absolute; left:0; top:0; color:transparent; pointer-events:none; user-select:none; }
.edit-mirror div { position:relative; min-height:23px; }
.edit-mirror div:before { content:attr(data-line); position:absolute; left:-55px; top:0; width:42px;
  font-size:11.5px; color:var(--tone-ink-muted); text-align:right; font-variant-numeric:tabular-nums; }
.edit-error { margin:10px 0; color:var(--tone-danger-ink); font-weight:550; }
.edit-panel details { margin:8px 0; }
.edit-panel summary { cursor:pointer; }
.edit-panel pre { padding:10px; background:var(--tone-bg-subtle); white-space:pre-wrap; max-height:22vh;
  overflow:auto; font:12px/1.6 var(--tone-font-mono); }
.edit-panel button:disabled { cursor:wait; opacity:.6; }
.is-editing-inplace > :is(.para-body,.sbs-text,.prose:last-child,.edit-trigger,.note-trigger,.has-annot-dot) {
  display:none !important; }
.block:has(.edit-inplace) .edit-trigger { visibility:hidden; }
.is-editing-inplace > .edit-inplace {
  background:none; border:0; box-shadow:none; padding:0; margin:0; width:100%; }
.edit-inplace :is(.edit-head,.edit-mirror,.edit-keys) { display:none; }
.edit-inplace .edit-body { background:none; margin:0; border:0; border-radius:3px; }
.edit-inplace .edit-body:focus-within { box-shadow:0 0 0 2px color-mix(in srgb,var(--tone-accent) 22%,transparent); }
.is-editing-inplace .edit-inplace textarea {
  display:block; padding:0; min-height:0; max-height:none; overflow:hidden; border-radius:0;
  color:var(--tone-ink); overflow-wrap:anywhere; }
.edit-inplace .edit-foot { margin-top:7px; gap:4px; justify-content:flex-end; }
.edit-inplace .edit-file { margin-right:auto; background:var(--tone-bg-subtle);
  padding:1px 6px; border-radius:6px; font:11px/1.7 var(--tone-font-mono); }
.edit-inplace .edit-foot button { padding:4px 7px; height:auto; min-height:28px; font-size:12px;
  white-space:normal; max-width:100%; line-height:1.4; border-radius:7px; }
.edit-inplace kbd { font:inherit; color:inherit; padding:0; border:none; background:none;
  opacity:.75; margin-left:3px; }
.edit-inplace .edit-hint { font-size:12px; margin:5px 0 0; }
.edit-inplace .edit-foot .edit-note { flex:1 1 86px; min-width:0; width:86px;
  margin:0; padding:3px 6px; min-height:28px; font-size:12px; background:transparent; }
.tex-mode { display:inline-flex; gap:2px; padding:2px; border-radius:8px; background:var(--tone-bg-subtle); }
:is(.pdf-editor,.edit-inplace) .tex-mode button { font:500 12px/1.4 var(--tone-font-sans); border:0; min-height:24px;
  background:transparent; color:var(--tone-ink-muted); padding:3px 7px; cursor:pointer; }
:is(.pdf-editor,.edit-inplace) .tex-mode button[aria-pressed=true] { background:var(--tone-bg-surface); color:var(--tone-ink);
  box-shadow:0 1px 3px #0002; }
.source-mode { padding:2px 6px; font:12px/1.5 var(--tone-font-sans); color:var(--tone-ink-muted);
  background:var(--tone-bg-subtle); border-radius:6px; }
.tex-visual { white-space:pre-wrap; overflow-wrap:anywhere; min-height:1lh; outline:none; cursor:text; }
.tex-bold { font-weight:700; }
.tex-italic { font-style:italic; }
.tex-mono { font-family:var(--tone-font-mono); }
.tex-chip { display:inline-block; max-width:100%; margin-inline:.13em; padding:0 .34em; border-radius:5px;
  vertical-align:middle; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; cursor:pointer;
  font:500 .83em/1.55 var(--tone-font-sans); background:color-mix(in srgb,var(--tone-accent) 9%,transparent);
  color:var(--tone-ink); box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--tone-accent) 12%,transparent); }
.tex-chip:hover { box-shadow:inset 0 0 0 1px var(--tone-accent); }
.tex-chip:is(.tex-cite,.tex-ref) { color:var(--blue,var(--tone-accent)); }
.tex-chip:is(.tex-label,.tex-comment) { font-size:.75em; color:var(--tone-ink-muted); }
.tex-chip.tex-math { font-size:.93em; }
.tex-chip.tex-math .katex { font-size:1.05em; }
#toast.show:has(a) { pointer-events:auto; }
#toast a { color:var(--tone-ink); margin-left:10px; text-decoration:underline; }
@media(max-width:720px) {
  .edit-keys { display:none; }
  .edit-panel { padding:10px; }
  .edit-panel textarea, .edit-panel .edit-mirror { padding:10px 8px 10px 40px; line-height:24px; }
  .edit-mirror div { min-height:24px; }
  .edit-mirror div:before { left:-40px; width:31px; }
  .edit-foot { justify-content:flex-end; gap:6px; }
  .edit-foot button { padding-inline:9px; font-size:13px; }
  .edit-inplace .edit-foot :is(button,.edit-note) { min-height:44px; }
  .edit-inplace .edit-foot button { flex:auto; }
  .edit-inplace .edit-foot .edit-note { min-height:44px; font-size:16px; flex-basis:104px; }
  :is(.pdf-editor,.edit-inplace) .tex-mode button { min-height:44px; }
  .tex-visual { font-size:16px !important; }
  .edit-inplace .edit-foot kbd { display:none; }
  .content-well .sbs-row .sbs-cell.is-editing-inplace:has(.edit-trigger) { padding-bottom:0; }
}
"""


EDIT_TEMPLATE = """
<template id="edit-template">
  <div class="edit-head"><strong id="edit-title"></strong><span class="edit-file"></span></div>
  <div class="edit-hint"></div>
  <div class="edit-body">
    <div class="edit-mirror" aria-hidden="true"></div>
    <textarea id="source-input" aria-labelledby="edit-title" spellcheck="false" autocorrect="off"
      autocapitalize="off" autocomplete="off" rows="3"></textarea>
  </div>
  <div class="edit-error" role="alert" hidden></div>
  <details hidden><summary></summary><pre></pre></details>
  <div class="edit-foot">
    <span class="edit-keys"></span>
    <button type="button" class="tone-btn" data-variant="ghost" id="edit-cancel"></button>
    <button type="button" class="tone-btn" data-variant="secondary" id="edit-merge" hidden></button>
    <button type="button" class="tone-btn" data-variant="primary" id="edit-save"></button>
    <button type="button" class="tone-btn" data-variant="primary" id="edit-build" hidden></button>
  </div>
</template>
"""


# Keep full-file serialization and parsing of large conflict responses off the UI thread.
EDIT_WORKER = b"""
self.onmessage = async ({data: {isLatex, revision, payload}}) => {
  try {
    const response = await fetch(isLatex ? '/api/en/edit' : '/api/md/edit', {
      method:'POST', headers:{'Content-Type':'application/json','If-Match':revision},
      body:JSON.stringify(payload)
    });
    self.postMessage({status:response.status, result:await response.json()});
  } catch (error) {
    self.postMessage({error:error.message});
  }
};
"""


# The model is independent of the browser. An unsupported construct fails closed.
TEX_MODEL = r"""
const texModel = (() => {
  const formats = new Map([['para','bold'],['paragraph','bold'],['textbf','bold'],
    ['emph','italic'],['textit','italic'],['texttt','mono']]);
  const reference = /^(?:ref|eqref|autoref|cref|Cref|pageref)$/;
  const escaped = /\\([%&_#$])/g;
  const display = raw => raw.replace(escaped,'$1');
  const encode = text => text.replace(/[\\%&_#${}^~]/g, ch =>
    ({'\\':'\\textbackslash{}','^':'\\textasciicircum{}','~':'\\textasciitilde{}'})[ch] || '\\'+ch);

  // A single cursor walks balanced arguments, including nested groups inside chips.
  // Never derive source from rendered math, citation labels or preview HTML.
  function parse(raw) {
    let pos = 0;
    const command = /\\([a-zA-Z@]+|[^\r\n])/uy;
    const argument = /[ \t]*([\[{])/y;
    const fail = () => { throw new SyntaxError('Unsupported TeX prose'); };
    function scan(stop, depth, math) {
      if (depth > 64) fail();
      const tokens = [];
      let start = pos;
      function flush() {
        if (pos > start) {
          const source = raw.slice(start,pos);
          tokens.push({kind:'text',raw:source,value:display(source)});
        }
      }
      while (pos < raw.length) {
        const c = raw[pos];
        if (raw.startsWith('$$',pos)) fail();
        if (stop && raw.startsWith(stop,pos)) {
          flush();
          pos += stop.length;
          return tokens;
        }
        if (c === '}' || c === '&') fail();
        if (c === '\\' && /[%&_#$]/.test(raw[pos+1])) { pos+=2; continue; }
        const tie = c === '~' && /^~\\(?:cite[a-zA-Z]*|ref|eqref|autoref|cref|Cref|pageref)\b/.test(raw.slice(pos));
        if (!tie && !'\\$%{'.includes(c) && !(c === '[' && stop === ']')) { pos++; continue; }
        flush();
        const from = pos;
        let kind = 'macro', label, children, open;
        if (c === '%') {
          // Include the line ending so edits after the chip cannot become a comment.
          pos += /^[^\r\n]*(?:\r\n?|\n)?/.exec(raw.slice(pos))[0].length;
          kind = 'comment';
        } else if (c === '$' || raw.startsWith('\\(',pos)) {
          if (math) fail();
          const end = c === '$' ? '$' : '\\)';
          pos += end.length;
          const inner = pos;
          scan(end,depth+1,true);
          label = raw.slice(inner,pos-end.length);
          kind = 'math';
        } else if (c === '{' || c === '[') {
          pos++;
          scan(c === '{' ? '}' : ']',depth+1,math);
        } else {
          if (tie) pos++;
          command.lastIndex = pos;
          const match = command.exec(raw);
          if (!match) fail();
          const name = match[1];
          pos = command.lastIndex;
          if (['begin','end','verb','Verb','verbdef','lstinline','mintinline','(',')','[',']'].includes(name)) fail();
          const star = raw[pos] === '*';
          if (star) pos++;
          const args = [];
          while (true) {
            argument.lastIndex = pos;
            const arg = argument.exec(raw);
            if (!arg) break;
            const brace = arg[1] === '{';
            pos = argument.lastIndex;
            const inner = pos;
            const parts = scan(brace ? '}' : ']',depth+1,math);
            args.push({brace,inner,parts,text:raw.slice(inner,pos-1)});
          }
          const first = args.find(a=>a.brace);
          if (formats.has(name) && !star && args.length===1 && first) {
            kind = formats.get(name);
            open = raw.slice(from,first.inner);
            children = first.parts;
          } else if (first && (/^cite/.test(name) || reference.test(name) || name === 'label')) {
            kind = name === 'label' ? 'label' : reference.test(name) ? 'ref' : 'cite';
            label = first.text;
          }
        }
        tokens.push({kind,raw:raw.slice(from,pos),label,open,children});
        start = pos;
      }
      if (stop) fail();
      flush();
      return tokens;
    }
    try {
      const tokens = scan('',0,false);
      return serialize(tokens) === raw ? tokens : null;
    } catch (err) {
      if (err instanceof SyntaxError) return null;
      throw err;
    }
  }

  function serialize(tokens, selection) {
    let result = '';
    function write(items) {
      let previous;
      for (const token of items) {
        // Typing next to a bare control word must not extend its name.
        if (previous?.kind === 'macro' && /^\\[a-zA-Z@]+$/.test(previous.raw) &&
            token.kind === 'text' && /^[a-zA-Z@]/.test(token.value)) result += '{}';
        if (previous?.kind === 'comment' && !/[\r\n]$/.test(previous.raw)) result += '\n';
        if (token.kind === 'text') {
          result += token.raw != null && display(token.raw) === token.value ? token.raw : encode(token.value);
        } else if (token.children) {
          result += token.open;
          write(token.children);
          result += '}';
        } else {
          if (selection && token.node === selection.node) selection.at = result.length;
          result += token.raw;
        }
        previous = token;
      }
    }
    write(tokens);
    return result;
  }
  return {parse,serialize,display};
})();
"""



TEX_VISUAL = r"""
function texChip(token, refs) {
  const chip = document.createElement('span');
  chip.className = 'tex-chip tex-' + token.kind;
  chip.contentEditable = 'false';
  chip.dataset.raw = token.raw;
  UI.attr(chip,'title','edit.chip',{raw:token.raw});
  const key = token.label;
  switch (token.kind) {
    case 'cite':
      if (key) chip.textContent = '[' + key + ']';
      else UI.set(chip,'edit.citation');
      break;
    case 'ref':
      if (refs.get(key) || key) chip.textContent = refs.get(key) || key;
      else UI.set(chip,'edit.reference');
      break;
    case 'label': chip.textContent = '#' + key; break;
    case 'comment': UI.set(chip,'edit.comment'); break;
    case 'math':
      try { katex.render(key,chip,{trust:false,throwOnError:true,strict:'ignore',output:'html'}); }
      catch { chip.textContent = token.raw; }
      break;
    default: chip.textContent = token.raw === '\\ ' ? '␣' : token.raw;
  }
  return chip;
}

// Keep the textarea as the canonical draft for both save paths. Only the visual
// DOM needs to know how wrappers, chips and plain text map to source offsets.
function initTexEditor(panel, input, block, file, at) {
  if (!/\.(tex|bib)$/i.test(file)) return;
  const foot = panel.querySelector('.edit-foot');
  const eligible = /\.tex$/i.test(file) && ['paragraph','para'].includes(block?.kind);
  const initial = eligible && texModel.parse(input.value);
  if (!initial) {
    const pill = document.createElement('span');
    pill.className = 'source-mode';
    UI.set(pill,block ? 'edit.complex' : 'edit.sourceMode');
    panel.querySelector('.edit-file').after(pill);
    return;
  }
  const mode = document.createElement('div');
  mode.className = 'tex-mode';
  mode.setAttribute('role','group');
  UI.attr(mode,'aria-label','edit.mode');
  mode.innerHTML = '<button type="button"></button><button type="button"></button>';
  const [rich, source] = mode.children;
  UI.set(rich,'edit.visual');
  UI.set(source,'edit.source');
  panel.querySelector('.edit-file').after(mode);
  const warning = document.createElement('div');
  warning.className = 'edit-hint';
  warning.setAttribute('role','status');
  warning.hidden = true;
  foot.before(warning);
  const visual = document.createElement('div');
  visual.className = 'tex-visual';
  visual.contentEditable = 'true';
  visual.setAttribute('role','textbox');
  UI.attr(visual,'aria-label','edit.visualLabel');
  visual.setAttribute('aria-multiline','true');
  visual.spellcheck = false;
  visual.style.cssText = input.style.cssText;
  visual.style.removeProperty('height');
  visual.hidden = true;
  input.before(visual);
  const refs = new Map(block?.refs ? Object.entries(block.refs) :
    [...panel.parentElement.querySelectorAll('.ref[title]')].map(el=>[el.title,el.textContent]));
  const originals = new WeakMap();
  const pref = 'prs_tex_edit_mode';
  function select(richMode, remember) {
    warning.hidden = true;
    input.hidden = richMode;
    visual.hidden = !richMode;
    rich.setAttribute('aria-pressed',richMode);
    source.setAttribute('aria-pressed',!richMode);
    if (remember) {
      try { localStorage.setItem(pref,richMode ? 'visual' : 'source'); } catch {}
    }
  }

  function showVisual(tokens, offset, remember) {
    if (!tokens) {
      UI.set(warning,'edit.complexWarning');
      warning.hidden = false;
      input.focus({preventScroll:true});
      return;
    }
    let caret, pos = 0;
    function paint(parent, items) {
      for (const t of items) {
        const start = pos;
        if (t.kind === 'text') {
          const node = document.createTextNode(t.value);
          originals.set(node,t.raw);
          parent.append(node);
          if (!caret && offset>=pos && offset<=pos+t.raw.length) {
            caret = [node,texModel.display(t.raw.slice(0,offset-pos)).length];
          }
        } else if (t.children) {
          const span = document.createElement('span');
          span.className = 'tex-' + t.kind;
          span.dataset.open = t.open;
          parent.append(span);
          pos += t.open.length;
          paint(span,t.children);
        } else {
          if (!caret && offset>=pos && offset<pos+t.raw.length) caret = [parent,parent.childNodes.length];
          parent.append(texChip(t,refs));
        }
        pos = start + t.raw.length;
      }
    }
    visual.replaceChildren();
    paint(visual,tokens);
    select(true,remember);
    visual.focus({preventScroll:true});
    if (caret) getSelection().collapse(...caret);
    else getSelection().collapse(visual,offset ? visual.childNodes.length : 0);
  }

  function read(parent) {
    const items = [];
    for (const node of parent.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        items.push({kind:'text',raw:originals.get(node),value:node.data});
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        if (node.matches('.tex-chip')) {
          const kind = node.classList.contains('tex-comment') ? 'comment' : 'macro';
          items.push({node,kind,raw:node.dataset.raw});
        } else if (node.dataset.open) {
          items.push({open:node.dataset.open,children:read(node)});
        } else if (node.tagName === 'BR') {
          if (node.nextSibling) items.push({raw:'\n'});
        } else {
          // Browsers may introduce divs, line breaks or spans during IME input.
          if (node.matches('div,p') && node.previousSibling) items.push({raw:'\n'});
          items.push(...read(node));
        }
      }
    }
    return items;
  }
  function sync(selection) {
    input.value = texModel.serialize(read(visual),selection);
    input.dispatchEvent(new Event('input'));
  }
  function showSource(chip) {
    if (!input.hidden) return input.focus({preventScroll:true});
    const selection = chip ? {node:chip} : null;
    select(false,true);
    sync(selection);
    input.focus({preventScroll:true});
    if (selection) input.setSelectionRange(selection.at,selection.at+chip.dataset.raw.length);
  }
  rich.onclick = () => {
    if (!visual.hidden) return visual.focus({preventScroll:true});
    showVisual(texModel.parse(input.value),input.selectionStart,true);
  };
  source.onclick = () => showSource();
  visual.ondblclick = e => {
    const chip = e.target.closest('.tex-chip');
    if (chip) { e.preventDefault(); e.stopPropagation(); showSource(chip); }
  };
  visual.oninput = () => sync();
  visual.onpaste = e => {
    e.preventDefault();
    document.execCommand('insertText',false,e.clipboardData.getData('text/plain'));
  };
  visual.ondrop = e => e.preventDefault();
  visual.onbeforeinput = e => {
    if (e.inputType.startsWith('format')) e.preventDefault();
  };
  let preferSource = false;
  try { preferSource = localStorage.getItem(pref)==='source'; } catch {}
  if (preferSource) select(false,false);
  else showVisual(initial,at,false);
}
function focusEditor(input) {
  if (input) (input.hidden ? input.parentElement.querySelector('.tex-visual') : input).focus();
}
function lockVisual(panel, busy) {
  const el = panel.querySelector('.tex-visual');
  if (!el) return;
  el.inert = busy;
  if (!busy && el.isConnected && !el.hidden && document.activeElement === document.body) {
    el.focus({preventScroll:true});
  }
  for (const button of panel.querySelectorAll('.tex-mode button')) button.disabled = busy;
}
"""



EDIT_SURFACES = TEX_MODEL + TEX_VISUAL + r"""
// Only one editor and one outstanding save per page.
let saveWorker;
function postEdit(payload, revision, isLatex) {
  return new Promise((resolve, reject) => {
    saveWorker ||= new Worker('/assets/edit-worker.js');
    saveWorker.onmessage = ({data}) => data.error ? reject(new Error(data.error)) : resolve(data);
    saveWorker.onerror = () => {
      saveWorker.terminate();
      saveWorker = null;
      reject(Object.assign(new Error(UI.t('edit.workerFailure')), {key:'edit.workerFailure'}));
    };
    saveWorker.postMessage({isLatex, revision, payload});
  });
}

// Read the browser's word selection before focus or a source fetch can change it.
function editHit(body) {
  const selection = getSelection();
  const range = selection?.rangeCount && selection.getRangeAt(0);
  if (!range || !body.contains(range.startContainer)) return;
  const prefix = document.createRange();
  prefix.selectNodeContents(body);
  prefix.setEnd(range.startContainer, range.startOffset);
  return {word:range.toString().trim(), offset:prefix.toString().length};
}
function editOffset(text, hit) {
  if (!hit) return 0;
  const {word, offset} = hit;
  let best = -1;
  if (word) {
    for (let at = text.indexOf(word); at >= 0; at = text.indexOf(word, at + word.length)) {
      if (best < 0 || Math.abs(at-offset) < Math.abs(best-offset)) best = at;
    }
  }
  return best < 0 ? Math.min(offset, text.length) : best;
}
function ignoreEdit(event) {
  return event.button !== 0 || event.target.closest(
    'a,button,input,select,textarea,summary,del,[contenteditable],.edit-panel,.threads,.margin-card,.md-table-tools');
}
function switchBlock(current, next) {
  if (!current?.inplace || !next || current.dirty || current.busy) return;
  const top = next.getBoundingClientRect().top;
  current.close(false);
  window.scrollBy(0, next.getBoundingClientRect().top - top);
}
function placeInBlock(panel, body, block, notice, latest) {
  const input = panel.querySelector('textarea');
  const foot = panel.querySelector('.edit-foot');
  const file = panel.querySelector('.edit-file');
  const hint = panel.querySelector('.edit-hint');
  const style = getComputedStyle(body.querySelector('h1,h2,h3,h4,.md-h1,.md-h2,.md-h3,pre code,p') || body);
  for (const key of ['fontFamily','fontSize','fontWeight','lineHeight','letterSpacing']) {
    input.style[key] = style[key];
  }
  input.rows = 1;
  panel.classList.add('edit-inplace');
  const proposal = !!panel.querySelector('.edit-note');
  UI.attr(file,'title',proposal ? 'edit.prFile' : latest ? 'edit.syncFile' : 'edit.liveFile',
          {path:file.textContent, latest});
  file.textContent = 'L' + block.start_line + (block.end_line === block.start_line ? '' : '–L' + block.end_line);
  foot.prepend(file);
  if (notice) UI.set(hint,notice,{latest});
  hint.hidden = !notice;
  foot.before(hint);
  const actions = [
    ['cancel','Esc','edit.cancel','edit.cancelShort'],
    ['save','⌘↵','edit.save','edit.saveShort'],
    proposal ? ['build','⇧⌘↵','edit.redline','edit.redlineShort'] : ['build','⇧⌘↵','edit.build','edit.buildShort'],
  ];
  for (const [id,key,action,short] of actions) {
    const button = panel.querySelector('#edit-' + id);
    // Bind the label separately so a language switch retains the shortcut.
    button.removeAttribute('data-i18n');
    UI.attr(button,'title',action);
    const label = document.createElement('span');
    UI.set(label,short);
    const shortcut = document.createElement('kbd');
    shortcut.textContent = key;
    button.replaceChildren(label, shortcut);
  }
  body.before(panel);
  body.parentElement.classList.add('is-editing-inplace');
}
function removeEditor(panel, observer) {
  observer.disconnect();
  panel.parentElement.classList.remove('is-editing-inplace');
  panel.remove();
}
function sizeEditor(panel, input, onChange) {
  const inplace = panel.classList.contains('edit-inplace');
  const mirror = panel.querySelector('.edit-mirror');
  function resize() {
    if (input.hidden) return;
    const y = input.scrollTop;
    input.style.height = 'auto';
    input.style.height = input.scrollHeight + 'px';
    if (inplace) return;
    input.scrollTop = y;
    mirror.style.width = input.clientWidth + 'px';
    mirror.replaceChildren(...input.value.split('\n').map((line, i) => {
      const row = document.createElement('div');
      row.dataset.line = i+1;
      row.textContent = line;
      return row;
    }));
    mirror.style.transform = 'translateY(' + -input.scrollTop + 'px)';
  }
  if (!inplace) input.onscroll = () => mirror.style.transform = 'translateY(' + -input.scrollTop + 'px)';
  input.oninput = () => { onChange(); resize(); };
  let width = panel.clientWidth;
  const observer = new ResizeObserver(() => {
    if (panel.clientWidth === width) return;
    width = panel.clientWidth;
    resize();
  });
  observer.observe(panel);
  resize();
  return observer;
}
"""


EDIT_CLIENT = r"""
(() => {
  const $ = id => document.getElementById(id);
  const kind = isLatex ? 'section' : 'chapter';
  const api = isLatex ? '/api/en/' : '/api/md/';
  const route = isLatex ? '/en' : '/';
  const base = $('sel-base').value, target = $('sel-target').value;
  const latest = [...$('sel-target').options].map(o => o.value).filter(v => v !== 'live').at(-1);
  const fullLabel = isLatex ? 'edit.section' : 'edit.chapter';
  const hint = target === 'live' ? (latest ? 'edit.syncHint' : 'edit.liveHint')
    : target === latest ? 'edit.latestHint' : 'edit.historyHint';
  const storageKey = 'prs_edit_return_' + kind;
  let editor, opening = false;

  function editToast(key, args) {
    showToast(UI.text(key,args));
  }

  // Only navigation state crosses the reload. Never store manuscript text in browser storage.
  function refresh(state, a, b) {
    const params = new URLSearchParams(location.search);
    params.set('base',a);
    params.set('target',b);
    const url = route + '?' + params;
    sessionStorage.setItem(storageKey, JSON.stringify({...state, url}));
    editor = null;
    location.assign(url);
  }
  function restore() {
    let state;
    try {
      state = JSON.parse(sessionStorage.getItem(storageKey));
      sessionStorage.removeItem(storageKey);
    } catch { return; }
    if (!state || state.url !== location.pathname + location.search) return;
    returningFromEdit = true;
    const {pid, chapter, top, scroll, message, pdf, start} = state;
    // Syncing the latest snapshot can remove earlier deletion rows and renumber the diff.
    const savedPid = start == null ? pid : Object.keys(META).find(key =>
      META[key].chapter === chapter && META[key].edit?.raw_start === start) || pid;
    const position = () => {
      const anchor = savedPid ? getVisibleAnchor(savedPid) : $(chapter);
      window.scrollTo({top:anchor ? scrollY + anchor.getBoundingClientRect().top - top : scroll || 0,
        behavior:'instant'});
      restoringPosition = false;
    };
    requestAnimationFrame(position);
    document.fonts.ready.then(position);
    if (message?.key) editToast(message.key,message.args);
    if (pdf) {
      clearTimeout(toastTimer);
      const redline = '/pdf?' + new URLSearchParams({mode:'redline', base, target});
      for (const [url, label] of [['/pdf','edit.viewPdf'],[redline,'edit.viewRedline']]) {
        const link = document.createElement('a');
        link.href = url;
        UI.set(link,label);
        $('toast-msg').append(link);
      }
      toastTimer = setTimeout(() => $('toast').classList.remove('show'), 10000);
    }
  }
  restore();

  function available(switchTo) {
    switchBlock(editor, switchTo);
    if (!editor && !opening) return true;
    focusEditor(editor?.input);
    editToast('edit.unsaved');
    return false;
  }
  if (EDIT.next_version) {
    const button = document.createElement('button');
    button.className = 'tone-btn';
    button.id = 'md-snapshot';
    button.dataset.variant = 'secondary';
    UI.set(button,'edit.snapshot',{version:EDIT.next_version});
    UI.attr(button,'title','edit.snapshotHint');
    const compact = matchMedia('(max-width: 1520px)');
    const place = () => compact.matches ? $('md-versions').append(button) : $('md-pair').after(button);
    compact.addEventListener('change', place);
    place();
    button.onclick = async () => {
      if (!available()) return;
      button.disabled = true;
      try {
        const response = await fetch('/api/md/snapshot', {
          method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error);
        const id = result.version.id;
        refresh({message:{key:'edit.snapshotSaved',args:{version:id}},scroll:scrollY}, latest || id, id);
      } catch (e) { editToast('edit.snapshotFailure',{detail:e.message}); button.disabled = false; }
    };
  }

  function editButton(section, anchor) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'tone-btn ' + (anchor ? 'edit-trigger' : 'file-edit');
    button.dataset.variant = 'secondary';
    UI.attr(button,'title',hint,{latest});
    UI.set(button,anchor ? 'edit.button' : fullLabel);
    button.onclick = () => openEditor(section, anchor, button);
    return button;
  }
  for (const section of document.querySelectorAll('section.chap')) {
    if (!EDIT.files.includes(section.id)) continue;
    const header = section.querySelector('.chap-hdr');
    header.querySelector('.chap-hdr-right').before(editButton(section));
    for (const note of section.querySelectorAll('.note-trigger')) {
      const anchor = note.closest('[data-kind]');
      if (anchor.dataset.kind !== 'del') note.after(editButton(section, anchor));
    }
  }
  $('content-well').addEventListener('dblclick', e => {
    if (ignoreEdit(e)) return;
    const body = e.target.closest('.para-body,.sbs-text');
    const button = body?.parentElement.querySelector(':scope > .edit-trigger');
    if (!button) return;
    openEditor(button.closest('section.chap'), button.closest('[data-kind]'), button, editHit(body));
  });

  function matchBlock(source, anchor) {
    const ref = META[anchor.dataset.pid]?.edit;
    if (!ref) return;
    // Repeated identical paragraphs are safe only in the exact revision displayed.
    if (source.etag !== ref.etag) {
      const matching = Object.values(META).filter(m => m.chapter === source[kind] && m.edit?.raw === ref.raw);
      if (matching.length !== 1) return;
    }
    const matches = source.blocks.filter(b => b.raw === ref.raw &&
      (source.etag !== ref.etag || (b.raw_start === ref.raw_start && b.raw_end === ref.raw_end)));
    return matches.length === 1 ? matches[0] : null;
  }

  async function openEditor(section, anchor, button, hit) {
    clearSelectionBar();
    getSelection()?.removeAllRanges();
    if (!available(anchor || section)) return;
    opening = true;
    try {
      const response = await fetch(api + 'source?' + new URLSearchParams({[kind]:section.id}), {cache:'no-store'});
      const source = await response.json();
      if (!response.ok || !source.writable) return editToast('edit.readOnly');
      const block = anchor && matchBlock(source, anchor);
      const warning = anchor && !block ? 'edit.ambiguous' : '';
      mount(section, block ? anchor : null, button, source, block, warning, null, hit);
    } catch (e) { editToast('edit.openFailure',{detail:e.message}); }
    finally { opening = false; }
  }

  function mount(section, anchor, button, source, block, warning, draft, hit) {
    const panel = document.createElement(anchor ? 'div' : 'dialog');
    panel.className = 'edit-panel';
    panel.setAttribute('aria-labelledby','edit-title');
    panel.append($('edit-template').content.cloneNode(true));
    const get = selector => panel.querySelector(selector);
    const input = get('textarea'), save = get('#edit-save'), build = get('#edit-build');
    const cancel = get('#edit-cancel'), merge = get('#edit-merge');
    const error = panel.querySelector('.edit-error'), details = panel.querySelector('details');
    const start = block?.start_line || 1;
    const top = (anchor || section).getBoundingClientRect().top;
    const scroll = scrollY;
    const raw = block ? block.raw : source.content;
    const newline = (raw.match(/\r\n?|\n/) || source.content.match(/\r\n?|\n/))?.[0] || '\n';
    const state = editor = {input, inplace:!!anchor, close, busy:false, dirty:draft != null};
    input.value = raw;
    let original = input.value, revision = source.etag, conflict;
    UI.set(get('#edit-title'),anchor ? (isLatex ? 'edit.tex' : 'edit.md') : fullLabel);
    get('.edit-file').textContent = source.file + (block ? ' · L' + start + '–' + block.end_line : '');
    UI.set(merge,'edit.merge');
    build.hidden = !EDIT.rebuild;
    if (EDIT.rebuild) save.dataset.variant = 'secondary';
    if (anchor) {
      const body = button.parentElement.querySelector(isLatex && document.body.classList.contains('en-raw')
        ? '.latex-raw' : '.para-body,.sbs-text');
      placeInBlock(panel, body, block, target !== 'live' && target !== latest ? hint : '', latest);
    } else {
      // A native modal makes the top bar inert. Keep the same switcher available here.
      get('.edit-head').append(UI.button());
      get('.edit-hint').innerHTML = (warning ? UI.html(warning) + ' ' : '') + UI.html(hint,{latest});
      UI.set(cancel,'edit.cancel');
      UI.set(save,'edit.save');
      UI.set(build,'edit.build');
      document.body.append(panel);
      panel.showModal();
    }

    function inspect(label, text) {
      UI.set(details.querySelector('summary'),label);
      details.querySelector('pre').textContent = text;
      details.hidden = false;
      details.open = true;
    }
    if (draft != null) inspect('edit.previousDraft', draft);
    const observer = sizeEditor(panel, input, () => {
      state.dirty = input.value !== original || draft != null || !!conflict;
    });
    const at = anchor ? editOffset(input.value, hit) : 0;
    input.focus({preventScroll:true});
    input.setSelectionRange(at,at);
    if (isLatex) initTexEditor(panel,input,block,source.file,at);

    function close(focus = true) {
      if (state.busy) return;
      if (!anchor) panel.close();
      removeEditor(panel, observer);
      editor = null;
      if (focus) button.focus({preventScroll:true});
    }
    cancel.onclick = () => close();
    panel.oncancel = e => { e.preventDefault(); close(); };
    merge.onclick = () => {
      const unsaved = input.value;
      close();
      mount(section, null, button, conflict, null, 'edit.loaded', unsaved);
    };

    function warn(key, args) {
      UI.set(error,key,args);
      error.hidden = false;
      error.scrollIntoView({block:'nearest'});
    }
    async function submit(rebuild) {
      if (state.busy || conflict) return;
      state.busy = input.readOnly = save.disabled = build.disabled = cancel.disabled = true;
      lockVisual(panel,true);
      const control = rebuild ? build : save;
      const action = anchor ? control.firstElementChild : control, label = action.dataset.i18n;
      UI.set(action,rebuild ? 'edit.building' : 'edit.saving');
      error.hidden = true;
      const content = input.value === original ? (block?.raw ?? source.content) :
        input.value.replace(/\n/g, newline);
      const payload = {[kind]:section.id, content, rebuild, mode:block ? 'block' : 'file'};
      if (block) Object.assign(payload, {raw_start:block.raw_start, raw_end:block.raw_end,
                                          expected_block_text:block.raw});
      if (block && !isLatex) Object.assign(payload, {start_line:block.start_line, end_line:block.end_line});
      try {
        const {status, result} = await postEdit(payload, revision, isLatex);
        if (status === 412 || status === 409) {
          state.dirty = true;
          if (result.content != null) {
            conflict = result;
            inspect('edit.disk', result.content);
            save.hidden = build.hidden = true;
            merge.hidden = false;
          }
          return warn('edit.conflict');
        }
        if (status !== 200 || !result.saved) return warn('edit.saveFailure',{detail:result.error || ''});
        const report = result.build;
        if (report && !report.ok) {
          // The source write succeeded. A correction must use its new revision and range.
          revision = result.etag;
          if (block) Object.assign(block, {raw:content, raw_start:result.raw_start, raw_end:result.raw_end});
          else source.content = content;
          original = input.value;
          state.dirty = false;
          inspect('edit.log', report.log || report.error);
          return warn('edit.buildFailure');
        }
        const message = report ? {key:'edit.built',args:{pages:report.pages || '?',count:report.overfull_hbox}}
          : result.latest ? {key:'edit.synced',args:{version:result.latest}} : {key:'edit.saved'};
        // Another tab may have created a new snapshot while the editor was open.
        const historical = target !== 'live' && target !== result.latest;
        refresh({pid:anchor?.dataset.pid, start:block?.raw_start, chapter:section.id, scroll, top, message, pdf:!!report},
                historical ? target : base, historical ? result.latest || 'live' : target);
      } catch (e) {
        warn(e.key || 'edit.saveFailure',{detail:e.message});
      } finally {
        state.busy = input.readOnly = save.disabled = build.disabled = cancel.disabled = false;
        lockVisual(panel,false);
        UI.set(action,label);
      }
    }
    save.onclick = () => submit(false);
    build.onclick = () => submit(true);
    panel.onkeydown = e => {
      if (e.isComposing) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); }
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault();
        submit(EDIT.rebuild && e.shiftKey);
      }
    };
  }

  window.addEventListener('beforeunload', e => {
    if (!editor?.dirty && !editor?.busy) return;
    e.preventDefault();
    e.returnValue = '';
  });
  document.addEventListener('click', e => {
    if (!editor || e.target.closest('.edit-panel, .lang-toggle, .mobile-more')) return;
    if (e.target.closest('.topbar, #mobile-tools .tools-row, .note-trigger, .has-annot-dot, .margin-card, .nav-item')) {
      e.preventDefault();
      e.stopPropagation();
      available();
    }
  }, true);
})();
"""


MD_CLIENT = r"""
let returningFromEdit = false;
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const all = (selector, parent = document) => [...parent.querySelectorAll(selector)];
  const bar = document.querySelector('.topbar');
  const main = $('content-well');
  const drawer = $('drawer');
  const rail = $('margin-rail');
  const base = $('sel-base').value, target = $('sel-target').value;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const arrow = direction => `<svg aria-hidden="true" width="15" height="15" viewBox="0 0 16 16"
    fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
    <path d="M5 2.5 10.5 8 5 13.5" transform="rotate(${direction} 8 8)"/></svg>`;
  const icon = (id, label, angle) => `<button class="tone-btn" data-variant="ghost" data-size="icon"
    type="button" id="${id}" ${UI.attrs('title',label)} ${UI.attrs('aria-label',label)}>${arrow(angle)}</button>`;

  // Keep the full labels and every comparison link available in one popover.
  const [versions, tools] = all('.tb-group', bar);
  const modes = tools.querySelector('.tone-seg');
  const notesButton = $('total-cnt').closest('button');
  versions.id = 'md-versions';
  versions.classList.add('md-popover');
  versions.hidden = true;
  for (const select of [$('sel-base'), $('sel-target')]) {
    const label = document.createElement('label');
    label.innerHTML = UI.html(select === $('sel-base') ? 'base' : 'target');
    versions.append(label);
    label.append(select);
  }
  const left = document.createElement('div');
  left.className = 'tb-group';
  left.innerHTML = `<button class="tone-btn" id="md-pair" data-variant="secondary"
    aria-controls="md-versions" aria-expanded="false"><span>${base === 'live' ? UI.html('live') : base} → ${target === 'live' ? UI.html('live') : target}</span> ${arrow(90)}</button>`;
  left.append(versions, modes, tools.querySelector('.tone-switch-wrap'));
  tools.querySelector('.tb-divider').remove();
  tools.insertAdjacentHTML('afterbegin', `
    <div class="md-step" role="group" ${UI.attrs('aria-label','browse')}>
      ${icon('md-prev', 'prev', -90)}
      <span id="md-step-count" class="tone-tabular"></span>
      ${icon('md-next', 'next', 90)}
    </div>
    <button class="tone-btn" data-variant="ghost" id="md-search" aria-expanded="false"
      aria-controls="md-find" ${UI.attrs('title','find')}>
      <svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
        <circle cx="8.5" cy="8.5" r="6"/><path d="M13 13l4.5 4.5"/></svg>${UI.html('search')}<kbd>/</kbd>
    </button>
    <div id="md-find" class="md-popover" role="search" hidden>
      <input class="tone-field" id="md-query" type="search" ${UI.attrs('placeholder','searchView')} ${UI.attrs('aria-label','searchView')} autocomplete="off">
      <span id="md-result" class="tone-tabular" role="status"></span>
      ${icon('md-hit-prev', 'prevHit', -90)}
      ${icon('md-hit-next', 'nextHit', 90)}
      <button class="tone-btn" data-variant="ghost" data-size="icon" id="md-find-close" ${UI.attrs('aria-label','closeSearch')}>✕</button>
    </div>`);
  bar.prepend(left);
  if (isLatex) {
    const pair = new URLSearchParams({base, target});
    const actions = document.createElement('div');
    actions.className = 'tb-group';
    actions.innerHTML = `
      <button id="en-snapshot" class="tone-btn" data-variant="secondary" ${UI.attrs('title','snapshotTitle')}>${UI.html('snapshot')}</button>
      <a class="tone-btn" data-variant="secondary" href="/pdf?mode=redline&${pair}">${UI.html('redlineLink')}</a>`;
    const compact = matchMedia('(max-width: 1570px)');
    const placeActions = () => compact.matches ? versions.append(actions) : $('md-pair').after(actions);
    compact.addEventListener('change', placeActions);
    placeActions();
    modes.insertAdjacentHTML('afterend', `
      <button id="en-raw" class="tone-btn" data-variant="secondary" aria-pressed="false">${UI.html('raw')}</button>`);
    $('en-snapshot').onclick = async e => {
      const entry = await saveSnapshot(e.currentTarget);
      if (entry) location.assign('/en');
    };
    const raw = $('en-raw');
    function setRaw(enabled) {
      raw.setAttribute('aria-pressed', enabled);
      document.body.classList.toggle('en-raw', enabled);
      localStorage.setItem('prs_en_raw', enabled ? '1' : '0');
    }
    setRaw(localStorage.getItem('prs_en_raw') === '1');
    raw.onclick = () => keepPlace(() => {
      setRaw(!document.body.classList.contains('en-raw'));
      bubble.style.display = 'none';
      updateView();
    });
  }
  function pairTitle() {
    $('md-pair').title = [$('sel-base'), $('sel-target')].map(s => s.selectedOptions[0]?.text).join('\n');
  }
  pairTitle();
  UI.preservePosition(keepPlace);
  UI.onChange(() => {
    pairTitle();
    layoutMarginNotes();
    updateTables();
    schedulePosition();
  });
  function showVersions(open) {
    versions.hidden = !open;
    $('md-pair').setAttribute('aria-expanded', open);
    if (open) closeSearch();
  }
  $('md-pair').onclick = () => showVersions(versions.hidden);
  document.addEventListener('click', e => {
    if (!e.target.closest('#md-versions, #md-pair, .lang-toggle')) showVersions(false);
  });

  // Track a stable block identifier across layout changes, not an absolute Y.
  let mode = preferredMode();
  let only = localStorage.getItem(CHANGES_KEY) === '1';
  let blocks = [], changes = [], current = -1, frame = 0;
  const chapters = all('.chap', main);
  const offset = () => bar.offsetHeight + 14;
  const topOf = el => el.getBoundingClientRect().top;
  const visible = el => el.getClientRects().length > 0;
  const empty = document.createElement('div');
  empty.className = 'md-empty';
  UI.set(empty, 'noChanges');
  main.append(empty);

  const positionKey = 'prs_doc_pos:' + (isLatex ? '/en' : '/');
  trackReadingPosition(() => {
    const line = offset();
    const atLine = el => {
      const rect = el.getBoundingClientRect();
      return rect.bottom > line && rect.top < innerHeight;
    };
    const block = blocks.find(atLine);
    const chapter = block?.closest('section.chap') || chapters.find(atLine);
    const anchor = block || chapter;
    const position = {pid:block?.dataset.pid || null, chapter:chapter?.id || null,
      offset:anchor ? topOf(anchor) - line : 0, scrollY, ts:Date.now()};
    try { localStorage.setItem(positionKey, JSON.stringify(position)); } catch {}
  }, window);

  // Run after KaTeX, active-view filtering, edit buttons and mobile controls.
  // Any subsequent navigation or manual scroll owns the viewport.
  let pendingAlignment;
  async function restoreDocumentPosition(initial) {
    if (initial && returningFromEdit) return;
    pendingAlignment = null;
    const hash = location.hash;
    if (hash.startsWith('#note-')) {
      await notesReady;
      if (location.hash !== hash) return;
      const note = ANNOTATIONS.find(a => a.id === hash.slice(6));
      if (note && inPair(note)) jumpNote(note);
      restoringPosition = false;
      return;
    }
    const id = hash.slice(1);
    // TeX sections have generated IDs. Also accept a one-based chapter link.
    const chapter = chapters.find(el => el.id === id) ||
      (isLatex && /^ch\d+$/.test(id) && chapters[Number(id.slice(2)) - 1]);
    if (chapter && !visible(chapter)) window.toggleOnlyChanges(false);
    const saved = initial && !chapter ? readPosition(positionKey) : null;
    const block = saved?.pid && blocks.find(el => el.dataset.pid === saved.pid);
    const anchor = chapter || block || chapters.find(el => el.id === saved?.chapter && visible(el));
    const delta = Number.isFinite(saved?.offset) && (!saved.pid || block) ? saved.offset : 0;
    const align = () => {
      const y = anchor ? scrollY + topOf(anchor) - offset() - delta : saved?.scrollY;
      if (Number.isFinite(y)) window.scrollTo({top:y, behavior:'instant'});
    };
    align();
    restoringPosition = false;
    const request = pendingAlignment = {y:scrollY};
    document.fonts.ready.then(() => {
      if (request !== pendingAlignment) return;
      pendingAlignment = null;
      if (request.y === scrollY) align();
    });
  }

  function scrollByOffset(distance, animate = false) {
    const smooth = animate && !reduced.matches && Math.abs(distance) < innerHeight * 2;
    window.scrollBy({ top:distance, behavior:smooth ? 'smooth' : 'instant' });
  }
  function reveal(el, animate = true) {
    const rect = el.getBoundingClientRect();
    const y = Math.max(offset(), Math.min(innerHeight * .32, (innerHeight - rect.height) / 2));
    scrollByOffset(rect.top - y, animate);
  }
  function keepPlace(update) {
    const ref = scrollY > 12 ? blocks.find(el => el.getBoundingClientRect().bottom > offset() + 10) : null;
    const before = ref && topOf(ref);
    const chapter = ref?.closest('.chap');
    const heading = chapter && topOf(chapter);
    update();
    if (!ref) return;
    if (heading >= offset() - 20 && visible(chapter)) {
      scrollByOffset(topOf(chapter) - heading);
      return;
    }
    const anchor = blocks.find(el => el.dataset.pid === ref.dataset.pid);
    const next = anchor || blocks.find(el => ref.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING);
    if (anchor) scrollByOffset(topOf(anchor) - Math.max(before, offset() - anchor.offsetHeight + 18));
    else if (next || (chapter && visible(chapter))) scrollByOffset(topOf(next || chapter) - offset());
  }
  function setCurrent(i) {
    if (current === i) return;
    current = i;
    UI.set($('md-step-count'), 'change', {index:i + 1, total:changes.length});
  }
  function syncPosition() {
    frame = 0;
    const line = offset() + 20;
    const shown = chapters.filter(visible);
    const last = scrollY + innerHeight >= document.documentElement.scrollHeight - 2;
    const active = (last ? shown.at(-1) : shown.findLast(el => topOf(el) <= line)) || shown[0];
    navLinks.forEach((link, id) => {
      const on = id === active?.id;
      link.classList.toggle('active', on);
      if (on) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
    if (!changes.length) return;
    const selected = main.querySelector('.md-current');
    if (selected && selected.getBoundingClientRect().bottom > offset() && topOf(selected) < innerHeight) return;
    selected?.classList.remove('md-current');
    const i = changes.findIndex(el => el.getBoundingClientRect().bottom >= line);
    setCurrent(i < 0 ? changes.length - 1 : i);
  }
  function schedulePosition() {
    if (!frame) frame = requestAnimationFrame(syncPosition);
  }
  window.addEventListener('scroll', () => {
    if (pendingAlignment && scrollY !== pendingAlignment.y) pendingAlignment = null;
    if (!touchUI()) bubble.style.display = 'none';
    schedulePosition();
  }, {passive:true});
  navLinks.forEach((link, id) => {
    link.addEventListener('click', e => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      e.preventDefault();
      if (!visible($(id))) window.toggleOnlyChanges(false);
      main.querySelector('.md-current')?.classList.remove('md-current');
      history.replaceState(null, '', '#' + id);
      scrollByOffset(topOf($(id)) - offset());
      schedulePosition();
    });
  });
  function step(delta) {
    if (!changes.length) return;
    const old = main.querySelector('.md-current');
    old?.classList.remove('md-current');
    // If the next change isn't in view yet, visit it before advancing past it.
    const ahead = !old && delta > 0 && topOf(changes[current]) > offset() + 24;
    setCurrent((current + (ahead ? 0 : delta) + changes.length) % changes.length);
    const el = changes[current];
    el.classList.add('md-current');
    reveal(el, false);
  }
  $('md-prev').onclick = () => step(-1);
  $('md-next').onclick = () => step(1);

  function updateView() {
    pendingAlignment = null;
    document.body.dataset.mdMode = mode;
    main.querySelector('.md-current')?.classList.remove('md-current');
    // Clean reading always shows the complete target, even after filtering a diff.
    document.body.classList.toggle('only-changes', only && mode !== 'clean');
    blocks = all(`.view-${mode} [data-kind]`, main).filter(visible);
    changes = mode === 'clean' ? [] : blocks.filter(b => b.dataset.kind !== 'eq');
    empty.hidden = !!blocks.length;
    $('md-next').disabled = $('md-prev').disabled = !changes.length;
    current = -2;
    setCurrent(changes.length ? 0 : -1);
    layoutMarginNotes();
    updateTables();
    if (!$('md-find').hidden) search(false);
    schedulePosition();
  }
  window.setMode = next => keepPlace(() => {
    mode = next;
    displayMode(next);
    updateView();
  });
  phone.addEventListener('change', () => {
    if (!main.querySelector('.edit-inplace')) window.setMode(preferredMode());
  });
  window.toggleOnlyChanges = force => keepPlace(() => {
    only = typeof force === 'boolean' ? force : !only;
    displayChanges(only);
    updateView();
  });

  // Index text runs within each paragraph or cell. DOM ranges can cross diff
  // tokens without wrapping or replacing rendered KaTeX and edit markup.
  const find = $('md-find'), query = $('md-query');
  let hits = [], hit = -1, searchTimer;
  function collectMatches(root, needle) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const runs = [];
    let text = '';
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (node.parentElement.closest('.katex-mathml, .md-table-tools, button')) continue;
      const start = text.length;
      text += node.data;
      runs.push({node, start, end:text.length});
    }
    const lower = text.toLowerCase();
    let i = 0;
    for (let at = lower.indexOf(needle); at >= 0; at = lower.indexOf(needle, at + needle.length)) {
      while (runs[i].end <= at) i++;
      const first = runs[i];
      const end = at + needle.length;
      while (i < runs.length - 1 && runs[i].end < end) i++;
      const last = runs[i];
      const range = new Range();
      range.setStart(first.node, at - first.start);
      range.setEnd(last.node, end - last.start);
      hits.push({range, root});
    }
  }
  function showHit(index, move = true) {
    hit = hits.length ? (index + hits.length) % hits.length : -1;
    $('md-result').innerHTML = query.value.trim() ? (hits.length ? `${hit+1} / ${hits.length}` : UI.html('noMatch')) : '';
    $('md-hit-prev').disabled = $('md-hit-next').disabled = !hits.length;
    CSS.highlights?.delete('md-hit');
    if (hit < 0) return;
    const { range, root } = hits[hit];
    if (CSS.highlights) {
      const currentHit = new Highlight(range);
      currentHit.priority = 2;
      CSS.highlights.set('md-hit', currentHit);
    }
    if (!move) return;
    const wrap = root.closest('.md-table-wrap');
    if (wrap) {
      const r = range.getBoundingClientRect(), box = wrap.getBoundingClientRect();
      if (r.left < box.left || r.right > box.right) wrap.scrollLeft += r.left - box.left - box.width / 3;
    }
    reveal(range, false);
  }
  function search(move = true) {
    clearTimeout(searchTimer);
    searchTimer = null;
    const needle = query.value.trim().toLowerCase();
    hits = [];
    CSS.highlights?.delete('md-hits');
    if (needle) {
      for (const block of blocks) {
        for (const root of all('.sbs-text,.para-body', block)) {
          if (isLatex && !visible(root)) continue;
          const cells = all('.md-table th,.md-table td', root);
          if (cells.length) cells.forEach(cell => collectMatches(cell, needle));
          else collectMatches(root, needle);
        }
      }
      if (CSS.highlights && hits.length) {
        const group = new Highlight();
        for (const {range} of hits) group.add(range);
        CSS.highlights.set('md-hits', group);
      }
    }
    const first = hits.findIndex(h => h.range.getBoundingClientRect().bottom > offset());
    showHit(Math.max(first,0), move);
  }
  function closeSearch() {
    clearTimeout(searchTimer);
    searchTimer = null;
    find.hidden = true;
    $('md-search').setAttribute('aria-expanded','false');
    CSS.highlights?.delete('md-hits');
    CSS.highlights?.delete('md-hit');
    hits = [];
    hit = -1;
  }
  function openSearch() {
    showVersions(false);
    find.hidden = false;
    $('md-search').setAttribute('aria-expanded','true');
    query.focus({preventScroll:true});
    query.select();
    search(false);
  }
  $('md-search').onclick = () => find.hidden ? openSearch() : closeSearch();
  $('md-find-close').onclick = closeSearch;
  $('md-hit-next').onclick = () => showHit(hit+1);
  $('md-hit-prev').onclick = () => showHit(hit-1);
  query.oninput = e => {
    clearTimeout(searchTimer);
    if (!e.isComposing) searchTimer = setTimeout(search, 100);
  };
  query.onkeydown = e => {
    if (e.isComposing || e.key !== 'Enter') return;
    e.preventDefault();
    if (searchTimer) search();
    else showHit(hit + (e.shiftKey ? -1 : 1));
  };

  // Wide tables scroll locally. Keep corresponding columns together and
  // allow the original cells to stack at full width without cloning a table.
  const tables = all('.md-table-wrap', main);
  const tableTools = new Map();
  const mirrored = new WeakMap();
  for (const wrap of tables) {
    const cols = wrap.querySelector('tr')?.cells.length || 0;
    if (cols >= 5) {
      wrap.classList.add('md-wide');
      wrap.style.setProperty('--md-table-min', Math.max(680, cols * 111) + 'px');
    }
    const row = wrap.closest('.sbs-row');
    const pair = row ? all('.md-table-wrap', row) : [];
    const peer = pair.find(el => el !== wrap);
    const tools = document.createElement('div');
    tools.className = 'md-table-tools';
    tools.hidden = true;
    tools.innerHTML = `<button ${UI.attrs('aria-label','tableLeft')}>${arrow(180)}</button>
      ${UI.html('scroll')}<button ${UI.attrs('aria-label','tableRight')}>${arrow(0)}</button>`;
    const [back, forward] = all('button', tools);
    back.onclick = () => wrap.scrollBy({left:-wrap.clientWidth * .7, behavior:reduced.matches?'instant':'smooth'});
    forward.onclick = () => wrap.scrollBy({left:wrap.clientWidth * .7, behavior:reduced.matches?'instant':'smooth'});
    if (peer) {
      const expand = document.createElement('button');
      UI.set(expand, 'stack');
      expand.setAttribute('aria-pressed', 'false');
      expand.onclick = () => {
        const top = topOf(row);
        const on = row.classList.toggle('md-expanded');
        all('.md-table-tools button:last-child', row).forEach(button => {
          UI.set(button, on ? 'restore' : 'stack');
          button.setAttribute('aria-pressed', on);
        });
        updateTables();
        scrollByOffset(topOf(row) - top);
      };
      tools.append(expand);
      wrap.closest('.sbs-row > td').dataset.version = wrap === pair[0] ? base : target;
    }
    wrap.before(tools);
    const update = event => {
      const max = wrap.scrollWidth - wrap.clientWidth;
      const expanded = row?.classList.contains('md-expanded');
      tools.hidden = max < 2 && !expanded;
      wrap.tabIndex = max > 1 ? 0 : -1;
      back.hidden = forward.hidden = tools.querySelector('span').hidden = max < 2;
      back.disabled = wrap.scrollLeft <= 1;
      forward.disabled = wrap.scrollLeft >= max - 1;
      // A reflected scroll must never cancel the initiating smooth scroll.
      if (!event || !peer || expanded || max < 2) return;
      const echoed = mirrored.get(wrap) === wrap.scrollLeft;
      mirrored.delete(wrap);
      if (!echoed) {
        const x = wrap.scrollLeft / max * (peer.scrollWidth - peer.clientWidth);
        if (Math.abs(peer.scrollLeft - x) > 0.5) {
          peer.scrollLeft = x;
          mirrored.set(peer, peer.scrollLeft);
        }
      }
    };
    tableTools.set(wrap, update);
    wrap.addEventListener('scroll', update, {passive:true});
  }
  function updateTables() {
    for (const [wrap, update] of tableTools) if (visible(wrap)) update();
  }
  new ResizeObserver(() => {
    document.documentElement.style.setProperty('--md-offset', offset() + 'px');
    updateTables();
    schedulePosition();
  }).observe(bar);
  new ResizeObserver(updateTables).observe(main);

  // An id such as ch5-p21 is meaningful only in its own comparison. Notes
  // without version fields are legacy data and still attach by paragraph ID.
  const inPair = a => (!a.base_version || a.base_version === base) &&
                       (!a.target_version || a.target_version === target);
  const pairIds = a => [a.base_version, a.target_version].filter(Boolean);
  const pairName = a => pairIds(a).map(id => id === 'live' ? UI.t('live') : id).join(' → ');
  const modal = $('modal-bg');
  const saveButton = modal.querySelector('[data-variant="primary"]');
  const shell = document.querySelector('.shell');
  const matches = a => filter === 'all' || Boolean(a.resolved) === (filter === 'resolved');
  let version, saving = false, filter = 'all', focusBefore, highlightTimer;
  drawer.inert = true;
  drawer.querySelector('.drawer-title').insertAdjacentHTML('afterend', `
    <button id="md-copy" class="tone-btn" data-variant="secondary" ${UI.attrs('title','copyAll')}>${UI.html('copy')}</button>`);
  $('drawer-body').insertAdjacentHTML('beforebegin', `
    <div class="md-filter-bar">
      <div class="tone-seg md-filters" role="group" ${UI.attrs('aria-label','state')}>
        <button class="tone-seg-item" data-filter="all">${UI.html('all')}</button>
        <button class="tone-seg-item" data-filter="open">${UI.html('open')}</button>
        <button class="tone-seg-item" data-filter="resolved">${UI.html('resolved')}</button>
      </div>
      <span id="md-filter-count" class="tone-tabular"></span>
    </div>`);
  UI.attr(notesButton, 'title', 'noteCount');
  $('toast').setAttribute('role','status');

  function feedback(key, error = false, args) {
    $('toast').classList.toggle('md-error', error);
    showToast(UI.text(key,args));
  }
  function mark(pid) {
    clearTimeout(highlightTimer);
    highlightPid(pid, !!pid);
    all('.margin-card',rail).forEach(el => el.classList.toggle('active', el.dataset.pid === pid));
  }
  function pointTo(pid, el) {
    if (!el) return feedback('missing', true);
    reveal(el);
    mark(pid);
    highlightTimer = setTimeout(() => mark(null), 1700);
  }
  // Block IDs are positional. Follow a uniquely identifiable preview after an
  // insertion without changing the annotation stored for the original pair.
  function notePid(note) {
    for (const side of ['new', 'old']) {
      const preview = note['para_' + side + '_preview'];
      if (!preview) continue;
      const key = 'raw_' + side;
      if (META[note.pid]?.[key] === preview) return note.pid;
      const matches = Object.keys(META).filter(pid =>
        META[pid].chapter === note.chapter && META[pid][key] === preview);
      if (matches.length === 1) return matches[0];
    }
    return note.pid;
  }
  function jumpNote(a) {
    if (!inPair(a)) {
      const params = new URLSearchParams({base:a.base_version || base, target:a.target_version || target});
      location.href = (isLatex ? '/en?' : '/?') + params + '#note-' + encodeURIComponent(a.id);
      return;
    }
    window.toggleDrawer(false);
    const pid = notePid(a);
    if (!getVisibleAnchor(pid) && only && mode !== 'clean') window.toggleOnlyChanges(false);
    if (!getVisibleAnchor(pid) && mode === 'clean') window.setMode('inline');
    pointTo(pid, getVisibleAnchor(pid));
  }
  function showCards(pid) {
    const card = all('.margin-card',rail).find(el => el.dataset.pid === pid);
    if (card && visible(card)) return pointTo(pid, card);
    window.toggleDrawer(true);
    const item = all('.drawer-item',drawer).find(el => el.dataset.id === card?.dataset.id);
    if (item) {
      item.scrollIntoView({block:'nearest'});
      item.focus({preventScroll:true});
    }
  }
  for (const type of ['pointerover','pointerout']) {
    main.addEventListener(type, e => {
      const row = e.target.closest('[data-kind]');
      if (!row || row.contains(e.relatedTarget) || !row.querySelector('.has-annot-dot')) return;
      mark(type === 'pointerover' ? row.dataset.pid : null);
    });
  }

  function noteCard(a, margin) {
    const card = document.createElement('article');
    card.className = (margin ? 'margin-card' : 'drawer-item') + (a.resolved ? ' md-resolved' : '');
    card.dataset.id = a.id;
    card.dataset.pid = inPair(a) ? notePid(a) : a.pid;
    card.tabIndex = 0;
    card.innerHTML = `
      <div class="md-context"><span></span><span class="tone-tabular"></span></div>
      <div class="annot-hdr">
        <span class="annot-tag"></span>
        <span class="annot-actions">
          <button class="annot-act-btn" data-action="resolve">${UI.html(a.resolved ? 'reopen' : 'resolve')}</button>
          <button class="annot-act-btn" data-action="edit">${UI.html('edit')}</button>
          <button class="annot-act-btn del" data-action="delete">${UI.html('delete')}</button>
        </span>
      </div>
      <div class="annot-quote"></div>
      <div class="annot-text"></div>`;
    const [chapter, pair] = all('.md-context span',card);
    chapter.textContent = a.chapter_title || a.chapter || a.pid;
    pairIds(a).forEach((id, i) => {
      if (i) pair.append(' → ');
      pair.append(id === 'live' ? UI.text('live') : id);
    });
    pair.title = a.updated_at || '';
    const tag = card.querySelector('.annot-tag');
    if (a.resolved) tag.innerHTML = UI.html('resolved') + ' · ';
    const key = tagKey(a.tag || DEFAULT_TAG);
    if (key) tag.insertAdjacentHTML('beforeend', UI.html(key));
    else tag.append(a.tag);
    const quote = card.querySelector('.annot-quote');
    if (a.selected_quote) quote.textContent = '“' + a.selected_quote + '”';
    else quote.remove();
    card.querySelector('.annot-text').textContent = a.comment || '';
    if (margin) {
      card.onpointerenter = () => mark(card.dataset.pid);
      card.onpointerleave = () => mark(null);
    }
    card.onkeydown = e => { if (e.target === card && e.key === 'Enter') jumpNote(a); };
    card.onclick = e => {
      switch (e.target.closest('[data-action]')?.dataset.action) {
        case 'edit': return window.editNote(a.id);
        case 'resolve': {
          const next = ANNOTATIONS.map(n => n === a ? {...n, resolved:!a.resolved, updated_at:stamp()} : n);
          return commit(next, a.resolved ? 'reopened' : 'marked');
        }
        case 'delete':
          if (confirm(UI.t('confirmDelete'))) commit(ANNOTATIONS.filter(n => n !== a), 'deleted');
          return;
        default: jumpNote(a);
      }
    };
    return card;
  }

  function renderNotes() {
    const list = ANNOTATIONS.filter(matches);
    const attached = list.filter(a => inPair(a) && Object.hasOwn(META, notePid(a)));
    const counts = new Map(), chapters = new Map();
    for (const note of attached) {
      const pid = notePid(note);
      counts.set(pid, (counts.get(pid) || 0) + 1);
    }
    for (const note of ANNOTATIONS.filter(inPair)) {
      if (!note.resolved) chapters.set(note.chapter, (chapters.get(note.chapter) || 0) + 1);
    }
    all('.md-filters button').forEach(btn => {
      btn.dataset.active = btn.dataset.filter === filter;
      btn.setAttribute('aria-pressed', btn.dataset.active);
    });
    UI.set($('md-filter-count'), 'count', {count:list.length});
    $('md-copy').disabled = !ANNOTATIONS.length;
    $('total-cnt').textContent = ANNOTATIONS.filter(n => !n.resolved).length;
    all('.nav-annot-cnt').forEach(el => {
      const n = chapters.get(el.closest('.nav-item').dataset.chap);
      el.style.display = n ? 'inline-flex' : 'none';
      el.textContent = n || '';
    });
    const body = $('drawer-body');
    body.replaceChildren(...list.map(a => noteCard(a,false)));
    if (!list.length) body.innerHTML = '<div class="empty-well">' + UI.html('none') + '</div>';
    rail.replaceChildren(...attached.map(a => noteCard(a,true)));
    all('.has-annot-dot',main).forEach(el => el.remove());
    for (const host of all('.para, .sbs-cell', main)) {
      const pid = host.closest('[data-pid]').dataset.pid;
      if (!counts.has(pid)) continue;
      const btn = document.createElement('button');
      btn.className = 'has-annot-dot tone-tabular';
      UI.attr(btn, 'title', 'locate');
      btn.innerHTML = ICON_MSG + counts.get(pid);
      btn.onclick = () => showCards(pid);
      host.append(btn);
    }
    if (typeof renderMathInElement === 'function') {
      for (const root of [body,rail]) renderMathInElement(root, {
        delimiters:[{left:'$$',right:'$$',display:false},{left:'$',right:'$',display:false}],
        throwOnError:false, strict:false
      });
    }
    layoutMarginNotes();
    schedulePosition();
  }
  all('.md-filters button').forEach(btn => btn.onclick = () => {
    filter = btn.dataset.filter;
    keepPlace(renderNotes);
  });
  $('md-copy').onclick = async () => {
    const md = ANNOTATIONS.map(a => {
      const header = [a.chapter_title || a.chapter, pairName(a), tagKey(a.tag) ? UI.t(tagKey(a.tag)) : a.tag].filter(Boolean).join(' · ');
      const quote = a.selected_quote ? '\n\n  > ' + a.selected_quote.replace(/\n/g,'\n  > ') : '';
      return `- [${a.resolved ? 'x' : ' '}] **${header}**${quote}\n\n  ${(a.comment || '').replace(/\n/g,'\n  ')}`;
    }).join('\n\n');
    try {
      await navigator.clipboard.writeText(md);
      feedback('copied',false,{count:ANNOTATIONS.length});
    } catch { feedback('clipboard',true); }
  };

  // Never let a failed GET become a writable empty list, or a failed POST
  // replace the last confirmed UI state. Preserve every legacy and extra field.
  const stamp = () => new Date().toLocaleTimeString(UI.lang, {hour12:false});
  async function readNotes() {
    const response = await fetch(NOTES_URL, {cache:'no-store'});
    if (!response.ok) throw Object.assign(new Error(), {key:'readFailed'});
    const notes = await response.json();
    if (!Array.isArray(notes) || !response.headers.get('ETag')) throw Object.assign(new Error(), {key:'invalidNotes'});
    version = response.headers.get('ETag');
    ANNOTATIONS = notes;
    keepPlace(renderNotes);
  }
  async function commit(next, message) {
    if (!version || saving) return false;
    saving = saveButton.disabled = true;
    $('note-input').readOnly = true;
    try {
      const response = await fetch(NOTES_URL, {
        method:'POST', headers:{'Content-Type':'application/json','If-Match':version},
        body:JSON.stringify(next)
      });
      if (response.status === 412) {
        await readNotes();
        throw Object.assign(new Error(), {key:'staleNotes'});
      }
      if (!response.ok) throw Object.assign(new Error(), {key:'writeFailed'});
      version = response.headers.get('ETag');
      ANNOTATIONS = next;
      if (modal.style.display === 'flex' && filter === 'resolved' && !editingId) filter = 'all';
      keepPlace(renderNotes);
      feedback(message);
      return true;
    } catch (err) {
      feedback(err.key || 'writeFailed', true);
      return false;
    } finally {
      saving = saveButton.disabled = false;
      $('note-input').readOnly = false;
    }
  }
  function setOverlayFocus() {
    const composing = modal.style.display === 'flex';
    shell.inert = composing || drawer.classList.contains('open');
    drawer.inert = composing || !drawer.classList.contains('open');
    if (shell.inert) bubble.style.display = 'none';
  }
  window.toggleDrawer = force => {
    displayDrawer(force);
    setOverlayFocus();
    (drawer.inert ? notesButton : $('md-copy').disabled ? drawer.querySelector('[data-i18n-aria-label="close"]') : $('md-copy'))
      .focus({preventScroll:true});
  };
  for (const [name, handler] of Object.entries({openComposer: newDraft, editNote: editDraft})) {
    window[name] = (...args) => {
      if (!version || saving) return feedback('notReady',true);
      focusBefore = document.activeElement;
      handler(...args);
      setOverlayFocus();
    };
  }
  window.closeComposer = () => {
    if (saving) return;
    modal.style.display = 'none';
    setOverlayFocus();
    focusBefore?.focus({preventScroll:true});
  };
  window.submitNote = async () => {
    if (modal.style.display !== 'flex' || saving) return;
    const comment = $('note-input').value.trim();
    if (!comment) return feedback('required',true);
    const m = META[activePid];
    const fields = {comment, tag:selectedTag, updated_at:stamp()};
    let next;
    if (editingId) {
      if (!ANNOTATIONS.some(a => a.id === editingId)) return feedback('removed',true);
      next = ANNOTATIONS.map(a => a.id === editingId ? {...a,...fields} : a);
    } else {
      next = [...ANNOTATIONS, {
        id:'n_' + Date.now() + '_' + Math.random().toString(36).slice(2,6), pid:activePid,
        chapter:m.chapter, chapter_title:m.chapter_title, file:m.file, part:m.part, carbon_part:m.part,
        base_version:m.base_version, target_version:m.target_version,
        selected_quote:activeQuote, para_new_preview:m.raw_new, para_old_preview:m.raw_old,
        ...fields
      }];
    }
    if (await commit(next,'saved')) window.closeComposer();
  };

  document.addEventListener('keydown', e => {
    if (e.defaultPrevented || e.isComposing || shell.inert) return;
    if (e.key === 'Escape') {
      if (!find.hidden) {
        e.preventDefault();
        closeSearch();
        $('md-search').focus({preventScroll:true});
      } else if (!versions.hidden) {
        showVersions(false);
        $('md-pair').focus({preventScroll:true});
      }
      bubble.style.display = 'none';
      return;
    }
    if (e.target.matches('input,textarea,select,[contenteditable]')) return;
    if ((e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) ||
        ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k')) {
      e.preventDefault();
      openSearch();
      return;
    }
    if (e.metaKey || e.ctrlKey || e.shiftKey || !changes.length) return;
    const keys = e.altKey ? ['ArrowUp','ArrowDown'] : ['[',']'];
    if (keys.includes(e.key)) {
      e.preventDefault();
      step(e.key === keys[0] ? -1 : 1);
    }
  });
  displayMode(mode);
  displayChanges(only);
  updateView();
  const notesReady = readNotes().catch(err => feedback(err.key || 'readFailed',true));
  requestAnimationFrame(() => restoreDocumentPosition(true));
  window.addEventListener('hashchange', () => restoreDocumentPosition(false));
})();
"""


MD_TAGS = ("tag.general", "tag.revert", "tag.style", "tag.logic", "tag.shorten", "tag.expand")
EN_TAGS = ("tag.wording", "tag.rigor", "tag.length", "tag.logic", "tag.more", "tag.restore")


def version_label(version):
    ident, label = version["id"], version.get("label") or ""
    if not label or label == ident:
        return ident
    return label if label.startswith(ident + " ") else f"{ident} · {label}"


def source_blocks(section):
    """Reattach comments, list boundaries and wrappers skipped by the prose parser."""
    blocks = section["blocks"]
    raw = [dict(block["raw"]) for block in blocks]
    for side, source in section["raw"].items():
        pos, last = 0, None
        for item, block in zip(raw, blocks):
            span = block["spans"][side]
            if span:
                pos_end = span["raw_end"]
                item[side] = source[pos:pos_end].strip("\r\n")
                pos, last = pos_end, item
        if last is not None:
            last[side] += source[pos:].rstrip("\r\n")
    return raw


def source_diff(left, right):
    """Diff literal TeX before escaping. PRE keeps auto-render away from source."""
    clean = html.escape(right)
    if left == right:
        return (clean,) * 4
    tokens = r"\\[a-zA-Z]+|\\.|\w+|\s+|."
    old, new = (re.findall(tokens, s) for s in (left, right))
    a, b, both = [], [], []
    for op, i, j, k, end in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        x, y = html.escape("".join(old[i:j])), html.escape("".join(new[k:end]))
        if op != "equal":
            if x:
                x = f'<del class="diff-del">{x}</del>'
            if y:
                y = f'<ins class="diff-ins">{y}</ins>'
        a.append(x)
        b.append(y)
        both.append(x if op == "equal" else x + y)
    return "".join(a), "".join(b), "".join(both), clean


def latex_fragment(markup, raw, cls):
    # Only the backend's escaped fragments can contribute rendered HTML.
    rich = (markup.replace('<ins class="add">', '<ins class="add diff-ins">')
                  .replace('<del class="del">', '<del class="del diff-del">')
                  .replace('<div class="table">', '<div class="table md-table-wrap">')
                  .replace("<table>", '<table class="md-table">'))
    return (f'<div class="{cls} latex-rendered">{rich}</div>'
            f'<pre class="{cls} latex-raw"><code>{raw}</code></pre>')


def latex_section(section, base, target, labels, metadata):
    chapter = section["id"]
    title, filename = html.escape(section["title"]), html.escape(section["file"])
    stats = (f'<span class="stat-delta stat-add">+{section["added"]}</span>'
             f'<span class="stat-delta stat-del">−{section["deleted"]}</span>')
    rows, inline, clean = [], [], []
    changed = False
    target_etag = etag(section["raw"]["right"].encode())
    for block, src in zip(section["blocks"], source_blocks(section)):
        pid = block["id"]
        kind = {"insert": "ins", "delete": "del", "replace": "mod", "equal": "eq"}[block["status"]]
        if kind == "eq" and src["left"] != src["right"]:
            kind = "mod"
        changed = changed or kind != "eq"
        role = "role-" + block["kind"]
        attrs = f'data-pid="{pid}" data-kind="{kind}"'
        metadata[pid] = dict(chapter=chapter, chapter_title=section["title"], file=section["file"],
                             part=block["kind"], base_version=base, target_version=target,
                             raw_new=src["right"][:320], raw_old=src["left"][:320],
                             edit=edit_anchor(block["spans"]["right"], block["raw"]["right"], target_etag))
        trigger = (f'<button class="note-trigger tone-pressable" data-i18n-title="addNote" data-i18n-aria-label="addNote" '
                   f'onclick="openComposer(\'{pid}\', \'\')">{ICON_MSG}</button>')
        left, right, both, new = source_diff(src["left"], src["right"])
        cells = []
        for side, raw, version in (("left", left, "old"), ("right", right, "new")):
            text = latex_fragment(block["sbs"][side], raw, "sbs-text")
            style = f"mod-{version}" if kind == "mod" else kind
            if not src[side]:
                style = "empty"
            elif side == "right" or kind == "del":
                text = f'<div class="sbs-cell">{text}{trigger}</div>'
            cells.append(f'<td class="cell-{style}">{text}</td>')
        rows.append(f'<tr {attrs} class="sbs-row {role}">{"".join(cells)}</tr>')
        for out, key, raw, style in ((inline, "inline", both, f"kind-{kind}"),
                                     (clean, "clean", new, "clean-para")):
            if key == "clean" and kind == "del":
                continue
            text = latex_fragment(block[key], raw, "para-body")
            out.append(f'<div class="block-wrap" {attrs}><div class="para {style} {role}">'
                       f'{text}{trigger}</div></div>')

    nav = f"""<a class="nav-item" href="#{chapter}" data-chap="{chapter}" data-changed="{int(changed)}">
      <span class="nav-title">{title}</span>
      <span class="nav-right"><span class="nav-annot-cnt" style="display:none"></span>
      <span class="nav-stat">{stats}</span></span></a>"""
    body = f"""<section id="{chapter}" class="tone-card chap" data-changed="{int(changed)}">
      <header class="chap-hdr"><div class="chap-hdr-left"><h2 class="chap-title">{title}</h2>
        <span class="chap-file">{ICON_FILE}<code>{filename}</code></span></div>
        <div class="chap-hdr-right">{stats}</div></header>
      <div class="view-sbs"><table class="sbs">
        <thead><tr><th>{labels[base]}</th><th>{labels[target]}</th></tr></thead>
        <tbody>{"".join(rows)}</tbody></table></div>
      <div class="view-inline" style="display:none">{"".join(inline)}</div>
      <div class="view-clean" style="display:none">{"".join(clean)}</div>
    </section>"""
    return nav, body, changed


EN_STYLE = r"""
.en-review .topbar { padding-inline:clamp(10px,1.3vw,24px); gap:6px; }
.en-review .topbar .tb-group { gap:6px; }
.en-review .topbar :is(.tone-btn,.tone-seg-item) { font-size:13px; padding-inline:9px; text-decoration:none; }
.en-review .topbar .tone-btn[data-size=icon] { padding:0; width:28px; }
.en-review #en-raw[aria-pressed=true] { background:var(--tone-primary); color:var(--tone-ink-on-primary); }
.en-review .nav-title { font-size:13px; line-height:1.45; }
.en-review .nav-item { padding:9px; }
.en-review .nav-item[data-changed="0"] .nav-stat { opacity:.55; }
.en-review .nav-annot-cnt { padding:1px 5px; }
.en-review .chap { padding:18px 20px 20px; }
.en-review .chap-hdr { margin-bottom:10px; }
.en-review table.sbs > thead > tr > th { overflow-wrap:anywhere; color:var(--tone-ink-muted); font-size:13px; }
.en-review table.sbs > tbody > tr > td { font-size:15px; line-height:1.75; padding:12px 14px; }
.en-review .sbs-cell { padding-right:32px; }
.en-review .sbs-row:not(.role-table) .sbs-cell:has(.has-annot-dot) { padding-right:48px; }
.en-review .latex-rendered { overflow-wrap:anywhere; }
.en-review .latex-rendered :is(p,figure,h2,h3,h4) { margin:0; }
.en-review .latex-rendered :is(h2,h3,h4) { font-size:1.08em; font-weight:600; }
.en-review .latex-rendered :is(cite,.ref) { font-size:.9em; color:var(--tone-ink-muted); font-style:normal; }
.en-review .latex-rendered :is(caption,figcaption) { font-size:13px; text-align:left; padding:8px 0; }
.en-review .latex-rendered .marker { color:var(--tone-ink-muted); font-weight:600; }
.en-review .latex-rendered .katex-display { padding:6px 0; max-width:100%; }
.en-review .latex-rendered .md-table-wrap { max-width:100%; overflow:auto; }
.en-review .latex-raw { white-space:pre-wrap; overflow-wrap:anywhere; margin:0; word-break:break-word; }
.en-review .latex-raw code { font:13px/1.75 var(--tone-font-mono); }
.en-review:not(.en-raw) .latex-raw, .en-raw :is(.latex-rendered,.md-table-tools) { display:none; }
.en-review :is(.diff-ins,.diff-del) { box-decoration-break:clone; }
@media (max-width:1460px) {
  .en-review .topbar :is(.tone-btn,.tone-seg-item) { padding-inline:6px; font-size:12.5px; }
  .en-review .topbar .tb-group { gap:4px; }
  .en-review .topbar .tone-switch-wrap { margin-inline:2px; }
  .en-review #md-search kbd { display:none; }
}
"""


def render_en_html(query, accept_language=""):
    versions = latex_versions()
    base, target = latex_pair(versions, query)
    diff = latex_diff.build_en_section_diff(WORKSPACE, PAPER_DIR, base, target, MAIN_TEX)
    labels = {v["id"]: version_label(v) for v in versions}
    defaults = {v["id"]: v["default_label"] for v in versions if v.get("default_label")}
    return render_html(base, target, list(labels), diff, labels, query=query, accept_language=accept_language,
                       default_labels=defaults)


def render_html(base_v, target_v, all_vs, diff=None, labels=None, sources=None, *,
                query=None, accept_language="", default_labels=None):
    cfg = load_config(WORKSPACE)
    doc_title = cfg.get("title", "Paper Review Studio")
    dir_label = cfg.get("source_dir_label", "")
    latex = diff is not None
    route = "/en" if latex else "/"
    tabs = tab_labels(cfg)
    switcher = studio_switch(route, tabs)
    tags = EN_TAGS if latex else MD_TAGS
    chips = "".join(f'<button type="button" class="tag-chip tone-pressable" data-tag="{t}" data-i18n="{t}"></button>'
                    for t in tags)
    vlabels = labels if latex else cfg.get("version_labels", {})
    if sources is None:
        sources = source_files("section" if latex else "chapter", cfg)
    editable = [uid for uid, (_, path) in sources.items() if writable(path)]
    # Bind generated defaults by provenance, never by matching arbitrary manuscript text.
    # If someone renamed a generated version after creation, respect that override.
    if latex:
        kinds = {"initial": "firstTexSnapshot", "snapshot": "texSnapshot"}
        generated = {v: kinds[k] for v, k in (default_labels or {}).items() if k in kinds}
    else:
        generated = {v: "mdSnapshot" for v in cfg.get("default_version_labels", [])}
    generated = {v: key for v, key in generated.items()
                 if vlabels.get(v) == ui_i18n.translate("en", key, version=v)}
    custom_live = cfg.get("version_labels", {}).get("live")
    if custom_live:
        vlabels = {**vlabels, "live": custom_live}
    else:
        generated["live"] = "liveDraft"

    def version_text(version):
        return '<span data-i18n="live"></span>' if version == "live" else html.escape(version)

    def version_binding(version):
        if version not in generated:
            return ""
        args = html.escape(json.dumps({"version": version}))
        return f' data-i18n="{generated[version]}" data-i18n-args="{args}"'

    def display_label(version):
        binding = version_binding(version)
        return f"<span{binding}></span>" if binding else html.escape(vlabel(version, vlabels))

    def options(selected):
        result = []
        for version in all_vs:
            active = " selected" if version == selected else ""
            binding = version_binding(version)
            text = "" if binding else html.escape(vlabel(version, vlabels))
            result.append(f'<option value="{version}"{active}{binding}>{text}</option>')
        return "".join(result)

    edit_config = dict(files=editable, rebuild=latex and can_rebuild(),
                       next_version=next_md_version(all_vs) if not latex and editable else None)
    meta_map, nav_items, sec_html = {}, [], []
    chapters = []
    if latex:
        escaped = {key: display_label(key) for key in vlabels}
        sum_add, sum_del, sum_ch_changed = diff["added"], diff["deleted"], 0
        for section in diff["sections"]:
            nav, body, changed = latex_section(section, base_v, target_v, escaped, meta_map)
            nav_items.append(nav)
            sec_html.append(body)
            sum_ch_changed += changed
    else:
        chapters = [
            build_chapter_blocks(c["id"], c["title"], c["file"], c.get("part", "part1"),
                                 base_v, target_v, dir_label, sources.get(c["id"], (None, None))[1])
            for c in cfg.get("chapters", [])
        ]
        sum_add = sum(c["added"] for c in chapters)
        sum_del = sum(c["deleted"] for c in chapters)
        sum_ch_changed = sum(c["added"] > 0 or c["deleted"] > 0 for c in chapters)

    base_opts, target_opts = options(base_v), options(target_v)

    quick_pairs = []
    for i in range(len(all_vs) - 1):
        a, b = all_vs[i], all_vs[i + 1]
        act = 'data-active="true"' if (base_v == a and target_v == b) else ""
        quick_pairs.append(
            f'<a class="tone-seg-item tone-pressable" {act} href="{route}?base={a}&target={b}">{version_text(a)} → {version_text(b)}</a>'
        )
    if len(all_vs) >= 3:
        a, b = all_vs[0], all_vs[-1]
        act = 'data-active="true"' if (base_v == a and target_v == b) else ""
        quick_pairs.append(
            f'<a class="tone-seg-item tone-pressable" {act} href="{route}?base={a}&target={b}">{version_text(a)} → {version_text(b)} <span data-i18n="full"></span></a>'
        )

    for ch in chapters:
        fid = ch["fid"]
        if ch["is_new"]:
            stat_html = f'<span class="stat-delta stat-add tone-tabular">+{ch["added"]}</span>'
            hdr_stat = f'<span class="meta-chip" data-i18n="new"></span><span class="stat-delta stat-add tone-tabular">+{ch["added"]}</span>'
        elif ch["added"] == 0 and ch["deleted"] == 0:
            stat_html = '<span class="stat-muted">—</span>'
            hdr_stat = '<span class="stat-muted" data-i18n="unchanged"></span>'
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
                "edit": edit_anchor(b.get("source"), b["raw_new"], ch["etag"]),
            }
            role_cls = f"role-{role}"
            inl_parts.append(
                f'<div class="block-wrap" data-pid="{pid}" data-kind="{kind}">'
                f'  <div class="para kind-{kind} {role_cls}" data-pid="{pid}">'
                f'    <div class="para-body">{b["inline"]}</div>'
                f'    <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" data-i18n-title="addNote" data-i18n-aria-label="addNote">{ICON_PLUS}<span data-i18n="note"></span></button>'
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
                    f'      <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" data-i18n-title="addNote" data-i18n-aria-label="addNote">{ICON_PLUS}<span data-i18n="note"></span></button>'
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
                    f'      <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" data-i18n-title="addNote" data-i18n-aria-label="addNote">{ICON_PLUS}<span data-i18n="note"></span></button>'
                    f'    </div>'
                    f'  </td>'
                    f'</tr>'
                )

            if b["clean"] is not None:
                cln_parts.append(
                    f'<div class="block-wrap" data-pid="{pid}" data-kind="{kind}">'
                    f'  <div class="para clean-para {role_cls}" data-pid="{pid}">'
                    f'    <div class="para-body">{b["clean"]}</div>'
                    f'    <button class="note-trigger tone-pressable" type="button" onclick="openComposer(\'{pid}\', \'\')" data-i18n-title="addNote" data-i18n-aria-label="addNote">{ICON_PLUS}<span data-i18n="note"></span></button>'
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
                  <th>{display_label(base_v)}</th>
                  <th>{display_label(target_v)}</th>
                </tr>
              </thead>
              <tbody>{"".join(sbs_parts)}</tbody>
            </table>
          </div>
          <div class="view-inline" style="display:none;">{"".join(inl_parts)}</div>
          <div class="view-clean" style="display:none;">{"".join(cln_parts)}</div>
        </section>
        ''')

    edit_json = json.dumps(edit_config, ensure_ascii=False).replace("<", r"\u003c")
    meta_json = json.dumps(meta_map, ensure_ascii=False).replace("<", r"\u003c")
    page = f'''<!DOCTYPE html>
<html lang="zh-CN" data-tone-mode="light" data-tone-accent="obsidian">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(doc_title)} · {tabs[TAB_ROUTES[route]]} · {base_v} → {target_v}</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="/assets/katex/katex.min.css">
<script src="/assets/katex/katex.min.js"></script>
<script src="/assets/katex/auto-render.min.js"></script>
<script>
history.scrollRestoration = 'manual';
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

@media (prefers-reduced-motion: reduce) {{ *, *::before, *::after {{ transition-duration: 0.01ms !important; scroll-behavior: auto !important; }} }}
{SWITCH_STYLE}
{MD_STYLE}
{EN_STYLE if latex else ""}
{EDIT_STYLE}
{EDIT_PANEL_STYLE}
{MOBILE_STYLE}
</style>
</head>
<body class="{'en-review' if latex else ''}">
<div class="shell">
  <aside class="sidebar">
    <div class="sb-brand">
      {TONE_EMBLEM}
      <div>
        <div class="sb-brand-title">{html.escape(doc_title)}</div>
        <div class="sb-brand-ver">{version_text(base_v)} → {version_text(target_v)}</div>
      </div>
    </div>

    {switcher}
    <div class="sb-summary tone-tabular">
      <span><span class="sb-summary-val">{sum_ch_changed}</span> <span data-i18n="{'sections' if latex else 'chapters'}"></span></span>
      <span class="stat-add">+{sum_add}</span>
      <span class="stat-del">−{sum_del}</span>
    </div>

    <nav class="sb-nav tone-no-scrollbar" id="sb-nav">
      {"".join(nav_items)}
    </nav>

    <div class="sb-footer">
      <div class="accent-dots" role="group" data-i18n-aria-label="accent">
        <button class="accent-dot" data-accent="obsidian" onclick="setAccent('obsidian')" data-i18n-title="obsidian"><span style="background:#1a1a17"></span></button>
        <button class="accent-dot" data-accent="terracotta" onclick="setAccent('terracotta')" data-i18n-title="terracotta"><span style="background:#cc3a1d"></span></button>
        <button class="accent-dot" data-accent="cobalt" onclick="setAccent('cobalt')" data-i18n-title="cobalt"><span style="background:#0070cc"></span></button>
        <button class="accent-dot" data-accent="forest" onclick="setAccent('forest')" data-i18n-title="forest"><span style="background:#1a7e64"></span></button>
      </div>
      {ui_i18n.BUTTON}
      <button class="tone-btn tone-pressable" data-variant="ghost" data-size="icon" id="mode-toggle" onclick="toggleTheme()" data-i18n-title="theme" data-i18n-aria-label="theme">
        <span id="icon-theme">{ICON_MOON}</span>
      </button>
    </div>
  </aside>

  <div class="main-col">
    <header class="topbar tone-glass-bar">
      <div class="tb-group">
        <div class="tone-seg" role="navigation" data-i18n-aria-label="pairs">
          {"".join(quick_pairs)}
        </div>
        <span class="tb-divider"></span>
        <select id="sel-base" class="tone-field vsel" onchange="goCompare()" data-i18n-aria-label="baseVersion">{base_opts}</select>
        <span class="arrow-sep">{ICON_ARROW}</span>
        <select id="sel-target" class="tone-field vsel" onchange="goCompare()" data-i18n-aria-label="targetVersion">{target_opts}</select>
      </div>

      <div class="tb-group">
        <div class="tone-seg" role="tablist" data-i18n-aria-label="readMode">
          <button class="tone-seg-item tone-pressable" type="button" id="btn-sbs" onclick="setMode('sbs')" data-i18n="side"></button>
          <button class="tone-seg-item tone-pressable" type="button" id="btn-inline" onclick="setMode('inline')" data-i18n="inline"></button>
          <button class="tone-seg-item tone-pressable" type="button" id="btn-clean" onclick="setMode('clean')"><span data-i18n="clean"></span>{"" if latex else " " + version_text(target_v)}</button>
        </div>
        <span class="tb-divider"></span>
        <label class="tone-switch-wrap">
          <button type="button" role="switch" aria-checked="false" id="sw-changes" data-i18n-aria-label="changesOnly" class="tone-switch" onclick="toggleOnlyChanges()">
            <span class="tone-switch-thumb"></span>
          </button>
          <span data-i18n="changesOnly"></span>
        </label>
        <button class="tone-btn tone-pressable" type="button" data-variant="secondary" onclick="toggleDrawer()">
          {ICON_MSG}
          <span data-i18n="notes"></span>
          <span class="tone-tabular" id="total-cnt">0</span>
        </button>
      </div>
    </header>

    <div class="stage-grid">
      <main class="content-well" id="content-well">
        {"".join(sec_html)}
      </main>
      <aside class="margin-rail empty" id="margin-rail" data-i18n-aria-label="margin"></aside>
    </div>
  </div>
</div>

<div id="sel-bubble" class="tone-glass-floating"><button class="sel-action">{ICON_MSG}<span data-i18n="selection"></span></button></div>

<div id="modal-bg" class="modal-scrim" onclick="if(event.target===this) closeComposer()">
  <div class="modal-panel tone-glass-floating" role="dialog" aria-modal="true" aria-labelledby="modal-title">
    <div class="modal-hdr">
      <h3 id="modal-title" data-i18n="addNote"></h3>
      <button class="tone-btn tone-pressable" type="button" data-variant="ghost" data-size="icon" onclick="closeComposer()" data-i18n-aria-label="close">{ICON_CLOSE}</button>
    </div>
    <div id="modal-quote" class="annot-quote" style="display:none;"></div>
    <div class="tag-row" id="tag-row">
      {chips}
    </div>
    <textarea id="note-input" class="tone-field" data-i18n-placeholder="noteHint" data-i18n-aria-label="noteHint"></textarea>
    <div class="modal-foot">
      <span class="kbd-hint"><kbd>⌘</kbd><kbd>↵</kbd><span data-i18n="save"></span></span>
      <div class="tb-group">
        <button class="tone-btn tone-pressable" type="button" data-variant="secondary" onclick="closeComposer()" data-i18n="cancel"></button>
        <button class="tone-btn tone-pressable" type="button" data-variant="primary" onclick="submitNote()" data-i18n="saveNote"></button>
      </div>
    </div>
  </div>
</div>

<div id="drawer-scrim" class="drawer-scrim" onclick="toggleDrawer(false)"></div>
<aside id="drawer" class="drawer tone-glass-floating" data-i18n-aria-label="noteList">
  <div class="drawer-hdr">
    <span class="drawer-title" data-i18n="noteList"></span>
    <button class="tone-btn tone-pressable" type="button" data-variant="ghost" data-size="icon" onclick="toggleDrawer(false)" data-i18n-aria-label="close">{ICON_CLOSE}</button>
  </div>
  <div id="drawer-body" class="drawer-body tone-scrollbar"></div>
</aside>

<div id="toast" class="toast tone-glass-floating">{ICON_CHECK}<span id="toast-msg"></span></div>

{EDIT_TEMPLATE}
<script>
const META = {meta_json};
const EDIT = {edit_json};
const isLatex = {json.dumps(latex)};
{POSITION_CLIENT}
{MOBILE_CLIENT}
const desktopModeKey = isLatex ? 'prs_en_diff_mode' : 'prs_diff_mode';
const modeKey = () => desktopModeKey + (phone.matches ? '_mobile' : '');
function preferredMode() {{
  const saved = localStorage.getItem(modeKey());
  return ['sbs','inline','clean'].includes(saved) ? saved : phone.matches ? 'inline' : 'sbs';
}}
const CHANGES_KEY = isLatex ? 'prs_en_only_changes' : 'prs_only_changes';
const NOTES_URL = isLatex ? '/api/en-annotations' : '/api/annotations';
const tagKeys = [...document.querySelectorAll('.tag-chip')].map(el => el.dataset.tag);
const DEFAULT_TAG = tagKeys[0];
// Preserve legacy tag values on disk. Localize only the built-in choices.
const tagKey = value => tagKeys.find(key => value === key || value === UI.t(key, {{}}, 'zh'));
const ICON_SUN = `{ICON_SUN}`;
const ICON_MOON = `{ICON_MOON}`;
const ICON_MSG = `{ICON_MSG}`;
let ANNOTATIONS = [];
let activePid = null;
let activeQuote = "";
let editingId = null;
let selectedTag = DEFAULT_TAG;
let toastTimer = null;

function showToast(msg) {{
  const t = document.getElementById('toast');
  document.getElementById('toast-msg').replaceChildren(msg);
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
  const params = new URLSearchParams(location.search);
  params.set('base', b);
  params.set('target', t);
  window.location.href = '{route}?' + params;
}}

function displayMode(mode) {{
  localStorage.setItem(modeKey(), mode);
  ['sbs', 'inline', 'clean'].forEach(m => {{
    const el = document.getElementById('btn-' + m);
    if (el) el.setAttribute('data-active', m === mode ? 'true' : 'false');
  }});
  document.querySelectorAll('.view-sbs').forEach(d => d.style.display = mode === 'sbs' ? 'block' : 'none');
  document.querySelectorAll('.view-inline').forEach(d => d.style.display = mode === 'inline' ? 'block' : 'none');
  document.querySelectorAll('.view-clean').forEach(d => d.style.display = mode === 'clean' ? 'block' : 'none');
  requestAnimationFrame(layoutMarginNotes);
}}

function displayChanges(force) {{
  const sw = document.getElementById('sw-changes');
  const next = typeof force === 'boolean' ? force : sw.getAttribute('aria-checked') !== 'true';
  sw.setAttribute('aria-checked', next ? 'true' : 'false');
  document.body.classList.toggle('only-changes', next);
  localStorage.setItem(CHANGES_KEY, next ? '1' : '0');
  requestAnimationFrame(layoutMarginNotes);
}}

function getVisibleAnchor(pid) {{
  const mode = document.body.dataset.mdMode || preferredMode();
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

function newDraft(pid, quote) {{
  activePid = pid;
  activeQuote = quote || '';
  editingId = null;
  const m = META[pid] || {{}};
  UI.set(document.getElementById('modal-title'), 'addAt', {{title:m.chapter_title || pid}});
  const qEl = document.getElementById('modal-quote');
  if (activeQuote) {{ qEl.textContent = '“' + activeQuote + '”'; qEl.style.display = 'block'; }}
  else {{ qEl.style.display = 'none'; }}
  document.getElementById('note-input').value = '';
  setTag(DEFAULT_TAG);
  document.getElementById('modal-bg').style.display = 'flex';
  setTimeout(() => document.getElementById('note-input').focus(), 30);
}}

function editDraft(id) {{
  const a = ANNOTATIONS.find(x => x.id === id);
  if (!a) return;
  activePid = a.pid;
  activeQuote = a.selected_quote || '';
  editingId = id;
  UI.set(document.getElementById('modal-title'), 'editAt', {{title:a.chapter_title}});
  const qEl = document.getElementById('modal-quote');
  if (activeQuote) {{ qEl.textContent = '“' + activeQuote + '”'; qEl.style.display = 'block'; }}
  else {{ qEl.style.display = 'none'; }}
  document.getElementById('note-input').value = a.comment;
  setTag(a.tag || DEFAULT_TAG);
  document.getElementById('modal-bg').style.display = 'flex';
  setTimeout(() => document.getElementById('note-input').focus(), 30);
}}

function setTag(t) {{
  selectedTag = t;
  document.querySelectorAll('.tag-chip').forEach(p => p.setAttribute('data-active', p.dataset.tag === tagKey(t) ? 'true' : 'false'));
}}
document.querySelectorAll('.tag-chip').forEach(p => p.addEventListener('click', () => setTag(p.dataset.tag)));

function displayDrawer(force) {{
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
function readSelection() {{
  if (document.getElementById('modal-bg').style.display === 'flex' || document.querySelector('.edit-panel')) return;
  const sel = window.getSelection();
  const txt = sel ? sel.toString().trim() : '';
  if (txt.length >= 2) {{
    let node = sel.anchorNode;
    while (node && node.nodeType !== 1) node = node.parentNode;
    const wrap = node ? node.closest('[data-pid]') : null;
    if (wrap) {{
      const rect = sel.getRangeAt(0).getBoundingClientRect();
      pendingSel = {{ pid: wrap.dataset.pid, quote: txt.slice(0, 220) }};
      previewQuote(pendingSel.quote);
      bubble.style.left = Math.min(window.innerWidth - 140, Math.max(12, rect.left + rect.width / 2 - 54)) + 'px';
      bubble.style.top = Math.max(12, rect.top - 42) + 'px';
      bubble.style.display = 'inline-flex';
      return;
    }}
  }}
  clearSelectionBar();
}}
function clearSelectionBar() {{
  pendingSel = null;
  bubble.style.display = 'none';
}}
const previewQuote = selectionActions(readSelection, () => {{
  if (pendingSel) openComposer(pendingSel.pid, pendingSel.quote);
  clearSelectionBar();
  getSelection()?.removeAllRanges();
}}, clearSelectionBar);
document.addEventListener('mouseup', e => {{
  if (!touchUI() && !e.target.closest('#sel-bubble, .edit-panel')) readSelection();
}});

/* Scroll-spy active chapter highlight */
const navLinks = new Map();
document.querySelectorAll('.nav-item').forEach(el => navLinks.set(el.dataset.chap, el));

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
{SNAPSHOT_CLIENT if latex else ""}
{MD_CLIENT}
{EDIT_SURFACES}
{EDIT_CLIENT}
mobileControls(false, {json.dumps(not latex and has_source())});
{THEME_SYNC}
{BADGE_CLIENT}
</script>
</body>
</html>'''
    return ui_i18n.render(page, cfg, query, accept_language)


PDF_LAYER_STYLE = """
dialog.edit-panel.pdf-editor {
  position:fixed; inset:auto 0 20px; margin:0 auto; width:min(800px,94vw); padding:18px;
  max-height:80dvh; overflow:auto; overscroll-behavior:contain; box-shadow:0 10px 44px #0003;
  border:1px solid var(--tone-border-strong); background:var(--tone-bg-surface);
  --tone-bg-subtle:var(--soft,var(--tone-bg)); --tone-border-control:var(--tone-border-strong);
  --tone-danger-ink:var(--red,var(--tone-danger)); }
dialog.pdf-editor::backdrop { background:#10101629; backdrop-filter:none; }
.pdf-editor .edit-file { font:12px/1.6 var(--tone-font-mono); margin-right:auto; }
.pdf-editor .tex-visual { padding:14px; font:17px/1.65 Georgia,serif; min-height:104px; max-height:36dvh; overflow:auto; }
.pdf-editor .edit-body:focus-within { border-color:var(--tone-accent); }
.pdf-editor .edit-body:has(.tex-visual:not([hidden])) .edit-mirror { display:none; }
dialog.pdf-editor textarea { min-height:120px; max-height:36dvh; }
.pdf-editor .edit-head { margin-bottom:6px; }
.pdf-editor .edit-foot { justify-content:flex-end; }
.pdf-editor .edit-method { border-radius:8px; padding:2px 7px; color:var(--green,var(--tone-success));
  background:var(--tone-bg-subtle); font-weight:600; font-size:12px; }
.pdf-editor .full-source { margin-right:auto; }
.pdf-editor .full-source pre { padding:12px; }
#sel-bubble .pdf-edit-selection { white-space:nowrap; }
@media (pointer:coarse), (max-width:720px) {
  #sel-bubble button.pdf-edit-selection:not([hidden]) { display:block; min-height:38px; white-space:nowrap; padding:0 5px; }
  dialog.edit-panel.pdf-editor { width:100%; max-width:100%; bottom:0; padding:12px 12px calc(12px + env(safe-area-inset-bottom));
    border-radius:16px 16px 0 0; max-height:85dvh; }
  .pdf-editor .edit-foot button { min-height:44px; white-space:normal; height:auto; }
  .pdf-editor input, dialog.pdf-editor textarea { font-size:16px; }
  .pdf-editor .edit-file { flex-basis:100%; }
}

/* PDF.js 4.10.38 textLayer rules only. Keep the full viewer stylesheet's
   document, dialog and form defaults out of the Tone UI (Mozilla, Apache 2.0). */
.hiddenCanvasElement { display: none; }
.pdf-page-stage, .sheet {
  position: relative; overflow: hidden; user-select: text; color-scheme: light;
  --scale-round-x: 0.01px; --scale-round-y: 0.01px;
}
.pdf-page-stage canvas, .sheet canvas {
  display: block; position: relative; z-index: 1; width: 100%; height: 100%;
}
.pdf-page-stage .textLayer, .sheet .textLayer {
  position: absolute; inset: 0; z-index: 2; line-height: 1; overflow: clip;
  text-align: initial; transform-origin: 0 0; forced-color-adjust: none;
  -webkit-text-size-adjust: none; text-size-adjust: none; caret-color: CanvasText;
}
.textLayer :is(span, br) {
  color: transparent; position: absolute; white-space: pre; cursor: text;
  transform-origin: 0 0; font-weight: normal; letter-spacing: normal;
}
.textLayer span.markedContent { top: 0; height: 0; }
.textLayer[data-main-rotation="90"] { transform: rotate(90deg) translateY(-100%); }
.textLayer[data-main-rotation="180"] { transform: rotate(180deg) translate(-100%, -100%); }
.textLayer[data-main-rotation="270"] { transform: rotate(270deg) translateX(-100%); }
.textLayer ::selection { color: transparent; background: rgba(0, 112, 204, 0.28); }
.textLayer br::selection { background: transparent; }

/* Marks are measured in CSS pixels after PDF.js and run-width corrections.
   Their layer sits between the bitmap and native selection. */
.hl-layer { position:absolute; inset:0; z-index:1; pointer-events:none; mix-blend-mode:multiply; }
.hl-rect { position:absolute; pointer-events:none; border-radius:2px; background:rgba(255,224,58,.44); }
[data-tone-mode=dark] .hl-rect { background:rgba(255,221,40,.5); }
@keyframes hl-pulse { 30% { box-shadow:0 0 0 4px #ffcc3280, 0 0 14px #ffc400; } }
@media (prefers-reduced-motion:no-preference) { .hl-pulse { animation:hl-pulse .75s ease-out 2; } }
#hl-pill, .hl-menu button, .hl-mini button {
  border:1px solid var(--tone-border-strong); color:inherit; background:transparent;
  border-radius:9px; padding:5px 10px; font:500 13px/1.4 var(--tone-font-sans); cursor:pointer;
}
#hl-pill { white-space:nowrap; border-radius:100px; color:var(--tone-ink-muted); font-size:12px; }
#hl-pill.has-marks, #sel-bubble button.hl-add {
  color:#624300; border-color:#e6c052; background:#ffed98; border-radius:100px;
}
#sel-bubble button.hl-add { padding:4px 10px; font-weight:600; white-space:nowrap; }
#hl-pill:hover, #sel-bubble button.hl-add:hover { background:#ffdf5c; color:#523600; }
.hl-menu,.hl-mini,#sel-bubble.pr-selection {
  position:fixed; z-index:62; display:flex; align-items:center; gap:6px;
  padding:6px; color:var(--tone-ink); background:var(--tone-bg-surface);
  border:1px solid var(--tone-border-strong); border-radius:14px; box-shadow:0 6px 28px #0002;
}
.hl-menu { display:grid; grid-template-columns:1fr 1fr; width:min(344px,100vw - 16px); padding:10px; }
.hl-list { grid-column:1/-1; max-height:min(40dvh,350px); overflow:auto; overscroll-behavior:contain;
  padding:5px 0; color:var(--tone-ink-muted); text-align:center; }
.hl-list > div { display:flex; align-items:center; }
.hl-list button { border-color:transparent; }
.hl-list .hl-jump { flex:1; text-align:left; min-width:0; text-overflow:ellipsis; overflow:hidden;
  white-space:nowrap; color:var(--tone-ink); }
.hl-list .hl-remove { font-size:17px; }
.hl-menu button:hover, .hl-mini button:hover { background:color-mix(in srgb,currentColor 9%,transparent); }
.hl-menu button:disabled { cursor:default; opacity:.55; }
.hl-menu .hl-copy { background:#ffed98; color:#624300; }
.hl-menu .hl-copy:hover { background:#ffdf5c; }
#sel-bubble.pr-selection button { border:0; font-size:13px; }
@media (pointer:coarse), (max-width:720px) {
  #sel-bubble.pr-selection.pdf-selection {
    bottom:calc(14px + env(safe-area-inset-bottom)); left:50% !important; transform:translateX(-50%);
    top:auto !important; display:grid; grid-template-columns:1fr 1fr 1fr; width:min(360px,100vw - 24px);
    border-radius:26px;
  }
  #sel-bubble button.hl-add, .hl-menu button, .hl-mini button { min-height:38px; }
  #sel-bubble:has(.hl-add) { gap:5px; font-size:13px; }
  #sel-bubble:has(.hl-add) .sel-action { padding-inline:9px; gap:3px; }
}
@media (max-width:720px) {
  body header.topbar:has(#hl-pill) { padding:5px 6px; gap:3px; grid-template-columns:36px 1fr auto 36px; }
  body header.topbar:has(#hl-pill) :is(#mode-clean,#mode-redline) { font-size:12px; padding-inline:6px; }
  body header.topbar:has(#hl-pill) .tone-btn:has(#total-cnt) { font-size:12px; padding-inline:7px; }
  body header.topbar #hl-pill { padding:4px 7px; font-size:11.5px; }
  #build-result .tools { flex-wrap:nowrap; gap:3px; height:52px; }
  #build-result .tools #hl-pill { padding-inline:6px; font-size:11.5px; flex:auto; }
  #build-result .tools :is(button,a) { flex:none; padding:4px; min-width:32px; text-align:center; }
  #build-result .tools button[data-do] { flex:1; white-space:nowrap; }
  #build-result .tools :is([data-do=fit],[data-do=column]) span:first-child,
  #build-result .tools a[download] span { display:none; }
  #build-result .tools a[download] svg { display:block; }
  #build-result .pdf-actions { flex:0 auto; flex-wrap:nowrap; gap:3px; }
  #build-result .pdf-actions a { font-size:12px; justify-content:center; }
  #build-result #page { font-size:0; line-height:0; }
  #build-result #page::before { content:attr(data-position); white-space:pre; display:block;
    text-align:center; font:500 11px/1.3 var(--tone-font-sans); font-variant-numeric:tabular-nums; }
}
@media (min-width:721px) {
  #build-result .tools :is([data-do=fit],[data-do=column]) span:nth-child(2),
  #build-result .tools a[download] svg { display:none; }
}
@media (max-width:360px) {
  #build-result #page { display:none; }
  body header.topbar:has(#hl-pill) .tone-btn:has(#total-cnt) span:first-child { display:none; }
}

.page-error { position:absolute; z-index:4; top:20px; left:20px; color:#a11; background:#fff; }
"""


PDF_ANCHOR_CLIENT = r"""
// PDF.js uses UTF-16 offsets for DOM ranges. Keep a raw document coordinate
// for every normalized code unit, including each part of an expanded ligature.
const pdfAnchors = (() => {
  const replacements = {'\ufb00':'ff','\ufb01':'fi','\ufb02':'fl','\ufb03':'ffi','\ufb04':'ffl',
    '\u2018':"'",'\u2019':"'",'\u201c':'"','\u201d':'"'};
  function normalize(raw) {
    const offsets = [];
    let text = '';
    const plain = raw.replace(/[\u2010-\u2015\u2212]/g,'-');
    for (let i=0; i<plain.length; i++) {
      const c = plain[i];
      if (c==='\u00ad') continue;
      if (c==='-' && i && /[a-z]/i.test(plain[i-1])) {
        let next = i+1;
        while (next<plain.length && /\s/.test(plain[next])) next++;
        if (next>i+1 && next<plain.length && /[a-z]/i.test(plain[next])) {
          i=next-1;
          continue;
        }
      }
      const part = /\s/.test(c) ? ' ' : replacements[c] || c;
      if (part===' ' && (!text || text.endsWith(' '))) continue;
      text += part;
      for (let j=0; j<part.length; j++) offsets.push(i);
    }
    if (text.endsWith(' ')) { text=text.slice(0,-1); offsets.pop(); }
    return {text,offsets};
  }
  const norm = raw => normalize(raw).text;
  function index(contents) {
    // LaTeX commonly appends a centered folio to every page. A repeated
    // baseline and sequential numbers distinguish it from prose ending in a digit.
    const folios=contents.map(({items},i)=>{
      const item=items.at(-1);
      if (items.length>1 && item.str.trim()===String(i+1) && item.transform &&
          items.at(-2).hasEOL) return Math.round(item.transform[5]);
    });
    const repeated=new Set(folios.filter((y,i)=>y!=null && folios.indexOf(y)!==i));
    let raw = '';
    const pages = contents.map(({items},i)=>{
      if (i) raw+='\n';
      const start = raw.length;
      const runs = items.map((item,j)=>{
        const at = raw.length;
        if (j===items.length-1 && repeated.has(folios[i])) return {start:at,end:at};
        raw += item.str;
        const end = raw.length;
        if (item.hasEOL) raw+='\n';
        return {start:at,end};
      });
      return {page:i+1,start,end:raw.length,runs};
    });
    return {raw,pages,...normalize(raw)};
  }
  function locate(doc,start,end) {
    const first = doc.pages.findLast(p=>p.start<=start);
    const last = doc.pages.findLast(p=>p.start<end);
    return {start,end,page:first.page,
      prefix:Array.from(doc.raw.slice(Math.max(first.start,start-120),start)).slice(-60).join(''),
      suffix:Array.from(doc.raw.slice(end,Math.min(last.end,end+120))).slice(0,60).join('')};
  }
  function candidates(doc,h) {
    const quote = norm(h.quote), prefix = norm(h.prefix), suffix = norm(h.suffix);
    if (!quote) return [];
    const found = [];
    for (let i=doc.text.indexOf(quote); i>=0; i=doc.text.indexOf(quote,i+1)) {
      const end = i+quote.length;
      let left=i, right=end, a=0, b=0;
      if (doc.text[left-1]===' ') left--;
      if (doc.text[right]===' ') right++;
      while (a<prefix.length && doc.text[left-1-a]===prefix[prefix.length-1-a]) a++;
      while (b<suffix.length && doc.text[right+b]===suffix[b]) b++;
      // A short whole word must not become a substring of a different word.
      if (quote.length<12 && (
          (/^\w/.test(quote) && !/\w$/.test(h.prefix) && /\w$/.test(doc.text.slice(i-1,i))) ||
          (/\w$/.test(quote) && !/^\w/.test(h.suffix) && /^\w/.test(doc.text.slice(end,end+1))))) continue;
      const strong=Math.max(a,b)>=6;
      if (quote.length<12 && !strong && (a!==prefix.length || b!==suffix.length)) continue;
      const hit = locate(doc,doc.offsets[i],doc.offsets[end-1]+1);
      const distance = Math.abs(hit.page-h.page);
      const local = distance<=2 && a===prefix.length && b===suffix.length &&
        (a+b>0 || (!norm(hit.prefix) && !norm(hit.suffix)));
      if (quote.length<12 && !strong && !local) continue;
      found.push({id:h.id,quote,hit,context:strong || local,
        score:(a+b)*4 + Math.max(0,3-distance),distance});
    }
    return found.filter(c=>c.context || (quote.length>=12 && found.length===1));
  }
  function reconcile(doc,items,fingerprint) {
    const matches = new Map(), used = new Map();
    const choices = items.flatMap(h=>candidates(doc,h));
    choices.sort((a,b)=>b.score-a.score || a.distance-b.distance || a.hit.start-b.hit.start);
    for (const {id,quote,hit} of choices) {
      if (matches.has(id)) continue;
      if (!used.has(quote)) used.set(quote,new Set());
      if (used.get(quote).has(hit.start)) continue;
      used.get(quote).add(hit.start);
      matches.set(id,hit);
    }
    const active = [];
    for (const h of items) {
      const hit = matches.get(h.id);
      if (!hit) continue;
      const {page,prefix,suffix} = hit;
      active.push({...h,page,prefix,suffix,pdf_fingerprint:fingerprint});
    }
    return {matches,active};
  }
  return {norm,index,locate,reconcile};
})();
"""


PDF_HIGHLIGHT_CLIENT = PDF_ANCHOR_CLIENT + r"""
// One extraction per page, shared by the full-document scan and lazy text layers.
const pdfTextCache = new WeakMap();
function pageContent(page) {
  if (!pdfTextCache.has(page)) pdfTextCache.set(page,page.getTextContent());
  return pdfTextCache.get(page);
}

function pdfHighlights({root,api,notify,edit,enabled,section=()=>''}) {
  const menu = document.createElement('div'), mini = document.createElement('div');
  menu.className='hl-menu';
  mini.className='hl-mini';
  menu.hidden=mini.hidden=true;
  document.body.append(menu,mini);
  const list=document.createElement('div');
  list.className='hl-list';
  function button(parent,key,action) {
    const b=document.createElement('button');
    b.type='button';
    b.className='hl-'+key;
    UI.set(b,key==='edit'?'pdfEdit.edit':'hl.'+key);
    b.onclick=action;
    parent.append(b);
    return b;
  }
  const prev=button(menu,'prev',()=>step(-1));
  const next=button(menu,'next',()=>step(1));
  menu.append(list);
  const copy=button(menu,'copy',async ()=>{
    const text=ordered().map(h=>{
      const name=h.section ? ' ('+UI.t('hl.section',{name:h.section})+')' : '';
      const quote=h.quote.replace(/\s+/g,' ').replace(/"/g,'\\"');
      return '- '+UI.t('hl.page',{page:h.page})+name+': "'+quote+'"';
    }).join('\n');
    try { await navigator.clipboard.writeText(text); notify('hl.copied'); }
    catch { notify('hl.copyError'); }
  });
  const clear=button(menu,'clear',()=>{
    if (state.items.length && confirm(UI.t('hl.confirm',{count:state.items.length}))) {
      remove(state.items.map(h=>h.id));
    }
  });
  let state=null, writes=Promise.resolve(), selected, timer, down, jumping;
  function close() {
    clearTimeout(timer);
    menu.hidden=mini.hidden=true;
    state?.pill.setAttribute('aria-expanded','false');
  }
  function stop() {
    close();
    state=null;
    selected=jumping=null;
  }
  function position(el,box,above=false) {
    el.hidden=false;
    const x=box.right-el.offsetWidth;
    const y=above && box.top>el.offsetHeight+8 ? box.top-el.offsetHeight-6 : box.bottom+6;
    el.style.left=Math.max(8,Math.min(innerWidth-el.offsetWidth-8,x))+'px';
    el.style.top=Math.max(8,Math.min(innerHeight-el.offsetHeight-8,y))+'px';
  }
  function ordered() {
    return state.items.map(h=>({...h,page:state.matches.get(h.id)?.page ?? h.page}))
      .sort((a,b)=>a.page-b.page || (state.matches.get(a.id)?.start??Infinity)-(state.matches.get(b.id)?.start??Infinity));
  }
  function update() {
    const {pill,items,matches}=state;
    UI.set(pill,'hl.count',{count:items.length});
    pill.classList.toggle('has-marks',!!items.length);
    pill.disabled=false;
    const add=document.querySelector('#sel-bubble .hl-add');
    if (add) add.disabled=false;
    prev.disabled=next.disabled=!matches.size;
    copy.disabled=clear.disabled=!items.length;
    clear.hidden=!state.mutable;
    list.replaceChildren();
    if (!items.length) list.append(UI.text('hl.empty'));
    for (const h of ordered()) {
      const row=document.createElement('div'), link=document.createElement('button');
      link.className='hl-jump';
      link.textContent='P'+h.page+' · “'+h.quote+'”';
      link.title=h.quote;
      link.disabled=!matches.has(h.id);
      if (link.disabled) UI.attr(link,'title','hl.missing');
      link.onclick=()=>jump(h.id);
      row.append(link);
      if (state.mutable) {
        const x=button(row,'remove',()=>remove([h.id]));
        x.removeAttribute('data-i18n');
        x.textContent='×';
        UI.attr(x,'aria-label','hl.remove');
      }
      list.append(row);
    }
    for (const layer of root.querySelectorAll('.textLayer')) paint(layer);
  }
  function display(view,result) {
    view.items=result.highlights;
    view.etag=result.etag;
    const scan=pdfAnchors.reconcile(view.doc,view.items,view.fingerprint);
    view.matches=scan.matches;
    if (view===state) update();
    return scan.active;
  }
  async function read() {
    const r=await fetch(api);
    if (!r.ok) throw new Error();
    return r.json();
  }
  // Serialize local changes. Retry only the requested edits on the new ETag.
  // An automatic pass owns only unchanged records from its original GET.
  function save(view,change,automatic=false) {
    writes=writes.then(async ()=>{
      let items=view.items, etag=view.etag;
      for (let attempt=0; attempt<4; attempt++) {
        if (automatic && state!==view) return;
        const highlights=change(items);
        if (JSON.stringify(items)===JSON.stringify(highlights)) return display(view,{highlights,etag});
        const response=await fetch(api,{method:'POST',
          headers:{'Content-Type':'application/json','If-Match':etag},
          body:JSON.stringify({highlights,...(automatic?view.guard:{})})});
        if (response.status===412) {
          const fresh=await read();
          items=fresh.highlights;
          etag=fresh.etag;
          continue;
        }
        if (!response.ok) throw new Error();
        const result=await response.json();
        display(view,result);
        const removed=items.length-highlights.length;
        if (automatic && removed && view===state) notify('hl.cleared',{removed,count:highlights.length});
        return;
      }
      throw new Error();
    }).catch(()=>notify('hl.saveError'));
  }
  async function load(pages,fingerprint,guard,mutable) {
    stop();
    const pill=document.getElementById('hl-pill');
    const view=state={pill,fingerprint,guard,mutable,items:[],matches:new Map()};
    UI.set(pill,'hl.count',{count:0});
    pill.disabled=true;
    pill.classList.remove('has-marks');
    pill.onclick=()=>{
      const show=menu.hidden;
      close();
      if (show) {
        position(menu,pill.getBoundingClientRect());
        pill.setAttribute('aria-expanded','true');
      }
    };
    try {
      const [contents,result]=await Promise.all([Promise.all(pages.map(pageContent)),writes.then(read)]);
      if (state!==view) return;
      if (!contents.length || contents.some(c=>!Array.isArray(c?.items) ||
          c.items.some(item=>typeof item.str!=='string'))) throw new Error();
      view.doc=pdfAnchors.index(contents);
      const active=display(view,result);
      if (!guard || !view.doc.text) return;
      const original=new Map(view.items.filter(h=>h.pdf_fingerprint!==fingerprint)
        .map(h=>[h.id,JSON.stringify(h)]));
      if (!original.size) return;
      const changes=new Map(active.map(h=>[h.id,h]));
      save(view,items=>items.flatMap(h=>original.get(h.id)===JSON.stringify(h) ?
        changes.get(h.id) || [] : h),true);
    } catch {
      if (view===state) notify('hl.loadError');
    }
  }
  function remove(ids) {
    mini.hidden=true;
    const targets=new Set(ids);
    if (state?.mutable) save(state,items=>items.filter(h=>!targets.has(h.id)));
  }

  function add(layer,range) {
    if (!state?.doc || !state.mutable || !layer.isConnected) return notify('hl.loadError');
    const {doc,fingerprint}=state;
    const page=doc.pages[Number(layer.dataset.page)-1];
    let start,end;
    layer.pdfRuns.forEach((span,i)=>{
      const node=span.firstChild;
      if (!node || page.runs[i].start===page.runs[i].end || !range.intersectsNode(node)) return;
      const a=page.runs[i].start+(node===range.startContainer ? range.startOffset : 0);
      const b=page.runs[i].start+(node===range.endContainer ? range.endOffset : node.length);
      if (a<b) { start??=a; end=b; }
    });
    if (start==null) return;
    const raw=doc.raw.slice(start,end), quote=raw.trim();
    start+=raw.length-raw.trimStart().length;
    if (!quote) return;
    end=start+quote.length;
    const {prefix,suffix}=pdfAnchors.locate(doc,start,end);
    const h={id:'hl_'+crypto.randomUUID(),page:page.page,quote,prefix,suffix,
      pdf_fingerprint:fingerprint,created_at:new Date().toISOString(),
      section:Array.from(section(page.page)).slice(0,512).join('')};
    getSelection()?.removeAllRanges();
    if ([...state.matches.values()].some(m=>m.start===start && m.end===end)) return;
    const hit=pdfAnchors.reconcile(doc,[...state.items,h],fingerprint).matches.get(h.id);
    if (!hit || hit.start!==start) return notify('hl.selectionError');
    save(state,items=>[...items,h]);
  }
  function bindSelection(bubble,layer,range,dismiss) {
    const b=bubble.querySelector('.hl-add');
    b.hidden=!state?.mutable;
    b.disabled=!state?.doc;
    const snapshot=range.cloneRange();
    b.onclick=()=>{
      add(layer,snapshot);
      dismiss();
    };
  }
  function paint(layer) {
    if (!state?.doc || !layer.pdfRuns || !layer.isConnected) return;
    const stage=layer.parentElement;
    stage.querySelector('.hl-layer')?.remove();
    const page=state.doc.pages[Number(layer.dataset.page)-1];
    const marks=document.createElement('div');
    marks.className='hl-layer';
    const box=stage.getBoundingClientRect(), range=new Range();
    for (const [id,hit] of state.matches) {
      if (page.start>=hit.end || page.end<=hit.start) continue;
      page.runs.forEach(({start,end},i)=>{
        if (start>=hit.end || end<=hit.start || start===end) return;
        const node=layer.pdfRuns[i]?.firstChild;
        if (!node || !node.data.trim()) return;
        range.setStart(node,Math.max(0,hit.start-start));
        range.setEnd(node,Math.min(node.length,hit.end-start));
        for (const r of range.getClientRects()) {
          if (!r.width || !r.height) continue;
          const mark=document.createElement('div');
          mark.className='hl-rect';
          mark.dataset.hid=id;
          Object.assign(mark.style,{left:r.left-box.left+'px',top:r.top-box.top+'px',
            width:r.width+'px',height:r.height+'px'});
          marks.append(mark);
        }
      });
    }
    if (marks.childElementCount) stage.append(marks);
    if (jumping && state.matches.get(jumping)?.page===page.page) reveal(stage,jumping);
  }
  function step(delta) {
    const items=ordered().filter(h=>state.matches.has(h.id));
    const at=items.findIndex(h=>h.id===selected);
    jump(items[(at<0 ? (delta>0?0:items.length-1) : (at+delta+items.length)%items.length)].id);
  }
  function reveal(stage,id) {
    const marks=stage.querySelectorAll('[data-hid="'+id+'"]');
    if (!marks.length) return;
    jumping=null;
    marks[0].scrollIntoView({block:'center',inline:'center',behavior:'smooth'});
    for (const mark of marks) {
      mark.classList.remove('hl-pulse');
      requestAnimationFrame(()=>mark.classList.add('hl-pulse'));
    }
  }
  function jump(id) {
    const page=state.matches.get(id).page;
    const stage=root.querySelector('.pdf-page-stage[data-page="'+page+'"],.sheet[data-index="'+(page-1)+'"]');
    close();
    if (!stage) return;
    selected=jumping=id;
    reveal(stage,id);
    if (jumping) stage.scrollIntoView({block:'center',behavior:'instant'});
  }
  document.addEventListener('pointerdown',e=>{
    if (!e.target.closest('.hl-menu,.hl-mini,#hl-pill')) close();
    down=e.button===0 && root.contains(e.target) ? {x:e.clientX,y:e.clientY} : null;
  });
  document.addEventListener('pointermove',e=>{
    if (down && Math.hypot(e.clientX-down.x,e.clientY-down.y)>5) down=null;
  });
  document.addEventListener('keydown',e=>{ if (e.key==='Escape') close(); });
  document.addEventListener('scroll',e=>{
    if (menu.contains(e.target)) return;
    clearTimeout(timer);
    mini.hidden=true;
    if (state && !menu.hidden) position(menu,state.pill.getBoundingClientRect());
  },true);
  window.addEventListener('resize',close);
  root.addEventListener('dblclick',close);
  root.addEventListener('click',e=>{
    const stage=e.target.closest('.pdf-page-stage,.sheet');
    if (!stage || !down || !state?.mutable || e.detail>1 || e.shiftKey || !enabled() ||
        !getSelection().isCollapsed || e.target.closest('.pdf-annot-badge')) return;
    const mark=[...stage.querySelectorAll('.hl-rect')].findLast(m=>{
      const r=m.getBoundingClientRect();
      return e.clientX>=r.left && e.clientX<=r.right && e.clientY>=r.top && e.clientY<=r.bottom;
    });
    if (!mark) return;
    const span=e.target.closest('.textLayer span');
    const point=span && pdfPoint(span,e.clientX,e.clientY);
    timer=setTimeout(()=>{
      if (!mark.isConnected || !getSelection().isCollapsed) return;
      mini.replaceChildren();
      button(mini,'remove',()=>remove([mark.dataset.hid]));
      const open=edit();
      if (point && open) button(mini,'edit',()=>{close(); open(point);});
      position(mini,mark.getBoundingClientRect(),true);
    },240);
  });
  return {load,stop,paint,bindSelection};
}
"""


PDF_LAYER_CLIENT = PDF_HIGHLIGHT_CLIENT + r"""
// Measure logical PDF points from the top left. Canvas pixels include DPR.
function pdfPoint(span, clientX, clientY, selection) {
  const layer = span?.closest('.textLayer');
  if (!layer || !span.textContent.trim()) return;
  const rect = layer.getBoundingClientRect(), scale = Number(layer.dataset.scale);
  const spans = [...layer.querySelectorAll('span:not(.markedContent)')];
  const at = spans.indexOf(span);
  if (at < 0) return;
  const half = rect.left + rect.width/2;
  function nearby(step) {
    let result = '';
    for (let i=at+step; spans[i] && result.length<100; i+=step) {
      const box = spans[i].getBoundingClientRect();
      if (box.width < rect.width*.46 && (box.left+box.width/2 < half) !== (clientX < half)) continue;
      const run = spans[i].textContent;
      result = step<0 ? run+' '+result : result+' '+run;
    }
    return step<0 ? result.slice(-100) : result.slice(0,100);
  }
  const quote = span.textContent.trim();
  const word = selection?.word || '';
  return {layer,hit:selection, page:Number(layer.dataset.page), x:(clientX-rect.left)/scale,
    y:(clientY-rect.top)/scale, quote, context:nearby(-1)+quote+nearby(1), word};
}

function pdfSelectionPoint(range) {
  const node = range.startContainer;
  const el = node.nodeType===1 ? node : node.parentElement;
  const span = el.closest('.textLayer span') || el.querySelector('.textLayer span');
  const box = [...range.getClientRects()].find(r=>r.width && r.height);
  if (!span || !box) return;
  const selection = editHit(span);
  const point = pdfPoint(span,box.left+box.width/2,box.top+box.height/2,selection);
  if (point && selection?.word && selection.word.length<180) {
    // A longer selection can disambiguate an isolated short number or word.
    if (selection.word.length>point.quote.length) point.quote = selection.word;
  }
  return point;
}

function bindPdfEditing(root, options) {
  let locating = false;
  async function open(point) {
    if (!point || locating || !options.enabled() || document.querySelector('.pdf-editor')) return;
    locating = true;
    const {layer, hit, ...coords} = point;
    const config = options.context(coords.page);
    options.dismiss();
    getSelection()?.removeAllRanges();
    try {
      const response = await fetch(options.api+'/locate', {
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({...coords,...config,lang:UI.lang})
      });
      const src = await response.json();
      if (!layer.isConnected) return;
      if (!src.ok) return options.notify(src.reason ? 'pdfEdit.'+src.reason : 'pdfEdit.error');
      if (options.proposal && src.rev!==config.expected_rev) return options.notify('pr.stalePreview');
      pdfEditor(src, hit, config, options, options.capture());
    } catch { options.notify('pdfEdit.error'); }
    finally { locating = false; }
  }
  root.addEventListener('dblclick',e=>{
    const span = e.target.closest('.textLayer span');
    if (!span || e.shiftKey || e.button!==0 || !options.enabled()) return;
    e.preventDefault();
    open(pdfPoint(span,e.clientX,e.clientY,editHit(span)));
  });
  return open;
}

function pdfEditor(src, hit, config, options, position) {
  const panel = document.createElement('dialog');
  panel.className = 'edit-panel pdf-editor';
  panel.setAttribute('aria-labelledby','edit-title');
  panel.append(document.getElementById('edit-template').content.cloneNode(true));
  const get = selector=>panel.querySelector(selector);
  const input = get('textarea'), cancel = get('#edit-cancel'), save = get('#edit-build');
  const error = get('.edit-error'), compare = get('details');
  const proposal = options.proposal;
  const newline = src.content.match(/\r\n?|\n/)?.[0] || '\n';
  const label = 'pdfEdit.'+(proposal ? config.mode : 'clean');
  let busy = false, pending = null;
  UI.set(get('#edit-title'),'edit.tex');
  get('.edit-file').textContent = src.file+' · L'+src.start_line+'–L'+src.end_line;
  const pill = document.createElement('span');
  pill.className = 'edit-method';
  UI.set(pill,'pdfEdit.'+src.method);
  get('.edit-head').append(pill);
  UI.set(get('.edit-hint'),proposal ? 'pr.onlyPR' : src.latest ? 'edit.syncHint' : 'edit.liveHint',
    {latest:src.latest});
  const full = document.createElement('details');
  full.className = 'full-source';
  full.innerHTML = '<summary></summary><pre></pre>';
  UI.set(full.firstChild,'pdfEdit.file');
  full.lastChild.textContent = src.content;
  get('.edit-body').after(full);
  const note = document.createElement('input');
  if (proposal) {
    note.className = 'edit-note';
    note.maxLength = 240;
    UI.attr(note,'placeholder','pr.noteOptional');
    UI.attr(note,'aria-label','pr.note');
    get('.edit-foot').before(note);
  }
  get('#edit-save').remove();
  UI.set(cancel,'edit.cancel');
  save.hidden = false;
  save.classList.add('primary');
  UI.set(save,label);
  input.value = src.raw_text;
  const initial = input.value;
  document.body.append(panel);
  panel.showModal();
  const observer = sizeEditor(panel,input,()=>{});
  const at = editOffset(initial,hit);
  input.focus({preventScroll:true});
  input.setSelectionRange(at,at);
  initTexEditor(panel,input,src,src.file,at);
  function warn(key, args, title, text) {
    UI.set(error,key,args);
    error.hidden = false;
    if (title) {
      UI.set(compare.firstElementChild,title,args);
      compare.lastElementChild.textContent = text || '';
      compare.hidden = false;
      compare.open = true;
    }
    panel.scrollTop = panel.scrollHeight;
  }
  function leaving(e) {
    if (busy || input.value!==initial || note.value) { e.preventDefault(); e.returnValue=''; }
  }
  window.addEventListener('beforeunload',leaving);
  function close() {
    window.removeEventListener('beforeunload',leaving);
    observer.disconnect();
    panel.close();
    panel.remove();
    if (pending) options.refresh(pending,src.file,position);
  }
  function lock(flag) {
    busy = save.disabled = input.readOnly = note.readOnly = cancel.disabled = flag;
    lockVisual(panel,flag);
    UI.set(save,flag ? 'pr.savingBuild' : label);
  }
  async function submit() {
    if (busy) return;
    lock(true);
    error.hidden = compare.hidden = true;
    const content = input.value.replace(/\n/g,newline);
    const data = {mode:'block',file:src.file,content,expected_etag:src.etag};
    if (proposal) Object.assign(data,{expected_rev:src.rev,expected_live_sha256:src.live_sha256,
      start:src.start,end:src.end,note:note.value,rebuild_preview:config.mode,
      selected_files:options.selection(src.file)});
    else Object.assign(data,{section:src.section,raw_start:src.start,raw_end:src.end,
      pdf_version:config.mode==='redline' ? config.target : config.ver,
      expected_block_text:src.expected_block_text,rebuild:true});
    try {
      const {status,result} = await options.submit(data);
      if ([409,412].includes(status)) {
        if (!proposal) return warn('edit.conflict',{},'edit.disk',result.content);
        warn('pr.stale');
        try {
          const latest = await options.read(src.file);
          warn('pr.stale',{number:latest.rev},'pr.current',latest.content);
        } catch { /* Preserve the draft even if the candidate disappeared. */ }
        return;
      }
      if (!result.ok) return warn('edit.saveFailure',{detail:result.error || ''});
      const build = proposal ? result.preview : result.build;
      const chars = Array.from(src.content);
      chars.splice(src.start,src.end-src.start,content);
      src.content = full.lastChild.textContent = chars.join('');
      src.end = src.start+Array.from(content).length;
      src.expected_block_text = content;
      if (proposal) {
        pending = result;
        src.rev = result.pr.current_rev;
        src.etag = result.pr.files[src.file]?.pr_sha256 ?? src.live_sha256;
      } else src.etag = result.etag;
      if (!build?.ok) return warn(proposal ? 'pdfEdit.failed' : 'edit.buildFailure',
        {number:src.rev},'edit.log',build?.log || build?.error);
      if (!proposal) {
        const failure = await options.reload(position);
        if (failure) return warn('pdfEdit.reload',{},'edit.log',failure);
        options.notify('pdfEdit.success');
      }
      close();
    } catch(err) { warn('edit.saveFailure',{detail:err.message}); }
    finally { if (panel.isConnected) lock(false); }
  }
  save.onclick = submit;
  cancel.onclick = close;
  panel.oncancel = e=>{ e.preventDefault(); if (!busy) close(); };
  panel.onkeydown = e=>{
    e.stopPropagation();
    if (!e.isComposing && (e.metaKey||e.ctrlKey) && e.key==='Enter') {
      e.preventDefault();
      submit();
    }
  };
}

function alignTextRuns(spans, items, viewport) {
  // PDF.js measures fonts on a DPR-scaled canvas. Browser fallback fonts and
  // CSS hinting may still differ. Batch reads, then correct horizontal runs
  // about the same top-left origin, preserving PDF.js's existing transforms.
  const fixes = [];
  const swapped = viewport.rotation % 180 !== 0;
  for (let i = 0; i < spans.length; i++) {
    const item = items[i];
    if (!item.str?.trim() || !item.width || item.transform[1] || item.transform[2]) continue;
    const rect = spans[i].getBoundingClientRect();
    const measured = swapped ? rect.height : rect.width;
    const expected = item.width * viewport.scale;
    if (measured && Math.abs(measured - expected) > 0.2) {
      fixes.push([spans[i], expected / measured]);
    }
  }
  for (const [span, ratio] of fixes) span.style.transform += ` scaleX(${ratio})`;
}

async function renderPdfText(pdfjsLib, job, page, viewport, layer) {
  const content = await pageContent(page);
  // A PR sheet can be reused at a new zoom while extraction is in flight.
  if (!layer.isConnected) return;
  // The surrounding UI language must not change PDF.js's font metrics.
  layer.lang = content.lang || 'en';
  layer.dataset.page = page.pageNumber;
  layer.dataset.scale = viewport.scale;
  pdfjsLib.setLayerDimensions(layer, viewport);
  const text = new pdfjsLib.TextLayer({ textContentSource: content, container: layer, viewport });
  job.text = text;
  try {
    await text.render();
    if (layer.isConnected) {
      alignTextRuns(text.textDivs, content.items, viewport);
      layer.pdfRuns=text.textDivs;
      highlights.paint(layer);
    }
  } finally {
    if (job.text === text) job.text = null;
  }
}

function cancelPdfText(job) {
  const text = job.text;
  job.text = null;
  // PDF.js 4.10 queues a read of the single content chunk in render().
  // Let that read run before cancel() nulls its reader. Capture only the
  // old layer because a zoom can already have reused this sheet.
  if (text) queueMicrotask(() => text.cancel());
}
"""


def render_pdf_html(query=None, accept_language="") -> str:
    cfg = load_config(WORKSPACE)
    doc_title = cfg.get("title", "Paper Review Studio")
    tabs = tab_labels(cfg)
    venue = cfg.get("venue") or ""
    limit = cfg.get("page_limit")
    hint = ""
    if limit:
        args = html.escape(json.dumps(dict(venue=venue, limit=limit)))
        hint = f'<span data-i18n="pdf.limit" data-i18n-args="{args}"></span>'
    fields = {
        "SYNC": THEME_SYNC + SNAPSHOT_CLIENT + BADGE_CLIENT,
        "SWITCH": studio_switch("/pdf", tabs),
        "TAB": tabs["pdf"],
        "SWITCHSTYLE": SWITCH_STYLE,
        "MOBILESTYLE": MOBILE_STYLE,
        "MOBILECLIENT": MOBILE_CLIENT,
        "POSITIONCLIENT": POSITION_CLIENT,
        "LAYERSTYLE": EDIT_PANEL_STYLE + PDF_LAYER_STYLE,
        "EDITOR": EDIT_TEMPLATE,
        "LAYERCLIENT": EDIT_SURFACES + PDF_LAYER_CLIENT,
        "TITLE": html.escape(doc_title),
        "VENUE": html.escape(" · ".join(filter(None, [venue, "LaTeX PDF" if has_source() else "PDF"]))),
        "HINT": hint,
        "LANG": ui_i18n.BUTTON,
        "EMBLEM": TONE_EMBLEM,
        "LIVEBUILD": json.dumps(can_rebuild()),
        "HASSOURCE": json.dumps(has_source()),
    }
    page = re.sub(r"@@([A-Z]+)@@", lambda match: fields[match[1]], PDF_HTML)
    return ui_i18n.render(page, cfg, query, accept_language)


# Only @@NAME@@ tokens are interpolated. Keep JS regexes, escapes and literals verbatim.
PDF_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN" data-tone-mode="light" data-tone-accent="obsidian">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>@@TITLE@@ · @@TAB@@</title>
<link rel="stylesheet" href="/assets/katex/katex.min.css">
<script src="/assets/katex/katex.min.js"></script>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">

<script>
history.scrollRestoration = 'manual';
(function() {
  try {
    var m = localStorage.getItem('tone_review_mode') || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    var a = localStorage.getItem('tone_review_accent') || 'obsidian';
    document.documentElement.setAttribute('data-tone-mode', m);
    if (m === 'dark') document.documentElement.classList.add('dark');
    document.documentElement.setAttribute('data-tone-accent', a);
  } catch (e) {}
})();
</script>
<style>
:root {
  color-scheme: light;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  --tone-bg: #f7f7f5;
  --tone-bg-sidebar: #f2f2ef;
  --tone-bg-stage: #e9e9e4;
  --tone-bg-surface: #ffffff;
  --tone-bg-card: #ffffff;
  --tone-bg-input: #ffffff;
  --tone-bg-hover: rgba(26, 26, 23, 0.048);
  --tone-bg-selected: rgba(26, 26, 23, 0.075);
  --tone-scrim: rgba(17, 17, 16, 0.28);
  --tone-rail: rgba(26, 26, 23, 0.07);

  --tone-ink: #1a1a17;
  --tone-ink-secondary: #383733;
  --tone-ink-muted: #504f4a;
  --tone-ink-faint: #6c6b65;

  --tone-primary: #1a1a17;
  --tone-primary-hover: #2e2e2a;
  --tone-ink-on-primary: #fdfdfc;

  --tone-accent: #1a1a17;
  --tone-accent-soft: #eeeeea;
  --tone-accent-border: #d4d3cd;

  --tone-border: #e5e5df;
  --tone-border-strong: #d2d1cb;
  --tone-danger: #ce2d32;
  --tone-danger-soft: #fbecee;
  --tone-success: #0f6e53;
  --tone-success-soft: #eaf6ef;
  --tone-warn: #b4690e;
  --tone-warn-soft: #fdf4e7;

  --hl-bg: rgba(255, 206, 56, 0.36);
  --hl-bg-hover: rgba(255, 184, 0, 0.56);
  --hl-border: rgba(214, 145, 0, 0.85);
  --box-bg: rgba(43, 92, 143, 0.12);
  --box-border: rgba(43, 92, 143, 0.88);
  --resolved-bg: rgba(15, 110, 83, 0.14);
  --resolved-border: rgba(15, 110, 83, 0.55);

  --tone-font-sans: "InterVariable", "Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", sans-serif;
  --tone-font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --tone-radius-sm: 6px;
  --tone-radius-md: 10px;
  --tone-radius-lg: 14px;
  --tone-shadow-card: 0 1px 2px rgba(26, 26, 23, 0.05), 0 4px 12px -2px rgba(26, 26, 23, 0.04);
  --tone-shadow-page: 0 2px 10px rgba(26, 26, 23, 0.09), 0 12px 32px -8px rgba(26, 26, 23, 0.12);
  --tone-shadow-popover: 0 12px 30px -6px rgba(26, 26, 23, 0.16), 0 2px 8px -1px rgba(26, 26, 23, 0.06);
  --tone-glass-bar-bg: rgba(247, 247, 245, 0.88);
}

html[data-tone-mode="dark"] {
  color-scheme: dark;
  --tone-bg: #141413;
  --tone-bg-sidebar: #1a1a18;
  --tone-bg-stage: #10100f;
  --tone-bg-surface: #1f1f1d;
  --tone-bg-card: #222220;
  --tone-bg-input: #191917;
  --tone-bg-hover: rgba(255, 255, 255, 0.06);
  --tone-bg-selected: rgba(255, 255, 255, 0.10);
  --tone-scrim: rgba(0, 0, 0, 0.55);
  --tone-rail: rgba(255, 255, 255, 0.08);

  --tone-ink: #f1f0ec;
  --tone-ink-secondary: #d4d3ce;
  --tone-ink-muted: #a6a59e;
  --tone-ink-faint: #84837c;

  --tone-primary: #f1f0ec;
  --tone-primary-hover: #ffffff;
  --tone-ink-on-primary: #141413;

  --tone-accent: #f1f0ec;
  --tone-accent-soft: #2a2a27;
  --tone-accent-border: #3c3c38;

  --tone-border: #2c2c29;
  --tone-border-strong: #3d3d39;
  --tone-danger: #f0656a;
  --tone-danger-soft: rgba(206, 45, 50, 0.18);
  --tone-success: #38b88d;
  --tone-success-soft: rgba(15, 110, 83, 0.22);
  --tone-warn: #e5a343;
  --tone-warn-soft: rgba(180, 105, 14, 0.22);

  --tone-glass-bar-bg: rgba(20, 20, 19, 0.88);
  --tone-shadow-page: 0 4px 20px rgba(0, 0, 0, 0.45), 0 14px 36px -8px rgba(0, 0, 0, 0.5);
}

html[data-tone-accent="terracotta"] { --tone-accent: #cc3a1d; --tone-primary: #cc3a1d; --tone-primary-hover: #b23016; --tone-ink-on-primary: #fff; }
html[data-tone-accent="cobalt"] { --tone-accent: #0070cc; --tone-primary: #0070cc; --tone-primary-hover: #005da9; --tone-ink-on-primary: #fff; }
html[data-tone-accent="forest"] { --tone-accent: #1a7e64; --tone-primary: #1a7e64; --tone-primary-hover: #146852; --tone-ink-on-primary: #fff; }

* { box-sizing: border-box; }
html, body {
  margin: 0; padding: 0; height: 100%;
  background: var(--tone-bg); color: var(--tone-ink);
  font-family: var(--tone-font-sans); font-size: 14px; line-height: 1.5;
}
.tone-tabular { font-variant-numeric: tabular-nums; }

/* Layout shell */
.shell { display: flex; height: 100dvh; overflow: hidden; }
aside.sidebar {
  position: sticky; top: 0; height: 100dvh; width: 256px; flex-shrink: 0;
  background: var(--tone-bg-sidebar); border-right: 1px solid var(--tone-border);
  display: flex; flex-direction: column; z-index: 20;
}
.sb-brand {
  padding: 14px 14px 10px; display: flex; align-items: center; gap: 10px;
  border-bottom: 1px solid var(--tone-border);
}
.sb-brand-title { font-weight: 650; font-size: 14px; letter-spacing: -0.01em; }
.sb-brand-ver { font-size: 11.5px; color: var(--tone-ink-faint); }

@@SWITCHSTYLE@@
.sb-meta-row > :first-child { flex-shrink:0; }
.sb-meta-val { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; text-align:right; }
.sb-hint { color: var(--tone-ink-faint); font-size:11.5px; padding-top:4px; border-top:1px solid var(--tone-border); }
.tone-seg {
  display: inline-flex; align-items: center; padding: 2.5px; gap: 2px;
  background: var(--tone-rail); border-radius: 8px;
}
.tone-seg-item {
  display: inline-flex; align-items: center; justify-content: center; gap: 4px;
  padding: 4px 10px; border-radius: 6px; border: none; background: transparent;
  color: var(--tone-ink-muted); font-size: 12.5px; font-weight: 500;
  cursor: pointer; text-decoration: none; transition: background 140ms, color 140ms;
  font-family: inherit; white-space: nowrap;
}
.tone-seg-item:hover { color: var(--tone-ink); }
.tone-seg-item[data-active="true"] {
  background: var(--tone-bg-surface); color: var(--tone-ink); font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}

.sb-meta {
  margin: 6px 10px 8px; padding: 9px 10px; border-radius: var(--tone-radius-md);
  background: var(--tone-bg-surface); border: 1px solid var(--tone-border);
  font-size: 12px; color: var(--tone-ink-muted); display: flex; flex-direction: column; gap: 4px;
}
.sb-meta-row { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
.sb-meta-val { color: var(--tone-ink); font-weight: 600; }
.sb-pill {
  display: inline-flex; align-items: center; padding: 1px 6px; border-radius: 99px;
  font-size: 11px; font-weight: 600; background: var(--tone-success-soft); color: var(--tone-success);
}
.sb-pill.warn { background: var(--tone-warn-soft); color: var(--tone-warn); }

.sb-section-lbl {
  padding: 8px 14px 4px; font-size: 11px; font-weight: 650; text-transform: uppercase;
  letter-spacing: 0.04em; color: var(--tone-ink-faint); display: flex; justify-content: space-between;
}
.sb-nav {
  flex: 1; overflow-y: auto; padding: 2px 10px 14px;
}
.page-grid {
  display: grid; grid-template-columns: repeat(4, 1fr); gap: 5px; margin-bottom: 12px;
}
.page-chip {
  display: flex; align-items: center; justify-content: center; gap: 3px;
  padding: 5px 4px; border-radius: 7px; border: 1px solid var(--tone-border);
  background: var(--tone-bg-surface); color: var(--tone-ink-secondary);
  font-size: 12px; font-weight: 500; cursor: pointer; position: relative;
  font-family: inherit; transition: border-color 140ms, background 140ms;
}
.page-chip:hover { border-color: var(--tone-border-strong); background: var(--tone-bg-hover); }
.page-chip.active {
  border-color: var(--tone-accent); background: var(--tone-accent-soft); color: var(--tone-ink); font-weight: 650;
}
.page-chip-dot {
  position: absolute; top: -4px; right: -4px; min-width: 15px; height: 15px; padding: 0 4px;
  border-radius: 99px; background: var(--tone-primary); color: var(--tone-ink-on-primary);
  font-size: 10px; font-weight: 650; display: inline-flex; align-items: center; justify-content: center;
}

.outline-item {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 5px 8px; border-radius: 6px; font-size: 12.5px; color: var(--tone-ink-secondary);
  cursor: pointer; text-decoration: none; margin-bottom: 2px;
}
.outline-item { width:100%; border:none; background:none; font-family:inherit; text-align:left; }
.outline-item:hover { background: var(--tone-bg-hover); color: var(--tone-ink); }
.outline-item.sub { padding-left: 18px; font-size: 12px; color: var(--tone-ink-muted); }
.outline-pg { font-size: 11px; color: var(--tone-ink-faint); flex-shrink: 0; }

.sb-footer {
  padding: 10px 12px; border-top: 1px solid var(--tone-border);
  display: flex; align-items: center; justify-content: space-between;
}
.accent-dots { display: flex; gap: 7px; align-items: center; }
.accent-dot {
  width: 20px; height: 20px; border-radius: 50%; border: 1.5px solid transparent;
  padding: 2px; background: transparent; cursor: pointer; display: flex; align-items: center; justify-content: center;
}
.accent-dot span { width: 12px; height: 12px; border-radius: 50%; display: block; }
.accent-dot[data-active="true"] { border-color: var(--tone-ink); }

/* Main column */
.main-col { flex: 1; min-width: 0; display: flex; flex-direction: column; background: var(--tone-bg-stage); }
.topbar {
  position: sticky; top: 0; z-index: 30;
  min-height: 52px; padding: 8px 18px; overflow-x: auto; flex: none;
  background: var(--tone-glass-bar-bg); backdrop-filter: blur(16px) saturate(140%);
  border-bottom: 1px solid var(--tone-border);
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: nowrap;
}
.tb-group { display: flex; align-items: center; gap: 8px; flex-shrink: 0; }
.tb-divider { width: 1px; height: 18px; background: var(--tone-border-strong); margin: 0 2px; }

.tone-btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  height: 31px; padding: 0 11px; border-radius: 8px; font-size: 12.5px; font-weight: 550;
  border: 1px solid var(--tone-border-strong); background: var(--tone-bg-surface);
  color: var(--tone-ink); cursor: pointer; font-family: inherit; text-decoration: none;
  transition: background 120ms, border-color 120ms, transform 90ms;
}
.tone-btn:hover { background: var(--tone-bg-hover); }
.tone-btn:active { transform: scale(0.98); }
.tone-btn[data-variant="primary"] {
  background: var(--tone-primary); color: var(--tone-ink-on-primary); border-color: transparent;
}
.tone-btn[data-variant="primary"]:hover { background: var(--tone-primary-hover); }
.tone-btn[data-variant="ghost"] {
  border-color: transparent; background: transparent;
}
.tone-btn[data-variant="ghost"]:hover { background: var(--tone-bg-hover); }
.tone-btn[data-size="icon"] { width: 31px; padding: 0; }
.tone-btn:disabled { opacity: 0.55; cursor: not-allowed; }

.zoom-select {
  height: 31px; padding: 0 8px; border-radius: 8px; border: 1px solid var(--tone-border-strong);
  background: var(--tone-bg-surface); color: var(--tone-ink); font-size: 12.5px; font-family: inherit;
}

[hidden] { display:none !important; }
.topbar { padding-inline:14px; gap:8px; }
.topbar .tone-seg, .topbar .tone-seg-item { border-radius:99px; }
.topbar .tone-seg-item { height:28px; padding-inline:9px; }
.topbar .tb-group { gap:6px; }
.topbar .tone-btn { white-space:nowrap; }
#pdf-ver { width:120px; }
#redline-controls select { width:92px; }
#pdf-status {
  max-width:calc(100vw - 16px); overflow-wrap:anywhere;
  position:absolute; top:78px; left:50%; transform:translateX(-50%); z-index:24;
  color:var(--tone-ink); background:var(--tone-bg-surface); box-shadow:var(--tone-shadow-popover);
  border:1px solid var(--tone-border); border-radius:99px; padding:10px 18px;
  font-size:13px; pointer-events:none;
}
#pdf-status::before { display:inline-block; content:""; width:10px; height:10px; margin-right:9px;
  border-radius:50%; border:2px solid var(--tone-border-strong); border-top-color:var(--tone-accent);
  animation:spin .9s linear infinite; }
@keyframes spin { to { transform:rotate(360deg); } }
.main-col { position:relative; }
.pdf-context { display:block; margin-bottom:6px; font-size:11.5px; color:var(--tone-ink-muted); }
.pdf-context button { font:inherit; color:var(--tone-ink); border:0; background:none;
  cursor:pointer; text-decoration:underline; }
.empty-pdf pre { white-space:pre-wrap; overflow-wrap:anywhere; font-size:12px; text-align:left; }
@media (max-width:1460px) {
  .topbar { padding-inline:10px; gap:5px; }
  .topbar .tb-group { gap:4px; }
  .topbar .tone-btn:not([data-size]), .topbar .tone-seg-item { padding-inline:7px; }
  .topbar .zoom-select { padding-inline:5px; }
  .topbar #zoom-select { width:118px; }
  #pdf-ver { width:108px; }
  #redline-controls select { width:78px; }
}

@media (min-width:721px) and (max-width:1400px) {
  .topbar { flex-wrap:wrap; overflow:visible; }
  .topbar > .tb-group { margin-left:auto; }
  .topbar > .tb-group:first-of-type { margin-left:0; }
}

/* The paper and rail share a scrollport so large zoom levels never cover the rail. */
.stage-scroll {
  flex: 1; min-width: 0; width: 100%; overflow: auto; overflow-anchor: none; scrollbar-gutter: stable;
}
#scrollport.pan-ready, #scrollport.pan-ready * { cursor: grab; }
#scrollport.panning, #scrollport.panning * {
  cursor: grabbing; user-select: none; -webkit-user-select: none;
}
@media (max-width: 720px) {
  html, body { height: auto; }
  .shell { height: auto; min-height: 100dvh; overflow: visible; }
  .main-col { overflow: visible; }
  /* With horizontal overflow, visible computes to auto on the other axis.
     Size to all pages so vertical swipes reach the window. */
  .stage-scroll {
    flex: none; overflow-x: auto; overflow-y: visible; scrollbar-gutter: auto;
    -webkit-overflow-scrolling: touch;
  }
}
.stage-grid { --rail-width: 300px; --stage-gap: 20px; --stage-pad: 24px; }
.stage-grid {
  display: grid; grid-template-columns: minmax(max-content, 1fr) var(--rail-width);
  gap: var(--stage-gap); padding: 20px var(--stage-pad) 72px; align-items: start;
  width: 100%; min-width: max-content; margin: 0 auto;
}
.pdf-column {
  display: flex; flex-direction: column; align-items: center; gap: 22px;
}
.pdf-page-card {
  display: flex; flex-direction: column; align-items: stretch; scroll-margin-top: 16px;
}
.pdf-page-hdr {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 0 4px 6px; font-size: 12px; color: var(--tone-ink-muted);
}
.pdf-page-hdr-left { display: flex; align-items: center; gap: 8px; font-weight: 600; }
.pdf-page-stage {
  background: #ffffff; border-radius: 4px; box-shadow: var(--tone-shadow-page);
}

@@LAYERSTYLE@@
body.tool-box .textLayer, body.tool-box .pdf-annot-badge { pointer-events: none; }
body.tool-box .pdf-page-stage { cursor:crosshair; user-select:none; -webkit-user-select:none; }
body.tool-box .annot-layer { pointer-events:auto; touch-action:none; -webkit-touch-callout:none; }

/* Annotation overlay layer above canvas/text */
.annot-layer {
  position: absolute; inset: 0; z-index: 3; pointer-events: none;
}
/* Geometry hit testing on the stage keeps already annotated text selectable. */
.annot-layer, .pdf-page-hdr { user-select: none; }
.page-marker { position:absolute; }
.pdf-annot-badge.active { outline: 3px solid #eda722; }
.pdf-annot-badge { border: none; font-family:inherit; }
.pulse { animation: pulse 750ms ease-out 2; }
@keyframes pulse { 50% { box-shadow: 0 0 0 5px color-mix(in srgb, #eaa120 50%, transparent); } }

.pdf-hl-rect {
  position: absolute; background: var(--hl-bg);
  border-bottom: 1.5px solid var(--hl-border); border-radius: 2px;
  pointer-events: none; transition: background 140ms, box-shadow 140ms;
}
.pdf-hl-rect.resolved {
  background: var(--resolved-bg); border-bottom-color: var(--resolved-border); opacity: 0.72;
}
.pdf-hl-rect.active, .pdf-hl-rect:hover {
  background: var(--hl-bg-hover); box-shadow: 0 0 0 1.5px var(--hl-border);
}

.pdf-box-rect {
  position: absolute; background: var(--box-bg);
  border: 2px dashed var(--box-border); border-radius: 4px;
  pointer-events: none; transition: background 140ms, box-shadow 140ms;
}
.pdf-box-rect.resolved {
  background: var(--resolved-bg); border-color: var(--resolved-border); opacity: 0.72;
}
.pdf-box-rect.active, .pdf-box-rect:hover {
  background: rgba(43, 92, 143, 0.22); box-shadow: 0 0 0 2px rgba(43, 92, 143, 0.35);
}

.pdf-annot-badge {
  position: absolute; min-width: 19px; height: 19px; padding: 0 5px;
  border-radius: 99px; background: var(--tone-primary); color: var(--tone-ink-on-primary);
  font-size: 10.5px; font-weight: 700; display: inline-flex; align-items: center; justify-content: center;
  box-shadow: 0 1px 4px rgba(0,0,0,0.22); pointer-events: auto; cursor: pointer; z-index: 5;
}
.pdf-annot-badge.resolved { background: var(--tone-success); color: #fff; }

.draw-preview {
  position: absolute; border: 2px solid var(--box-border); background: rgba(43, 92, 143, 0.16);
  border-radius: 4px; pointer-events: none; z-index: 6;
}

/* Right-margin annotation rail */
.margin-rail {
  position: relative; width: var(--rail-width); min-height: 200px;
}
.margin-rail-empty {
  padding: 18px 14px; border-radius: var(--tone-radius-md);
  border: 1px dashed var(--tone-border-strong); background: var(--tone-bg-surface);
  color: var(--tone-ink-faint); font-size: 12.5px; line-height: 1.6;
}
.margin-card {
  position: absolute; left: 0; right: 0;
  background: var(--tone-bg-card); border: 1px solid var(--tone-border);
  border-radius: var(--tone-radius-md); padding: 10px 12px;
  box-shadow: var(--tone-shadow-card); cursor: pointer;
  transition: border-color 140ms, box-shadow 140ms, transform 140ms, opacity 140ms;
}
.margin-card:hover, .margin-card.active {
  border-color: var(--tone-accent); box-shadow: var(--tone-shadow-popover); z-index: 8;
}
.margin-card.resolved { opacity: 0.65; }
.annot-hdr { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; margin-bottom: 6px; }
.annot-hdr-left { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
.annot-num {
  display: inline-flex; align-items: center; justify-content: center; min-width: 19px; height: 19px;
  padding: 0 5px; border-radius: 99px; background: var(--tone-primary); color: var(--tone-ink-on-primary);
  font-size: 10.5px; font-weight: 700;
}
.annot-num.resolved { background: var(--tone-success); color: #fff; }
.annot-tag {
  font-size: 11px; font-weight: 600; padding: 1.5px 6px; border-radius: 5px;
  background: var(--tone-accent-soft); color: var(--tone-ink-secondary);
}
.annot-pg { font-size: 11px; color: var(--tone-ink-faint); font-weight: 550; }
.annot-actions { display: inline-flex; gap: 2px; flex-shrink: 0; }
.annot-act-btn {
  border: none; background: transparent; color: var(--tone-ink-faint); font-size: 11.5px;
  cursor: pointer; padding: 2px 5px; border-radius: 4px; font-family: inherit;
}
.annot-act-btn:hover { background: var(--tone-bg-hover); color: var(--tone-ink); }
.annot-act-btn.del:hover { background: var(--tone-danger-soft); color: var(--tone-danger); }
.annot-quote {
  font-size: 12px; color: var(--tone-ink-muted); padding: 5px 8px; margin-bottom: 6px;
  border-left: 2.5px solid var(--hl-border); background: var(--tone-bg);
  border-radius: 0 5px 5px 0; max-height: 76px; overflow: hidden; word-break: break-word;
}
.annot-text { font-size: 13px; color: var(--tone-ink); white-space: pre-wrap; word-break: break-word; }
.annot-foot { margin-top: 6px; font-size: 11px; color: var(--tone-ink-faint); display: flex; justify-content: space-between; gap:6px; overflow-wrap:anywhere; }
.annot-foot .tone-tabular { flex-shrink:0; }

/* Floating selection bubble */
#sel-bubble {
  position: fixed; z-index: 60; display: none; align-items: center; gap: 6px;
  padding: 6px 11px; border-radius: 99px; background: var(--tone-primary); color: var(--tone-ink-on-primary);
  font-size: 12.5px; font-weight: 600; cursor: pointer; box-shadow: var(--tone-shadow-popover);
  border: none; font-family: inherit;
}

/* Modal */
.modal-scrim {
  position: fixed; inset: 0; z-index: 80; background: var(--tone-scrim);
  backdrop-filter: blur(4px); display: none; align-items: center; justify-content: center; padding: 16px;
}
.modal-scrim.open { display: flex; }
.modal-panel {
  width: 100%; max-width: 500px; max-height: 93dvh; overflow:auto; background: var(--tone-bg-surface);
  border: 1px solid var(--tone-border); border-radius: var(--tone-radius-lg);
  box-shadow: var(--tone-shadow-popover); padding: 18px; display: flex; flex-direction: column; gap: 12px;
}
#modal-quote { overflow:auto; flex-shrink:0; }
.modal-hdr { display: flex; align-items: center; justify-content: space-between; }
.modal-hdr h3 { margin: 0; font-size: 15px; font-weight: 650; }
.tag-row { display: flex; flex-wrap: wrap; gap: 6px; }
.tag-chip {
  padding: 4px 10px; border-radius: 99px; border: 1px solid var(--tone-border-strong);
  background: var(--tone-bg); color: var(--tone-ink-secondary); font-size: 12px; font-weight: 500;
  cursor: pointer; font-family: inherit;
}
.tag-chip[data-active="true"] {
  background: var(--tone-primary); color: var(--tone-ink-on-primary); border-color: transparent;
}
textarea.tone-field {
  width: 100%; min-height: 112px; padding: 10px 12px; border-radius: var(--tone-radius-md);
  border: 1px solid var(--tone-border-strong); background: var(--tone-bg-input);
  color: var(--tone-ink); font-family: inherit; font-size: 13.5px; resize: vertical; outline: none;
}
textarea.tone-field:focus { border-color: var(--tone-accent); }
.modal-foot { display: flex; align-items: center; justify-content: space-between; }
.kbd-hint { font-size: 11.5px; color: var(--tone-ink-faint); }

/* Drawer */
.drawer-scrim { position: fixed; inset: 0; z-index: 70; background: var(--tone-scrim); display: none; }
.drawer-scrim.open { display: block; }
.drawer {
  position: fixed; top: 0; right: 0; bottom: 0; width: 410px; max-width: 94vw; z-index: 75;
  background: var(--tone-bg-surface); border-left: 1px solid var(--tone-border);
  box-shadow: var(--tone-shadow-popover); display: flex; flex-direction: column;
  transform: translateX(100%); transition: transform 220ms cubic-bezier(0.32, 0.72, 0, 1);
}
.drawer.open { transform: translateX(0); }
.drawer-hdr {
  padding: 14px 16px; border-bottom: 1px solid var(--tone-border);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.drawer-subbar {
  padding: 8px 16px; border-bottom: 1px solid var(--tone-border);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.drawer-body { flex: 1; overflow-y: auto; padding: 12px 16px; display: flex; flex-direction: column; gap: 10px; }
.drawer-card {
  border: 1px solid var(--tone-border); border-radius: var(--tone-radius-md); padding: 10px 12px;
  background: var(--tone-bg); cursor: pointer;
}
.drawer-card:hover, .drawer-card.active { border-color: var(--tone-accent); }

/* Toast & empty state */
.toast {
  position: fixed; bottom: 20px; left: 50%; transform: translate(-50%, 10px);
  background: var(--tone-bg-surface); color: var(--tone-ink); border: 1px solid var(--tone-border-strong);
  padding: 8px 14px; border-radius: 99px; font-size: 13px; font-weight: 550;
  box-shadow: var(--tone-shadow-popover); opacity: 0; pointer-events: none; z-index: 95;
  transition: opacity 160ms, transform 180ms;
}
.toast.show { opacity: 1; transform: translate(-50%, 0); }

.empty-pdf {
  margin: 60px auto; max-width: 520px; padding: 28px; text-align: center;
  background: var(--tone-bg-surface); border: 1px solid var(--tone-border);
  border-radius: var(--tone-radius-lg); box-shadow: var(--tone-shadow-card);
}

@media (max-width: 1120px) {
  .stage-grid { grid-template-columns: minmax(max-content,1fr); --rail-width:0px; --stage-gap:0px; }
  .margin-rail { display: none; }
}
@media (max-width: 960px) {
  .stage-grid { --stage-pad:12px; }
  .topbar { padding-inline:8px; gap:6px; }
  .tb-group { gap:4px; }
}
@@MOBILESTYLE@@
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation:none !important; transition:none !important; }
}
</style>
</head>
<body>
<div class="shell">
  <aside class="sidebar">
    <div class="sb-brand">
      @@EMBLEM@@
      <div>
        <div class="sb-brand-title">@@TITLE@@</div>
        <div class="sb-brand-ver">@@VENUE@@</div>
      </div>
    </div>

    @@SWITCH@@

    <div class="sb-meta">
      <div class="sb-meta-row"><span data-i18n="pdf.version"></span><span class="sb-meta-val" id="meta-version">—</span></div>
      <div class="sb-meta-row"><span data-i18n="pdf.pages"></span><span class="sb-meta-val tone-tabular" id="meta-pages">—</span></div>
      <div class="sb-meta-row"><span data-i18n="pdf.updated"></span><span class="tone-tabular" id="meta-mtime">—</span></div>
      <div class="sb-meta-row"><span data-i18n="pdf.stats"></span><span class="sb-pill tone-tabular" id="meta-annot-pill" data-i18n="pdf.noneOpen"></span></div>
      <div class="sb-hint" id="pdf-hint">
        <span id="clean-hint">@@HINT@@</span>
        <span id="redline-hint" data-i18n="pdf.redlineHint" hidden></span>
      </div>
    </div>

    <div class="sb-section-lbl"><span data-i18n="pdf.jump"></span><span class="tone-tabular" id="cur-page-lbl">—</span></div>
    <nav class="sb-nav" id="sb-nav">
      <div class="page-grid" id="page-grid"></div>
      <div class="sb-section-lbl" style="padding:4px 4px 6px;"><span data-i18n="pdf.outline"></span></div>
      <div id="outline-list"></div>
    </nav>

    <div class="sb-footer">
      <div class="accent-dots" role="group" data-i18n-aria-label="pdf.accent">
        <button class="accent-dot" data-accent="obsidian" onclick="setAccent('obsidian')" data-i18n-title="pdf.obsidian"><span style="background:#1a1a17"></span></button>
        <button class="accent-dot" data-accent="terracotta" onclick="setAccent('terracotta')" data-i18n-title="pdf.terracotta"><span style="background:#cc3a1d"></span></button>
        <button class="accent-dot" data-accent="cobalt" onclick="setAccent('cobalt')" data-i18n-title="pdf.cobalt"><span style="background:#0070cc"></span></button>
        <button class="accent-dot" data-accent="forest" onclick="setAccent('forest')" data-i18n-title="pdf.forest"><span style="background:#1a7e64"></span></button>
      </div>
      @@LANG@@
      <button class="tone-btn" data-variant="ghost" data-size="icon" onclick="toggleTheme()" data-i18n-title="pdf.theme" data-i18n-aria-label="pdf.theme" id="theme-btn">◐</button>
    </div>
  </aside>

  <div class="main-col">
    <header class="topbar">
      <div class="tb-group">
        <div class="tone-seg" role="group" data-i18n-aria-label="pdf.mode">
          <button class="tone-seg-item" id="mode-clean" data-active="true" data-i18n="pdf.modeClean"></button>
          <button class="tone-seg-item" id="mode-redline" data-i18n="pdf.modeRedline"></button>
        </div>
        <div class="tb-group" id="clean-controls">
          <select class="zoom-select" id="pdf-ver" data-i18n-aria-label="pdf.pdfVersion"></select>
          <button class="tone-btn" id="btn-rebuild" disabled data-i18n="pdf.rebuild"></button>
          <button class="tone-btn" id="pdf-snapshot" data-i18n-title="pdf.snapshotTitle" disabled data-i18n="pdf.snapshot"></button>
        </div>
        <div class="tb-group" id="redline-controls" hidden>
          <select class="zoom-select" id="pdf-base" data-i18n-aria-label="pdf.base"></select>
          <span aria-hidden="true">→</span>
          <select class="zoom-select" id="pdf-target" data-i18n-aria-label="pdf.target"></select>
          <button class="tone-btn" id="btn-redline" data-i18n-title="pdf.force" data-i18n="pdf.refresh"></button>
        </div>
      </div>
      <div class="tb-group">
        <div class="tone-seg" role="group" data-i18n-aria-label="pdf.tools">
          <button class="tone-seg-item" type="button" id="tool-text" data-active="true" onclick="setTool('text')" data-i18n="pdf.highlight"></button>
          <button class="tone-seg-item" type="button" id="tool-box" data-i18n-title="pdf.boxHint" data-active="false" onclick="setTool('box')" data-i18n="pdf.box"></button>
        </div>
        <span class="tb-divider"></span>
        <button class="tone-btn" type="button" data-size="icon" onclick="stepZoom(-0.15)" data-i18n-title="pdf.zoomOut">−</button>
        <select class="zoom-select tone-tabular" id="zoom-select" data-i18n-aria-label="pdf.zoom" onchange="setZoom(this.value)">
          <option value="fit" data-i18n="pdf.fit"></option>
          <option value="0.9">90%</option>
          <option value="1.05">105%</option>
          <option value="1.2">120%</option>
          <option value="1.35" selected>135%</option>
          <option value="1.55">155%</option>
          <option value="1.8">180%</option>
          <option value="1.85" data-i18n-title="pdf.column" data-i18n="pdf.column"></option>
        </select>
        <button class="tone-btn" type="button" data-size="icon" onclick="stepZoom(0.15)" data-i18n-title="pdf.zoomIn">+</button>
      </div>

      <div class="tb-group">
        <button id="hl-pill" type="button" disabled aria-expanded="false"></button>
        <a class="tone-btn" id="pdf-download" download data-i18n="pdf.download"></a>
        <button class="tone-btn" type="button" data-variant="primary" onclick="toggleDrawer()">
          <span data-i18n="pdf.notes"></span>
          <span class="tone-tabular" id="total-cnt">0</span>
        </button>
      </div>
    </header>

    <div id="pdf-status" role="status" hidden></div>
    <div class="stage-scroll" id="scrollport" data-i18n-aria-label="pdf.pan">
    <div class="stage-grid">
      <main class="pdf-column" id="pdf-column">
        <div class="empty-pdf" id="loading-box" data-i18n="pdf.loading"></div>
      </main>
      <aside class="margin-rail" id="margin-rail" data-i18n-aria-label="pdf.rail"></aside>
    </div>
    </div>
  </div>
</div>

@@EDITOR@@
<div id="sel-bubble"><button class="sel-action" data-i18n="pdf.selection"></button>
  <button class="hl-add" data-i18n="hl.add"></button>
  <button class="pdf-edit-selection" data-i18n="pdfEdit.edit" hidden></button></div>

<div id="modal-bg" class="modal-scrim" onclick="if(event.target===this) closeComposer()">
  <div class="modal-panel" role="dialog" aria-modal="true" aria-labelledby="modal-title">
    <div class="modal-hdr">
      <h3 id="modal-title" data-i18n="pdf.add"></h3>
      <button class="tone-btn" type="button" data-variant="ghost" data-size="icon" onclick="closeComposer()" data-i18n-aria-label="pdf.close">✕</button>
    </div>
    <div id="modal-loc" style="font-size:12px; color:var(--tone-ink-faint);"></div>
    <div id="modal-quote" class="annot-quote" style="display:none;"></div>
    <div class="tag-row" id="tag-row">
      <button type="button" class="tag-chip" data-tag="pdf.tagWording" data-active="true" data-i18n="pdf.tagWording"></button>
      <button type="button" class="tag-chip" data-tag="pdf.tagTechnical" data-i18n="pdf.tagTechnical"></button>
      <button type="button" class="tag-chip" data-tag="pdf.tagLayout" data-i18n="pdf.tagLayout"></button>
      <button type="button" class="tag-chip" data-tag="pdf.tagShorten" data-i18n="pdf.tagShorten"></button>
      <button type="button" class="tag-chip" data-tag="pdf.tagExpand" data-i18n="pdf.tagExpand"></button>
      <button type="button" class="tag-chip" data-tag="pdf.tagTranslation" data-i18n="pdf.tagTranslation"></button>
    </div>
    <textarea id="note-input" class="tone-field" data-i18n-placeholder="pdf.comment" data-i18n-aria-label="pdf.comment"></textarea>
    <div class="modal-foot">
      <span class="kbd-hint" data-i18n="pdf.shortcuts"></span>
      <div class="tb-group">
        <button class="tone-btn" type="button" onclick="closeComposer()" data-i18n="pdf.cancel"></button>
        <button class="tone-btn" type="button" id="save-note" data-variant="primary" onclick="submitNote()" data-i18n="pdf.save"></button>
      </div>
    </div>
  </div>
</div>

<div id="drawer-scrim" class="drawer-scrim" onclick="toggleDrawer(false)"></div>
<aside id="drawer" class="drawer" inert data-i18n-aria-label="pdf.drawer">
  <div class="drawer-hdr">
    <strong data-i18n="pdf.drawer"></strong>
    <div class="tb-group">
      <button class="tone-btn" type="button" onclick="copyAllAnnotations()" data-i18n-title="pdf.copyTitle" data-i18n="pdf.copy"></button>
      <button class="tone-btn" type="button" data-variant="ghost" data-size="icon" onclick="toggleDrawer(false)" data-i18n-aria-label="pdf.close">✕</button>
    </div>
  </div>
  <div class="drawer-subbar">
    <div class="tone-seg">
      <button type="button" class="tone-seg-item" data-filter="all" data-active="true" onclick="setFilter('all')" data-i18n="pdf.all"></button>
      <button type="button" class="tone-seg-item" data-filter="open" data-active="false" onclick="setFilter('open')" data-i18n="pdf.open"></button>
      <button type="button" class="tone-seg-item" data-filter="resolved" data-active="false" onclick="setFilter('resolved')" data-i18n="pdf.resolved"></button>
    </div>
    <span class="tone-tabular" style="font-size:12px;color:var(--tone-ink-faint);" id="drawer-count" data-i18n="pdf.none"></span>
  </div>
  <div id="drawer-body" class="drawer-body"></div>
</aside>

<div id="toast" class="toast" role="status"></div>

<script type="module">
import * as pdfjsLib from '/assets/pdfjs/pdf.min.mjs';
pdfjsLib.GlobalWorkerOptions.workerSrc = '/assets/pdfjs/pdf.worker.min.mjs';

const $ = id => document.getElementById(id);
@@POSITIONCLIENT@@
@@MOBILECLIENT@@
const scrollport = $('scrollport');
const topbar = document.querySelector('header.topbar');
const column = $('pdf-column');
const zoom = $('zoom-select');
let PDF_DOC = null;
let pages = [];
let CURRENT_SCALE = 1;
let ZOOM_MODE = localStorage.getItem('prs_pdf_zoom') || 'fit';
let revision = null;
let saving = false;
let drawing = null;
let pageObserver;
let renderDpr;
let TOOL_MODE = 'text'; // 'text' | 'box'
let ANNOTATIONS = [];
let FILTER_MODE = 'all';
let PENDING_DRAFT = null; // { id?, kind, page, section, quote, rects, box }
let PENDING_SEL = null;
let PAGE_SECTIONS = {}; // page -> detected section heading
let viewGeneration = 0;
let loadedContext = 'live';

function pdfToast(key, args) {
  showToast(UI.text(key,args));
}

function showToast(msg) {
  const t = $('toast');
  t.replaceChildren(msg);
  t.classList.add('show');
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => t.classList.remove('show'), 2200);
}

function escapeHtml(s) {
  return (s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function nowStr() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${d.getMonth()+1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

@@SYNC@@
function syncThemeUI() {
  const dark = document.documentElement.dataset.toneMode === 'dark';
  document.documentElement.classList.toggle('dark', dark);
  document.getElementById('theme-btn').textContent = dark ? '☀' : '☾';
  const a = document.documentElement.getAttribute('data-tone-accent') || 'obsidian';
  document.querySelectorAll('.accent-dot').forEach(b => b.setAttribute('data-active', b.dataset.accent === a ? 'true' : 'false'));
}
window.setAccent = (a) => {
  document.documentElement.setAttribute('data-tone-accent', a);
  localStorage.setItem('tone_review_accent', a);
  syncThemeUI();
};
window.toggleTheme = () => {
  const cur = document.documentElement.getAttribute('data-tone-mode') || 'light';
  const nxt = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-tone-mode', nxt);
  document.documentElement.classList.toggle('dark', nxt === 'dark');
  localStorage.setItem('tone_review_mode', nxt);
  syncThemeUI();
};
syncThemeUI();

window.setTool = (mode) => {
  TOOL_MODE = mode;
  window.getSelection()?.removeAllRanges();
  document.body.classList.toggle('tool-box', mode === 'box');
  document.getElementById('tool-text').setAttribute('data-active', mode === 'text' ? 'true' : 'false');
  document.getElementById('tool-box').setAttribute('data-active', mode === 'box' ? 'true' : 'false');
  hideSelBubble();
  pdfToast(mode === 'box' ? 'pdf.boxMode' : 'pdf.textMode');
};

function computeScale() {
  // A phone's column preset is 185% of its fitted page, independent of PDF point size.
  if (!phone.matches && ZOOM_MODE !== 'fit') return Number(ZOOM_MODE);
  const style = getComputedStyle(column.parentNode);
  const reserved = ['--rail-width', '--stage-gap', '--stage-pad', '--stage-pad']
    .reduce((sum, prop) => sum + parseFloat(style.getPropertyValue(prop)), 0);
  const width = Math.max(...pages.map(p => p.getViewport({ scale: 1 }).width));
  const fit = Math.min(2, Math.max(240, scrollport.clientWidth - reserved - 1) / width);
  return ZOOM_MODE === 'fit' ? fit : fit * Number(ZOOM_MODE);
}

window.setZoom = (value, anchor = null) => {
  zoom.querySelector('[data-custom]')?.remove();
  const n = Number(value);
  ZOOM_MODE = (n >= 0.9 && n <= 1.85) ? String(n) : 'fit';
  if (![...zoom.options].some(o => o.value === ZOOM_MODE)) {
    const option = new Option(Math.round(n * 100) + '%', ZOOM_MODE);
    option.dataset.custom = 'true';
    zoom.add(option);
  }
  zoom.value = ZOOM_MODE;
  localStorage.setItem('prs_pdf_zoom', ZOOM_MODE);
  if (pages.length) renderAllPages(anchor);
};
window.stepZoom = delta => {
  const scale = phone.matches ? (Number(ZOOM_MODE) || 1) : CURRENT_SCALE;
  setZoom(Math.min(1.85, Math.max(0.9, +(scale + delta).toFixed(2))));
};

// Require two short taps on the same page. Scrolling, long-press selection,
// multi-touch, annotation hits and cancelled pointers all break the sequence.
let tapStart, lastTap;
column.addEventListener('pointerdown', e => {
  const stage = e.target.closest('.pdf-page-stage');
  if (!touchUI() || e.pointerType !== 'touch' || !e.isPrimary || !stage || TOOL_MODE !== 'text' || e.shiftKey ||
      e.button !== 0 || hitTest(e) || !getSelection().isCollapsed) {
    tapStart = lastTap = null;
    return;
  }
  tapStart = {id:e.pointerId, stage, x:e.clientX, y:e.clientY, time:e.timeStamp};
});
column.addEventListener('pointercancel', () => { tapStart = lastTap = null; });
column.addEventListener('pointerup', e => {
  const tap = tapStart;
  tapStart = null;
  if (!tap || e.pointerId !== tap.id || e.timeStamp - tap.time > 260 ||
      Math.hypot(e.clientX-tap.x, e.clientY-tap.y) > 12 || !getSelection().isCollapsed) {
    lastTap = null;
    return;
  }
  if (lastTap?.stage !== tap.stage || tap.time - lastTap.time > 340 ||
      Math.hypot(tap.x-lastTap.x, tap.y-lastTap.y) > 30) {
    lastTap = tap;
    return;
  }
  lastTap = null;
  const anchor = {page:Number(tap.stage.dataset.page), ...stagePoint(tap.stage,e), clientY:e.clientY};
  // Animate the old bitmap while PDF.js repaints at the new pixel density.
  // The actual text and annotation layers stay at their final coordinates.
  const canvas = tap.stage.querySelector('canvas');
  let preview, before;
  if (canvas && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    before = canvas.getBoundingClientRect();
    preview = canvas.cloneNode();
    preview.getContext('2d').drawImage(canvas, 0, 0);
  }
  setZoom(ZOOM_MODE === '1.85' ? 'fit' : '1.85', anchor);
  if (preview) {
    const after = column.children[anchor.page-1].lastElementChild.getBoundingClientRect();
    Object.assign(preview.style, {position:'fixed', pointerEvents:'none', zIndex:5, transformOrigin:'0 0',
      left:before.left+'px', top:before.top+'px', width:before.width+'px', height:before.height+'px'});
    document.body.append(preview);
    const transform = `translate(${after.left-before.left}px,${after.top-before.top}px) scale(${after.width/before.width})`;
    const animation = preview.animate([{transform:'none'}, {transform}], {duration:180,easing:'ease-out'});
    animation.onfinish = animation.oncancel = () => preview.remove();
  }
});

function pdfError(key, args = {}) {
  return Object.assign(new Error(UI.t(key, args)), {key, args});
}

async function loadAnnotations() {
  const response = await fetch('/api/pdf-annotations');
  if (!response.ok) throw pdfError('pdf.readError');
  const notes = await response.json();
  if (!Array.isArray(notes)) throw pdfError('pdf.badNotes');
  ANNOTATIONS = notes;
  revision = response.headers.get('ETag');
  renderAllAnnotations();
}

// Commit the draft only after the atomic write succeeds. A stale tab must not
// silently delete notes created in another window.
async function persistAnnotations(next, msg) {
  if (saving || !revision) return false;
  saving = true;
  $('save-note').disabled = true;
  try {
    const response = await fetch('/api/pdf-annotations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'If-Match': revision },
      body: JSON.stringify(next)
    });
    if (response.status === 412) {
      await loadAnnotations();
      throw pdfError('pdf.stale');
    }
    if (!response.ok) throw pdfError('pdf.saveError');
    revision = response.headers.get('ETag');
    ANNOTATIONS = next;
    renderAllAnnotations();
    pdfToast(msg);
    return true;
  } catch (err) {
    pdfToast(err.key || 'pdf.saveError');
    return false;
  } finally {
    saving = false;
    $('save-note').disabled = false;
  }
}

function hideSelBubble() {
  document.getElementById('sel-bubble').style.display = 'none';
  PENDING_SEL = null;
}

const clamp = v => Math.min(1, Math.max(0, v));

function positionRect(el, r) {
  Object.assign(el.style, {
    left: r.x * 100 + '%', top: r.y * 100 + '%',
    width: r.w * 100 + '%', height: r.h * 100 + '%'
  });
}

function mergeClientRects(rects, page) {
  // Form rows before sorting by X. A tolerance inside a sort comparator is
  // non-transitive and can put the right column before the left one.
  const raw = [];
  for (const r of rects) {
    const x = clamp((r.left - page.left) / page.width);
    const y = clamp((r.top - page.top) / page.height);
    const w = clamp((r.right - page.left) / page.width) - x;
    const h = clamp((r.bottom - page.top) / page.height) - y;
    if (w > 0.0001 && h > 0.0001) raw.push({ x, y, w, h });
  }
  raw.sort((a, b) => a.y - b.y);
  const rows = [];
  for (const r of raw) {
    const row = rows.at(-1);
    if (row && Math.abs(row[0].y - r.y) <= 0.3 * Math.min(row[0].h, r.h)) row.push(r);
    else rows.push([r]);
  }
  const merged = [];
  for (const row of rows) {
    let prev;
    for (const r of row.sort((a, b) => a.x - b.x)) {
      const gap = prev ? r.x - (prev.x + prev.w) : Infinity;
      // Never bridge the center margin, even for unusually tight columns.
      const gutter = prev && prev.x + prev.w / 2 < 0.5 && r.x + r.w / 2 > 0.5
        && prev.x + prev.w < 0.53 && r.x > 0.47;
      if (!prev || gutter || gap > Math.min(0.012, 0.6 * Math.min(prev.h, r.h))) {
        prev = { ...r };
        merged.push(prev);
      } else {
        prev.w = Math.max(prev.w, r.x + r.w - prev.x);
        const bottom = Math.max(prev.y + prev.h, r.y + r.h);
        prev.y = Math.min(prev.y, r.y);
        prev.h = bottom - prev.y;
      }
    }
  }
  return merged;
}

function selectionDraft() {
  const sel = window.getSelection();
  if (TOOL_MODE !== 'text' || drawing || PENDING_DRAFT || !sel?.rangeCount || sel.isCollapsed) return;
  const range = sel.getRangeAt(0);
  const root = range.commonAncestorContainer;
  const layer = (root.nodeType === Node.TEXT_NODE ? root.parentNode : root).closest?.('.textLayer');
  const quote = sel.toString().replace(/\s+/g, ' ').trim();
  if (!layer || !quote) return;
  const stage = layer.closest('.pdf-page-stage');
  const page = Number(stage.dataset.page);
  // Range.getClientRects() on a container includes whole element boxes (and
  // sometimes duplicates). Measure just the selected glyph runs, ignoring BRs.
  const rects = [];
  const walker = document.createTreeWalker(layer, NodeFilter.SHOW_TEXT);
  const run = document.createRange();
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (!range.intersectsNode(node) || !node.data.trim()) continue;
    run.setStart(node, node === range.startContainer ? range.startOffset : 0);
    run.setEnd(node, node === range.endContainer ? range.endOffset : node.length);
    if (!run.collapsed) rects.push(...run.getClientRects());
  }
  const boxes = mergeClientRects(rects, stage.getBoundingClientRect());
  if (!boxes.length) return;
  PENDING_SEL = { kind: 'text', page, section: PAGE_SECTIONS[page] || '', quote, rects: boxes };
  previewQuote(quote);
  const bubble = $('sel-bubble');
  const edit = bubble.querySelector('.pdf-edit-selection');
  highlights.bindSelection(bubble,layer,range,hideSelBubble);
  edit.hidden = !pdfEditable();
  if (!edit.hidden) {
    const point = pdfSelectionPoint(range);
    edit.onclick = () => editPdfText(point);
  }
  bubble.style.display = 'inline-flex';
  const last = sel.focusNode === range.startContainer && sel.focusOffset === range.startOffset ? rects[0] : rects.at(-1);
  const left = Math.min(innerWidth - bubble.offsetWidth - 8, Math.max(8, last.left + (last.width - bubble.offsetWidth) / 2));
  const top = last.top >= 96 ? last.top - bubble.offsetHeight - 6 : last.bottom + 6;
  bubble.style.left = left + 'px';
  bubble.style.top = Math.min(innerHeight - bubble.offsetHeight - 8, Math.max(8, top)) + 'px';
}

document.addEventListener('pointerdown', e => {
  if (!e.target.closest('#sel-bubble')) hideSelBubble();
});
document.addEventListener('pointerup', e => {
  if (!touchUI() && !e.target.closest('#sel-bubble') && !PENDING_DRAFT) requestAnimationFrame(selectionDraft);
});
document.addEventListener('keyup', e => {
  if (e.shiftKey && e.key.startsWith('Arrow')) selectionDraft();
});

window.openFromSelection = () => {
  if (!PENDING_SEL) return;
  const draft = PENDING_SEL;
  hideSelBubble();
  window.getSelection()?.removeAllRanges();
  openComposer(draft);
};

const previewQuote = selectionActions(selectionDraft, openFromSelection, hideSelBubble);

window.openPageNote = page => openComposer({
  kind: 'page', page, section: PAGE_SECTIONS[page] || '', quote: '', rects: []
});

function stagePoint(stage, event) {
  const rect = stage.getBoundingClientRect();
  return {
    x: clamp((event.clientX - rect.left) / rect.width),
    y: clamp((event.clientY - rect.top) / rect.height)
  };
}

// Listen on the stage in capture phase so Shift also works over selectable text.
function attachBoxDrawer(stage, page) {
  stage.addEventListener('pointerdown', event => {
    if (drawing || event.button !== 0 || !(TOOL_MODE === 'box' || event.shiftKey)) return;
    event.preventDefault();
    event.stopPropagation();
    window.getSelection()?.removeAllRanges();
    stage.setPointerCapture(event.pointerId);
    const start = stagePoint(stage, event);
    const preview = document.createElement('div');
    preview.className = 'draw-preview';
    stage.appendChild(preview);
    function bounds(e) {
      const cur = stagePoint(stage, e);
      return { x: Math.min(start.x, cur.x), y: Math.min(start.y, cur.y),
        w: Math.abs(cur.x - start.x), h: Math.abs(cur.y - start.y) };
    }
    const abort = new AbortController();
    const options = { signal: abort.signal };
    drawing = () => {
      abort.abort();
      preview.remove();
      drawing = null;
    };
    stage.addEventListener('pointermove', e => {
      if (e.pointerId === event.pointerId) positionRect(preview, bounds(e));
    }, options);
    const cancel = e => { if (e.pointerId === event.pointerId) drawing?.(); };
    stage.addEventListener('lostpointercapture', cancel, options);
    stage.addEventListener('pointercancel', cancel, options);
    stage.addEventListener('pointerup', e => {
      if (e.pointerId !== event.pointerId) return;
      drawing();
      let { x, y, w, h } = bounds(e);
      if (w < 0.008 && h < 0.008) {
        w = 0.055;
        h = 0.026;
        x -= w / 2;
        y -= h / 2;
      }
      w = Math.max(w, 0.005);
      h = Math.max(h, 0.005);
      x = Math.max(0, Math.min(1 - w, x));
      y = Math.max(0, Math.min(1 - h, y));
      openComposer({ kind: 'box', page, section: PAGE_SECTIONS[page] || '',
        quote: '', rects: [], box: { x, y, w, h }, tag: 'pdf.tagLayout' });
    }, options);
  }, true);
}

// Older notes stored the original localized chip label. Keep unrecognized
// tags verbatim and store a stable key for new tags in either language.
const tagKeys = [...document.querySelectorAll('#tag-row .tag-chip')].map(b => b.dataset.tag);
function tagKey(tag) {
  return tagKeys.find(key => key === tag || UI.t(key, {}, 'zh') === tag);
}

function versionHtml(version) {
  return version === 'live' ? UI.html('pdf.live') : escapeHtml(version);
}

function contextLabel(context, markup = true) {
  const tr = markup ? UI.html : UI.t;
  const version = id => id === 'live' ? tr('pdf.live') : markup ? escapeHtml(id) : id;
  const pair = /^redline:([\w-]+)->([\w-]+)$/.exec(context);
  return pair ? tr('pdf.redline') + ' · ' + version(pair[1]) + ' → ' + version(pair[2]) : version(context);
}

const kindLabels = {text:'pdf.textKind', box:'pdf.boxKind', page:'pdf.pageKind'};

function openComposer(draft) {
  if (saving || !revision) return;
  draft.pdf_context ||= draft.id ? 'live' : loadedContext;
  hideSelBubble();
  document.querySelector('.shell').inert = true;
  $('drawer').inert = true;
  PENDING_DRAFT = draft;
  UI.set($('modal-title'), draft.id ? 'pdf.editNote' : 'pdf.add');
  $('modal-loc').innerHTML = [
    contextLabel(draft.pdf_context), UI.html('pdf.page', {number:draft.page}),
    UI.html(kindLabels[draft.kind]), escapeHtml(draft.section)
  ].filter(Boolean).join(' · ');
  const qEl = document.getElementById('modal-quote');
  if (draft.quote) {
    qEl.textContent = `“${draft.quote}”`;
    qEl.style.display = 'block';
  } else {
    qEl.style.display = 'none';
  }
  const activeTag = draft.tag ? tagKey(draft.tag) : tagKeys[0];
  document.querySelectorAll('#tag-row .tag-chip').forEach(b => {
    b.setAttribute('data-active', b.dataset.tag === activeTag ? 'true' : 'false');
  });
  const inp = document.getElementById('note-input');
  inp.value = draft.comment || '';
  document.getElementById('modal-bg').classList.add('open');
  inp.focus({ preventScroll: true });
}

document.querySelectorAll('#tag-row .tag-chip').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('#tag-row .tag-chip').forEach(b => b.setAttribute('data-active', 'false'));
    btn.setAttribute('data-active', 'true');
  });
});

window.closeComposer = () => {
  if (saving) return;
  document.querySelector('.shell').inert = $('drawer').classList.contains('open');
  $('drawer').inert = !$('drawer').classList.contains('open');
  document.getElementById('modal-bg').classList.remove('open');
  PENDING_DRAFT = null;
};

window.submitNote = async () => {
  if (!PENDING_DRAFT) return;
  const comment = document.getElementById('note-input').value.trim();
  if (!comment) { pdfToast('pdf.required'); return; }
  const activeChip = document.querySelector('#tag-row .tag-chip[data-active="true"]');
  const selected = activeChip?.dataset.tag;
  const tag = selected && selected !== tagKey(PENDING_DRAFT.tag) ? selected : PENDING_DRAFT.tag || tagKeys[0];

  const stamp = nowStr();
  const draft = PENDING_DRAFT;
  const note = { ...draft, tag, comment, updated_at: stamp };
  let next;
  if (draft.id) {
    if (!ANNOTATIONS.some(a => a.id === draft.id)) return pdfToast('pdf.deletedElsewhere');
    next = ANNOTATIONS.map(a => a.id === note.id ? {...a, tag, comment, updated_at:stamp} : a);
  } else {
    note.id = 'pdf_' + crypto.randomUUID();
    note.resolved = false;
    note.created_at = stamp;
    next = [...ANNOTATIONS, note];
  }
  if (await persistAnnotations(next, 'pdf.saved')) closeComposer();
};

function toggleResolve(a) {
  const updated = { ...a, resolved: !a.resolved, updated_at: nowStr() };
  persistAnnotations(ANNOTATIONS.map(item => item === a ? updated : item),
    updated.resolved ? 'pdf.marked' : 'pdf.reopened');
}

function deleteAnnot(a) {
  if (confirm(UI.t('pdf.confirmDelete'))) {
    persistAnnotations(ANNOTATIONS.filter(item => item !== a), 'pdf.deleted');
  }
}

let activeId = null;
let pulseTimer;
function setActiveAnnot(id) {
  if (activeId === id) return;
  activeId = id;
  document.querySelectorAll('[data-aid]').forEach(el => el.classList.toggle('active', el.dataset.aid === id));
}

// The PDF always pans horizontally inside the stage. On phones the window
// scrolls vertically, with the visible reading area below the sticky toolbar.
function pdfViewport() {
  const port = scrollport.getBoundingClientRect();
  const top = phone.matches ? topbar.getBoundingClientRect().bottom : port.top;
  const height = phone.matches ? window.innerHeight - top : scrollport.clientHeight;
  return { top, height, middle: top + height / 2, left: port.left, width: scrollport.clientWidth };
}

function pdfScrollY() {
  return phone.matches ? window.scrollY : scrollport.scrollTop;
}

function scrollPdfTo(left, top, behavior = 'instant') {
  if (phone.matches) {
    scrollport.scrollTo({ left, behavior });
    window.scrollTo({ top, behavior });
  } else {
    scrollport.scrollTo({ left, top, behavior });
  }
}

function setupMousePan() {
  const fields = 'input, textarea, select, [contenteditable]';
  let space = false, drag = null, blockClick = false;

  function endDrag() {
    if (!drag) return;
    const id = drag.id;
    drag = null;
    scrollport.classList.remove('panning');
    if (scrollport.hasPointerCapture(id)) scrollport.releasePointerCapture(id);
  }
  function releaseSpace() {
    space = false;
    scrollport.classList.remove('pan-ready');
    if (drag?.button === 0) endDrag();
  }
  document.addEventListener('keydown', e => {
    if (e.code !== 'Space' || e.isComposing || e.ctrlKey || e.metaKey || e.altKey ||
        e.target.closest(fields) || scrollport.closest('[inert]') || $('mobile-tools').open) return;
    e.preventDefault();
    space = true;
    scrollport.classList.add('pan-ready');
  });
  document.addEventListener('keyup', e => { if (e.code === 'Space') releaseSpace(); });
  document.addEventListener('focusin', e => { if (e.target.closest(fields)) releaseSpace(); });
  window.addEventListener('blur', () => { releaseSpace(); endDrag(); });

  // Capture before the stage's Shift/box handler and the browser's selection.
  scrollport.addEventListener('pointerdown', e => {
    blockClick = false;
    if (e.pointerType !== 'mouse' || drawing || drag || e.target.closest(fields + ', button, a') ||
        !(e.button === 1 || (space && e.button === 0))) return;
    e.preventDefault();
    e.stopPropagation();
    blockClick = true;
    hideSelBubble();
    scrollport.setPointerCapture(e.pointerId);
    drag = { id: e.pointerId, button: e.button, x: e.clientX, y: e.clientY,
      left: scrollport.scrollLeft, top: pdfScrollY() };
    scrollport.classList.add('panning');
  }, true);
  // Releasing Space before the mouse releases capture. The ensuing click
  // would otherwise activate the highlight or margin card under the pointer.
  scrollport.addEventListener('click', e => {
    if (!blockClick || !e.detail) return;
    blockClick = false;
    e.preventDefault();
    e.stopPropagation();
  }, true);
  scrollport.addEventListener('pointermove', e => {
    if (e.pointerId !== drag?.id) return;
    scrollPdfTo(drag.left + drag.x - e.clientX, drag.top + drag.y - e.clientY);
  });
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    scrollport.addEventListener(type, e => {
      if (e.pointerId !== drag?.id) return;
      e.stopPropagation();
      endDrag();
    });
  }
}

function reveal(target, id) {
  if (!target) return pdfToast('pdf.missingPage');
  const behavior = matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth';
  if (column.contains(target)) {
    const view = pdfViewport();
    const rect = target.getBoundingClientRect();
    const dx = rect.left < view.left ? rect.left - view.left : Math.max(0, rect.right - view.left - view.width);
    scrollPdfTo(scrollport.scrollLeft + dx, pdfScrollY() + rect.top + rect.height / 2 - view.middle, behavior);
  } else {
    target.scrollIntoView({ behavior, block: 'center', inline: 'nearest' });
  }
  clearTimeout(pulseTimer);
  document.querySelectorAll('.pulse').forEach(el => el.classList.remove('pulse'));
  target.classList.add('pulse');
  setActiveAnnot(id);
  pulseTimer = setTimeout(() => {
    target.classList.remove('pulse');
    if (activeId === id) setActiveAnnot(null);
  }, 1800);
}

function jumpToAnnot(id) {
  const context = ANNOTATIONS.find(a => a.id === id)?.pdf_context || 'live';
  if (context !== loadedContext) return openOriginal(context, id);
  toggleDrawer(false);
  reveal(column.querySelector(`.annot-layer [data-aid="${CSS.escape(id)}"]`), id);
}

function focusMarginCard(id) {
  const selector = `[data-aid="${CSS.escape(id)}"]`;
  if ($('margin-rail').offsetWidth) {
    reveal($('margin-rail').querySelector(selector), id);
  } else {
    setFilter('all');
    toggleDrawer(true);
    reveal($('drawer-body').querySelector(selector), id);
  }
}

window.jumpToPage = p => {
  const card = column.querySelector(`.pdf-page-card[data-page="${p}"]`);
  if (!card) return;
  const rect = card.getBoundingClientRect();
  const view = pdfViewport();
  scrollPdfTo(scrollport.scrollLeft + rect.left - view.left, pdfScrollY() + rect.top - view.top - 16);
};

window.toggleDrawer = force => {
  const drawer = $('drawer');
  const open = typeof force === 'boolean' ? force : !drawer.classList.contains('open');
  drawer.classList.toggle('open', open);
  drawer.inert = !open;
  document.querySelector('.shell').inert = open;
  $('drawer-scrim').classList.toggle('open', open);
  hideSelBubble();
};

window.setFilter = (f) => {
  FILTER_MODE = f;
  document.querySelectorAll('[data-filter]').forEach(b => b.setAttribute('data-active', b.dataset.filter === f ? 'true' : 'false'));
  renderDrawer();
};

window.copyAllAnnotations = async () => {
  const list = sortedAnnotations();
  if (!list.length) { pdfToast('pdf.noNotes'); return; }
  const md = list.map((a, i) => {
    const st = a.resolved ? '[' + UI.t('pdf.resolved') + '] ' : '';
    const key = tagKey(a.tag);
    const tag = key ? UI.t(key) : a.tag || '';
    const q = a.quote ? `\n   > ${a.quote}\n` : '';
    return `${i+1}. ${st}**${contextLabel(a.pdf_context || 'live', false)} · ${UI.t('pdf.pageShort', {number:a.page})}** [${tag}]${a.section ? ' (' + a.section + ')' : ''}${q}\n   ${a.comment || ''}`;
  }).join('\n\n');
  try {
    await navigator.clipboard.writeText(md);
    pdfToast('pdf.copied', {count:list.length});
  } catch (e) {
    pdfToast('pdf.copyError');
  }
};

function anchorYOf(a) {
  if (a.rects && a.rects.length) return a.rects[0].y;
  if (a.box) return a.box.y;
  return 0.02;
}

function sortedAnnotations() {
  return [...ANNOTATIONS].sort((a, b) => a.page !== b.page ? a.page - b.page : anchorYOf(a) - anchorYOf(b));
}

function inCurrentPdf(note) {
  return (note.pdf_context || 'live') === loadedContext;
}

function renderAllAnnotations() {
  const ordered = sortedAnnotations();
  const counts = new Map();
  activeId = null;
  document.querySelectorAll('.annot-layer').forEach(el => el.replaceChildren());
  const rail = $('margin-rail');
  rail.replaceChildren();
  if (!ordered.some(inCurrentPdf)) {
    rail.innerHTML = `<div class="margin-rail-empty">
      <strong>${UI.html('pdf.howTo')}</strong>
      <p>${UI.html('pdf.selectHint')}</p>
      <p>${UI.html('pdf.boxHint')}</p>
      <p>${UI.html('pdf.pageHint')}</p>
      ${UI.html('pdf.pan')}
    </div>`;
    rail.style.minHeight = '';
  }
  ordered.forEach((a, i) => {
    // Keep drawer numbering stable but never paint coordinates onto a different PDF.
    if (!inCurrentPdf(a)) return;
    if (!a.resolved) counts.set(a.page, (counts.get(a.page) || 0) + 1);
    const layer = column.querySelector(`.pdf-page-stage[data-page="${a.page}"] .annot-layer`);
    if (layer) drawAnnotation(layer, a, i + 1);
    rail.appendChild(annotationCard(a, i + 1, 'margin-card'));
  });
  document.querySelectorAll('.page-chip').forEach(ch => {
    ch.querySelector('.page-chip-dot')?.remove();
    const count = counts.get(Number(ch.dataset.page));
    if (!count) return;
    const dot = document.createElement('span');
    dot.className = 'page-chip-dot tone-tabular';
    dot.textContent = count;
    ch.appendChild(dot);
  });
  const open = ordered.filter(a => !a.resolved).length;
  $('total-cnt').textContent = open;
  UI.set($('meta-annot-pill'), ordered.length > open ? 'pdf.counts' : 'pdf.openCount', {open, total:ordered.length});
  $('meta-annot-pill').classList.toggle('warn', open > 0);
  renderDrawer();
  layoutMarginCards();
}

function drawAnnotation(layer, a, num) {
  const rects = a.kind === 'text' ? a.rects : [a.kind === 'box' ? a.box : { x: 0.02, y: 0.02, w: 0, h: 0 }];
  for (const r of rects) {
    const rect = document.createElement('div');
    rect.dataset.aid = a.id;
    rect.className = ({ text: 'pdf-hl-rect', box: 'pdf-box-rect', page: 'page-marker' })[a.kind];
    rect.classList.toggle('resolved', !!a.resolved);
    positionRect(rect, r);
    layer.appendChild(rect);
  }
  const badge = document.createElement('button');
  badge.type = 'button';
  badge.textContent = '#' + num;
  badge.className = 'pdf-annot-badge tone-tabular' + (a.resolved ? ' resolved' : '');
  badge.dataset.aid = a.id;
  badge.title = a.comment;
  badge.style.left = `clamp(2px, calc(${rects[0].x * 100}% - 12px), 100% - 38px)`;
  badge.style.top = `clamp(2px, calc(${rects[0].y * 100}% - 15px), 100% - 21px)`;
  layer.appendChild(badge);
}

// Hit-test the normalized coordinates instead of intercepting drag selection
// with a second interactive layer over every word.
function hitTest(event) {
  if (TOOL_MODE !== 'text' || drawing || event.shiftKey) return null;
  const badge = event.target.closest('.pdf-annot-badge');
  if (badge) return badge.dataset.aid;
  const stage = event.target.closest('.pdf-page-stage');
  if (!stage) return null;
  const { x, y } = stagePoint(stage, event);
  const inside = r => x >= r.x && x <= r.x + r.w && y >= r.y && y <= r.y + r.h;
  return ANNOTATIONS.findLast(a => inCurrentPdf(a) && a.page === Number(stage.dataset.page) &&
    (a.kind === 'text' ? a.rects.some(inside) : a.kind === 'box' && inside(a.box)))?.id || null;
}
column.addEventListener('pointermove', e => {
  if (!e.buttons && !PENDING_DRAFT) setActiveAnnot(hitTest(e));
});
column.addEventListener('pointerleave', () => setActiveAnnot(null));
column.addEventListener('click', e => {
  if (PENDING_DRAFT || !window.getSelection().isCollapsed) return;
  const id = hitTest(e);
  if (id) focusMarginCard(id);
});

function annotationCard(a, num, className) {
  const card = document.createElement('article');
  const context = a.pdf_context || 'live';
  const resolved = a.resolved ? ' resolved' : '';
  const tag = tagKey(a.tag);
  card.className = className + resolved;
  card.dataset.aid = a.id;
  card.tabIndex = 0;
  card.innerHTML = `
    <span class="pdf-context">${contextLabel(context)}
      ${context !== loadedContext ? `<button data-action="origin">${UI.html('pdf.origin')}</button>` : ''}</span>
    <div class="annot-hdr">
      <span class="annot-hdr-left">
        <span class="annot-num tone-tabular${resolved}">#${num}</span>
        <span class="annot-tag">${tag ? UI.html(tag) : escapeHtml(a.tag)}</span>
        <span class="annot-pg tone-tabular">${UI.html('pdf.pageShort', {number:a.page})}</span>
      </span>
      <span class="annot-actions">
        <button class="annot-act-btn" data-action="resolve">${UI.html(a.resolved ? 'pdf.reopen' : 'pdf.resolve')}</button>
        <button class="annot-act-btn" data-action="edit">${UI.html('pdf.edit')}</button>
        <button class="annot-act-btn del" data-action="delete">${UI.html('pdf.delete')}</button>
      </span>
    </div>
    ${a.quote ? `<div class="annot-quote">“${escapeHtml(a.quote)}”</div>` : ''}
    <div class="annot-text">${escapeHtml(a.comment)}</div>
    <div class="annot-foot">
      <span>${a.section ? escapeHtml(a.section) : UI.html(kindLabels[a.kind])}</span>
      <span class="tone-tabular">${escapeHtml(a.updated_at)}</span>
    </div>`;
  card.onmouseenter = () => setActiveAnnot(a.id);
  card.onmouseleave = () => setActiveAnnot(null);
  card.onkeydown = e => { if (e.target === card && e.key === 'Enter') jumpToAnnot(a.id); };
  card.onclick = e => {
    switch (e.target.closest('[data-action]')?.dataset.action) {
      case 'origin': return openOriginal(context, a.id);
      case 'resolve': return toggleResolve(a);
      case 'edit': return openComposer({ ...a });
      case 'delete': return deleteAnnot(a);
      default: jumpToAnnot(a.id);
    }
  };
  return card;
}

function layoutMarginCards() {
  const rail = $('margin-rail');
  if (!rail.offsetWidth || !rail.querySelector('.margin-card')) return;
  const top = rail.getBoundingClientRect().top;
  const heights = [...rail.children].map(card => {
    const anchor = column.querySelector(`.annot-layer [data-aid="${CSS.escape(card.dataset.aid)}"]`);
    return { card, y: anchor ? anchor.getBoundingClientRect().top - top : 0,
      height: card.getBoundingClientRect().height };
  });
  let cursor = 0;
  for (const { card, y, height } of heights.sort((a,b) => a.y - b.y)) {
    const position = Math.max(y, cursor);
    card.style.top = position + 'px';
    cursor = position + height + 10;
  }
  rail.style.minHeight = cursor + 'px';
}

function renderDrawer() {
  const body = $('drawer-body');
  const cards = [];
  sortedAnnotations().forEach((a, i) => {
    if (FILTER_MODE === 'all' || !!a.resolved === (FILTER_MODE === 'resolved')) {
      cards.push(annotationCard(a, i + 1, 'drawer-card'));
    }
  });
  UI.set($('drawer-count'), 'pdf.noteCount', {count:cards.length});
  body.replaceChildren(...cards);
  if (!cards.length) body.innerHTML = UI.html('pdf.noMatches');
}

function buildSidebarNav(numPages) {
  const grid = document.getElementById('page-grid');
  grid.innerHTML = '';
  for (let p = 1; p <= numPages; p++) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'page-chip tone-tabular' + (p === 1 ? ' active' : '');
    btn.dataset.page = p;
    btn.innerHTML = UI.html('pdf.pageShort', {number:p});
    UI.attr(btn, 'aria-label', 'pdf.page', {number:p});
    btn.onclick = () => jumpToPage(p);
    grid.appendChild(btn);
  }
}

async function buildOutline(doc) {
  const items = [];
  const sections = {};
  async function walk(nodes, depth) {
    for (const n of nodes) {
      try {
        const dest = typeof n.dest === 'string' ? await doc.getDestination(n.dest) : n.dest;
        if (dest?.[0] != null) {
          const index = Number.isInteger(dest[0]) ? dest[0] : await doc.getPageIndex(dest[0]);
          items.push({ title: n.title, page: index + 1, sub: depth > 0 });
        }
      } catch { /* Skip external or malformed destinations. */ }
      if (n.items?.length) await walk(n.items, depth + 1);
    }
  }
  await walk(await doc.getOutline().catch(() => null) || [], 0);
  if (!items.length) {
    // Without hyperref, PDF.js may split a heading's number and title across runs.
    for (let p = 1; p <= doc.numPages && doc === PDF_DOC; p++) {
      const { items: runs } = await pageContent(pages[p - 1]);
      let line = '';
      let baseline, right, height = 0;
      function flush() {
        const title = line.replace(/\s+/g, ' ').trim()
          .replace(/^(\d+(?:\.\d+)*)(?=[A-Z\p{Script=Han}])/u, '$1 ');
        const english = /^(Abstract|[1-9]\d?(?:\.\d+)*\s+[A-Z][A-Za-z\s\-]{3,42}|References|Acknowledgments|Appendix)$/;
        const bilingual = /^(\u6458\u8981（Abstract）|[1-9](?:\.\d+)*\s+(?=.*\p{Script=Han}).{1,85})$/u;
        if (english.test(title) || (height > 11 && bilingual.test(title))) {
          items.push({ title, page: p, sub: /^\d+\./.test(title) });
        }
        line = '';
        height = 0;
      }
      for (const run of runs) {
        if (!run.transform) continue;
        const x = run.transform[4];
        if (!run.str.trim() && run.width > 14) {
          flush();
          continue;
        }
        if (Math.abs(baseline - run.transform[5]) > 2 || x - right > 14) flush();
        if (line && x - right > 2) line += ' ';
        baseline = run.transform[5];
        right = x + run.width;
        height = Math.max(height, run.height);
        line += run.str;
        if (run.hasEOL) flush();
      }
      flush();
    }
  }
  if (doc !== PDF_DOC) return;
  for (const item of items) sections[item.page] ||= item.title;
  for (let p = 1; p <= doc.numPages; p++) sections[p] ||= sections[p-1] || '';
  PAGE_SECTIONS = sections;
  $('outline-list').innerHTML = items.map(it => `
    <button class="outline-item${it.sub ? ' sub' : ''}" onclick="jumpToPage(${it.page})">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(it.title)}</span>
      <span class="outline-pg tone-tabular">${UI.html('pdf.pageShort', {number:it.page})}</span>
    </button>
  `).join('') || `<div class="sb-hint">${UI.html('pdf.noHeadings')}</div>`;
}

// The persistent anchor follows the top of the page card. Zoom and resize
// separately preserve the center of the PDF stage (readingPosition below).
const pageHash = /^#(?:p|page)=(-?\d+)$/i;
const readingInset = 24;
const pdfLine = () => pdfViewport().top + readingInset;
const fraction = n => Math.min(1, Math.max(0, n || 0));

// A short final page (especially at phone fit width) must be able to reach
// the reading line, or a link to it gets saved as the preceding page.
function fitLastPage(view) {
  const last = column.lastElementChild;
  if (!last?.dataset.page) return;
  const padding = parseFloat(getComputedStyle(column.parentElement).paddingBottom);
  const extra = view.height - readingInset - last.getBoundingClientRect().height - padding;
  last.style.marginBottom = Math.max(0, extra) + 'px';
}

function pdfPositionKeys() {
  const red = loadedContext.startsWith('redline:');
  return ['prs_pdf_pos:' + (red ? loadedContext : 'clean:' + loadedContext),
          'prs_pdf_pos:last:' + (red ? 'redline' : 'clean')];
}

let appliedPageHash = location.hash;
const flushPdfPosition = trackReadingPosition(() => {
  if (!PDF_DOC || pageObserver?.root !== observerRoot()) return;
  // A zoom scroll can arrive after the URL changes but before hashchange.
  // Let the pending page link take precedence over that intermediate scroll.
  if (pageHash.test(location.hash) && location.hash !== appliedPageHash) return;
  const line = pdfLine();
  const card = [...column.children].find(el => el.getBoundingClientRect().bottom > line)
    || column.lastElementChild;
  const rect = card.getBoundingClientRect();
  const page = Number(card.dataset.page);
  const width = scrollport.scrollWidth - scrollport.clientWidth;
  const value = JSON.stringify({page, ratio:fraction((line - rect.top) / rect.height),
    leftRatio:width > 0 ? fraction(scrollport.scrollLeft / width) : 0, ts:Date.now()});
  try {
    for (const key of pdfPositionKeys()) localStorage.setItem(key, value);
  } catch { /* The page link still works when storage is full. */ }
  const hash = '#p=' + page;
  if (location.hash !== hash && (!location.hash || pageHash.test(location.hash))) {
    history.replaceState(null, '', hash);
    appliedPageHash = hash;
  }
}, scrollport, window);

function restorePdfPosition() {
  appliedPageHash = location.hash;
  const explicit = pageHash.exec(appliedPageHash);
  const saved = pdfPositionKeys().map(readPosition).find(p => Number.isInteger(p?.page) && p.page > 0);
  const page = Math.max(1, Math.min(pages.length, explicit ? Number(explicit[1]) : saved?.page || 1));
  const same = saved?.page === page;
  const rect = column.children[page - 1].getBoundingClientRect();
  const top = pdfScrollY() + rect.top - pdfLine() + (same ? fraction(saved.ratio) * rect.height : 0);
  const left = same ? fraction(saved.leftRatio) * (scrollport.scrollWidth - scrollport.clientWidth) : 0;
  scrollPdfTo(left, top);
}

window.addEventListener('hashchange', () => {
  if (!restoringPosition && PDF_DOC && pageHash.test(location.hash)) restorePdfPosition();
});

function readingPosition() {
  if (!column.firstElementChild?.dataset.page) return null;
  const { middle } = pdfViewport();
  const card = [...column.children].find(el => el.getBoundingClientRect().bottom > middle) || column.lastElementChild;
  const rect = card.lastElementChild.getBoundingClientRect();
  return { page: Number(card.dataset.page), offset: (middle - rect.top) / rect.height,
    atTop: pdfScrollY() <= 0, left: scrollport.scrollLeft };
}

const observerRoot = () => phone.matches ? null : scrollport;
let lastPosition;
function updateCurrentPage() {
  // A media query change may reset the old scroller before resizeView runs.
  if (pageObserver && pageObserver.root !== observerRoot()) return;
  const pos = readingPosition();
  if (!pos) return;
  lastPosition = pos;
  if ($('cur-page-lbl').textContent !== UI.t('pdf.pageShort', {number:pos.page})) {
    $('cur-page-lbl').innerHTML = UI.html('pdf.pageShort', {number:pos.page});
  }
  document.querySelectorAll('.page-chip').forEach(c => c.classList.toggle('active', Number(c.dataset.page) === pos.page));
}

let scrollFrame;
function onPdfScroll() {
  if (!touchUI()) hideSelBubble();
  if (!scrollFrame) scrollFrame = requestAnimationFrame(() => {
    scrollFrame = null;
    updateCurrentPage();
  });
}
scrollport.addEventListener('scroll', onPdfScroll, { passive: true });
window.addEventListener('scroll', onPdfScroll, { passive: true });

// Reserve every page immediately for instant navigation and stable rail anchors.
// Only retain HiDPI bitmaps near the viewport, including during a rapid zoom.
const renders = new Map();
function releasePage(stage) {
  const job = renders.get(stage);
  if (!job) return;
  renders.delete(stage);
  job.task?.cancel();
  cancelPdfText(job);
  job.canvas.remove();
  job.canvas.width = job.canvas.height = 0;
  job.layer.remove();
  stage.querySelector('.hl-layer')?.remove();
  stage.querySelector('.page-error')?.remove();
  delete stage.dataset.rendered;
}

@@LAYERCLIENT@@

async function paintPage(stage) {
  if (renders.has(stage)) return;
  const page = pages[Number(stage.dataset.page) - 1];
  const viewport = page.getViewport({ scale: CURRENT_SCALE });
  const canvas = document.createElement('canvas');
  const layer = document.createElement('div');
  layer.className = 'textLayer';
  const job = { canvas, layer };
  renders.set(stage, job);
  try {
    const dpr = Math.min(renderDpr, Math.sqrt(16000000 / (viewport.width * viewport.height)));
    canvas.width = Math.round(viewport.width * dpr);
    canvas.height = Math.round(viewport.height * dpr);
    stage.prepend(canvas, layer);
    // DPR only affects the backing store. CSS, text and annotation geometry
    // always use the same unscaled viewport in logical pixels.
    const transform = [canvas.width / viewport.width, 0, 0, canvas.height / viewport.height, 0, 0];
    job.task = page.render({ canvasContext: canvas.getContext('2d'), viewport, transform });
    await job.task.promise;
    if (renders.get(stage) !== job) return;
    job.task = null;
    await renderPdfText(pdfjsLib, job, page, viewport, layer);
    if (renders.get(stage) !== job) return;
    stage.dataset.rendered = 'true';
  } catch (err) {
    if (renders.get(stage) !== job) return;
    const error = document.createElement('div');
    error.className = 'page-error';
    UI.set(error, 'pdf.pageError', {error:err.message});
    stage.appendChild(error);
  }
}

function renderAllPages(anchor = null, restore = false, saved = null) {
  const pos = saved || (pageObserver && pageObserver.root !== observerRoot() ? lastPosition : readingPosition());
  const generation = ++viewGeneration;
  pageObserver?.disconnect();
  for (const stage of renders.keys()) releasePage(stage);
  drawing?.();
  hideSelBubble();
  CURRENT_SCALE = computeScale();
  renderDpr = window.devicePixelRatio || 1;
  const cards = pages.map((page, i) => {
    const p = i + 1;
    const viewport = page.getViewport({ scale: CURRENT_SCALE });
    const card = document.createElement('section');
    card.className = 'pdf-page-card';
    card.dataset.page = p;
    card.innerHTML = `
      <div class="pdf-page-hdr">
        <span class="pdf-page-hdr-left tone-tabular">${UI.html('pdf.pageNumber', {page:p,total:pages.length})}</span>
        <button class="tone-btn" style="height:24px;font-size:11.5px;padding:0 8px;" onclick="openPageNote(${p})">${UI.html('pdf.addPage')}</button>
      </div>
      <div class="pdf-page-stage" data-page="${p}"><div class="annot-layer"></div></div>`;
    const stage = card.lastElementChild;
    stage.style.width = viewport.width + 'px';
    stage.style.height = viewport.height + 'px';
    stage.style.setProperty('--scale-factor', String(viewport.scale));
    attachBoxDrawer(stage, p);
    return card;
  });
  column.replaceChildren(...cards);
  renderAllAnnotations();
  const view = pdfViewport();
  fitLastPage(view);
  if (anchor) {
    const stage = cards[anchor.page - 1].lastElementChild;
    const rect = stage.getBoundingClientRect();
    scrollPdfTo(scrollport.scrollLeft + rect.left + anchor.x * rect.width - view.left - view.width / 2,
      pdfScrollY() + rect.top + anchor.y * rect.height - anchor.clientY);
  } else if (restore) {
    restorePdfPosition();
  } else if (pos) {
    const rect = cards[Math.min(pos.page, pages.length) - 1].lastElementChild.getBoundingClientRect();
    scrollPdfTo(pos.left, pos.atTop ? 0 : pdfScrollY() + rect.top + rect.height * pos.offset - view.middle);
  }
  pageObserver = new IntersectionObserver(entries => {
    if (generation !== viewGeneration) return;
    for (const entry of entries) {
      if (entry.isIntersecting) paintPage(entry.target);
      else releasePage(entry.target);
    }
  }, { root: observerRoot(), rootMargin: '850px 0px' });
  // Start the visible bitmaps now, before the observer's first asynchronous delivery.
  const bottom = view.top + view.height;
  for (const card of cards) {
    const stage = card.lastElementChild;
    pageObserver.observe(stage);
    if (restore) {
      const rect = card.getBoundingClientRect();
      if (rect.bottom > view.top && rect.top < bottom) paintPage(stage);
    }
  }
  updateCurrentPage();
}

const ver = $('pdf-ver'), base = $('pdf-base'), target = $('pdf-target');
const statusBox = $('pdf-status'), rebuild = $('btn-rebuild');
const canCompile = @@LIVEBUILD@@ && @@HASSOURCE@@;
let pdfMode = 'clean', loadNumber = 0, statusTimer, compiling = false;

function syncControls() {
  const red = pdfMode === 'redline';
  $('clean-controls').hidden = red;
  $('redline-controls').hidden = !red;
  for (const mode of ['clean','redline']) {
    const button = $('mode-' + mode);
    button.dataset.active = mode === pdfMode;
    button.setAttribute('aria-pressed', button.dataset.active);
  }
  for (const select of [ver, base, target]) select.title = select.selectedOptions[0]?.title || '';
  rebuild.disabled = red || ver.value !== 'live' || !canCompile || compiling;
  $('clean-hint').hidden = red;
  $('redline-hint').hidden = !red;
}

function pdfOption(v) {
  const option = new Option(v.id, v.id);
  if (v.id === 'live') {
    UI.set(option, 'pdf.live');
    UI.attr(option, 'title', 'pdf.live');
  } else {
    const key = {initial:'firstTexSnapshot',snapshot:'texSnapshot'}[v.default_label];
    const args = {version:v.id};
    if (key && v.label === UI.t(key,args,'en')) UI.attr(option, 'title', key, args);
    else option.title = v.label || v.id;
  }
  return option;
}

async function initVersions() {
  const query = new URLSearchParams(location.search);
  let versions = [{id:'live'}];
  if (@@HASSOURCE@@) {
    const response = await fetch('/api/en/versions');
    if (!response.ok) throw new Error((await response.json()).error);
    versions = await response.json();
  }
  const ids = versions.map(v => v.id);
  const changed = !query.has('base') && !query.has('target') && versions.at(-1).differs_from_latest;
  const [from, to] = changed ? ids.slice(-2) : ids.length > 2 ? ids.slice(-3, -1) : [ids[0], 'live'];
  for (const select of [ver, base, target]) {
    for (const v of versions.slice().reverse()) select.add(pdfOption(v));
  }
  for (const [select, key, fallback] of [[ver,'ver','live'],[base,'base',from],[target,'target',to]]) {
    const value = query.get(key) || fallback;
    if (!ids.includes(value)) throw pdfError('pdf.versionError', {version:value});
    select.value = value;
    select.onchange = () => loadPdfDocument();
  }
  $('mode-redline').disabled = !@@HASSOURCE@@;
  $('pdf-snapshot').disabled = !@@HASSOURCE@@;
  for (const mode of ['clean','redline']) {
    $('mode-' + mode).onclick = () => {
      if (mode === pdfMode) return;
      pdfMode = mode;
      loadPdfDocument();
    };
  }
  $('btn-redline').onclick = () => loadPdfDocument(true);
  $('pdf-snapshot').onclick = async e => {
    const current = loadNumber;
    const saved = await saveSnapshot(e.currentTarget);
    if (!saved) return;
    for (const select of [ver, base, target]) {
      select.add(pdfOption(saved), 1);
    }
    pdfToast(saved.files_sha256['main.pdf'] ? 'pdf.snapshotSaved' : 'pdf.snapshotNoPdf', {id:saved.id});
    if (current !== loadNumber) return;
    const latest = ver.options[2]?.value || saved.id;
    base.value = latest;
    target.value = latest === saved.id ? 'live' : saved.id;
    if (pdfMode === 'clean' && saved.files_sha256['main.pdf']) {
      ver.value = saved.id;
      await loadPdfDocument();
    }
  };
  rebuild.onclick = rebuildPdf;
  pdfMode = @@HASSOURCE@@ && query.get('mode') === 'redline' ? 'redline' : 'clean';
}

async function openOriginal(context, id) {
  const red = /^redline:([\w-]+)->([\w-]+)$/.exec(context);
  const refs = red ? [[base,red[1]],[target,red[2]]] : [[ver,context]];
  if (refs.some(([select,value]) => ![...select.options].some(o => o.value === value))) {
    return pdfToast('pdf.noOriginal');
  }
  toggleDrawer(false);
  for (const [select, value] of refs) select.value = value;
  pdfMode = red ? 'redline' : 'clean';
  if (await loadPdfDocument(false, id)) jumpToAnnot(id);
}

function showPdfError(key, log) {
  highlights.stop();
  $('hl-pill').disabled=true;
  pageObserver?.disconnect();
  pageObserver = lastPosition = null;
  ++viewGeneration;
  for (const stage of renders.keys()) releasePage(stage);
  drawing?.();
  hideSelBubble();
  PDF_DOC?.destroy();
  PDF_DOC = null;
  pages = [];
  buildSidebarNav(0);
  $('outline-list').replaceChildren();
  $('meta-pages').textContent = $('meta-mtime').textContent = $('cur-page-lbl').textContent = '—';
  column.innerHTML = '<div class="empty-pdf"><h3></h3></div>';
  const box = column.firstElementChild;
  UI.set(box.querySelector('h3'), key);
  if (log) {
    const pre = document.createElement('pre');
    pre.textContent = log;
    box.append(pre);
  }
  renderAllAnnotations();
}

async function loadPdfDocument(force = false, annotationId = null, editedPosition = null) {
  // Leave the current document readable while compiling. Its annotations keep
  // their original context until the replacement PDF and every page are ready.
  const number = ++loadNumber;
  const red = pdfMode === 'redline';
  const params = red ? {mode:pdfMode, base:base.value, target:target.value} : {mode:pdfMode, ver:ver.value};
  const context = red ? 'redline:' + params.base + '->' + params.target : params.ver;
  const query = new URLSearchParams(params);
  const url = '/api/pdf/file?' + query;
  // Keep incoming deep links on boot. A page hash from the previous version
  // must not override the new version's own position.
  const switching = PDF_DOC && context !== loadedContext;
  if (switching) {
    flushPdfPosition();
    restoringPosition = true;
  }
  const hash = switching && pageHash.test(location.hash) ? '' : location.hash;
  const address = new URLSearchParams(location.search);
  for (const key of ['mode', 'base', 'target', 'ver']) address.delete(key);
  for (const [key, value] of query) address.set(key, value);
  history.replaceState(history.state, '', '/pdf?' + address + hash);
  syncControls();
  $('btn-redline').disabled = red;
  $('pdf-download').removeAttribute('href');
  clearTimeout(statusTimer);
  statusBox.hidden = true;
  statusTimer = setTimeout(() => {
    UI.set(statusBox, red ? 'pdf.buildingRedline' : 'pdf.loading');
    statusBox.hidden = false;
  }, 160);
  let task;
  try {
    const response = red ? await fetch('/api/pdf/redline', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({base:params.base,target:params.target,force})
    }) : await fetch('/api/pdf/meta?' + query);
    const meta = await response.json();
    if (number !== loadNumber) return;
    $('meta-version').innerHTML = red ? versionHtml(params.base) + ' → ' + versionHtml(params.target) : versionHtml(params.ver);
    if (!response.ok || meta.ok === false) {
      if (editedPosition) return meta.log || meta.error || UI.t('pdfEdit.reload');
      showPdfError('pdf.metaError', [meta.error, meta.log].filter(Boolean).join('\n'));
      return;
    }
    if (!red && !meta.exists) {
      if (editedPosition) return UI.t('pdfEdit.reload');
      showPdfError(meta.can_rebuild ? 'pdf.buildHint' : 'pdf.noPdf');
      return;
    }
    clearTimeout(statusTimer);
    UI.set(statusBox, 'pdf.loading');
    task = pdfjsLib.getDocument({
      url: url + '&t=' + meta.mtime,
      cMapUrl: '/assets/pdfjs/cmaps/', cMapPacked: true,
      standardFontDataUrl: '/assets/pdfjs/standard_fonts/',
      isEvalSupported: false, stopAtErrors: true
    });
    const doc = await task.promise;
    const next = await Promise.all(Array.from({length:doc.numPages}, (_,i) => doc.getPage(i+1)));
    if (number !== loadNumber) return;
    const old = PDF_DOC;
    PDF_DOC = doc;
    task = null;
    pages = next;
    loadedContext = context;
    PAGE_SECTIONS = {};
    const guard=meta.highlight_revision && (!meta.pages || meta.pages===doc.numPages) ?
      {expected_pdf:meta.highlight_revision} : null;
    const fingerprint=meta.highlight_revision || [context,meta.mtime,meta.size_bytes,doc.fingerprints[0]].join(':');
    highlights.load(next,fingerprint,guard,red || params.ver==='live' || params.ver===ver.options[1]?.value);
    $('pdf-download').href = url + '&download=1';
    $('meta-pages').textContent = doc.numPages;
    $('meta-mtime').textContent = meta.mtime_str || new Date(meta.mtime*1000).toLocaleString(UI.lang,{hour12:false});
    buildSidebarNav(doc.numPages);
    renderAllPages(null, (!old || switching) && !annotationId, editedPosition);
    restoringPosition = false;
    $('outline-list').innerHTML = UI.html('pdf.outlineLoading');
    buildOutline(doc).catch(() => {
      if (doc === PDF_DOC) $('outline-list').innerHTML = UI.html('pdf.outlineError');
    });
    if (old) await old.destroy();
    return number === loadNumber;
  } catch (err) {
    if (editedPosition) return err.message;
    if (number === loadNumber) showPdfError('pdf.loadError', err.message);
  } finally {
    if (number === loadNumber) {
      clearTimeout(statusTimer);
      statusBox.hidden = true;
      $('btn-redline').disabled = false;
    }
    if (task) await task.destroy();
  }
}

const pdfEditable=()=>canCompile && !compiling && (loadedContext==='live' ||
  loadedContext.startsWith('redline:') || loadedContext===ver.options[1]?.value);
const highlights=pdfHighlights({
  root:column,api:'/api/pdf/highlights',notify:pdfToast,section:p=>PAGE_SECTIONS[p]||'',
  enabled:()=>TOOL_MODE==='text' && !drawing && !PENDING_DRAFT,
  edit:()=>pdfEditable() && editPdfText
});
const editPdfText = bindPdfEditing(column,{
  api:'/api/pdf', submit:data=>postEdit(data,data.expected_etag,true),
  enabled:()=>TOOL_MODE==='text' && !drawing && !PENDING_DRAFT && !compiling &&
    loadedContext===(pdfMode==='redline' ? 'redline:'+base.value+'->'+target.value : ver.value),
  context:page=>({section:PAGE_SECTIONS[page] || '', mode:pdfMode,
    ver:ver.value,base:base.value,target:target.value}),
  notify:pdfToast, dismiss:hideSelBubble, capture:readingPosition,
  reload:async position=>{
    const loaded=await loadPdfDocument(false,null,position);
    return loaded===true ? null : loaded || UI.t('pdfEdit.reload');
  }
});

async function rebuildPdf() {
  if (rebuild.disabled) return;
  compiling = rebuild.disabled = true;
  UI.set(rebuild, 'pdf.building');
  try {
    const r = await fetch('/api/pdf/rebuild', {method:'POST'});
    const res = await r.json();
    if (res.ok) {
      pdfToast('pdf.built', {pages:res.meta?.pages || '?', overfull:res.overfull_hbox});
      if (pdfMode === 'clean' && ver.value === 'live') await loadPdfDocument();
    } else {
      alert(UI.t('pdf.buildError') + '\n' + (res.error || '') + '\n\n' + (res.log || ''));
    }
  } catch (e) {
    pdfToast('pdf.buildRequestError', {error:String(e)});
  } finally {
    compiling = false;
    UI.set(rebuild, 'pdf.rebuild');
    syncControls();
  }
}

document.addEventListener('keydown', (e) => {
  if (e.isComposing) return;
  if (e.key === 'Escape') {
    if (PENDING_DRAFT) return closeComposer();
    drawing?.();
    toggleDrawer(false);
    hideSelBubble();
  }
  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && document.getElementById('modal-bg').classList.contains('open')) {
    e.preventDefault();
    submitNote();
  }
});

let resizeTimer;
function resizeView() {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    if (pages.length && (pageObserver?.root !== observerRoot() ||
        devicePixelRatio !== renderDpr || Math.abs(computeScale() - CURRENT_SCALE) > 0.0001)) {
      renderAllPages();
    } else {
      fitLastPage(pdfViewport());
      layoutMarginCards();
      updateCurrentPage();
    }
  }, 120);
}
new ResizeObserver(resizeView).observe(scrollport);
phone.addEventListener('change', resizeView);
window.addEventListener('resize', resizeView);
document.fonts.ready.then(layoutMarginCards);

// Keep the PDF canvas, selection, scroll position and open draft intact.
UI.onChange(() => {
  syncControls();
  layoutMarginCards();
});
mobileControls(true);
setupMousePan();
setZoom(ZOOM_MODE);
try {
  await Promise.all([loadAnnotations(), initVersions()]);
  await loadPdfDocument();
} catch (err) {
  column.innerHTML = `<div class="empty-pdf"><h3>${UI.html('pdf.workspaceError')}</h3>
    ${err.key ? UI.html(err.key, err.args) : escapeHtml(String(err))}</div>`;
}
</script>
</body>
</html>'''


def render_pr_html(pr_id=None, unavailable=None, *, query=None, accept_language=""):
    cfg = load_config()
    labels = tab_labels(cfg)
    route = unavailable or "/prs"
    fields = {
        "TITLE": html.escape(cfg.get("title") or "Paper Review Studio"),
        "LABEL": labels[TAB_ROUTES[route]], "EMBLEM": TONE_EMBLEM, "SWITCH": studio_switch(route, labels),
        "STYLE": SWITCH_STYLE + PR_STYLE + EDIT_PANEL_STYLE + PDF_LAYER_STYLE,
        "SYNC": THEME_SYNC + BADGE_CLIENT,
        "LANG": ui_i18n.BUTTON, "SUN": ICON_SUN, "MOON": ICON_MOON, "ID": json.dumps(pr_id),
        "PDF": html.escape(PDF_PATH.name if PDF_PATH else "main.pdf"),
        "WORKSPACE": hashlib.sha256(os.fsencode(Path(WORKSPACE).resolve())).hexdigest()[:16],
        "CLIENT": POSITION_CLIENT + EDIT_SURFACES + PDF_LAYER_CLIENT + PR_CLIENT if not unavailable else "",
        "EDITOR": (EDIT_TEMPLATE + '<div id="sel-bubble" class="pr-selection" hidden></div>') if pr_id else "",
        "CONTENT": ('<section class="box pad" data-i18n="pr.unavailable"></section>'
                    if unavailable else '<div class="quiet" data-i18n="pr.loading"></div>'),
    }
    page = re.sub(r"@@([A-Z]+)@@", lambda match: fields[match[1]], PR_HTML)
    return ui_i18n.render(page, cfg, query, accept_language)


PR_HTML = r'''<!doctype html>
<html lang="zh-CN" data-tone-mode="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>@@TITLE@@ · @@LABEL@@</title>
<link rel="icon" href="/favicon.svg">
<link rel="stylesheet" href="/assets/katex/katex.min.css">
<script>
history.scrollRestoration = 'manual';
try {
  const root = document.documentElement;
  root.dataset.toneMode = localStorage.getItem('tone_review_mode') || (matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light');
  root.dataset.toneAccent = localStorage.getItem('tone_review_accent') || 'obsidian';
} catch {}
</script>
<style>@@STYLE@@</style>
</head>
<body>
<header class="topbar">
  <div class="row brand">@@EMBLEM@@<strong>@@TITLE@@</strong></div>
  <button id="drawer" data-i18n-aria-label="pr.drawer" aria-expanded="false" hidden>☰</button>
  @@SWITCH@@
  @@LANG@@
  <button id="theme" data-i18n-aria-label="pr.theme">@@SUN@@@@MOON@@</button>
</header>
<main id="app" data-pdf="@@PDF@@" data-workspace="@@WORKSPACE@@">@@CONTENT@@</main>
<div id="shade" hidden></div>
<dialog id="panel" aria-labelledby="panel-title"></dialog>
@@EDITOR@@
<div id="toast" role="status" hidden></div>
<script src="/assets/katex/katex.min.js"></script>
<script src="/assets/katex/auto-render.min.js"></script>
<script type="module">
const id = @@ID@@;
function syncThemeUI() {
  UI.attr(document.querySelector('#theme'),'title',document.documentElement.dataset.toneMode==='dark'?'pr.light':'pr.dark');
}
document.querySelector('#theme').onclick = () => {
  const root = document.documentElement;
  root.dataset.toneMode = root.dataset.toneMode==='dark'?'light':'dark';
  try { localStorage.setItem('tone_review_mode',root.dataset.toneMode); } catch {}
  syncThemeUI();
};
syncThemeUI();
@@SYNC@@
@@CLIENT@@
</script>
</body>
</html>'''


PR_STYLE = """
:root {
  --bar-height:60px; --tabs-height:42px;
  --bg:#f8f8f6; --surface:#fff; --ink:#21211f; --muted:#686863; --edge:#deded8; --soft:#f2f2ee;
  --green:#126644; --red:#af2938; --amber:#875104; --purple:#7743b7; --blue:#245a9e;
  --tone-bg-surface:var(--surface); --tone-ink:var(--ink); --tone-ink-muted:var(--muted);
  --tone-accent:var(--green); --tone-border-strong:var(--edge); --tone-rail:var(--soft);
  --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
  --tone-font-mono:var(--mono); --tone-font-sans:system-ui,sans-serif; --tone-ink-secondary:var(--muted);
  --tone-border-control:var(--edge); --tone-bg-input:var(--bg); --tone-bg-subtle:var(--soft);
  --tone-danger-ink:var(--red);
}
:root[data-tone-mode=dark] {
  color-scheme:dark; --bg:#171716; --surface:#20201e; --ink:#f0f0eb; --muted:#b2b2aa; --edge:#3c3c38;
  --soft:#2b2b28; --green:#78daa8; --red:#ff9095; --amber:#ffc167; --purple:#c7a0ff; --blue:#94c4ff;
}
* { box-sizing:border-box }
[hidden], [data-tone-mode=dark] #theme svg+svg, [data-tone-mode=light] #theme svg:first-child { display:none!important }
body { margin:0; background:var(--bg); color:var(--ink); font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  overflow-wrap:anywhere; -webkit-text-size-adjust:100% }
:is(button,input,textarea,select) { font:inherit; color:inherit; accent-color:var(--green) }
input:not([type=checkbox],[type=radio]), textarea, select, button, a.tone-btn {
  background:var(--surface); border:1px solid var(--edge); border-radius:8px; padding:5px 11px; min-height:34px; max-width:100% }
input:is([type=checkbox],[type=radio]) { width:16px; height:16px; margin:0; vertical-align:middle; flex:none }
textarea { width:100%; resize:vertical; display:block; margin:10px 0 }
button, summary, label, input:is([type=checkbox],[type=radio]) { cursor:pointer }
button, a.tone-btn { font-weight:550; font-size:13px; touch-action:manipulation }
button:disabled { opacity:.5; cursor:default }
button:hover:enabled, button[aria-pressed=true], .file-link:hover, a.tone-btn:hover { background:var(--soft) }
button[aria-pressed=true] { border-color:var(--muted) }
button.primary { background:#18774c; color:white; border-color:#14613f }
button.primary:hover:enabled { background:#105d3b }
button.request { background:color-mix(in srgb,var(--amber) 10%,var(--surface)); color:var(--amber) }
button.flat { border-color:transparent; background:transparent; padding:3px 6px }
a { text-decoration:none; color:var(--blue) }
a:hover { text-decoration:underline }
a.tone-btn { display:inline-flex; align-items:center; color:var(--ink); text-decoration:none }
h1,h2,h3,p { margin:0 }
h1 { font-size:clamp(22px,2.2vw,32px); letter-spacing:-.03em; line-height:1.3 }
h2 { font-size:17px } h3 { font-size:15px }
pre,code { font:12.5px/1.6 var(--mono) }
pre { white-space:pre-wrap; overflow-wrap:anywhere; max-height:340px; overflow:auto; background:var(--soft); padding:12px; border-radius:7px }
.row { display:flex; align-items:center; flex-wrap:wrap; gap:8px }
.row>* { min-width:0 }
.push { margin-left:auto }
.topbar { height:var(--bar-height); position:sticky; top:0; z-index:12; background:var(--surface); border-bottom:1px solid var(--edge);
  display:flex; align-items:center; gap:14px; padding:0 clamp(16px,4vw,64px) }
.topbar .studio-switch { width:min(355px,60vw); margin:0 0 0 auto }
.topbar button:not(.lang-toggle) { display:grid; place-items:center; width:36px; height:36px; padding:0 }
.brand { min-width:0; flex-wrap:nowrap }
.brand strong { overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
#drawer { display:none }
main { max-width:1320px; margin:26px auto; padding:0 26px 80px }
main.list { max-width:1080px }
.quiet, .meta { color:var(--muted) }
.meta { font-size:13px }
.box,dialog { background:var(--surface); border:1px solid var(--edge); border-radius:12px; color:inherit }
.pad { padding:18px }
.gap { margin-top:14px }
.good,.open { color:var(--green) } .bad { color:var(--red) } .warn,.changes_requested { color:var(--amber) }
.merged { color:var(--purple) } .info { color:var(--blue) } .closed { color:var(--muted) }
.chip,.notice { background:color-mix(in srgb,currentColor 9%,var(--surface)); border-radius:8px }
.chip { font-size:12px; font-weight:600; padding:2px 8px; border-radius:20px; display:inline-block; vertical-align:middle }
.notice { padding:12px 14px; font-size:13px }
.notice pre { color:var(--ink) }
.stat { font:600 12px var(--mono); white-space:nowrap }
.filters { margin:22px 0 14px }
.filters button { border-radius:25px }
.filters button[aria-pressed=true] { background:var(--ink); color:var(--surface) }
#search { flex:1; max-width:320px; margin-left:auto; min-width:180px }
#rows article { padding:18px 20px; display:flex; align-items:baseline; gap:14px }
#rows article+article { border-top:1px solid var(--edge) }
#rows article:hover { background:color-mix(in srgb,var(--soft) 45%,transparent) }
#rows h2 a { color:var(--ink) }
#rows h2 a:hover { color:var(--blue) }
#rows article>div { min-width:0 }
#rows .meta { margin-top:6px }
.empty { padding:52px 16px; text-align:center }
.heading { margin:12px 0 }
.history { font-size:13px; margin:6px 0 }
.history li { margin-top:5px }
.summary { padding:16px 20px }
.summary>div { max-height:250px; overflow:auto; margin-top:6px }
.summary :is(ul,ol,p,h2,h3) { margin:4px 0 }
.summary code, .md-code { background:var(--soft); padding:2px 4px; border-radius:4px }
.tabs { display:flex; gap:18px; border-bottom:1px solid var(--edge); margin:18px 0;
  position:sticky; top:var(--bar-height); height:var(--tabs-height); z-index:5; background:var(--bg) }
.tabs button { border:0; background:none!important; border-bottom:2px solid transparent; border-radius:0;
  color:var(--muted); padding:9px 3px }
.tabs button[aria-pressed=true] { color:var(--ink); border-bottom-color:var(--green) }
.layout { display:grid; grid-template-columns:260px minmax(0,1fr); gap:18px; align-items:start }
.tree { position:sticky; top:calc(var(--bar-height) + var(--tabs-height) + 14px); padding:10px;
  max-height:calc(100dvh - var(--bar-height) - var(--tabs-height) - 40px); overflow:auto }
.tree .row { padding:5px; gap:6px; flex-wrap:nowrap }
.file-link { display:flex; align-items:center; flex:1; gap:6px; padding:5px; border:none; font-size:12px; text-align:left }
.file-link .path { flex:1 }
.dot { width:7px; height:7px; border-radius:50%; background:currentColor; flex:none }
.tools { position:sticky; top:calc(var(--bar-height) + var(--tabs-height)); z-index:4; background:var(--bg); padding:8px 0; gap:5px }
.files { min-width:0 }
.card { margin:10px 0 20px; scroll-margin-top:160px }
.card-head { background:var(--soft); padding:9px 12px; border-radius:12px; gap:7px }
.card-head [data-do=fold] { text-align:left; flex:1; border-color:transparent; background:transparent; padding:3px; font:600 13px/1.5 var(--mono) }
.card-head .file-edit { color:var(--blue); font-size:12px }
.card .edit-panel { margin:10px; border-color:var(--green); scroll-margin-top:180px }
.card .edit-panel.full textarea { min-height:36dvh }
.edit-panel .edit-note { width:100%; margin:0 0 10px }
.card .edit-error { scroll-margin-top:180px }
.edit-foot { justify-content:flex-end }
.tabs .stale { margin-left:5px; color:var(--amber); font-size:11px }
.card-body { border-top:1px solid var(--edge) }
.card-body>.notice { margin:10px }
.anchor { scroll-margin-top:165px }
.anchor.current { outline:2px solid var(--blue); outline-offset:-2px }
.block { padding:12px 14px; border-bottom:1px solid var(--edge) }
.block .line-label { font-size:12px; color:var(--muted); margin-bottom:3px }
.block .line-label button { min-height:28px; color:var(--blue) }
@media (hover:hover) {
  .block:not(:hover) .edit-trigger:not(:focus-visible) { opacity:0; }
}
#sel-bubble { position:fixed; z-index:15; box-shadow:0 2px 10px #0002; color:var(--blue) }
.split { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:22px }
.prose { font:16px/1.75 Georgia,"Songti SC",serif; min-width:0; overflow:auto }
.prose :is(h1,h2,h3,.md-h1,.md-h2,.md-h3) { font:600 1.15em/1.6 system-ui }
.prose table { border-collapse:collapse; font-size:14px }
.prose :is(th,td) { padding:5px 9px; border:1px solid var(--edge) }
.prose .katex-display { overflow:auto hidden }
ins,del { text-decoration:none; border-radius:3px }
ins { background:color-mix(in srgb,var(--green) 24%,transparent) }
del { background:color-mix(in srgb,var(--red) 23%,transparent); text-decoration:line-through }
.hunk { background:color-mix(in srgb,var(--blue) 9%,transparent); color:var(--blue); font:12px/2 var(--mono); padding:2px 16px }
.line { display:grid; grid-template-columns:4em 4em 30px 1.5em minmax(0,1fr); align-items:start; font:12px/24px var(--mono); padding:0 5px }
.line.add { background:color-mix(in srgb,var(--green) 10%,transparent) }
.line.del { background:color-mix(in srgb,var(--red) 10%,transparent) }
.line code { white-space:pre-wrap; font:inherit }
.line button { min-height:22px; padding:0; width:24px; color:var(--blue); line-height:20px; font-size:16px }
.thread,.composer { margin:10px; padding:12px; border:1px solid var(--edge); border-left:3px solid var(--blue); border-radius:8px }
.thread.resolved { border-left-color:var(--edge); color:var(--muted) }
.thread p, .thread blockquote { margin:6px 0; white-space:pre-wrap }
.thread blockquote { padding-left:10px; border-left:2px solid var(--edge); color:var(--muted); max-height:80px; overflow:auto }
dialog { width:min(540px,94vw); padding:22px; max-height:88dvh; overflow:auto }
dialog::backdrop,#shade { background:#1118 }
dialog label { display:block; padding:6px 0 }
dialog input[type=text] { width:100% }
#toast { position:fixed; z-index:50; bottom:20px; left:50%; transform:translateX(-50%); background:var(--ink);
  color:var(--surface); padding:10px 18px; border-radius:12px; max-width:90vw }
.pdf-actions { flex:1 0 auto; max-width:100%; white-space:nowrap }
.pdf-port { width:100%; overflow:auto; background:var(--soft); border-radius:10px; touch-action:pan-x pan-y pinch-zoom }
.sheet { margin:12px auto; background:white; box-shadow:0 1px 4px #0002 }
@media(max-width:960px) {
  .layout { grid-template-columns:210px minmax(0,1fr); gap:10px }
  .tree { padding:4px }
  .tabs small { display:none }
}
@media(max-width:720px) {
  :root { --bar-height:52px; --tabs-height:40px }
  .brand { display:none }
  .topbar { height:var(--bar-height); gap:6px; padding:0 8px; flex-wrap:nowrap }
  .topbar .studio-switch { flex:1; min-width:0; width:auto }
  .topbar .studio-switch a { height:36px; font-size:11px }
  .topbar .studio-switch { grid-template-columns:1.6fr 1fr .73fr 1fr; margin:0 }
  .topbar :is(#drawer,#theme) { width:32px; flex:none }
  .topbar .lang-toggle { flex:none }
  #drawer { display:grid; font-size:18px }
  main { margin:14px auto; padding:0 10px 55px }
  :is(input:not([type=checkbox],[type=radio]),textarea,select) { font-size:16px }
  button { min-height:36px }
  .layout { display:block }
  .tree { display:none; position:fixed; z-index:32; inset:0 auto 0 0; width:min(340px,88vw); max-height:100dvh; padding:12px }
  body.drawer-open { overflow:hidden }
  .drawer-open .tree { display:block }
  #shade { position:fixed; z-index:31; inset:0 }
  .tools { gap:4px }
  .tools :is(button,select,.tone-btn),.filters button { padding:5px 7px; font-size:12px }
  #build-result .tools button { flex:auto }
  .pdf-actions { flex-basis:100% }
  .pdf-actions a { display:inline-flex; align-items:center; min-height:36px }
  .filters,.tabs { gap:6px; margin:12px 0 }
  .filters { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)) }
  .filters #search { grid-column:1/-1 }
  .tabs button { flex:1; font-size:12px }
  #search { order:-1; max-width:none; width:100%; flex-basis:100%; margin-bottom:6px }
  #rows article { display:block; padding:14px }
  #rows article>div { margin-top:6px }
  .decision { gap:5px; padding:10px }
  .decision button { padding:5px 8px; font-size:12px }
  .line { grid-template-columns:2.6em 2.6em 32px 1em minmax(0,1fr); font-size:11px; line-height:32px }
  .line button { min-height:30px; width:28px }
  .pad,.summary { padding:12px }
  .card-head { padding:7px; gap:4px }
  .card-head [data-do=fold] { flex-basis:65% }
  .card .edit-panel { margin:6px }
  .card .edit-panel.full :is(textarea,.edit-mirror) { font-size:16px; max-height:38dvh }
  .card .edit-panel .edit-mirror { max-height:none }
  .card :is(.edit-panel button,.edit-note,.file-edit,.edit-trigger,.resolve-edit) { min-height:44px }
  .card .edit-foot button { flex:auto }
  .card .full #edit-build { flex-basis:100% }
  #sel-bubble { min-height:44px; }
  .tabs .stale { font-size:0 }
  .tabs .stale::after { content:'•'; font-size:11px }
  .block { padding:9px }
}
"""


# Keep large diff payloads and JSON parsing off the UI thread. The worker
# reports HTTP preconditions (409/412/422) to the caller with their full body.
PR_WORKER = br"""
self.onmessage = async ({data:{key,url,data,headers}}) => {
  try {
    const response = await fetch(url, data===undefined ? {} : {
      method:'POST', headers:{'Content-Type':'application/json',...headers}, body:JSON.stringify(data)
    });
    const result = await response.json();
    postMessage({key,result,code:response.status});
  } catch(err) {
    postMessage({key,result:{ok:false,error:err.message},code:0});
  }
};
"""


PR_CLIENT = r"""
const $ = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const app = $('#app'), panel = $('#panel'), phone = matchMedia('(max-width:720px)');
const initialTitle=UI.titlePrefix;
const api = '/api/prs' + (id ? '/' + id : '');
const positionKey = 'prs_pr_pos:' + app.dataset.workspace + ':' + location.pathname.replace(/\/$/, '');
const stored = readPosition(positionKey);
const audit = stored && typeof stored==='object' && !Array.isArray(stored) ? stored : {};
function remember(fields) {
  Object.assign(audit,fields);
  try { localStorage.setItem(positionKey,JSON.stringify(audit)); } catch { /* Keep in-memory tab positions. */ }
}
const pageHash = /^#(?:p|page)=(-?\d+)$/i;
const fileHash = /^#file-\d+$/;
const readingLine = () => $('.topbar').offsetHeight + $('.tabs').offsetHeight + $('.tools').offsetHeight;
const flushPosition = trackReadingPosition(()=>{
  if (!id) remember({scrollY});
  else if (tab==='files') remember({files:editing?.position || filePosition()});
  else viewer?.save();
}, window, document);
window.addEventListener('beforeunload',flushPosition);
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => (
  {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
// Bind only Studio labels. User text is escaped separately, even when it matches a label.
const label = (key, params) => UI.html('pr.' + key, params);
const formatDate = value => new Date(value).toLocaleString(UI.lang==='zh'?'zh-CN':'en-US',
  {dateStyle:'medium',timeStyle:'short'});
const date = value => `<time datetime="${esc(value)}">${formatDate(value)}</time>`;
UI.onChange(()=>all('time[datetime]').forEach(el=>el.textContent=formatDate(el.dateTime)));
const chip = (key,tone='quiet',params) => `<span class="chip ${tone}">${label(key,params)}</span>`;
const countFiles = count => count===1 ? label('oneFile') : label('fileCount',{count});
const active = p => ['open','changes_requested'].includes(p.status);
const status = p => chip(p.status,p.status);
const conflicts = {clean:'good', auto_mergeable:'info', conflict:'bad', already_applied:'quiet', historical:'quiet'};
const indicator = key => key ? chip(key,conflicts[key]) : '';
const stats = f => `<span class="stat"><span class="good">+${f.added}</span> <span class="bad">−${f.deleted}</span></span>`;
const byline = p => `<span class="meta">${esc(p.author)}${p.source_session?' · '+label('session',{id:p.source_session}):''} · ${date(p.updated_at)}</span>`;
const btn = (action,label,attrs='') => `<button data-do="${action}" ${attrs}>${label}</button>`;
const toggle = (action,label,on) => btn(action,label,`aria-pressed="${on}"`);
let toastTimer;
function toast(markup) {
  $('#toast').innerHTML = markup;
  $('#toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(()=>$('#toast').hidden=true,3500);
}
// Preserve compiler and transport diagnostics verbatim alongside localized messages.
function errorView(err) {
  const key=err.uiKey || ({
    'No changes to save':'unchanged',
    'Remove all conflict markers before saving':'removeMarkers',
    'This would remove the last change. Close the PR instead.':'noFiles'
  })[err.message];
  return key ? label(key) : label('failed') + (err.message?' · '+esc(err.message):'');
}
function uiError(key) {
  return Object.assign(new Error(UI.t('pr.'+key)),{uiKey:key});
}
const transport=new Worker('/assets/pr-worker.js');
const pending=new Map();
let sequence=0;
transport.onmessage=({data:{key,result,code}})=>{
  const {resolve,reject}=pending.get(key);
  pending.delete(key);
  if (result.ok) resolve(result);
  else reject(Object.assign(new Error(result.error||''),{result,code}));
};
transport.onerror=()=>{
  pending.forEach(({reject})=>reject(uiError('unreadable')));
  pending.clear();
};
function request(path='', data, headers={}) {
  return new Promise((resolve,reject)=>{
    const key=++sequence;
    pending.set(key,{resolve,reject});
    transport.postMessage({key,url:api+path,data,headers});
  });
}

async function list() {
  const {prs,counts} = await request();
  const filters = ['active','merged','closed','all'];
  let filter = filters.includes(audit.filter) ? audit.filter : 'active';
  app.className = 'list';
  app.innerHTML = `<h1>${label('heading')}</h1>
    <div class="row filters">${filters.map(key =>
      `<button data-filter="${key}" aria-pressed="${filter===key}">${label(key)} · ${counts[key]}</button>`).join('')}
      <input id="search" type="search" ${UI.attrs('placeholder','pr.searchHint')} ${UI.attrs('aria-label','pr.search')}></div>
    <div class="box" id="rows"></div>`;
  function draw() {
    const needle = $('#search').value.trim().toLowerCase();
    const visible = prs.filter(p => (filter==='all'||(filter==='active'?active(p):p.status===filter)) &&
      [p.title,p.author,...Object.keys(p.files)].some(t=>t.toLowerCase().includes(needle)));
    $('#rows').innerHTML = visible.map(p => `<article>
      <div>${status(p)}</div>
      <div><h2><a href="/prs/${p.id}"><span class="quiet">#${p.number}</span> ${esc(p.title)}</a> ${chip('rev','quiet',{number:p.current_rev})}</h2>
      <div class="meta">${byline(p)}</div></div>
      <div class="row push meta">${countFiles(Object.keys(p.files).length)} ${stats(p.revisions.at(-1))}
      ${chip('unresolved','quiet',{count:p.open_comments})} ${indicator(p.overall_status)}</div></article>`).join('') ||
      `<div class="empty"><h2>${label(prs.length?'noMatch':'empty')}</h2>
      <p class="quiet">${label('emptyHint')}</p></div>`;
  }
  const search = $('#search');
  search.value = typeof audit.search==='string' ? audit.search : '';
  function update() {
    draw();
    remember({filter,search:search.value,scrollY});
  }
  search.oninput = update;
  for (const button of all('[data-filter]')) button.onclick = () => {
    filter = button.dataset.filter;
    all('[data-filter]').forEach(b=>b.setAttribute('aria-pressed',b===button));
    update();
  };
  showActiveCount(counts.active);
  draw();
  if (Number.isFinite(audit.scrollY) && !location.hash) window.scrollTo(0,audit.scrollY);
  restoringPosition=false;
}

// Only build markup from escaped text. Raw HTML and links remain literal.
function markdown(text) {
  const inline = s => esc(s).replace(/\x60([^\x60]+)\x60|\*\*(.+?)\*\*/g,
    (_,code,strong)=>code?`<code>${code}</code>`:`<strong>${strong}</strong>`);
  let out='', list='', fence='', code=[];
  function endList() { if (list) out+=`</${list}>`; list=''; }
  for (const line of text.split(/\r?\n/)) {
    if (fence) {
      if (line.trim().startsWith(fence)) {
        out+='<pre><code>'+esc(code.join('\n'))+'</code></pre>'; fence=''; code=[];
      } else code.push(line);
      continue;
    }
    const item = line.match(/^\s*([-*+]|\d+[.)])\s+(.+)/);
    const tag = item && (/\d/.test(item[1])?'ol':'ul');
    if (list && list!==tag) endList();
    const heading = line.match(/^(#{1,6})\s+(.+)/);
    if (/^(\x60{3}|~~~)/.test(line)) fence=line.slice(0,3);
    else if (item) {
      if (!list) { list=tag; out+=`<${list}>`; }
      out+=`<li>${inline(item[2])}</li>`;
    } else if (heading) {
      const level = Math.min(6,heading[1].length+1);
      out+=`<h${level}>${inline(heading[2])}</h${level}>`;
    } else if (line) out+=`<p>${inline(line)}</p>`;
  }
  endList();
  return out+(fence?'<pre>'+esc(code.join('\n'))+'</pre>':'');
}

let detail, pr, files, selected, tab='files';
let mode=audit.mode==='source'?'source':'rendered';
let inline=['inline','sbs'].includes(audit.layout) ? audit.layout==='inline' : phone.matches;
let previews, checkingPreviews=false, draft, anchors=[], current=-1, collapsed=new Set();
let editing=null;
const outdated=new Set();
const editable = f => active(pr) && f.action!=='delete' && f.conflict_status!=='historical';
const chosen = () => files.filter(f=>selected.has(f.path));
const blocked = () => !selected.size || chosen().some(f=>f.conflict_status==='conflict');
const selection = () => label('selected',{count:selected.size,total:files.length});
const openCount = path => detail.comments.filter(c=>c.status==='open' && c.file===path).length;

function decision() {
  if (pr.status==='closed') return `<div class="row box pad closed">${label('closed')} · ${date(pr.closed_at)} ${esc(pr.close_reason)}
    ${btn('reopen',label('reopen'),'class="push"')}</div>`;
  if (pr.status==='merged') {
    const m = pr.merge_info;
    const ids = Object.values(m.snapshot_ids).filter(Boolean).join(', ');
    return `<div class="notice merged"><h2>${label('merged')} · ${date(m.merged_at)}</h2>
      <p>${label('merged')} · ${esc(m.merged_files.join(', '))}</p>
      <p>${label('skipped')} · ${esc(m.skipped_files.join(', '))||label('none')}</p>
      <p>${label(m.merge_strategy)} · ${label(m.created_snapshot?'created':m.synced_latest?'synced':'noUpdate')} ${esc(ids)}
      ${detail.has_latex?' · '+label(m.pdf_rebuilt?'rebuilt':'notRebuilt'):''}</p>
      ${detail.has_latex?`<a href="/pdf">${label('view',{type:'PDF'})}</a> · <a href="/en">${label('view',{type:'LaTeX'})}</a>`:
        `<a href="/">${label('view',{type:'Markdown'})}</a>`}</div>`;
  }
  return `<div class="row box pad decision">
    ${btn('merge',label('merge'),'class="primary"')}
    ${btn('changes',label('request'),'class="request"')}
    ${btn('close',label('close'))}<span class="push meta" id="selected">${selection()}</span></div>`;
}

function selectionQuery(paths) {
  const query=new URLSearchParams();
  paths.forEach(path=>query.append('selected_files',path));
  return '?'+query;
}
async function loadDetail() {
  const resumePDF=!detail && !fileHash.test(location.hash) && ['redline','preview'].includes(audit.tab);
  // A partial build has its own cache key. Resume its selection only if the
  // server still has that exact PDF for this revision and current sources.
  const subset=resumePDF && audit.subset;
  let cached;
  if (Array.isArray(subset?.paths) && subset.paths.length && subset.paths.every(p=>typeof p==='string')) {
    try {
      const candidate=await request(selectionQuery(subset.paths));
      if (candidate.pr.current_rev===subset.rev && candidate.cached_previews[audit.tab]) cached=candidate;
    } catch { /* A newer revision may have removed one of the files. */ }
  }
  const next=cached || await request();
  flushPosition();
  selected=new Set(cached ? subset.paths : next.pr.merge_info?.merged_files ??
    Object.values(next.files).filter(f=>f.conflict_status!=='conflict').map(f=>f.path));
  tab=resumePDF && next.has_latex ? audit.tab : 'files';
  outdated.clear();
  renderDetail(next);
}
function renderDetail(next) {
  restoringPosition=true;
  checkingPreviews=false;
  detail=next; pr=next.pr; files=Object.values(next.files); previews=next.cached_previews;
  const paths=new Set(Array.isArray(audit.collapsed) ? audit.collapsed : []);
  collapsed=new Set(files.map(f=>f.path).filter(path=>paths.has(path)));
  UI.titlePrefix=`#${pr.number} ${pr.title} · ${initialTitle}`;
  app.innerHTML=`<a href="/prs">${label('back')}</a>
    <h1 class="heading"><span class="quiet">#${pr.number}</span> ${esc(pr.title)}</h1>
    <div class="row">${status(pr)} ${byline(pr)} ${stats(detail)} · ${countFiles(files.length)} ${indicator(detail.overall_status)}</div>
    <details class="history" ${$('.history')?.open?'open':''}><summary>${chip('rev','quiet',{number:pr.current_rev})} ${label('history')}</summary>
      <ol>${pr.revisions.map(r=>`<li>${label('rev',{number:r.rev})} · ${date(r.created_at)} · ${stats(r)}
      ${r.manual_file ? label('manual',{file:r.manual_file}) : esc(r.note)}
      <div class="quiet">${esc(r.files.join(', '))}</div></li>`).join('')}</ol></details>
    <section class="box summary gap"><h3>${label('summary')}</h3><div>${markdown(pr.summary)||`<span class="quiet">${label('noSummary')}</span>`}</div></section>
    <section class="gap" id="decision">${decision()}</section><div id="alert" role="alert"></div>
    <nav class="tabs" ${UI.attrs('aria-label','pr.review')}></nav><div id="review"></div>`;
  showTab();
  refreshActiveCount();
}
function showTab() {
  restoringPosition=true;
  remember({tab});
  stopViewer();
  drawer(false);
  const tabs=detail.has_latex ? ['files','redline','preview'] : ['files'];
  $('.tabs').innerHTML=tabs.map(key=>toggle(key,
    `${label(key+'Tab')}<small> · ${label(key+'Sub')}</small><span hidden class="stale">${label('outdated')}</span>`,
    key===tab)).join('');
  markPreviews();
  $('#drawer').hidden=tab!=='files';
  if (tab!=='files') return pdfTab();
  $('#review').innerHTML=`<div class="layout"><aside class="box tree">
    <div class="row"><strong>${label('files')} · ${files.length}</strong><span id="file-count" class="meta push"></span></div>
    ${files.map((f,i)=>`<div class="row">${checkbox(i)}
      <button data-do="jump" data-index="${i}" class="file-link">
        <span class="dot ${conflicts[f.conflict_status]}" ${UI.attrs('title','pr.'+f.conflict_status)}></span>
        <span class="path">${esc(f.path)}</span><span class="chip quiet" ${UI.attrs('title','pr.'+f.action)}>${f.action[0].toUpperCase()}</span>${stats(f)}</button></div>`).join('')}
    </aside><div class="files"><div class="row tools"></div><div id="cards"></div></div></div>`;
  drawFiles();
}
function markPreviews() {
  for (const button of all('.tabs button')) {
    const key=button.dataset.do, stale=outdated.has(key) && !previews[key];
    button.classList.toggle('outdated',stale);
    button.querySelector('.stale').hidden=!stale;
    if (stale) UI.attr(button,'title','pr.stalePreview');
    else { button.removeAttribute('data-i18n-title'); button.removeAttribute('title'); }
  }
}
function drawer(show) {
  document.body.classList.toggle('drawer-open',show);
  $('#shade').hidden=!show;
  $('#drawer').setAttribute('aria-expanded',show);
}
$('#drawer').onclick=()=>drawer(true);
$('#shade').onclick=()=>drawer(false);
phone.onchange=()=>drawer(false);
function checkbox(i) {
  return `<input type="checkbox" data-select="${i}" ${UI.attrs('aria-label','pr.select',{path:files[i].path})} ${active(pr)?'':'disabled'}>`;
}
function syncChecks() {
  all('[data-select]').forEach(el=>el.checked=selected.has(files[el.dataset.select].path));
  if ($('#selected')) $('#selected').innerHTML=selection();
  if ($('#file-count')) $('#file-count').innerHTML=active(pr)?selection():label('readOnly');
}
app.onchange=async e=>{
  const index=e.target.dataset.select;
  if (index===undefined) return;
  if (editing?.busy) return syncChecks();
  const name=files[index].path;
  if (e.target.checked) selected.add(name); else selected.delete(name);
  syncChecks();
  // A fast tab switch must wait for the selected files' cache lookup.
  // Each selection owns a fresh object so late replies cannot replace it.
  const target=previews={};
  checkingPreviews=detail.has_latex && active(pr) && !blocked();
  markPreviews();
  if (tab!=='files') pdfTab();
  if (!checkingPreviews) return;
  try {
    const d=await request(selectionQuery(selected));
    if (target!==previews) return;
    if (d.pr.current_rev!==pr.current_rev || !active(d.pr)) throw uiError('changed');
    Object.assign(previews,d.cached_previews);
    markPreviews();
  } catch(err) {
    if (target===previews) toast(errorView(err));
  } finally {
    if (target===previews) {
      checkingPreviews=false;
      if (tab!=='files') pdfTab();
    }
  }
};

function anchor(data, changed, content) {
  const key=anchors.push(data)-1;
  return `<div class="anchor ${changed?'change':''}" data-anchor="${key}"
    data-line="${data.line||data.start_line}" data-side="${data.side}">${content}
    <div class="threads"></div></div>`;
}
function blockKind(kind) {
  if (/^h[1-6]$/.test(kind)) return label('headingLevel',{level:kind[1]});
  return label(({p:'paragraph',para:'paragraph',math:'equation'})[kind]||kind);
}
function rendered(f) {
  return f.rendered_blocks.map((b,index)=>anchor({file:f.path,side:b.new_raw?'right':'left',
    start_line:b.start_line,end_line:b.end_line,quote:b.new_raw||b.old_raw},b.status!=='equal',
    `<div class="block"><div class="row line-label">L${b.start_line}–${b.end_line} · ${blockKind(b.kind)}
      ${btn('comment',label('comment'),'class="flat push"')}
      ${editable(f) && b.status!=='delete'?btn('edit-block',label('edit'),`class="flat edit-trigger" data-index="${index}"`):''}</div>
      ${inline?`<div class="prose">${b.inline_html}</div>`:
      `<div class="split"><div class="prose">${b.old_html}</div><div class="prose">${b.new_html}</div></div>`}</div>`)).join('');
}
function source(f) {
  return f.unified_hunks.map(h=>`<div class="hunk">${esc(h.header)}</div>`+h.lines.map(l=>anchor(
    {file:f.path, side:l.new_line?'right':'left',line:l.new_line||l.old_line, quote:l.text},l.type!=='ctx',
    `<div class="line ${l.type}"><span class="quiet">${l.old_line??''}</span><span class="quiet">${l.new_line??''}</span>
    ${btn('comment','+',UI.attrs('aria-label','pr.lineNote'))}<span>${l.type==='add'?'+':l.type==='del'?'−':''}</span><code>${l.html}</code></div>`
    )).join('')).join('')||`<p class="pad quiet">${label('noDiff')}</p>`;
}
function fileCard(f,i) {
  const info=f.conflict_status==='conflict'?
    `<div class="notice bad"><details><summary>${label('overlap')}</summary><pre>${esc(f.conflict_text)}</pre></details>
      ${editable(f)?btn('resolve-conflict',label('resolveConflict'),'class="resolve-edit gap"'):''}</div>`:
    f.conflict_status==='auto_mergeable'?`<div class="notice info">${label('disjoint')}</div>`:'';
  const useBlocks=mode==='rendered' && f.rendered_blocks.length;
  return `<section class="box card" id="file-${i}"><div class="row card-head">
    ${checkbox(i)} ${btn('fold',esc(f.path),`data-index="${i}"`)}
    <span class="chip quiet">${label(f.action)} · ${label(f.kind)}</span> ${indicator(f.conflict_status)} ${stats(f)}
    <span class="meta comments-count"></span>
    ${editable(f)?btn('edit-file',label('editFile'),'class="file-edit"'):''}</div>
    <div class="card-body">${info}${useBlocks?rendered(f):source(f)}
    <div class="other-threads"></div></div></section>`;
}
function fold(i,close) {
  if (close) collapsed.add(files[i].path); else collapsed.delete(files[i].path);
  const card=$('#file-'+i);
  card.querySelector('.card-body').hidden=close;
  const b=card.querySelector('[data-do=fold]');
  b.setAttribute('aria-expanded',!close);
  b.textContent=(close?'▸ ':'▾ ')+files[i].path;
}
function saveFolds() {
  remember({collapsed:[...collapsed]});
  flushPosition();
}
function filePosition() {
  const port=$('.files'), line=readingLine();
  const pos={scrollY,scrollTop:port.scrollTop};
  if (!scrollY && !port.scrollTop) return pos;
  const card=all('#cards > .card').find(el=>el.getBoundingClientRect().bottom>line);
  if (!card || card.getBoundingClientRect().top>=innerHeight) return pos;
  pos.path=files[Number(card.id.slice(5))].path;
  pos.fileOffset=card.getBoundingClientRect().top-line;
  // data-anchor is a global comment index and changes when other files change.
  const block=pos.fileOffset<=0 && [...card.querySelectorAll('.anchor')].find(el=>
    el.getBoundingClientRect().bottom>line);
  if (block) Object.assign(pos,{line:block.dataset.line,side:block.dataset.side,
    offset:block.getBoundingClientRect().top-line});
  return pos;
}
// A translation can reflow the summary or file headers above the reader.
UI.preservePosition(update => {
  const port = $('.files');
  if (!port || (!scrollY && !port.scrollTop)) return update();
  const line = readingLine();
  const anchor = all('#cards .anchor').find(el => el.getBoundingClientRect().bottom > line);
  const before = anchor && anchor.getBoundingClientRect().top - line;
  update();
  if (!anchor || !anchor.isConnected) return;
  const delta = anchor.getBoundingClientRect().top - readingLine() - before;
  if (port.scrollHeight > port.clientHeight && getComputedStyle(port).overflowY !== 'visible') port.scrollTop += delta;
  else window.scrollBy(0, delta);
});
function restoreFiles() {
  const port=$('.files'), mount=$('#cards').firstChild, pos=audit.files;
  const explicit=fileHash.test(location.hash) && document.getElementById(location.hash.slice(1));
  const index=files.findIndex(f=>f.path===pos?.path);
  const card=index>=0 && $('#file-'+index);
  const block=card && pos.line && !collapsed.has(pos.path) && [...card.querySelectorAll('.anchor')].find(el=>
    el.dataset.line===pos.line && el.dataset.side===pos.side);
  const anchor=explicit || block || card;
  const offset=explicit ? 0 : block ? pos.offset : pos?.fileOffset;
  function align() {
    window.scrollTo(0,Number.isFinite(pos?.scrollY) ? pos.scrollY : 0);
    port.scrollTop=Number.isFinite(pos?.scrollTop) ? pos.scrollTop : 0;
    if (!anchor || !Number.isFinite(offset)) return;
    const delta=anchor.getBoundingClientRect().top-readingLine()-offset;
    if (port.scrollHeight>port.clientHeight && getComputedStyle(port).overflowY!=='visible') port.scrollTop+=delta;
    else window.scrollBy(0,delta);
  }
  // KaTeX has inserted the math. Force layout to start font loads, then
  // compensate for their final metrics unless the reader has already moved.
  align();
  const y=scrollY, top=port.scrollTop;
  document.fonts.ready.then(()=>{
    if (!mount.isConnected) return;
    if (scrollY===y && port.scrollTop===top) align();
    restoringPosition=false;
    flushPosition();
  });
}
function drawFiles() {
  restoringPosition=true;
  anchors=[]; current=-1;
  $('.tools').innerHTML=toggle('rendered',label('rendered'),mode==='rendered')+
    toggle('source',label('source'),mode==='source')+
    (mode==='rendered'?toggle('inline',label('inline'),inline)+toggle('split',label('split'),!inline):'')+
    btn('prev',label('prev'),'class="push"')+btn('next',label('next'))+btn('expand',label('expand'))+btn('collapse',label('collapse'));
  $('#cards').innerHTML=files.map(fileCard).join('')+'<div id="unmatched"></div>';
  files.forEach((f,i)=>fold(i,collapsed.has(f.path)));
  for (const root of all('.prose')) renderMathInElement(root,{
    delimiters:[{left:'$$',right:'$$',display:true},{left:'$',right:'$',display:false},
      {left:'\\(',right:'\\)',display:false},{left:'\\[',right:'\\]',display:true}],
    throwOnError:false,strict:false,trust:false
  });
  drawComments();
  syncChecks();
  restoreFiles();
}
function move(delta) {
  const nodes=all('.change');
  if (!nodes.length) return;
  $('.current')?.classList.remove('current');
  current=(current<0?(delta>0?0:nodes.length-1):current+delta+nodes.length)%nodes.length;
  const node=nodes[current];
  fold(Number(node.closest('.card').id.slice(5)),false);
  node.classList.add('current');
  node.scrollIntoView({block:'center'});
  saveFolds();
}
document.addEventListener('keydown',e=>{
  if (e.key==='Escape') drawer(false);
  if (editing||tab!=='files'||panel.open||e.target.matches('textarea,input,select')||e.metaKey||e.ctrlKey) return;
  if (e.key==='['||e.key===']') move(e.key==='['?-1:1);
});

// A three-way view can include live-only paragraphs. Only trust offsets
// in an identical head, otherwise require a unique literal match on both sides.
function candidateBlock(f, ref, src) {
  const exact=f.pr_sha256===src.etag && f.conflict_status!=='auto_mergeable';
  if (!exact && f.rendered_blocks.filter(b=>b.new_raw===ref.new_raw).length!==1) return;
  const chars=Array.from(src.content); // server offsets count Unicode characters
  const matches=src.blocks.filter(b=>b.kind===ref.kind &&
    (!exact || (b.start===ref.start && b.end===ref.end)) &&
    chars.slice(b.start,b.end).join('')===ref.new_raw);
  if (matches.length===1) return matches[0];
}
function readCandidate(file) {
  return request('/source?'+new URLSearchParams({file}));
}
function candidateAvailable(next) {
  switchBlock(editing,next);
  if (!editing) return true;
  drawer(false);
  focusEditor(editing.input);
  toast(label('finishEdit'));
  return false;
}
async function openCandidate(button, action, index, hit, line) {
  const card=button.closest('.card'), i=Number(card.id.slice(5)), f=files[i];
  if (!editable(f)) return;
  $('#sel-bubble').hidden=true;
  getSelection()?.removeAllRanges();
  if (!candidateAvailable(button.closest('.block') || card)) return;
  if (collapsed.has(f.path)) { fold(i,false); saveFolds(); }
  const state=editing={button,card,position:filePosition(),hit};
  try {
    const src=await readCandidate(f.path);
    if (!src.editable) throw uiError('fileLocked');
    const resolve=action==='resolve-conflict';
    if (resolve && !src.conflict_text) throw uiError('conflictChanged');
    const ref=action==='edit-block' && f.rendered_blocks[index];
    const block=ref && candidateBlock(f,ref,src);
    let hint=ref && !block?'pr.blockMissing':
      src.rev!==pr.current_rev?'pr.newRevision':'';
    if (line) {
      // A three-way diff may include lines absent from the literal candidate.
      const rows=src.content.split(/\r\n?|\n/);
      let n=line.line-1;
      if (rows[n]!==line.quote) {
        n=rows.indexOf(line.quote);
        if (n<0 || rows.lastIndexOf(line.quote)!==n) {
          hint='pr.lineMissing';
          n=0;
        }
      }
      state.lineIndex=n;
    }
    mountCandidate(state,src,resolve,block,hint);
  } catch(err) {
    editing=null;
    throw err;
  }
}
function mountCandidate(state,src,resolve,block,hint,previous) {
  const {card,button}=state;
  const box=document.createElement('div');
  box.className='edit-panel'+(block?'':' full');
  box.append($('#edit-template').content.cloneNode(true));
  const get=selector=>box.querySelector(selector);
  const input=state.input=get('textarea'), error=get('.edit-error'), compare=get('details');
  const save=get('#edit-save'), build=get('#edit-build'), cancel=get('#edit-cancel'), reload=get('#edit-merge');
  const mode=resolve?'resolve_conflict':block?'block':'file';
  const raw=resolve?src.conflict_text:block?Array.from(src.content).slice(block.start,block.end).join(''):src.content;
  const newline=(raw.match(/\r\n?|\n/) || src.content.match(/\r\n?|\n/))?.[0] || '\n';
  input.value=raw;
  const initial=input.value;
  UI.set(get('#edit-title'),resolve?'pr.resolveConflict':block?'pr.editBlock':'pr.editFile');
  if (block) get('.edit-file').textContent=src.file;
  else {
    UI.set(get('.edit-file'),'pr.editorFile',{file:src.file,number:src.rev});
    get('.edit-hint').innerHTML=[
      hint && UI.html(hint), resolve && label('removeMarkers'), label('onlyPR'),
      detail.has_latex && !selected.has(src.file) && label('willSelect')
    ].filter(Boolean).join(' ');
  }
  UI.set(cancel,'pr.cancelEdit');
  UI.set(save,block?'pr.saveEdit':'pr.saveRev');
  save.classList.add('primary');
  build.hidden=!detail.has_latex;
  UI.set(build,'pr.saveBuild');
  const note=document.createElement('input');
  note.className='edit-note';
  UI.attr(note,'placeholder',block?'pr.note':'pr.noteOptional');
  UI.attr(note,'aria-label','pr.note');
  note.maxLength=240;
  note.value=state.note || '';
  state.inplace=!!block;
  if (block) {
    get('.edit-foot').prepend(note);
    placeInBlock(box,button.closest('.block').querySelector('.prose:last-child'),block,hint);
  } else {
    get('.edit-foot').before(note);
    card.querySelector('.card-body').prepend(box);
  }
  function inspect(key,text,params) {
    UI.set(get('summary'),key,params);
    get('pre').textContent=text;
    compare.hidden=false;
    compare.open=true;
  }
  if (previous!=null) inspect('pr.previousDraft',previous);
  const dirty=()=>state.dirty=!reload.hidden || previous!=null || input.value!==initial || !!note.value;
  note.oninput=dirty;
  const observer=sizeEditor(box,input,dirty);
  let at=block?editOffset(initial,state.hit):0;
  if (!block) {
    const rect=box.getBoundingClientRect();
    if (rect.bottom>innerHeight-12 || rect.top<readingLine()) {
      window.scrollBy(0,rect.top-readingLine()-8);
    }
    if (state.lineIndex && previous==null) {
      at=initial.split('\n',state.lineIndex).join('\n').length+1;
      const row=get('.edit-mirror').children[state.lineIndex];
      input.scrollTop=row.offsetTop-input.clientHeight/2;
    }
  }
  input.focus({preventScroll:true});
  input.setSelectionRange(at,at);
  initTexEditor(box,input,block,src.file,at);
  function remove() {
    removeEditor(box,observer);
  }
  state.close=(restore=true)=>{
    if (state.busy) return;
    remove();
    editing=null;
    if (restore) {
      button.focus({preventScroll:true});
      window.scrollTo(0,state.position.scrollY);
    }
  };
  cancel.onclick=()=>state.close();
  function busy(flag) {
    lockVisual(box,flag);
    state.busy=input.readOnly=note.readOnly=save.disabled=build.disabled=cancel.disabled=reload.disabled=flag;
    card.querySelectorAll('[data-select]').forEach(el=>el.disabled=flag);
  }
  function warn(markup) {
    error.innerHTML=markup;
    error.hidden=false;
    error.scrollIntoView({block:'nearest'});
  }
  reload.onclick=async()=>{
    busy(true);
    try {
      const latest=await readCandidate(src.file);
      const conflict=resolve && !!latest.conflict_text;
      if (!latest.editable) {
        inspect('pr.readOnlyCandidate',latest.content);
        return warn(label('readOnlyDraft'));
      }
      state.note=note.value;
      state.dirty=true;
      remove();
      mountCandidate(state,latest,conflict,null,'pr.latestLoaded',input.value);
    } catch(err) { warn(errorView(err)+' · '+label('retained')); }
    finally { busy(false); }
  };
  async function submit(rebuild) {
    if (state.busy || !reload.hidden) return;
    busy(true);
    error.hidden=true;
    const button=rebuild?build:save;
    const action=block?button.firstElementChild:button, original=action.dataset.i18n;
    UI.set(action,rebuild?'pr.savingBuild':'pr.saving');
    const data={file:src.file,expected_rev:src.rev,expected_etag:src.etag,mode,note:note.value,
      content:input.value===initial?raw:input.value.replace(/\n/g,newline)};
    if (block) Object.assign(data,{start:block.start,end:block.end});
    if (resolve) data.expected_live_sha256=src.live_sha256;
    if (rebuild) {
      data.rebuild_preview='redline';
      data.selected_files=[...new Set([...selected,src.file])];
    }
    try {
      const result=await request('/edit',data);
      remove();
      editing=null;
      refreshCandidate(result,state.position,src.file,resolve);
    } catch(err) {
      if (err.code===409 || err.code===412) {
        save.hidden=build.hidden=true;
        reload.hidden=false;
        UI.set(reload,'pr.compareDraft');
        warn(label('stale'));
        try {
          const latest=await readCandidate(src.file);
          inspect('pr.current',resolve && latest.conflict_text || latest.content,{number:latest.rev});
        } catch { /* Keep the draft and let the reviewer retry the read. */ }
      } else warn(errorView(err));
    } finally {
      busy(false);
      UI.set(action,original);
    }
  }
  save.onclick=()=>submit(false);
  build.onclick=()=>submit(true);
  box.onkeydown=e=>{
    if (e.isComposing) return;
    if (e.key==='Escape') { e.preventDefault(); cancel.click(); }
    if ((e.metaKey||e.ctrlKey) && e.key==='Enter') {
      e.preventDefault();
      submit(detail.has_latex && e.shiftKey);
    }
  };
}
window.addEventListener('beforeunload',e=>{
  if (editing?.dirty || editing?.busy) { e.preventDefault(); e.returnValue=''; }
});
function refreshCandidate(result,position,path,resolved) {
  const next=result.detail, pdf=result.preview;
  const fresh=pdf?.ok && pdf.rev===next.pr.current_rev && active(next.pr);
  for (const key of Object.keys(previews)) outdated.add(key);
  if ((resolved || fresh) && next.files[path]?.conflict_status!=='conflict') selected.add(path);
  selected=new Set(Object.keys(next.files).filter(n=>selected.has(n)));
  if (fileHash.test(location.hash) || pageHash.test(location.hash))
    history.replaceState(history.state,'',location.pathname+location.search);
  remember({files:position,subset:null});
  if (fresh) {
    outdated.delete(pdf.mode);
    next.cached_previews={[pdf.mode]:pdf};
    tab=pdf.mode;
  }
  renderDetail(next);
  const message=label('saved',{number:result.pr.current_rev})+(result.removed_file?' · '+label('withdrawn'):'');
  if (pdf && !fresh) {
    $('#alert').innerHTML='<div class="notice warn gap">'+message+' · '+label('notUpdated')+' '+
      esc(pdf.error)+logView(pdf)+'</div>';
    toast(message+' · '+label('checkNotice'));
  } else toast(message);
}

function threadTarget(c) {
  const line=c.line||c.start_line;
  const key=anchors.findIndex(a=>a.file===c.file && a.side===c.side &&
    (a.line?a.line===line:a.start_line<=line && line<=a.end_line));
  if (key!==-1) return $('[data-anchor="'+key+'"] .threads');
  const index=files.findIndex(f=>f.path===c.file);
  return index<0?$('#unmatched'):$('#file-'+index+' .other-threads');
}
function drawComments() {
  all('.threads,.other-threads,#unmatched').forEach(el=>el.replaceChildren());
  all('.comments-count').forEach((el,i)=>UI.set(el,'pr.unresolved',{count:openCount(files[i].path)}));
  detail.comments.forEach((c,i)=>{
    const open=c.status==='open';
    threadTarget(c).insertAdjacentHTML('beforeend',`<article class="thread ${open?'':'resolved'}" data-note="${i}">
      <div class="meta">${esc(c.author)} · ${date(c.updated_at)} · ${esc(c.file)} L${c.line||c.start_line||'–'} · ${label(open?'openNote':'resolved')}</div>
      ${c.quote?`<blockquote>${esc(c.quote)}</blockquote>`:''}<p>${esc(c.body)}</p>
      <div class="row">${btn('edit',label('edit'))+btn('resolve',label(open?'resolve':'reopen'))+btn('delete',label('deleteNote'),'class="flat bad"')}</div></article>`);
  });
  if (!draft) return;
  const target=threadTarget(draft.anchor);
  target.insertAdjacentHTML('beforeend',`<div class="composer">
    <strong>${esc(draft.anchor.file)} · L${draft.anchor.line||draft.anchor.start_line||'–'}</strong>
    <textarea id="body" rows="3" ${UI.attrs('placeholder','pr.commentHint')} ${UI.attrs('aria-label','pr.comment')}></textarea>
    <div role="alert" class="bad">${draft.stale?label('staleNotes'):''}</div>
    <div class="row">${btn('save',label('saveNote'),'class="primary"')}${btn('cancel',label('cancel'))}</div></div>`);
  $('#body').value=draft.text;
  $('#body').oninput=e=>draft.text=e.target.value;
}
function compose(anchor,existing) {
  if (draft?.text && !confirm(UI.t('pr.discard'))) return;
  draft={anchor,text:existing?.body||'',edit:existing?.id};
  drawComments();
  $('#body').focus();
}
let highlights;
if (id) {
  const bubble=$('#sel-bubble');
  const pdfEditable=()=>!!previews?.[tab]?.pdf_url && !building() && active(pr);
  highlights=pdfHighlights({root:app,api:api+'/highlights',notify:(key,args)=>toast(UI.html(key,args)),
    enabled:()=>!building(),edit:()=>pdfEditable() && editPdfText});
  const editPdfText=bindPdfEditing(app,{
    api, proposal:true,
    submit:async data=>{
      try { return {status:200,result:await request('/edit',data)}; }
      catch(err) {
        if (!err.result) throw err;
        return {status:err.code,result:err.result};
      }
    },
    enabled:pdfEditable,
    context:()=>({mode:tab,expected_rev:pr.current_rev,
      file:new URL(previews[tab].pdf_url,location.href).searchParams.get('file')}),
    notify:key=>toast(UI.html(key)), dismiss:()=>{ bubble.hidden=true; },
    capture:()=>{ viewer?.save(); return audit[tab]; }, read:readCandidate,
    selection:file=>[...new Set([...selected,file])],
    refresh:(result,file,position)=>{
      remember({[tab]:position});
      refreshCandidate(result,audit.files,file,false);
    }
  });
  function selectionAction() {
    bubble.hidden=true;
    const sel=getSelection();
    if (editing || !sel?.rangeCount || sel.isCollapsed) return;
    const range=sel.getRangeAt(0);
    const node=range.commonAncestorContainer;
    bubble.onclick=null;
    bubble.classList.toggle('pdf-selection',tab!=='files');
    if (tab!=='files') {
      const layer=(node.nodeType===1?node:node.parentElement)?.closest('.sheet .textLayer');
      if (!layer || !sel.toString().trim()) return;
      const point=pdfSelectionPoint(range);
      const box=range.getBoundingClientRect();
      bubble.innerHTML='<button class="hl-add"></button><button class="pdf-edit-selection"></button><button class="sel-dismiss">×</button>';
      UI.set(bubble.firstChild,'hl.add');
      highlights.bindSelection(bubble,layer,range,()=>bubble.hidden=true);
      const edit=bubble.querySelector('.pdf-edit-selection');
      UI.set(edit,'pdfEdit.edit');
      edit.hidden=!point || !pdfEditable();
      edit.onclick=()=>editPdfText(point);
      UI.attr(bubble.lastChild,'aria-label','clearSelection');
      bubble.lastChild.onclick=()=>{ bubble.hidden=true; sel.removeAllRanges(); };
      bubble.hidden=false;
      bubble.style.left=Math.max(8,Math.min(innerWidth-bubble.offsetWidth-8,
        box.left+(box.width-bubble.offsetWidth)/2))+'px';
      bubble.style.top=(box.top>readingLine()+54 ? box.top-bubble.offsetHeight-6 : box.bottom+6)+'px';
      return;
    }
    bubble.innerHTML='<button></button>';
    UI.set(bubble.firstChild,'pr.selection');
    const body=(node.nodeType===1?node:node.parentElement)?.closest('.prose,.line code');
    const anchor=body?.closest('[data-anchor]');
    const quote=sel.toString().trim();
    if (!anchor || quote.length<2) return;
    const data=anchors[anchor.dataset.anchor];
    const rect=range.getBoundingClientRect();
    bubble.hidden=false;
    bubble.style.left=Math.max(8,Math.min(innerWidth-bubble.offsetWidth-8,
      rect.left+(rect.width-bubble.offsetWidth)/2))+'px';
    bubble.style.top=(phone.matches ? innerHeight-bubble.offsetHeight-16 :
      rect.top>readingLine()+48 ? rect.top-bubble.offsetHeight-6 : rect.bottom+6)+'px';
    bubble.onclick=()=>{
      bubble.hidden=true;
      sel.removeAllRanges();
      compose({...data,quote:quote.slice(0,220)});
    };
  }
  bubble.onmousedown=e=>e.preventDefault();
  document.addEventListener('selectionchange',selectionAction);
  window.addEventListener('scroll',()=>bubble.hidden=true,{passive:true});
  app.addEventListener('dblclick',async e=>{
    if (ignoreEdit(e)) return;
    const body=e.target.closest('.prose,.line');
    const anchor=body?.closest('[data-anchor][data-side=right]');
    if (!anchor) return;
    try {
      if (body.matches('.line')) {
        const button=body.closest('.card').querySelector('.file-edit');
        if (button) await openCandidate(button,'edit-file',null,null,anchors[anchor.dataset.anchor]);
      } else if (body.matches(':last-child')) {
        const button=body.closest('.block').querySelector('.edit-trigger');
        if (button) await openCandidate(button,'edit-block',button.dataset.index,editHit(body));
      }
    } catch(err) { toast(errorView(err)); }
  });
}
let saving=false;
async function saveNotes(action,c) {
  if (saving) return;
  const list=[...detail.comments];
  if (action==='save') {
    if (!draft.text.trim()) return $('#body').focus();
    const index=list.findIndex(n=>n.id===draft.edit);
    if (index<0) list.push({...draft.anchor,id:undefined,body:draft.text});
    else list[index]={...list[index],body:draft.text};
  } else if (action==='delete') {
    if (!confirm(UI.t('pr.confirmDelete'))) return;
    list.splice(list.indexOf(c),1);
  } else list[list.indexOf(c)]={...c,status:c.status==='open'?'resolved':'open'};
  saving=true;
  try {
    const saved=await request('/comments',{comments:list},{'If-Match':detail.comments_etag});
    detail.comments=saved.comments; detail.comments_etag=saved.etag;
    if (action==='save') draft=null;
  } catch (err) {
    if (err.code!==412) throw err;
    detail.comments=err.result.comments; detail.comments_etag=err.result.etag;
    if (draft) draft.stale=true;
    toast(label('staleNotes'));
  } finally {
    saving=false;
  }
  if (tab==='files') drawComments();
}

function modal(title,body) {
  panel.innerHTML=`<div class="row"><h2 id="panel-title">${label(title)}</h2>
    ${btn('dismiss','✕','class="flat" '+UI.attrs('aria-label','pr.dismiss'))}</div>
    <div class="gap">${body}</div><div id="panel-error" class="bad gap" role="alert"></div>`;
  // The toolbar is inert while a native dialog is open.
  const language=UI.button();
  language.classList.add('push');
  $('#panel-title').after(language);
  if (!panel.open) panel.showModal();
}
function mergeDialog() {
  const strategy=blocked()?chip(selected.size?'blocked':'selectFiles','bad'):
    chip(chosen().some(f=>f.conflict_status==='auto_mergeable')?'three-way':'fast-forward','good');
  modal('merge',`<div class="row">${selection()} ${strategy}</div>
    <p class="meta gap">${esc(chosen().map(f=>f.path).join(', '))}</p>
    ${selected.size<files.length?`<p class="warn">${label('partial')}</p>`:''}
    <label class="gap"><input name="version" type="radio" checked> ${label('syncLatest')}</label>
    <div class="meta">${detail.latest_snapshot?esc(detail.latest_snapshot):label('noSnapshot')}</div>
    <label><input id="new-version" name="version" type="radio"> ${label('newSnapshot')}</label>
    <input type="text" id="label" ${UI.attrs('placeholder','pr.snapshotLabel')} ${UI.attrs('aria-label','pr.snapshotLabel')} hidden>
    ${detail.has_latex?`<label><input type="checkbox" id="rebuild" checked> ${label('autoBuild',{file:app.dataset.pdf})}</label>`:''}
    <div class="row gap">${btn('confirm',label('confirmMerge'),'class="primary" '+(blocked()?'disabled':''))}
      ${btn('dismiss',label('cancel'))}</div>`);
  all('[name=version]').forEach(el=>el.onchange=()=>$('#label').hidden=!$('#new-version').checked);
}
function logView(r) {
  return r.log?`<details class="gap"><summary>${label('log')}</summary><pre>${esc(r.log)}</pre></details>`:'';
}
function alertReview(markup,tone='bad') {
  $('#alert').innerHTML=`<div class="notice gap ${tone}">${markup}</div>`;
  $('#alert').scrollIntoView({block:'center'});
}
async function decide(action) {
  let endpoint=action, payload={};
  if (action==='confirm') {
    const create=$('#new-version').checked;
    endpoint='merge';
    payload={selected_files:[...selected],expected_rev:pr.current_rev,create_snapshot:create,
      snapshot_label:$('#label').value,sync_latest:!create,rebuild_pdf:!!$('#rebuild')?.checked};
  } else if (action==='send') {
    endpoint='request-changes'; payload.note=$('#note').value;
  }
  try {
    await request('/'+endpoint,payload);
  } catch (err) {
    if (err.code===409) {
      panel.close();
      await loadDetail();
      const paths=files.filter(f=>f.conflict_status==='conflict').map(f=>f.path);
      all('.card:has(.notice.bad)').forEach(el=>el.style.borderColor='var(--red)');
      alertReview(label('mergeChanged')+' '+esc(paths.join(', ')));
      return;
    }
    if (err.code===422 && err.result.rolled_back) {
      panel.close();
      alertReview('<strong>'+label('rollback')+'</strong><p>'+esc(err.message)+'</p>'+logView(err.result));
      return;
    }
    throw err;
  }
  await loadDetail();
  if (action==='send') {
    await loadFeedback(payload.note,true);
  } else {
    panel.close();
    $('#decision').scrollIntoView({block:'center'});
  }
}

async function loadFeedback(note,initial=false) {
  const previous=initial?$('#note'):$('#feedback'), lang=UI.lang;
  if (!initial) {
    const copy=panel.querySelector('[data-do=copy]');
    copy.disabled=true;
    UI.set(copy,'pr.copy');
    previous.value=UI.t('pr.loading');
  }
  const result=await request('/feedback',{note,base_url:location.origin,lang});
  if (!previous?.isConnected || !panel.open) return;
  if (UI.lang!==lang) return initial ? loadFeedback(note,true) : undefined;
  if (initial) modal('changes_requested',`<p>${label('share')}</p>
    <textarea id="feedback" rows="12" readonly aria-labelledby="panel-title"></textarea>
    ${btn('copy',label('copy'),'class="primary"')}`);
  $('#feedback').reviewNote=note;
  $('#feedback').value=result.markdown;
  panel.querySelector('[data-do=copy]').disabled=false;
}
UI.onChange(()=>{
  const field=$('#feedback');
  if (field && panel.open) loadFeedback(field.reviewNote).catch(err=>$('#panel-error').innerHTML=errorView(err));
});

let viewer=null;
// Keep completed attempts (including failures) until navigation. Only an
// explicit button press can retry the same mode, revision and selection.
const builds=new Map();
const buildKey=kind=>JSON.stringify([kind,pr.current_rev,[...selected].sort()]);
const building=()=>tab!=='files' && builds.get(buildKey(tab))?.pending;
function stopViewer() {
  highlights?.stop();
  if (id) $('#sel-bubble').hidden=true;
  viewer?.destroy(); viewer=null;
}
async function showPDF(url) {
  const port=$('#sheets'), counter=$('#page'), kind=tab;
  const lib=await import('/assets/pdfjs/pdf.min.mjs');
  if (!port.isConnected || previews[kind]?.pdf_url!==url) return;
  lib.GlobalWorkerOptions.workerSrc='/assets/pdfjs/pdf.worker.min.mjs';
  const task=lib.getDocument({url,cMapUrl:'/assets/pdfjs/cmaps/',cMapPacked:true,
    standardFontDataUrl:'/assets/pdfjs/standard_fonts/',isEvalSupported:false,stopAtErrors:true});
  const clamp=value=>Math.min(4,Math.max(1,value));
  let preset=audit[kind]?.zoom;
  let zoom=preset==='col' ? 1.85 : Number.isFinite(preset) ? clamp(preset) : 1;
  if (preset!=='col') preset=zoom===1 ? 'fit' : zoom;
  let observer, resize, stopped=false, sheets=[], width=0, generation=0;
  function clear(sheet) {
    sheet.job?.cancel(); sheet.job=null;
    cancelPdfText(sheet);
    if (sheet.canvas) {
      sheet.canvas.width=sheet.canvas.height=0;
      sheet.canvas=null;
    }
    sheet.node.replaceChildren();
  }
  viewer={
    destroy(){
      stopped=true; observer?.disconnect(); resize?.disconnect();
      window.removeEventListener('scroll',position);
      window.removeEventListener('hashchange',followLink);
      sheets.forEach(clear);
      task.destroy().catch(()=>{});
    },
    save() {
      if (sheets.length && port.isConnected) remember({[kind]:snapshot()});
    },
    zoom(action) {
      const pos=sheets.length ? snapshot() : audit[kind];
      zoom=action==='fit' ? 1 : action==='column' ? 1.85 : clamp(zoom+(action==='plus' ? .15 : -.15));
      preset=action==='column' ? 'col' : zoom===1 ? 'fit' : zoom;
      remember({[kind]:{...pos,zoom:preset}});
      if (sheets.length) layout(pos);
    }
  };
  const atLine=line=>sheets.find(s=>s.node.getBoundingClientRect().bottom>line)||sheets.at(-1);
  function position() {
    if (!sheets.length) return;
    const page=atLine(readingLine());
    const args={page:page.page.pageNumber,total:sheets.length,zoom:Math.round(zoom*100)};
    if (counter.textContent!==UI.t('pr.page',args)) {
      counter.dataset.position=args.page+'/'+args.total+'\n'+args.zoom+'%';
      UI.set(counter,'pr.page',args);
    }
  }
  function snapshot() {
    const line=readingLine(), sheet=atLine(line), rect=sheet.node.getBoundingClientRect();
    const range=port.scrollWidth-port.clientWidth;
    // A gap above a sheet (including the PR summary) isn't part of its scale.
    return {page:sheet.page.pageNumber,ratio:Math.max(0,(line-rect.top)/rect.height),
      gap:Math.max(0,rect.top-line),leftRatio:range>0?port.scrollLeft/range:0,zoom:preset};
  }
  function followLink() {
    const match=pageHash.exec(location.hash);
    if (match && sheets.length) restore({page:Number(match[1])});
  }
  function restore(pos) {
    restoringPosition=true;
    const turn=++generation;
    const index=Number.isInteger(pos?.page)?Math.max(0,Math.min(sheets.length-1,pos.page-1)):0;
    const fraction=n=>Number.isFinite(n)?Math.min(1,Math.max(0,n)):0;
    function align() {
      const rect=sheets[index].node.getBoundingClientRect();
      const gap=Number.isFinite(pos?.gap)?pos.gap:0;
      const top=scrollY+rect.top-readingLine()+fraction(pos?.ratio)*rect.height-gap;
      window.scrollTo(0,pos?.page==null ? 0 : top);
      port.scrollLeft=fraction(pos?.leftRatio)*(port.scrollWidth-port.clientWidth);
    }
    // Position the placeholders before the observer can paint page one.
    align();
    position();
    const y=scrollY, left=port.scrollLeft;
    const visible=sheets.filter(s=>{
      const rect=s.node.getBoundingClientRect();
      return rect.bottom>0 && rect.top<innerHeight;
    });
    Promise.all(visible.map(draw)).then(()=>{
      if (stopped || generation!==turn) return;
      if (scrollY===y && port.scrollLeft===left) align();
      restoringPosition=false;
      flushPosition();
    });
  }
  function draw(sheet) {
    if (sheet.node.firstChild) return sheet.ready;
    const viewport=sheet.view;
    const canvas=sheet.canvas=document.createElement('canvas');
    const layer=document.createElement('div');
    layer.className='textLayer';
    const scale=Math.min(devicePixelRatio||1,Math.sqrt(16000000/(viewport.width*viewport.height)));
    canvas.width=Math.ceil(viewport.width*scale); canvas.height=Math.ceil(viewport.height*scale);
    sheet.node.append(canvas,layer);
    const transform=[canvas.width/viewport.width,0,0,canvas.height/viewport.height,0,0];
    sheet.job=sheet.page.render({canvasContext:canvas.getContext('2d'),viewport,transform});
    sheet.ready=sheet.job.promise.then(async ()=>{
      if (sheet.canvas!==canvas) return;
      sheet.job=null;
      await renderPdfText(lib,sheet,sheet.page,viewport,layer);
      if (sheet.canvas===canvas) canvas.dataset.rendered='true';
    }).catch(err=>{
      if (sheet.canvas!==canvas) return;
      // Keep the bitmap readable even if text extraction failed.
      layer.remove();
      sheet.node.insertAdjacentHTML('beforeend','<div class="page-error">'+label('renderFailed')+' '+esc(err.message)+'</div>');
    });
    return sheet.ready;
  }
  function layout(pos) {
    width=port.clientWidth;
    observer?.disconnect();
    observer=new IntersectionObserver((entries,source)=>{
      if (stopped || observer!==source) return;
      for (const entry of entries) {
        const sheet=sheets[entry.target.dataset.index];
        if (entry.isIntersecting) draw(sheet); else clear(sheet);
      }
    },{rootMargin:'600px 0px'});
    sheets.forEach(s=>{
      clear(s);
      s.view=s.page.getViewport({scale:(width-12)*zoom/s.page.getViewport({scale:1}).width});
      s.node.style.width=s.view.width+'px'; s.node.style.height=s.view.height+'px';
      s.node.style.setProperty('--scale-factor',String(s.view.scale));
      observer.observe(s.node);
    });
    const last=sheets.at(-1);
    last.node.style.marginBottom=Math.max(12,innerHeight-readingLine()-last.view.height)+'px';
    restore(pos);
  }
  try {
    const doc=await task.promise;
    const pages=await Promise.all(Array.from({length:doc.numPages},(_,i)=>doc.getPage(i+1)));
    if (stopped) return;
    const rev=previews[kind].rev;
    const expectedPages=previews[kind].pages;
    const guard=kind==='preview' && rev===pr.current_rev && selected.size===files.length &&
      (!expectedPages || expectedPages===doc.numPages) ?
      {expected_rev:rev} : null;
    highlights.load(pages,new URL(url,location.href).searchParams.get('file'),guard,true);
    port.replaceChildren();
    sheets=pages.map((page,i)=>{
      const node=document.createElement('div');
      node.className='sheet'; node.dataset.index=i; port.append(node);
      return {node,page};
    });
    const link=pageHash.exec(location.hash);
    layout(link ? {page:Number(link[1])} : audit[kind]);
    resize=new ResizeObserver(()=>{ if (!stopped && width!==port.clientWidth) layout(snapshot()); });
    resize.observe(port);
    window.addEventListener('scroll',position,{passive:true});
    window.addEventListener('hashchange',followLink);
  } catch(err) { if (!stopped) port.innerHTML=label('renderFailed')+' '+esc(err.message); }
}
function pdfTab() {
  if (tab!=='preview' && tab!=='redline') return;
  flushPosition();
  // Keep lifecycle saves suspended through compilation and PDF.js layout.
  // Only restore() for the mounted viewer resumes position tracking.
  restoringPosition=true;
  stopViewer();
  const red=tab==='redline', r=previews[tab], job=builds.get(buildKey(tab));
  const notice=label(red?'redlineNotice':'previewNotice');
  const disabled=blocked()||checkingPreviews||job?.pending||!active(pr);
  const action=job?.pending?'building':r?'rebuild':red?'buildRedline':'buildPreview';
  $('#review').innerHTML=`<div class="notice info">${notice} · ${selection()}</div>
    <div class="row gap">${btn('build',label(action),'class="primary" '+(disabled?'disabled':''))}
      ${blocked()?label('checkFiles'):!active(pr)?label('inactive'):''}
      <div id="telemetry" class="row"></div></div><div id="build-result" role="status"></div>`;
  const output=$('#build-result');
  if (job?.error) {
    const err=job.error;
    output.innerHTML=`<div class="notice bad gap">${label('buildFailed')} ${esc(err.message)}${logView(err.result||{})}</div>`;
  }
  if (!r) {
    if (job?.pending) showBuilding();
    else if (checkingPreviews) output.innerHTML=label('loading');
    else if (!disabled && !job) build({auto:true});
    return;
  }
  remember({subset:selected.size<files.length ? {rev:pr.current_rev,paths:[...selected]} : null});
  const base=r.base_pages??'?', pages=r.pages??'?', delta=r.page_delta;
  const over=r.page_limit && r.pages>r.page_limit;
  $('#telemetry').innerHTML=(red?chip('redlinePages','info',{base,pages}):
    `<span class="chip ${over?'bad':'good'}">${label('pages',{base,pages,delta:(delta>0?'+':'')+(delta??'?')})}${
      over?' · '+label('limit',{count:r.page_limit}):''}</span>`+
    chip('overfull',r.overfull_count?'warn':'good',{count:r.overfull_count})+
    chip('undefined',r.undefined_refs||r.undefined_cites?'bad':'good',{refs:r.undefined_refs,cites:r.undefined_cites}))+
    (r.cached?chip('cached'):'');
  output.innerHTML+=logView(r)+`<div class="row tools">
    ${btn('fit',label('fit')+label('fitShort'),UI.attrs('title','pr.fit'))}
    ${btn('column',label('column')+label('columnShort'),UI.attrs('title','pr.column'))}
    ${btn('minus','−',UI.attrs('aria-label','pr.zoomOut'))+btn('plus','+',UI.attrs('aria-label','pr.zoomIn'))}
    <button id="hl-pill" type="button" disabled aria-expanded="false"></button>
    <div class="row pdf-actions">
      <span id="page" class="meta"></span>
      <a class="push" target="_blank" rel="noopener" href="${esc(r.pdf_url)}" ${UI.attrs('aria-label','pr.openPDF')}>PDF ↗</a>
      <a class="tone-btn" download href="${esc(r.download_url)}" ${UI.attrs('aria-label','pr.downloadPDF')}>
        ${label('downloadPDF')}<svg width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor"
          stroke-width="1.6" aria-hidden="true"><path d="M10 2v11m-4-4 4 4 4-4M3 13v4h14v-4"/></svg></a>
    </div></div>
    <div class="pdf-port" id="sheets">${label('loadingPDF')}</div>`;
  showPDF(r.pdf_url).catch(err=>toast(errorView(err)));
}
function showBuilding() {
  const button=$('[data-do=build]');
  button.disabled=true; UI.set(button,'pr.building');
  if (!previews[tab]) $('#build-result').innerHTML=`<div class="notice info gap">${label('buildingSandbox')}</div>`;
}
async function build({auto=false}={}) {
  if (!['preview','redline'].includes(tab) || !active(pr) || blocked() || checkingPreviews || building()) return;
  const mode=tab, key=buildKey(mode), rev=pr.current_rev;
  if (auto && (previews[mode] || builds.has(key))) return;
  const job={pending:true};
  builds.set(key,job);
  showBuilding();
  try {
    const result=await request('/preview',{mode,expected_rev:rev,selected_files:[...selected].sort(),
      force:!auto && !!previews[mode]});
    if (key!==buildKey(mode) || !active(pr)) return;
    if (result.rev!==rev) throw uiError('changed');
    previews[mode]=result;
    outdated.delete(mode);
    markPreviews();
  } catch(err) { job.error=err; }
  finally { job.pending=false; }
  if (tab===mode && key===buildKey(mode)) pdfTab();
}

document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-do]');
  if (!b || b.disabled) return;
  const action=b.dataset.do, index=Number(b.dataset.index);
  const comment=detail?.comments[b.closest('[data-note]')?.dataset.note];
  if (!['edit-block','edit-file','resolve-conflict'].includes(action) && !candidateAvailable()) return;
  try {
    switch (action) {
      case 'edit-block': case 'edit-file': case 'resolve-conflict':
        await openCandidate(b,action,index); break;
      case 'files': case 'redline': case 'preview':
        if (tab===action) break;
        flushPosition();
        if (fileHash.test(location.hash) || (tab!=='files' && pageHash.test(location.hash)))
          history.replaceState(history.state,'',location.pathname+location.search);
        tab=action; showTab(); break;
      case 'rendered': case 'source': case 'inline': case 'split':
        flushPosition();
        if (action==='source'||action==='rendered') mode=action;
        else inline=action==='inline';
        remember({mode,layout:inline?'inline':'sbs'});
        drawFiles(); break;
      case 'jump': {
        drawer(false); fold(index,false);
        const card=$('#file-'+index);
        card.style.scrollMarginTop=readingLine()+'px';
        card.scrollIntoView();
        saveFolds(); break;
      }
      case 'fold': fold(index,!collapsed.has(files[index].path)); saveFolds(); break;
      case 'expand': case 'collapse': files.forEach((_,i)=>fold(i,action==='collapse')); saveFolds(); break;
      case 'prev': case 'next': move(action==='next'?1:-1); break;
      case 'comment': compose(anchors[b.closest('.anchor').dataset.anchor]); break;
      case 'edit': compose(comment,comment); break;
      case 'cancel': draft=null; drawComments(); break;
      case 'save': case 'resolve': case 'delete': await saveNotes(action,comment); break;
      case 'merge': mergeDialog(); break;
      case 'changes':
        modal('request',`<textarea id="note" rows="5" ${UI.attrs('placeholder','pr.overall')} ${UI.attrs('aria-label','pr.overall')}></textarea>
          ${btn('send',label('send'),'class="request"')}`);
        $('#note').value=pr.review_note||''; break;
      case 'copy': await navigator.clipboard.writeText($('#feedback').value); UI.set(b,'pr.copied'); break;
      case 'dismiss': panel.close(); break;
      case 'confirm': case 'send': case 'close': case 'reopen': {
        const actionLabel=b.firstElementChild, original=actionLabel.dataset.i18n;
        b.disabled=true; UI.set(actionLabel,'pr.busy');
        try { await decide(action); } finally { b.disabled=false; UI.set(actionLabel,original); }
        break;
      }
      case 'build': await build(); break;
      case 'column': case 'fit': case 'plus': case 'minus':
        viewer?.zoom(action); break;
    }
  } catch(err) {
    if (panel.open) $('#panel-error').innerHTML=errorView(err);
    else toast(errorView(err));
  }
});
(id?loadDetail():list()).catch(err=>app.innerHTML=`<div class="notice bad">${errorView(err)}</div>`);
"""


# Proposal reads must never trigger TeX. Only return caches for this exact
# revision, source tree, entry point and selection, including local resources.
PR_ROUTE = re.compile(r"/api/prs(?:/(pr-[0-9]{3,})(?:/([a-z-]+))?)?")
PR_PAGE = re.compile(r"/prs(?:/(pr-[0-9]{3,}))?/?")
PR_PDF = re.compile(r"(redline|preview)_[0-9a-f]{64}\.pdf")


def pr_root():
    if PAPER_DIR:
        return PAPER_DIR
    source = load_config().get("source_dir")
    if not source:
        raise ValueError("Configure paper_dir or source_dir first")
    return (Path(WORKSPACE) / Path(source).expanduser()).resolve(strict=True)


def preview_result(pr_id, result):
    path = result.pop("pdf_path", None)
    if path:
        result["pdf_url"] = f"/api/prs/{pr_id}/pdf?file={Path(path).name}"
        result["download_url"] = result["pdf_url"] + "&download=1"
    for k in ("pages", "base_pages", "page_delta", "overfull_count", "undefined_refs", "undefined_cites"):
        result.setdefault(k, None)
    return result


def cached_previews(paper, detail, selection):
    meta = detail["pr"]
    ws = Path(WORKSPACE).resolve()
    cache = pr_engine._safe(ws, f"prs/{meta['id']}/preview")
    if not any(cache.glob("*.pdf")):
        return {}
    if selection is None:
        selection = [n for n, f in detail["files"].items() if f["conflict_status"] != "conflict"]
    if not selection:
        return {}
    names = pr_engine._select(meta, selection)
    if any(detail["files"][n]["conflict_status"] == "conflict" for n in names):
        return {}
    pdf = PDF_PATH or paper / "main.pdf"
    live = pr_engine._hash_sources(paper, ws, MAIN_TEX, pdf)
    results = {}
    base = latex_diff._pages(pdf)
    for mode in ("preview", "redline"):
        key = pr_engine.preview_key(mode, live, meta["current_rev"], names, MAIN_TEX)
        path = pr_engine._safe(cache, f"{mode}_{key}.pdf")
        pr_engine._safe(cache, path.with_suffix(".json").name)
        info = pr_engine._cached(path)
        if not info:
            continue
        count = info.get("pages") if mode == "preview" else results.get("preview", {}).get("pages")
        delta = count - base if count is not None and base is not None else None
        results[mode] = preview_result(meta["id"], dict(
            pr_engine.public_preview(info), ok=True, cached=True, pdf_path=str(path), mode=mode, base_pages=base, page_delta=delta,
            page_limit=detail["page_limit"], rev=meta["current_rev"]))
    return results


def pr_index(counts_only):
    prs = pr_list()
    counts = pr_counts(prs)
    if counts_only:
        return dict(ok=True, counts=counts)
    for pr in prs:
        pr.pop("render_refs", None)
        comments = pr_engine.get_pr_comments(WORKSPACE, pr["id"])["comments"]
        pr["open_comments"] = sum(c["status"] == "open" for c in comments)
        if pr["status"] in ACTIVE_PR:
            report = pr_engine.check_pr_conflicts(WORKSPACE, pr_root(), pr["id"])
            pr["overall_status"] = report["overall_status"]
    return dict(ok=True, prs=prs, counts=counts)


def pr_detail(pr_id, query):
    paper = pr_root()
    detail = pr_engine.get_pr_detail(WORKSPACE, paper, pr_id)
    notes = pr_engine.get_pr_comments(WORKSPACE, pr_id)
    with latest_snapshot("section" if has_source() else "chapter") as (directory, _):
        latest = directory.name if directory else None
    detail.update(comments=notes["comments"], comments_etag=notes["etag"], has_latex=has_source(),
                  page_limit=load_config().get("page_limit"), latest_snapshot=latest, cached_previews={})
    if detail["has_latex"] and detail["pr"]["status"] in ACTIVE_PR:
        detail["cached_previews"] = cached_previews(paper, detail, query.get("selected_files"))
    return detail


def pr_action(pr_id, action, data, match):
    """Explicitly allow fields. The client cannot override paths or compiler options."""
    for key in ("force", "rebuild_pdf", "sync_latest", "create_snapshot"):
        if key in data and type(data[key]) is not bool:
            raise ValueError(f"Expected boolean {key}")
    if "expected_rev" in data and type(data["expected_rev"]) is not int:
        raise ValueError("Expected integer expected_rev")
    for key in ("snapshot_label", "note", "reason", "base_url"):
        if key in data and not isinstance(data[key], str):
            raise ValueError(f"Expected string {key}")
    if "selected_files" in data and (not isinstance(data["selected_files"], list)
                                     or not data["selected_files"]):
        raise ValueError("Select at least one file")
    if pr_id is None or action == "update":
        keys = ("title", "author", "source_session", "summary", "note", "files")
        args = {k: data[k] for k in keys if k in data}
        if "files" not in args or (not pr_id and "title" not in args):
            raise ValueError("Expected files and a title for new proposals")
        if pr_id:
            try:
                pr = pr_engine.update_pr(WORKSPACE, pr_root(), pr_id, expected_rev=data.get("expected_rev"), **args)
            except ValueError as exc:
                if "inactive or revision is stale" in str(exc):
                    return dict(ok=False, status=409, error=str(exc))
                raise
        else:
            pr = pr_engine.create_pr(WORKSPACE, pr_root(), **args)
        return dict(ok=True, pr=pr, url=f"/prs/{pr['id']}")
    pair = WORKSPACE, pr_id
    if action == "locate":
        return pdf_location(data, pr_id)
    if action == "edit":
        rebuild = data.get("rebuild_preview")
        if rebuild not in (None, "preview", "redline"):
            raise ValueError("Expected redline, preview or null")
        keys = ("file", "expected_rev", "expected_etag", "mode", "content")
        if any(k not in data for k in keys):
            raise ValueError("Expected file, expected_rev, expected_etag, mode and content")
        options = {k: data[k] for k in (*keys, "start", "end", "expected_live_sha256", "note") if k in data}
        paper = pr_root()
        result = pr_engine.edit_pr(WORKSPACE, paper, pr_id, **options)
        if not result["ok"]:
            return result
        # A preview failure must never make a successful revision look unsaved.
        if rebuild and has_source():
            meta = result["pr"]
            names = data.get("selected_files")
            if names is not None:
                names = [n for n in meta["files"] if n in names or n == data["file"]]
            preview = pr_engine.build_pr_pdf(WORKSPACE, paper, pr_id, mode=rebuild, selected_files=names,
                                              main_tex=MAIN_TEX, pdf_path=PDF_PATH,
                                              expected_rev=meta["current_rev"], page_limit=load_config().get("page_limit"))
            result["preview"] = preview_result(pr_id, preview)
        result["detail"] = pr_detail(pr_id, {})
        return result
    if action == "comments":
        expected = match or data.get("expected_etag")
        if not expected:
            return dict(ok=False, status=428, error="If-Match or expected_etag is required")
        if not isinstance(expected, str) or expected != data.get("expected_etag", expected):
            raise ValueError("Invalid or inconsistent ETag")
        return pr_engine.save_pr_comments(*pair, data.get("comments"), expected)
    if action == "feedback":
        md = pr_engine.export_review_feedback(*pair, data.get("note", ""), data.get("base_url", ""),
                                              lang=data.get("lang", "en"))
        return dict(ok=True, markdown=md)
    if action == "close":
        return pr_engine.close_pr(*pair, data.get("reason", ""))
    if action == "reopen":
        return pr_engine.reopen_pr(*pair)
    if action == "request-changes":
        return pr_engine.request_changes_pr(*pair, data.get("note", ""))
    if action == "merge":
        options = {k: data[k] for k in ("expected_rev", "selected_files", "create_snapshot",
                   "snapshot_label", "sync_latest", "rebuild_pdf") if k in data}
        return pr_engine.merge_pr(WORKSPACE, pr_root(), pr_id, main_tex=MAIN_TEX, pdf_path=PDF_PATH, **options)
    if action == "preview":
        if data.get("mode") not in ("preview", "redline"):
            raise ValueError("Expected preview or redline")
        meta = pr_engine.get_pr(*pair)
        if not has_source():
            return dict(ok=False, status=422, error="LaTeX source unavailable")
        if "selected_files" in data:
            pr_engine._select(meta, data["selected_files"])
        result = pr_engine.build_pr_pdf(WORKSPACE, pr_root(), pr_id, mode=data["mode"],
                                        selected_files=data.get("selected_files"), force=data.get("force", False),
                                        expected_rev=data.get("expected_rev"),
                                        main_tex=MAIN_TEX, pdf_path=PDF_PATH, page_limit=load_config().get("page_limit"))
        if not result["ok"]:
            result.setdefault("status", 422)
        return preview_result(pr_id, result)
    return dict(ok=False, status=404, error="Unknown action")


class StudioServer(ThreadingHTTPServer):
    # Modern browsers may request many fonts, CMaps and scripts at once.
    request_queue_size = 64
    daemon_threads = False  # Finish pending annotation writes/builds on shutdown.


class UnifiedHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, fmt, *args):
        pass

    def _send_bytes(self, data, ctype, status=200, extra_headers=None):
        self._send_stream(io.BytesIO(data), len(data), ctype, status, extra_headers)

    def _send_stream(self, stream, size, ctype, status=200, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        headers = {"Cache-Control": "no-store", **(extra_headers or {})}
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        try:
            shutil.copyfileobj(stream, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The viewer may abort a load on navigation.

    def _json(self, payload, status=200, headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self._send_bytes(data, "application/json; charset=utf-8", status, headers)

    def _error(self, status, message):
        self._json({"ok": False, "error": message}, status)

    def _local_request(self):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        allowed = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", self.server.server_address[0])}
        if host not in allowed:
            self._error(403, "Invalid Host")
            return False
        if self.command == "POST":
            origin = self.headers.get("Origin")
            if (origin and origin != "http://" + host) or self.headers.get("Sec-Fetch-Site") == "cross-site":
                self._error(403, "Cross-origin writes are disabled")
                return False
        return True

    def _asset(self, root, rel):
        root = Path(root).resolve()
        try:
            file = (root / unquote(rel)).resolve()
            if not file.is_relative_to(root) or not file.is_file():
                return self.send_error(404)
            data = file.read_bytes()
        except (OSError, ValueError, RuntimeError):
            return self.send_error(404)
        ext = file.suffix.lower()
        mime = MIME_MAP.get(ext, "application/octet-stream")
        self._send_bytes(data, mime, extra_headers={"Cache-Control": "public, max-age=86400"})

    def _serve_document(self, route, query):
        if route == "/api/en/versions":
            return self._json(latex_versions())
        if route in ("/en", "/en/"):
            return self._send_bytes(render_en_html(query, self.headers.get("Accept-Language")).encode(), "text/html; charset=utf-8")
        path, filename, info = selected_pdf(query)
        if path is None:
            return self._json(dict(info, exists=False), 422)
        if route == "/api/pdf/meta":
            if info["mode"] == "clean":
                info["highlight_revision"] = highlight_revision(path, info["ver"])
            return self._json({**get_pdf_meta(path, info.get("pages")), **info})
        headers = {}
        if query.get("download") == ["1"]:
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        self._send_bytes(path.read_bytes(), "application/pdf", extra_headers=headers)

    def _serve_highlights(self, pr_id=None):
        try:
            payload = None
            if self.command == "POST":
                if self.headers.get_content_type() != "application/json":
                    return self._error(415, "Expected application/json")
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_ANNOTATION_BYTES:
                    return self._error(413 if length > 0 else 400, "Invalid payload size")
                payload = json.loads(self.rfile.read(length).decode())
                guard = "expected_rev" if pr_id else "expected_pdf"
                if not isinstance(payload, dict) or payload.keys() - {"highlights", "expected_etag", guard}:
                    raise ValueError("Invalid highlights payload")
                expected = self.headers.get("If-Match", payload.get("expected_etag"))
                if expected is None:
                    return self._error(428, "If-Match or expected_etag is required")
                if not isinstance(expected, str) or expected != payload.get("expected_etag", expected):
                    raise ValueError("Invalid or inconsistent ETag")
                value = payload.get(guard)
                if guard in payload and type(value) is not (int if pr_id else str):
                    raise ValueError("Invalid PDF revision")
                items = payload.get("highlights")
            if pr_id:
                if payload is None:
                    result = pr_engine.get_pr_highlights(WORKSPACE, pr_id)
                else:
                    result = pr_engine.save_pr_highlights(WORKSPACE, pr_id, items, expected, value)
            else:
                root = Path(WORKSPACE).resolve()
                path = pr_engine._safe(root, "pdf_highlights.json")
                with latex_diff._locked(root):
                    if payload is None:
                        result = pr_engine._highlights(path)
                    else:
                        if value is not None:
                            version = value.split(":", 1)[0]
                            pdf = selected_pdf({"ver": [version]})[0]
                            if value != highlight_revision(pdf, version):
                                return self._error(409, "Stale PDF")
                        result = pr_engine._save_highlights(path, items, expected)
            headers = {"ETag": result["etag"]} if "etag" in result else None
            return self._json(result, result.get("status", 200), headers)
        except FileNotFoundError:
            return self._error(404, "Unknown proposal or PDF")
        except (ValueError, RecursionError) as exc:
            return self._error(400, str(exc))
        except (OSError, RuntimeError) as exc:
            return self._error(500, str(exc))

    def _serve_pr(self, parsed):
        try:
            page = PR_PAGE.fullmatch(parsed.path)
            if self.command == "GET" and page:
                if page[1]:
                    pr_engine.get_pr(WORKSPACE, page[1])
                markup = render_pr_html(page[1], query=parse_qs(parsed.query),
                                        accept_language=self.headers.get("Accept-Language"))
                return self._send_bytes(markup.encode(), "text/html; charset=utf-8")
            route = PR_ROUTE.fullmatch(parsed.path)
            if not route:
                return self._error(404, "Unknown proposal route")
            pr_id, action = route.groups()
            if action == "highlights":
                return self._serve_highlights(pr_id)
            query = parse_qs(parsed.query, keep_blank_values=True, errors="strict")
            if self.command == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= MAX_ANNOTATION_BYTES:
                    return self._error(413, "Invalid payload size")
                if length and self.headers.get_content_type() != "application/json":
                    return self._error(415, "Expected application/json")
                data = json.loads(self.rfile.read(length).decode()) if length else {}
                if action == "comments" and isinstance(data, list):
                    data = {"comments": data}
                if not isinstance(data, dict):
                    raise ValueError("Expected a JSON object")
                result = pr_action(pr_id, action, data, self.headers.get("If-Match"))
                headers = {"ETag": result["etag"]} if "etag" in result else None
                return self._json(result, result.get("status", 200 if pr_id else 201), headers)
            if not pr_id:
                return self._json(pr_index(query.get("counts") == ["1"]))
            if not action:
                return self._json(pr_detail(pr_id, query))
            if action == "source":
                names = query.get("file", [])
                if len(names) != 1:
                    raise ValueError("Expected one proposal file")
                result = pr_engine.get_pr_source(WORKSPACE, pr_root(), pr_id, names[0])
                return self._json(result, headers={"ETag": '"' + result["etag"] + '"'})
            if action == "comments":
                result = pr_engine.get_pr_comments(WORKSPACE, pr_id)
                return self._json(dict(ok=True, **result), headers={"ETag": result["etag"]})
            if action == "pdf":
                names = query.get("file", [])
                match = PR_PDF.fullmatch(names[0]) if len(names) == 1 else None
                if not match:
                    return self._error(400, "Invalid preview filename")
                ws = Path(WORKSPACE).resolve()
                path = ws / "prs" / pr_id / "preview" / names[0]
                if path.resolve() != path or not path.is_file():
                    return self._error(404, "Unknown preview")
                # Each revision invalidates the previous PDFs before releasing the PR lock.
                rev = pr_engine.get_pr(ws, pr_id).get("current_rev")
                revision = f"_rev{rev}" if type(rev) is int and rev > 0 else ""
                filename = f"{download_slug()[:180]}_{pr_id}{revision}_{match[1]}.pdf"
                disposition = "attachment" if query.get("download") == ["1"] else "inline"
                headers = {"Content-Disposition": f'{disposition}; filename="{filename}"'}
                with path.open("rb") as stream:
                    self._send_stream(stream, os.fstat(stream.fileno()).st_size, "application/pdf",
                                      extra_headers=headers)
                return
            return self._error(404, "Unknown proposal route")
        except FileNotFoundError:
            return self._error(404, "Proposal or source not found")
        except (ValueError, RecursionError) as exc:
            return self._error(400, str(exc))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return self._error(500, str(exc))

    def do_GET(self):
        if not self._local_request():
            return
        if self.path.startswith(("/prs", "/api/prs")):
            return self._serve_pr(urlsplit(self.path))
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        language = self.headers.get("Accept-Language")

        if parsed.path == "/api/pdf/highlights":
            return self._serve_highlights()
        if parsed.path in SOURCE_ROUTES:
            key = SOURCE_ROUTES[parsed.path]
            try:
                source = find_source(key, qs.get(key, [None])[0])
                result = source_data(key, source, source[2].read_bytes())
                return self._json(dict(ok=True, **result), headers={"ETag": result["etag"]})
            except (ValueError, RuntimeError) as exc:
                return self._error(400, str(exc))
            except OSError:
                return self._error(404, "Unknown or unavailable live source")

        if ((parsed.path in ("/en", "/en/") and not has_source()) or
                (parsed.path in ("/pdf", "/pdf/") and not PDF_PATH)):
            page = render_pr_html(unavailable=parsed.path.rstrip("/"), query=qs, accept_language=language)
            return self._send_bytes(page.encode(), "text/html; charset=utf-8")
        if parsed.path.startswith("/api/pdf/") and not PDF_PATH:
            return self._error(404, "Configure --pdf or --paper-dir to view a PDF")
        if parsed.path in ("/", "/index.html"):
            vs = list_versions(os.path.join(WORKSPACE, "versions"))
            sources = source_files("chapter")
            if sources:
                vs.append("live")
            base_v, target_v = markdown_pair(vs, sources, qs)
            md_html = render_html(base_v, target_v, vs, sources=sources, query=qs, accept_language=language)
            self._send_bytes(md_html.encode("utf-8"), "text/html; charset=utf-8")

        elif parsed.path in ("/pdf", "/pdf/"):
            body = render_pdf_html(qs, language).encode("utf-8")
            self._send_bytes(body, "text/html; charset=utf-8")

        elif parsed.path in ("/en", "/en/", "/api/en/versions", "/api/pdf/meta", "/api/pdf/file"):
            try:
                self._serve_document(parsed.path, qs)
            except FileNotFoundError as exc:
                return self._error(404, str(exc))
            except ValueError as exc:
                return self._error(400, str(exc))
            except (OSError, subprocess.SubprocessError) as exc:
                return self._error(500, str(exc))

        elif parsed.path in ANNOTATION_FILES:
            try:
                with ANNOTATION_LOCK:
                    data = read_notes(Path(WORKSPACE) / ANNOTATION_FILES[parsed.path])
            except OSError as exc:
                return self._error(500, str(exc))
            self._send_bytes(data, "application/json; charset=utf-8", extra_headers={"ETag": etag(data)})

        elif parsed.path in ("/favicon.svg", "/favicon.ico"):
            self._send_bytes(FAVICON_SVG, "image/svg+xml; charset=utf-8",
                             extra_headers={"Cache-Control": "public, max-age=86400"})

        elif parsed.path == "/assets/pr-worker.js":
            self._send_bytes(PR_WORKER, MIME_MAP[".js"])

        elif parsed.path == "/assets/edit-worker.js":
            self._send_bytes(EDIT_WORKER, MIME_MAP[".js"])

        elif parsed.path.startswith("/assets/"):
            self._asset(ASSETS_DIR, parsed.path.removeprefix("/assets/"))

        else:
            self.send_error(404)

    def do_POST(self):
        if not self._local_request():
            return
        if self.path.startswith("/api/prs"):
            return self._serve_pr(urlsplit(self.path))
        route = urlparse(self.path).path
        if route == "/api/pdf/highlights":
            return self._serve_highlights()
        if route in ("/api/en/snapshot", "/api/pdf/redline") and not has_source():
            return self._error(409, "Configure --paper-dir to use LaTeX tools")
        if route == "/api/pdf/rebuild":
            if not can_rebuild():
                return self._error(409, "Preview PDF cannot be rebuilt")
            if not BUILD_LOCK.acquire(blocking=False):
                return self._error(409, "A LaTeX build is in progress. Try again shortly.")
            try:
                report = rebuild_live_pdf()
            except (OSError, ValueError) as exc:
                return self._error(500, str(exc))
            finally:
                BUILD_LOCK.release()
            return self._json(report, 200 if report["ok"] else 422)
        if route == "/api/md/snapshot" and self.headers.get("Content-Length", "0") == "0":
            try:
                return self._json({"ok": True, "version": snapshot_markdown()})
            except (OSError, ValueError) as exc:
                return self._error(400, str(exc))
        if (route not in ANNOTATION_FILES and route not in EDIT_ROUTES
                and route not in ("/api/md/snapshot", "/api/en/snapshot", "/api/pdf/redline", "/api/pdf/locate")):
            return self._error(404, "Unknown endpoint")
        if self.headers.get_content_type() != "application/json":
            return self._error(415, "Expected application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_ANNOTATION_BYTES:
                return self._error(413 if length > 0 else 400, "Invalid payload size")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if route not in ANNOTATION_FILES and not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            if route == "/api/pdf/locate":
                return self._json(pdf_location(payload))
            if route in EDIT_ROUTES:
                expected = self.headers.get("If-Match") or payload.get("expected_etag")
                if not expected:
                    return self._error(428, "If-Match or expected_etag is required")
                if not isinstance(expected, str) or expected != payload.get("expected_etag", expected):
                    raise ValueError("Invalid or inconsistent ETag")
                status, result = save_source(EDIT_ROUTES[route], payload, expected)
                return self._json(result, status, {"ETag": result["etag"]})
            if route == "/api/md/snapshot":
                return self._json({"ok": True, "version": snapshot_markdown(payload.get("label"))})
            if route == "/api/pdf/redline":
                result = redline_report(payload.get("base"), payload.get("target"), payload.get("force", False))
                return self._json(result, 200 if result["ok"] else 422)
            if route == "/api/en/snapshot":
                label = payload.get("label")
                if label is not None and not isinstance(label, str):
                    raise ValueError("Expected a string label")
                # Serialize with live rebuilds. The helper also locks the manifest
                # across processes and only publishes fully staged snapshots.
                with BUILD_LOCK:
                    prefix = load_config().get("snapshot_prefix", "en-v")
                    entry = latex_diff.snapshot_en_version(WORKSPACE, PAPER_DIR, label, MAIN_TEX, prefix, PDF_PATH)
                return self._json({"ok": True, "version": entry})
            validate_notes(payload, route == "/api/pdf-annotations")
            data = (json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
        except (ValueError, RecursionError) as exc:
            return self._error(400, str(exc))
        except FileNotFoundError as exc:
            return self._error(404, str(exc))
        except PermissionError as exc:
            return self._error(403, str(exc))
        except (OSError, subprocess.SubprocessError) as exc:
            return self._error(500, str(exc))
        path = Path(WORKSPACE) / ANNOTATION_FILES[route]
        expected = self.headers.get("If-Match")
        try:
            with ANNOTATION_LOCK:
                if expected and expected != etag(read_notes(path)):
                    return self._error(412, "Notes changed in another window. Refresh and try again.")
                atomic_save(path, data)
        except OSError as exc:
            return self._error(500, str(exc))
        self._json({"ok": True}, headers={"ETag": etag(data)})


def main():
    global WORKSPACE, PAPER_DIR, PDF_PATH, MAIN_TEX
    ap = argparse.ArgumentParser(description="Local Markdown, LaTeX and PDF review studio.")
    ap.add_argument("--workspace", required=True, help="Review workspace with review_config.json")
    ap.add_argument("--paper-dir", type=Path, help="LaTeX source directory (default from review_config.json)")
    ap.add_argument("--main-tex", default="main.tex", help="LaTeX entry filename inside the paper directory")
    ap.add_argument("--pdf", type=Path, help="Live PDF (default: <paper-dir>/main.pdf)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    if args.host not in ("127.0.0.1", "localhost"):
        ap.error("This studio only serves loopback addresses")
    WORKSPACE = os.path.abspath(args.workspace)
    os.makedirs(WORKSPACE, exist_ok=True)
    try:
        MAIN_TEX = latex_diff.validate_main(args.main_tex)
        PAPER_DIR = latex_diff.paper_directory(WORKSPACE, args.paper_dir, load_config())
    except ValueError as exc:
        ap.error(str(exc))
    if args.pdf:
        PDF_PATH = args.pdf.expanduser().resolve()
    elif PAPER_DIR:
        PDF_PATH = PAPER_DIR / "main.pdf"

    with StudioServer((args.host, args.port), UnifiedHandler) as srv:
        print(f"Paper Review Studio listening on http://{args.host}:{srv.server_port}/", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
