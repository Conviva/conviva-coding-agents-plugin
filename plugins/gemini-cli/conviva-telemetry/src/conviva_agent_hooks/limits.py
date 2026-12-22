"""Keeping a hook inside the time its agent allows (action item 41).

Agents kill a hook that overruns, 5 to 15 seconds as our manifests ask, and
1.5 seconds for a plugin's Claude Code ``SessionEnd``. A killed hook loses
everything it had worked out. So each hook stops itself first: what it has so
far is spooled, and its event stays in the journal for the flusher, which has
all the time it needs (:mod:`.journal`).
"""

import signal
import threading
from contextlib import contextmanager

#: Under the usual shortest limit in our manifests (5 s), leaving room for Python to
#: start and for what was finished to be written.
HOOK_SECONDS = 3.5

#: Events whose agent allows less than that.
#: Codex clamps these two to 3 s whatever the manifest asks, and warns.
_SHORTER = {
    ("claude-code", "SessionEnd"): 1.0,
    ("codex", "Interrupt"): 2.0,
    ("codex", "SessionEnd"): 2.0,
}

#: After that, for writing down what was finished. Anything here can wait for
#: another hook's lock, so it needs a limit as much as the work itself.
CLEANUP_SECONDS = 0.6
_SHORTER_CLEANUP = {("claude-code", "SessionEnd"): 0.2}

#: And for a last try at the spool, without the part that waits for others.
LAST_TRY_SECONDS = 0.1


class HookTimeout(BaseException):
    """Raised inside a hook that is out of time.

    Not an ``Exception``: the many best-effort handlers along the way would
    swallow it and carry on.
    """


def seconds_for(agent, event):
    return _SHORTER.get((agent, event), HOOK_SECONDS)


def cleanup_seconds_for(agent, event, elapsed):
    """What is left of the hook's time ``elapsed`` seconds in, plus the cleanup's."""
    extra = _SHORTER_CLEANUP.get((agent, event), CLEANUP_SECONDS)
    return max(seconds_for(agent, event) - elapsed, 0) + extra


def cancel():
    if hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread():
        signal.setitimer(signal.ITIMER_REAL, 0)


@contextmanager
def time_limit(seconds):
    """Raise :class:`HookTimeout` in this block after ``seconds``.

    Does nothing where signals are not available (Windows, other threads).
    """
    if (
        not hasattr(signal, "setitimer")
        or threading.current_thread() is not threading.main_thread()
    ):
        yield
        return

    def expired(signum, frame):
        raise HookTimeout()

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
