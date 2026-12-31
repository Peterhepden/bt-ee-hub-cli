"""Writing hubctl's own files (policy, known devices, snapshots, pinned certificates) safely."""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import sys
import time
from collections.abc import Iterator
from pathlib import Path

from hubctl.errors import HubctlError

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


def write_text(path: Path, text: str, *, private: bool = False) -> Path:
    """:func:`write_bytes` for text, as UTF-8."""
    return write_bytes(path, text.encode("utf-8"), private=private)


def write_bytes(path: Path, data: bytes, *, private: bool = False) -> Path:
    """Write ``path`` in one step: a crash, or two writers at once, never leaves half a file.

    ``private`` makes it readable only by its owner (mode 600; on Windows the
    folder's own permissions apply).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if not private and os.name != "nt":
            os.chmod(tmp, 0o644)
        _replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return path


def _replace(tmp: Path, path: Path, tries: int = 5) -> None:
    """Windows refuses to replace a file another program has open for a moment: try again briefly."""
    for attempt in range(tries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(0.1)


@contextlib.contextmanager
def locked(path: Path, *, wait: float = 5.0) -> Iterator[None]:
    """Keep ``path`` to ourselves while it is read, changed and written back.

    Of two programs that do this at once without it, the one that writes last undoes what the
    other changed. The lock is on ``.<name>.lock`` next to the file, which stays there, empty.
    The operating system holds it, so it ends with the program whatever happens to that.
    Whoever can't have it within ``wait`` seconds gets a one-line error.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(f".{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while not _lock(fd):
            if time.monotonic() >= deadline:
                raise HubctlError(f"another hubctl is changing {path.name}: try again in a moment")
            time.sleep(0.05)
        yield
    finally:
        if sys.platform == "win32":  # closing gives the lock up too, but Windows may take its time over it
            with contextlib.suppress(OSError):
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


def _lock(fd: int) -> bool:
    """Take the lock if nobody has it. False if somebody has."""
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        # Any other error: this folder has no locks (some network drives). Then go on without one.
        return exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)
    return True
