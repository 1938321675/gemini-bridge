"""独立桌面审批伴侣（Windows WebView2 + 系统托盘），用于配合官方 Gemini 桌面客户端。

安全模型：
- 仅使用 127.0.0.1 随机端口提供只读前端静态资源（HTML/JS/CSS/SVG/PNG）；
- 所有权限变更、审批决议、目录添加与配对确认均通过同进程 pywebview js_api
  直接调用本地 native_host.dispatch / SQLite，绝不暴露任何 HTTP 控制接口。
"""

from __future__ import annotations

import functools
import http.server
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import native_host
from .owner_auth import OwnerAuth, TICKET
from .settings import read_json, state_dir, state_lock, write_json

logger = logging.getLogger(__name__)

ALLOWED_STATIC_EXTS = {".html", ".js", ".css", ".svg", ".png", ".ico"}
OWNER_URL_TICKET_RE = re.compile(r"/owner/([A-Za-z0-9_-]{32}|[0-9a-f]{48})(?:[/?#]|$)")
APPROVE_CMD_TICKET_RE = re.compile(r"\bapprove\s+(?:--\s+)?([A-Za-z0-9_-]{32}|[0-9a-f]{48})\b")


def extract_approval_code(raw: str) -> str | None:
    """从纯配对码、approve 命令或浏览器 /owner/<ticket> 链接中提取合法配对码。"""
    text = (raw or "").strip()
    if not text:
        return None
    if TICKET.fullmatch(text):
        return text
    match = OWNER_URL_TICKET_RE.search(text)
    if match and TICKET.fullmatch(match.group(1)):
        return match.group(1)
    match = APPROVE_CMD_TICKET_RE.search(text)
    if match and TICKET.fullmatch(match.group(1)):
        return match.group(1)
    for token in re.split(r"[\s\"']+", text):
        if TICKET.fullmatch(token):
            return token
    return None


def resolve_ui_dir() -> Path:
    """定位前端控制台静态资源目录（支持源码目录与打包目录）。"""
    env_dir = os.environ.get("GEMINI_BRIDGE_UI_DIR")
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    pkg_dir = Path(__file__).resolve().parent
    # 仓库结构：<repo>/backend/gemini_bridge/desktop_ui.py -> <repo>/extension/src
    if len(pkg_dir.parents) >= 2:
        candidates.append(pkg_dir.parents[1] / "extension" / "src")
    candidates.append(pkg_dir / "ui_assets")
    for candidate in candidates:
        if (candidate / "index.html").is_file() and (candidate / "panel.js").is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        "未找到 Gemini Bridge 前端静态资源（index.html / panel.js），"
        "请确认仓库 extension/src 完整或设置 GEMINI_BRIDGE_UI_DIR。"
    )


def count_pending_links(directory: Path) -> int:
    """统计当前尚未过期的待确认 OAuth 配对请求数量（只读，不读取明文码）。"""
    db_path = directory / "owner.sqlite3"
    if not db_path.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT data FROM records WHERE kind='pending' AND expiry>?",
                (int(time.time()),),
            ).fetchall()
        finally:
            conn.close()
        count = 0
        for (raw,) in rows:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and len(parsed) >= 3 and parsed[2] is False:
                    count += 1
            except (ValueError, TypeError):
                continue
        return count
    except sqlite3.Error:
        return 0


class _ReadOnlyStaticHandler(http.server.SimpleHTTPRequestHandler):
    """仅提供 UI 目录白名单静态文件的最小回环 HTTP 处理器，校验 Host、禁用缓存与目录浏览。"""

    def log_message(self, format, *args):  # noqa: A002
        return

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def list_directory(self, path):
        self.send_error(403, "Directory listing is disabled")
        return None

    def send_head(self):
        expected_host = f"127.0.0.1:{self.server.server_address[1]}"
        if (self.headers.get("Host") or "").strip() != expected_host:
            self.send_error(403, "Invalid Host header")
            return None
        parsed = urlsplit(self.path)
        rel = parsed.path.lstrip("/") or "index.html"
        target = Path(self.translate_path(rel)).resolve()
        root = Path(self.directory).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            self.send_error(404, "Not found")
            return None
        if target.suffix.lower() not in ALLOWED_STATIC_EXTS:
            self.send_error(403, "Forbidden file type")
            return None
        return super().send_head()


