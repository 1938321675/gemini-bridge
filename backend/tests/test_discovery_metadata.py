import asyncio
import base64
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from gemini_bridge import native_host
from gemini_bridge.desktop_ui import DesktopBridgeApi
from gemini_bridge.service import build_app


class DiscoveryMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_oauth_streamable_http_and_local_approval(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parents[2]) as tmp:
            project, state = Path(tmp) / "demo", Path(tmp) / "state"
            project.mkdir()
            state.mkdir()
            file = project / "hello.txt"
            file.write_bytes(b"before\n")
            (state / "projects.json").write_text(json.dumps({
                "default": "demo", "projects": {
                    "demo": {"root": str(project)}, "missing": {"root": str(Path(tmp) / "gone")},
                    "legacy-wide": {"root": str(Path(project.anchor))},
                },
            }), encoding="utf-8")
            origin = "http://127.0.0.1:48765"
            (state / "runtime.json").write_text(json.dumps({"origin": origin}), encoding="utf-8")
            app = build_app(state, 48765, origin, nonce="fixture", approval_wait=0.5)

            def native(op, **params):
                return native_host.dispatch({"v": 1, "op": op, **params}, directory=state)

            transport = httpx.ASGITransport(app=app)
            async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url=origin) as http:
                req_headers = {"Accept": "application/json, text/event-stream"}

                async def rpc(method, params=None):
                    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
                    return await http.post("/mcp", json=body, headers=req_headers)

                unauthenticated = await rpc("tools/list")
                self.assertEqual(unauthenticated.status_code, 401)
                self.assertIn("resource_metadata", unauthenticated.headers["WWW-Authenticate"])
                resource = (await http.get("/.well-known/oauth-protected-resource/mcp")).raise_for_status().json()
                self.assertEqual(resource["resource"], origin + "/mcp")
                self.assertEqual((await http.post("/mcp/obsolete")).status_code, 404)
                self.assertEqual((await http.get("/mcp/obsolete")).status_code, 404)
                self.assertEqual((await http.put("/upload/obsolete")).status_code, 404)
                self.assertEqual((await http.get("/download/obsolete")).status_code, 404)
                self.assertEqual((await http.get("/mcp")).status_code, 405)

                redirect = "https://oauth-redirect.googleusercontent.com/r/bridge-fixture"
                client = (await http.post("/register", json={
                    "redirect_uris": [redirect], "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "scope": "mcp",
                })).raise_for_status().json()
                verifier = "v" * 48
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
                response = await http.get("/authorize", params={
                    "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
                    "code_challenge": challenge, "code_challenge_method": "S256", "scope": "mcp", "resource": origin + "/mcp",
                })
                self.assertIn(response.status_code, (302, 303), response.text)
                owner_url = response.headers["location"]
                self.assertTrue(DesktopBridgeApi(state).approve_link(owner_url)["ok"])
                callback = await http.get(owner_url, params={"continue": "1"})
                self.assertEqual(callback.status_code, 302, callback.text)
                code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
                grant = await http.post("/token", data={
                    "grant_type": "authorization_code", "client_id": client["client_id"], "redirect_uri": redirect,
                    "code_verifier": verifier, "code": code, "resource": origin + "/mcp",
                })
                req_headers["Authorization"] = "Bearer " + grant.raise_for_status().json()["access_token"]

                initialized = (await rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                        "clientInfo": {"name": "fixture", "version": "1"}})).json()["result"]
                self.assertIn("full diff", initialized["instructions"])
                req_headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
                tools = {t["name"]: t for t in (await rpc("tools/list")).json()["result"]["tools"]}
                writes = {"apply_patch", "patch_project_files", "write_file", "write_project_files"}
                reads = {"approval_status", "file_access_scope", "list_directory", "read_file", "read_image",
                         "read_lines", "read_project_files", "search_files"}
                self.assertEqual(set(tools), reads | writes | {"cancel_approval"})
                for name, tool in tools.items():
                    self.assertEqual(tool["annotations"]["readOnlyHint"], name in reads)
                    self.assertEqual(tool["annotations"]["destructiveHint"], name not in reads)
                    self.assertNotIn("session_id", tool["inputSchema"].get("properties", {}))

                args = {"name": "write_file", "arguments": {"path": file.name, "content": "after\n", "overwrite": True}}
                # Writes default to ask: even before a custom policy, the call queues for local approval.
                queued = (await rpc("tools/call", args)).json()["result"]["structuredContent"]
                self.assertEqual(queued["status"], "pending")
                self.assertEqual(file.read_bytes(), b"before\n")
                with patch.object(native_host, "health", return_value=(origin, {"origin": origin})):
                    dashboard = native("dashboard.get")["data"]
                    self.assertNotIn("plugins", dashboard)
                    self.assertTrue(all("tasks" not in item for item in dashboard["projects"]))
                    self.assertIn("missing", {item["id"] for item in dashboard["projects"]})
                    for project_id in ("missing", "legacy-wide"):
                        inaccessible = await rpc("tools/call", {
                            "name": "file_access_scope", "arguments": {"project": project_id},
                        })
                        self.assertTrue(inaccessible.json()["result"]["isError"])
                    cid = dashboard["connections"][0]["id"]
                    self.assertTrue(native("policy.save", projectId="demo", revision=0,
                                           policy={"connectionId": cid, "read": "allow", "write": "ask"})["ok"])
                    pending = (await rpc("tools/call", args)).json()["result"]["structuredContent"]
                    self.assertEqual(file.read_bytes(), b"before\n")
                    approval = native("approvals.list")["data"]["items"][0]
                    self.assertEqual(approval["id"], pending["id"])
                    self.assertIn("-before\n+after\n", approval["diff"])
                    self.assertEqual(native("session.ticket", cid=cid, path="fixture")["error"]["code"], "unsupported")
                    self.assertTrue(native("approvals.decide", id=pending["id"], decision="allow_once")["ok"])
                    status = await rpc("tools/call", {"name": "approval_status", "arguments": {"id": pending["id"]}})
                    self.assertEqual(status.json()["result"]["structuredContent"]["status"], "succeeded")
                    self.assertEqual(file.read_bytes(), b"after\n")

                    cancel_pending = (await rpc("tools/call", args)).json()["result"]["structuredContent"]
                    cancel = await rpc("tools/call", {"name": "cancel_approval", "arguments": {"id": cancel_pending["id"]}})
                    self.assertEqual(cancel.json()["result"]["structuredContent"], {
                        "id": cancel_pending["id"], "status": "cancelled",
                    })
                    self.assertFalse(native("approvals.decide", id=cancel_pending["id"], decision="allow_once")["ok"])
                    second = (await rpc("tools/call", args)).json()["result"]["structuredContent"]
                    self.assertTrue((await asyncio.to_thread(native, "projects.remove", projectId="demo"))["ok"])
                    stale = native("approvals.decide", id=second["id"], decision="allow_once")
                    self.assertFalse(stale["ok"])
                    self.assertEqual(file.read_bytes(), b"after\n")
