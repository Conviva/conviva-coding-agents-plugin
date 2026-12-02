"""Per-session state shared between hook processes.

Span *ids* are derived rather than stored (see :mod:`.ids`), so the only things
that have to survive between hook invocations are the ones that genuinely
cannot be recomputed: start timestamps, the turn currently in flight, and a few
small caches (git metadata, the last model seen).

Concurrency is real here. Agents run tools in parallel, so several
``PreToolUse`` processes can land on the same file at once. Every mutation goes
through :func:`update`, which holds an exclusive ``flock`` for the whole
read-modify-write and then replaces the file atomically.
"""

import errno
import json
import os
import re
import tempfile
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

_UNSAFE = re.compile(r"[^A-Za-z0-9._\-]")

#: Sessions whose files outlive this are assumed abandoned (the agent was
#: killed before SessionEnd) and get swept by :func:`prune`.
STALE_AFTER_SECONDS = 7 * 24 * 60 * 60


def safe_name(session_key: str) -> str:
    """A filesystem-safe filename stem for an agent-supplied session id."""
    cleaned = _UNSAFE.sub("_", session_key or "unknown")
    if len(cleaned) > 96:
        # Keep a readable prefix, and a hash so distinct long ids stay distinct.
        import hashlib

        digest = hashlib.sha256(session_key.encode("utf-8", "replace")).hexdigest()[:16]
        cleaned = cleaned[:64] + "-" + digest
    return cleaned


def _empty():
    return {
        "session_key": None,
        "started_unix_nano": None,
        "agent": None,
        # turn_key -> start time. A turn is open until its stop event arrives.
        "turns": {},
        "current_turn": None,
        "turn_count": 0,
        # tool_use_id -> {"start": nanos, "name": str, "requested": nanos|None}
        "tools": {},
        "subagents": {},
        # Gemini's AfterModel fires per streaming chunk, so an LLM call is
        # accumulated here and only closed when the next one starts.
        "llm": None,
        "git": None,
        "model": None,
        "session_emitted": False,
    }


def list_paths(config):
    """Every session state file, without lock or temp files."""
    try:
        names = os.listdir(config.sessions_dir)
    except OSError:
        return []
    return [
        os.path.join(config.sessions_dir, name)
        for name in names
        if name.endswith(".json") and not name.startswith(".")
    ]


def read_path(path):
    """Read one state file by path, unlocked."""
    return _read_unlocked(path)


def path_for(config, session_key: str) -> str:
    return os.path.join(config.sessions_dir, safe_name(session_key) + ".json")


def _read_unlocked(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (FileNotFoundError, ValueError):
        return _empty()
    except OSError:
        return _empty()
    if not isinstance(loaded, dict):
        return _empty()
    base = _empty()
    base.update(loaded)
    return base


def read(config, session_key: str):
    """Read state without locking. For readers that tolerate a stale view."""
    return _read_unlocked(path_for(config, session_key))


def _atomic_write(path, data):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    handle, temp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def update(config, session_key: str, mutate, write_if_none=True):
    """Apply ``mutate(state)`` under an exclusive lock and persist the result.

    ``mutate`` may return a value; it is passed back to the caller alongside the
    new state, which is how callers retrieve things the mutation computed (a
    tool's start time, say) without a second read.

    With ``write_if_none=False`` a mutation that returns ``None`` is treated as
    a look and nothing is written, so ``updated_unix`` is left alone. The idle
    sweep depends on that: rewriting every file it inspects would stop any of
    them ever looking idle.
    """
    path = path_for(config, session_key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_path = path + ".lock"

    lock = None
    if fcntl is not None:
        try:
            lock = open(lock_path, "a+")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        except OSError:
            # An unlockable state dir is not worth failing a hook over; fall
            # back to unsynchronized access and accept the rare lost update.
            if lock is not None:
                lock.close()
            lock = None
    try:
        state = _read_unlocked(path)
        result = mutate(state)
        if result is None and not write_if_none:
            return state, None
        state["session_key"] = session_key
        state["updated_unix"] = int(time.time())
        _atomic_write(path, state)
        return state, result
    finally:
        if lock is not None:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            finally:
                lock.close()


def discard(config, session_key: str):
    """Remove a finished session's state and its lock file."""
    path = path_for(config, session_key)
    for candidate in (path, path + ".lock"):
        try:
            os.unlink(candidate)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                pass


def prune(config, older_than=STALE_AFTER_SECONDS):
    """Delete state for sessions that never reached SessionEnd.

    Agents get killed, machines get rebooted, and ``SessionEnd`` is best-effort
    on every one of the four. Without this the sessions directory grows forever.
    Anything still open in such a session has normally been emitted by
    :mod:`.recovery` long before this runs; what is left is its tombstone.
    """
    directory = config.sessions_dir
    cutoff = time.time() - older_than
    removed = 0
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    for name in names:
        candidate = os.path.join(directory, name)
        try:
            if os.path.getmtime(candidate) < cutoff:
                os.unlink(candidate)
                removed += 1
        except OSError:
            continue
    return removed
