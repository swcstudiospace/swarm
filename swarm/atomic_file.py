"""Atomic text-file replacement for the JSON projections (state, claude state, cancel flag).

The temp file sits beside the target and is renamed over it. Its name carries a random suffix as well as the pid:
threads of one process share a pid, so a pid-only (or fixed) name lets two writers clobber each other's temp file and
the loser's rename fails or publishes a torn file. Guarantee: a reader sees the old or the new complete file, never
a partial one. No fsync: these files are projections that are rebuilt, so durability across power loss is not bought.
"""

from __future__ import annotations
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

try:  # POSIX advisory locks
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX: dir_lock is a no-op
    fcntl = None  # type: ignore[assignment]  # fcntl is absent off POSIX


@contextmanager
def dir_lock(directory: Path, *, shared: bool = False) -> Iterator[None]:
    """`flock` on `directory` itself (no sidecar file), excluding threads and processes alike. A missing directory
    holds nothing to protect, so the block then runs unlocked."""
    fd = None
    if fcntl is not None:
        try:
            fd = os.open(directory, os.O_RDONLY)
        except FileNotFoundError:
            pass
    try:
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            os.close(fd)


def write_text_atomic(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write `text` to `path` via a unique hidden sibling and `os.replace`. The parent directory must exist."""
    # Plain file creation (not mkstemp) so the umask-derived mode matches a normal write_text.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding=encoding)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
