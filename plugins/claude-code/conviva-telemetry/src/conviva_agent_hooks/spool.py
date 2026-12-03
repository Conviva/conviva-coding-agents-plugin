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

SPOOL_SUFFIX = ".ndjson"

#: Past this, the flusher starts dropping the oldest spool files. A collector
#: that has been unreachable for days should not fill the user's disk.
MAX_SPOOL_BYTES = 32 * 1024 * 1024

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


def path_for(config, session_key):
    from .state import safe_name

    return os.path.join(config.spool_dir, safe_name(session_key) + SPOOL_SUFFIX)


def append(config, session_key, spans):
    """Queue finished spans. Returns the number of lines now in the file."""
    if not spans:
        return 0
    path = path_for(config, session_key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = "".join(
        json.dumps(_encode(span), separators=(",", ":")) + "\n" for span in spans
    )
    # O_APPEND makes each write atomic up to PIPE_BUF-ish sizes on POSIX, which
    # is what keeps parallel PostToolUse hooks from shredding each other's lines.
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(handle, payload.encode("utf-8"))
    finally:
        os.close(handle)
    return len(spans)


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


def pending_bytes(config, session_key):
    return _size(path_for(config, session_key))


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
            handle = os.open(original, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(handle, data.encode("utf-8"))
            finally:
                os.close(handle)
            discard(path)
        else:
            os.rename(path, original)
    except OSError:
        pass


def enforce_cap(config, max_bytes=MAX_SPOOL_BYTES):
    """Drop the oldest spool files once the queue exceeds ``max_bytes``."""
    paths = list_files(config)
    total = sum(_size(path) for path in paths)
    dropped = 0
    lost = 0
    for path in paths:
        if total <= max_bytes:
            break
        size = _size(path)
        lost += _line_count(path)
        discard(path)
        total -= size
        dropped += 1
    if lost:
        # Counted where the heartbeat (F1) reads every other loss from.
        from . import quarantine

        quarantine.count(config, "spool_dropped_spans", lost)
    return dropped


def _line_count(path):
    try:
        with open(path, "rb") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return 0
