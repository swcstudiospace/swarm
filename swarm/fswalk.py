"""Lazy, pruned, sorted directory walk shared by the scanners."""
from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from itertools import chain


def walk_files(
    base: str | os.PathLike[str],
    onerror: Callable[[OSError], object],
    keep_dir: Callable[[str, str], object],
    *,
    follow_symlinks: bool = False,
) -> Iterator[tuple[str, str]]:
    """``(folder, name)`` for every file below ``base``, depth first in sorted order.

    ``keep_dir(folder, name)`` decides, in sorted order, which subdirectories are descended into;
    it is the only pruning policy — this walker imposes no symlink rule of its own. Symlinked
    directories are descended only when the caller passes ``follow_symlinks=True`` (the
    ``os.walk`` default is not to follow them, as before this shared walker existed, and every
    current caller's ``keep_dir`` records and rejects symlinked dirs itself). Directories are
    listed only as the caller consumes, so stopping early (``takewhile``) reads nothing further.
    """

    def listing(entry: tuple[str, list[str], list[str]]) -> Iterator[tuple[str, str]]:
        folder, dirs, files = entry
        dirs[:] = [name for name in sorted(dirs) if keep_dir(folder, name)]  # pruned before os.walk descends
        return ((folder, name) for name in sorted(files))

    return chain.from_iterable(map(listing, os.walk(base, followlinks=follow_symlinks, onerror=onerror)))
