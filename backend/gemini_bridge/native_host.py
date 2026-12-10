"""Owner-only Native Messaging v1 control plane."""

import http.client
import json
import sqlite3
import struct
import sys

from . import __version__
from .control_store import Problem, Store
from .settings import read_json, state_dir

from .workspace_admin import WorkspaceError, native_add, native_remove

MAX_REQUEST = 8192
MAX_REPLY = 1024 * 1024 - 1


def health(directory):
    runtime = read_json(directory / "runtime.json", {})
    if not runtime:
        return None, {}
    connection = http.client.HTTPConnection("127.0.0.1", runtime["port"], timeout=1.25)
    try:
        connection.request("GET", "/healthz", headers={"X-Gemini-Bridge-Check": runtime["nonce"]})
        reply = connection.getresponse()
        if (reply.status == 200 and reply.read(16) == b"ready\n"
            and reply.getheader("X-Gemini-Bridge-Enforcement") == "v2"
            and reply.getheader("X-Gemini-Bridge-Catalog") == runtime["origin"]):
            return runtime["origin"], {"port": runtime["port"], "version": __version__,
                                       "origin": runtime["origin"]}
    except (OSError, http.client.HTTPException):
        pass
    finally:
        connection.close()
    return None, {}


def dashboard(directory, store, instance, service):
    projects, registry = [], "ready"
    capabilities = {}
    try:
        data = (
            store.catalog(instance) if store else read_json(directory / "projects.json", {"projects": {}, "default": None})
        )
        capabilities = dict.fromkeys(("workspaceAdd", "workspaceRemove"), bool(data.get("workspaceEndpoint")))
        for name, p in list(data["projects"].items())[:64]:
            projects.append(
                {
                    "id": name,
                    "path": p["root"],
                    "isDefault": name == data.get("default"),
                }
            )
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        projects, registry = [], "unavailable"
    summary = store.dashboard(instance) if store else {
        "connections": [], "policies": [], "pendingCount": 0, "activeCalls": [], "lastToolCall": None,
    }
    return {
        "service": {"state": "ready" if instance else "offline", **service},
        "projects": projects,
        "registry": registry,
        "enforcement": "active" if store else "not_installed",
        "mode": "local",
        "capabilities": capabilities,
        **summary,
    }


def dispatch(request, directory=None):
    if not isinstance(request, dict) or type(request.get("v")) is not int or request["v"] != 1:
        return error("version", "Unsupported native protocol version.")
    fields = {
        "dashboard.get": set(),
        "projects.add": {"path"},
        "projects.remove": {"projectId"},
        "policy.save": {"projectId", "policy", "revision"},
        "approvals.list": set(),
        "approvals.decide": {"id", "decision"},
        "activity.list": {"cursor"},
    }
    op = request.get("op")
    if not isinstance(op, str) or op not in fields:
        return error("unsupported", "Unknown native operation.")
    if op == "projects.add":
        fields[op] |= set(request) & {"name", "makeDefault"}
    if op == "approvals.list" and "cursor" in request:
        fields[op] = {"cursor"}
    if request.keys() != fields[op] | {"v", "op"}:
        return error("invalid_request", "Unexpected or missing native message fields.")
    try:
        directory = directory if directory is not None else state_dir()
        instance, service = health(directory)
        path = directory / "control.sqlite3"
        store = Store(path) if instance and path.is_file() else None
        if op == "dashboard.get":
            data = dashboard(directory, store, instance, service)
        elif not store:
            return error("unavailable", "本机权限服务未就绪。")
        elif op == "projects.add":
            data = native_add(store.catalog(instance), request)
        elif op == "projects.remove":
            data = native_remove(store.catalog(instance), request)
        elif op == "policy.save":
            data = store.save(request["projectId"], request["policy"], request["revision"], instance)
        elif op == "approvals.list":
            data = store.approvals(request.get("cursor"))
        elif op == "approvals.decide":
            data = store.decide(request["id"], request["decision"], instance=instance)
        else:
            data = store.activity(request["cursor"])
        return {"v": 1, "ok": True, "data": data}
    except (Problem, WorkspaceError) as exc:
        return error(exc.code, str(exc))
    except (TypeError, ValueError, KeyError, RecursionError):
        return error("invalid_request", "Invalid control data.")
    except (OSError, sqlite3.Error):
        return error("unavailable", "无法访问本机权限数据。")


def error(code, message):
    return {"v": 1, "ok": False, "error": {"code": code, "message": message}}


def send(out, reply):
    payload = json.dumps(reply, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_REPLY:
        payload = json.dumps(error("too_large", "Dashboard payload exceeded its limit.")).encode()
    out.write(struct.pack("=I", len(payload)) + payload)
    out.flush()


def serve_frames(source, out):
    while header := source.read(4):
        if len(header) != 4:
            return
        length = struct.unpack("=I", header)[0]
        if not 0 < length <= MAX_REQUEST:
            send(out, error("bad_length", "Invalid native message size."))
            return
        message = source.read(length)
        if len(message) != length:
            return
        try:
            request = json.loads(message)
        except (ValueError, RecursionError):
            send(out, error("invalid_json", "Expected a JSON object."))
            continue
        send(out, dispatch(request))


def main():
    if sys.platform == "win32":
        import msvcrt
        import os
        for stream in (sys.stdin, sys.stdout):
            msvcrt.setmode(stream.fileno(), os.O_BINARY)
    serve_frames(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
