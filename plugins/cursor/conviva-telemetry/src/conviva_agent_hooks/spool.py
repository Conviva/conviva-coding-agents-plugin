"""The on-disk span queue that keeps hooks off the network.

A hook runs in front of a tool call the user is waiting on. Doing an HTTPS
round-trip there would add the collector's latency to every single tool
invocation, and a collector having a bad day would turn into the agent having a
bad day.

So finished spans are appended here as NDJSON — one ``write()`` of a few
hundred bytes, opened ``O_APPEND`` so concurrent hook processes interleave
whole lines rather than corrupting each other — and a detached flusher
(:mod:`.flush`) drains them out of band.

Bytes on disk, not objects in memory: the process that writes a span is almost
never the process that exports it.
"""

import json
import os
import time

from . import locks
from .locks import fcntl

SPOOL_SUFFIX = ".ndjson"

#: Past this, the flusher starts dropping the oldest spans (``spoolMaxMb``).
#: Meant to hold at least a week without a connection (action item 42), while
#: not filling the user's disk if there never is one again.
MAX_SPOOL_BYTES = 256 * 1024 * 1024

#: Spans are queued as JSON, so the byte ids have to be hex on the way through.
_BYTE_FIELDS = ("trace_id", "span_id", "parent_span_id")


def _encode(span):
    encoded = dict(span)
    for field in _BYTE_FIELDS:
        value = encoded.get(field)
        if isinstance(value, (bytes, bytearray)):
            encoded[field] = bytes(value).hex()
    return encoded


def _decode(span):
    decoded = dict(span)
    for field in _BYTE_FIELDS:
        value = decoded.get(field)
        if isinstance(value, str):
            try:
                decoded[field] = bytes.fromhex(value)
            except ValueError:
                return None
    return decoded


def path_for(config, session_key, agent=None):
    """One file per agent and session, so a batch never mixes two agents.

    The flusher routes and labels a whole file by its agent.
    """
    from .state import file_stem

    return os.path.join(config.spool_dir, file_stem(session_key, agent) + SPOOL_SUFFIX)


def append(config, session_key, spans, agent=None):
    """Queue finished spans. Returns the number of lines now in the file."""
    if not spans:
        return 0
    path = path_for(config, session_key, agent)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = "".join(
        json.dumps(_encode(span), separators=(",", ":")) + "\n" for span in spans
    )
    _append_bytes(path, payload.encode("utf-8"))
    return len(spans)


def _append_bytes(path, data):
    """Add whole lines to a spool file that a flusher may be taking away.

    A flusher claims a file by renaming it, reads it and deletes it. A writer
    that had it open by then would add its lines to a file already read. The
    lock makes the two take turns, and a writer whose file is gone by the time
    it gets the lock starts again with a new one.
    """
    while True:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_EX)
                if not locks.same_file(handle, path):
                    continue
            while data:
                data = data[os.write(handle, data):]
            return
        finally:
            os.close(handle)


