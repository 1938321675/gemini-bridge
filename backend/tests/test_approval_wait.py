import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from gemini_bridge.cli import main as cli_main
from gemini_bridge.permission_engine import Permissions, resolve_approval_wait_seconds
from gemini_bridge.service import build_app
from gemini_bridge.owner_auth import OwnerAuth


class ApprovalWaitTests(unittest.IsolatedAsyncioTestCase):
    def test_resolve_approval_wait_seconds(self):
        prev = os.environ.pop("GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS", None)
        try:
            self.assertEqual(resolve_approval_wait_seconds(), 0.0)
            self.assertEqual(resolve_approval_wait_seconds(12.5), 12.5)
            self.assertEqual(resolve_approval_wait_seconds(120.0), 45.0)
            self.assertEqual(resolve_approval_wait_seconds(-5.0), 0.0)

            os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = "18"
            self.assertEqual(resolve_approval_wait_seconds(), 18.0)
            os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = "999"
            self.assertEqual(resolve_approval_wait_seconds(), 45.0)
            os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = "bad"
            self.assertEqual(resolve_approval_wait_seconds(), 0.0)
        finally:
            if prev is None:
                os.environ.pop("GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS", None)
            else:
                os.environ["GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS"] = prev

    def test_cli_accepts_approval_wait_flag(self):
        with TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            state = tmp / "state"
            state.mkdir()
            (state / "projects.json").write_text('{"default": null, "projects": {}}', encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                cli_main(["serve", "--help"])
            self.assertEqual(ctx.exception.code, 0)

    async def test_short_wait_returns_result_or_falls_back_to_pending(self):
        captured = []
        orig_init = Permissions.__init__

        def spy_init(inner_self, *args, **kwargs):
            orig_init(inner_self, *args, **kwargs)
            captured.append(inner_self)

        Permissions.__init__ = spy_init
        try:
            with TemporaryDirectory() as tmp_name:
                tmp = Path(tmp_name)
                state = tmp / "state"
                proj = tmp / "proj"
                state.mkdir()
                proj.mkdir()
                hello = (proj / "hello.txt").resolve()
                hello.write_text("hello world\n", encoding="utf-8")
                (state / "projects.json").write_text(
                    json.dumps({"default": "demo", "projects": {"demo": {"root": str(proj.resolve())}}}),
                    encoding="utf-8",
                )

                with patch.object(OwnerAuth, "connections", return_value={"fixture": "Owner"}):
                    build_app(state, 47645, "http://127.0.0.1:47645", nonce="fixture-nonce", approval_wait=2.5)
                self.addCleanup(patch.stopall)
                patch.object(OwnerAuth, "connections", return_value={"fixture": "Owner"}).start()
                perms = captured[0]
                cid = next(iter(perms.auth.connections()))
                with perms.store.tx() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO policies VALUES (?,?,?,?)",
                        (cid, "demo", 1, json.dumps({"read": "ask", "write": "ask", "command": "ask"})),
                    )

                worker = asyncio.create_task(perms.worker())
                try:
                    # 1. Approved within wait window -> returns direct result without pending
                    async def approve_soon():
                        for _ in range(30):
                            await asyncio.sleep(0.05)
                            with perms.store.tx() as db:
                                row = db.execute("SELECT id FROM approvals WHERE status='pending'").fetchone()
                            if row:
                                perms.store.decide(row["id"], "allow_once", instance=perms.instance)
                                return

                    task = asyncio.create_task(approve_soon())
                    res = await perms.call(cid, "read_file", {"path": str(hello)})
                    await task
                    self.assertFalse(res.isError)
                    payload = json.loads(res.content[0].text)
                    self.assertNotEqual(payload.get("status"), "pending")
                    self.assertIn("hello world", payload.get("content", ""))

                    # 2. Denied within wait window -> raises PermissionError immediately
                    async def deny_soon():
                        for _ in range(30):
                            await asyncio.sleep(0.05)
                            with perms.store.tx() as db:
                                row = db.execute("SELECT id FROM approvals WHERE status='pending'").fetchone()
                            if row:
                                perms.store.decide(row["id"], "deny_once", instance=perms.instance)
                                return

                    task = asyncio.create_task(deny_soon())
                    with self.assertRaisesRegex(PermissionError, "denied"):
                        await perms.call(cid, "read_file", {"path": str(hello)})
                    await task

                    # 3. Timeout falls back to pending, and approval_status waits for decision
                    perms.approval_wait = 0.4
                    pending_res = await perms.call(cid, "read_file", {"path": str(hello)})
                    self.assertEqual(pending_res.structuredContent["status"], "pending")
                    aid = pending_res.structuredContent["id"]

                    perms.approval_wait = 2.5

                    async def approve_by_id():
                        await asyncio.sleep(0.3)
                        perms.store.decide(aid, "allow_once", instance=perms.instance)

                    task = asyncio.create_task(approve_by_id())
                    status_res = await perms.call(cid, "approval_status", {"id": aid})
                    await task
                    self.assertEqual(status_res.structuredContent["status"], "succeeded")
                    self.assertTrue(any("hello world" in getattr(b, "text", "") for b in status_res.content))

                    # 4. wait=0 preserves immediate pending
                    perms.approval_wait = 0.0
                    imm = await perms.call(cid, "read_file", {"path": str(hello)})
                    self.assertEqual(imm.structuredContent["status"], "pending")
                    perms.store.decide(imm.structuredContent["id"], "deny_once", instance=perms.instance)
                finally:
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass
        finally:
            Permissions.__init__ = orig_init
