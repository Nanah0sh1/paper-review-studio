"""Isolated proposal tests. No HTTP server or existing workspace required."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from scripts import latex_diff as latex
from scripts import pr_engine as pr


CLI = Path(__file__).resolve().parents[1] / "scripts" / "submit_pr.py"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root):
    return {p.relative_to(root).as_posix(): digest(p) if p.is_file() else None
            for p in root.rglob("*")}


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ws = self.root / "review"
        self.paper = self.root / "draft"
        self.ws.mkdir()
        self.paper.mkdir()
        self.config = self.ws / "review_config.json"
        self.config.write_text(json.dumps(dict(paper_dir="../draft", public_url="http://127.0.0.1:9999/")))
        self.key = "pr-001"
        self.folder = self.ws / "prs" / self.key

    def put(self, name, text):
        path = self.paper / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(text.encode())
        return path

    def create(self, files, **kwargs):
        return pr.create_pr(self.ws, self.paper, "Draft changes", files, **kwargs)

    def merge(self, **kwargs):
        return pr.merge_pr(self.ws, self.paper, self.key, **kwargs)

    def detail(self):
        return pr.get_pr_detail(self.ws, self.paper, self.key)

    def cli(self, *args, stdin=None, ok=True, human=False):
        before = tree(self.paper)
        cmd = [sys.executable, "-B", str(CLI), "--workspace", str(self.ws), *map(str, args)]
        if not human:
            cmd.append("--json")
        proc = subprocess.run(cmd, cwd=self.root, input=json.dumps(stdin), text=True,
                              capture_output=True, timeout=30)
        self.assertEqual(tree(self.paper), before)
        self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr + proc.stdout)
        if human:
            return proc.stdout
        data = json.loads(proc.stdout)
        self.assertEqual(data["ok"], ok)
        return data


class SubmissionTests(Fixture):
    def test_base_revision_and_cli_update(self):
        source = self.put("nested/one.md", "First\r\n")
        before = tree(self.paper)
        meta = self.create({"nested/one.md": "Second\r\n", "new.txt": ""}, author="writer", summary="Notes")
        self.assertEqual(tree(self.paper), before)
        self.assertEqual(meta["files"]["nested/one.md"]["base_sha256"], digest(source))
        self.assertEqual(meta["files"]["new.txt"]["action"], "add")
        self.assertFalse((self.folder / "base/new.txt").exists())
        self.assertEqual(json.loads((self.ws / "prs/manifest.json").read_bytes()),
                         {"next_number": 2, "prs": [self.key]})
        self.put("nested/one.md", "Unrelated revision\n")
        local = self.root / "staged"
        local.write_bytes(b"Third\r\n")
        updated = self.cli("--pr", self.key, "--file", f"nested/one.md={local}", "--note", "Revised")["pr"]
        self.assertEqual(updated["current_rev"], 2)
        self.assertEqual(updated["author"], "writer")
        self.assertEqual(updated["summary"], "Notes")
        self.assertEqual(updated["revisions"][1]["note"], "Revised")
        for folder, value in (("base", b"First"), ("revs/rev-001", b"Second"),
                              ("head", b"Third"), ("revs/rev-002", b"Third")):
            self.assertEqual((self.folder / folder / "nested/one.md").read_bytes(), value + b"\r\n")
        self.assertEqual((self.folder / "revs/rev-002/new.txt").read_bytes(), b"")

    def test_all_cli_inputs(self):
        self.put("keep.txt", "same")
        self.put("old.md", "remove")
        stage = self.root / "staging"
        (stage / "sub").mkdir(parents=True)
        (stage / "sub/a.yml").write_bytes(b"a: 2\n")
        (stage / "keep.txt").write_bytes(b"same")
        (stage / "junk.pdf").write_bytes(b"ignored")
        (stage / "binary").write_bytes(b"\xff")
        data = self.cli("--title", "Directory", "--dir", stage, "--delete", "old.md",
                        "--summary-file", stage / "keep.txt", "--session", "abc")
        self.assertEqual(data["url"], "http://127.0.0.1:9999/prs/pr-001")
        self.assertEqual(data["pr"]["source_session"], "abc")
        self.assertEqual(data["pr"]["summary"], "same")
        self.assertEqual(set(data["pr"]["files"]), {"sub/a.yml", "old.md"})
        self.assertFalse((self.folder / "head/old.md").exists())
        data = self.cli("--stdin-json", stdin=dict(title="From stdin", author="tester", session="def",
                        files={"keep.txt": "edited", "old.md": None}))
        self.assertEqual(data["pr"]["id"], "pr-002")
        self.assertEqual(data["pr"]["files"]["old.md"]["action"], "delete")
        message = self.cli("--file", f"new.md={stage / 'keep.txt'}", "--title", "Third",
                           "--paper-dir", self.paper, "--base-url", "http://127.0.0.1:9998", human=True)
        self.assertIn("http://127.0.0.1:9998/prs/pr-003", message)
        self.assertEqual([m["number"] for m in pr.list_prs(self.ws)], [3, 2, 1])
        self.cli("--title", "Empty", ok=False)
        self.cli("--delete", "old.md", ok=False)

    def test_strict_in_memory_patch(self):
        self.put("one.txt", "a\nb\nc\nd\ne")
        self.put("old.txt", "done\n")
        delta = self.root / "proposal.diff"
        content = """diff --git a/one.txt b/one.txt
