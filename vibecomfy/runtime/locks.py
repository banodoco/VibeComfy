"""Small cross-process locks for named managed-runtime resources."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX uses fcntl instead
    msvcrt = None  # type: ignore[assignment]


@contextmanager
def resource_lock(directory: str | Path) -> Iterator[None]:
    """Serialize lifecycle mutations without locking the long-lived daemon."""
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    lock_path = path / ".lifecycle.lock"
    if fcntl is None and msvcrt is None:
        raise OSError("resource lock requires a supported OS file lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            # Windows permits locking beyond EOF. Do not write/truncate the
            # shared file; LK_LOCK refuses after its bounded contention retry.
            os.lseek(handle.fileno(), 0, os.SEEK_SET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            else:
                os.lseek(handle.fileno(), 0, os.SEEK_SET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


__all__ = ["resource_lock"]
