"""Writing revision files without leaving stale bytecode behind.

Python reuses a revision's cached `.pyc` when the source file's size and modified time,
in whole seconds, still match. `new` and `rebase` rewrite a file Alembic may already have
loaded, often in the same second and sometimes at the same size, so the old bytecode would
keep running and a migration could be recorded as applied without sending its SQL.
"""

from __future__ import annotations

import contextlib
import glob
import importlib.util
from pathlib import Path


def write_revision(path: Path, content: str) -> None:
    """Write a revision file, and drop bytecode cached from what it held before."""
    path.write_text(content)
    _discard_bytecode(path)


def discard_revision_bytecode(versions_dir: Path) -> None:
    """Make the next load of every revision compile the file on disk."""
    for path in versions_dir.glob("*.py"):
        _discard_bytecode(path)


def _discard_bytecode(path: Path) -> None:
    # Best effort: a cache that can't be removed, as in a read-only checkout, must not
    # stop a command.
    with contextlib.suppress(OSError, NotImplementedError):
        cache_dir = Path(importlib.util.cache_from_source(str(path))).parent
        for cached in cache_dir.glob(f"{glob.escape(path.stem)}.*.pyc"):
            cached.unlink(missing_ok=True)
