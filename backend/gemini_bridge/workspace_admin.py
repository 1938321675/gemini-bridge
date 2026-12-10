"""Private native-host channel for adding workspace directories while MCP is running."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets
import socket

LIMIT = 8192
NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
log = logging.getLogger(__name__)


class WorkspaceError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def workspace_root(value, guard, protected):
    if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value or len(value) > 4096:
        raise WorkspaceError("invalid_path", "请输入本机已有目录的绝对路径。")
    try:
        root = guard(value)
        suitable = root.is_dir() and root != Path(root.anchor) and not Path.home().is_relative_to(root)
        if suitable and not any(p.is_relative_to(root) for p in protected):
            return root
    except (OSError, ValueError, RuntimeError):
        pass
    raise WorkspaceError("invalid_path", "目录不存在、不可访问或属于受保护的位置。")


def revoke_workspace_access(store, db, project_id):
    rows = db.execute(
        "SELECT * FROM approvals WHERE project=? AND status IN ('pending','approved','running')", (project_id,)
    ).fetchall()
    for row in rows:
        store.finish(db, row, "stale", "工作区已从白名单移除。")
    # A reused project ID must not replay results approved for the previous directory.
    db.execute("UPDATE approvals SET result=NULL,args=NULL,snapshot=NULL,diff=NULL WHERE project=?", (project_id,))
    db.execute("DELETE FROM policies WHERE project=?", (project_id,))


def native_add(catalog, request):
    return native_workspace_request(catalog, {k: request[k] for k in ("path", "name", "makeDefault") if k in request})


def native_remove(catalog, request):
    return native_workspace_request(catalog, {"op": "projects.remove", "projectId": request["projectId"]})


def native_workspace_request(catalog, message):
    endpoint = catalog.get("workspaceEndpoint")
    if not endpoint:
        raise WorkspaceError("unavailable", "请更新并启动本机助手。")
    message["key"] = endpoint["key"]
    with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=8) as sock:
        sock.sendall(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        with sock.makefile("rb") as stream:
            try:
                reply = json.loads(stream.readline(LIMIT + 1))
            except (ValueError, UnicodeError):
                raise WorkspaceError("unavailable", "本机助手连接已变化，请刷新后重试。") from None
    if "error" in reply:
        raise WorkspaceError(**reply["error"])
    return reply["data"]


class WorkspaceAdmin:
    def __init__(self, projects, store, instance, registry, write_json):
        self.projects = projects
        self.store = store
        self.instance = instance
        self.registry = registry
        self.write_json = write_json
        self.key = secrets.token_hex(32)
        self.lock = asyncio.Lock()
        self.running = False

    def _update_catalog(self, db, **changes):
        row = db.execute("SELECT data FROM catalogs WHERE instance=?", (self.instance,)).fetchone()
        catalog = json.loads(row[0])
        catalog.update(changes)
        db.execute("UPDATE catalogs SET data=? WHERE instance=?", (json.dumps(catalog), self.instance))

    @asynccontextmanager
    async def listen(self):
        server = await asyncio.start_server(self._handle, "127.0.0.1", 0, limit=LIMIT + 256)
        async with server:
            endpoint = {"port": server.sockets[0].getsockname()[1], "key": self.key}
            with self.store.tx() as db:
                self._update_catalog(db, workspaceEndpoint=endpoint)
            self.running = True
            try:
                yield
            finally:
                self.running = False
                server.close()
                async with self.lock:
                    with self.store.tx() as db:
                        self._update_catalog(db, workspaceEndpoint=None)

    async def _handle(self, reader, writer):
        try:
            try:
                async with asyncio.timeout(5):
                    request = json.loads(await reader.readline())
                if not isinstance(request, dict) or not isinstance(request.get("key"), str):
                    return
                if not secrets.compare_digest(request.pop("key").encode(), self.key.encode()):
                    return
                action = request.pop("op", "projects.add")
                if action == "projects.remove":
                    fields, required_key = {"projectId"}, "projectId"
                elif action == "projects.add":
                    fields, required_key = {"path", "name", "makeDefault"}, "path"
                else:
                    raise WorkspaceError("invalid_request", "本机请求参数有误。")
                if required_key not in request or set(request) - fields:
                    raise WorkspaceError("invalid_request", "本机请求参数有误。")
                async with self.lock:
                    if not self.running:
                        raise WorkspaceError("unavailable", "本机助手正在关闭。")
                    if action == "projects.remove":
                        data = await asyncio.to_thread(self.remove, request["projectId"])
                    else:
                        data = await asyncio.to_thread(self.add, request["path"], request.get("name", ""),
                                                       request.get("makeDefault", False))
                result = {"data": data}
            except WorkspaceError as exc:
                result = {"error": {"code": exc.code, "message": str(exc)}}
            except (ValueError, TimeoutError, ConnectionError):
                return
            except Exception:
                log.exception("Workspace registration failed")
                result = {"error": {"code": "unavailable", "message": "保存工作区失败，请检查本机助手。"}}
            writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def _persist_projects(self, current, entries, default, *, on_tx=None):
        updated = dict(current, projects=entries, default=default)
        disk = json.loads(self.registry.read_text(encoding="utf-8"))
        if disk != current and disk != updated:
            raise WorkspaceError("project_conflict", "磁盘上的项目配置已另行修改，请先重载本机助手。")
        if disk != updated:
            self.write_json(self.registry, updated)
        with self.store.tx() as db:
            self._update_catalog(db, projects=entries, default=default)
            if on_tx:
                on_tx(db)
        self.projects.config = updated

    def add(self, path, name="", make_default=False):
        if type(make_default) is not bool:
            raise WorkspaceError("invalid_request", "默认目录选项必须是布尔值。")
        if not isinstance(name, str) or (name and not NAME.fullmatch(name)):
            raise WorkspaceError("invalid_name", "工作区简称限 1–64 个英文字母、数字、连字符或下划线。")
        root = workspace_root(path, self.projects.guard, self.projects.protected)
        current = self.projects.config
        entries = dict(current["projects"])
        existing = next((k for k,v in entries.items() if Path(v["root"]) == root), None)
        if existing:
            name = existing
        else:
            name = name or re.sub(r"[^a-zA-Z0-9_-]+", "-", root.name).strip("-")[:64]
            name = name or "project-" + hashlib.sha256(str(root).encode()).hexdigest()[:8]
            if len(entries) >= 64 or name in entries:
                raise WorkspaceError("project_conflict", "简称已占用或工作区列表已满。")
            for project_id in entries:
                try:
                    _, _, other = self.projects.select(project_id)
                except (ValueError, OSError):
                    continue  # Unavailable legacy registrations are not trusted roots.
                if root.is_relative_to(other) or other.is_relative_to(root):
                    raise WorkspaceError("project_conflict", "工作区与已有目录重叠。")
            entries[name] = {"root": str(root), "instructions": []}
        default = name if make_default or current["default"] is None else current["default"]

        def on_tx(db):
            if not existing:
                revoke_workspace_access(self.store, db, name)

        self._persist_projects(current, entries, default, on_tx=on_tx)
        return {"id": name, "path": str(root), "isDefault": name == default}

    def remove(self, project_id):
        """从已登记工作区列表中移除指定项目（不删除磁盘上的任何真实目录与文件）。"""
        if not isinstance(project_id, str) or not NAME.fullmatch(project_id):
            raise WorkspaceError("invalid_name", "工作区名称格式无效。")
        current = self.projects.config
        entries = dict(current["projects"])
        if project_id not in entries:
            raise WorkspaceError("not_found", f"工作区「{project_id}」不存在或已被移除。")
        del entries[project_id]
        default = next(iter(entries), None) if current.get("default") == project_id else current.get("default")

        def on_tx(db):
            revoke_workspace_access(self.store, db, project_id)

        self._persist_projects(current, entries, default, on_tx=on_tx)
        return {"removedId": project_id, "defaultProjectId": default, "projectsCount": len(entries)}
