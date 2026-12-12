"""Small file helpers shared by the store, quarantine and logs."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    """Write via a temp file in the same folder, then rename over the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        if mode is not None:
            os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def ensure_gitignore(root: Path, line: str) -> None:
    """Make sure `root/.gitignore` lists `line` (exact line match)."""
    path = Path(root) / ".gitignore"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if line in existing.splitlines():
        return
    sep = "" if not existing or existing.endswith("\n") else "\n"
    atomic_write(path, f"{existing}{sep}{line}\n")