--- a/one.txt
+++ b/one.txt
@@ -1,2 +1,3 @@ heading
 a
-b
+new
+extra
@@ -5 +6 @@
-e
\\ No newline at end of file
+end
--- /dev/null
+++ b/new.txt
@@ -0,0 +1 @@
+new
--- a/old.txt
+++ /dev/null
@@ -1 +0,0 @@
-done
"""
        delta.write_text(content)
        meta = self.cli("--title", "Patch", "--patch", delta)["pr"]
        self.assertEqual((self.folder / "head/one.txt").read_text(), "a\nnew\nextra\nc\nd\nend\n")
        self.assertEqual(meta["files"]["old.txt"]["action"], "delete")
        self.assertEqual(meta["files"]["new.txt"]["action"], "add")
        for bad in (" a\n", "-b\n", "-1,2", "+1,3", "b/one.txt\n@@", "-done"):
            delta.write_text(content.replace(bad, bad + "wrong", 1))
            self.cli("--title", "Bad", "--patch", delta, ok=False)
        self.assertEqual(len(pr.list_prs(self.ws)), 1)

    def test_patch_nested_literal_prefix_and_escape(self):
        self.put("a/file.md", "first\n")
        delta = self.root / "test.diff"
        content = "--- a/file.md\n+++ a/file.md\n@@ -1 +1 @@\n-first\n+next\n"
        delta.write_text(content)
        self.cli("--title", "Nested", "--patch", delta)
        self.assertEqual((self.folder / "head/a/file.md").read_text(), "next\n")
        delta.write_text(content.replace("a/file.md", "../bad.md"))
        self.cli("--title", "Unsafe", "--patch", delta, ok=False)

    def test_jail_and_empty_submissions(self):
        self.put("same.md", "same")
        outside = self.root / "other"
        outside.mkdir()
        (self.paper / "linked").symlink_to(outside, target_is_directory=True)
        (self.paper / "binary").write_bytes(b"\xff")
        names = ["", ".", "../bad", "a/../b", str(outside / "x"), "a\0b", "a\\b",
                 "C:/x", ".git/config", "sub/.DS_Store", "linked/new.md", "binary"]
        for ext in ("PDF", "aux", "log", "out", "bbl", "blg", "toc", "fls", "fdb_latexmk", "synctex.gz"):
            names.append("output." + ext)
        for files in [{n: "text"} for n in names] + [{}, {"same.md": "same"}, {"absent": None},
                                                     {"x": b"\xff"}, {"x": "x\0y"}]:
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.create(files)
        self.assertEqual(pr.list_prs(self.ws), [])
        self.assertEqual(self.create({"./sub//note": "ok"})["files"]["sub/note"]["path"], "sub/note")
        (self.paper / "sub").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.merge()
        self.assertFalse(any(outside.iterdir()))
        with self.assertRaises(ValueError):
            pr.get_pr(self.ws, "../pr-001")

    def test_parallel_ids_and_revisions(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda i: self.create({"note.md": str(i)}), range(10)))
        self.assertEqual(sorted(m["number"] for m in results), list(range(1, 11)))
        self.assertEqual(len(pr.list_prs(self.ws, status="open")), 10)
        before = tree(self.folder)
        with self.assertRaises(ValueError):
            pr.update_pr(self.ws, self.paper, self.key, {"note.md": "new"}, expected_rev=0)
        self.assertEqual(tree(self.folder), before)


class ManualEditTests(Fixture):
    def source(self, name="one.md"):
        return pr.get_pr_source(self.ws, self.paper, self.key, name)

    def edit(self, source, text, **kwargs):
        data = dict(expected_rev=source["rev"], expected_etag=source["etag"], mode="file")
        data.update(kwargs)
        return pr.edit_pr(self.ws, self.paper, self.key, file=source["file"], content=text, **data)

    def test_literal_spans_and_revision_journal(self):
        for name, heading in (("one.md", "# 🌻"), ("nested/first.tex", "\\section{🌻}")):
            with self.subTest(name=name):
                original = "Original\r\n"
                text = heading + "\r\n\r\n  Repeat\r\n\r\n  Repeat\r\n"
                self.put(name, original)
                before = tree(self.paper)
                meta = self.create({name: text}, author="Writer", source_session="test")
                self.key = meta["id"]
                root = self.ws / "prs" / self.key
                source = self.source(name)
                self.assertEqual(source["etag"], digest(root / "head" / name))
                span = source["blocks"][-1]
                a, b = span["start"], span["end"]
                self.assertEqual(text[a:b].strip(), "Repeat")
                self.assertEqual((span["start_line"], span["end_line"]), (5, 5))
                for start, end in ((a-1, b), (a, b+1), (0, len(text)), (-1, b), (a, False)):
                    with self.assertRaises(ValueError):
                        self.edit(source, "Replacement", mode="block", start=start, end=end)
                updated = self.edit(source, "Revised", mode="block", start=a, end=b)["pr"]
                self.assertEqual((updated["current_rev"], updated["author"], updated["source_session"]),
                                 (2, "Writer", "test"))
                self.assertEqual(updated["revisions"][-1]["note"], "Manual edit: " + name)
                self.assertEqual((root / "base" / name).read_bytes(), original.encode())
                self.assertEqual((root / "revs/rev-001" / name).read_bytes(), text.encode())
                for folder in ("head", "revs/rev-002"):
                    self.assertEqual((root / folder / name).read_bytes(), (text[:a]+"Revised"+text[b:]).encode())
                self.assertEqual(tree(self.paper), before)

    def test_full_file_preconditions_and_racing_writers(self):
        self.put("refs.bib", "Original")
        before = tree(self.paper)
        self.create({"refs.bib": "Candidate"}, author="Writer")
        pr.request_changes_pr(self.ws, self.key)
        src = self.source("refs.bib")
        self.assertTrue(src["editable"])
        self.assertEqual(src["blocks"], [])
        with self.assertRaisesRegex(ValueError, "No changes"):
            self.edit(src, src["content"])
        for fields in (dict(expected_rev=2), dict(expected_etag="0"*64)):
            stale = self.edit(src, "Other", **fields)
            self.assertEqual((stale["status"], stale["current_rev"], stale["current_etag"]),
                             (412, 1, src["etag"]))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda v: self.edit(src, v, note="Reviewed"), ("First", "Second")))
        winner, loser = sorted(results, key=lambda r: not r["ok"])
        self.assertEqual((winner["pr"]["current_rev"], winner["pr"]["author"]), (2, "Writer"))
        self.assertEqual(winner["pr"]["revisions"][-1]["note"], "Reviewed")
        self.assertEqual((loser["status"], loser["current_rev"]), (412, 2))
        self.assertEqual(loser["current_etag"], digest(self.folder / "head/refs.bib"))
        self.assertEqual((self.folder / "base/refs.bib").read_bytes(), b"Original")
        self.assertEqual(tree(self.paper), before)

    def test_withdraw_and_inactive(self):
        self.put("one.md", "Original")
        self.put("two.md", "Original")
        self.create({"one.md": "Candidate", "two.md": "Updated"})
        first = self.source()
        self.assertTrue(self.edit(first, "Original")["removed_file"])
        self.assertFalse((self.folder / "head/one.md").exists())
        self.assertEqual(self.edit(first, "New")["status"], 412)
        second = self.source("two.md")
        with self.assertRaisesRegex(ValueError, "Close the PR"):
            self.edit(second, "Original")
        self.assertEqual(self.detail()["pr"]["current_rev"], 2)
        pr.close_pr(self.ws, self.key)
        self.assertEqual(self.edit(second, "New")["status"], 409)
        pr.reopen_pr(self.ws, self.key)
        self.assertTrue(self.merge()["ok"])
        self.assertEqual(self.edit(second, "New")["status"], 409)
        self.assertFalse(self.source("two.md")["editable"])

    def test_conflict_rebase_is_atomic_and_file_specific(self):
        self.put("one.md", "Original\n")
        self.put("other.md", "Other\n")
        self.create({"one.md": "Proposed\n", "other.md": "Candidate\n"})
        self.put("one.md", "External\n")
        src = self.source()
        self.assertIn("<<<<<<<", src["conflict_text"])
        resolve = dict(mode="resolve_conflict", expected_live_sha256=src["live_sha256"])
        for marker in ("<<<<<<< live", "||||||| base", "=======", ">>>>>>> proposal"):
            with self.assertRaisesRegex(ValueError, "conflict markers"):
                self.edit(src, "Text\n  " + marker + "\n", **resolve)
        self.put("one.md", "Later\n")
        self.assertEqual(self.edit(src, "Both\n", **resolve)["status"], 412)
        src = self.source()
        resolve["expected_live_sha256"] = src["live_sha256"]
        before = tree(self.folder), tree(self.paper)
        with patch.object(pr, "_check_live", side_effect=pr._SourceChanged("changed")):
            self.assertEqual(self.edit(src, "Both\n", **resolve)["status"], 412)
        self.assertEqual((tree(self.folder), tree(self.paper)), before)
        self.assertTrue(self.edit(src, "Both\n", **resolve)["ok"])
        self.assertEqual(self.source()["conflict_status"], "clean")
        self.assertEqual((self.folder / "base/one.md").read_bytes(), b"Later\n")
        self.assertEqual((self.folder / "base/other.md").read_bytes(), b"Other\n")
        self.assertEqual(tree(self.paper), before[1])

    def test_missing_live_file_requires_explicit_null_digest(self):
        path = self.put("one.md", "Original")
        self.create({"one.md": "Candidate"})
        path.unlink()
        src = self.source()
        self.assertIsNone(src["live_sha256"])
        self.assertEqual(self.edit(src, "Revised", mode="resolve_conflict")["status"], 412)
        self.edit(src, "Revised", mode="resolve_conflict", expected_live_sha256=None)
        self.assertEqual(self.source()["action"], "add")
        self.assertFalse(path.exists())


class MergeTests(Fixture):
    def test_nonoverlapping_real_git_and_python(self):
        base = "start\nline two\nline three\nline four\nend\n"
        names = ["one.tex", "two.bib"]
        for name in names:
            self.put(name, base)
        self.create({n: base.replace("end", "proposal") for n in names})
        self.assertEqual(self.detail()["overall_status"], "clean")
        for name in names:
            self.put(name, base.replace("start", "live"))
        expected = base.replace("start", "live").replace("end", "proposal")
        for path in (os.environ["PATH"], ""):
            with patch.dict(os.environ, PATH=path):
                detail = self.detail()
                self.assertEqual(detail["overall_status"], "auto_mergeable")
                for name in names:
                    self.assertEqual(detail["conflicts"]["files"][name]["merged_text"], expected)
                    f = detail["files"][name]
                    self.assertEqual((f["added"], f["deleted"]), (1, 1))
                    self.assertEqual(f["rendered_blocks"], [])
        self.assertEqual(self.merge()["merge_info"]["merge_strategy"], "three-way")
        for name in names:
            self.assertEqual((self.paper / name).read_text(), expected)

    def test_adjacent_substitutions_and_live_delta(self):
        self.put("a.bib", "A\nB\n")
        self.create({"a.bib": "A\nY\n"})
        self.put("a.bib", "X\nB\n")
        detail = self.detail()
        self.assertEqual(detail["overall_status"], "auto_mergeable")
        hunk = detail["files"]["a.bib"]["unified_hunks"][0]
        self.assertEqual(hunk["lines"][0]["type"], "ctx")
        self.assertEqual(hunk["lines"][0]["text"], "X")
        self.assertTrue(self.merge()["ok"])
        self.assertEqual((self.paper / "a.bib").read_bytes(), b"X\nY\n")

    def test_conflict_and_partial_merge(self):
        self.put("one.md", "A\nB\n")
        self.create({"one.md": "A\nproposed\n", "other.md": "extra"})
        self.put("one.md", "A\nlive\n")
        before = tree(self.paper)
        for path in (os.environ["PATH"], ""):
            with patch.dict(os.environ, PATH=path):
                item = self.detail()["files"]["one.md"]
                self.assertEqual(item["conflict_status"], "conflict")
                self.assertEqual(item["conflict_count"], 1)
                self.assertIn("<<<<<<< live", item["conflict_text"])
                self.assertEqual(item["unified_hunks"][0]["lines"][1]["text"], "B")
        self.assertEqual(self.merge()["conflicts"], ["one.md"])
        self.assertEqual(self.merge(expected_rev=2)["status"], 409)
        with self.assertRaises(ValueError):
            self.merge(selected_files=[])
        self.assertEqual(tree(self.paper), before)
        info = self.merge(selected_files=["other.md"], expected_rev=1)["merge_info"]
        self.assertEqual(info["skipped_files"], ["one.md"])
        self.assertEqual((self.paper / "one.md").read_text(), "A\nlive\n")
        self.assertEqual((self.paper / "other.md").read_text(), "extra")
        self.assertEqual(self.merge()["status"], 409)
        self.assertEqual(pr.reopen_pr(self.ws, self.key)["status"], 409)

    def test_add_delete_and_already_applied(self):
        for n in ("gone", "delete", "modify"):
            self.put(n, "base")
        self.create({"same": "head", "new": "head", "gone": None, "delete": None, "modify": "head"})
        self.put("same", "head")
        self.put("new", "different")
        self.put("delete", "different")
        (self.paper / "gone").unlink()
        (self.paper / "modify").unlink()
        detail = self.detail()
        self.assertEqual(detail["conflicts"]["conflicts"], ["delete", "modify", "new"])
        for name in ("same", "gone"):
            f = detail["files"][name]
            self.assertEqual(f["conflict_status"], "already_applied")
            self.assertEqual(f["added"] + f["deleted"], 0)
            self.assertEqual(f["base_stats"]["added"] + f["base_stats"]["deleted"], 1)
        report = pr.check_pr_conflicts(self.ws, self.paper, self.key, ["same", "gone"])
        self.assertEqual(report["overall_status"], "already_applied")

    def test_markdown_rendered_and_historical(self):
        old = "# Title\n\nA <tag> here.\n\n- Item\n\n| A | B |\n|---|---|\n| 1 | 2 |\n"
        self.put("chapter.md", old)
        self.create({"chapter.md": old.replace("<tag>", "<script>")})
        detail = self.detail()["files"]["chapter.md"]
        self.assertEqual([b["kind"] for b in detail["rendered_blocks"]], ["h1", "p", "list", "table"])
        self.assertIn("md-h1", detail["rendered_blocks"][0]["new_html"])
        self.assertIn("<table", detail["rendered_blocks"][3]["inline_html"])
        self.assertIn("<ins", detail["rendered_blocks"][1]["inline_html"])
        self.assertNotIn("<script>", detail["rendered_blocks"][1]["inline_html"])
        lines = detail["unified_hunks"][0]["lines"]
        self.assertEqual([r["type"] for r in lines[2:4]], ["del", "add"])
        self.assertIn("<del", lines[2]["html"])
        self.assertIn("&lt;", lines[3]["html"])
        self.assertEqual(lines[3]["new_line"], 3)
        self.assertIsNone(lines[3]["old_line"])
        pr.close_pr(self.ws, self.key)
        self.put("chapter.md", "edited again")
        self.assertEqual(self.detail()["files"]["chapter.md"]["unified_hunks"], detail["unified_hunks"])

    def test_markdown_sync_delete_and_new_snapshot(self):
        self.put("one.md", "old")
        self.put("gone.md", "obsolete")
        for version in ("v1", "v2"):
            shutil.copytree(self.paper, self.ws / "versions" / version)
        before = tree(self.ws / "versions/v1")
        self.create({"one.md": "new", "gone.md": None, "sub/two.md": "added"})
        self.assertTrue(self.merge()["merge_info"]["synced_latest"])
        self.assertEqual(tree(self.ws / "versions/v2"), tree(self.paper))
        self.assertEqual(before, tree(self.ws / "versions/v1"))
        self.key = self.create({"one.md": "third"})["id"]
        info = self.merge(create_snapshot=True, snapshot_label="Review")["merge_info"]
        self.assertEqual(info["created_snapshot"], "v3")
        self.assertEqual(json.loads(self.config.read_bytes())["version_labels"]["v3"], "Review")
        self.assertEqual((self.ws / "versions/v2/one.md").read_text(), "new")
        self.assertEqual(tree(self.ws / "versions/v3"), tree(self.paper))

    def test_failed_sync_reverts_all_writes(self):
        self.put("a.md", "first")
        self.put("b.md", "second")
        version = self.ws / "versions/v1"
        shutil.copytree(self.paper, version)
        (version / "b.md").unlink()
        (version / "b.md").symlink_to(self.paper / "a.md")
        self.create({"a.md": "new", "b.md": None})
        before = tree(self.paper)
        result = self.merge()
        self.assertTrue(result["rolled_back"])
        self.assertEqual((version / "a.md").read_text(), "first")
        self.assertEqual(tree(self.paper), before)
        self.assertEqual(pr.get_pr(self.ws, self.key)["status"], "open")


class ReviewTests(Fixture):
    def test_review_etag_and_feedback(self):
        self.create({"a.md": "one", "b.md": "two"})
        empty = pr.get_pr_comments(self.ws, self.key)
        self.assertEqual(empty["comments"], [])
        comments = [dict(id="last", file="b.md", body="Check ending", line=3),
                    dict(file="a.md", body="Revise", start_line=1, end_line=2, quote="A\nB"),
                    dict(file="a.md", body="Done", status="resolved")]
        saved = pr.save_pr_comments(self.ws, self.key, comments, empty["etag"])
        self.assertNotEqual(saved["etag"], empty["etag"])
        stale = pr.save_pr_comments(self.ws, self.key, [], empty["etag"])
        self.assertEqual(stale["status"], 412)
        self.assertEqual(pr.get_pr_comments(self.ws, self.key)["comments"], saved["comments"])
        feedback = pr.export_review_feedback(self.ws, self.key, "Please revise", "http://127.0.0.1:9000")
        for key in ("PR #1", "Draft changes", "Revision 1", "L1–L2", "> A\n> B", "Please revise",
                    "submit_pr.py --pr pr-001", "revision 2", "/prs/pr-001"):
            self.assertIn(key, feedback)
        self.assertNotIn("Done", feedback)
        self.assertLess(feedback.index("Revise"), feedback.index("Check ending"))
        items = saved["comments"]
        items[0].update(body="Fixed", status="resolved")
        edited = pr.save_pr_comments(self.ws, self.key, items[:1], saved["etag"])
        self.assertEqual(edited["comments"][0]["status"], "resolved")
        self.assertNotIn("Fixed", pr.export_review_feedback(self.ws, self.key))
        self.assertEqual(pr.save_pr_comments(self.ws, self.key, [], edited["etag"])["comments"], [])

    def test_transitions(self):
        self.create({"a.md": "first"})
        self.assertEqual(pr.request_changes_pr(self.ws, self.key, "More")["pr"]["status"], "changes_requested")
        updated = pr.update_pr(self.ws, self.paper, self.key, {"a.md": "second"})
        self.assertEqual(updated["status"], "open")
        closed = pr.close_pr(self.ws, self.key, "Paused")["pr"]
        self.assertTrue(closed["closed_at"].endswith("Z"))
        self.assertEqual(closed["close_reason"], "Paused")
        self.assertEqual(self.merge()["status"], 409)
        self.assertEqual(pr.request_changes_pr(self.ws, self.key)["status"], 409)
        with self.assertRaises(ValueError):
            pr.update_pr(self.ws, self.paper, self.key, {"a.md": "third"})
        self.assertIsNone(pr.reopen_pr(self.ws, self.key)["pr"]["closed_at"])
        pr.request_changes_pr(self.ws, self.key)
        self.assertTrue(self.merge()["ok"])
        self.assertEqual(pr.reopen_pr(self.ws, self.key)["status"], 409)

    def test_unavailable_build_and_conflicted_selection(self):
        self.create({"file.md": "proposed"})
        self.assertFalse(pr.build_pr_pdf(self.ws, self.paper, self.key)["available"])
        self.put("main.tex", r"\begin{document}Body\end{document}")
        with patch.dict(os.environ, PATH=""):
            for mode, error in (("preview", "pdflatex"), ("redline", "latexdiff")):
                result = pr.build_pr_pdf(self.ws, self.paper, self.key, mode)
                self.assertFalse(result["ok"])
                self.assertIn(error, result["error"])
        self.put("file.md", "live")
        self.assertEqual(pr.build_pr_pdf(self.ws, self.paper, self.key)["status"], 409)


class LatexTests(Fixture):
    def setUp(self):
        super().setUp()
        self.put("main.tex", r"""\documentclass{article}
