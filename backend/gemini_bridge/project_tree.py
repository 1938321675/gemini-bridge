import asyncio
import codecs
import errno
import fnmatch
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from itertools import chain
from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field
from pathspec import GitIgnoreSpec
from .platform_files import pin_parents, open_read, validate_windows_path


_PERMISSION_DENIED_SAMPLE_LIMIT = 5


def _is_access_denied(exc: PermissionError) -> bool:
    return exc.errno in (errno.EACCES, errno.EPERM) or getattr(exc, "winerror", None) == 5


def checked_path(projects, checkout, value):
    if os.name == "nt":
        validate_windows_path(value)
    given = checkout / value
    if ".." in given.parts or not given.is_relative_to(checkout):
        raise PermissionError("Path must be inside the selected checkout.")
    canonical = projects.path(checkout, str(given))
    if canonical != given:
        raise PermissionError("Symlinks are not allowed for this operation.")
    return canonical


@contextmanager
def regular_at(checkout, path):
    parts = path.relative_to(checkout).parts
    if not parts or any(s.casefold()==".git" for s in parts) or ".." in parts:
        raise PermissionError("Expected a project file, not a directory or Git metadata.")
    if os.name == "nt":
        with pin_parents(path), os.fdopen(open_read(path), "rb") as stream:
            yield stream, None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(checkout, flags)
    try:
        for component in parts[:-1]:
            nxt = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = nxt
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Only regular files are supported.")
            yield stream, parent
    finally:
        os.close(parent)


def filesystem_files(projects, checkout, folder, include_ignored):
    # Walk from the checkout so a scoped search inherits parent .gitignore files.
    # Keep only the branch leading to the requested folder before reaching it.
    start = folder if include_ignored else checkout
    rules_by_directory = {start: ()}
    for base, dirs, names in os.walk(start, followlinks=False):
        base = Path(base)
        rules = rules_by_directory.pop(base)
        try:
            checked_path(projects, checkout, base)
        except (PermissionError, FileNotFoundError):
            dirs.clear()
            continue
        ignore_file = base / ".gitignore"
        if not include_ignored and ".gitignore" in names:
            try:
                if stat.S_ISREG(ignore_file.lstat().st_mode):
                    with regular_at(checkout, ignore_file) as (stream, _):
                        first = stream.readline().removeprefix(codecs.BOM_UTF8)
                        lines = (os.fsdecode(line) for line in chain((first,), stream))
                        spec = GitIgnoreSpec.from_lines(lines)
                    rules += ((base, spec),)
            except (FileNotFoundError, PermissionError):
                pass

        def ignored(path, directory=False):
            for origin, spec in reversed(rules):
                rel = path.relative_to(origin).as_posix() + ("/" if directory else "")
                match = spec.check_file(rel).include
                if match is not None:
                    return match
            return False

        kept = []
        for name in sorted(dirs):
            path = base / name
            if name.casefold() == ".git" or not (path.is_relative_to(folder) or folder.is_relative_to(path)):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                continue
            if not ignored(path, directory=True):
                kept.append(name)
                rules_by_directory[path] = rules
        dirs[:] = kept
        if base.is_relative_to(folder):
            for name in sorted(names):
                if name.casefold() != ".git" and not ignored(base / name):
                    yield base / name


def files_under(projects, checkout, folder, ignored=False):
    if not folder.is_dir():
        raise ValueError("Search scope must be a directory.")
    yield from filesystem_files(projects, checkout, folder, ignored)


def search(projects, project, worktree, mode, query, under, glob, case_sensitive, include_ignored, offset, limit):
    _, _, checkout = projects.select(project, worktree)
    folder = checked_path(projects, checkout, under)
    needle = query if case_sensitive else query.casefold()
    filt = glob if case_sensitive else glob.casefold()
    pattern = re.compile(re.escape(query), 0 if case_sensitive else re.IGNORECASE)
    skipped = 0
    permission_denied = 0
    permission_denied_sample: list[str] = []
    def hits():
        nonlocal skipped, permission_denied
        for raw in files_under(projects, checkout, folder, include_ignored):
            rel = raw.relative_to(checkout).as_posix()
            name = rel if case_sensitive else rel.casefold()
            if not (fnmatch.fnmatchcase(name, filt) or fnmatch.fnmatchcase(name.rsplit("/",1)[-1], filt)):
                continue
            if mode == "name" and not (needle in name or fnmatch.fnmatchcase(name, needle)
                    or fnmatch.fnmatchcase(name.rsplit("/",1)[-1], needle)):
                continue
            try:
                path = checked_path(projects, checkout, raw)
                if not path.is_file():
                    continue
                if mode == "name":
                    yield {"path": rel}
                    continue
                with regular_at(checkout, path) as (stream, _):
                    if os.fstat(stream.fileno()).st_size > 4*1024*1024:
                        skipped += 1
                        continue
                    head = stream.read(8192)
                    if b"\x00" in head:
                        skipped += 1
                        continue
                    data = head + stream.read(4*1024*1024 + 1 - len(head))
                if len(data) > 4*1024*1024:
                    skipped += 1
                    continue
                for line_no, line in enumerate(data.decode("utf-8").splitlines(), 1):
                    if hit := pattern.search(line):
                        left = max(0, hit.start()-70)
                        yield {"path": rel, "line": line_no, "column": hit.start()+1, "excerpt": line[left:left+220]}
            except PermissionError as exc:
                skipped += 1
                if _is_access_denied(exc):
                    permission_denied += 1
                    if len(permission_denied_sample) < _PERMISSION_DENIED_SAMPLE_LIMIT:
                        permission_denied_sample.append(rel)
            except (OSError, UnicodeDecodeError):
                skipped += 1
    matches = []
    for i, hit in enumerate(hits()):
        if i >= offset:
            matches.append(hit)
            if len(matches) > limit:
                break
    result = {"checkout": str(checkout), "mode": mode, "matches": matches[:limit],
            "next_offset": offset + limit if len(matches) > limit else None, "files_skipped_so_far": skipped,
            "permission_denied_files": permission_denied,
            "includes_untracked": True, "includes_ignored": include_ignored}
    if permission_denied_sample:
        result["permission_denied_sample"] = permission_denied_sample
    return result


def add_search(mcp, projects):
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def search_files(query: Annotated[str, Field(min_length=1, max_length=512)],
                           mode: Literal["name","text"]="name", under: str=".", glob: str="*",
                           case_sensitive: bool=False, include_ignored: bool=False,
                           offset: Annotated[int, Field(ge=0)]=0, limit: Annotated[int, Field(ge=1,le=120)]=40,
                           project: str | None=None, worktree: str | None=None) -> dict:
        """Search files or code text in a local project checkout including untracked files (在本机项目/本地代码里按文件名或关键词搜索，优先于云端工作区). Name mode matches substring or glob (including binary art/music names); text mode finds literal UTF-8 lines up to 4 MiB/file. Filter by under/glob. Walks the project using local .gitignore rules without running Git. Set include_ignored=true to also scan ignored outputs. Never follows symlinks."""
        return await asyncio.to_thread(search, projects,project,worktree,mode,query,under,glob,case_sensitive,include_ignored,offset,limit)
