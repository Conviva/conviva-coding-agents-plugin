"""Advisory file locks shared by every hook process.

``flock`` locks a file, not a name. If the lock file is deleted while someone
waits for it, the waiter ends up holding a file nobody else will ever open and
the next process locks a new one, so both believe they are alone (action item
44). :func:`acquire` therefore checks, once it has the lock, that the name
still leads to the file it locked, and starts over if not.
"""

import os
import threading
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None


def same_file(handle, path):
    """Whether ``path`` still names the open file ``handle``."""
    try:
        there = os.stat(path)
    except OSError:
        return False
    here = os.fstat(handle)
    return (here.st_ino, here.st_dev) == (there.st_ino, there.st_dev)


def acquire(path):
    """Exclusive lock on ``path`` (created if needed), or ``None``.

    ``None`` means locking is not possible here. That is not worth failing a
    hook over: the caller goes on and accepts the rare lost update.
    """
    if fcntl is None:
        return None
    while True:
        handle = None
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError:
            if handle is not None:
                os.close(handle)
            return None
        except BaseException:
            # The hook ran out of time while waiting.
            if handle is not None:
                os.close(handle)
            raise
        if same_file(handle, path):
            return handle
        os.close(handle)


def release(handle):
    if handle is not None:
        # Closing the only descriptor gives the lock up.
        os.close(handle)


@contextmanager
def held(path):
    handle = acquire(path)
    try:
        yield handle
    finally:
        release(handle)


_mine = threading.local()


@contextmanager
def held_once(path):
    """Like :func:`held`, but free for a caller that already holds it.

    A repair runs an install, and both need the registry to themselves.
    """
    holding = _mine.__dict__.setdefault("paths", set())
    if path in holding:
        yield
        return
    with held(path):
        holding.add(path)
        try:
            yield
        finally:
            holding.discard(path)
