#!/usr/bin/env python3
"""Initialize a Paper Review Studio workspace from a manuscript directory or single file.

Creates:
  <workspace>/review_config.json
  <workspace>/versions/v1/<chapter_files...>
  <workspace>/user_annotations.json
"""
import argparse
import glob
import json
import os
import re
import shutil
import sys


def natural_sort_key(path):
    base = os.path.basename(path)
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", base)]


def extract_heading_title(filepath, fallback):
    try:
        with open(filepath, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s.startswith("# "):
                    title = s[2:].strip()
                    # Shorten verbose bilingual parentheticals slightly if very long
                    return title[:48] if len(title) > 48 else title
    except OSError:
        pass
    return fallback


def assign_review_parts(n_chapters, n_parts=4):
    """Partition chapters evenly across parallel reviewer groups (part1..partK)."""
    if n_chapters <= 1:
        return ["part1"] * n_chapters
    k = min(n_parts, n_chapters)
    parts = []
    for idx in range(n_chapters):
        group = int(idx * k / n_chapters) + 1
        parts.append(f"part{group}")
    return parts


def discover_files(source, pattern):
    source = os.path.abspath(source)
    if os.path.isfile(source):
        return os.path.dirname(source), [source]
    if not os.path.isdir(source):
        raise FileNotFoundError(f"Source path not found: {source}")
    matched = sorted(glob.glob(os.path.join(source, pattern)), key=natural_sort_key)
    matched = [p for p in matched if os.path.isfile(p)]
    if not matched:
        raise FileNotFoundError(f"No files matching '{pattern}' found in {source}")
    return source, matched


def main():
    ap = argparse.ArgumentParser(description="Initialize a Paper Review Studio workspace.")
    ap.add_argument("--source", required=True, help="Directory of chapter Markdown files (or a single .md file).")
    ap.add_argument("--workspace", required=True, help="Directory to store review_config.json, versions/, and annotations.")
    ap.add_argument("--pattern", default="*.md", help="Glob pattern inside --source directory (default: *.md).")
    ap.add_argument("--title", default="Paper Manuscript", help="Display title shown in the review UI and PDF masthead.")
    ap.add_argument("--venue", default="Top-Venue Draft", help="Target venue label (e.g., USENIX Security, NeurIPS, S&P).")
    ap.add_argument("--paper-dir", help="Optional LaTeX source directory for /en and /pdf.")
    ap.add_argument("--page-limit", type=int, help="Optional venue limit for body pages.")
    ap.add_argument("--v1-label", default="v1 · Initial Draft", help="Label for the initial v1 snapshot.")
    ap.add_argument("--parts", type=int, default=4, help="Number of parallel reviewer groups to partition chapters into (default: 4).")
    ap.add_argument("--force", action="store_true", help="Overwrite existing review_config.json and v1 snapshot.")
    args = ap.parse_args()
    if args.page_limit is not None and args.page_limit < 1:
        ap.error("--page-limit must be a positive integer")

    source_dir, files = discover_files(args.source, args.pattern)
    ws = os.path.abspath(args.workspace)
    cfg_path = os.path.join(ws, "review_config.json")
    v1_dir = os.path.join(ws, "versions", "v1")
    annot_path = os.path.join(ws, "user_annotations.json")

    if os.path.exists(cfg_path) and not args.force:
        print(f"Workspace already initialized: {cfg_path} (use --force to reinitialize)", file=sys.stderr)
        sys.exit(1)

    os.makedirs(v1_dir, exist_ok=True)
    parts = assign_review_parts(len(files), max(1, args.parts))

    chapters = []
    for idx, fpath in enumerate(files):
        fname = os.path.basename(fpath)
        stem = os.path.splitext(fname)[0]
        fid = f"ch{idx}"
        title = extract_heading_title(fpath, stem)
        chapters.append({
            "id": fid,
            "title": title,
            "file": fname,
            "part": parts[idx],
        })
        shutil.copy2(fpath, os.path.join(v1_dir, fname))

    config = {
        "title": args.title,
        "venue": args.venue,
        "source_dir": source_dir,
        "source_dir_label": os.path.basename(source_dir) or "paper",
        "version_labels": {
            "v1": args.v1_label,
        },
        "chapters": chapters,
    }
    if args.paper_dir:
        config["paper_dir"] = os.path.abspath(os.path.expanduser(args.paper_dir))
    if args.page_limit is not None:
        config["page_limit"] = args.page_limit
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)

    if not os.path.exists(annot_path) or args.force:
        with open(annot_path, "w", encoding="utf-8") as f:
            f.write("[]\n")

    print(f"Initialized workspace: {ws}")
    print(f"  Title:    {args.title} ({args.venue})")
    print(f"  Chapters: {len(chapters)} files snapshotted to versions/v1/")
    for ch in chapters:
        print(f"    - [{ch['part']}] {ch['id']}: {ch['title']} ({ch['file']})")


if __name__ == "__main__":
    main()
