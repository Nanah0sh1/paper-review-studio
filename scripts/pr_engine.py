"""File-backed change proposals for trusted, local review workspaces.

Creation and revision return metadata. Invalid input raises ValueError, missing
proposals raise FileNotFoundError. Review actions return JSON-ready results
with ok and, for failed preconditions, an HTTP status. Paths are paper-relative.
"""
from __future__ import annotations

import difflib
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from . import latex_diff as latex, ui_i18n
else:
    import latex_diff as latex
    import ui_i18n

__all__ = [
    "create_pr", "update_pr", "get_pr", "list_prs", "check_pr_conflicts", "get_pr_source", "edit_pr",
    "get_pr_detail", "build_pr_pdf", "merge_pr", "close_pr", "reopen_pr",
    "get_pr_highlights", "save_pr_highlights",
    "request_changes_pr", "get_pr_comments", "save_pr_comments", "export_review_feedback",
]

_ACTIVE = ("open", "changes_requested")
_MD = (".md", ".markdown")
_TEX = (".tex", ".bib", ".sty", ".cls")
_STORAGE = {"prs", "versions", "en_versions", "en_diffs", "live_synctex", "review_config.json",
            "build_cache", "pdf_highlights.json"}


def _server():
    # Share edit locks even when the HTTP server is running as __main__.
    main = sys.modules.get("__main__")
    if getattr(main, "latex_diff", None) is latex and hasattr(main, "source_lock"):
        return main
    if __package__:
        from . import review_server
    else:
        import review_server
    return review_server


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _json(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()


def _optional(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _name(value):
    if not isinstance(value, str) or not value or re.search(r"[\x00-\x1f\\]|^[A-Za-z]:", value):
        raise ValueError(f"Invalid path: {value!r}")
    path = Path(value)
    if (path.is_absolute() or not path.name or value.endswith("/") or
            any(p.casefold() in ("..", ".git", ".ds_store") for p in path.parts) or
            path.suffix.lower() == ".pdf" or latex._is_output(Path(value.lower()))):
        raise ValueError(f"Invalid source path: {value!r}")
    return path.as_posix()


def _safe(root, name):
    path = root / name
    if path.is_symlink() or path.resolve() != path or not path.is_relative_to(root):
        raise ValueError(f"Unsafe path: {name}")
    return path


def _live(paper, name, workspace):
    path = _safe(paper, _name(name))
    if path.is_relative_to(workspace):
        rel = path.relative_to(workspace)
        nested = workspace != paper and workspace.is_relative_to(paper)
        if nested or (rel.parts and rel.parts[0].casefold() in _STORAGE):
            raise ValueError("Cannot edit review workspace storage")
    if path.exists() and not path.is_file():
        raise ValueError(f"Expected regular file: {name}")
    return path


def _text(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if not isinstance(value, str) or re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", value):
        raise ValueError("Expected UTF-8 text without binary control characters")
    value.encode("utf-8")
    return value


def _kind(name):
    ext = Path(name).suffix.lower()
    return "markdown" if ext in _MD else {".tex": "latex", ".bib": "bib"}.get(ext, "text")


def _bytes(text):
    return None if text is None else text.encode()


def _restore(path, data, mode):
    if data is None:
        path.unlink(missing_ok=True)
    else:
        _server().atomic_save(path, data)
        path.chmod(mode)


def _rmdir(path):
    if path.exists() and not any(path.iterdir()):
        path.rmdir()


class _SourceChanged(ValueError):
    pass


def _check_live(path, expected):
    if path.resolve() != path or _optional(path) != expected:
        raise _SourceChanged(f"Live source changed: {path.name}")


def _undo_live(path, data, mode, written):
    # Editors outside the server need not honor its locks.
    _check_live(path, written)
    _restore(path, data, mode)


def _publish(undo, path, data, *, expected=...):
    """Journal replaced bytes, deleted modes and newly created directories."""
    live = expected is not ...
    old = expected if live else _optional(path)
    if live:
        _check_live(path, old)
    if old == data:
        return
    missing = []
    parent = path.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir()
        undo.callback(_rmdir, directory)
    mode = path.stat().st_mode & 0o777 if old is not None else None
    if data is None:
        path.unlink()
    else:
        check = (lambda: _check_live(path, old)) if live else None
        _server().atomic_save(path, data, check)
    if live:
        undo.callback(_undo_live, path, old, mode, data)
    else:
        undo.callback(_restore, path, old, mode)


@contextmanager
def _store(workspace):
    ws = Path(workspace).resolve()
    root = _safe(ws, "prs")
    root.mkdir(parents=True, exist_ok=True)
    # latex._locked combines a thread mutex with an exclusive fcntl.flock.
    with latex._locked(_safe(root, ".lock")):
        yield root


def _manifest(root):
    path = _safe(root, "manifest.json")
    return latex._read_json(path) if path.exists() else dict(next_number=1, prs=[])


def _load(root, pr_id):
    if not isinstance(pr_id, str) or not re.fullmatch(r"pr-[0-9]{3,}", pr_id):
        raise ValueError("Invalid PR id")
    folder = _safe(root, pr_id)
    meta = latex._read_json(_safe(folder, "meta.json"))
    if meta["id"] != pr_id:
        raise ValueError("Inconsistent proposal metadata")
    return folder, meta


def get_pr(workspace, pr_id):
    with _store(workspace) as root:
        return _load(root, pr_id)[1]


def list_prs(workspace, status=None):
    """Newest first. An optional status filters by exact state."""
    with _store(workspace) as root:
        entries = (_load(root, key)[1] for key in reversed(_manifest(root)["prs"]))
        return [m for m in entries if status is None or m["status"] == status]


def _versions(folder, info):
    name = _name(info["path"])
    base, head = (_optional(_safe(folder, f"{side}/{name}")) for side in ("base", "head"))
    if (_sha(base), _sha(head)) != (info["base_sha256"], info["pr_sha256"]):
        raise ValueError(f"Proposal contents changed on disk: {name}")
    return _text(base), _text(head)


def _groups(old, new):
    a, b = (s or "" for s in (old, new))
    matcher = difflib.SequenceMatcher(None, a.splitlines(True), b.splitlines(True), autojunk=False)
    return matcher, list(matcher.get_grouped_opcodes(3))


def _stats(groups):
    edited = [op for group in groups for op in group if op[0] != "equal"]
    return dict(added=sum(e - k for _, _, _, k, e in edited),
                deleted=sum(j - i for _, i, j, _, _ in edited), hunks=len(groups))


def _submit(root, paper_dir, folder, meta, files, note, *, rebase=None, manual_file=None):
    paper = Path(paper_dir).resolve(strict=True)
    if not paper.is_dir() or not isinstance(files, dict) or not files:
        raise ValueError("Expected a paper directory and a nonempty files mapping")
    if not isinstance(meta["title"], str) or not meta["title"].strip():
        raise ValueError("A title is required")
    if meta["source_session"] is not None and not isinstance(meta["source_session"], str):
        raise ValueError("Expected a string session id")
    if not all(isinstance(v, str) for v in (meta["author"], meta["summary"], note)):
        raise ValueError("Expected string metadata")
    previous = {name: _versions(folder, info) for name, info in meta["files"].items()}
    seen = {name for rev in meta["revisions"] for name in rev["files"]}
    changes = {}
    for key, value in files.items():
        name = _name(key)
        if name in changes:
            raise ValueError(f"Duplicate path: {name}")
        changes[name] = _text(value)
    rebase = rebase or {}
    pairs, live = {}, {}
    for name in sorted(previous.keys() | changes.keys()):
        live[name] = _text(_optional(_live(paper, name, root.parent)))
        if name in rebase and live[name] != rebase[name]:
            raise _SourceChanged(f"Live source changed: {name}")
        if name in previous:
            base, head = previous[name]
        else:
            base = _text(_optional(_safe(folder, "base/" + name))) if name in seen else live[name]
            head = base
        base = rebase.get(name, base)
        head = changes.get(name, head)
        if head != base:
            pairs[name] = base, head
    if not any(head != live[n] for n, (_, head) in pairs.items()) and previous:
        raise ValueError("This would remove the last change. Close the PR instead.")
    if pairs == previous:
        raise ValueError("Empty proposal or unchanged revision")

    rev, now = meta["current_rev"] + 1, _now()
    entries = {}
    for name, (base, head) in pairs.items():
        action = "add" if base is None else "delete" if head is None else "modify"
        entries[name] = dict(path=name, kind=_kind(name), action=action,
                             base_sha256=_sha(_bytes(base)), pr_sha256=_sha(_bytes(head)),
                             **_stats(_groups(base, head)[1]))
    meta.update(status="open", current_rev=rev, updated_at=now, files=entries)
    meta["revisions"].append(dict(rev=rev, created_at=now, note=note, files=list(entries),
                                  **latex._totals(entries.values())))
    if manual_file is not None:
        # Retain the API note verbatim while distinguishing it from a reviewer's own note.
        meta["revisions"][-1]["manual_file"] = manual_file
    # Preserve references and macro expansions for historical rendering, even
    # when unrelated chapters or the entry point later disappear.
    if any(f["kind"] == "latex" for f in entries.values()):
        meta["render_refs"] = [_tex_refs(paper, root.parent, {n: v[i] for n, v in pairs.items()})
                               for i in (0, 1)]
    else:
        meta.pop("render_refs", None)

    with ExitStack() as undo:
        if rev == 1:
            folder.mkdir()
            undo.callback(shutil.rmtree, folder)
            for sub in ("base", "head", "revs", "preview"):
                (folder / sub).mkdir()
            _publish(undo, folder / "comments.json", _json([]))
        snapshot = _safe(folder, f"revs/rev-{rev:03d}")
        snapshot.mkdir()
        undo.callback(shutil.rmtree, snapshot)
        for name in previous.keys() - pairs.keys():
            _publish(undo, _safe(folder, "head/" + name), None)
        for name, base in rebase.items():
            _publish(undo, _safe(folder, "base/" + name), _bytes(base))
        for name, (base, head) in pairs.items():
            if name not in seen and name not in rebase:
                _publish(undo, _safe(folder, "base/" + name), _bytes(base))
            _publish(undo, _safe(folder, "head/" + name), _bytes(head))
            _publish(undo, _safe(snapshot, name), _bytes(head))
        for name, base in rebase.items():
            _check_live(_live(paper, name, root.parent), _bytes(base))
        _publish(undo, folder / "meta.json", _json(meta))
        if rev == 1:
            manifest = _manifest(root)
            manifest["next_number"] = meta["number"] + 1
            manifest["prs"].append(meta["id"])
            _publish(undo, root / "manifest.json", _json(manifest))
        else:
            # Invalidate even bookmarked URLs. Builders publish under this same
            # store lock after rechecking the revision, never during compilation.
            for path in _safe(folder, "preview").glob("*"):
                if re.fullmatch(r"(?:redline|preview)_[0-9a-f]{64}\.(?:pdf|json|synctex\.gz)", path.name):
                    path.unlink(missing_ok=True)
        undo.pop_all()
    return meta


def create_pr(workspace, paper_dir, title, files, author="agent", source_session=None, summary="", note=""):
    """Propose complete UTF-8 contents by relative name. None proposes deletion."""
    with _store(workspace) as root:
        number = _manifest(root)["next_number"]
        pr_id = f"pr-{number:03d}"
        meta = dict(id=pr_id, number=number, title=title, author=author,
                    source_session=source_session, summary=summary, created_at=_now(),
                    closed_at=None, current_rev=0, revisions=[], files={}, merge_info=None)
        return _submit(root, paper_dir, _safe(root, pr_id), meta, files, note)


def update_pr(workspace, paper_dir, pr_id, files, title=None, author=None, source_session=None,
              summary=None, note="", expected_rev=None):
    """Carry omitted files forward. Restoring the original base withdraws a change."""
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        if meta["status"] not in _ACTIVE or expected_rev not in (None, meta["current_rev"]):
            raise ValueError("Proposal is inactive or revision is stale")
        for key, value in dict(title=title, author=author, source_session=source_session,
                               summary=summary).items():
            if value is not None:
                meta[key] = value
        return _submit(root, paper_dir, folder, meta, files, note)


# Merge candidates ------------------------------------------------------------

def _marked(live, base, head):
    def lines(s):
        return s + "\n" if s and not s.endswith("\n") else s or ""
    return ("<<<<<<< live\n" + lines(live) + "||||||| base\n" + lines(base) +
            "=======\n" + lines(head) + ">>>>>>> proposal\n")


def _python_merge(live, base, head):
    """Group overlapping base intervals, applying independent edits in order."""
    original = base.splitlines(True)
    edits = []
    for side, text in enumerate((live, head)):
        rows = text.splitlines(True)
        for op, i, j, k, end in difflib.SequenceMatcher(None, original, rows, autojunk=False).get_opcodes():
            if op != "equal":
                edits.append((i, j, side, rows[k:end]))
    groups = []
    for edit in sorted(edits):
        i, j = edit[:2]
        if not groups or i > groups[-1][1] or (i == groups[-1][1] and groups[-1][0] != i):
            groups.append([i, j, [edit]])
        else:
            groups[-1][1] = max(groups[-1][1], j)
            groups[-1][2].append(edit)
    result, pos, count = [], 0, 0
    for start, stop, group in groups:
        result.extend(original[pos:start])
        versions = []
        for side in (0, 1):
            rows = original[start:stop]
            for i, j, which, replacement in reversed(group):
                if side == which:
                    rows[i-start:j-start] = replacement
            versions.append("".join(rows))
        a, b = versions
        before = "".join(original[start:stop])
        if a == b or b == before:
            result.append(a)
        elif a == before:
            result.append(b)
        else:
            count += 1
            result.append(_marked(a, before, b))
        pos = stop
    result.extend(original[pos:])
    return "".join(result), count


def _merge_lines(live, base, head):
    git = shutil.which("git")
    if not git:
        return _python_merge(live, base, head)
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in zip(("live", "base", "proposal"), (live, base, head)):
            (Path(tmp) / name).write_bytes(data.encode())
        proc = subprocess.run([git, "merge-file", "-p", "--diff3", "live", "base", "proposal"],
                              cwd=tmp, capture_output=True, timeout=30)
    if not 0 <= proc.returncode <= 127:
        raise ValueError(proc.stderr.decode(errors="replace") or "git merge-file failed")
    text = proc.stdout.decode()
    if proc.returncode:
        # Git coalesces adjacent edits. Only split them when both sides made
        # position-preserving substitutions on strictly disjoint line sets.
        a, b, c = (s.splitlines(True) for s in (live, base, head))
        if len(a) == len(b) == len(c) and all(x == y or z == y for x, y, z in zip(a, b, c)):
            direct = "".join(z if x == y else x for x, y, z in zip(a, b, c))
            if _python_merge(live, base, head) == (direct, 0):
                return direct, 0
    return text, proc.returncode


def _select(meta, selected):
    if selected is None:
        return list(meta["files"])
    if not isinstance(selected, (list, set, tuple)) or not selected:
        raise ValueError("Select at least one file")
    names = sorted({_name(n) for n in selected})
    if set(names) - meta["files"].keys():
        raise ValueError("Selection contains files outside the proposal")
    return names


def _candidate(base, live, head):
    result = dict(live_sha256=_sha(_bytes(live)), conflict_count=0)
    if live == head:
        return dict(result, status="already_applied", merged_text=live)
    if live == base:
        return dict(result, status="clean", merged_text=head)
    if None in (base, live, head):
        merged, count = _marked(live, base, head), 1
    else:
        merged, count = _merge_lines(live, base, head)
        count = max(count, len(re.findall(r"^<<<<<<<(?: |$)", merged, re.M)))
    if count:
        result.update(status="conflict", conflict_text=merged, conflict_count=count)
    else:
        result.update(status="auto_mergeable", merged_text=merged)
    return result


def _report(folder, paper, meta, names):
    files, texts = {}, {}
    for name in names:
        base, head = _versions(folder, meta["files"][name])
        live = _text(_optional(_live(paper, name, folder.parent.parent)))
        texts[name] = base, live, head
        files[name] = _candidate(base, live, head)
    states = {f["status"] for f in files.values()}
    overall = next(s for s in ("conflict", "auto_mergeable", "clean", "already_applied") if s in states)
    conflicts = [n for n, f in files.items() if f["status"] == "conflict"]
    return dict(overall_status=overall, files=files, conflicts=conflicts), texts


def check_pr_conflicts(workspace, paper_dir, pr_id, selected_files=None):
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        return _report(folder, Path(paper_dir).resolve(strict=True), meta, _select(meta, selected_files))[0]


# Review views ----------------------------------------------------------------

def _proposal_path(file):
    if _name(file) != file:
        raise ValueError("Expected a canonical proposal path")
    return file


def _edit_blocks(name, text):
    key = {"markdown": "chapter", "latex": "section"}.get(_kind(name))
    if key:
        for block in _server().source_blocks_for_edit(key, name, text):
            yield dict(start=block["raw_start"], end=block["raw_end"], kind=block["kind"],
                       start_line=block["start_line"], end_line=block["end_line"])


def _edit_versions(folder, meta, paper, name):
    info = meta["files"].get(name)
    if not info and (meta["status"] not in _ACTIVE or not name.endswith(".tex")):
        raise ValueError("File is outside the proposal")
    live = _text(_optional(_live(paper, name, folder.parent.parent)))
    if info:
        base, head = _versions(folder, info)
    elif live is not None:
        # First edit of a paragraph outside the proposal. Pin this exact live
        # version as both the candidate and the prospective merge base.
        base = head = live
        info = dict(kind="latex", action="modify", pr_sha256=_sha(live.encode()))
    else:
        raise ValueError("File is outside the proposal")
    return info, base, head, live


def get_pr_source(workspace, paper_dir, pr_id, file):
    """Read literal candidate text, never the auto-merged review rendering."""
    name = _proposal_path(file)
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        info, base, head, live = _edit_versions(folder, meta, Path(paper_dir).resolve(), name)
        active = meta["status"] in _ACTIVE
        state = _candidate(base, live, head) if active else {"status": "historical"}
        text = head or ""
        result = dict(ok=True, pr_id=pr_id, rev=meta["current_rev"], status=meta["status"],
                      editable=active and head is not None, file=name, kind=info["kind"],
                      action=info["action"], conflict_status=state["status"], content=text,
                      etag=_sha(text.encode()), live_sha256=_sha(_bytes(live)),
                      blocks=list(_edit_blocks(name, text)))
        if "conflict_text" in state:
            result["conflict_text"] = state["conflict_text"]
        return result


def edit_pr(workspace, paper_dir, pr_id, *, file, expected_rev, expected_etag, mode, content,
            start=None, end=None, expected_live_sha256=..., note=""):
    """Compare and save a single candidate under the same lock as CLI revisions."""
    name = _proposal_path(file)
    if type(expected_rev) is not int or not isinstance(expected_etag, str):
        raise ValueError("Expected revision number and candidate ETag")
    if mode not in ("file", "block", "resolve_conflict"):
        raise ValueError("Expected file, block or resolve_conflict")
    if not isinstance(note, str) or not isinstance(content, str):
        raise ValueError("Expected text content and note")
    _text(content)
    paper = Path(paper_dir).resolve(strict=True)
    with _store(workspace) as root:
        try:
            folder, meta = _load(root, pr_id)
        except FileNotFoundError:
            return dict(ok=False, status=409, conflict=True, error="Proposal no longer exists")
        info = meta["files"].get(name)
        revision = meta["current_rev"]

        def conflict(message, status=412):
            return dict(ok=False, status=status, conflict=True, current_rev=revision,
                        current_etag=info["pr_sha256"] if info else None, error=message)

        if meta["status"] not in _ACTIVE:
            return conflict("Proposal is no longer active", 409)
        if expected_rev != revision:
            return conflict("Proposal revision changed")
        new_file = not info
        if new_file and mode == "resolve_conflict":
            raise ValueError("Expected a conflicted file in this proposal")
        info, base, head, live = _edit_versions(folder, meta, paper, name)
        if head is None:
            raise ValueError("Expected a non-deleted file in this proposal")
        if expected_etag != info["pr_sha256"]:
            return conflict("Candidate text changed")
        if mode == "block":
            if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(head)
                    or not any(b["start"] == start and b["end"] == end for b in _edit_blocks(name, head))):
                raise ValueError("Select one exact candidate block")
            content = head[:start] + content + head[end:]
        path = _live(paper, name, root.parent)
        with _server().source_lock(path):
            rebase = {name: live} if new_file else {}
            if mode != "resolve_conflict" and expected_live_sha256 is not ...:
                if _sha(_bytes(live)) != expected_live_sha256 or _optional(path) != _bytes(live):
                    return conflict("Live file changed")
                if _candidate(base, live, head)["status"] == "conflict":
                    return conflict("Resolve the conflict before editing", 409)
            if mode == "resolve_conflict":
                live = _optional(path)
                if expected_live_sha256 != _sha(live):
                    return conflict("Live file changed. Review the latest conflict before resolving.")
                if _candidate(base, _text(live), head)["status"] != "conflict":
                    return conflict("This file no longer has a conflict", 409)
                if re.search(r"<{7}|\|{7}|={7}|>{7}", content):
                    raise ValueError("Remove all conflict markers before saving")
                rebase[name] = _text(live)
            if content == head:
                raise ValueError("No changes to save")
            try:
                pr = _submit(root, paper, folder, meta, {name: content},
                             note.strip() or f"Manual edit: {name}", rebase=rebase,
                             manual_file=None if note.strip() else name)
            except _SourceChanged:
                return conflict("Live file changed during resolution")
        return dict(ok=True, pr=pr, removed_file=name not in pr["files"])


def _word_markup(left, right):
    def tokens(s):
        return [latex._Token(html.escape(t), int(bool(t.strip()))) for t in _server().tokenize(s)]
    return latex._word_diff(tokens(left), tokens(right))


def _unified(old, new):
    matcher, groups = _groups(old, new)
    hunks = []
    for group in groups:
        _, i, _, k, _ = group[0]
        _, _, j, _, end = group[-1]
        a, b = i + int(i != j), k + int(k != end)
        lines = []
        hunks.append(dict(header=f"@@ -{a},{j-i} +{b},{end-k} @@", old_start=a, old_count=j-i,
                          new_start=b, new_count=end-k, lines=lines))
        for op, i, j, k, end in group:
            left = [t.rstrip("\r\n") for t in matcher.a[i:j]]
            right = [t.rstrip("\r\n") for t in matcher.b[k:end]]
            if op == "equal":
                for offset, s in enumerate(left):
                    lines.append(dict(type="ctx", old_line=i+offset+1, new_line=k+offset+1,
                                      text=s, html=html.escape(s)))
                continue
            pairs = [_word_markup(x, y) for x, y in zip(left, right)]
            for side, (rows, start, kind) in enumerate(((left, i, "del"), (right, k, "add"))):
                for idx, s in enumerate(rows):
                    markup = pairs[idx][side] if idx < len(pairs) else html.escape(s)
                    number = start + idx + 1
                    lines.append(dict(type=kind, old_line=None if side else number,
                                      new_line=number if side else None, text=s, html=markup))
    return hunks, _stats(groups)


def _tex_refs(paper, workspace, overlay):
    def read(name):
        if name in overlay:
            return overlay[name]
        return _text(_optional(_live(paper, name, workspace)))

    entry = _server().MAIN_TEX
    main = read(entry)
    if main is None:
        return None
    chapters = latex._chapters(paper, entry, main)
    blocks = [list(latex.section_blocks(read(n) or "", n == entry)) for n in chapters]
    return dict(labels=latex._references(blocks), macros=latex._macros(main))


def _markdown_diff(a, b):
    server = _server()
    kind = (b or a).kind
    before, after, inline, added, deleted = _word_markup(a.text if a else "", b.text if b else "")
    if kind == "table":
        if a and b:
            inline, before, after, _, _ = server.render_table_diff(a.table, b.table)
        else:
            before = latex._mark(server.render_clean_table(a.table), "del") if a else ""
            after = latex._mark(server.render_clean_table(b.table), "ins") if b else ""
            inline = before + after
    else:
        def wrap(markup):
            if kind == "code":
                return f'<pre class="md-code-block"><code>{markup}</code></pre>'
            return server.wrap_block_html(kind, server.format_rich_html(markup))
        before, after, inline = wrap(before) if a else "", wrap(after) if b else "", wrap(inline)
    return before, after, inline, added, deleted


def _render(name, old, new, refs):
    kind = _kind(name)
    if kind == "markdown":
        def parse(text):
            return [SimpleNamespace(kind=b["type"], **b) for b in _server().parse_markdown_blocks(text)]
    elif kind == "latex" and any(refs):
        def parse(text):
            return list(latex.section_blocks(text, name == _server().MAIN_TEX))
        refs = [latex._References(**r) if r else latex._References({}, {}) for r in refs]
    else:
        return []
    blocks = []
    for i, (a, b) in enumerate(latex._align(parse(old or ""), parse(new or "")), 1):
        ident = f"{latex.section_id(name)}-{i}"
        left, right = a.raw if a else "", b.raw if b else ""
        if kind == "markdown":
            before, after, inline, added, deleted = _markdown_diff(a, b)
            status = "insert" if not a else "delete" if not b else "equal" if left == right else "replace"
        else:
            diff = latex._block_diff(a, b, refs[0], refs[1], ident)
            before, after, inline = diff["sbs"]["left"], diff["sbs"]["right"], diff["inline"]
            added, deleted, status = diff["added"], diff["deleted"], diff["status"]
        block = b or a
        blocks.append(dict(id=ident, kind=block.kind, status=status, old_html=before,
                           start=b.raw_start if b else None, end=b.raw_end if b else None,
                           new_html=after, inline_html=inline, old_raw=left, new_raw=right,
                           added=added, deleted=deleted, start_line=block.start_line, end_line=block.end_line))
    return blocks


def get_pr_detail(workspace, paper_dir, pr_id):
    """Return metadata, a conflict report, and a path-keyed map of review deltas."""
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        paper = Path(paper_dir).resolve()
        active = meta["status"] in _ACTIVE
        frozen = meta.get("render_refs", (None, None))
        report = None
        if active:
            report, texts = _report(folder, paper, meta, meta["files"])
            if "render_refs" in meta:
                overlay = {n: r["merged_text"] for n, r in report["files"].items() if "merged_text" in r}
                refs = (_tex_refs(paper, root.parent, {}), _tex_refs(paper, root.parent, overlay))
            else:
                refs = frozen
        files = {}
        for name, info in meta["files"].items():
            if active:
                state = report["files"][name]
                base, live, head = texts[name]
            else:
                base, head = _versions(folder, info)
                try:
                    digest = _sha(_optional(_live(paper, name, root.parent)))
                except (OSError, ValueError, RuntimeError):
                    digest = None
                state = dict(status="historical", live_sha256=digest, conflict_count=0)
            historical = not active or state["status"] == "conflict"
            old, new = (base, head) if historical else (live, state["merged_text"])
            hunks, stats = _unified(old, new)
            item = dict(info, **stats, hunks_count=len(hunks),
                        base_stats={k: info[k] for k in ("added", "deleted", "hunks")},
                        live_sha256=state["live_sha256"], conflict_status=state["status"],
                        conflict_count=state["conflict_count"], unified_hunks=hunks,
                        rendered_blocks=_render(name, old, new, frozen if historical else refs))
            if "conflict_text" in state:
                item["conflict_text"] = state["conflict_text"]
            files[name] = item
        return dict(ok=True, pr=meta, files=files, conflicts=report,
                    overall_status=report["overall_status"] if report else "historical",
                    **latex._totals(files.values()))


# Isolated preview builds -----------------------------------------------------

def _sources(paper, workspace, main_tex, pdf):
    """Hash the actual inputs copied to the sandbox, including local styles and figures."""
    excluded = {pdf, paper / "main.pdf", paper / Path(main_tex).with_suffix(".pdf")}
    for directory, dirs, names in os.walk(paper):
        here = Path(directory)
        dirs[:] = [d for d in dirs if d != ".git" and not latex._cache_path(Path(d)) and not (here / d).is_symlink()
                   and here / d != workspace and not (here == workspace and d in _STORAGE)]
        for name in names:
            path = here / name
            if (path in excluded or path.is_symlink() or not path.is_file() or latex._is_output(Path(name))
                    or name == ".DS_Store" or (here == workspace and name in _STORAGE)):
                continue
            yield path.relative_to(paper).as_posix(), path


def _hash_sources(paper, workspace, main_tex, pdf):
    return {n: _sha(p.read_bytes()) for n, p in _sources(paper, workspace, main_tex, pdf)}


def _compile_stats(log):
    pages = re.search(r"Output written on .*?\((\d+) pages?[,)]", log, re.S)
    return dict(pages=int(pages[1]) if pages else None,
                overfull_count=len(re.findall(r"Overfull \\hbox", log)),
                undefined_refs=len(re.findall(r"Warning: Reference .* undefined", log)),
                undefined_cites=len(re.findall(r"Warning: Citation .* undefined", log)))


def _cached(pdf):
    try:
        info = latex._read_json(pdf.with_suffix(".json"))
        if info["pdf_sha256"] == _sha(pdf.read_bytes()) and "pages" in info:
            return info
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return None


def public_preview(info):
    return {k: v for k, v in info.items() if not k.startswith("synctex_") and k != "selection"}


def _refused(report):
    return dict(ok=False, status=409, error="Resolve selected conflicts first",
                conflicts=report["conflicts"])


def preview_key(mode, live, rev, names, main_tex):
    return _sha(json.dumps([mode, live, rev, names, main_tex], sort_keys=True).encode())


def locate_pr(workspace, paper, pr_id, main_tex, pdf, mode, filename, point):
    """Freeze candidate texts under the store lock. Never compile during a lookup."""
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        if meta["status"] not in _ACTIVE:
            return "readonly"
        rev = meta["current_rev"]
        cache = _safe(folder, "preview")
        preview = info = None
        sources, conflicts, skip, hashes = {}, {}, set(), {}
        inputs = dict(_sources(paper, root.parent, main_tex, pdf))
        if mode == "preview":
            live = {n: _sha(p.read_bytes()) for n, p in inputs.items()}
            if not filename:
                key = preview_key(mode, live, rev, list(meta["files"]), main_tex)
                filename = f"preview_{key}.pdf"
            path = _safe(cache, filename)
            _safe(cache, path.with_suffix(".json").name)
            info = _cached(path)
            if info:
                selected = info.get("selection", list(meta["files"]))
                key = preview_key(mode, live, rev, selected, main_tex)
                if filename == f"preview_{key}.pdf":
                    preview = path
                skip.update(meta["files"].keys() - set(selected))
        for name in sorted(inputs.keys() | meta["files"].keys()):
            if not name.endswith(".tex") or any(p.startswith(".") for p in Path(name).parts):
                continue
            try:
                _, base, head, current = _edit_versions(folder, meta, paper, name)
            except ValueError:
                if name in meta["files"]:
                    raise
                continue  # Unrelated non-text assets with a .tex suffix.
            if name in meta["files"]:
                state = _candidate(base, current, head)
                if state["status"] == "conflict":
                    conflicts[name] = current or ""
                if state.get("merged_text") != head:
                    skip.add(name)  # The sandbox may have inserted live lines.
            if head is None:
                continue
            sources[name] = head
            hashes[name] = _sha(_bytes(current))
    hit = latex.locate_pdf_source(paper, main_tex, sources, pdf=preview, info=info, skip_sync=skip, **point)
    if not hit:
        if conflicts and latex.locate_pdf_source(paper, main_tex, conflicts, **point):
            return "conflict"
        return "not_found"
    if hit["file"] in conflicts:
        return "conflict"
    return dict(hit, rev=rev, etag=_sha(hit["content"].encode()), live_sha256=hashes[hit["file"]])


def build_pr_pdf(workspace, paper_dir, pr_id, mode="redline", selected_files=None, force=False,
                 main_tex="main.tex", pdf_path=None, page_limit=None, expected_rev=None):
    """Compile trusted inputs in a disposable tree. Publish only fingerprinted PDFs."""
    result = dict(ok=False, mode=mode, cached=False, page_limit=page_limit)
    if mode not in ("redline", "preview"):
        return dict(result, status=400, error="Expected redline or preview")
    ws, paper = Path(workspace).resolve(), Path(paper_dir).resolve()
    try:
        if not _live(paper, latex.validate_main(main_tex), ws).is_file():
            return dict(result, available=False, error=f"Missing entry point: {main_tex}")
        pdf = Path(pdf_path).resolve() if pdf_path else paper / "main.pdf"
        with _store(ws) as root:
            folder, meta = _load(root, pr_id)
            if expected_rev is not None and (meta["current_rev"] != expected_rev or meta["status"] not in _ACTIVE):
                return dict(result, status=409, error="Proposal changed. Retry the build.")
            cache = _safe(folder, "preview")
            names = _select(meta, selected_files)
            report, texts = _report(folder, paper, meta, names)
            if report["conflicts"]:
                return {**result, **_refused(report)}
            live = _hash_sources(paper, ws, main_tex, pdf)
            if any(live.get(n) != _sha(_bytes(texts[n][1])) for n in names):
                return dict(result, status=409, error="Live sources changed. Retry the build.")

        def output(kind):
            digest = preview_key(kind, live, meta["current_rev"], names, main_tex)
            return _safe(cache, f"{kind}_{digest}.pdf")

        # Slow builds only hold the per-proposal cache lock.
        with latex._locked(_safe(cache, ".lock")), ExitStack() as staging:
            dest = output(mode)
            info = None if force else _cached(dest)
            result["cached"] = bool(info)
            if not info:
                tmp = staging.enter_context(tempfile.TemporaryDirectory(dir=cache, prefix=".build-"))
                staged = Path(tmp) / "source"
                staged.mkdir()
                for name, digest in live.items():
                    data = _safe(paper, name).read_bytes()
                    if _sha(data) != digest:
                        raise ValueError("Inputs changed while staging")
                    path = staged / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                base = latex._sources(staged, main_tex)[0] if mode == "redline" else None
                for name, state in report["files"].items():
                    path = staged / name
                    if state["merged_text"] is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(state["merged_text"].encode())
                if mode == "preview":
                    built, log = latex.compile_pdf(staged, main_tex, warm_cache=_safe(cache, ".warm_preview"))
                    log_file = staged / Path(main_tex).with_suffix(".log")
                    if log_file.is_file():
                        log = log_file.read_text(errors="replace")
                    info = _compile_stats(log)
                    # Preserve diagnostics before the disposable build tree is removed.
                    info["log"] = "\n".join(line for line in log.splitlines() if re.search(
                        r"Warning:|^Overfull |^Output written on ", line))[-5000:]
                    info["pages"] = latex._pages(built) or info["pages"]
                else:
                    red = Path(tmp) / "redline"
                    red.mkdir()
                    target = latex._sources(staged, main_tex)[0]
                    # _compile flattens both sides, combines bibliographies and
                    # links resources only from our disposable copy.
                    pages = latex._compile(red, staged, ws, main_tex, base, target,
                                           warm_cache=_safe(cache, ".warm_redline"))
                    built = red / "redline.pdf"
                    if pages is None:
                        pages = _compile_stats((red / "redline.log").read_text(errors="replace"))["pages"]
                    info = dict(pages=pages)
                info["pdf_sha256"] = _sha(built.read_bytes())
            with _store(ws) as root:
                current = _load(root, pr_id)[1]
                if (current["current_rev"] != meta["current_rev"] or
                        _hash_sources(paper, ws, main_tex, pdf) != live):
                    return dict(result, status=409, error="Inputs changed. Retry the build.")
                if not result["cached"]:
                    if mode == "preview":
                        latex.publish_synctex(built, dest, info)
                    info["selection"] = names
                    os.replace(built, dest)
                    latex._write_json(dest.with_suffix(".json"), info)
                mtime = dest.stat().st_mtime
            base_pages = latex._pages(pdf)
            preview = info if mode == "preview" else _cached(output("preview"))
            count = preview["pages"] if preview else None
            delta = count - base_pages if count is not None and base_pages is not None else None
            result.update(public_preview(info), ok=True, available=True, pdf_path=str(dest), mtime=mtime,
                          base_pages=base_pages, page_delta=delta, rev=meta["current_rev"])
            if mode == "redline":
                result.update(redline_pages=info["pages"], preview_pages=count)
            return result
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**result, **latex.build_error(exc), "available": not isinstance(exc, FileNotFoundError)}


# Publication -----------------------------------------------------------------

def _latest(root, tex):
    if tex:
        path = _safe(root, "manifest.json")
        manifest = latex._read_json(path) if path.exists() else {"versions": []}
        ids = [entry["id"] for entry in manifest["versions"]]
    else:
        manifest, ids = None, _server().list_versions(root)
    if not ids:
        return None, None
    last = ids[-1]
    if last in ids[:-1] or last == "live" or not re.fullmatch(r"[A-Za-z0-9_-]+", last):
        raise ValueError("Invalid latest snapshot")
    directory = _safe(root, last)
    if not directory.is_dir():
        raise ValueError("Missing latest snapshot")
    return directory, manifest


def _sync(undo, root, changes, tex=False, pages=None):
    directory, manifest = _latest(root, tex)
    if not directory or not changes:
        return None
    if tex:
        entry = manifest["versions"][-1]
        hashes = entry["files_sha256"]
    for name, data in changes.items():
        _publish(undo, _safe(directory, name), data)
        if tex:
            if data is None:
                hashes.pop(name, None)
            else:
                hashes[name] = _sha(data)
    if tex:
        if "main.pdf" in changes:
            entry["pages"] = pages
        entry["updated_at"] = _now()
        _publish(undo, root / "manifest.json", _json(manifest))
    return directory.name


def _snapshot_md(undo, ws, paper, root, label, changes):
    """Mirror snapshot_markdown without changing the running server's globals."""
    path = _safe(ws, "review_config.json")
    original = _optional(path)
    cfg = _server().load_config(ws)
    chapters = cfg.get("chapters", [])
    if chapters:
        names = {_name(ch["file"]) for ch in chapters} | set(changes)
    else:
        names = {n for n, _ in _sources(paper, ws, "main.tex", None)
                 if Path(n).suffix.lower() in _MD}
    version = _server().next_md_version(p.name for p in root.iterdir())
    cfg.setdefault("version_labels", {})[version] = label
    with tempfile.TemporaryDirectory(dir=root, prefix=".snapshot-") as tmp:
        staged = Path(tmp) / version
        staged.mkdir()
        for name in sorted(names):
            if name in changes and changes[name] is None:
                continue
            data = _live(paper, name, ws).read_bytes()
            dest = staged / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        staged.rename(root / version)
        undo.callback(shutil.rmtree, root / version)
        if _optional(path) != original:
            raise ValueError("Configuration changed during snapshot")
        _publish(undo, path, _json(cfg))
    return version


def _undo_tex_snapshot(root, version, original):
    with latex._locked(root):
        current = latex._manifest(root)
        if current and current[-1] == version:
            _restore(root / "manifest.json", original, 0o600)
            shutil.rmtree(_safe(root, version["id"]))


def _invalidate(ws):
    cache = _safe(ws, "en_diffs")
    if cache.is_dir():
        for path in cache.iterdir():
            if path.name.endswith((".pdf", ".meta.json")) and path.is_file():
                path.unlink(missing_ok=True)


def _pdf_dest(ws, paper, pdf_path):
    pdf = Path(pdf_path).absolute() if pdf_path else paper / "main.pdf"
    pdf = pdf.parent.resolve() / pdf.name
    if (pdf.suffix.lower() != ".pdf" or pdf.is_symlink() or latex._cache_path(pdf) or
            any(pdf.is_relative_to(ws / key) for key in _STORAGE)):
        raise ValueError("Invalid live PDF destination")
    return pdf


def merge_pr(workspace, paper_dir, pr_id, selected_files=None, expected_rev=None, create_snapshot=False,
             snapshot_label=None, sync_latest=True, rebuild_pdf=True, main_tex="main.tex", pdf_path=None):
    """Recheck under lock, publish selected candidates and roll back failed builds."""
    ws, paper = Path(workspace).resolve(), Path(paper_dir).resolve(strict=True)
    server = _server()
    with _store(ws) as root, server.BUILD_LOCK, ExitStack() as locks:
        folder, meta = _load(root, pr_id)
        if meta["status"] not in _ACTIVE:
            return dict(ok=False, status=409, error="Proposal is no longer active")
        if expected_rev is not None and expected_rev != meta["current_rev"]:
            return dict(ok=False, status=409, error="Stale proposal revision")
        names = _select(meta, selected_files)
        main = _live(paper, latex.validate_main(main_tex), ws)
        pdf = _pdf_dest(ws, paper, pdf_path)
        md_root, en_root = _safe(ws, "versions"), _safe(ws, "en_versions")
        md_names = {n for n in names if _kind(n) == "markdown"}
        # Existing editors take version locks before source locks. The LaTeX
        # snapshot helper acquires its own non-reentrant version lock.
        if md_root.exists() and (create_snapshot or sync_latest):
            locks.enter_context(latex._locked(md_root))
        if en_root.exists() and sync_latest and not create_snapshot:
            locks.enter_context(latex._locked(en_root))
        paths = {n: _live(paper, n, ws) for n in names}
        for path in sorted(paths.values()):
            locks.enter_context(server.source_lock(path))
        report, texts = _report(folder, paper, meta, names)
        if report["conflicts"]:
            return _refused(report)
        candidates = {n: _bytes(state["merged_text"]) for n, state in report["files"].items()}
        was_tex = main.is_file()
        is_tex = candidates[main_tex] is not None if main_tex in candidates else was_tex
        if was_tex and not is_tex and rebuild_pdf:
            return dict(ok=False, status=422, rolled_back=True, error="Cannot rebuild without entry point", log="")
        md = {n: candidates[n] for n in md_names}
        tex = {n: data for n, data in candidates.items() if Path(n).suffix.lower() in _TEX}
        label = snapshot_label or f"PR #{meta['number']}: {meta['title']}"
        snapshots = {}
        built, pages = False, None
        try:
            with ExitStack() as undo:
                for name, path in paths.items():
                    _publish(undo, path, candidates[name], expected=_bytes(texts[name][1]))
                if is_tex and rebuild_pdf:
                    previous_pdf = _optional(pdf)
                    mode = pdf.stat().st_mode & 0o777 if previous_pdf is not None else None
                    log = latex.rebuild_pdf(ws, paper, main_tex, pdf)
                    undo.callback(_restore, pdf, previous_pdf, mode)
                    pages = latex._pages(pdf) or _compile_stats(log)["pages"]
                    tex["main.pdf"] = pdf.read_bytes()
                    built = True
                for name, path in paths.items():
                    _check_live(path, candidates[name])
                if create_snapshot:
                    if not is_tex or (md and md_root.exists()):
                        if not md_root.exists():
                            md_root.mkdir()
                            locks.enter_context(latex._locked(md_root))
                        snapshots["markdown"] = _snapshot_md(undo, ws, paper, md_root, label, md)
                    if is_tex:
                        original = _optional(_safe(en_root, "manifest.json"))
                        version = latex.snapshot_en_version(ws, paper, label=label, main_tex=main_tex, pdf_path=pdf)
                        undo.callback(_undo_tex_snapshot, en_root, version, original)
                        snapshots["latex"] = version["id"]
                elif sync_latest:
                    if md and md_root.exists():
                        snapshots["markdown"] = _sync(undo, md_root, md)
                    if tex and en_root.exists():
                        snapshots["latex"] = _sync(undo, en_root, tex, tex=True, pages=pages)
                    if tex:
                        _invalidate(ws)
                now = _now()
                strategy = "three-way" if report["overall_status"] == "auto_mergeable" else "fast-forward"
                created = snapshots.get("latex") or snapshots.get("markdown")
                info = dict(merged_at=now, merged_files=names,
                            skipped_files=sorted(meta["files"].keys() - set(names)),
                            merge_strategy=strategy, created_snapshot=created if create_snapshot else None,
                            synced_latest=not create_snapshot and any(snapshots.values()),
                            snapshot_ids=snapshots, pdf_rebuilt=built, pages=pages)
                meta.update(status="merged", merge_info=info, updated_at=now, closed_at=now)
                _publish(undo, folder / "meta.json", _json(meta))
                undo.pop_all()
            return dict(ok=True, pr=meta, merge_info=info)
        except _SourceChanged as exc:
            return dict(ok=False, status=409, error=str(exc))
        except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
            return dict(latex.build_error(exc), status=422, rolled_back=True)


# Review workflow -------------------------------------------------------------

def _transition(workspace, pr_id, allowed, target, note):
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        if meta["status"] not in allowed:
            return dict(ok=False, status=409, error=f"Cannot change {meta['status']} to {target}")
        now = _now()
        meta.update(status=target, updated_at=now, closed_at=now if target == "closed" else None)
        if target == "closed":
            meta["close_reason"] = note
        if target == "changes_requested":
            meta["review_note"] = note
        latex._write_json(folder / "meta.json", meta)
        return dict(ok=True, pr=meta)


def close_pr(workspace, pr_id, reason=""):
    return _transition(workspace, pr_id, _ACTIVE, "closed", reason)


def reopen_pr(workspace, pr_id):
    return _transition(workspace, pr_id, ("closed",), "open", "")


def request_changes_pr(workspace, pr_id, note=""):
    return _transition(workspace, pr_id, _ACTIVE, "changes_requested", note)


def _validate_highlights(items):
    limits = dict(id=96, quote=16384, prefix=60, suffix=60, section=512,
                  pdf_fingerprint=512, created_at=40)
    keys = {*limits, "page"}
    if not isinstance(items, list) or len(items) > 5000:
        raise ValueError("Expected an array of up to 5000 highlights")
    ids = set()
    for h in items:
        if not isinstance(h, dict) or set(h) not in (keys, keys - {"section"}):
            raise ValueError("Invalid highlight fields")
        if type(h["page"]) is not int or not 1 <= h["page"] <= 1000000:
            raise ValueError("Invalid highlight page")
        for key, limit in limits.items():
            text = h.get(key, "")
            if _text(text) is None or len(text) > limit:
                raise ValueError(f"Invalid highlight {key}")
        if not re.fullmatch(r"hl_[a-zA-Z0-9_-]+", h["id"]) or h["id"] in ids:
            raise ValueError("Invalid or duplicate highlight ID")
        ids.add(h["id"])
        if not h["quote"].strip() or not h["pdf_fingerprint"].strip():
            raise ValueError("Empty highlight text or fingerprint")
        stamp = h["created_at"]
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", stamp):
            raise ValueError("Expected UTC timestamp")
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _highlights(path):
    data = _server().read_notes(path)
    items = json.loads(data)
    _validate_highlights(items)
    return dict(ok=True, highlights=items, etag=_server().etag(data))


def _save_highlights(path, items, expected_etag):
    current = _highlights(path)
    if expected_etag != current["etag"]:
        return dict(current, ok=False, status=412, error="Highlights changed. Reload highlights.")
    _validate_highlights(items)
    data = _json(items)
    if len(data) > _server().MAX_ANNOTATION_BYTES:
        raise ValueError("Highlights exceed storage limit")
    _server().atomic_save(path, data)
    return dict(ok=True, highlights=items, etag=_server().etag(data))


def get_pr_highlights(workspace, pr_id):
    with _store(workspace) as root:
        return _highlights(_safe(_load(root, pr_id)[0], "highlights.json"))


def save_pr_highlights(workspace, pr_id, highlights, expected_etag, expected_rev=None):
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        if expected_rev is not None and (meta["current_rev"] != expected_rev or meta["status"] not in _ACTIVE):
            return dict(ok=False, status=409, error="Stale preview")
        return _save_highlights(_safe(folder, "highlights.json"), highlights, expected_etag)


def _comments(folder):
    data = _safe(folder, "comments.json").read_bytes()
    return dict(comments=json.loads(data), etag=_server().etag(data))


def get_pr_comments(workspace, pr_id):
    with _store(workspace) as root:
        return _comments(_load(root, pr_id)[0])


def save_pr_comments(workspace, pr_id, comments, expected_etag=None):
    """Replace the review array. Omit a comment to delete it."""
    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        current = _comments(folder)
        if expected_etag is not None and expected_etag != current["etag"]:
            return dict(current, ok=False, status=412, error="Review changed. Reload comments.")
        if not isinstance(comments, list):
            raise ValueError("Expected an array of comments")
        prior = {c["id"]: c for c in current["comments"]}
        valid_files = {n for rev in meta["revisions"] for n in rev["files"]}
        saved, ids, now = [], set(), _now()
        for c in comments:
            if not isinstance(c, dict):
                raise ValueError("Expected a comment object")
            key = c.get("id") or uuid.uuid4().hex
            if not isinstance(key, str) or key in ids:
                raise ValueError("Invalid or duplicate comment id")
            ids.add(key)
            old = prior.get(key, {})
            item = dict(id=key, file=_name(c.get("file")), side=c.get("side", "right"),
                        line=c.get("line"), start_line=c.get("start_line"), end_line=c.get("end_line"),
                        quote=c.get("quote", ""), body=c.get("body"), author=c.get("author", "reviewer"),
                        status=c.get("status", "open"), created_at=old.get("created_at", now),
                        updated_at=old.get("updated_at", now))
            if (item["file"] not in valid_files or item["status"] not in ("open", "resolved")
                    or not all(isinstance(item[k], str) for k in ("quote", "side", "body", "author"))
                    or not item["body"].strip()):
                raise ValueError("Invalid review comment")
            for field in ("line", "start_line", "end_line"):
                number = item[field]
                if number is not None and (type(number) is not int or number < 1):
                    raise ValueError("Invalid comment line")
            if item["start_line"] and item["end_line"] and item["start_line"] > item["end_line"]:
                raise ValueError("Invalid line range")
            if old != item:
                item["updated_at"] = now
            saved.append(item)
        data = _json(saved)
        _server().atomic_save(folder / "comments.json", data)
        return dict(ok=True, comments=saved, etag=_server().etag(data))


def export_review_feedback(workspace, pr_id, note="", base_url="", lang="en"):
    """Render open comments in source order and a shell-quoted resubmission command."""
    def tr(key, **params):
        return ui_i18n.translate("zh" if lang == "zh" else "en", "pr." + key, **params)

    with _store(workspace) as root:
        folder, meta = _load(root, pr_id)
        comments = _comments(folder)["comments"]
    rev = meta["current_rev"]
    out = [f"# PR #{meta['number']} — {meta['title']}", "", tr("revision", number=rev)]
    if base_url:
        out.append(f"{base_url.rstrip('/')}/prs/{pr_id}")
    if note:
        out.extend(["", "## " + tr("reviewerNote"), "", note])
    last = None
    for c in sorted(comments, key=lambda x: (x["file"], x["start_line"] or x["line"] or 0)):
        if c["status"] != "open":
            continue
        if last != c["file"]:
            last = c["file"]
            out.extend(["", f"## `{last}`"])
        start = c["start_line"] or c["line"]
        location = f"L{start}" if start else tr("file")
        side = tr(c["side"]) if c["side"] in ("left", "right") else c["side"]
        if c["end_line"] and c["end_line"] != start:
            location += f"–L{c['end_line']}"
        out.extend(["", f"**{location} ({side}) · {c['author']}**", ""])
        if c["quote"]:
            out.extend(["> " + c["quote"].replace("\n", "\n> "), ""])
        out.append(c["body"])
    command = shlex.join(["python3", "scripts/submit_pr.py", "--pr", pr_id,
                          "--workspace", str(workspace), "--stdin-json"])
    out.extend(["", "## " + tr("submit", number=rev + 1), "", tr("instructions"), tr("payload"),
                "", "```sh", command, "```", ""])
    return "\n".join(out)
