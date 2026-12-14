import errno
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_bridge import project_tree
from gemini_bridge.project_registry import Projects
from gemini_bridge.project_tree import search


class _WinAccessDenied(PermissionError):
    errno = None
    winerror = 5


class ProjectSearchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = root / "测试 项目"
        self.project.mkdir()
        state = root / "state"
        state.mkdir()
        config = state / "projects.json"
        config.write_text(json.dumps({"default": "demo", "projects": {
            "demo": {"root": str(self.project), "instructions": [], "tasks": {}}}}))
        self.projects = Projects(config, root, state)
        self.config, self.root, self.state = config, root, state
        sub = self.project / "资料"
        sub.mkdir()
        (self.project / ".gitignore").write_text("*.txt\nprivate/\n", encoding="utf-8")
        (sub / ".gitignore").write_text("!你好.txt\n", encoding="utf-8")
        (sub / "你好.txt").write_text("Windows 中文\n", encoding="utf-8")
        (sub / "ignore.txt").write_text("Windows hidden\n")
        (sub / "private").mkdir()
        (sub / "private" / "你好.txt").write_text("Windows hidden\n")

    def hits(self, mode, query, under=".", include=False):
        return search(self.projects, None, None, mode, query, under, "*.txt", False, include, 0, 40)["matches"]

    def test_plain_directory_and_missing_git(self):
        for absent in (False, True):
            with self.subTest(absent=absent), patch.dict("os.environ", {
                    "GEMINI_GIT_BIN": str(self.project / "missing-git")} if absent else {}):
                self.assertEqual(self.hits("name", "*"), [{"path": "资料/你好.txt"}])
                self.assertEqual(self.hits("text", "windows", "资料"), [
                    {"path": "资料/你好.txt", "line": 1, "column": 1, "excerpt": "Windows 中文"}])
                self.assertEqual(len(self.hits("text", "windows", include=True)), 3)

    def test_utf8_bom_on_first_ignore_rule(self):
        (self.project / ".gitignore").write_text("*.txt\nprivate/\n", encoding="utf-8-sig")
        with patch.dict("os.environ", {"GEMINI_GIT_BIN": str(self.project / "missing-git")}):
            self.assertEqual(self.hits("name", "*"), [{"path": "资料/你好.txt"}])

    def test_project_data_never_starts_git(self):
        (self.project / ".git").mkdir()
        (self.project / ".git" / "private.txt").write_text("Windows")
        with patch.object(subprocess, "Popen", side_effect=AssertionError("No project subprocess")):
            self.assertEqual(self.projects.describe()["checkout"], str(self.project))
            self.assertEqual(self.hits("name", "*"), [{"path": "资料/你好.txt"}])
            self.assertNotIn(".git/private.txt", [r["path"] for r in self.hits("name", "*", include=True)])

    def test_unregistered_worktree_is_not_trusted(self):
        other = self.root / "unregistered"
        other.mkdir()
        with self.assertRaises(PermissionError):
            self.projects.select("demo", str(other))

    def test_overbroad_legacy_roots_are_rejected(self):
        for root in (Path.home(), Path(self.project.anchor), self.state.parent):
            with self.subTest(root=root):
                self.config.write_text(json.dumps({"projects": {"demo": {"root": str(root)}}}))
                projects = Projects(self.config, self.root, self.state)
                with self.assertRaises(ValueError):
                    projects.select("demo")

    def test_registered_root_replaced_by_symlink_is_no_longer_trusted(self):
        old = self.root / "previous"
        other = self.root / "unregistered"
        other.mkdir()
        self.project.rename(old)
        try:
            self.project.symlink_to(other, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        with self.assertRaises((ValueError, PermissionError)):
            self.projects.select("demo")

    def denied_files(self, rules):
        real = project_tree.regular_at

        @contextmanager
        def guarded(checkout, path):
            for needle, exc in rules:
                if needle in path.as_posix():
                    raise exc
            with real(checkout, path) as opened:
                yield opened

        return patch.object(project_tree, "regular_at", guarded)

    def test_search_reports_zero_permission_denied_without_sample(self):
        result = search(self.projects, None, None, "text", "windows", "资料", "*.txt", False, False, 0, 40)
        self.assertEqual(result["permission_denied_files"], 0)
        self.assertNotIn("permission_denied_sample", result)
        self.assertEqual(result["files_skipped_so_far"], 0)

    def test_access_denied_files_are_counted_with_sample_cap(self):
        denied = self.project / "资料" / "denied"
        denied.mkdir()
        for name in "abcdefgh":
            (denied / f"{name}.py").write_text("Windows denied\n", encoding="utf-8")
        rules = [("/denied/a.py", PermissionError(errno.EACCES, "Access denied")),
                 ("/denied/b.py", PermissionError(errno.EPERM, "Operation not permitted")),
                 ("/denied/c.py", _WinAccessDenied("Access is denied"))]
        rules += [(f"/denied/{name}.py", PermissionError(errno.EACCES, "Access denied")) for name in "defgh"]
        with self.denied_files(rules):
            result = search(self.projects, None, None, "text", "windows", ".", "*.py", False, False, 0, 40)
        self.assertEqual(result["files_skipped_so_far"], 8)
        self.assertEqual(result["permission_denied_files"], 8)
        sample = result["permission_denied_sample"]
        self.assertEqual(len(sample), 5)
        self.assertEqual(len(set(sample)), 5)
        for entry in sample:
            self.assertTrue(entry.startswith("资料/denied/"))
            self.assertNotIn("\\", entry)
        self.assertEqual(result["matches"], [])

    def test_internal_permission_errors_are_not_counted_as_access_denied(self):
        for name in ("link-a", "link-b"):
            (self.project / "资料" / f"{name}.py").write_text("Windows link\n", encoding="utf-8")
        exc = PermissionError("Symlinks are not allowed for this operation.")
        with self.denied_files([("link-", exc)]):
            result = search(self.projects, None, None, "text", "windows", ".", "*.py", False, False, 0, 40)
        self.assertEqual(result["files_skipped_so_far"], 2)
        self.assertEqual(result["permission_denied_files"], 0)
        self.assertNotIn("permission_denied_sample", result)

    def test_unreadable_gitignore_does_not_abort_search(self):
        exc = PermissionError(errno.EACCES, "Access denied")
        with self.denied_files([(".gitignore", exc)]):
            result = search(self.projects, None, None, "text", "windows", ".", "*.txt", False, False, 0, 40)
        self.assertEqual(result["permission_denied_files"], 0)
        self.assertEqual(result["files_skipped_so_far"], 0)
        self.assertIn("资料/你好.txt", [m["path"] for m in result["matches"]])
