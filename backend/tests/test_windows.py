"""Portable Windows policy cases and Windows-only tests of native OS primitives."""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from gemini_bridge.install_host import HOST, WINDOWS_BROWSERS, install_windows
from gemini_bridge.platform_files import validate_windows_path


class WindowsPolicies(unittest.TestCase):
    def test_paths(self):
        for path in (r"C:\项目\a.txt", r"D:\space here\readme.md", r"E:\界面", r"图片\图.png"):
            validate_windows_path(path)
        for path in (r"C:relative", r"\rooted", r"\\server\share", r"\\?\D:\file",
                     r"D:\a:stream", r"dir\NUL.txt", "com¹.png", "LPT9", "conout$",
                     r"demo\..\outside", "trailing.", "bad "):
            with self.subTest(path=path), self.assertRaises(PermissionError):
                validate_windows_path(path)

    def test_native_manifests(self):
        registry = MagicMock()
        with tempfile.TemporaryDirectory() as base, patch.dict(sys.modules, winreg=registry):
            folder = Path(base)
            install_windows(folder, ["a" * 32])
            self.assertEqual(registry.CreateKeyEx.call_count, len(WINDOWS_BROWSERS))
            for vendor, family in WINDOWS_BROWSERS.items():
                self.assertIn(rf"Software\{vendor}\NativeMessagingHosts\{HOST}",
                              [call.args[1] for call in registry.CreateKeyEx.call_args_list])
                data = json.loads((folder / f"{family}-host.json").read_bytes())
                self.assertTrue(Path(data["path"]).is_file())
                self.assertIn("allowed_extensions" if family == "firefox" else "allowed_origins", data)


@unittest.skipUnless(os.name == "nt", "requires Windows")
class WindowsRuntime(unittest.TestCase):
    def test_frame_through_windows_pipes(self):
        payload = json.dumps({"v": 1, "op": "unknown"}).encode().ljust(266)
        with tempfile.TemporaryDirectory() as state:
            output = subprocess.check_output([sys.executable, "-m", "gemini_bridge.native_host"],
                input=struct.pack("=I", len(payload)) + payload,
                env=dict(os.environ, GEMINI_BRIDGE_STATE_DIR=state))
        self.assertEqual(struct.unpack("=I", output[:4])[0], len(output) - 4)
        self.assertFalse(json.loads(output[4:])["ok"])

    def test_junction(self):
        from gemini_bridge.platform_files import open_read
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            outside = base / "outside"
            outside.mkdir()
            (outside / "file").write_bytes(b"keep")
            junction = base / "junction"
            subprocess.run([os.environ["COMSPEC"], "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                           check=True, capture_output=True)
            try:
                with self.assertRaises(PermissionError):
                    open_read(junction / "file")
            finally:
                junction.rmdir()

    def test_atomic_publish(self):
        from gemini_bridge.platform_files import windows_move
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            protected = base / "original.txt"
            protected.write_bytes(b"keep")
            source = base / "stage"
            source.write_bytes(b"new")
            with self.assertRaises(FileExistsError):
                windows_move(source, protected, False)
            self.assertEqual(protected.read_bytes(), b"keep")
            windows_move(source, protected, True)
            self.assertEqual(protected.read_bytes(), b"new")
