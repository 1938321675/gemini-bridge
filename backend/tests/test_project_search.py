import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_bridge.project_registry import Projects
from gemini_bridge.project_tree import search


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
