"""Lazy, pruned, sorted directory walk shared by the scanners."""
from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from itertools import chain


def walk_files(
    base: str | os.PathLike[str], onerror: Callable[[OSError], object], keep_dir: Callable[[str, str], object]
) -> Iterator[tuple[str, str]]:
    """``(folder, name)`` for every file below ``base``, depth first in sorted order, never following symlinks.

    ``keep_dir(folder, name)`` decides, in sorted order, which subdirectories are descended into. Directories are
    listed only as the caller consumes, so stopping early (``takewhile``) reads nothing further.
    """

    def listing(entry: tuple[str, list[str], list[str]]) -> Iterator[tuple[str, str]]:
        folder, dirs, files = entry
        dirs[:] = [  # pruned before os.walk descends; a symlink is never descended, whatever keep_dir says
            name for name in sorted(dirs) if keep_dir(folder, name) and not os.path.islink(os.path.join(folder, name))
        ]
        return ((folder, name) for name in sorted(files))

    return chain.from_iterable(map(listing, os.walk(base, followlinks=False, onerror=onerror)))
