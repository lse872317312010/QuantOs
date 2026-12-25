"""Append-only research dataset writer."""

from __future__ import annotations

import csv
import io
import os
import time
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO

from .snapshot import BasisObservation

_LOCK_TIMEOUT_S = 1.0


def _try_lock(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt

        # Lock the same byte on every append, including before the first write.
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _lock_writer(handle: BinaryIO) -> None:
    """Serialize writers through flush without waiting indefinitely for another collector."""
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    while True:
        try:
            _try_lock(handle)
            return  # Closing this handle releases the lock.
        except (BlockingIOError, PermissionError):
            if time.monotonic() >= deadline:
                raise TimeoutError("CSV capture is busy; use a separate file") from None
            time.sleep(0.01)


def _read_record(line: bytes) -> list[str]:
    if b"\r" in line.removesuffix(b"\r\n"):
        raise ValueError("malformed CSV line ending; preserve the capture and start a new file")
    try:
        return next(csv.reader([line.decode("utf-8")], strict=True))
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("malformed CSV record; preserve the capture and start a new file") from exc


def _check_target(handle: BinaryIO, target: Path) -> None:
    if not os.path.samestat(os.fstat(handle.fileno()), target.stat()):
        raise OSError("CSV capture path changed during append")


def _check_tail(handle: BinaryIO, size: int, first: bytes, header: list[str]) -> str:
    """Check the append boundary, without rereading the whole capture every sample."""
    invalid = "incomplete or malformed CSV tail; preserve the capture and start a new file"
    if not first.endswith(b"\n"):
        raise ValueError(invalid)
    ending = "\r\n" if first.endswith(b"\r\n") else "\n"
    if size == len(first):
        return ending

    # The collector writes one physical line per pair. Extend the read for a long last row.
    # Four UTF-8 bytes per character also cover escaped quotes. Allow separators,
    # surrounding quotes, the terminator and the preceding newline.
    limit = (4 * csv.field_size_limit() + 3) * len(header) + 3
    width = io.DEFAULT_BUFFER_SIZE
    while True:
        offset = max(len(first), size - width)
        handle.seek(offset)
        tail = handle.read(size - offset)
        if not tail.endswith(b"\n") or tail.endswith(b"\r\n") != (ending == "\r\n"):
            raise ValueError(invalid)
        boundary = tail.rfind(b"\n", 0, -1)
        if boundary != -1 or offset == len(first):
            break
        if width >= limit:
            raise ValueError(invalid)
        width = min(width * 2, limit)
    record = _read_record(tail[boundary + 1:])
    if len(record) != len(header) or record == header:
        raise ValueError(invalid)
    return ending


def append_snapshot_csv(
    observations: Iterable[BasisObservation],
    path: str | Path,
) -> int:
    rows = [asdict(item) for item in observations]
    if not rows:
        return 0
    for row in rows:
        for value in row.values():
            if not isinstance(value, str):
                continue
            if "\r" in value or "\n" in value:
                raise ValueError("each CSV observation must fit on a single line")
            if len(value) > csv.field_size_limit():
                raise ValueError("observation exceeds the CSV reader field size limit")

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(rows[0].keys())
    with target.open("a+b") as handle:
        if not S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("expected a regular CSV file")
        _lock_writer(handle)
        _check_target(handle, target)
        size = handle.seek(0, os.SEEK_END)
        ending = "\r\n"
        if size:
            handle.seek(0)
            first = handle.readline(io.DEFAULT_BUFFER_SIZE)
            existing_header = _read_record(first)
            # Older stream files can retain their schema when the book update ID
            # identifies a completed pair and its sample time is the availability.
            legacy_header = [name for name in fieldnames if name != "available_timestamp_ms"]
            if existing_header == legacy_header and all(
                type(row["book_update_id"]) is int
                and 0 <= row["book_update_id"] < 2**63
                and row["available_timestamp_ms"] == row["observed_timestamp_ms"]
                for row in rows
            ):
                fieldnames = legacy_header
                for row in rows:
                    del row["available_timestamp_ms"]
            if existing_header != fieldnames:
                raise ValueError(
                    f"CSV schema mismatch for {target}; use a new file or migrate the existing dataset"
                )
            ending = _check_tail(handle, size, first, existing_header)

        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator=ending)
        if not size:
            writer.writeheader()
        writer.writerows(rows)
        handle.write(output.getvalue().encode("utf-8"))
        handle.flush()
        _check_target(handle, target)

    return len(rows)
