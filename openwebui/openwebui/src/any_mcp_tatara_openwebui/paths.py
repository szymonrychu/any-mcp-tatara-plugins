"""Workdir confinement shared by the file tools."""

from __future__ import annotations

import os

__all__ = ["ToolRefusal", "confine"]


class ToolRefusal(Exception):
    """A refusal with a fixed text: never a file content or a token."""


def confine(path: str, root: str) -> str:
    """The absolute path of ``path`` (relative to ``root`` unless absolute) when it lies inside
    ``root``: no ``..`` segment and no symlink below ``root``; the target may not exist yet."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise ToolRefusal("path_invalid")
    if ".." in path.replace("\\", "/").split("/"):
        raise ToolRefusal("path_outside_workdir")
    real_root = os.path.realpath(root)
    target = os.path.normpath(path if os.path.isabs(path) else os.path.join(real_root, path))
    if os.path.commonpath([target, real_root]) != real_root:
        raise ToolRefusal("path_outside_workdir")
    current = real_root
    for part in os.path.relpath(target, real_root).split(os.sep):
        if part in ("", "."):
            continue
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ToolRefusal("symlink_refused")
    return target
