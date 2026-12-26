#!/usr/bin/env python3
r"""LaTeX review backend. All public functions accept str or Path roots.

list_en_versions returns manifest entries oldest first, followed by virtual live.
snapshot_en_version returns the new entry. get_en_version_dir returns a Path.
build_redline_pdf returns a JSON-ready result (including an absolute pdf_path).
build_en_section_diff returns {ok, base_v, target_v, added, deleted, sections}.
Sections have id, title, file, added, deleted, raw={left,right} and blocks.
Each block has id, kind, status (equal/insert/delete/replace), added, deleted,
raw={left,right} (literal TeX), spans={left,right} (half-open Unicode offsets
and inclusive one-based line numbers, or null when that side is absent),
sbs={left,right}, inline and clean (escaped HTML fragments). Use textContent
for raw, innerHTML for rendered modes, then KaTeX auto-render with $$ before $.
Counts include words, numbers and atomic formulas, citations and references,
excluding punctuation, spacing and TeX layout. clean is always the target.

Run latex_diff.py {snapshot,list,section-diff,redline} --help for JSON CLI options.
"""
from __future__ import annotations

import argparse
import difflib
import errno
import fcntl
import gzip
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
import zlib
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

__all__ = [
    "list_en_versions", "snapshot_en_version", "get_en_version_dir",
    "build_redline_pdf", "build_en_section_diff", "section_files", "section_blocks", "locate_pdf_source",
]

_LOCKS = {}
_GUARD = threading.Lock()


