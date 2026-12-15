"""Resolve tool paths against manually registered projects; preview every text write."""
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from unicodedata import category

from .files import prepare_write_target
from .project_edit import Edit, PatchFile, batch_paths, batch_write_data, patch_text, plan_patches, read_text, unified

BATCH_EDIT_TOOLS = {"patch_project_files", "write_project_files"}
WRITES = {"write_file", "apply_patch"} | BATCH_EDIT_TOOLS
PROJECT_TOOLS = {"file_access_scope", "read_lines", "read_project_files", "search_files", "apply_patch"} | BATCH_EDIT_TOOLS
MAX_DIFF_BYTES = 48_000
MAX_DIFF_LINES = 2000


@dataclass
class Scope:
    project: str
    permissions: tuple
    targets: list
    impact: str

    def summary(self):
        return f"{self.impact} · {', '.join(self.targets)}"[:2000]

    def mode(self, policy):
        modes = [policy.get(key, "deny") for key in self.permissions]
        if "deny" in modes:
            return "deny"
        return "ask" if "ask" in modes else "allow"


def file_stamp(path):
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return [s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def write_stamp(path, sha):
    try:
        parent = path.parent.stat()
    except FileNotFoundError:
        # Missing parent directory of a not-yet-created file; publish creates it.
        return [file_stamp(path), None, None, sha]
    return [file_stamp(path), parent.st_dev, parent.st_ino, sha]


def display_text(text):
    if any(category(c) == "Cc" and c not in "\r\n\t" for c in text):
        raise ValueError("Only displayable UTF-8 text files may be changed.")
    # Keep LF as the line separator and expose characters easily hidden by a text renderer.
    return "\n".join("".join(
        {"\\": "\\\\", "\t": "\\t", "\r": "\\r"}.get(c)
        or (ascii(c)[1:-1] if category(c) in {"Cf", "Mn", "Me", "Zl", "Zp"} or (c != " " and c.isspace()) else c)
        for c in line.rstrip(" ")
    ) + "\\x20" * (len(line) - len(line.rstrip(" "))) for line in text.split("\n"))


def preview(action, args, scope):
    if action not in WRITES:
        return [], None
    paths = [Path(p) for p in scope.targets]
    if action == "patch_project_files":
        items = [PatchFile(**item) for item in args["files"]]
        files = [(p.before_sha256, p.before, p.after) for p in plan_patches(paths, items, args["dry_run"])]
    elif action == "apply_patch":
        files = [patch_text(paths[0], args["expected_sha256"], [Edit(**e) for e in args["edits"]])]
    else:
        files = []
        for path, item in zip(paths, args.get("files", [args])):
            batch_write_data(item["content"])
            exists, _ = prepare_write_target(path, item["overwrite"], allow_missing_parent=True)
            sha, before = read_text(path) if exists else (None, "")
            files.append((sha, before, item["content"]))
    signature, parts = [], []
    for path, (sha, before, after) in zip(paths, files):
        name = json.dumps(str(path), ensure_ascii=True)
        diff = unified(display_text(before), display_text(after), name, created=sha is None)
        parts.append(diff or f"{name}: UTF-8 text unchanged\n")
        signature.append([str(path), write_stamp(path, sha)])
    diff = "".join(parts)
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES or diff.count("\n") > MAX_DIFF_LINES:
        raise ValueError("The complete approval diff is too large. Split the changes and submit again.")
    return signature, diff


class Resolver:
    def __init__(self, projects):
        self.projects = projects

    def owner(self, path):
        matches = []
        for name, spec in self.projects.config["projects"].items():
            root = Path(spec["root"])
            if not (path.is_relative_to(root) or root.is_relative_to(path)):
                continue
            try:
                _, _, checkout = self.projects.select(name)
            except (ValueError, OSError):
                continue
            if path.is_relative_to(checkout):
                self.projects.path(checkout, str(path))
                matches.append(name)
            else:
                raise PermissionError("Target contains a separate registered project.")
        if len(matches) != 1:
            raise PermissionError("Target must belong to one registered project.")
        return matches[0]

    def resolve(self, action, a):
        project = None
        rights = ("read",)
        if action in PROJECT_TOOLS:
            project, _, checkout = self.projects.select(a.get("project"), a.get("worktree"))
            if action in BATCH_EDIT_TOOLS:
                paths = batch_paths(self.projects, checkout, (item["path"] for item in a["files"]))
            elif action == "read_project_files":
                paths = [self.projects.path(checkout, item["path"]) for item in a["files"]]
            else:
                paths = [self.projects.path(checkout, a.get("path", a.get("under", ".")))]
        elif action in {"list_directory", "read_file", "read_image", "write_file"}:
            paths = [self.projects.file_path(a["path"])]
        else:
            raise PermissionError("No project-scoped grant is defined for this tool.")
        if action in {"write_file", "write_project_files"}:
            rights = ("write",)
        elif action in {"apply_patch", "patch_project_files"} and not a["dry_run"]:
            rights = ("read", "write")
        owners = {self.owner(path) for path in paths}
        if len(owners) != 1 or (project and project not in owners):
            raise PermissionError("All targets must belong to the same registered project.")
        return Scope(owners.pop(), rights, [str(path) for path in paths], action)
