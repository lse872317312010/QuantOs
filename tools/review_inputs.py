"""Bounded local input used by the offline review tools."""

import os
from pathlib import Path
from stat import S_ISREG


def read_regular(path: Path, limit: int, *, exact: bool = False) -> bytes:
    """Read one regular file without following a final symlink or trusting a prior size."""
    info = path.lstat()
    if not S_ISREG(info.st_mode) or info.st_size > limit or (exact and info.st_size != limit):
        raise ValueError("unexpected input type or size")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not os.path.samestat(info, os.fstat(source.fileno())):
                raise ValueError("file replaced")
            data = source.read(limit + 1)
    except FileNotFoundError as exc:
        # A disappearance after lstat is a read failure, not an absent archive.
        raise OSError("file disappeared during read") from exc
    if len(data) != info.st_size:
        raise ValueError("file resized")
    return data