class LocalStaticAssetServer:
    """仅绑定 127.0.0.1 随机空闲端口的只读静态资源服务（用于 WebView2 加载 ES Module）。"""

    def __init__(self, ui_dir: Path):
        self.ui_dir = ui_dir.resolve()
        handler = functools.partial(_ReadOnlyStaticHandler, directory=str(self.ui_dir))
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def index_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/index.html?desktop=1"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


DEFAULT_DESKTOP_PREFS = {
    "mode": "tunnel",
    "authMode": "oauth",
    "origin": "",
    "tunnelToken": "",
    "port": None,
}


def sanitize_desktop_prefs(raw: dict | None) -> dict:
    """校验并规范化桌面伴侣服务启动配置。"""
    src = raw if isinstance(raw, dict) else {}
    mode = src.get("mode") if src.get("mode") in ("tunnel", "serve") else "serve"
    origin = str(src.get("origin") or "").strip()
    tunnel_token = str(src.get("tunnelToken") or "").strip()
    port_raw = src.get("port")
    port = None
    if port_raw not in (None, ""):
        try:
            val = int(port_raw)
            if 1024 <= val <= 65535:
                port = val
        except (TypeError, ValueError):
            port = None
    return {
        "mode": mode,
        "authMode": "oauth",
        "origin": origin,
        "tunnelToken": tunnel_token,
        "port": port,
    }


def load_desktop_prefs(directory: Path) -> dict:
    raw = read_json(directory / "desktop_prefs.json", {})
    return sanitize_desktop_prefs(raw)


def save_desktop_prefs(directory: Path, prefs: dict) -> dict:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cleaned = sanitize_desktop_prefs(prefs)
    write_json(directory / "desktop_prefs.json", cleaned)
    return cleaned


LOG_LIMIT = 256 * 1024


def log_startup_failure(directory: Path, exc: BaseException) -> None:
    """Append why a service start failed to desktop.log.

    The companion runs windowless (pythonw) and its worker failures would
    otherwise be invisible: the panel shows a one-line error and nothing at all
    survives for later diagnosis. Keeping the traceback on disk is what makes a
    Quick Tunnel 429, a busy port, or a missing cloudflared explainable after
    the fact.
    """
    try:
        import traceback

        path = directory / "desktop.log"
        if path.is_file() and path.stat().st_size > LOG_LIMIT:
            path.replace(directory / "desktop.log.1")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] service start failed: {exc!r}\n")
            fh.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
            fh.write("\n")
    except Exception:
        pass