\newcommand{\sampleword}{Sample}
\begin{document}
\input{sections/first}
\input{sections/second}
\end{document}
""")
        self.first = "sections/first.tex"
        self.second = "sections/second.tex"
        self.original = "\\section{Start}\\label{sec:start}\nA short introduction.\n"
        self.changed = self.original.replace("short", "revised")
        self.put(self.first, self.original)
        self.put(self.second, r"""\section{End}
\sampleword{} in Section~\ref{sec:start}. Let $x=1$.
""")
        self.pdf = self.paper / "main.pdf"

    def compile_live(self):
        if not shutil.which("pdflatex") or not shutil.which("pdfinfo"):
            self.skipTest("Requires pdflatex and pdfinfo")
        latex.rebuild_pdf(self.ws, self.paper, "main.tex", self.pdf)
        self.assertEqual(latex._pages(self.pdf), 1)

    def build(self, mode, **kwargs):
        result = pr.build_pr_pdf(self.ws, self.paper, self.key, mode=mode, page_limit=4, **kwargs)
        self.assertTrue(result["ok"], result)
        path = Path(result["pdf_path"])
        self.assertEqual(path.parent, self.folder / "preview")
        self.assertTrue(path.read_bytes().startswith(b"%PDF-"))
        return result

    def test_rendering_uses_context_and_freezes_after_close(self):
        text = (self.paper / self.second).read_text().replace("Let", "Set")
        self.create({self.second: text})
        blocks = self.detail()["files"][self.second]["rendered_blocks"]
        self.assertIn("Sample", blocks[-1]["new_html"])
        self.assertIn("<ins", blocks[-1]["inline_html"])
        self.assertIn("x=1", blocks[-1]["new_html"])
        self.assertEqual(blocks[-1]["start_line"], 2)
        pr.close_pr(self.ws, self.key)
        (self.paper / "main.tex").unlink()
        self.assertEqual(blocks, self.detail()["files"][self.second]["rendered_blocks"])

    def test_real_preview_redline_cache_and_rev(self):
        self.compile_live()
        if not shutil.which("latexdiff"):
            self.skipTest("Requires latexdiff")
        latex.snapshot_en_version(self.ws, self.paper)
        before = tree(self.paper), tree(self.ws / "en_versions")
        self.create({self.first: self.changed})
        preview = self.build("preview")
        self.assertFalse(preview["cached"])
        self.assertEqual((preview["pages"], preview["base_pages"], preview["page_delta"]), (1, 1, 0))
        self.assertEqual(preview["page_limit"], 4)
        for key in ("overfull_count", "undefined_refs", "undefined_cites"):
            self.assertEqual(preview[key], 0)
        red = self.build("redline")
        self.assertFalse(red["cached"])
        self.assertEqual((red["redline_pages"], red["preview_pages"], red["base_pages"]), (1, 1, 1))
        self.assertEqual(red["page_delta"], 0)
        for mode in ("preview", "redline"):
            self.assertTrue(self.build(mode)["cached"])
        pr.update_pr(self.ws, self.paper, self.key, {self.first: self.changed + "\\newpage\nExtra text.\n"})
        updated = self.build("preview")
        self.assertFalse(updated["cached"])
        self.assertEqual(updated["page_delta"], 1)
        self.assertNotEqual(updated["pdf_path"], preview["pdf_path"])
        self.assertFalse(self.build("redline")["cached"])
        self.assertEqual((tree(self.paper), tree(self.ws / "en_versions")), before)
        self.put("extra.sty", "% changed asset\n")
        self.assertFalse(self.build("preview")["cached"])

    def test_cache_storage_excluded_from_hashes_and_staging(self):
        def fingerprints():
            inputs = latex._sources(self.paper, "main.tex")[0]
            return (pr._hash_sources(self.paper, self.ws, "main.tex", self.pdf),
                    latex._fingerprint(self.paper, self.ws, "main.tex", inputs, inputs))

        before = fingerprints()
        for folder in ("build_cache/live", ".warm_preview", "sections/build_cache", "sections/.warm_other"):
            self.put(folder + "/file.tex", "ignored")
            self.put(folder + "/meta.json", "{}")
            self.put(folder + "/file.bib", "ignored")
            with self.assertRaises(ValueError):
                self.create({folder + "/file.tex": "edit"})
        self.assertEqual(fingerprints(), before)
        staged = self.root / "staged"
        staged.mkdir()
        latex._stage_assets(staged, self.paper, self.ws, "main.tex", {}, {})
        self.assertFalse(any(latex._cache_path(p.relative_to(staged)) for p in staged.rglob("*")))
        self.assertIsNone(latex._bib_hash(staged))
        self.assertFalse((staged / "sections").is_symlink())
        shared = pr._hash_sources(self.paper, self.paper, "main.tex", self.pdf)
        self.assertEqual(shared, before[0])

    @unittest.skipUnless(shutil.which("latexdiff"), "Requires latexdiff")
    def test_separate_warm_caches_across_proposal_revisions_and_version_redlines(self):
        self.compile_live()
        latex.snapshot_en_version(self.ws, self.paper)
        self.create({self.first: self.changed})
        before = tree(self.paper), tree(self.ws / "en_versions")
        for revision in (1, 2):
            if revision == 2:
                pr.update_pr(self.ws, self.paper, self.key, {self.first: self.changed.replace("revised", "new")})
            for mode in ("preview", "redline", "version"):
                with self.subTest(mode=mode, revision=revision), patch.object(latex, "_run", wraps=latex._run) as run:
                    if mode == "version":
                        result = latex.build_redline_pdf(self.ws, self.paper, "en-v1", "live", force=True)
                        self.assertTrue(result["ok"], result)
                        cache = self.ws / "en_diffs/.warm_en-v1_to_live"
                    else:
                        result = self.build(mode)
                        cache = self.folder / "preview" / (".warm_" + mode)
                    self.assertFalse(result["cached"])
                    self.assertFalse({"warm_hit", "passes", "bibtex_ran"} & result.keys())
                    stats = json.loads((cache / "meta.json").read_text())
                    commands = [c.args[0] for c in run.call_args_list if c.args[0][0] == "pdflatex"]
                    self.assertEqual(stats["warm_hit"], revision == 2)
                    self.assertEqual(len(commands), stats["passes"])
                    if revision == 2:
                        self.assertEqual(len(commands), 1)
                    else:
                        self.assertIn("-draftmode", commands[0])
                    self.assertEqual(any("-synctex=1" in c for c in commands), mode == "preview")
                    self.assertEqual(Path(result["pdf_path"]).with_suffix(".synctex.gz").exists(), mode == "preview")
        self.assertEqual((tree(self.paper), tree(self.ws / "en_versions")), before)

    def test_real_redline_preserves_removed_citation_keys(self):
        if not shutil.which("latexdiff") or not shutil.which("bibtex"):
            self.skipTest("Requires latexdiff and bibtex")
        main = (self.paper / "main.tex").read_text()
        self.put("main.tex", main.replace(r"\end{document}", r"""\bibliographystyle{plain}
