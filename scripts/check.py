"""Run the core tests and verify both browser extension packages."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extensions-only", action="store_true", help="Skip backend tests if their dependencies are unavailable")
    args = parser.parse_args()
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / "backend"), env.get("PYTHONPATH"))))
    env["PYTHON"] = sys.executable
    if not args.extensions_only:
        with TemporaryDirectory(prefix=".gemini-bridge-test-", dir=ROOT) as staging:
            backend_env = env | dict.fromkeys(("TMP", "TEMP", "TMPDIR"), staging)
            subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", "backend/tests", "-v"],
                cwd=ROOT, env=backend_env, check=True,
            )
    for cmd in (["node", "extension/test_frontend.mjs"], ["node", "extension/build.mjs"]):
        subprocess.run(cmd, cwd=ROOT, env=env, check=True)
    for target in ("firefox", "chromium"):
        manifest = ROOT / "extension" / f"manifest.{target}.json"
        with ZipFile(ROOT / "dist" / f"gemini-bridge-{target}.zip") as package:
            if package.testzip() or package.read("manifest.json") != manifest.read_bytes():
                raise ValueError(f"Invalid {target} extension package")
    summary = "Frontend and both extension ZIPs" if args.extensions_only else "Backend, frontend and both extension ZIPs"
    print(f"[check] {summary} passed.")


if __name__ == "__main__":
    main()
