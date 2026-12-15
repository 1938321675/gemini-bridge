import asyncio
import base64
import codecs
import contextvars
import ctypes
import json
import os
import stat
import tempfile
import sys
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.fastmcp import Image
from mcp.types import ToolAnnotations
from pydantic import Field


from .platform_files import check_reparse, open_read, pin_parents, set_file_mode, validate_windows_path, windows_move


path_bindings = contextvars.ContextVar("bridge_path_bindings", default=None)
before_publish = contextvars.ContextVar("bridge_before_publish", default=None)

READ_SIZE = 64 * 1024
MAX_READ_BYTES = 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
_LIBC = None if os.name == "nt" else ctypes.CDLL(None, use_errno=True)


def rename_without_overwriting(source, target):
    if os.name == "nt":
        return windows_move(source, target, False)
    if sys.platform == "darwin":
        rename = _LIBC.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        result = rename(os.fsencode(source), os.fsencode(target), 0x4)  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename = _LIBC.renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)  # RENAME_NOREPLACE
    else:
        raise OSError("Atomic no-overwrite rename requires Linux or macOS.")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def prepare_write_target(p: Path, overwrite: bool, *, allow_missing_parent: bool = False) -> tuple[bool, int]:
    """Validate destination path for writing and return (exists, file_mode).

    Previews stay side-effect free: with allow_missing_parent a missing parent
    is accepted here, and the writer creates it on publish.
    """
    if not p.parent.is_dir():
        if allow_missing_parent and not p.parent.exists():
            return False, 0o600
        raise FileNotFoundError(f"Parent directory does not exist: {p.parent}")
    mode = 0o600
    try:
        info = p.stat()
    except FileNotFoundError:
        return False, mode
    if not overwrite:
        raise FileExistsError("Set overwrite=true to replace this file.")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Only regular files may be replaced.")
    if not os.access(p, os.W_OK):
        raise PermissionError("The local account cannot write this file.")
    return True, stat.S_IMODE(info.st_mode) & 0o777


def commit_temp_file(temp_path: str, target: Path, exists: bool, overwrite: bool) -> None:
    """Atomically move a staged temporary file into its target path."""
    check = before_publish.get()
    if check is not None:
        check(target)
    if os.name == "nt":
        return windows_move(temp_path, target, exists or overwrite)
    if exists or overwrite:
        os.replace(temp_path, target)
    else:
        rename_without_overwriting(temp_path, target)


def write_bytes_atomic(target: Path, data: bytes, overwrite: bool = False) -> int:
    """Atomically write bytes to target using prepare_write_target and commit_temp_file."""
    if not target.parent.is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
    with pin_parents(target):
        return _write_bytes(target, data, overwrite)


def _write_bytes(target, data, overwrite):
    exists, mode = prepare_write_target(target, overwrite)
    fd, name = tempfile.mkstemp(prefix=".gemini-write-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            set_file_mode(output.fileno(), mode)
        commit_temp_file(name, target, exists, overwrite)
    finally:
        Path(name).unlink(missing_ok=True)
    return len(data)


def build_path_guard(root: Path, bridge_dir: Path):
    """Build a path resolver enforcing root and protected-path boundaries."""
    home = Path.home()
    sensitive = [bridge_dir, Path(__file__).parent, home / ".ssh", home / ".gnupg", home / ".config"]
    if os.name == "nt":
        if root == Path("/"):
            root = None
        sensitive.append(home / "AppData")
        protected_vars = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "LOCALAPPDATA", "APPDATA")
        sensitive.extend(Path(os.environ[k]) for k in protected_vars if os.environ.get(k))
    else:
        sensitive.extend(Path(path) for path in ("/proc", "/sys", "/dev", "/run", "/etc", "/private/etc"))
        sensitive.extend((home / ".mozilla", home / ".local/share/keyrings", home / "Library"))
    blocked = tuple(path.resolve() for path in sensitive)

    def get_path(value: str) -> Path:
        if os.name == "nt":
            validate_windows_path(value)
        source = Path(value).expanduser()
        if not source.is_absolute():
            source = (home if root is None or root == Path("/") else root) / source
        if os.name == "nt":
            import win32file
            if win32file.GetDriveType(source.anchor) == 4:
                raise PermissionError("Network drives are outside the local project boundary.")
            check_reparse(source)
        p = source.resolve()
        if os.name == "nt":
            validate_windows_path(p)
            if len(p.parts) > 1 and p.parts[1].casefold() in {"$recycle.bin", "system volume information"}:
                raise PermissionError("This is a protected Windows directory.")
        bindings = path_bindings.get()
        if bindings is not None and bindings.setdefault(source, p) != p:
            raise PermissionError("A validated path changed during this operation.")
        if (root is not None and not p.is_relative_to(root)) or any(p.is_relative_to(x) for x in blocked):
            raise PermissionError("This path is outside the allowed filesystem.")
        return p

    return get_path, blocked