def write_spans(path, spans):
    """Replace ``path`` with exactly ``spans``, atomically."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp-%d" % os.getpid()
    with open(temp, "w", encoding="utf-8") as handle:
        for span in spans:
            handle.write(json.dumps(_encode(span), separators=(",", ":")) + "\n")
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def list_files(config):
    """Every spool file currently awaiting export, oldest first."""
    directory = config.spool_dir
    try:
        names = [n for n in os.listdir(directory) if n.endswith(SPOOL_SUFFIX)]
    except OSError:
        return []
    paths = [os.path.join(directory, name) for name in names]
    paths.sort(key=lambda p: _mtime(p))
    return paths


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def total_bytes(config):
    return sum(_size(path) for path in list_files(config))


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def pending_bytes(config, session_key, agent=None):
    return _size(path_for(config, session_key, agent))


#: Touched every time a flusher runs. The spool file's own mtime cannot answer
#: "how long since we last exported" — appending a span resets it, so a busy
#: session would look permanently fresh and never trigger a mid-session flush.
FLUSH_MARKER = "last-flush"


def _marker_path(config):
    return os.path.join(config.state_dir, FLUSH_MARKER)


def mark_flushed(config):
    path = _marker_path(config)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError:
        pass


def seconds_since_flush(config):
    """How long since any flusher last ran, or a large number if never."""
    stamp = _mtime(_marker_path(config))
    if not stamp:
        # Never flushed. Treat as overdue so the first batch leaves promptly
        # rather than waiting for the session to end.
        return float("inf")
    return time.time() - stamp


#: When a flusher was first started that has not been seen to run since.
SPAWN_MARKER = "last-spawn"

#: A flusher that cannot get the lock leaves no trace, but the one holding it
#: runs at most two minutes.
STUCK_AFTER_SECONDS = 150.0


def mark_spawned(config):
    path = os.path.join(config.state_dir, SPAWN_MARKER)
    if _mtime(path) > _mtime(_marker_path(config)):
        return  # an earlier one has not run yet; keep its time
    try:
        os.makedirs(config.state_dir, exist_ok=True)
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError:
        pass


def flusher_stuck(config):
    """Whether flushers get started on this machine but never run."""
    spawned = _mtime(os.path.join(config.state_dir, SPAWN_MARKER))
    return bool(
        spawned
        and spawned > _mtime(_marker_path(config))
        and time.time() - spawned > STUCK_AFTER_SECONDS
    )


def claim(path):
    """Rename a spool file aside so a flusher owns it exclusively.

    Renaming rather than reading-then-truncating is what makes concurrent
    flushers safe and makes a crashed flusher recoverable: the claimed file is
    still on disk under a ``.claimed`` name and gets picked up next time.
    """
    claimed = "%s.%d.claimed" % (path, os.getpid())
    try:
        os.rename(path, claimed)
    except OSError:
        return None
    return claimed


def read_spans(path):
    """Decode a claimed spool file, skipping any line that got mangled."""
    spans = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            if fcntl is not None:
                # Let a hook that was already writing finish; see _append_bytes.
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    decoded = _decode(json.loads(line))
                except ValueError:
                    continue
                if decoded is not None:
                    spans.append(decoded)
    except OSError:
        return []
    return spans


def list_claimed(config, older_than=300.0):
    """Claimed files a previous flusher abandoned, ready to be retried."""
    directory = config.spool_dir
    cutoff = time.time() - older_than
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [
        os.path.join(directory, name)
        for name in names
        if name.endswith(".claimed") and _mtime(os.path.join(directory, name)) < cutoff
    ]


def discard(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def original_path(claimed):
    """Undo :func:`claim`'s ``<spool>.<pid>.claimed`` renaming."""
    base = claimed[: -len(".claimed")] if claimed.endswith(".claimed") else claimed
    stem, _, tail = base.rpartition(".")
    return stem if (stem and tail.isdigit()) else base


def restore(path):
    """Put a claimed file back for a later attempt after a failed export."""
    original = original_path(path)
    try:
        # Another flusher may have created a fresh spool at the original name
        # in the meantime, so append rather than clobber.
        if os.path.exists(original):
            with open(path, "r", encoding="utf-8") as source:
                data = source.read()
            _append_bytes(original, data.encode("utf-8"))
            discard(path)
        else:
            os.rename(path, original)
    except OSError:
        pass


def enforce_cap(config, max_bytes=None):
    """Drop the oldest spans once the queue exceeds ``max_bytes``.

    Returns how many files lost spans. A file is trimmed rather than deleted
    when that is enough: one long session's week of spans is one file.
    """
    if max_bytes is None:
        max_bytes = getattr(config, "spool_max_bytes", None) or MAX_SPOOL_BYTES
    paths = list_files(config)
    excess = sum(_size(path) for path in paths) - max_bytes
    shortened = 0
    for path in paths:
        if excess <= 0:
            break
        claimed = claim(path)
        if claimed is None:
            continue
        size = _size(claimed)
        spans = read_spans(claimed)
        kept = [] if size <= excess else _newest(spans, size - excess)
        lost = len(spans) - len(kept)
        if kept:
            write_spans(claimed, kept)
            excess -= size - _size(claimed)
            restore(claimed)
        else:
            discard(claimed)
            excess -= size
        shortened += 1
        _note_lost(config, spans[:lost])
    return shortened


def _newest(spans, max_bytes):
    """The spans at the end of the list that fit in ``max_bytes``."""
    total = 0
    for index in range(len(spans) - 1, -1, -1):
        total += len(json.dumps(_encode(spans[index]), separators=(",", ":")).encode("utf-8")) + 1
        if total > max_bytes:
            return spans[index + 1:]
    return spans


def _note_lost(config, spans):
    """Count evicted spans for the machine, and for the session they were from."""
    if not spans:
        return
    # Counted where the heartbeat (F1) reads every other loss from.
    from . import quarantine, semconv, state

    quarantine.count(config, "spool_dropped_spans", len(spans))
    attributes = spans[0].get("attributes") or {}
    session_key = attributes.get("session.id")
    agent = attributes.get(semconv.HOOK_ADAPTER) or attributes.get(semconv.AGENT)
    if not session_key or not os.path.exists(state.path_for(config, session_key, agent)):
        return

    def mutate(current):
        dropped = current.setdefault("counts", {}).setdefault("dropped", {})
        dropped["spool_full"] = dropped.get("spool_full", 0) + len(spans)

    try:
        state.update(config, session_key, mutate, agent=agent)
    except OSError:
        pass


def oldest_unix(config):
    """When the span that has waited longest was written, or ``None``."""
    for path in list_files(config):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                span = json.loads(handle.readline())
            return int(span["end_time_unix_nano"]) / 1e9
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None