class ServiceController:
    """托管后台 MCP 服务（serve/tunnel）的启停控制器。"""

    def __init__(self, directory: Path, initial_config: dict | None = None, *, runner=None):
        self.directory = directory
        self._runner = runner
        self._lock = threading.RLock()
        base = load_desktop_prefs(directory)
        base = sanitize_desktop_prefs({**base, **(initial_config or {})})
        self._prefs = base
        self._lifecycle = "stopped"
        self._origin = ""
        self._active_mode = base["mode"]
        self._error = ""
        self._stop_event: threading.Event | None = None
        self._service = None
        self._worker: threading.Thread | None = None
        self._run_seq = 0
        self._tunnel_proc = None
        self._tunnel_origin = ""
        self._tunnel_key = None

    def status(self) -> dict:
        with self._lock:
            origin = self._origin
            lifecycle = self._lifecycle
            if not origin and lifecycle == "running":
                rt = read_json(self.directory / "runtime.json", {})
                origin = rt.get("origin") or ""
            return {
                "lifecycle": lifecycle,
                "mode": self._active_mode,
                "authMode": "oauth",
                "origin": origin,
                "mcpPath": "/mcp" if origin else "",
                "mcpEndpoint": f"{origin}/mcp" if origin else "",
                "error": self._error,
                "prefs": dict(self._prefs),
            }

    def start(self, config: dict | None = None) -> dict:
        with self._lock:
            if config is not None:
                self._prefs = save_desktop_prefs(self.directory, {**self._prefs, **config})
            else:
                self._prefs = save_desktop_prefs(self.directory, self._prefs)
            if self._worker is not None and self._worker.is_alive():
                return {"ok": False, "error": "服务正在运行或启动中，请先停止或点击重启。", **self.status()}
            prefs = dict(self._prefs)
            self._run_seq += 1
            seq = self._run_seq
            stop_event = threading.Event()
            self._stop_event = stop_event
            self._service = None
            self._lifecycle = "starting"
            self._active_mode = prefs["mode"]
            self._origin = ""
            self._error = ""

            args = SimpleNamespace(
                command=prefs["mode"],
                mode=prefs["mode"],
                origin=prefs["origin"] or None,
                tunnel_token=prefs["tunnelToken"] or None,
                port=prefs["port"],
            )

            def on_ready(origin, service, mcp_path="/mcp", auth_mode="oauth"):
                with self._lock:
                    if self._run_seq != seq or stop_event.is_set():
                        return
                    self._service = service
                    self._origin = origin
                    self._lifecycle = "running"
                    self._error = ""

            def worker():
                run_fn = self._runner
                use_managed_tunnel = run_fn is None and prefs["mode"] == "tunnel"
                if run_fn is None:
                    from .cli import run as run_fn
                try:
                    external_tunnel = None
                    if use_managed_tunnel:
                        from .cli import (
                            start_named_tunnel_process,
                            start_quick_tunnel_process,
                            stop_tunnel_process,
                        )
                        from .settings import port_number

                        resolved_port = port_number(prefs["port"])
                        token_val = prefs["tunnelToken"] or os.environ.get("GEMINI_BRIDGE_TUNNEL_TOKEN") or ""
                        origin_val = prefs["origin"] or os.environ.get("GEMINI_BRIDGE_ORIGIN") or ""
                        tkey = (resolved_port, token_val, origin_val if token_val else "")
                        with self._lock:
                            reusable = (
                                self._tunnel_proc is not None
                                and self._tunnel_proc.poll() is None
                                and self._tunnel_key == tkey
                                and self._tunnel_origin
                            )
                            if reusable:
                                external_tunnel = (self._tunnel_origin, self._tunnel_proc)
                            else:
                                old_proc = self._tunnel_proc
                                self._tunnel_proc = None
                                self._tunnel_origin = ""
                                self._tunnel_key = None
                                stop_tunnel_process(old_proc)
                        if external_tunnel is None:
                            if token_val:
                                t_origin, t_proc = start_named_tunnel_process(token_val, origin_val, resolved_port)
                            else:
                                t_origin, t_proc = start_quick_tunnel_process(resolved_port, stop_event=stop_event)
                            with self._lock:
                                if not stop_event.is_set():
                                    self._tunnel_proc = t_proc
                                    self._tunnel_origin = t_origin
                                    self._tunnel_key = tkey
                                    external_tunnel = (t_origin, t_proc)
                            if external_tunnel is None:
                                stop_tunnel_process(t_proc)
                                raise InterruptedError("Tunnel startup cancelled.")
                    if external_tunnel is not None:
                        run_fn(
                            self.directory,
                            args,
                            mode=prefs["mode"],
                            on_ready=on_ready,
                            stop_event=stop_event,
                            external_tunnel=external_tunnel,
                        )
                    else:
                        run_fn(
                            self.directory,
                            args,
                            mode=prefs["mode"],
                            on_ready=on_ready,
                            stop_event=stop_event,
                        )
                except BaseException as exc:
                    if not isinstance(exc, KeyboardInterrupt):
                        log_startup_failure(self.directory, exc)
                    with self._lock:
                        if self._run_seq == seq and not stop_event.is_set() and not isinstance(exc, KeyboardInterrupt):
                            self._error = str(exc)
                            self._lifecycle = "error"
                            self._origin = ""
                            self._service = None
                            return
                with self._lock:
                    if self._run_seq == seq:
                        if self._lifecycle != "error":
                            self._lifecycle = "stopped"
                        self._origin = ""
                        self._service = None

            t = threading.Thread(target=worker, daemon=True)
            self._worker = t
            t.start()
            return {"ok": True, **self.status()}

    def _stop_worker(self, *, keep_tunnel: bool = False) -> dict:
        with self._lock:
            worker = self._worker
            stop_event = self._stop_event
            svc = self._service
            if worker is not None and worker.is_alive():
                self._lifecycle = "stopping"
                if stop_event is not None:
                    stop_event.set()
                if svc is not None:
                    svc.should_exit = True
        if worker is not None and worker.is_alive():
            worker.join(timeout=8)
        with self._lock:
            if not keep_tunnel and self._tunnel_proc is not None:
                from .cli import stop_tunnel_process

                stop_tunnel_process(self._tunnel_proc)
                self._tunnel_proc = None
                self._tunnel_origin = ""
                self._tunnel_key = None
            if worker is None or not worker.is_alive():
                self._lifecycle = "stopped"
                self._origin = ""
                self._service = None
                if not keep_tunnel:
                    self._error = ""
            return {"ok": True, **self.status()}

    def stop(self) -> dict:
        return self._stop_worker(keep_tunnel=False)

    def restart(self, config: dict | None = None) -> dict:
        with self._lock:
            next_prefs = sanitize_desktop_prefs({**self._prefs, **(config or {})})
            keep = next_prefs["mode"] == "tunnel" and self._tunnel_proc is not None and self._tunnel_proc.poll() is None
        self._stop_worker(keep_tunnel=keep)
        return self.start(config)

