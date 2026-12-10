import contextvars
from contextlib import contextmanager
import json
import os
from pathlib import Path

from .files import build_path_guard
from .platform_files import validate_windows_path
from .workspace_admin import workspace_root


class Projects:
    """The owner registers trusted local directories."""
    def __init__(self, config, root, bridge):
        self._snapshot = contextvars.ContextVar("project_registry_snapshot", default=None)
        self._config = json.loads(Path(config).read_text(encoding="utf-8"))
        self.guard, self.protected = build_path_guard(root, bridge)

    @property
    def config(self):
        return self._snapshot.get() or self._config

    @config.setter
    def config(self, value):
        self._config = value

    @contextmanager
    def snapshot(self):
        token = self._snapshot.set(self.config)
        try:
            yield
        finally:
            self._snapshot.reset(token)

    def select(self, project=None, worktree=None):
        name = project or self.config["default"]
        spec = self.config["projects"].get(name)
        if not spec:
            raise ValueError("Unknown or unavailable registered project.")
        target = workspace_root(spec["root"], self.guard, self.protected)
        if target != Path(spec["root"]):
            raise PermissionError("The registered root changed; register its canonical path again.")
        if worktree is not None and self.guard(worktree) != target:
            raise PermissionError("Register the directory as a separate project and select it explicitly.")
        return name, spec, target

    def file_path(self, value):
        path = Path(value).expanduser()
        if not path.is_absolute():
            _, _, checkout = self.select()
            return self.path(checkout, path)
        return self.guard(str(path))

    def path(self, checkout, value):
        if os.name == "nt":
            validate_windows_path(value)
        rel = Path(value)
        if any(part.casefold() == ".git" for part in rel.parts):
            raise PermissionError("Git metadata is not a project document.")
        p = self.guard(str(checkout / rel))
        if not p.is_relative_to(checkout) or any(part.casefold() == ".git" for part in p.relative_to(checkout).parts):
            raise PermissionError("Path must stay in the selected checkout, outside .git.")
        return p

    def describe(self, project=None, worktree=None):
        name, spec, path = self.select(project, worktree)
        return {"project": name, "checkout": str(path), "default_checkout": spec["root"],
                "instructions": [str(self.path(path, p)) for p in spec.get("instructions", [])],
                "path_rule": "Relative paths are resolved in the selected registered project."}
