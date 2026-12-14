"""Authenticated MCP over loopback. Browser approval decisions use the native host."""
import asyncio
import contextlib
import logging
import sys
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse

from .workspace_admin import WorkspaceAdmin
from .settings import write_json
from .files import add_file_tools
from .owner_auth import OwnerAuth, SCOPE
from .permission_engine import Permissions, ProtectedMCP
from .project_edit import add_edit_tools
from .project_registry import Projects
from .project_tree import add_search


def server_instructions() -> str:
    return (
        "Use file_access_scope to inspect registered local projects. Use list_directory, search_files, "
        "read_file, read_image, read_lines or read_project_files to inspect project data. "
        "Use write_file, write_project_files, apply_patch or patch_project_files for UTF-8 text edits. "
        "Every write is preflighted with the full diff; where the owner allowed writing for the project "
        "it applies directly, otherwise it waits for one-time local approval. "
        "Split changes if the diff is too large. Query pending requests with approval_status."
    )

class _StatelessGetRejectMiddleware:
    """按 MCP 2025-03-26 Streamable HTTP 规范：无状态服务无服务端推送 SSE，立即对 GET /mcp 回 405，彻底消灭 300s 幽灵挂起连接。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("method") == "GET":
            path = scope.get("path", "")
            if path == "/mcp":
                resp = PlainTextResponse(
                    "Method Not Allowed: stateless MCP endpoint does not offer a GET SSE stream.",
                    status_code=405,
                    headers={"Allow": "POST", "Cache-Control": "no-store"},
                )
                return await resp(scope, receive, send)
        return await self.app(scope, receive, send)


def build_app(state, port, origin, *, nonce, approval_wait=None):
    root = None if sys.platform == "win32" else Path("/")
    projects = Projects(state / "projects.json", root, state)
    auth = OwnerAuth(state / "owner.sqlite3", origin, "registered project permissions")
    mcp = ProtectedMCP(
        "Gemini Bridge",
        instructions=server_instructions(),
        stateless_http=True,
        json_response=True,
        auth_server_provider=auth,
        auth=AuthSettings(
            issuer_url=origin,
            resource_server_url=origin + "/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE],
                client_secret_expiry_seconds=365 * 86400,
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
            validate_token_resource=True,
        ),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[urlsplit(origin).netloc, f"127.0.0.1:{port}"],
            allowed_origins=[origin, "https://gemini.google.com"],
        ),
    )
    add_file_tools(mcp, projects)
    add_edit_tools(mcp, projects)
    add_search(mcp, projects)
    permissions = Permissions(mcp, projects, auth, state / "control.sqlite3", approval_wait=approval_wait)
    mcp.custom_route("/owner/{ticket}", methods=["GET"])(auth.owner_page)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def health(request):
        # The native host reads this nonce from state readable by the local owner only.
        if request.headers.get("x-gemini-bridge-check") != nonce:
            return PlainTextResponse("ready\n", headers={"Cache-Control": "no-store"})
        return PlainTextResponse("ready\n", headers={
            "Cache-Control": "no-store", "X-Gemini-Bridge-Enforcement": "v2",
            "X-Gemini-Bridge-Catalog": origin,
        })

    app = mcp.streamable_http_app()
    app.add_middleware(_StatelessGetRejectMiddleware)
    permissions.attach(app)
    original_lifespan = app.router.lifespan_context

    admin = WorkspaceAdmin(projects, permissions.store, origin, state / "projects.json", write_json)

    async def cleanup():
        while True:
            try:
                await asyncio.to_thread(auth.purge_expired)
            except OSError:
                logging.getLogger(__name__).exception("Periodic cleanup failed")
            await asyncio.sleep(300)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with original_lifespan(app) as value, admin.listen():
            cleanup_task = asyncio.create_task(cleanup())
            try:
                yield value
            finally:
                cleanup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cleanup_task

    app.router.lifespan_context = lifespan
    return app


def server(state, port, origin, *, nonce, approval_wait=None):
    app = build_app(state, port, origin, nonce=nonce, approval_wait=approval_wait)
    return uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, access_log=False,
        proxy_headers=False, timeout_graceful_shutdown=3,
    ))