class DesktopBridgeApi:
    """暴露给 pywebview 前端的同进程安全桥接对象。"""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        managed_state: dict | None = None,
        controller: ServiceController | None = None,
    ):
        self._directory = directory
        self._managed_state = managed_state if managed_state is not None else {}
        self._controller = controller
        self._window = None
        self._user_pinned = False

    def attach_window(self, window) -> None:
        self._window = window

    @property
    def directory(self) -> Path:
        return self._directory if self._directory is not None else state_dir()

    @property
    def user_pinned(self) -> bool:
        return self._user_pinned

    def dispatch(self, request: dict) -> dict:
        """与浏览器 Native Messaging 完全一致的控制面分发（显式传递状态目录，无全局 env 竞态）。"""
        return native_host.dispatch(request, directory=self._directory)

    def get_desktop_info(self) -> dict:
        directory = self.directory
        runtime = read_json(directory / "runtime.json", {})
        if self._controller is not None:
            st = self._controller.status()
            origin = st["origin"] or runtime.get("origin") or ""
            return {
                "origin": origin,
                "mcpPath": "/mcp" if origin else "",
                "mcpEndpoint": f"{origin}/mcp" if origin else "",
                "authMode": "oauth",
                "mode": st["mode"],
                "lifecycle": st["lifecycle"],
                "prefs": st["prefs"],
                "canControlService": True,
                "pendingLinks": count_pending_links(directory),
                "alwaysOnTop": self._user_pinned,
                "startupError": st["error"],
                "managedService": True,
            }
        origin = runtime.get("origin") or self._managed_state.get("origin") or ""
        prefs = load_desktop_prefs(directory)
        return {
            "origin": origin,
            "mcpPath": "/mcp" if origin else "",
            "mcpEndpoint": f"{origin}/mcp" if origin else "",
            "authMode": "oauth",
            "mode": prefs["mode"],
            "lifecycle": "running" if origin else "stopped",
            "prefs": prefs,
            "canControlService": False,
            "pendingLinks": count_pending_links(directory),
            "alwaysOnTop": self._user_pinned,
            "startupError": self._managed_state.get("error") or "",
            "managedService": bool(self._managed_state.get("managed", False)),
        }

    def start_service(self, config: dict | None = None) -> dict:
        if self._controller is None:
            return {"ok": False, "error": "当前以独立界面模式运行，请使用 gemini-bridge app 启停服务。"}
        return self._controller.start(config)

    def stop_service(self) -> dict:
        if self._controller is None:
            return {"ok": False, "error": "当前以独立界面模式运行，请使用 gemini-bridge app 启停服务。"}
        return self._controller.stop()

    def restart_service(self, config: dict | None = None) -> dict:
        if self._controller is None:
            return {"ok": False, "error": "当前以独立界面模式运行，请使用 gemini-bridge app 启停服务。"}
        return self._controller.restart(config)

    def approve_link(self, raw_code: str) -> dict:
        code = extract_approval_code(raw_code)
        if not code:
            return {"ok": False, "error": "未识别到有效的配对码，请完整复制确认页中的配对码或链接。"}
        directory = self.directory
        runtime = read_json(directory / "runtime.json", {})
        if not runtime or not runtime.get("origin"):
            return {"ok": False, "error": "本机 MCP 服务尚未就绪，请等待隧道启动后再配对。"}
        auth = OwnerAuth(directory / "owner.sqlite3", runtime["origin"], "registered project permissions")
        if not auth.approve(code):
            return {"ok": False, "error": "配对码无效、已使用或已过期，请在 Gemini 客户端重新发起连接。"}
        return {"ok": True, "message": "已批准配对！请回到浏览器确认页点击「继续」完成连接。"}

    def add_folder_path(self, folder_path: str) -> dict:
        """将指定目录加入工作区白名单（服务在线时热添加，离线时直接写入配置）。"""
        cleaned = (folder_path or "").strip()
        if not cleaned:
            return {"ok": False, "error": "未选择有效目录。"}
        # 优先尝试通过运行中的控制面热添加（无需重启服务）
        reply = self.dispatch({"v": 1, "op": "projects.add", "path": cleaned})
        if reply.get("ok"):
            data = reply.get("data") or {}
            return {
                "ok": True,
                "projectId": data.get("projectId") or data.get("id") or Path(cleaned).name,
                "path": cleaned,
            }
        # 服务离线时回退到直接修改 projects.json
        if reply.get("error", {}).get("code") == "unavailable":
            from .cli import edit_projects

            directory = self.directory
            args = SimpleNamespace(
                command="add",
                path=Path(cleaned),
                name=None,
                default=False,
                replace=False,
            )
            try:
                with state_lock(directory):
                    project_id = edit_projects(directory, args)
                return {"ok": True, "projectId": project_id, "path": cleaned}
            except (ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": reply.get("error", {}).get("message") or "添加目录失败。"}

    def remove_project(self, project_id: str) -> dict:
        """从工作区白名单移除指定项目（不删除磁盘文件；离线时直接更新 projects.json）。"""
        cleaned = (project_id or "").strip()
        if not cleaned:
            return {"ok": False, "error": "未指定要移除的工作区。"}
        reply = self.dispatch({"v": 1, "op": "projects.remove", "projectId": cleaned})
        if reply.get("ok"):
            return {"ok": True, **(reply.get("data") or {})}
        if reply.get("error", {}).get("code") == "unavailable":
            from .cli import config as read_projects_config, edit_projects

            directory = self.directory
            args = SimpleNamespace(command="remove", name=cleaned)
            try:
                with state_lock(directory):
                    edit_projects(directory, args)
                    latest = read_projects_config(directory)
                return {
                    "ok": True,
                    "removedId": cleaned,
                    "defaultProjectId": latest.get("default"),
                    "projectsCount": len(latest.get("projects") or {}),
                }
            except (ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": reply.get("error", {}).get("message") or "移除工作区失败。"}

    def pick_folder_and_add(self) -> dict:
        if self._window is None:
            return {"ok": False, "error": "窗口尚未初始化。"}
        import webview  # type: ignore

        dialog_type = getattr(webview, "FileDialog", None)
        mode = dialog_type.FOLDER if dialog_type is not None else webview.FOLDER_DIALOG
        selected = self._window.create_file_dialog(mode)
        if not selected:
            return {"ok": False, "cancelled": True}
        folder = selected[0] if isinstance(selected, (list, tuple)) else str(selected)
        return self.add_folder_path(folder)

    def set_always_on_top(self, enabled: bool) -> dict:
        target = bool(enabled)
        if self._window is not None:
            if not set_window_on_top(self._window, target):
                return {
                    "ok": False,
                    "alwaysOnTop": self._user_pinned,
                    "error": "切换窗口置顶失败",
                }
        self._user_pinned = target
        return {"ok": True, "alwaysOnTop": self._user_pinned}

class SingleInstanceGuard:
    """防止桌面伴侣重复启动多份互相抢锁（Windows 用命名互斥锁，POSIX 用 fcntl.flock），重复启动时自动唤起已有窗口。"""

    def __init__(self, directory: Path):
        self.directory = directory
        self.wakeup_file = directory / "desktop_wakeup"
        self.lock_file = directory / "desktop.lock"
        self._handle = None
        self._lock_fh = None
        self.acquired = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            import fcntl

            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fh = self.lock_file.open("a", encoding="utf-8")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                self.acquired = False
                return False
            except OSError:
                fh.close()
                raise
            self._lock_fh = fh
            self.acquired = True
            return True
        import ctypes
        import hashlib

        tag = hashlib.sha256(str(self.directory.resolve()).lower().encode("utf-8")).hexdigest()[:16]
        mutex_name = f"Local\\GeminiBridgeDesktopApp_{tag}"
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        last_err = kernel32.GetLastError()
        ERROR_ALREADY_EXISTS = 183
        if handle and last_err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            self.acquired = False
            return False
        self._handle = handle
        self.acquired = True
        return True

    def signal_existing(self) -> None:
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.wakeup_file.write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass

    def release(self) -> None:
        if self._lock_fh is not None:
            try:
                import fcntl

                fcntl.flock(self._lock_fh, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._lock_fh.close()
            except Exception:
                pass
            self._lock_fh = None
        if self._handle and sys.platform == "win32":
            import ctypes

            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        self.acquired = False


class ApprovalWatcher:
    """后台监测本地待审批队列与单实例唤醒信号，有新审批时自动唤起并临时置顶桌面伴侣窗口。"""

    def __init__(self, directory: Path, on_new_pending, on_all_cleared, *, on_wakeup=None, interval: float = 0.8):
        self.directory = directory
        self.on_new_pending = on_new_pending
        self.on_all_cleared = on_all_cleared
        self.on_wakeup = on_wakeup
        self.interval = interval
        self._stop = threading.Event()
        self._seen_pending: set[str] = set()
        self._had_pending = False
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self) -> set[str]:
        db_path = self.directory / "control.sqlite3"
        if not db_path.is_file():
            current: set[str] = set()
        else:
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
                try:
                    rows = conn.execute(
                        "SELECT id FROM approvals WHERE status='pending' AND expires>?",
                        (time.time(),),
                    ).fetchall()
                finally:
                    conn.close()
                current = {row[0] for row in rows if row and row[0]}
            except (OSError, sqlite3.Error, KeyError, TypeError):
                return set(self._seen_pending)
        new_ids = current - self._seen_pending
        if new_ids:
            self._seen_pending |= new_ids
            self._had_pending = True
            self.on_new_pending(sorted(new_ids))
        elif self._had_pending and not current:
            self._had_pending = False
            self._seen_pending.clear()
            self.on_all_cleared()
        else:
            self._seen_pending &= current
        return current

    def _check_wakeup(self) -> None:
        if self.on_wakeup is None:
            return
        wake = self.directory / "desktop_wakeup"
        if wake.is_file():
            try:
                wake.unlink(missing_ok=True)
            except OSError:
                pass
            self.on_wakeup()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self._check_wakeup()
                self.poll_once()
            except Exception:
                continue


def set_window_on_top(window, enabled: bool) -> bool:
    """线程安全地切换窗口置顶状态，避免 pywebview WinForms 跨线程写 Form.TopMost 导致界面卡死。"""
    target = bool(enabled)
    if window is None:
        return False
    if sys.platform == "win32":
        uid = getattr(window, "uid", None)
        if uid is not None:
            # Windows 下对真实 pywebview 窗口仅走 WinForms UI 线程派发 + Win32 SetWindowPos；
            # 异常或未找到窗体时记录日志并直接返回 False，绝不回退写 window.on_top 避免跨线程死锁。
            try:
                import ctypes
                from webview.platforms import winforms  # type: ignore

                form = winforms.BrowserView.instances.get(uid)
                if form is None or getattr(form, "IsDisposed", False):
                    logger.warning(
                        "Cannot toggle always-on-top: WinForms window instance unavailable (uid=%s)",
                        uid,
                    )
                    return False

                HWND_TOPMOST = -1
                HWND_NOTOPMOST = -2
                SWP_NOSIZE = 0x0001
                SWP_NOMOVE = 0x0002
                SWP_NOACTIVATE = 0x0010
                user32 = ctypes.windll.user32

                def _apply() -> None:
                    if getattr(form, "IsDisposed", False):
                        return
                    hwnd = int(form.Handle.ToInt64())
                    insert_after = HWND_TOPMOST if target else HWND_NOTOPMOST
                    user32.SetWindowPos(
                        ctypes.c_void_p(hwnd),
                        ctypes.c_void_p(insert_after),
                        0,
                        0,
                        0,
                        0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                    )

                if form.InvokeRequired:
                    from System import Action  # type: ignore

                    form.BeginInvoke(Action(_apply))
                else:
                    _apply()
                # 仅同步 pywebview 内部标志，避免再次触发非线程安全的 winforms.set_on_top
                try:
                    setattr(window, "_Window__on_top", target)
                except Exception:
                    pass
                return True
            except Exception:
                logger.warning(
                    "Failed to toggle always-on-top on Windows via Win32 SetWindowPos (uid=%s)",
                    uid,
                    exc_info=True,
                )
                return False
    try:
        window.on_top = target
        return True
    except Exception:
        logger.warning("Failed to toggle window.on_top", exc_info=True)
        return False


def _set_windows_app_user_model_id(app_id: str = "GeminiBridge.DesktopCompanion") -> None:
    """为 Windows 进程设置独立 AppUserModelID，确保任务栏显示专属应用图标而非 Python 默认图标。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _resolve_window_icon(ui_dir: Path, directory: Path) -> str | None:
    """定位桌面窗口与任务栏使用的 .ico 应用图标（必要时自动从高清 PNG 生成缓存）。"""
    icons_dir = ui_dir / "icons"
    ico_path = icons_dir / "icon.ico"
    if ico_path.is_file():
        return str(ico_path.resolve())
    for png_name in ("icon-256.png", "icon-128.png", "icon-48.png", "icon-32.png"):
        png_path = icons_dir / png_name
        if png_path.is_file():
            try:
                from PIL import Image  # type: ignore

                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                cached_ico = directory / "app_icon.ico"
                with Image.open(png_path) as img:
                    rgba = img.convert("RGBA")
                    rgba.save(
                        cached_ico,
                        format="ICO",
                        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
                    )
                return str(cached_ico.resolve())
            except Exception:
                return None
    return None


def _load_tray_image(ui_dir: Path):
    from PIL import Image, ImageDraw  # type: ignore

    for name in ("icon-128.png", "icon-48.png", "icon-256.png", "icon-32.png", "icon.ico"):
        icon_path = ui_dir / "icons" / name
        if icon_path.is_file():
            return Image.open(icon_path)
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=(51, 103, 232, 255))
    draw.ellipse((20, 20, 44, 44), fill=(255, 255, 255, 255))
    return img


def run_desktop_companion(
    directory: Path,
    *,
    managed_state: dict | None = None,
    controller: ServiceController | None = None,
    use_tray: bool = True,
    start_hidden: bool = False,
    on_shutdown=None,
) -> None:
    """启动独立桌面审批伴侣窗口（以及可选的系统托盘图标）。"""
    try:
        import webview  # type: ignore
    except ImportError as exc:
        raise ValueError(
            "桌面伴侣依赖尚未安装，请先运行：pip install -e './backend[desktop]'（或使用 scripts/install.ps1 -Desktop）。"
        ) from exc

    _set_windows_app_user_model_id()

    ui_dir = resolve_ui_dir()
    window_icon = _resolve_window_icon(ui_dir, directory)
    assets = LocalStaticAssetServer(ui_dir)
    assets.start()

    api = DesktopBridgeApi(directory, managed_state=managed_state, controller=controller)
    exiting = threading.Event()
    tray_holder: dict = {"icon": None}

    window = webview.create_window(
        title="Gemini Bridge · 本机审批伴侣",
        url=assets.index_url,
        js_api=api,
        width=440,
        height=760,
        min_size=(360, 520),
        resizable=True,
        hidden=start_hidden and use_tray,
    )
    api.attach_window(window)

    def show_window(*, focus_approvals: bool = False, force_top: bool = False):
        try:
            window.show()
            window.restore()
            if force_top or api.user_pinned:
                set_window_on_top(window, True)
            if focus_approvals:
                window.evaluate_js(
                    "window.__geminiBridgeDesktopFocusApprovals && window.__geminiBridgeDesktopFocusApprovals()"
                )
        except Exception:
            pass

    def clear_temp_top():
        if not api.user_pinned:
            try:
                set_window_on_top(window, False)
            except Exception:
                pass

    def shutdown_all():
        if exiting.is_set():
            return
        exiting.set()
        watcher.stop()
        if tray_holder["icon"] is not None:
            try:
                tray_holder["icon"].stop()
            except Exception:
                pass
        if on_shutdown is not None:
            try:
                on_shutdown()
            except Exception:
                pass
        try:
            window.destroy()
        except Exception:
            pass

    def on_closing():
        if use_tray and not exiting.is_set() and tray_holder["icon"] is not None:
            try:
                window.hide()
            except Exception:
                pass
            return False
        exiting.set()
        return True

    window.events.closing += on_closing

    watcher = ApprovalWatcher(
        directory,
        on_new_pending=lambda _ids: show_window(focus_approvals=True, force_top=True),
        on_all_cleared=clear_temp_top,
        on_wakeup=lambda: show_window(focus_approvals=False, force_top=False),
    )

    def start_tray():
        if not use_tray:
            return
        try:
            import pystray  # type: ignore
        except ImportError:
            return

        def toggle_pin_action(_icon, _item):
            res = api.set_always_on_top(not api.user_pinned)
            try:
                pinned_js = "true" if res.get("alwaysOnTop") else "false"
                window.evaluate_js(
                    f"window.__geminiBridgeDesktopSyncPin && window.__geminiBridgeDesktopSyncPin({pinned_js})"
                )
            except Exception:
                pass

        def toggle_service_action(_icon, _item):
            if controller is None:
                return
            st = controller.status()
            if st["lifecycle"] in ("running", "starting"):
                controller.stop()
            else:
                controller.start()

        items = [
            pystray.MenuItem("打开控制台", lambda _i, _m: show_window(), default=True),
        ]
        if controller is not None:
            items.append(
                pystray.MenuItem(
                    lambda _item: "停止本机服务"
                    if controller.status()["lifecycle"] in ("running", "starting")
                    else "启动本机服务",
                    toggle_service_action,
                )
            )
        items.extend([
            pystray.MenuItem(
                "窗口始终置顶",
                toggle_pin_action,
                checked=lambda _item: api.user_pinned,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 Gemini Bridge", lambda _i, _m: shutdown_all()),
        ])
        menu = pystray.Menu(*items)
        icon = pystray.Icon("gemini-bridge", _load_tray_image(ui_dir), "Gemini Bridge", menu)
        tray_holder["icon"] = icon
        threading.Thread(target=icon.run, daemon=True).start()

    def on_loaded():
        watcher.start()
        start_tray()

    try:
        webview.start(
            on_loaded,
            gui="edgechromium" if sys.platform == "win32" else None,
            icon=window_icon,
        )
    finally:
        exiting.set()
        watcher.stop()
        if tray_holder["icon"] is not None:
            try:
                tray_holder["icon"].stop()
            except Exception:
                pass
        assets.stop()
        if on_shutdown is not None:
            try:
                on_shutdown()
            except Exception:
                pass
