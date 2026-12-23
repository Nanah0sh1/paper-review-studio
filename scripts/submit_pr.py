#!/usr/bin/env python3
"""Submit complete candidate texts or a strict unified diff without editing live files."""
import argparse
import json
import re
import sys
from pathlib import Path

if __package__:
    from . import pr_engine as engine
else:
    import pr_engine as engine


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")


def _headers(before, after):
    old, new = (line[4:].rstrip("\r\n").split("\t", 1)[0] for line in (before, after))
    # Strip Git's paired prefixes only. A plain diff can name a real a/ or b/ directory.
    if (old.startswith("a/") or old == "/dev/null") and (new.startswith("b/") or new == "/dev/null"):
        old, new = old.removeprefix("a/"), new.removeprefix("b/")
    return tuple(None if n == "/dev/null" else engine._name(n) for n in (old, new))


def _patch(patch, paper, ws):
    """Check both offsets, all context and deleted lines, including final newlines."""
    lines = patch.splitlines(True)
    i = 0
    while i < len(lines):
        if lines[i].startswith(("diff --git ", "index ", "new file mode ", "deleted file mode ",
                                "Index: ", "=====")) or not lines[i].strip():
            i += 1
            continue
        if not lines[i].startswith("--- ") or i+1 >= len(lines) or not lines[i+1].startswith("+++ "):
            raise ValueError(f"Expected unified diff headers at patch line {i+1}")
        old, new = _headers(lines[i], lines[i+1])
        if (old and new and old != new) or not (old or new):
            raise ValueError("Unsupported patch rename or invalid paths")
        name = old or new
        live = engine._text(engine._optional(engine._live(paper, name, ws)))
        if (old is None) != (live is None):
            raise ValueError(f"Unexpected file existence: {name}")
        source, result = (live or "").splitlines(True), []
        i += 2
        pos = 0
        if i >= len(lines) or not lines[i].startswith("@@ "):
            raise ValueError(f"No hunks for {name}")
        while i < len(lines) and lines[i].startswith("@@ "):
            match = _HUNK.fullmatch(lines[i].rstrip("\r\n"))
            if not match:
                raise ValueError(f"Malformed hunk at patch line {i+1}")
            a, count, b, size = (int(x) if x is not None else 1 for x in match.groups())
            start, dest = a - int(count > 0), b - int(size > 0)
            if not pos <= start <= len(source) or dest != len(result) + start - pos:
                raise ValueError(f"Invalid hunk offset: {name}")
            result.extend(source[pos:start])
            pos = start
            i += 1
            while pos < start + count or len(result) < dest + size:
                if i >= len(lines) or lines[i][0] not in " +-":
                    raise ValueError(f"Truncated hunk: {name}")
                op, text = lines[i][0], lines[i][1:]
                i += 1
                if i < len(lines) and lines[i].rstrip("\r\n") == r"\ No newline at end of file":
                    text = text.removesuffix("\n").removesuffix("\r")
                    i += 1
                if op != "+":
                    if pos >= len(source) or text != source[pos]:
                        raise ValueError(f"Context mismatch in {name} at line {pos+1}")
                    pos += 1
                if op != "-":
                    result.append(text)
            if pos != start + count or len(result) != dest + size:
                raise ValueError(f"Invalid hunk counts: {name}")
        result.extend(source[pos:])
        if new is None and result:
            raise ValueError(f"Incomplete deletion: {name}")
        yield name, "".join(result) if new else None


def _inputs(args, payload, paper, ws):
    files = {}

    def put(key, value):
        name = engine._name(key)
        if name in files:
            raise ValueError(f"Duplicate file: {name}")
        files[name] = engine._text(value)

    for spec in args.file:
        name, sep, path = spec.partition("=")
        if not sep or not path:
            raise ValueError("--file expects REL=PATH")
        put(name, Path(path).expanduser().read_bytes())
    for name in args.delete:
        put(name, None)
    if args.dir:
        directory = args.dir.expanduser().resolve(strict=True)
        if not directory.is_dir():
            raise ValueError("--dir expects a directory")
        for path in sorted(directory.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                name = engine._name(path.relative_to(directory).as_posix())
                text = engine._text(path.read_bytes())
            except ValueError:
                continue  # Skip compiled artifacts, metadata and binary assets.
            if engine._optional(engine._live(paper, name, ws)) != text.encode():
                put(name, text)
    if args.patch:
        for name, text in _patch(engine._text(args.patch.read_bytes()), paper, ws):
            put(name, text)
    if args.stdin_json:
        if not isinstance(payload.get("files"), dict):
            raise ValueError("Expected a JSON files object")
        for name, text in payload["files"].items():
            put(name, text)
    if not files:
        raise ValueError("Provide changes via --file, --delete, --dir, --patch or --stdin-json")
    return files


def _submit(args):
    ws = args.workspace.expanduser().resolve()
    cfg = engine._server().load_config(ws)
    paper = engine.latex.paper_directory(ws, args.paper_dir, cfg) or Path("paper").resolve()
    payload = json.load(sys.stdin) if args.stdin_json else {}
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")

    def option(key, default=None):
        value = getattr(args, key)
        return payload.get(key, default) if value is None else value

    summary = (args.summary_file.read_text(encoding="utf-8") if args.summary_file
               else option("summary", None if args.pr else ""))
    files = _inputs(args, payload, paper, ws)
    fields = dict(files=files, title=option("title"), summary=summary, source_session=option("session"),
                  author=option("author", None if args.pr else "agent"), note=option("note", ""))
    if args.pr:
        meta = engine.update_pr(ws, paper, args.pr, **fields)
    else:
        meta = engine.create_pr(ws, paper, **fields)
    base = args.base_url or cfg.get("public_url") or "http://127.0.0.1:18765"
    return dict(ok=True, pr=meta, url=f"{base.rstrip('/')}/prs/{meta['id']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path(".review-studio"))
    parser.add_argument("--paper-dir", type=Path, help="Default: configured paper_dir or ./paper")
    parser.add_argument("--pr", help="Update an active proposal by id")
    parser.add_argument("--title", help="Required for new proposals, also accepted in JSON")
    parser.add_argument("--author", help="Default: agent for new proposals")
    parser.add_argument("--session")
    summary = parser.add_mutually_exclusive_group()
    summary.add_argument("--summary")
    summary.add_argument("--summary-file", type=Path)
    parser.add_argument("--note", help="Revision note")
    parser.add_argument("--file", metavar="REL=PATH", action="append", default=[])
    parser.add_argument("--delete", metavar="REL", action="append", default=[])
    parser.add_argument("--dir", type=Path, help="Recursively include changed text files")
    parser.add_argument("--patch", type=Path, help="Strict unified diff against live files")
    parser.add_argument("--stdin-json", action="store_true", help="Read metadata and files from stdin")
    parser.add_argument("--base-url")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of a summary")
    args = parser.parse_args(argv)
    try:
        result = _submit(args)
    except (OSError, ValueError, RuntimeError) as exc:
        if args.json:
            print(json.dumps(dict(ok=False, error=str(exc)), ensure_ascii=False))
        else:
            print(f"Submission failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        pr = result["pr"]
        rev = pr["revisions"][-1]
        print(f"PR #{pr['number']} · {pr['title']} · revision {rev['rev']}")
        print(f"{len(pr['files'])} file(s)  +{rev['added']} −{rev['deleted']}")
        print(result["url"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
