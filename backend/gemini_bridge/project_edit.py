import asyncio
import bisect
import difflib
import hashlib
import os
import re
import stat
import tempfile
import threading
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import AfterValidator, BaseModel, Field

from .platform_files import open_read, set_file_mode, pin_parents
from .files import before_publish, commit_temp_file, prepare_write_target, write_bytes_atomic


MAX_FILE = 8 * 1024 * 1024
RESPONSE_LIMIT = 48_000
WRITE_FILE_LIMIT = 96 * 1024
WRITE_BATCH_LIMIT = 256 * 1024
_writers = threading.Lock()


def read_text(path):
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Only regular UTF-8 text files are supported.")
    fd = open_read(path)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Only regular UTF-8 text files are supported.")
        raw = stream.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE or b"\x00" in raw:
        raise ValueError("Use read_file for binary files or files above 8 MiB.")
    return hashlib.sha256(raw).hexdigest(), raw.decode("utf-8")


class Edit(BaseModel, extra="forbid"):
    old_text: Annotated[str, Field(min_length=1, max_length=96_000)]
    new_text: Annotated[str, Field(max_length=96_000)]
    start_line: Annotated[int | None, Field(ge=1)] = None


class FilePage(BaseModel, extra="forbid"):
    path: str
    start_line: Annotated[int, Field(ge=1)] = 1
    max_lines: Annotated[int, Field(ge=1, le=400)] = 100


class PatchFile(BaseModel, extra="forbid"):
    path: str
    expected_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    edits: Annotated[list[Edit], Field(min_length=1, max_length=12)]


class WriteFile(BaseModel, extra="forbid"):
    path: str
    content: str
    overwrite: bool = False


def _limit_batch_edits(files):
    if sum(len(item.edits) for item in files) > 36:
        raise ValueError("A patch batch may contain at most 36 edits.")
    return files


def _limit_batch_bytes(files):
    if sum(len(item.content.encode("utf-8")) for item in files) > WRITE_BATCH_LIMIT:
        raise ValueError("A write batch may contain at most 256 KiB of UTF-8 text.")
    return files


def batch_paths(projects, checkout, values):
    paths = [projects.path(checkout, value) for value in values]
    if len(set(paths)) != len(paths):
        raise ValueError("Duplicate path in batch; each file may appear only once.")
    return paths


def lines_at(path, start, count):
    sha, content = read_text(path)
    # Source-file line numbers use LF/CRLF, not Unicode paragraph separators.
    lines = re.findall(r"[^\n]*\n|[^\n]+$", content)
    if start > len(lines) + 1:
        raise ValueError(f"File has {len(lines)} lines; first line is 1.")
    page = []
    size = 0
    for line in lines[start-1:start-1+count]:
        if size + len(line) > RESPONSE_LIMIT:
            if not page:
                raise ValueError("Line exceeds response limit; use read_file with byte offsets.")
            break
        page.append(line)
        size += len(line)
    following = start + len(page)
    return {"path": str(path), "sha256": sha, "start_line": start, "total_lines": len(lines),
            "text": "".join(page), "next_line": following if following <= len(lines) else None}


def make_edit(original, edits):
    offsets = [0] + [m.end() for m in re.finditer("\n", original)]
    spans = []
    for i, edit in enumerate(edits, 1):
        needle = edit.old_text.replace("\r\n", "\n")
        pattern = re.compile(r"\r?\n".join(re.escape(s) for s in needle.split("\n")))
        beg, end = 0, len(original)
        if edit.start_line is not None:
            if edit.start_line > len(offsets):
                raise ValueError(f"Edit {i}: start_line outside document.")
            beg = offsets[edit.start_line - 1]
            end = offsets[edit.start_line] if edit.start_line < len(offsets) else len(original)
        match = pattern.search(original, beg)
        if not match or (edit.start_line is not None and match.start() >= end):
            raise ValueError(f"Edit {i}: old_text does not match; read_lines again.")
        second = pattern.search(original, match.start() + 1)
        if second and (edit.start_line is None or second.start() < end):
            raise ValueError(f"Edit {i}: old_text is ambiguous; include context or a start_line.")
        # Preserve the local newline convention even when the client supplied LF.
        line_idx = bisect.bisect_right(offsets, match.start()) - 1
        nearby = original[offsets[line_idx]:offsets[line_idx+1]] if line_idx+1 < len(offsets) else original
        sample = match.group() if "\n" in match.group() else nearby
        first_nl = sample.find("\n")
        sep = "\r\n" if first_nl > 0 and sample[first_nl-1] == "\r" else "\n"
        spans.append((match.start(), match.end(), edit.new_text.replace("\r\n", "\n").replace("\n", sep)))
    parts, last = [], 0
    for a, b, value in sorted(spans):
        if a < last:
            raise ValueError("Overlapping edits; nothing was written.")
        parts.extend([original[last:a], value])
        last = b
    return "".join([*parts, original[last:]])


def unified(before, after, name, *, created=False):
    pieces = []
    for line in difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     fromfile="/dev/null" if created else f"a/{name}", tofile=f"b/{name}"):
        pieces.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    if created and not pieces:
        return f"--- /dev/null\n+++ b/{name}\n(new empty UTF-8 file)\n"
    return "".join(pieces)


