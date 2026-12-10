"""Cross-process exclusive file lock for JSON state read-modify-write cycles.

Locks a sidecar ``<name>.lock`` file — never the data file itself — so the
atomic ``os.replace`` in :mod:`ts4k.state._io` still works on Windows, where
a locked or open target can't be replaced.

``msvcrt.locking`` on Windows, ``fcntl.flock`` on POSIX.  Both conflict
between separate opens in the same process too, so the lock also serializes
threads (each acquisition opens its own descriptor).  Not reentrant: never
nest two locks on the same path.
"""

from __future__ import annotations

import functools
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]
    import fcntl

F = TypeVar("F", bound=Callable[..., Any])

DEFAULT_TIMEOUT = 10.0
_POLL = 0.005


def lock_path(path: Path) -> Path:
    """Return the sidecar lock file guarding *path*."""
    return path.with_name(path.name + ".lock")


def _try_lock(fd: int) -> bool:
    try:
        if msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    if msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path, timeout: float = DEFAULT_TIMEOUT) -> Iterator[None]:
    """Hold an exclusive lock on *path*'s sidecar for the ``with`` body.

    Raises :class:`TimeoutError` if the lock isn't acquired within *timeout*
    seconds.
    """
    lp = lock_path(path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lp, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock on {path}")
            time.sleep(_POLL)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def locked(path_of: Callable[[], Path]) -> Callable[[F], F]:
    """Decorate a read-modify-write function to run under :func:`file_lock`.

    *path_of* is evaluated per call (e.g. ``lambda: _SOURCES_FILE``) so the
    lock follows the module's current path global, which tests and
    :class:`ts4k.state.StateContext` repoint at runtime.
    """
    def deco(fn: F) -> F:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with file_lock(path_of()):
                return fn(*args, **kwargs)
        return wrapper  # type: ignore[return-value]
    return deco