@contextmanager
def _locked(path):
    # flock also protects independent CLI/server processes. Lock the versions
    # directory itself for numbering so no extra file is needed in the manifest.
    with _GUARD:
        lock = _LOCKS.setdefault(path, threading.Lock())
    with lock:
        flags = os.O_RDONLY if path.is_dir() else os.O_CREAT | os.O_RDWR
        fd = os.open(path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _write_json(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        staged.replace(path)


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _pages(pdf):
    if not pdf.is_file() or not shutil.which("pdfinfo"):
        return None
    try:
        info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, timeout=15, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(rb"^Pages:\s+(\d+)", info.stdout, re.M)
    return int(match[1]) if match else None


_INPUT = re.compile(r"\\(?:input|include)\s*\{([^{}]+)\}")
_BIB = re.compile(r"\\(?:bibliography|addbibresource)(?:\[[^]]*\])?\s*\{([^{}]+)\}")
_BEGIN = re.compile(r"\\begin\s*\{document\}")


def validate_main(name):
    if Path(name).name != name or not name.endswith(".tex") or name.startswith("-") or _cache_path(Path(name)):
        raise ValueError("Expected a .tex filename inside --paper-dir")
    return name


def _cache_path(path):
    return any(p.casefold() == "build_cache" or p.casefold().startswith(".warm_") for p in path.parts)


def _relative(name, extension):
    path = Path(name.strip())
    if not path.name or path.is_absolute() or ".." in path.parts or "\\" in name or _cache_path(path):
        raise ValueError(f"Expected a local input path: {name!r}")
    return path.as_posix() + ("" if path.suffix == extension else extension)


def _chapters(root, main_tex, source):
    names = [_relative(m[1], ".tex") for m in _INPUT.finditer(_uncomment(source))]
    if not names:
        names = sorted(p.relative_to(root).as_posix() for p in (root / "sections").glob("*.tex")
                       if not _cache_path(p.relative_to(root)))
    if not names:
        names = sorted(p.name for p in root.glob("*.tex") if p.name != main_tex and not _cache_path(Path(p.name)))
    # A single-file paper still has a reviewable document body.
    return list(dict.fromkeys(names)) or [main_tex]


def section_id(name):
    return "tex-" + hashlib.sha256(name.encode()).hexdigest()[:16]


def section_files(paper, main_tex):
    """The only editable TeX units are sections discovered from the live entry point."""
    source = (paper / validate_main(main_tex)).read_bytes().decode("utf-8")
    return {section_id(name): name for name in _chapters(paper, main_tex, source)}


def _sources(root, main_tex):
    """Freeze the entry point, included files (including nested inputs) and bibliographies."""
    files = {}

    def read(name):
        path = root / name
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or _cache_path(resolved.relative_to(root)):
            raise ValueError(f"Source outside paper directory: {name}")
        files[name] = path.read_bytes()
        return files[name]

    def visit(name):
        if name in files:
            return
        source = read(name).decode("utf-8")
        text = _uncomment(source)
        for m in _BIB.finditer(text):
            for key in m[1].split(","):
                bib = _relative(key, ".bib")
                if (root / bib).is_file():
                    read(bib)
        for m in _INPUT.finditer(text):
            visit(_relative(m[1], ".tex"))

    visit(validate_main(main_tex))
    chapters = _chapters(root, main_tex, files[main_tex].decode("utf-8"))
    for name in chapters:
        visit(name)
    return files, chapters


def _hashes(files):
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def _manifest(root):
    path = root / "manifest.json"
    return _read_json(path)["versions"] if path.exists() else []


def get_en_version_dir(workspace, paper_dir, ver_id, main_tex="main.tex"):
    """Resolve only known snapshots and the live source directory."""
    if ver_id == "live":
        path = Path(paper_dir).resolve()
    elif isinstance(ver_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", ver_id):
        root = Path(workspace).resolve() / "en_versions"
        path = root / ver_id
        if path.is_symlink() or not any(v["id"] == ver_id for v in _manifest(root)):
            raise ValueError(f"Unknown LaTeX version: {ver_id!r}")
    else:
        raise ValueError(f"Invalid LaTeX version: {ver_id!r}")
    if not (path / validate_main(main_tex)).is_file():
        raise FileNotFoundError(f"{main_tex} unavailable for version {ver_id}")
    return path


def _revision(paper, main_tex, pdf_path):
    files, _ = _sources(paper, main_tex)
    pdf = Path(pdf_path) if pdf_path else paper / "main.pdf"
    if pdf.is_file():
        files["main.pdf"] = pdf.read_bytes()
    return files, pdf


def list_en_versions(workspace, paper_dir, main_tex="main.tex", pdf_path=None):
    """Only the returned list includes live. The manifest contains snapshots only."""
    paper = get_en_version_dir(workspace, paper_dir, "live", main_tex)
    files, pdf = _revision(paper, main_tex, pdf_path)
    live = dict(id="live", label="live", created_at=None,
                pages=_pages(pdf), files_sha256=_hashes(files))
    return [*_manifest(Path(workspace) / "en_versions"), live]


def snapshot_en_version(workspace, paper_dir, label=None, main_tex="main.tex", prefix="en-v", pdf_path=None):
    """Stage a new revision and publish the ordered manifest last."""
    if not isinstance(prefix, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", prefix):
        raise ValueError("Snapshot prefixes may contain letters, digits, '_' and '-'")
    pattern = re.compile(re.escape(prefix) + r"([1-9]\d*)")
    root = Path(workspace).resolve() / "en_versions"
    root.mkdir(parents=True, exist_ok=True)
    paper = get_en_version_dir(workspace, paper_dir, "live", main_tex)
    with _locked(root):
        entries = _manifest(root)
        existing = {v["id"] for v in entries} | {p.name for p in root.iterdir()}
        number = max((int(m[1]) for name in existing if (m := pattern.fullmatch(name))), default=0) + 1
        ver_id = f"{prefix}{number}"
        default = "Initial LaTeX Snapshot" if number == 1 else "LaTeX Snapshot"
        files, _ = _revision(paper, main_tex, pdf_path)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            staged = Path(tmp) / ver_id
            for name, data in files.items():
                out = staged / name
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
            entry = dict(id=ver_id, label=label or f"{ver_id} · {default}",
                         created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         pages=_pages(staged / "main.pdf"), files_sha256=_hashes(files))
            # Only generated labels can be localized. Historical and explicit labels are opaque.
            if not label:
                entry["default_label"] = "initial" if number == 1 else "snapshot"
            staged.rename(root / ver_id)
            try:
                _write_json(root / "manifest.json", {"versions": [*entries, entry]})
            except BaseException:
                (root / ver_id).rename(staged)
                raise
        return entry


# Redlines -------------------------------------------------------------------

def _flatten(files, main_tex):
    def expand(name, ancestors):
        if name in ancestors:
            raise ValueError(f"Circular LaTeX input: {name}")
        source = files[name].decode("utf-8")
        # Leave commented commands intact and use the original offsets for replacements.
        chunks, pos = [], 0
        for match in _INPUT.finditer(_mask_comments(source)):
            child = _relative(match[1], ".tex")
            chunks.extend([source[pos:match.start()], "\n", expand(child, ancestors | {name}), "\n"])
            pos = match.end()
        return "".join([*chunks, source[pos:]])
    return expand(main_tex, set())


_BUILD_OUTPUTS = {".aux", ".log", ".blg", ".bbl", ".out", ".toc", ".fls", ".fdb_latexmk",
                  ".synctex", ".bcf", ".lof", ".lot", ".nav", ".snm", ".vrb", ".idx", ".ind"}


def _is_output(path):
    return (_cache_path(path) or path.suffix.lower() in _BUILD_OUTPUTS
            or path.name.lower().endswith((".synctex.gz", ".run.xml")))


def _assets(paper, workspace, main_tex):
    """Enumerate individual resources so no staged directory points into the live tree."""
    storage = {"prs", "en_versions", "en_diffs", "live_synctex", "versions"}
    excluded = {"main.pdf", Path(main_tex).with_suffix(".pdf").name}
    for directory, dirs, names in os.walk(paper):
        here = Path(directory)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not _cache_path(Path(d))
                         and here / d != workspace and not (here == workspace and d in storage))
        for name in sorted(names):
            path = here / name
            if name.startswith(".") or _is_output(Path(name)) or not path.is_file():
                continue
            if here == paper and (name in excluded or path.suffix.lower() == ".tex"):
                continue
            if path.is_symlink() and _cache_path(path.resolve()):
                continue
            yield path


def _fingerprint(paper, workspace, main_tex, base, target):
    digest = hashlib.sha256(json.dumps([main_tex, _hashes(base), _hashes(target)],
                                       sort_keys=True).encode())
    for path in _assets(paper, workspace, main_tex):
        name = path.relative_to(paper).as_posix()
        if name in base or name in target:
            continue  # Frozen sources have already been hashed above.
        digest.update(name.encode())
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _latexdiff():
    exe = shutil.which("latexdiff")
    if exe:
        return [exe]
    # Some TeX Live packages include the Perl script without a PATH wrapper.
    if shutil.which("kpsewhich") and shutil.which("perl"):
        find = subprocess.run(["kpsewhich", "-format=texmfscripts", "latexdiff.pl"],
                              capture_output=True, text=True, timeout=10)
        script = find.stdout.strip()
        if find.returncode == 0 and Path(script).is_file():
            return ["perl", script]
    raise FileNotFoundError("latexdiff missing. Install with brew install latexdiff or tlmgr install latexdiff.")


def _bibliography(old, new):
    """Keep removed citation keys resolvable when comparing two bibliographies."""
    if old == new:
        return new
    entry = re.compile(rb"(?mi)^@[a-z]+\s*[{(]\s*([^,\s]+)\s*,")
    keys = set(entry.findall(new))
    starts = list(entry.finditer(old))
    missing = [old[m.start():starts[i+1].start() if i+1 < len(starts) else len(old)]
               for i, m in enumerate(starts) if m[1] not in keys]
    return b"\n".join([new, *missing])


def _stage_assets(tmp, paper, workspace, main_tex, base, target):
    # Materialize snapshot bibliographies before linking. Never write through a
    # link to the live project, including for nested bibliography directories.
    for name in base.keys() | target.keys():
        if name.endswith(".bib"):
            dest = tmp / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = _bibliography(base.get(name, b""), target.get(name, b""))
            dest.write_bytes(data)

    for path in _assets(paper, workspace, main_tex):
        dest = tmp / path.relative_to(paper)
        if dest.exists() or dest == tmp / "redline.pdf":
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".bib":
            shutil.copyfile(path, dest)
        else:
            dest.symlink_to(path)


def _run(args, directory):
    if not shutil.which(args[0]):
        raise FileNotFoundError(f"{args[0]} is missing. Install TeX Live and check PATH.")
    return subprocess.run(args, cwd=directory, timeout=120, check=True, stdin=subprocess.DEVNULL,
                          capture_output=True, encoding="utf-8", errors="replace").stdout


_WARM_SUFFIXES = {".aux", ".bbl", ".out", ".toc", ".lof", ".lot"}
_BIB_LINE = re.compile(rb"^\s*\\(?:citation|bibdata|bibstyle)\{")
_RERUN = re.compile(
    r"Rerun to get|(?:Label|Citation)\(s\) may have changed|There were undefined (?:references|citations)|"
    r"(?:Reference|Citation) .*? undefined|Package .*? Warning:.*?\bRerun\b|multiply defined labels|"
    r"No file .*?\.(?:aux|bbl|toc|out|lof|lot)\b", re.I)


def _build_files(root):
    """Only relative names discovered on disk. Never descend into a directory link."""
    for here, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not _cache_path(Path(d))]
        folder = Path(here).relative_to(root)
        for name in files:
            yield folder / name


def _bib_hash(directory):
    digest = hashlib.sha256()
    names = sorted(p.as_posix() for p in _build_files(directory) if p.suffix.lower() == ".bib")
    for name in names:
        digest.update(name.encode() + b"\0")
        digest.update((directory / name).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest() if names else None


def _artifacts(root):
    return {p: (root / p).read_bytes() for p in _build_files(root)
            if p.suffix in _WARM_SUFFIXES and not (root / p).is_symlink() and (root / p).is_file()}


def _bib_signature(files):
    # Include order matters for styles that number references by first citation.
    return [(p, line) for p in sorted(files) if p.suffix == ".aux"
            for line in files[p].splitlines(keepends=True)
            if _BIB_LINE.match(line) or line.startswith(b"\\@input{")]


def _load_warm(cache, main_tex, job):
    try:
        meta = cache / "meta.json"
        if meta.is_symlink() or not meta.is_file():
            return None
        info = _read_json(meta)
        if (info["main_tex"], info["job"]) == (main_tex, job):
            files = _artifacts(cache)
            if Path(job + ".aux") in files:
                return info, files
    except (KeyError, TypeError, ValueError, OSError):
        pass  # An incomplete cache is a miss.
    return None


def _write_artifacts(root, files):
    for name, data in files.items():
        dest = root / name
        if dest.resolve() != dest or not dest.is_relative_to(root):
            raise ValueError("Unsafe auxiliary path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        with dest.open("xb") as out:
            out.write(data)


def _save_warm(cache, files, info):
    """Swap complete generations under the caller's build lock. A crash can only leave a miss."""
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache.parent, prefix=".warm_") as scratch:
        new, old = Path(scratch) / "new", Path(scratch) / "old"
        new.mkdir()
        _write_artifacts(new, files)
        (new / "meta.json").write_text(json.dumps(info), encoding="utf-8")
        if cache.exists():
            cache.rename(old)
        try:
            new.rename(cache)
        except OSError:
            if old.exists():
                old.rename(cache)
            raise


def _valid_synctex(path):
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with gzip.open(path, "rb") as stream:
            if not stream.readline(128).startswith(b"SyncTeX Version:"):
                return False
            # Check the gzip trailer without holding a whole decompressed map in memory.
            tail = b""
            content = postamble = False
            while chunk := stream.read(65536):
                block = tail + chunk
                content = content or b"\nContent:" in block
                postamble = postamble or (content and b"\nPostamble:" in block)
                tail = block[-16:]
            return postamble
    except (OSError, EOFError, zlib.error):
        return False


def compile_pdf(directory, main_tex, *, synctex=True, warm_cache=None, bib_hash=None):
    """Compile isolated sources. Cache owners serialize builds with their publication lock."""
    directory = Path(directory).resolve()
    main_tex = os.fspath(main_tex)
    job = Path(validate_main(main_tex)).stem
    pdf = directory / f"{job}.pdf"
    companion = directory / f"{job}.synctex.gz"
    transcript = directory / f"{job}.log"
    cache = Path(warm_cache).absolute() if warm_cache is not None else None
    if cache is not None:
        resolved = cache.resolve()
        if cache.is_symlink() or directory.is_relative_to(resolved) or resolved.is_relative_to(directory):
            raise ValueError("Unsafe build cache")
        cache = resolved
        if bib_hash is None:
            bib_hash = _bib_hash(directory)
    seed = _load_warm(cache, main_tex, job) if cache else None
    stats = dict(main_tex=main_tex, job=job, bib_hash=bib_hash, passes=0, bibtex_ran=False, warm_hit=False)
    disabled = set()

    def tex(draft):
        switch = "-draftmode" if draft else "-synctex=1" if synctex else None
        args = ["pdflatex", "-no-shell-escape", "-file-line-error", "-halt-on-error",
                "-interaction=nonstopmode"]
        if not draft:
            # A failed or empty pass must never reuse a previous pass's output.
            pdf.unlink(missing_ok=True)
            companion.unlink(missing_ok=True)
        if switch and switch not in disabled:
            args.append(switch)
        stats["passes"] += 1
        try:
            log = _run([*args, main_tex], directory)
        except subprocess.CalledProcessError as exc:
            diagnostics = f"{exc.stdout}\n{exc.stderr}"
            if switch not in args or not re.search(
                    r"(?i)\b(?:unknown|unrecognized|unsupported|invalid)\s+"
                    r"(?:(?:option|switch|argument|flag)\b[^\w\n]*|-+)"
                    + switch.split("=")[0].lstrip("-") + r"\b", diagnostics):
                raise
            disabled.add(switch)
            return tex(draft)
        warnings = log
        if transcript.is_file():
            warnings += "\n" + transcript.read_text(errors="replace")
        return _artifacts(directory), log, warnings

    def build(warm):
        meta, before = {}, {}
        if warm:
            meta, artifacts = warm
            _write_artifacts(directory, artifacts)
            before = _artifacts(directory)
        pre_sig = _bib_signature(before)
        files, log, warnings = tex(draft=not warm)
        sig = _bib_signature(files)
        has_bib = any(b"\\bibdata{" in line for _, line in sig)
        bbl = Path(job + ".bbl")
        bib_changed = not warm or meta.get("bib_hash") != bib_hash or sig != pre_sig
        # The bbl is read, but never regenerated by pdfLaTeX. A damaged yet
        # syntactically valid copy otherwise looks like a stable bibliography.
        bbl_hash = meta.get("bbl_hash")
        needs_bib = has_bib and (bib_changed or not files.get(bbl)
                                 or (bbl_hash and hashlib.sha256(files[bbl]).hexdigest() != bbl_hash))
        if needs_bib:
            _run(["bibtex", job], directory)
            stats["bibtex_ran"] = True
            files, log, warnings = tex(draft=True)
        elif not warm:
            # The first pass always reports a missing main aux, even for plain prose.
            first = warnings.replace(f"No file {job}.aux.", "")
            if _RERUN.search(first) or any(b"\\newlabel{" in data or b"\\@writefile{" in data
                                           for p, data in files.items() if p.suffix == ".aux"):
                files, log, warnings = tex(draft=True)
        elif not bib_changed and files == before and not _RERUN.search(warnings):
            return files, log, True

        # A warm prose/label pass already produced a PDF. Bound further work even
        # for a permanently unresolved reference or a layout that oscillates.
        for _ in range(3 if not warm or needs_bib else 2):
            before = files
            files, log, warnings = tex(draft=False)
            if files == before and not _RERUN.search(warnings):
                return files, log, not has_bib or bool(files.get(bbl))
        return files, log, False

    def checked(warm):
        files, log, stable = build(warm)
        with pdf.open("rb") as result:
            if result.read(5) != b"%PDF-":
                raise ValueError("pdflatex did not produce a PDF")
        if synctex and not _valid_synctex(companion):
            companion.unlink(missing_ok=True)
            if warm and "-synctex=1" not in disabled:
                raise ValueError("Invalid SyncTeX output")
            stable = False
        return files, log, stable

    if seed:
        inputs = set(_build_files(directory))
        try:
            files, log, stable = checked(seed)
            stats["warm_hit"] = True
        except (OSError, ValueError, subprocess.SubprocessError):
            # Discard even package-specific outputs, without deleting staged figures.
            (cache / "meta.json").unlink(missing_ok=True)
            for name in _build_files(directory):
                if name not in inputs or _is_output(name) or directory / name == pdf:
                    (directory / name).unlink()
            seed = None
    if not seed:
        files, log, stable = checked(None)
    if cache and stable and Path(job + ".aux") in files:
        bbl = files.get(Path(job + ".bbl"))
        if bbl:
            stats["bbl_hash"] = hashlib.sha256(bbl).hexdigest()
        _save_warm(cache, files, stats)
    return pdf, log


def publish_synctex(built, dest, info):
    """Publish the companion atomically, even across filesystems. Keep paths private."""
    source = built.with_suffix(".synctex.gz")
    target = dest.with_suffix(".synctex.gz")
    if source.is_file() and not source.is_symlink():
        with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
            staged = Path(scratch) / target.name
            shutil.copyfile(source, staged)
            info.update(synctex_root=str(built.parent.resolve()),
                        synctex_sha256=hashlib.sha256(staged.read_bytes()).hexdigest())
            staged.replace(target)
    else:
        target.unlink(missing_ok=True)


def rebuild_pdf(workspace, paper_dir, main_tex, pdf_path):
    """Publish a successful build atomically, with all intermediate files isolated."""
    paper = Path(paper_dir).resolve()
    workspace = Path(workspace).resolve()
    builds = workspace / "build_cache"
    if builds.resolve() != builds:
        raise ValueError("Unsafe build cache")
    builds.mkdir(parents=True, exist_ok=True)
    files, _ = _sources(paper, main_tex)
    with _locked(builds), tempfile.TemporaryDirectory(dir=builds, prefix=".build-") as scratch:
        tmp = Path(scratch)
        for name, data in files.items():
            if name.endswith(".bib"):
                continue  # The asset pass handles bibliographies.
            out = tmp / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
        _stage_assets(tmp, paper, workspace, main_tex, files, files)
        pdf, log = compile_pdf(tmp, main_tex, warm_cache=builds / "live")
        if _sources(paper, main_tex)[0] != files:
            raise ValueError("Sources changed during compilation. Retry the build.")
        # The CLI needs the companion basename only. Keep a single hash-checked
        # pair in the workspace, never overwrite an external developer's SyncTeX.
        cache = workspace / "live_synctex"
        if cache.resolve() != cache:
            raise ValueError("Unsafe SyncTeX cache")
        cache.mkdir(parents=True, exist_ok=True)
        info = dict(pdf_sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
                    sources=_hashes(files))
        publish_synctex(pdf, cache / "live.pdf", info)
        _write_json(cache / "live.json", info)
        try:
            pdf.replace(pdf_path)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            with tempfile.TemporaryDirectory(dir=Path(pdf_path).parent) as stage:
                copy = Path(stage) / pdf.name
                shutil.copyfile(pdf, copy)
                copy.replace(pdf_path)
    return log


def _compile(tmp, paper, workspace, main_tex, base, target, *, warm_cache=None):
    _stage_assets(tmp, paper, workspace, main_tex, base, target)
    for name, files in (("base.tex", base), ("target.tex", target)):
        (tmp / name).write_text(_flatten(files, main_tex), encoding="utf-8")

    # Whole formula markup preserves aligned equations and cases.
    diff = _run([*_latexdiff(), "--type=UNDERLINE", "--math-markup=whole",
                 "--graphics-markup=none", "--append-textcmd=para", "--config",
                 "MINWORDSBLOCK=1", "base.tex", "target.tex"], tmp)
    (tmp / "redline.tex").write_text(diff, encoding="utf-8")
    pdf, log = compile_pdf(tmp, "redline.tex", synctex=False, warm_cache=warm_cache)
    unresolved = [line for line in log.splitlines() if re.search(
        r"^! |LaTeX Error:|There were undefined (?:references|citations)|"
        r"(?:Citation|Reference) .* undefined|multiply defined labels", line)]
    if unresolved:
        raise ValueError("\n".join(unresolved[:12]))
    return _pages(pdf)


def build_error(exc):
    outputs = [getattr(exc, key, "") or "" for key in ("stdout", "stderr")]
    log = "\n".join(s.decode(errors="replace") if isinstance(s, bytes) else s for s in outputs)
    return dict(ok=False, error=str(exc), log=log.strip()[-5000:] or str(exc))


def build_redline_pdf(workspace, paper_dir, base_v, target_v, force=False, main_tex="main.tex"):
    """Compile a pair once across processes. A failed build never replaces a good PDF."""
    result = dict(ok=False, base_v=base_v, target_v=target_v, pdf_path=None,
                  pages=None, cached=False, mtime=None)
    try:
        paper = Path(paper_dir).resolve()
        a = get_en_version_dir(workspace, paper, base_v, main_tex)
        b = get_en_version_dir(workspace, paper, target_v, main_tex)
        workspace = Path(workspace).resolve()
        cache = workspace / "en_diffs"
        if cache.resolve() != cache:
            raise ValueError("Unsafe comparison cache")
        cache.mkdir(parents=True, exist_ok=True)
        key = f"{base_v}_to_{target_v}"
        pdf, meta = cache / f"{key}.pdf", cache / f"{key}.meta.json"
        with _locked(cache / f".{key}.lock"):
            base, target = _sources(a, main_tex)[0], _sources(b, main_tex)[0]
            fingerprint = _fingerprint(paper, workspace, main_tex, base, target)
            if not force and pdf.is_file() and meta.is_file():
                try:
                    info = _read_json(meta)
                    cached = (info["fingerprint"] == fingerprint and "pages" in info
                              and info["pdf_sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest())
                except (KeyError, TypeError, ValueError):
                    cached = False
                if cached:
                    return dict(result, ok=True, pdf_path=str(pdf), cached=True,
                                pages=info["pages"], mtime=pdf.stat().st_mtime)
            # Same filesystem for atomic rename, including when /tmp is on a different volume.
            with tempfile.TemporaryDirectory(dir=cache, prefix=".build-") as scratch:
                tmp = Path(scratch)
                pages = _compile(tmp, paper, workspace, main_tex, base, target,
                                 warm_cache=cache / f".warm_{key}")
                current = _fingerprint(paper, workspace, main_tex,
                                       _sources(a, main_tex)[0], _sources(b, main_tex)[0])
                if current != fingerprint:
                    raise ValueError("Sources changed during compilation. Retry the comparison.")
                staged = tmp / "redline.pdf"
                digest = hashlib.sha256(staged.read_bytes()).hexdigest()
                staged.replace(pdf)
                _write_json(meta, dict(fingerprint=fingerprint, pdf_sha256=digest,
                                       pages=pages, base_v=base_v, target_v=target_v))
            return dict(result, ok=True, pdf_path=str(pdf), pages=pages, mtime=pdf.stat().st_mtime)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {**result, **build_error(exc)}


# Chapter structure ----------------------------------------------------------

_LABEL = re.compile(r"\\label\s*\{([^{}]+)\}")
_BOUNDARY = re.compile(
    r"\\begin\{(?P<env>(?:table|figure|equation|align|gather|multline|displaymath)\*?)\}"
    r".*?\\end\{(?P=env)\}"
    r"|(?P<display>\\\[.*?\\\]|\$\$.*?\$\$)"
    r"|\\(?P<listop>begin|end)\{(?P<list>itemize|enumerate|abstract)\}(?:\[[^\]]*\])?"
    r"|\\(?P<heading>(?:sub){0,2}section)\*?\s*(?:\[[^\]]*\]\s*)?(?=\{)"
    r"|\\(?P<runin>item|para)\b"
    r"|\\addcontentsline\{toc\}\{section\}\{[^{}]*\}"
    r"|\r?\n[ \t]*\r?\n+", re.S)
_GROUPS = re.compile(r"\\.|[{}]", re.S)


def _group(text, start):
    """Read one balanced brace group. Escaped braces are ordinary characters."""
    if not text.startswith("{", start):
        raise ValueError(f"Expected a TeX group near {text[start:start+40]!r}")
    depth = 0
    for m in _GROUPS.finditer(text, start):
        if m[0] == "{":
            depth += 1
        elif m[0] == "}":
            depth -= 1
            if not depth:
                return text[start + 1:m.start()], m.end()
    raise ValueError(f"Unclosed TeX group near {text[start:start+60]!r}")


def _argument(text, command):
    match = re.search(r"\\" + command + r"(?:\[[^\]]*\])?\s*(?=\{)", text)
    return _group(text, match.end())[0] if match else ""


def _uncomment(text):
    return re.sub(r"\\.|%[^\n]*", lambda m: "" if m[0].startswith("%") else m[0], text)


@dataclass(frozen=True)
class _Block:
    kind: str
    raw: str
    marker: str
    # Coordinates must not turn unchanged blocks into revisions after an insertion.
    raw_start: int = field(compare=False)
    raw_end: int = field(compare=False)
    start_line: int = field(compare=False)
    end_line: int = field(compare=False)

    def span(self):
        return dict(raw_start=self.raw_start, raw_end=self.raw_end,
                    start_line=self.start_line, end_line=self.end_line)


def _body_bounds(source, main):
    if main:
        masked = _mask_comments(source)
        begin = _BEGIN.search(masked)
        if begin:
            end = masked.find(r"\end{document}", begin.end())
            return begin.end(), end if end >= 0 else len(source)
    return 0, len(source)


def section_blocks(source, main=False):
    """Yield literal slices of the full UTF-8-decoded file, including for a single-file paper."""
    first, limit = _body_bounds(source, main)
    yield from _blocks(source, first, limit)


def _blocks(source, first=0, limit=None):
    # Mask comments for parsing only. Never reconstruct edit spans from rendered text.
    masked = _mask_comments(source[:limit])
    line_starts = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", source))]

    def block(kind, start, stop, marker=""):
        return _Block(kind, source[start:stop], marker, start, stop,
                      bisect_right(line_starts, start), bisect_right(line_starts, stop - 1))

    pos = start = first
    kind, marker = "paragraph", ""
    lists = []
    while True:
        m = _BOUNDARY.search(masked, pos)
        end = m.start() if m else len(masked)
        segment = masked[start:end]
        if segment.strip():
            # Leave indentation, separating whitespace and surrounding comments untouched.
            yield block(kind, end - len(segment.lstrip()), start + len(segment.rstrip()), marker)
        if not m:
            return
        kind, marker = "paragraph", ""
        start = pos = m.end()
        if m["env"] or m["display"]:
            env = (m["env"] or "").rstrip("*")
            kind_name = env if env in ("table", "figure") else "equation"
            yield block(kind_name, m.start(), pos)
        elif m["heading"]:
            try:
                _, pos = _group(masked, pos)
            except ValueError:
                # Keep an incomplete heading editable without absorbing the rest of the file.
                start = m.start()
                continue
            label = re.match(r"\s*\\label\s*\{[^{}]+\}", masked[pos:])
            if label:
                pos += label.end()
            yield block(m["heading"], m.start(), pos)
            start = pos
        elif m["runin"]:
            kind, start = m["runin"], m.start()
            if kind == "item":
                marker = "•"
                if lists and lists[-1] is not None:
                    lists[-1] += 1
                    marker = f"{lists[-1]}."
        elif m["list"] and m["list"] != "abstract":
            if m["listop"] == "begin":
                lists.append(0 if m["list"] == "enumerate" else None)
            elif lists:
                lists.pop()


def _references(chapters):
    """Derive numbers from the snapshot, without depending on a stale .aux."""
    refs = {}
    counters = dict(figure=0, table=0, equation=0)
    number = sub = subsub = 0
    for blocks in chapters:
        for block in blocks:
            if block.kind in counters:
                if block.kind == "equation" and re.match(r"\\begin\{[^}]*\*\}", block.raw):
                    continue
                counters[block.kind] += 1
                value = str(counters[block.kind])
            elif block.kind == "section":
                if not block.raw.startswith(r"\section*"):
                    number += 1
                    sub = subsub = 0
                value = _argument(block.raw, r"section\*?") if block.raw.startswith(r"\section*") else str(number)
            elif block.kind == "subsection":
                sub += 1
                subsub = 0
                value = f"{number}.{sub}"
            elif block.kind == "subsubsection":
                subsub += 1
                value = f"{number}.{sub}.{subsub}"
            else:
                continue
            for label in _LABEL.findall(_uncomment(block.raw)):
                refs[label] = value
    return refs


# A token owns all its markup. Diff operations never see HTML tags, partial
# commands, citation keys, or the contents of an inline or display equation.
class _Token(NamedTuple):
    markup: str
    words: int = 1


_LEX = re.compile(
    r"(?P<math>\$(?:\\.|[^$\\])*\$|\\\(.*?\\\))"
    r"|(?P<command>\\(?:[a-zA-Z]+|.))"
    r"|(?P<word>[^\W_]+(?:[-'’][^\W_]+|\.(?=\d)\d+)*)"
    r"|\x60\x60|''|---|--|\s+|.", re.S)
_FORMAT = {"textbf": "strong", "emph": "em", "textit": "em", "texttt": "code",
           "para": "strong", "underline": "u", "textrm": "span", "textsc": "span"}
_SYMBOLS = {"pp": "\u2009pp", "ie": "i.e.,", "eg": "e.g.,",
            "cmark": "✓", "pmark": "○", "xmark": "✗", ",": "\u2009", " ": " ",
            "textasciitilde": "~", "textbackslash": "\\", "ldots": "…"}
_PUNCT = {"\x60\x60": "“", "''": "”", "---": "—", "--": "–", "~": "\u00a0", "'": "’"}


class _References(NamedTuple):
    labels: dict
    macros: dict


def _math(body, refs, display=False):
    body = _LABEL.sub("", body).strip()
    body = re.sub(r"\\([a-zA-Z]+)", lambda m: refs.macros.get(m[1], m[0]), body)
    body = re.sub(r"\\pp\b", lambda _: r"\,\mathrm{pp}", body)
    fence = "$$" if display else "$"
    return _Token(fence + html.escape(body, quote=False) + fence)


def _tokens(text, refs, expanding=()):
    pos = 0
    while pos < len(text):
        m = _LEX.match(text, pos)
        pos = m.end()
        value = m[0]
        if m["math"]:
            yield _math(value[1:-1] if value.startswith("$") else value[2:-2], refs)
            continue
        if m["command"]:
            cmd = value[1:]
            if cmd in ("scriptsize", "footnotesize", "normalfont", "centering", "small",
                       "noindent", "newpage", "clearpage", "pagebreak", "xspace"):
                continue
            if cmd in ("newline", "\\"):
                yield _Token("<br>", 0)
                continue
            macros = refs.macros
            if cmd in macros and cmd not in expanding and len(expanding) < 8:
                yield from _tokens(macros[cmd], refs, (*expanding, cmd))
                continue
            if cmd in _SYMBOLS:
                yield _Token(html.escape(_SYMBOLS[cmd]), int(cmd not in (" ", ",")))
                continue
            if cmd in "%&#_{}$":
                yield _Token(html.escape(cmd), 0)
                continue
            if cmd in _FORMAT or cmd in ("label", "cite", "ref", "eqref", "url"):
                group = re.match(r"\s*(?:\[[^\]]*\]\s*)?(?=\{)", text[pos:])
                if group:
                    arg, pos = _group(text, pos + group.end())
                    if cmd in _FORMAT:
                        tag = _FORMAT[cmd]
                        for t in _tokens(arg, refs, expanding):
                            yield t if t.markup.isspace() else _Token(
                                f"<{tag}>{t.markup}</{tag}>", t.words)
                    elif cmd == "cite":
                        keys = ", ".join(key.strip() for key in arg.split(","))
                        yield _Token(f"<cite>[{html.escape(keys)}]</cite>")
                    elif cmd in ("ref", "eqref"):
                        label = html.escape(refs.labels.get(arg, arg))
                        if cmd == "eqref":
                            label = f"({label})"
                        yield _Token(f'<span class="ref" title="{html.escape(arg)}">{label}</span>')
                    elif cmd == "url":
                        yield _Token(f"<code>{html.escape(arg)}</code>")
                    continue
        if value in ("{", "}"):
            continue
        if value.isspace():
            yield _Token(" ", 0)
        else:
            yield _Token(html.escape(_PUNCT.get(value, value)), int(bool(m["word"])))


def _display(raw, refs):
    env = re.match(r"\\begin\{([^}]+)\}", raw)
    if env:
        body = raw[env.end():raw.rfind(r"\end{")]
        name = env[1].rstrip("*")
        if name in ("align", "gather", "multline"):
            inner = "aligned" if name == "align" else "gathered"
            body = "\\begin{" + inner + "}" + body + "\\end{" + inner + "}"
    else:
        body = raw[2:-2]
    return _math(body, refs, True)


def _table_rows(raw):
    """Read booktabs rows, keeping line breaks inside stacked headers in one cell."""
    tab = re.search(r"\\begin\{(tabularx|tabular\*?)\}(?:\[[^\]]*\])?\s*", raw)
    if not tab:
        return
    pos = tab.end()
    for _ in range(1 if tab[1] == "tabular" else 2):
        _, pos = _group(raw, pos)
        while pos < len(raw) and raw[pos].isspace():
            pos += 1
    data = raw[pos:raw.rfind(r"\end{" + tab[1] + "}")]
    data = re.sub(r"\\(?:toprule|midrule|bottomrule|addlinespace|hline)\b(?:\[[^]]*\])?", "", data)
    data = re.sub(r"\\begin\{tabular\}(?:\[[^]]*\])?\{(?:[^{}]|\{[^{}]*\})*\}(.*?)\\end\{tabular\}",
                  lambda m: m[1].replace(r"\\", r"\newline{}"), data, flags=re.S)
    for row in re.split(r"\\\\(?:\[[^\]]*\])?", data):
        if not row.strip():
            continue
        cells = []
        for cell in re.split(r"(?<!\\)&", row):
            cell = cell.strip()
            span = re.match(r"\\multicolumn\{(\d+)\}", cell)
            if span:
                _, begin = _group(cell, span.end())
                cell, _ = _group(cell, begin)
            cells.append((int(span[1]) if span else 1, cell))
        yield cells


def _parts(block, refs):
    try:
        return _render_parts(block, refs)
    except ValueError:
        # A save without compilation can leave a TeX argument unfinished.
        return ["<pre>", [_Token(html.escape(block.raw))], "</pre>"]


def _render_parts(block, refs):
    """Alternate fixed HTML structure with editable token lists (one per cell)."""
    if not block:
        return []
    raw = _uncomment(block.raw).strip()
    kind = block.kind
    if kind == "equation":
        return ['<div class="equation">', [_display(raw, refs)], "</div>"]
    if kind in ("section", "subsection", "subsubsection"):
        tag = {"section": "h2", "subsection": "h3", "subsubsection": "h4"}[kind]
        heading = _argument(raw, kind + r"\*?")
        return [f"<{tag}>", list(_tokens(heading, refs)), f"</{tag}>"]
    if kind == "item":
        body = re.sub(r"^\\item\s*", "", raw)
        return ['<div class="item"><span class="marker">', [_Token(block.marker, 0)], '</span> ',
                list(_tokens(body, refs)), "</div>"]
    if kind in ("table", "figure"):
        number = refs.labels.get(_argument(raw, "label"), "")
        prefix = f"{kind.title()} {number}. " if number else ""
        caption = list(_tokens(_argument(raw, "caption"), refs))
        if kind == "figure":
            src = html.escape(_argument(raw, "includegraphics"))
            return [f'<figure data-src="{src}"><figcaption>{prefix}', caption, "</figcaption></figure>"]
        parts = [f'<div class="table"><table><caption>{prefix}', caption, "</caption><tbody>"]
        for index, row in enumerate(_table_rows(raw)):
            tag = "th" if index == 0 else "td"
            parts.append("<tr>")
            for span, cell in row:
                attr = f' colspan="{span}"' if span > 1 else ""
                parts.extend([f"<{tag}{attr}>", list(_tokens(cell, refs)), f"</{tag}>"])
            parts.append("</tr>")
        parts.append("</tbody></table>")
        note = re.search(r"\\parbox\{[^{}]+\}\s*(?=\{)", raw)
        if note:
            body, _ = _group(raw, note.end())
            parts.extend(['<p class="note">', list(_tokens(body, refs)), "</p>"])
        parts.append("</div>")
        return parts
    return [f'<p class="{kind}">', list(_tokens(raw, refs)), "</p>"]


def _join(tokens):
    # Reassemble contiguous formatting after highlights have been placed.
    value = "".join(t.markup for t in tokens)
    return re.sub(r"</(strong|em|code|u|span)>(\s*)<\1>", r"\2", value)


def _html(parts):
    return "".join(p if isinstance(p, str) else _join(p) for p in parts)


# PDF reverse search ---------------------------------------------------------

def _sync_input(value, root, paper):
    """Map only exact project-relative paths, never a basename or suffix guess."""
    path = Path(value)
    if ".." in path.parts or path.suffix != ".tex" or "\\" in value:
        return None
    paper = paper.resolve()
    if path.is_absolute():
        # Resolve aliases in the root only. Never follow a link below it.
        roots = (Path(root).resolve(), paper)
        parent = next((p for p in path.parents if p in roots), None)
        if parent is None:
            parent = next((p for p in reversed(path.parents) if p.resolve() in roots), None)
        if parent is None:
            return None
        path = path.relative_to(parent)
    live = paper / path
    if live.resolve() == live and not any(p.startswith(".") for p in path.parts):
        return path.as_posix()
    return None


def reverse_sync(pdf, info, paper, page, x, y):
    if not pdf or not shutil.which("synctex"):
        return None
    try:
        companion = pdf.with_suffix(".synctex.gz")
        if companion.resolve() != companion or not companion.is_file():
            return None
        if info and info.get("synctex_sha256") != hashlib.sha256(companion.read_bytes()).hexdigest():
            return None
        result = subprocess.run(["synctex", "edit", "-o", f"{page}:{x:.4f}:{y:.4f}:{pdf}"],
                                cwd=paper, capture_output=True, check=True, timeout=5,
                                encoding="utf-8", errors="replace")
        match = re.search(r"^Input:(.+)\nLine:(\d+)\s*$", result.stdout, re.M)
        if match:
            name = _sync_input(match[1], info.get("synctex_root", paper), paper)
            if name:
                return name, int(match[2])
    except (ValueError, TypeError, RuntimeError, OSError, subprocess.SubprocessError):
        pass
    return None


def _pdf_text(value):
    # PDF runs can split at arbitrary font changes and soft line breaks.
    text = unicodedata.normalize("NFKC", value).casefold()
    text = re.sub(r"[-‐]\s*\n\s*", "", text)
    text = re.sub("[-‐‑‒–—−]+", "-", text)
    return re.sub(r"[\s\u00ad\u200b]+", "", text.translate(str.maketrans("‘’“”", "''\"\"")))


def _match_score(quote, context, text, word=""):
    if not quote or not text:
        return None
    if quote in text:
        direct = len(quote)
    else:
        # Font substitutions, citations and latexdiff can split a phrase.
        match = difflib.SequenceMatcher(None, quote, text, autojunk=False).find_longest_match()
        direct = match.size
        if (word and word not in text) or direct < max(6, len(quote) * .65):
            return None
    overlap = 0
    if context:
        match = difflib.SequenceMatcher(None, context, text, autojunk=False).find_longest_match()
        overlap = match.size
    if direct < 3 and overlap < 6:
        return None
    return direct, overlap


def locate_pdf_source(paper, main_tex, sources, *, page, x, y, quote="", context="", word="",
                      pdf=None, info=None, skip_sync=(), section=None):
    """Return a literal block of the edit target, never offsets into a flattened PDF."""
    blocks = {n: list(section_blocks(text, n == main_tex)) for n, text in sources.items()}
    refs = _References(_references(blocks.values()), _macros(sources.get(main_tex, "")))

    def payload(name, i, block, method):
        return dict(file=name, section_id=section_id(name), block_index=i, **block.span(),
                    start=block.raw_start, end=block.raw_end, raw_text=block.raw, kind=block.kind,
                    expected_block_text=block.raw, content=sources[name], method=method,
                    refs=refs.labels, macros=refs.macros)

    def plain(block):
        markup = _html(_parts(block, refs))
        return _pdf_text(html.unescape(re.sub("<[^>]*>", "", markup)))

    needle, around, word = map(_pdf_text, (quote, context, word))
    hit = reverse_sync(pdf, info or {}, paper, page, x, y)
    if hit and hit[0] not in skip_sync:
        name, line = hit
        candidates = [(i, b) for i, b in enumerate(blocks.get(name, ()))
                      if b.start_line <= line <= b.end_line]
        # A macro call or shared line may not identify a unique editable block.
        if needle:
            candidates = [(i, b) for i, b in candidates
                          if needle in (text := plain(b)) or _match_score(needle, around, text, word)]
        if len(candidates) == 1:
            return payload(name, *candidates[0], "synctex")
    if not needle:
        return None
    best = winner = None
    heading = _pdf_text(re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", section or ""))
    for name, group in blocks.items():
        preferred = section == section_id(name)
        for i, block in enumerate(group):
            text = plain(block)
            if heading and block.kind.endswith("section") and section != section_id(name):
                preferred = text == heading
            score = _match_score(needle, around, text, word)
            if not score:
                continue
            score += (preferred,)
            if best is None or score > best:
                best, winner = score, (name, i, block)
            elif score == best:
                winner = None
    return payload(*winner, "text_match") if winner else None


def _mark(value, tag):
    if not value:
        return ""
    cls = "add" if tag == "ins" else "del"
    return f'<{tag} class="{cls}">{value}</{tag}>'


def _word_diff(a, b):
    if a == b:
        same = _join(a)
        return same, same, same, 0, 0
    left, right, inline = [], [], []
    added = deleted = 0
    matcher = difflib.SequenceMatcher(lambda t: t.markup.isspace(), a, b, autojunk=False)
    for op, i, j, k, end in matcher.get_opcodes():
        old, new = a[i:j], b[k:end]
        if op == "equal":
            before = after = both = _join(old)
        else:
            before = _mark(_join(old), "del")
            after = _mark(_join(new), "ins")
            both = before + after
            deleted += sum(t.words for t in old)
            added += sum(t.words for t in new)
        left.append(before)
        right.append(after)
        inline.append(both)
    return "".join(left), "".join(right), "".join(inline), added, deleted


def _block_diff(old, new, refs_a, refs_b, block_id):
    a = _parts(old, refs_a)
    b = a if old == new and refs_a == refs_b else _parts(new, refs_b)
    clean = _html(b)
    added = deleted = 0
    if a == b:
        left = right = inline = clean
    elif [p if isinstance(p, str) else None for p in a] == [
            p if isinstance(p, str) else None for p in b]:
        sides = [[], [], []]
        for x, y in zip(a, b):
            if isinstance(x, str):
                values = (x, x, x)
            else:
                *values, add, delete = _word_diff(x, y)
                added += add
                deleted += delete
            for side, text in zip(sides, values):
                side.append(text)
        left, right, inline = ("".join(side) for side in sides)
    else:
        # Whole blocks and changed table grids must not splice HTML across rows.
        def flat(parts):
            return [t for p in parts if isinstance(p, list) for t in p]
        _, _, _, added, deleted = _word_diff(flat(a), flat(b))
        left = _mark(_html(a), "del")
        right = _mark(clean, "ins")
        inline = left + right
    status = ("insert" if not old else "delete" if not new else
              "equal" if old == new and a == b else "replace")
    return dict(id=block_id, kind=(new or old).kind, status=status, added=added, deleted=deleted,
                raw=dict(left=old.raw if old else "", right=new.raw if new else ""),
                spans=dict(left=old.span() if old else None, right=new.span() if new else None),
                **(new.span() if new else {}),
                sbs=dict(left=left, right=right), inline=inline, clean=clean)


def _align_changes(a, b):
    """Align changed runs by kind and lexical overlap around exact block anchors."""
    costs = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        costs[i][0] = i
    for j in range(len(b) + 1):
        costs[0][j] = j
    for i, old in enumerate(a, 1):
        for j, new in enumerate(b, 1):
            edit = 3
            if old.kind == new.kind:
                overlap = difflib.SequenceMatcher(None, old.raw.split(), new.raw.split()).quick_ratio()
                edit = 1.5 - overlap
            costs[i][j] = min(costs[i-1][j] + 1, costs[i][j-1] + 1, costs[i-1][j-1] + edit)
    pairs = []
    i, j = len(a), len(b)
    while i or j:
        if j and costs[i][j] == costs[i][j-1] + 1:
            j -= 1
            pairs.append((None, b[j]))
        elif i and costs[i][j] == costs[i-1][j] + 1:
            i -= 1
            pairs.append((a[i], None))
        else:
            i -= 1
            j -= 1
            pairs.append((a[i], b[j]))
    return reversed(pairs)


def _align(a, b):
    # List renumbering must not disrupt exact matches after an insertion.
    def keys(blocks):
        return [(x.kind, x.raw) for x in blocks]
    matcher = difflib.SequenceMatcher(None, keys(a), keys(b), autojunk=False)
    for op, i, j, k, end in matcher.get_opcodes():
        if op == "equal":
            yield from zip(a[i:j], b[k:end])
        else:
            yield from _align_changes(a[i:j], b[k:end])


def _totals(items):
    return {key: sum(item[key] for item in items) for key in ("added", "deleted")}


_COMMAND = re.compile(r"\\(?:newcommand|renewcommand)\*?\s*\{\s*\\([A-Za-z]+)\s*\}"
                      r"\s*(?:\[0\]\s*)?(?=\{)")


def _macros(source):
    """Read simple definitions once per revision, keeping TeX source views literal."""
    preamble = _BEGIN.split(_uncomment(source), maxsplit=1)[0]
    macros = {}
    for m in _COMMAND.finditer(preamble):
        try:
            body, _ = _group(preamble, m.end())
        except ValueError:
            continue
        if m[1] not in _SYMBOLS and "#" not in body:
            macros[m[1]] = body.strip()
    return macros


def _mask_comments(source):
    return re.sub(r"\\.|%[^\n]*", lambda m: " " * len(m[0]) if m[0].startswith("%") else m[0], source)


def _title(name, source, number, refs):
    text = _uncomment(source)
    if re.search(r"\\begin\s*\{abstract\}", text):
        return "Abstract"
    m = re.search(r"\\section(\*?)\s*(?:\[[^\]]*\])?\s*(?=\{)", text)
    if m:
        try:
            title, _ = _group(text, m.end())
            rendered = _join(_tokens(title, refs))
        except ValueError:
            pass  # Use the filename until the author closes the argument.
        else:
            plain = html.unescape(re.sub(r"<[^>]+>", "", rendered)).strip()
            return plain if m[1] else f"§{number} {plain}"
    stem = Path(name).stem
    words = re.sub(r"[_-]+", " ", re.sub(r"^\d+[-_. ]*", "", stem)).strip() or stem
    return words[:1].upper() + words[1:]


def _load_sections(directory, main_tex):
    files, names = _sources(directory, main_tex)
    main = files[main_tex].decode("utf-8")
    sources = {name: files[name].decode("utf-8") for name in names}
    blocks = {name: list(section_blocks(source, name == main_tex)) for name, source in sources.items()}
    refs = _References(_references(blocks.values()), _macros(main))
    titles, number = {}, 1
    for name, source in sources.items():
        start, stop = _body_bounds(source, name == main_tex)
        titles[name] = _title(name, source[start:stop], number, refs)
        number += sum(b.kind == "section" and not b.raw.startswith(r"\section*") for b in blocks[name])
    return sources, blocks, refs, titles


def build_en_section_diff(workspace, paper_dir, base_v, target_v, main_tex="main.tex"):
    """Match by relative filename, preserving target order and showing removed chapters."""
    def load(version):
        directory = get_en_version_dir(workspace, paper_dir, version, main_tex)
        return _load_sections(directory, main_tex)

    raw_a, a, refs_a, titles_a = load(base_v)
    raw_b, b, refs_b, titles_b = load(target_v)
    sections = []
    for name in dict.fromkeys([*b, *a]):
        # Stable, HTML-safe anchors also distinguish same-named files in different folders.
        stem = section_id(name)
        title = titles_b.get(name) or titles_a.get(name) or Path(name).stem
        blocks = [_block_diff(old, new, refs_a, refs_b, f"{stem}-{n}")
                  for n, (old, new) in enumerate(_align(a.get(name, []), b.get(name, [])), 1)]
        sections.append(dict(id=stem, title=title, file=name, blocks=blocks,
                             raw=dict(left=raw_a.get(name, ""), right=raw_b.get(name, "")), **_totals(blocks)))
    return dict(ok=True, base_v=base_v, target_v=target_v, sections=sections, **_totals(sections))


def paper_directory(workspace, override, config):
    if override:
        return Path(override).expanduser().resolve()
    if config.get("paper_dir"):
        return (Path(workspace) / Path(config["paper_dir"]).expanduser()).resolve()
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="Snapshot and compare LaTeX revisions.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("snapshot", "list", "redline", "section-diff"):
        sub = commands.add_parser(name)
        sub.add_argument("--workspace", type=Path, required=True)
        sub.add_argument("--paper-dir", type=Path, help="Default from review_config.json")
        sub.add_argument("--main-tex", default="main.tex")
        if name in ("snapshot", "list"):
            sub.add_argument("--pdf", type=Path, help="Live PDF (default: main.pdf)")
        if name == "snapshot":
            sub.add_argument("--label")
            sub.add_argument("--prefix", "--snapshot-prefix", help="Snapshot ID prefix (default: en-v)")
        if name in ("redline", "section-diff"):
            sub.add_argument("--base", required=True)
            sub.add_argument("--target", default="live")
        if name == "redline":
            sub.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        cfg = args.workspace / "review_config.json"
        config = _read_json(cfg) if cfg.is_file() else {}
        paper = paper_directory(args.workspace, args.paper_dir, config)
        if not paper:
            raise ValueError("Specify --paper-dir or set paper_dir in review_config.json")
        roots = (args.workspace, paper)
        if args.command == "snapshot":
            prefix = args.prefix or config.get("snapshot_prefix", "en-v")
            result = snapshot_en_version(*roots, args.label, args.main_tex, prefix, args.pdf)
        elif args.command == "list":
            result = list_en_versions(*roots, args.main_tex, args.pdf)
        elif args.command == "redline":
            result = build_redline_pdf(*roots, args.base, args.target, args.force, args.main_tex)
        else:
            result = build_en_section_diff(*roots, args.base, args.target, args.main_tex)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = dict(ok=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return int(isinstance(result, dict) and result.get("ok") is False)


if __name__ == "__main__":
    sys.exit(main())