def patch_text(path, expected, edits):
    sha, before = read_text(path)
    if sha != expected:
        raise ValueError(f"Stale sha256. Current sha256={sha}; re-read before editing.")
    after = make_edit(before, edits)
    data = after.encode("utf-8")
    if len(data) > MAX_FILE:
        raise ValueError("Result would exceed the 8 MiB project text limit.")
    if b"\x00" in data:
        raise ValueError("A text patch cannot contain NUL bytes.")
    return sha, before, after


def patch_at(path, name, expected, edits, dry_run):
    with _writers, pin_parents(path):
        sha, before, after = patch_text(path, expected, edits)
        data = after.encode("utf-8")
        diff = unified(before, after, name)
        changed = before != after
        if changed and not dry_run:
            _, mode = prepare_write_target(path, overwrite=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bridge-edit-")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    set_file_mode(f.fileno(), mode)
                if read_text(path)[0] != sha:
                    raise ValueError("File changed while staging this edit; nothing was written.")
                commit_temp_file(tmp, path, exists=True, overwrite=True)
            finally:
                Path(tmp).unlink(missing_ok=True)
    return {"path": str(path), "before_sha256": sha, "after_sha256": hashlib.sha256(data).hexdigest(),
            "changed": changed, "written": changed and not dry_run,
            "diff": diff[:RESPONSE_LIMIT], "diff_truncated": len(diff) > RESPONSE_LIMIT}


@dataclass
class PlannedPatch:
    path: Path
    before: str
    after: str
    before_sha256: str
    after_sha256: str
    mode: int | None


def plan_patches(paths, files, dry_run):
    plans, errors = [], []
    for path, item in zip(paths, files):
        try:
            sha, before, after = patch_text(path, item.expected_sha256, item.edits)
            data = after.encode("utf-8")
            mode = None
            if after != before and not dry_run:
                _, mode = prepare_write_target(path, overwrite=True)
            plans.append(PlannedPatch(path, before, after, sha, hashlib.sha256(data).hexdigest(), mode))
        except (OSError, ValueError) as exc:
            errors.append(f"{item.path}: {exc}")
    if errors:
        raise ValueError("Batch patch validation failed; nothing was written:\n" + "\n".join(errors))
    return plans


def _stage_text(stack, path, data, mode):
    stack.enter_context(pin_parents(path))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bridge-edit-")
    stack.callback(Path(tmp).unlink, missing_ok=True)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        set_file_mode(stream.fileno(), mode)
    return tmp


def _restore_patch(plan, written_file):
    def unchanged(path):
        if (path.resolve() != path or not os.path.samestat(path.stat(), written_file)
                or read_text(path)[0] != plan.after_sha256):
            raise ValueError("File changed after it was written.")

    # A rollback restores this call's own write, not the version in its approval snapshot.
    token = before_publish.set(unchanged)
    try:
        write_bytes_atomic(plan.path, plan.before.encode("utf-8"), overwrite=True)
    finally:
        before_publish.reset(token)


def _publish_patches(plans):
    with ExitStack() as stack:
        staged = [(plan, _stage_text(stack, plan.path, plan.after.encode("utf-8"), plan.mode))
                  for plan in plans if plan.mode is not None]
        published = []
        try:
            for plan, tmp in staged:
                if read_text(plan.path)[0] != plan.before_sha256:
                    raise ValueError("File changed while staging this edit.")
                written_file = Path(tmp).stat()
                commit_temp_file(tmp, plan.path, exists=True, overwrite=True)
                published.append((plan, written_file))
        except Exception as exc:
            unrestored = []
            for done, written_file in reversed(published):
                try:
                    _restore_patch(done, written_file)
                except Exception as rollback_error:
                    unrestored.append(f"{done.path}: {rollback_error}")
            recovery = "Could not restore:\n" + "\n".join(unrestored) if unrestored else "No batch changes remain."
            raise ValueError(f"{plan.path}: {exc}\n{recovery}") from exc
    return bool(staged)


def _patch_batch(projects, files, dry_run, project, worktree):
    _, _, checkout = projects.select(project, worktree)
    with _writers:
        paths = batch_paths(projects, checkout, (item.path for item in files))
        plans = plan_patches(paths, files, dry_run)
        diff = "".join(unified(plan.before, plan.after, plan.path.relative_to(checkout)) for plan in plans)
        written = not dry_run and _publish_patches(plans)
    return {"checkout": str(checkout), "written": written,
            "files": [{"path": str(plan.path), "before_sha256": plan.before_sha256,
                       "after_sha256": plan.after_sha256, "changed": plan.before != plan.after} for plan in plans],
            "diff": diff[:RESPONSE_LIMIT], "diff_truncated": len(diff) > RESPONSE_LIMIT}


def batch_write_data(content):
    data = content.encode("utf-8")
    if len(data) > WRITE_FILE_LIMIT:
        raise ValueError("A file may contain at most 96 KiB of UTF-8 text.")
    if b"\x00" in data:
        raise ValueError("A text file cannot contain NUL bytes.")
    return data


def _write_batch(projects, files, project, worktree):
    _, _, checkout = projects.select(project, worktree)
    results = []
    with _writers:
        paths = batch_paths(projects, checkout, (item.path for item in files))
        for path, item in zip(paths, files):
            info = {"requested_path": item.path, "path": str(path)}
            try:
                data = batch_write_data(item.content)
                with ExitStack() as stack:
                    exists, mode = prepare_write_target(path, item.overwrite, allow_missing_parent=True)
                    if not exists and not path.parent.is_dir():
                        path.parent.mkdir(parents=True, exist_ok=True)
                    sha = read_text(path)[0] if exists else None
                    tmp = _stage_text(stack, path, data, mode)
                    if exists and read_text(path)[0] != sha:
                        raise ValueError("File changed while staging this write.")
                    commit_temp_file(tmp, path, exists=exists, overwrite=exists)
                results.append({**info, "ok": True, "bytes": len(data), "created": not exists, "overwritten": exists})
            except (OSError, ValueError) as exc:
                results.append({**info, "ok": False, "error": str(exc)})
    return {"checkout": str(checkout), "results": results}


def _read_batch(projects, files, project, worktree):
    _, _, checkout = projects.select(project, worktree)
    results = []
    for item in files:
        try:
            page = lines_at(projects.path(checkout, item.path), item.start_line, item.max_lines)
            results.append({"requested_path": item.path, "ok": True, **page})
        except (OSError, ValueError, UnicodeError) as exc:
            results.append({"requested_path": item.path, "ok": False, "error": str(exc)})
    return {"checkout": str(checkout), "results": results}


def add_edit_tools(mcp, projects):
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    def read_lines(path: str, start_line: Annotated[int, Field(ge=1)] = 1,
                   max_lines: Annotated[int, Field(ge=1, le=400)] = 100,
                   project: str | None = None, worktree: str | None = None) -> dict:
        """Read numbered lines (1-based) of a local UTF-8 source/project file (按行号读取本机项目代码/文本文件). Returns exact text, next_line and whole-file sha256 for apply_patch."""
        _, _, checkout = projects.select(project, worktree)
        return lines_at(projects.path(checkout, path), start_line, max_lines)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
    async def read_project_files(
        files: Annotated[list[FilePage], Field(min_length=1, max_length=12)],
        project: str | None = None, worktree: str | None = None,
    ) -> dict:
        """Batch-read up to 12 local project UTF-8 file ranges in one call (批量读取本机项目多个代码/文本文件). Each result includes its full-file sha256 for apply_patch, numbered range and next_line. Paths stay in the selected checkout; a failed file is reported separately without losing other results."""
        return await asyncio.to_thread(_read_batch, projects, files, project, worktree)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    def apply_patch(path: str, expected_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
                    edits: Annotated[list[Edit], Field(min_length=1, max_length=24)],
                    dry_run: bool = False, project: str | None = None, worktree: str | None = None) -> dict:
        """Edit an existing local project file by replacing exact old_text with new_text (精准修改本机代码/项目文件，优先使用，默认会弹出本机 Diff 审批，目录设为允许写入时直接落盘); all edits refer to the original. Rejects stale hashes, ambiguous or overlapping matches. Optional start_line disambiguates; dry_run previews the unified diff."""
        _, _, checkout = projects.select(project, worktree)
        dest = projects.path(checkout, path)
        return patch_at(dest, str(dest.relative_to(checkout)), expected_sha256, edits, dry_run)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def patch_project_files(
        files: Annotated[list[PatchFile], Field(min_length=1, max_length=8), AfterValidator(_limit_batch_edits)],
        dry_run: bool = False, project: str | None = None, worktree: str | None = None,
    ) -> dict[str, Any]:
        """Patch 1–8 local UTF-8 files (8 MiB/file, 1–12 edits/file, 36 edits total).
        Use expected_sha256 and exact old_text. dry_run previews only.
        Report all invalid files without writing; attempt rollback on publish failure.
        批量补丁：1–8 个本机 UTF-8 文件，每个最多 8 MiB、1–12 处修改，合计最多 36 处。
        校验失败汇总报错、不写盘；替换中途失败尽力回滚。"""
        return await asyncio.to_thread(_patch_batch, projects, files, dry_run, project, worktree)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
    async def write_project_files(
        files: Annotated[list[WriteFile], Field(min_length=1, max_length=6), AfterValidator(_limit_batch_bytes)],
        project: str | None = None, worktree: str | None = None,
    ) -> dict[str, Any]:
        """Write 1–6 local UTF-8 files (96 KiB/file, 256 KiB total).
        Batch validation failure writes nothing. Existing files require overwrite=true.
        Returns per-file results; a file failure does not roll back successful writes.
        Missing parent directories are created automatically.
        批量写入 1–6 个本机 UTF-8 文件，单个最多 96 KiB，合计最多 256 KiB。
        整批校验失败不写盘；单项失败不影响其余文件，不回滚成功项；父目录不存在时自动创建。"""
        return await asyncio.to_thread(_write_batch, projects, files, project, worktree)
