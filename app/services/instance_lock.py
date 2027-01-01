"""OS-level single-instance lock for the bot process."""

from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO


def acquire_instance_lock(path: Path) -> BinaryIO:
    """Acquire an exclusive OS lock on path and record the owner PID.

    The operating system releases the lock automatically when the process exits
    or crashes, so a stale lock file never blocks the next start.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(f"Another bot instance is already using {path.parent}") from exc
    try:
        record = f"{os.getpid()}\n".encode("ascii").ljust(32, b" ")
        handle.seek(0)
        handle.write(record[:32])
        handle.flush()
    except OSError:
        release_instance_lock(handle)
        raise
    return handle


def release_instance_lock(handle: BinaryIO | None) -> None:
    if handle is None:
        return
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()
