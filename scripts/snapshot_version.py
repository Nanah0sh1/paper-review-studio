#!/usr/bin/env python3
"""Snapshot the live manuscript into versions/vN/ and optionally archive handled annotations."""
import argparse
import json
import os
import re
import shutil
import sys


def list_versions(versions_dir):
    if not os.path.isdir(versions_dir):
        return []
    vs = [
        d for d in os.listdir(versions_dir)
        if re.match(r"^v\d+$", d) and os.path.isdir(os.path.join(versions_dir, d))
    ]
    vs.sort(key=lambda x: int(x[1:]))
    return vs


def next_version(versions_dir):
    vs = list_versions(versions_dir)
    if not vs:
        return "v1"
    return f"v{int(vs[-1][1:]) + 1}"


def main():
    ap = argparse.ArgumentParser(description="Snapshot current manuscript files into a new (or existing) version.")
    ap.add_argument("--workspace", required=True, help="Review workspace directory containing review_config.json.")
    ap.add_argument("--version", default="", help="Version name like v2, v3 (default: auto-increment next vN).")
    ap.add_argument("--label", default="", help="Human-readable label for this version (e.g., 'v2 · First PC Revision').")
    ap.add_argument("--archive-annotations", action="store_true", help="Archive current user_annotations.json and reset it to [].")
    args = ap.parse_args()

    ws = os.path.abspath(args.workspace)
    cfg_path = os.path.join(ws, "review_config.json")
    if not os.path.isfile(cfg_path):
        print(f"Missing review_config.json in {ws}. Run init_workspace.py first.", file=sys.stderr)
        sys.exit(1)

    with open(cfg_path, encoding="utf-8") as f:
        config = json.load(f)

    versions_dir = os.path.join(ws, "versions")
    ver = args.version.strip() or next_version(versions_dir)
    if not re.match(r"^v\d+$", ver):
        print(f"Version must match v<number> (got '{ver}')", file=sys.stderr)
        sys.exit(1)

    target_dir = os.path.join(versions_dir, ver)
    os.makedirs(target_dir, exist_ok=True)

    source_dir = config["source_dir"]
    copied = 0
    missing = []
    for ch in config.get("chapters", []):
        fname = ch["file"]
        src = os.path.join(source_dir, fname)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(target_dir, fname))
            copied += 1
        else:
            missing.append(src)

    label = args.label.strip() or config.get("version_labels", {}).get(ver) or ver
    config.setdefault("version_labels", {})[ver] = label
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)

    if args.archive_annotations:
        annot_path = os.path.join(ws, "user_annotations.json")
        if os.path.isfile(annot_path):
            with open(annot_path, encoding="utf-8") as f:
                notes = json.load(f)
            if notes:
                arch_path = os.path.join(ws, f"user_annotations_{ver}_handled.json")
                with open(arch_path, "w", encoding="utf-8") as f:
                    json.dump(notes, f, ensure_ascii=False, indent=2)
                with open(annot_path, "w", encoding="utf-8") as f:
                    f.write("[]\n")
                print(f"Archived {len(notes)} annotations -> {os.path.basename(arch_path)}")

    print(f"Snapshotted {copied} files -> versions/{ver}/ ({label})")
    if missing:
        print(f"Warning: {len(missing)} configured files were not found: {missing}", file=sys.stderr)


if __name__ == "__main__":
    main()
