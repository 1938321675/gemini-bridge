"""独立桌面审批伴侣与固定域名隧道单元测试。"""

from __future__ import annotations

import asyncio
import http.client
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

import os
from unittest.mock import MagicMock

from gemini_bridge.cli import named_tunnel, start_named_tunnel_process
from gemini_bridge.control_store import Store
import threading

from gemini_bridge.desktop_ui import (
    ApprovalWatcher,
    DesktopBridgeApi,
    LocalStaticAssetServer,
    ServiceController,
    SingleInstanceGuard,
    _resolve_window_icon,
    count_pending_links,
    extract_approval_code,
    load_desktop_prefs,
    resolve_ui_dir,
    sanitize_desktop_prefs,
    save_desktop_prefs,
    set_window_on_top,
)
from gemini_bridge.owner_auth import OwnerAuth, SCOPE
from gemini_bridge.project_registry import Projects
from gemini_bridge.settings import read_json, write_json
from gemini_bridge.workspace_admin import WorkspaceAdmin


class DesktopUiTests(unittest.TestCase):
    def test_extract_approval_code_variants(self):
        hex_code = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
        self.assertEqual(extract_approval_code(hex_code), hex_code)
        self.assertEqual(
            extract_approval_code(f"https://demo-123.trycloudflare.com/owner/{hex_code}"),
            hex_code,
        )
        self.assertEqual(
            extract_approval_code(f"gemini-bridge approve {hex_code}"),
            hex_code,
        )
        legacy_code = "-AbCdEfGhIjKlMnOpQrStUvWxYz01234"
        self.assertEqual(extract_approval_code(f"gemini-bridge approve -- {legacy_code}"), legacy_code)
        self.assertIsNone(extract_approval_code("not-a-valid-code"))
        self.assertIsNone(extract_approval_code(""))

    def test_resolve_ui_dir(self):
        ui_dir = resolve_ui_dir()
        self.assertTrue((ui_dir / "index.html").is_file())
        self.assertTrue((ui_dir / "panel.js").is_file())

    def test_static_server_security_boundaries(self):
        ui_dir = resolve_ui_dir()
        srv = LocalStaticAssetServer(ui_dir)
        srv.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=2)
            conn.request("GET", "/index.html?desktop=1")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertIn(b"desktop-bar", body)

            # 非法 Host 头必须被 403 拒绝（防止 DNS Rebinding）
            conn.request("GET", "/index.html?desktop=1", headers={"Host": "evil.example.com"})
            resp_host = conn.getresponse()
            resp_host.read()
            self.assertEqual(resp_host.status, 403)

            # 禁止访问目录列表或越权路径
            conn.request("GET", "/icons/")
            resp2 = conn.getresponse()
            resp2.read()
            self.assertIn(resp2.status, (403, 404))

            conn.request("GET", "/../build.mjs")
            resp3 = conn.getresponse()
            resp3.read()
            self.assertIn(resp3.status, (403, 404))
            conn.close()
        finally:
            srv.stop()

    def test_desktop_api_approve_link_and_add_folder(self):
        # 在工作区根目录下创建非受保护测试目录（避免 Windows AppData\Local\Temp 触发安全边界拦截）
        base = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=base) as proj_parent:
            state = Path(tmp) / "state"
            state.mkdir()
            project_dir = Path(proj_parent) / "demo project"
            project_dir.mkdir()
            origin = "https://demo.example.com"
            write_json(state / "runtime.json", {"port": 47645, "origin": origin, "nonce": "n1"})
            write_json(state / "projects.json", {"default": None, "projects": {}})

            auth = OwnerAuth(state / "owner.sqlite3", origin, "registered project permissions")
            client = OAuthClientInformationFull(
                client_id="client-1",
                redirect_uris=["https://oauth-redirect.googleusercontent.com/r/demo"],
            )
            params = AuthorizationParams(
                state="st1",
                scopes=[SCOPE],
                code_challenge="challenge",
                redirect_uri="https://oauth-redirect.googleusercontent.com/r/demo",
                redirect_uri_provided_explicitly=True,
                resource=origin + "/mcp",
            )
            owner_url = asyncio.run(auth.authorize(client, params))
            self.assertEqual(count_pending_links(state), 1)

            api = DesktopBridgeApi(state)
            info = api.get_desktop_info()
            self.assertEqual(info["mcpEndpoint"], f"{origin}/mcp")
            self.assertEqual(info["pendingLinks"], 1)

            # 支持直接粘贴完整确认页链接完成批准
            res = api.approve_link(owner_url)
            self.assertTrue(res["ok"], res)
            self.assertEqual(count_pending_links(state), 0)

            # 离线状态添加项目目录
            add_res = api.add_folder_path(str(project_dir))
            self.assertTrue(add_res["ok"], add_res)
            saved = json.loads((state / "projects.json").read_text(encoding="utf-8"))
            self.assertEqual(add_res["projectId"], "demo-project")
            self.assertEqual(saved["projects"][add_res["projectId"]]["root"], str(project_dir))

    def test_offline_remove_then_readd_does_not_restore_grants(self):
        base = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=base) as folders:
            state = Path(tmp)
            write_json(state / "projects.json", {"default": None, "projects": {}})
            api = DesktopBridgeApi(state)
            project = Path(folders) / "demo"
            other = Path(folders) / "other"
            for folder in (project, other):
                folder.mkdir()
                self.assertTrue(api.add_folder_path(str(folder))["ok"])
            store = Store(state / "control.sqlite3")
            cid = "conn_test"
            origin = "https://bridge.example.com"
            store.sync_links(origin, {cid: "Test"})
            registry = read_json(state / "projects.json", {})
            store.register_catalog(origin, registry)
            projects = registry["projects"]
            policy = dict(connectionId=cid, read="allow", write="ask")
            for project_id in projects:
                store.save(project_id, policy, 0, origin)
            with store.tx() as db:
                def enqueue(instance, project_id):
                    return store.enqueue(db, instance, cid, project_id, "write_file", ["file"], "test",
                                         None, {"path": "file"}, {"action": "write_file"}, 1)
                pending = enqueue(origin, "demo")
                approved = enqueue("https://previous.example.com", "demo")
                unaffected = enqueue(origin, "other")
            store.decide(approved, "allow_once", instance="https://previous.example.com")

            self.assertTrue(api.remove_project("demo")["ok"])
            with store.tx() as db:
                self.assertEqual(store.policy(db, cid, "demo"), (0, dict(connectionId=cid, read="deny", write="ask")))
            # Older versions could have left a policy row for this now-unregistered ID.
            store.save("demo", policy, 0, origin)
            self.assertEqual(api.add_folder_path(str(project))["projectId"], "demo")
            with store.tx() as db:
                self.assertEqual(store.policy(db, cid, "demo"), (0, dict(connectionId=cid, read="deny", write="ask")))
                self.assertEqual(store.policy(db, cid, "other"), (1, policy))
                self.assertEqual(dict(db.execute("SELECT id,status FROM approvals")),
                                 {pending: "stale", approved: "stale", unaffected: "pending"})

    def test_approval_watcher_triggers_once_and_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            store = Store(state / "control.sqlite3")
            seen_events = []
            cleared = []
            watcher = ApprovalWatcher(
                state,
                on_new_pending=lambda ids: seen_events.append(ids),
                on_all_cleared=lambda: cleared.append(True),
            )
            self.assertEqual(watcher.poll_once(), set())
            self.assertEqual(seen_events, [])

            store.sync_links("https://demo.example.com", {"link-1": "Gemini · demo"})
            # 插入一条待审批记录
            with store.tx() as db:
                aid = store.enqueue(
                    db,
                    "https://demo.example.com",
                    "link-1",
                    "demo",
                    "write",
                    ["hello.txt"],
                    "create file",
                    "+hi",
                    {"path": "hello.txt"},
                    {"digest": "abc"},
                    1,
                )
            self.assertEqual(watcher.poll_once(), {aid})
            self.assertEqual(seen_events, [[aid]])
            # 同一待审批不重复弹窗
            self.assertEqual(watcher.poll_once(), {aid})
            self.assertEqual(len(seen_events), 1)

            # 拒绝后清空，触发解除临时置顶
            store.decide(aid, "deny_once", instance="https://demo.example.com")
            self.assertEqual(watcher.poll_once(), set())
            self.assertEqual(cleared, [True])

    def test_named_tunnel_requires_https_origin(self):
        with self.assertRaises(ValueError):
            with named_tunnel("fake-token", "http://127.0.0.1:47645", 47645):
                pass
        with patch("gemini_bridge.cli._find_cloudflared", return_value=None):
            with self.assertRaises(ValueError):
                with named_tunnel("fake-token", "https://mcp.example.com", 47645):
                    pass

    def test_service_controller_lifecycle_and_oauth_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            started_calls = []

            def fake_run(directory, args, *, mode=None, on_ready=None, stop_event=None):
                started_calls.append(mode)
                class DummySvc:
                    should_exit = False
                svc = DummySvc()
                if on_ready:
                    on_ready("https://ctrl.example.com", svc)
                while not stop_event.is_set() and not svc.should_exit:
                    stop_event.wait(0.05)

            ctrl = ServiceController(state, runner=fake_run)
            res = ctrl.start({"mode": "tunnel", "authMode": "secret-url"})
            self.assertTrue(res["ok"])
            # 等待 fake_run 回调 on_ready
            for _ in range(40):
                if ctrl.status()["lifecycle"] == "running":
                    break
                threading.Event().wait(0.05)
            st1 = ctrl.status()
            self.assertEqual(st1["lifecycle"], "running")
            self.assertEqual(st1["authMode"], "oauth")
            self.assertEqual(st1["mcpEndpoint"], "https://ctrl.example.com/mcp")
            self.assertEqual(load_desktop_prefs(state)["authMode"], "oauth")

            self.assertTrue(ctrl.restart({"mode": "serve"})["ok"])
            for _ in range(40):
                if ctrl.status()["lifecycle"] == "running":
                    break
                threading.Event().wait(0.05)
            self.assertEqual(ctrl.status()["mcpEndpoint"], st1["mcpEndpoint"])

            # 停止服务
            stopped = ctrl.stop()
            self.assertTrue(stopped["ok"])
            self.assertEqual(ctrl.status()["lifecycle"], "stopped")
            self.assertEqual(started_calls, ["tunnel", "serve"])

    def test_single_instance_guard_prevents_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            g1 = SingleInstanceGuard(sd)
            g2 = SingleInstanceGuard(sd)
            self.assertTrue(g1.acquire())
            try:
                self.assertFalse(g2.acquire())
                g2.signal_existing()
                self.assertTrue((sd / "desktop_wakeup").is_file())
            finally:
                g1.release()
            # 释放后新实例可正常获取锁
            g3 = SingleInstanceGuard(sd)
            self.assertTrue(g3.acquire())
            g3.release()

    def test_stop_cancels_quick_tunnel_before_it_reports_an_address(self):
        reading_output = threading.Event()
        tunnel_exited = threading.Event()

        def read_output(_size):
            reading_output.set()
            tunnel_exited.wait()
            return b""

        proc = MagicMock()
        proc.stdout.read1.side_effect = read_output
        proc.poll.return_value = None
        proc.terminate.side_effect = tunnel_exited.set

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"GEMINI_BRIDGE_TUNNEL_TOKEN": ""}),
            patch("gemini_bridge.cli._find_cloudflared", return_value="cloudflared"),
            patch("gemini_bridge.cli.subprocess.Popen", return_value=proc),
        ):
            controller = ServiceController(Path(tmp))
            try:
                self.assertTrue(controller.start({"mode": "tunnel", "port": 47645})["ok"])
                self.assertTrue(reading_output.wait(2))
                stopped = controller.stop()
                self.assertEqual(stopped["lifecycle"], "stopped")
                proc.terminate.assert_called_once()
            finally:
                tunnel_exited.set()
                controller.stop()

    def test_named_tunnel_passes_token_via_env_not_argv(self):
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout.read1.return_value = b""
        secret_tok = "cf-secret-token-value-xyz"
        with patch("gemini_bridge.cli._find_cloudflared", return_value="/usr/bin/cloudflared"),              patch("subprocess.Popen", return_value=fake_proc) as popen_mock:
            origin, proc = start_named_tunnel_process(secret_tok, "https://mcp.example.com", 47645)
            self.assertEqual(origin, "https://mcp.example.com")
            self.assertIs(proc, fake_proc)
            argv = popen_mock.call_args.args[0]
            env = popen_mock.call_args.kwargs["env"]
            self.assertNotIn("--token", argv)
            self.assertNotIn(secret_tok, argv)
            self.assertEqual(env.get("TUNNEL_TOKEN"), secret_tok)

    def test_prefs_port_range_auto_mkdir_and_no_env_mutation(self):
        self.assertIsNone(sanitize_desktop_prefs({"port": 80})["port"])
        self.assertIsNone(sanitize_desktop_prefs({"port": 1023})["port"])
        self.assertEqual(sanitize_desktop_prefs({"port": 1024})["port"], 1024)
        self.assertEqual(sanitize_desktop_prefs({"port": 65535})["port"], 65535)
        self.assertIsNone(sanitize_desktop_prefs({"port": 70000})["port"])

        with tempfile.TemporaryDirectory() as tmp:
            fresh_dir = Path(tmp) / "uninitialized" / "state"
            self.assertFalse(fresh_dir.exists())
            save_desktop_prefs(fresh_dir, {"mode": "serve", "authMode": "secret-url", "port": 48000})
            self.assertTrue((fresh_dir / "desktop_prefs.json").is_file())

            # dispatch 显式传入目录，不应篡改进程级 GEMINI_BRIDGE_STATE_DIR
            sentinel = os.environ.get("GEMINI_BRIDGE_STATE_DIR")
            api = DesktopBridgeApi(fresh_dir)
            reply = api.dispatch({"v": 1, "op": "dashboard.get"})
            self.assertTrue(reply["ok"])
            self.assertEqual(os.environ.get("GEMINI_BRIDGE_STATE_DIR"), sentinel)

    def test_window_icon_and_safe_on_top(self):
        ui_dir = resolve_ui_dir()
        with tempfile.TemporaryDirectory() as tmp:
            icon_path = _resolve_window_icon(ui_dir, Path(tmp))
            self.assertIsNotNone(icon_path)
            self.assertTrue(Path(icon_path).is_file())
            self.assertEqual(Path(icon_path).suffix.lower(), ".ico")

            # 静态服务允许读取 icon.ico
            srv = LocalStaticAssetServer(ui_dir)
            srv.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=2)
                conn.request("GET", "/icons/icon.ico")
                resp = conn.getresponse()
                data = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertGreater(len(data), 100)
                conn.close()
            finally:
                srv.stop()

            # 无 uid 的轻量 Mock 窗口安全走 on_top 属性
            class DummyWindow:
                on_top = False

            dummy = DummyWindow()
            self.assertTrue(set_window_on_top(dummy, True))
            self.assertTrue(dummy.on_top)
            self.assertTrue(set_window_on_top(dummy, False))
            self.assertFalse(dummy.on_top)

            # Windows 下带 uid 的 pywebview 窗口异常/未命中实例时，绝不回退写 window.on_top
            class GuardedWin32Window:
                uid = "missing-winforms-uid"

                @property
                def on_top(self):
                    return False

                @on_top.setter
                def on_top(self, _value):
                    raise AssertionError("win32 真实窗口异常路径绝不能回退写 window.on_top")

            guarded = GuardedWin32Window()
            with patch("gemini_bridge.desktop_ui.sys.platform", "win32"):
                with self.assertLogs("gemini_bridge.desktop_ui", level="WARNING"):
                    self.assertFalse(set_window_on_top(guarded, True))

            api = DesktopBridgeApi(Path(tmp))
            api.attach_window(guarded)
            with patch("gemini_bridge.desktop_ui.sys.platform", "win32"):
                with self.assertLogs("gemini_bridge.desktop_ui", level="WARNING"):
                    res = api.set_always_on_top(True)
            self.assertFalse(res["ok"])
            self.assertFalse(res["alwaysOnTop"])
            self.assertFalse(api.user_pinned)

        # CSS 必须包含全局 [hidden] { display: none !important; } 防止 flex 覆盖隐藏配对码表单
        css = (ui_dir / "style.css").read_text(encoding="utf-8")
        self.assertIn("[hidden]", css)
        self.assertIn("display: none !important;", css)

    def test_projects_remove_preserves_disk_dir_and_cleans_control_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            ws1 = Path(tmp) / "ws-one"
            ws2 = Path(tmp) / "ws-two"
            ws1.mkdir()
            ws2.mkdir()
            sentinel1 = ws1 / "keep-me.txt"
            sentinel1.write_text("still-on-disk", encoding="utf-8")

            registry_path = state / "projects.json"
            write_json(registry_path, {
                "default": "ws-one",
                "projects": {
                    "ws-one": {"root": str(ws1), "instructions": [], "tasks": {}},
                    "ws-two": {"root": str(ws2), "instructions": [], "tasks": {}},
                },
            })

            # 1) 离线桌面伴侣 API：移除默认工作区 ws-one 后应自动顺延 ws-two，且磁盘目录完好无损
            api = DesktopBridgeApi(state)
            off_reply = api.remove_project("ws-one")
            self.assertTrue(off_reply["ok"], off_reply)
            self.assertEqual(off_reply["removedId"], "ws-one")
            self.assertEqual(off_reply["defaultProjectId"], "ws-two")
            self.assertTrue(sentinel1.is_file())
            self.assertEqual(sentinel1.read_text(encoding="utf-8"), "still-on-disk")
            disk_after_off = read_json(registry_path, {})
            self.assertEqual(disk_after_off["default"], "ws-two")
            self.assertNotIn("ws-one", disk_after_off["projects"])

            # 2) 在线热管理 WorkspaceAdmin：移除 ws-two 时同步清理权限表、把 pending 审批置 stale、刷新目录列表且保留磁盘目录
            sentinel2 = ws2 / "keep-two.txt"
            sentinel2.write_text("safe", encoding="utf-8")
            origin = "https://bridge.example.com"
            store = Store(state / "control.sqlite3")
            projects_map = {"ws-two": {"root": str(ws2), "tasks": {}}}
            store.register_catalog(origin, {"default": "ws-two", "projects": projects_map})
            store.sync_links(origin, {"conn_test": "Test"})
            store.save("ws-two", {"connectionId": "conn_test", "read": "allow", "write": "ask"}, 0, origin)
            with store.tx() as db:
                aid = store.enqueue(
                    db,
                    origin,
                    "conn_test",
                    "ws-two",
                    "write_file",
                    ["keep-two.txt"],
                    "test",
                    None,
                    {"path": "keep-two.txt"},
                    {"action": "write_file"},
                    1,
                )
            catalog = Projects(registry_path, state.parent, state)
            admin = WorkspaceAdmin(catalog, store, origin, registry_path, write_json)
            live_result = admin.remove("ws-two")
            self.assertEqual(live_result, {"removedId": "ws-two", "defaultProjectId": None, "projectsCount": 0})
            self.assertEqual(catalog.config["projects"], {})
            self.assertEqual(store.catalog(origin)["projects"], {})
            with store.tx() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM policies").fetchone()[0], 0)
                status = db.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()[0]
                self.assertEqual(status, "stale")
            self.assertTrue(sentinel2.is_file())

            with self.assertRaises(ValueError):
                admin.remove("missing-ws")


if __name__ == "__main__":
    unittest.main()
