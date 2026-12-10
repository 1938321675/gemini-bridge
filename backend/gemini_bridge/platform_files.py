"""Filesystem primitives shared by project editing, transfers and search."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path, PureWindowsPath
import re
import time


def validate_windows_path(value):
    path = PureWindowsPath(value)
    if path.anchor and not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
        raise PermissionError("Use a local drive path or a project-relative path.")
    parts = path.parts[1:] if path.anchor else path.parts
    for part in parts:
        device = part.split(".", 1)[0].rstrip(" ").upper()
        if (part.endswith((" ", ".")) or re.search(r'[<>:"|?*\x00-\x1f]', part)
                or re.fullmatch(r"CON|NUL|PRN|AUX|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", device)):
            raise PermissionError("Reserved or ambiguous Windows path.")


def check_reparse(path):
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        if info.st_file_attributes & 0x400:
            raise PermissionError("Links and junctions are outside the file tool boundary.")


def _open_handle(path, *, directory):
    import ctypes
    import ntsecuritycon
    import pywintypes
    import win32con
    import win32file

    access = ntsecuritycon.FILE_READ_ATTRIBUTES if directory else win32con.GENERIC_READ
    sharing = win32con.FILE_SHARE_READ
    if not directory:
        sharing |= win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE
    flags = win32file.FILE_FLAG_OPEN_REPARSE_POINT | win32con.FILE_FLAG_BACKUP_SEMANTICS
    try:
        handle = win32file.CreateFile(str(path), access, sharing, None, win32con.OPEN_EXISTING, flags, None)
    except pywintypes.error as exc:
        raise ctypes.WinError(exc.winerror) from exc
    try:
        attrs = win32file.GetFileInformationByHandle(handle)[0]
        if attrs & 0x400 or bool(attrs & 0x10) != directory:
            raise PermissionError("Expected an ordinary local directory or file.")
        return handle
    except BaseException:
        handle.Close()
        raise


@contextmanager
def pin_parents(path, *, include_leaf=False):
    with ExitStack() as stack:
        if os.name == "nt":
            validate_windows_path(path)
            folders = list(reversed(Path(path).parents))
            if include_leaf:
                folders.append(path)
            for folder in folders:
                handle = _open_handle(folder, directory=True)
                stack.callback(handle.Close)
        yield


def open_read(path):
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    import msvcrt
    with pin_parents(path):
        handle = _open_handle(path, directory=False)
        return msvcrt.open_osfhandle(handle.Detach(), os.O_RDONLY | os.O_BINARY)


def set_file_mode(fd, mode):
    if os.name != "nt":
        os.fchmod(fd, mode)


def windows_move(source, target, overwrite):
    # CPython implements rename and replace with MoveFileExW, flags 0 or REPLACE_EXISTING.
    with pin_parents(source), pin_parents(target):
        for attempt in range(4):
            check_reparse(Path(source))
            check_reparse(Path(target))
            try:
                (os.replace if overwrite else os.rename)(source, target)
                return
            except PermissionError as exc:
                if attempt == 3 or exc.winerror not in (5, 32, 33):
                    raise
                time.sleep(.025 * (attempt + 1))
