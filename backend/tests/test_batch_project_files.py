import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from gemini_bridge import files, project_edit
from gemini_bridge.control_store import Problem
from gemini_bridge.permission_engine import Permissions, ProtectedMCP
from gemini_bridge.permission_scope import preview
from gemini_bridge.project_registry import Projects


class Owner:
    issuer = "https://batch.example.invalid"

    def connections(self):
        return {"batch-test": "Batch tests"}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def edit(path, before, after, *, expected=None):
    return {"path": path, "expected_sha256": expected or sha(before),
            "edits": [{"old_text": before, "new_text": after}]}


class BatchProjectFileTests(unittest.IsolatedAsyncioTestCase):
    cid = "batch-test"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.checkout = root / "demo"
        self.checkout.mkdir()
        state = root / "state"
        state.mkdir()
        config = state / "projects.json"
        config.write_text(json.dumps({"default": "demo", "projects": {
            "demo": {"root": str(self.checkout), "tasks": {}, "instructions": []},
        }}), encoding="utf-8")
        self.projects = Projects(config, root, state)
        mcp = ProtectedMCP("Batch fixture")
        project_edit.add_edit_tools(mcp, self.projects)
        files.add_file_tools(mcp, self.projects)
        auth = Owner()
        self.engine = Permissions(mcp, self.projects, auth, state / "control.sqlite3")
        self.revision = 0
        self.a, self.b = self.checkout / "a.txt", self.checkout / "b.txt"
        self.a.write_bytes(b"old a\n")
        self.b.write_bytes(b"old b\n")
        self.edits = [edit("a.txt", "old a", "new a", expected=sha("old a\n")),
                      edit("b.txt", "old b", "new b", expected=sha("old b\n"))]

    def policy(self, *, read="allow", write="ask"):
        policy = dict(connectionId=self.cid, read=read, write=write)
        self.engine.store.save("demo", policy, self.revision, Owner.issuer)
        self.revision += 1

    async def call(self, tool, **args):
        result = await self.engine.call(self.cid, tool, args)
        if isinstance(result, dict):
            return result
        return result.structuredContent or json.loads(result.content[0].text)

    async def approve(self, aid):
        self.engine.store.decide(aid, "allow_once", instance=Owner.issuer)
        with self.engine.store.tx() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
        await self.engine.run_approved(row)
        return await self.call("approval_status", id=aid)

    async def test_patch_previews_read_only_but_applies_only_after_approval(self):
        self.policy(write="deny")
        result = await self.call("patch_project_files", files=self.edits, dry_run=True)
        self.assertFalse(result["written"])
        self.assertFalse(result["diff_truncated"])
        self.assertIn("+new a\n", result["diff"])
        self.assertIn("+new b\n", result["diff"])
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), (b"old a\n", b"old b\n"))
        with self.assertRaises(PermissionError):
            await self.call("patch_project_files", files=self.edits)
        self.policy()
        receipt = await self.call("patch_project_files", files=self.edits)
        self.assertEqual(self.a.read_bytes(), b"old a\n")
        result = (await self.approve(receipt["id"]))["result"]
        self.assertTrue(result["written"])
        self.assertEqual(result["checkout"], str(self.checkout))
        self.assertEqual([item["after_sha256"] for item in result["files"]], [sha("new a\n"), sha("new b\n")])
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), (b"new a\n", b"new b\n"))
        self.assertEqual(self.engine.store.approvals()["items"][0]["status"], "succeeded")

    async def test_patch_reports_all_bad_files_without_writing_any(self):
        self.policy()
        bad = self.checkout / "bad-match.txt"
        bad.write_bytes(b"existing")
        files = [self.edits[0], dict(self.edits[1], expected_sha256=sha("outdated")),
                 edit(bad.name, "missing", "new", expected=sha("existing"))]
        with self.assertRaisesRegex(ValueError, r"(?s)b\.txt.*bad-match\.txt"):
            await self.call("patch_project_files", files=files)
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes(), bad.read_bytes()),
                         (b"old a\n", b"old b\n", b"existing"))

    async def test_patch_publish_failure_restores_prior_file_and_cleans_staged_files(self):
        self.policy()
        commit = project_edit.commit_temp_file

        def fail_second(temp, target, *args, **kwargs):
            if target == self.b:
                self.assertEqual(self.a.read_bytes(), b"new a\n")
                raise OSError("fixture publish failure")
            return commit(temp, target, *args, **kwargs)

        receipt = await self.call("patch_project_files", files=self.edits)
        with patch.object(project_edit, "commit_temp_file", side_effect=fail_second):
            self.assertEqual((await self.approve(receipt["id"]))["status"], "failed")
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()), (b"old a\n", b"old b\n"))
        self.assertCountEqual(self.checkout.iterdir(), [self.a, self.b])

    async def test_patch_rollback_does_not_overwrite_a_subsequent_edit(self):
        self.policy()
        commit = project_edit.commit_temp_file

        def fail_second(temp, target, *args, **kwargs):
            if target == self.b:
                self.a.write_bytes(b"external edit\n")
                raise OSError("fixture publish failure")
            return commit(temp, target, *args, **kwargs)

        receipt = await self.call("patch_project_files", files=self.edits)
        with patch.object(project_edit, "commit_temp_file", side_effect=fail_second):
            self.assertEqual((await self.approve(receipt["id"]))["status"], "failed")
        self.assertEqual(self.a.read_bytes(), b"external edit\n")
        self.assertEqual(self.b.read_bytes(), b"old b\n")
        self.assertCountEqual(self.checkout.iterdir(), [self.a, self.b])

    async def test_full_write_diff_includes_new_empty_files_and_line_endings(self):
        self.policy(read="deny")
        receipt = await self.call("write_project_files", files=[
            {"path": "first.txt", "content": ""},
            {"path": "b.txt", "content": "first\r\nlast\t ", "overwrite": True},
        ])
        approval, = self.engine.store.approvals()["items"]
        self.assertEqual(receipt["id"], approval["id"])
        self.assertIn("--- /dev/null", approval["diff"])
        self.assertIn("new empty UTF-8 file", approval["diff"])
        self.assertIn(r"+first\r", approval["diff"])
        self.assertIn(r"+last\t\x20", approval["diff"])
        self.assertIn("No newline at end of file", approval["diff"])
        self.assertFalse((self.checkout / "first.txt").exists())
        status = await self.approve(receipt["id"])
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual((self.checkout / "first.txt").read_bytes(), b"")
        self.assertEqual(self.b.read_bytes(), b"first\r\nlast\t ")

    async def test_binary_oversized_and_unpreviewable_writes_are_not_queued(self):
        self.policy()
        binary = self.checkout / "binary.txt"
        binary.write_bytes(b"x\0y")
        cases = [
            ("write_file", {"path": "a.txt", "content": "YQ==", "encoding": "base64", "overwrite": True}),
            ("write_file", {"path": "binary.txt", "content": "replace", "overwrite": True}),
            ("write_file", {"path": "new.txt", "content": "x\0y"}),
            ("write_file", {"path": "new.txt", "content": "x" * 49_000}),
            ("apply_patch", {"path": "a.txt", "expected_sha256": sha("old a\n"),
                             "edits": [{"old_text": "old", "new_text": "x\0y"}]}),
            ("patch_project_files", {"files": [dict(self.edits[0], edits=[{"old_text": "old", "new_text": "a" * 25_000}]),
                                               dict(self.edits[1], edits=[{"old_text": "old", "new_text": "b" * 25_000}])]}),
            ("write_project_files", {"files": [{"path": "new.txt", "content": "ok"},
                                                {"path": "a.txt", "content": "no"}]}),
        ]
        for tool, args in cases:
            with self.subTest(tool=tool), self.assertRaises((ValueError, OSError)):
                await self.call(tool, **args)
        self.assertFalse((self.checkout / "new.txt").exists())
        self.assertEqual(self.a.read_bytes(), b"old a\n")
        self.assertEqual(binary.read_bytes(), b"x\0y")
        self.assertEqual(self.engine.store.approvals()["items"], [])

    async def test_write_file_creates_missing_parent_directories_after_approval(self):
        self.policy()
        dest = self.checkout / "deep" / "nested" / "task.md"
        receipt = await self.call("write_file", path="deep/nested/task.md", content="hello")
        self.assertIsInstance(receipt, dict)
        self.assertFalse((self.checkout / "deep").exists())
        status = await self.approve(receipt["id"])
        self.assertEqual(status["status"], "succeeded")
        self.assertEqual(dest.read_bytes(), b"hello")
        self.assertTrue(dest.parent.is_dir())

    async def test_write_file_creates_missing_parents_directly_when_write_allowed(self):
        self.policy(write="allow")
        result = await self.engine.call(self.cid, "write_file", {"path": "x/y/z.txt", "content": "ok"})
        self.assertIn("Wrote 2 bytes", result.content[0].text)
        self.assertEqual((self.checkout / "x" / "y" / "z.txt").read_bytes(), b"ok")
        self.assertEqual(self.engine.store.approvals()["items"], [])

    async def test_write_batch_creates_missing_parents_and_keeps_path_boundaries(self):
        self.policy(write="allow")
        batch = await self.call("write_project_files", files=[
            {"path": "one/a/first.txt", "content": "first"},
            {"path": "two/b/second.txt", "content": "second"},
        ])
        self.assertTrue(all(item["ok"] for item in batch["results"]))
        self.assertEqual((self.checkout / "one" / "a" / "first.txt").read_bytes(), b"first")
        self.assertEqual((self.checkout / "two" / "b" / "second.txt").read_bytes(), b"second")
        with self.assertRaises(PermissionError):
            await self.call("write_file", path=str(self.checkout.parent / "outside-dir" / "escape.txt"), content="no")
        self.assertFalse((self.checkout.parent / "outside-dir").exists())
        blocker = self.checkout / "blocker.txt"
        blocker.write_bytes(b"file")
        with self.assertRaises((FileNotFoundError, OSError)):
            await self.call("write_file", path="blocker.txt/child.txt", content="no")

    async def test_queued_create_with_missing_parent_goes_stale_if_target_appears(self):
        self.policy()
        dest = self.checkout / "later" / "created.txt"
        queued = await self.call("write_file", path="later/created.txt", content="queued")
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"local copy")
        self.assertEqual((await self.approve(queued["id"]))["status"], "stale")
        self.assertEqual(dest.read_bytes(), b"local copy")

    async def test_write_file_rejects_when_parent_is_a_file(self):
        self.policy(write="allow")
        blocker = self.checkout / "blocker.txt"
        blocker.write_bytes(b"file")
        with self.assertRaises((FileNotFoundError, OSError)):
            await self.engine.call(self.cid, "write_file", {"path": "blocker.txt/child.txt", "content": "no"})
        self.assertEqual(blocker.read_bytes(), b"file")

    async def test_legacy_allow_becomes_ask_and_legacy_pending_is_stale(self):
        store = self.engine.store
        with store.tx() as db:
            db.execute("INSERT INTO policies VALUES (?,?,?,?)", (self.cid, "demo", 1, json.dumps({
                "read": "allow", "write": "allow", "command": "allow", "plugins": {"machine": "allow"},
            })))
            legacy = store.enqueue(db, Owner.issuer, self.cid, "demo", "write_file", [str(self.a)],
                                   "legacy", None, {}, {"decision": "allow_all"}, 1)
        store.decide(legacy, "allow_once", instance=Owner.issuer)
        store.register_catalog(Owner.issuer, self.projects.config)
        self.assertEqual((await self.call("approval_status", id=legacy))["status"], "stale")
        with store.tx() as db:
            self.assertEqual(store.policy(db, self.cid, "demo"),
                             (2, {"connectionId": self.cid, "read": "allow", "write": "ask"}))
        # A current-format row may keep an explicit write allow; only legacy shapes were downgraded.
        saved = store.save("demo", {"connectionId": self.cid, "read": "allow", "write": "allow"}, 2, Owner.issuer)
        self.assertEqual(saved["policy"]["write"], "allow")
        store.register_catalog(Owner.issuer, self.projects.config)
        with store.tx() as db:
            self.assertEqual(store.policy(db, self.cid, "demo")[1]["write"], "allow")
        for invalid in ("always", "Allow", ""):
            with self.assertRaises(Problem) as raised:
                store.save("demo", {"connectionId": self.cid, "read": "allow", "write": invalid}, 3, Owner.issuer)
            self.assertEqual(raised.exception.code, "invalid_policy")
        store.save("demo", {"connectionId": self.cid, "read": "allow", "write": "ask"}, 3, Owner.issuer)
        first = await self.call("write_file", path="a.txt", content="new", overwrite=True)
        with self.assertRaises(Problem):
            store.decide(first["id"], "cancel", instance=Owner.issuer, caller="other-connection")
        for invalid in ("allow_all", "allow_similar", "deny"):
            with self.assertRaises(Problem):
                store.decide(first["id"], invalid, instance=Owner.issuer)
        self.assertEqual(self.a.read_bytes(), b"old a\n")
        self.assertEqual((await self.approve(first["id"]))["status"], "succeeded")
        with self.assertRaises(Problem):
            store.decide(first["id"], "allow_once", instance=Owner.issuer)
        second = await self.call("write_file", path="a.txt", content="another", overwrite=True)
        store.decide(second["id"], "deny_once", instance=Owner.issuer)
        self.assertEqual(self.a.read_bytes(), b"new")

    async def test_expired_approval_and_changed_create_target_have_no_effect(self):
        self.policy()
        store = self.engine.store
        receipt = await self.call("write_file", path="a.txt", overwrite=True, content="replacement")
        store.decide(receipt["id"], "allow_once", instance=Owner.issuer)
        with store.tx() as db:
            db.execute("UPDATE approvals SET expires=0 WHERE id=?", (receipt["id"],))
            row = db.execute("SELECT * FROM approvals WHERE id=?", (receipt["id"],)).fetchone()
        await self.engine.run_approved(row)
        self.assertEqual((await self.call("approval_status", id=receipt["id"]))["status"], "expired")
        self.assertEqual(self.a.read_bytes(), b"old a\n")
        dest = self.checkout / "created.txt"
        queued = await self.call("write_file", path=dest.name, content="queued")
        dest.write_bytes(b"local copy")
        self.assertEqual((await self.approve(queued["id"]))["status"], "stale")
        self.assertEqual(dest.read_bytes(), b"local copy")
    async def test_single_patch_rechecks_content_at_publish(self):
        self.policy()
        call = await self.call("apply_patch", **self.edits[0])
        commit = project_edit.commit_temp_file

        def change_target(temp, target, *args, **kwargs):
            target.write_bytes(b"local edit during staging")
            return commit(temp, target, *args, **kwargs)

        with patch.object(project_edit, "commit_temp_file", side_effect=change_target):
            self.assertEqual((await self.approve(call["id"]))["status"], "failed")
        self.assertEqual(self.a.read_bytes(), b"local edit during staging")
        self.assertCountEqual(self.checkout.iterdir(), [self.a, self.b])

    async def test_write_rejects_entire_batch_for_outside_duplicate_or_total_size(self):
        self.policy()
        first = {"path": "first.txt", "content": "first"}
        cases = [
            [first, {"path": str(self.checkout.parent / "outside.txt"), "content": ""}],
            [first, {"path": str(self.checkout / "first.txt"), "content": ""}],
            [{"path": f"large-{i}.txt", "content": "中" * 30_000} for i in range(3)],
        ]
        for files in cases:
            with self.subTest(paths=[item["path"] for item in files]):
                with self.assertRaises((PermissionError, ValueError)):
                    await self.call("write_project_files", files=files)
                self.assertCountEqual(self.checkout.iterdir(), [self.a, self.b])

    async def test_patch_approval_scopes_all_targets_and_goes_stale_on_second_file_change(self):
        self.policy(write="ask")
        args = {"files": self.edits, "dry_run": False}
        scope = self.engine.resolver.resolve("patch_project_files", args)
        self.assertEqual(scope.permissions, ("read", "write"))
        self.assertEqual(scope.targets, [str(self.a), str(self.b)])
        signature, diff = preview("patch_project_files", args, scope)
        self.assertEqual([entry[0] for entry in signature], scope.targets)
        self.assertIn("a.txt", diff.splitlines()[0])
        self.assertIn("b.txt", diff)
        self.assertIn("+new a\n", diff)
        self.assertIn("+new b\n", diff)
        receipt = await self.call("patch_project_files", **args)
        approval, = self.engine.store.approvals()["items"]
        self.assertEqual(approval["diff"], diff)
        # Write has no expected_sha256 to mask a missing stamp for the second target.
        write = await self.call("write_project_files", files=[
            {"path": "a.txt", "content": "write a", "overwrite": True},
            {"path": "b.txt", "content": "write b", "overwrite": True},
        ])
        self.b.write_bytes(b"changed after approval was queued\n")
        self.assertEqual((await self.approve(receipt["id"]))["status"], "stale")
        self.assertEqual((await self.approve(write["id"]))["status"], "stale")
        self.assertEqual((self.a.read_bytes(), self.b.read_bytes()),
                         (b"old a\n", b"changed after approval was queued\n"))

    async def test_write_allow_applies_directly_and_logs_activity(self):
        self.policy(write="allow")
        created = await self.engine.call(self.cid, "write_file", {"path": "new.txt", "content": "hello"})
        self.assertIn("Wrote 5 bytes", created.content[0].text)
        self.assertEqual((self.checkout / "new.txt").read_bytes(), b"hello")
        batch = await self.call("write_project_files", files=[{"path": "c.txt", "content": "c"}])
        self.assertTrue(all(item["ok"] for item in batch["results"]))
        self.assertEqual((self.checkout / "c.txt").read_bytes(), b"c")
        patch = await self.call("apply_patch", **self.edits[0])
        self.assertTrue(patch["written"])
        self.assertEqual(self.a.read_bytes(), b"new a\n")
        edited = await self.call("patch_project_files", files=[edit("b.txt", "old b", "new b", expected=sha("old b\n"))])
        self.assertTrue(edited["written"])
        self.assertEqual(self.b.read_bytes(), b"new b\n")
        self.assertEqual(self.engine.store.approvals()["items"], [])
        logged = [item for item in self.engine.store.activity(None)["items"] if item["action"] == "write_file"]
        self.assertEqual((logged[0]["status"], logged[0]["projectId"]), ("succeeded", "demo"))
        self.assertIn("new.txt", logged[0]["summary"])
        for name in ("write_file", "write_project_files", "apply_patch", "patch_project_files"):
            annotations = self.engine.mcp._tool_manager.get_tool(name).annotations
            self.assertEqual((annotations.readOnlyHint, annotations.destructiveHint), (False, True))

    async def test_write_allow_keeps_boundaries_and_read_gate(self):
        self.policy(write="allow")
        with self.assertRaises(FileExistsError):
            await self.call("write_file", path="a.txt", content="no overwrite")
        with self.assertRaises(PermissionError):
            await self.call("write_file", path=str(self.checkout.parent / "outside.txt"), content="")
        with self.assertRaisesRegex(ValueError, "Stale sha256"):
            await self.call("apply_patch", **dict(self.edits[0], expected_sha256=sha("outdated")))
        with self.assertRaisesRegex(ValueError, "ambiguous|does not match|Overlapping"):
            await self.call("apply_patch", path="a.txt", expected_sha256=sha("old a\n"),
                            edits=[{"old_text": "old", "new_text": "x"}, {"old_text": "old", "new_text": "y"}])
        with self.assertRaises(ValueError):
            await self.call("write_file", path="big.txt", content="x" * 49_000)
        preview_only = await self.call("apply_patch", **dict(self.edits[0], dry_run=True))
        self.assertFalse(preview_only["written"])
        self.assertEqual(self.a.read_bytes(), b"old a\n")
        self.assertFalse((self.checkout / "big.txt").exists())
        self.assertEqual(self.engine.store.approvals()["items"], [])
        with patch.object(files, "commit_temp_file", side_effect=OSError("fixture failure")):
            with self.assertRaisesRegex(Exception, "fixture failure"):
                await self.call("write_file", path="fail.txt", content="x")
        failed = [item for item in self.engine.store.activity(None)["items"] if item["status"] == "failed"]
        self.assertEqual(failed[0]["action"], "write_file")
        self.assertIn("fixture failure", failed[0]["summary"])

        self.policy(read="ask", write="allow")
        pending = await self.call("apply_patch", **self.edits[0])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.a.read_bytes(), b"old a\n")
        direct = await self.engine.call(self.cid, "write_file", {"path": "direct.txt", "content": "ok"})
        self.assertIn("Wrote 2 bytes", direct.content[0].text)
        self.policy(read="deny", write="allow")
        with self.assertRaises(PermissionError):
            await self.call("apply_patch", **self.edits[0])
        self.policy(read="allow", write="deny")
        with self.assertRaises(PermissionError):
            await self.call("write_file", path="denied.txt", content="x")
        self.assertFalse((self.checkout / "denied.txt").exists())