\bibliography{refs}
\end{document}"""))
        entry = "@misc{before, author={A. Example}, title={One}, year={2020}}\n"
        self.put("refs.bib", entry)
        self.put(self.first, self.original + "Read \\cite{before}.\n")
        self.compile_live()
        before = tree(self.paper)
        self.create({self.first: self.changed + "Read \\cite{after}.\n",
                     "refs.bib": entry.replace("before", "after").replace("One", "Two")})
        self.assertEqual(self.build("preview")["undefined_cites"], 0)
        self.assertGreaterEqual(self.build("redline")["redline_pages"], 1)
        self.assertEqual(before, tree(self.paper))

    def test_real_preview_selection_and_conflicts(self):
        self.compile_live()
        self.create({self.first: self.changed, self.second: r"\undefinedcommand"})
        self.put(self.second, "Concurrent change.\n")
        before = tree(self.paper)
        result = pr.build_pr_pdf(self.ws, self.paper, self.key, "preview")
        self.assertEqual(result["conflicts"], [self.second])
        self.assertEqual(self.build("preview", selected_files=[self.first])["pages"], 1)
        self.assertEqual(tree(self.paper), before)

    def test_revision_change_during_preview_is_reported(self):
        self.create({self.first: self.changed})

        def compile_stub(directory, main_tex, **kwargs):
            pr.update_pr(self.ws, self.paper, self.key, {self.first: "Another revision"})
            pdf = directory / "main.pdf"
            pdf.write_bytes(b"%PDF-placeholder")
            return pdf, "done"

        with patch.object(latex, "compile_pdf", side_effect=compile_stub):
            result = pr.build_pr_pdf(self.ws, self.paper, self.key, "preview")
        self.assertEqual(result["status"], 409)
        self.assertFalse(result["ok"])
        self.assertFalse(list((self.folder / "preview").glob("*.pdf")))

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("latexdiff"), "Requires PDF text and redline tools")
    def test_manual_revision_rebuild_and_publish(self):
        self.compile_live()
        before = tree(self.paper)
        self.create({self.first: self.changed})
        old = [Path(self.build(mode)["pdf_path"]) for mode in ("redline", "preview")]
        src = pr.get_pr_source(self.ws, self.paper, self.key, self.first)
        updated = self.changed.replace("revised", "manual")
        result = pr.edit_pr(self.ws, self.paper, self.key, file=self.first, mode="file",
                            expected_rev=1, expected_etag=src["etag"], content=updated)
        self.assertEqual(result["pr"]["current_rev"], 2)
        for path in old:
            self.assertFalse(path.exists() or path.with_suffix(".json").exists())

        def verify(path):
            text = subprocess.check_output(["pdftotext", path, "-"], text=True)
            self.assertIn("manual", text)
            self.assertNotIn("revised", text)

        for mode in ("redline", "preview"):
            pdf = self.build(mode)
            self.assertFalse(pdf["cached"])
            verify(pdf["pdf_path"])
        self.assertEqual(tree(self.paper), before)
        self.assertTrue(self.merge(expected_rev=2)["ok"])
        self.assertEqual((self.paper / self.first).read_text(), updated)
        verify(self.pdf)

    def test_external_editor_during_build(self):
        self.create({self.first: self.changed, "new.txt": "candidate"})

        def rebuild_stub(*args):
            self.put(self.first, "External revision")
            raise ValueError("Sources changed")

        with patch.object(latex, "rebuild_pdf", side_effect=rebuild_stub):
            self.assertEqual(self.merge()["status"], 409)
        self.assertEqual((self.paper / self.first).read_text(), "External revision")
        self.assertFalse((self.paper / "new.txt").exists())
        self.assertEqual(pr.get_pr(self.ws, self.key)["status"], "open")

    def test_real_compile_failure_restores_add_modify_delete(self):
        self.compile_live()
        self.put("remove.txt", "preserved\r\n").chmod(0o640)
        self.create({self.first: self.changed + r"\undefinedcommand", "nested/new.md": "new", "remove.txt": None})
        before = tree(self.paper)
        result = self.merge()
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 422)
        self.assertTrue(result["rolled_back"])
        self.assertIn("Undefined control sequence", result["log"])
        self.assertEqual(tree(self.paper), before)
        self.assertEqual((self.paper / "remove.txt").stat().st_mode & 0o777, 0o640)
        self.assertEqual(pr.get_pr(self.ws, self.key)["status"], "open")

    def test_real_sync_and_new_snapshot(self):
        self.compile_live()
        latex.snapshot_en_version(self.ws, self.paper)
        cache = self.ws / "en_diffs"
        cache.mkdir()
        (cache / "stale.pdf").write_bytes(b"%PDF-stale")
        self.create({self.first: self.changed})
        original = self.detail()["files"][self.first]
        old_pdf = digest(self.pdf)
        result = self.merge(sync_latest=True)
        self.assertTrue(result["ok"], result)
        info = result["merge_info"]
        self.assertTrue(info["pdf_rebuilt"] and info["synced_latest"])
        self.assertNotEqual(digest(self.pdf), old_pdf)
        self.assertFalse((cache / "stale.pdf").exists())
        root = self.ws / "en_versions"
        first = root / "en-v1"
        version = latex.list_en_versions(self.ws, self.paper)[0]
        self.assertEqual(version["pages"], 1)
        self.assertTrue(version["updated_at"].endswith("Z"))
        for name, sha in version["files_sha256"].items():
            self.assertEqual(digest(first / name), sha)
            self.assertEqual(digest(self.paper / name), sha)
        self.assertEqual((first / self.first).read_text(), self.changed)
        historical = self.detail()["files"][self.first]
        self.assertEqual(historical["unified_hunks"], original["unified_hunks"])
        self.assertEqual(historical["rendered_blocks"], original["rendered_blocks"])
        before = tree(first)
        self.key = self.create({self.first: self.original})["id"]
        result = self.merge(create_snapshot=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["merge_info"]["created_snapshot"], "en-v2")
        self.assertEqual(tree(first), before)
        self.assertEqual((root / "en-v2" / self.first).read_text(), self.original)
        self.assertEqual(latex.list_en_versions(self.ws, self.paper)[1]["label"], "PR #2: Draft changes")


if __name__ == "__main__":
    unittest.main()
