"""Locate ROS packages in a source tree."""

from __future__ import annotations

import os
import re
from pathlib import Path

MANAGED_MARKER = "grapl:managed"
_SKIP_DIRS = {"build", "install", "log", ".git", "node_modules", "__pycache__"}
_NAME_RE = re.compile(r"<name>\s*([^<\s]+)\s*</name>")


def find_packages(root: Path | str) -> dict[str, Path]:
    """Map package name -> package directory for every package.xml under ``root``."""
    root = Path(root)
    found: dict[str, Path] = {}
    if not root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
        ]
        if "COLCON_IGNORE" in filenames:
            dirnames[:] = []
            continue
        if "package.xml" in filenames:
            match = _NAME_RE.search(
                Path(dirpath, "package.xml").read_text(errors="replace")
            )
            if match:
                found.setdefault(match.group(1), Path(dirpath))
            dirnames[:] = []  # packages do not nest
    return found


def is_managed(package_dir: Path) -> bool:
    cmake = package_dir / "CMakeLists.txt"
    return cmake.is_file() and MANAGED_MARKER in cmake.read_text(errors="replace")


def managed_packages(root: Path | str) -> dict[str, Path]:
    return {
        name: path for name, path in find_packages(root).items() if is_managed(path)
    }