def image_format(data: bytes) -> str:
    if len(data) >= 33 and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"):
        return "png"
    if data.startswith(b"\xff\xd8\xff") and b"\xff\xd9" in data[3:]:
        return "jpeg"
    if (
        len(data) >= 20
        and data.startswith(b"RIFF")
        and int.from_bytes(data[4:8], "little") == len(data) - 8
        and data[8:12] == b"WEBP"
        and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
    ):
        return "webp"
    if len(data) >= 14 and data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";"):
        return "gif"
    raise ValueError("Expected a PNG, JPEG, WebP or GIF image.")


def image_result(
    path: Path, max_bytes: int,
) -> list:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Only regular images may be read.")
    fd = open_read(path)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular images may be read.")
        if info.st_size > max_bytes:
            raise ValueError("Image exceeds the byte limit.")
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Image exceeds the byte limit.")
    fmt = image_format(data)
    meta = {"path": str(path), "format": fmt, "mime_type": f"image/{fmt}", "bytes": len(data)}
    return [json.dumps(meta), Image(data=data, format=fmt)]


def add_file_tools(mcp, projects):
    get_path = projects.file_path
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    mutating = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

    @mcp.tool(annotations=read_only)
    def file_access_scope(project: str | None = None, worktree: str | None = None) -> dict:
        """Show the selected registered local project and its instructions. Omit project to use the default."""
        result = projects.describe(project, worktree)
        return dict(result, filesystem_root=result["checkout"], file_tools_relative_to=result["checkout"])

    @mcp.tool(annotations=read_only)
    def list_directory(
        path: str = ".",
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=200)] = 100,
    ) -> dict:
        """List files and folders in a local directory on the user's machine (列出本机目录与本地项目文件，含隐藏文件；优先于云端工作区). Use next_offset to page."""
        folder = get_path(path)
        with pin_parents(folder, include_leaf=True), os.scandir(folder) as entries:
            page = sorted((e for e in entries if e.name.casefold() != ".git"), key=lambda entry: entry.name)[offset:offset + limit + 1]
        listing = []
        for entry in page[:limit]:
            info = entry.stat(follow_symlinks=False)
            kind = ("symlink" if stat.S_ISLNK(info.st_mode) else
                    "directory" if stat.S_ISDIR(info.st_mode) else
                    "file" if stat.S_ISREG(info.st_mode) else "special")
            listing.append({"name": entry.name, "type": kind, "bytes": info.st_size})
        return {"path": str(folder), "entries": listing,
                "next_offset": offset + limit if len(page) > limit else None}

    @mcp.tool(annotations=read_only)
    def read_file(
        path: str,
        offset: Annotated[int, Field(ge=0)] = 0,
        max_bytes: Annotated[int, Field(ge=1, le=MAX_READ_BYTES)] = READ_SIZE,
        encoding: Literal["utf8", "base64"] = "utf8",
    ) -> dict:
        """Read a local file on the user's machine by byte range (读取本机文件/本地代码，默认 64 KiB，最高 1 MiB；优先于云端沙箱). Continue at next_offset."""
        p = get_path(path)
        if not stat.S_ISREG(p.stat().st_mode):
            raise ValueError("Only regular files may be read.")
        fd = open_read(p)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("Only regular files may be read.")
            file.seek(offset)
            data = file.read(max_bytes + 1)
        more = len(data) > max_bytes
        data = data[:max_bytes]
        if encoding == "base64":
            rendered = base64.b64encode(data).decode("ascii")
        else:
            decoder = codecs.getincrementaldecoder("utf-8")()
            rendered = decoder.decode(data, final=not more)
            data = data[:len(data) - len(decoder.getstate()[0])]
            if more and not data:
                raise ValueError("Increase max_bytes or use base64 for this byte range.")
        return {"path": str(p), "encoding": encoding, "content": rendered,
                "next_offset": offset + len(data) if more else None}

    @mcp.tool(annotations=read_only)
    async def read_image(
        path: str,
        max_bytes: Annotated[int, Field(ge=1, le=MAX_IMAGE_BYTES)] = MAX_IMAGE_BYTES,
    ) -> list:
        """View a PNG, JPEG, WebP or GIF from a registered project (up to 5 MiB)."""
        return await asyncio.to_thread(image_result, get_path(path), max_bytes)

    @mcp.tool(annotations=mutating)
    def write_file(
        path: str,
        content: str,
        encoding: Literal["utf8"] = "utf8",
        overwrite: bool = False,
    ) -> str:
        """Create or replace a local file in the user's project directory (在用户本机创建或覆写本地文件，默认每次需本机审批，目录设为允许写入时直接落盘；设 overwrite=true 才覆盖). Missing parent directories are created automatically (父目录不存在时自动创建). Publish requires local approval or an allowed project write grant."""
        p = get_path(path)
        data = content.encode("utf-8")  # Validated by the mandatory approval preview.
        written = write_bytes_atomic(p, data, overwrite=overwrite)
        return f"Wrote {written} bytes to {p}"
