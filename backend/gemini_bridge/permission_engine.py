"""MCP authorization and single-use execution. Owner decisions are local Native Messaging only."""

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path

from mcp import types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP

from .control_store import Problem, Store
from .files import before_publish, path_bindings
from .permission_scope import Resolver, WRITES, preview, read_text, write_stamp

logger = logging.getLogger(__name__)
_ACTIVE_APPROVAL_STATES = ("pending", "approved", "running")
_MAX_APPROVAL_WAIT_SECONDS = 45.0


def resolve_approval_wait_seconds(explicit: float | None = None) -> float:
    """Return bounded seconds to wait for local owner approval before returning pending."""
    if explicit is not None:
        return max(0.0, min(float(explicit), _MAX_APPROVAL_WAIT_SECONDS))
    raw = os.environ.get("GEMINI_BRIDGE_APPROVAL_WAIT_SECONDS", "0").strip()
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return max(0.0, min(value, _MAX_APPROVAL_WAIT_SECONDS))


class ProtectedMCP(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        receipt = {
            "type": "object", "required": ["id", "status", "next"],
            "properties": {"id": {"type": "string"}, "status": {"const": "pending"}, "next": {"type": "string"}},
        }
        for tool in tools:
            if tool.outputSchema and tool.name not in ("approval_status", "cancel_approval"):
                original = dict(tool.outputSchema)
                definitions = original.pop("$defs", None)
                tool.outputSchema = {"type": "object", "anyOf": [original, receipt]}
                if definitions is not None:
                    tool.outputSchema["$defs"] = definitions
        return tools

    async def call_tool(self, name, arguments):
        token = get_access_token()
        if not token or not token.subject:
            raise PermissionError("An OAuth connection is required.")
        return await self.permissions.call(token.subject, name, arguments)


class Permissions:
    def __init__(self, mcp, projects, auth, path, *, approval_wait=None):
        self.mcp, self.projects, self.auth = mcp, projects, auth
        self.approval_wait = approval_wait
        self.instance = auth.issuer
        self.store = Store(path)
        self.resolver = Resolver(projects)
        mcp.permissions = self
        self.links = None
        self.sync_links()
        self.store.register_catalog(self.instance, projects.config)

        @mcp.tool(annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
        def approval_status(id: str) -> dict:
            """Query your one-time request by ID. A succeeded request includes its result."""
            raise RuntimeError("Requires an authenticated connection.")

        @mcp.tool(annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
        def cancel_approval(id: str) -> dict:
            """Cancel your own pending request before the owner decides it. Cannot authorize a write."""
            raise RuntimeError("Requires an authenticated connection.")

    def sync_links(self):
        links = self.auth.connections()
        if links != self.links:
            self.store.sync_links(self.instance, links)
            self.links = links

    def identity(self, cid):
        self.sync_links()
        if cid not in self.links:
            raise PermissionError("Connection expired or revoked. Reconnect Gemini Bridge.")

    async def call(self, cid, name, arguments):
        self.identity(cid)
        with self.projects.snapshot():
            return await self._snapshot_call(cid, name, dict(arguments or {}))

    async def _snapshot_call(self, cid, name, arguments):
        tool = self.mcp._tool_manager.get_tool(name)
        if not tool:
            raise ValueError("Unknown tool.")
        metadata = tool.fn_metadata
        args = metadata.arg_model.model_validate(metadata.pre_parse_json(arguments)).model_dump(mode="json", by_alias=True)
        wait_seconds = resolve_approval_wait_seconds(self.approval_wait)
        if name == "approval_status":
            await self._wait_for_approval(cid, args["id"], wait_seconds)
            return self.status(cid, args["id"])
        if name == "cancel_approval":
            row = self.store.decide(args["id"], "cancel", instance=self.instance, caller=cid)
            return {"id": row["id"], "status": row["status"]}
        scope = self.resolver.resolve(name, args)
        with self.store.tx() as db:
            revision, policy = self.store.policy(db, cid, scope.project)
            mode = scope.mode(policy)
            if mode == "deny":
                self.store.event(db, None, cid, scope.project, name, "denied", scope.summary())
        if mode == "deny":
            raise PermissionError("Connection lacks permission for this project action.")
        signature, diff = [], None
        if mode == "ask" or name in WRITES:
            if len(json.dumps(args)) > 4 * 1024 * 1024:
                raise ValueError("Operation is too large. Split the changes and submit again.")
            signature, diff = await asyncio.to_thread(preview, name, args, scope)
        if mode == "ask":
            with self.store.tx() as db:
                if self.store.policy(db, cid, scope.project)[0] != revision:
                    raise PermissionError("Policy changed. Submit a fresh request.")
                aid = self.store.enqueue(db, self.instance, cid, scope.project, name, scope.targets, scope.impact,
                                         diff, args, signature, revision)
            final_row = await self._wait_for_approval(cid, aid, wait_seconds)
            if final_row and final_row["status"] not in _ACTIVE_APPROVAL_STATES:
                with self.store.tx() as db:
                    unchanged = self.store.policy(db, cid, scope.project)[0] == final_row["revision"]
                if final_row["result"] and unchanged:
                    return types.CallToolResult.model_validate_json(final_row["result"])
                if final_row["status"] == "denied":
                    raise PermissionError("Owner denied this request.")
                raise PermissionError(f"Approval {final_row['status']}.")
            receipt = {"id": aid, "status": "pending", "next": "Call approval_status with this id."}
            return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(receipt))],
                                        structuredContent=receipt)
        try:
            result = await self.execute(cid, name, args, scope, revision, signature)
        except Exception as exc:
            with self.store.tx() as db:
                self.store.event(db, None, cid, scope.project, name, "failed", str(exc)[:800])
            raise
        with self.store.tx() as db:
            self.store.event(db, None, cid, scope.project, name, "succeeded", scope.summary())
        return result

    async def execute(self, cid, name, args, scope, revision, signature=(), approval_id=None):
        tool = self.mcp._tool_manager.get_tool(name)
        stamps = dict(signature)
        bindings = path_bindings.set({})
        call_id = None
        status = "failed"

        def check_permission(db):
            rev, policy = self.store.policy(db, cid, scope.project)
            if rev != revision or scope.mode(policy) != ("ask" if approval_id else "allow"):
                raise PermissionError("Project permissions changed or approval is required.")
            if approval_id and not db.execute(
                "SELECT 1 FROM approvals WHERE id=? AND status='running' AND expires>?", (approval_id, time.time())
            ).fetchone():
                raise PermissionError("Approval expired or was invalidated.")

        def validate_publish(path):
            if str(path) not in stamps or path.resolve() != path or self.resolver.resolve(name, args) != scope:
                raise PermissionError("File target changed during execution.")
            try:
                sha, _ = read_text(path)
            except FileNotFoundError:
                sha = None
            recorded = stamps[str(path)]
            recheck = write_stamp(path, sha)
            if recorded[1] is None and recheck[1] is not None:
                # The parent directory did not exist at review time; it was just
                # created for this write. Only the file identity may have changed.
                recheck = [recheck[0], None, None, recheck[3]]
            if recheck != recorded:
                raise PermissionError("File changed during execution.")
            if cid not in self.auth.connections():
                raise PermissionError("Connection revoked.")
            with self.store.tx() as db:
                check_permission(db)

        publish = before_publish.set(validate_publish)
        try:
            if self.resolver.resolve(name, args) != scope:
                raise PermissionError("Operation target changed.")
            with self.store.tx() as db:
                check_permission(db)
                summary = str(args.get("query") or scope.targets[0])[:96]
                call_id = self.store.start_tool_call(db, self.instance, scope.project, name, summary)
            raw = await tool.run(args)
            if name == "file_access_scope":
                with self.store.tx() as db:
                    raw["registered_projects"] = [p for p in self.projects.config["projects"]
                                                  if self.store.policy(db, cid, p)[1]["read"] != "deny"]
            converted = tool.fn_metadata.convert_result(raw)
            if isinstance(converted, types.CallToolResult):
                result = converted
            else:
                blocks, data = converted if isinstance(converted, tuple) else (converted, None)
                result = types.CallToolResult(content=blocks, structuredContent=data)
            status = "failed" if result.isError else "succeeded"
            return result
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        finally:
            before_publish.reset(publish)
            path_bindings.reset(bindings)
            if call_id is not None:
                self.store.finish_tool_call(self.instance, call_id, status)

    async def _wait_for_approval(self, cid, aid, wait_seconds):
        """Poll SQLite briefly so quick local approvals finish within the same MCP round-trip."""
        if wait_seconds <= 0:
            return None
        deadline = time.monotonic() + wait_seconds
        row = None
        while True:
            with self.store.tx() as db:
                self.store.expire(db)
                row = db.execute("SELECT * FROM approvals WHERE id=? AND cid=?", (aid, cid)).fetchone()
                if not row or row["status"] not in _ACTIVE_APPROVAL_STATES:
                    return row
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return row
            await asyncio.sleep(min(0.08, remaining))

    def status(self, cid, aid):
        with self.store.tx() as db:
            self.store.expire(db)
            row = db.execute("SELECT * FROM approvals WHERE id=? AND cid=?", (aid, cid)).fetchone()
            if not row:
                raise Problem("not_found", "Unknown approval.")
            reply = {"id": aid, "status": "running" if row["status"] == "approved" else row["status"]}
            if row["result"] and self.store.policy(db, cid, row["project"])[0] == row["revision"]:
                original = types.CallToolResult.model_validate_json(row["result"])
                reply["result"] = original.structuredContent
                receipt = types.TextContent(type="text", text=json.dumps(reply, ensure_ascii=False))
                return types.CallToolResult(
                    content=[receipt, *original.content], structuredContent=reply
                )
            return reply

    async def run_approved(self, row):
        aid, cid, name = row["id"], row["cid"], row["action"]
        with self.projects.snapshot():
            try:
                self.identity(cid)
                args = json.loads(row["args"])
                scope = self.resolver.resolve(name, args)
                signature, diff = await asyncio.to_thread(preview, name, args, scope)
                with self.store.tx() as db:
                    self.store.expire(db)
                    latest = db.execute("SELECT * FROM approvals WHERE id=?", (aid,)).fetchone()
                    if latest["status"] != "approved":
                        return
                    rev, policy = self.store.policy(db, cid, scope.project)
                    if (scope.project != row["project"] or scope.mode(policy) != "ask"
                            or rev != row["revision"] or scope.targets != json.loads(row["targets"])
                            or signature != json.loads(row["snapshot"]) or diff != row["diff"]):
                        self.store.finish(db, row, "stale", "Target or policy changed. Submit a fresh request.")
                        return
                    db.execute("UPDATE approvals SET status='running' WHERE id=?", (aid,))
                self.identity(cid)
                result = await self.execute(cid, name, args, scope, rev, signature, aid)
            except Exception as exc:
                with self.store.tx() as db:
                    state = db.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0]
                    if state in ("running", "approved"):
                        self.store.finish(db, row, "failed" if state == "running" else "stale", str(exc)[:800])
                return
        with self.store.tx() as db:
            if db.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0] == "running":
                status = "failed" if result.isError else "succeeded"
                self.store.finish(db, row, status, scope.summary(), result.model_dump_json())

    async def worker(self):
        with self.store.tx() as db:
            for r in db.execute(
                "SELECT * FROM approvals WHERE instance=? AND status='running'", (self.instance,)
            ).fetchall():
                self.store.finish(db, r, "failed", "服务在执行中断开，结果未知。")
        next_cleanup = next_sync = 0
        in_flight: dict[str, asyncio.Task] = {}
        max_concurrent_approvals = 4
        while True:
            try:
                for done_aid in [k for k, t in in_flight.items() if t.done()]:
                    task = in_flight.pop(done_aid)
                    if not task.cancelled() and (exc := task.exception()):
                        logger.exception("Approved task %s failed", done_aid, exc_info=exc)
                if time.time() >= next_sync:
                    self.sync_links()
                    next_sync = time.time() + 5
                with self.store.tx() as db:
                    self.store.expire(db)
                    if time.time() >= next_cleanup:
                        cutoff = time.time() - 86400 * 7
                        db.execute(
                            "DELETE FROM approvals WHERE created<? AND status NOT IN ('approved','pending','running')",
                            (cutoff,),
                        )
                        db.execute("DELETE FROM activity WHERE created<?", (cutoff,))
                        next_cleanup = time.time() + 3600
                    slots = max(0, max_concurrent_approvals - len(in_flight))
                    rows = (
                        db.execute(
                            "SELECT * FROM approvals WHERE instance=? AND status='approved' ORDER BY created LIMIT ?",
                            (self.instance, slots + len(in_flight)),
                        ).fetchall()
                        if slots > 0
                        else []
                    )
                dispatched = False
                for row in rows:
                    aid = row["id"]
                    if aid in in_flight:
                        continue
                    if len(in_flight) >= max_concurrent_approvals:
                        break
                    in_flight[aid] = asyncio.create_task(self.run_approved(row))
                    dispatched = True
                if dispatched:
                    await asyncio.sleep(0.02)
                    continue
            except Exception:
                logger.exception("Local approval worker failed")
            await asyncio.sleep(0.06)

    def attach(self, app):
        original = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(app):
            async with original(app) as state:
                worker = asyncio.create_task(self.worker())
                try:
                    yield state
                finally:
                    worker.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker

        app.router.lifespan_context = lifespan
