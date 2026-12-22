"""Spans the gateway refused, kept until they can be delivered (action item C1).

A 400, 401 or 403 will be answered the same way however often the same bytes
are sent, so retrying them in the normal loop would wedge the spool. They used
to be deleted on the spot. But the usual causes are fixable — a wrong or
unentitled project id, a missing header, a gateway that has not yet been told
about a new customer — and deleting is the one way to make sure the data never
arrives once they are fixed.

So refused batches are moved here instead, each with a small record of why and
of what configuration refused it. The flusher retries one:

* at once, when the configuration that would send it now differs from the one
  that was refused (a new project id, endpoint or header), and
* otherwise on a backoff — an hour, doubling, at most a day — because an
  entitlement can be fixed on the gateway without anything changing here.

The quarantine is bounded. Past :data:`MAX_BYTES` the oldest batches go, and
what was dropped is counted in a ledger alongside spans the gateway accepted a
request for and then discarded (OTLP ``partialSuccess``), which it does not
identify and so can only be counted. :func:`summary` is what ``doctor`` and the
heartbeat report.
"""

import hashlib
import json
import os
import time

from . import locks, spool

DIRECTORY = "quarantine"
META_SUFFIX = ".meta.json"
LEDGER = "ledger.json"

#: Bounded so a project that is never fixed cannot fill the disk.
MAX_BYTES = 64 * 1024 * 1024

FIRST_RETRY_SECONDS = 3600.0
MAX_RETRY_SECONDS = 24 * 3600.0


def directory(config):
    return os.path.join(config.state_dir, DIRECTORY)


def fingerprint(config):
    """What decides whether the gateway accepts a batch, hashed.

    The URL, every header (the project id travels as one) and the CA bundle.
    Values are hashed rather than stored because headers can carry tokens.
    """
    material = json.dumps(
        [
            getattr(config, "traces_url", None),
            sorted((str(k).lower(), str(v)) for k, v in (config.headers or {}).items()),
            getattr(config, "ca_bundle", None),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _backoff(attempts):
    return min(FIRST_RETRY_SECONDS * (2 ** max(attempts - 1, 0)), MAX_RETRY_SECONDS)


def put(config, stem, spans, error, agent=None, attempts=1, now=None):
    """Keep ``spans`` that were refused with ``error``. Returns the batch path."""
    if not spans:
        return None
    now = time.time() if now is None else now
    folder = directory(config)
    os.makedirs(folder, exist_ok=True)
    name = "%s.%d.%d%s" % (stem, int(now * 1000), os.getpid(), spool.SPOOL_SUFFIX)
    path = os.path.join(folder, name)
    spool.write_spans(path, spans)
    _write_meta(
        path,
        {
            "status": getattr(error, "status", None),
            "reason": str(error)[:512],
            "agent": agent,
            "spans": len(spans),
            "fingerprint": fingerprint(config),
            "first_refused_unix": now,
            "last_refused_unix": now,
            "attempts": attempts,
            "next_retry_unix": now + _backoff(attempts),
        },
    )
    enforce_cap(config)
    return path


def _write_meta(batch_path, meta):
    temp = batch_path + META_SUFFIX + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(meta, handle)
    os.replace(temp, batch_path + META_SUFFIX)


def _read_meta(batch_path):
    try:
        with open(batch_path + META_SUFFIX, "r", encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def batches(config):
    """Quarantined batch paths, oldest first."""
    folder = directory(config)
    try:
        names = [n for n in os.listdir(folder) if n.endswith(spool.SPOOL_SUFFIX)]
    except OSError:
        return []
    paths = [os.path.join(folder, name) for name in names]
    paths.sort(key=lambda path: _read_meta(path).get("first_refused_unix") or 0)
    return paths


def remove(batch_path):
    for path in (batch_path, batch_path + META_SUFFIX):
        try:
            os.unlink(path)
        except OSError:
            pass


def due(config_for_agent, batch_path, now=None):
    """Whether a batch should be tried again now, and why."""
    now = time.time() if now is None else now
    meta = _read_meta(batch_path)
    try:
        current = fingerprint(config_for_agent(meta.get("agent")))
    except Exception:
        current = None
    if current and current != meta.get("fingerprint"):
        return "config_changed"
    if now >= (meta.get("next_retry_unix") or 0):
        return "backoff_elapsed"
    return None


def refused_again(config, batch_path, spans, error, now=None):
    """Record another refusal: keep only ``spans`` and push the next try out."""
    now = time.time() if now is None else now
    meta = _read_meta(batch_path)
    attempts = int(meta.get("attempts") or 0) + 1
    spool.write_spans(batch_path, spans)
    meta.update(
        {
            "status": getattr(error, "status", None),
            "reason": str(error)[:512],
            "spans": len(spans),
            "fingerprint": fingerprint(config),
            "last_refused_unix": now,
            "attempts": attempts,
            "next_retry_unix": now + _backoff(attempts),
        }
    )
    _write_meta(batch_path, meta)


def agent_of(batch_path):
    return _read_meta(batch_path).get("agent")


# --- the ledger: what could not be kept ----------------------------------------


def _ledger_path(config):
    return os.path.join(directory(config), LEDGER)


def read_ledger(config):
    try:
        with open(_ledger_path(config), "r", encoding="utf-8") as handle:
            ledger = json.load(handle)
    except (OSError, ValueError):
        ledger = {}
    return ledger if isinstance(ledger, dict) else {}


def count(config, key, amount):
    """Add ``amount`` to a ledger counter. Best effort, never raises."""
    if not amount:
        return
    try:
        with locks.held(_ledger_path(config) + ".lock"):
            ledger = read_ledger(config)
            ledger[key] = int(ledger.get(key) or 0) + int(amount)
            ledger["updated_unix"] = int(time.time())
            os.makedirs(directory(config), exist_ok=True)
            temp = _ledger_path(config) + ".tmp-%d" % os.getpid()
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(ledger, handle)
            os.replace(temp, _ledger_path(config))
    except (OSError, ValueError, TypeError):
        pass


def enforce_cap(config, max_bytes=MAX_BYTES):
    """Drop the oldest batches past ``max_bytes``, counting what went."""
    paths = batches(config)
    sizes = {path: _size(path) for path in paths}
    total = sum(sizes.values())
    for path in paths:
        if total <= max_bytes:
            break
        count(config, "dropped_spans", _read_meta(path).get("spans") or 0)
        remove(path)
        total -= sizes[path]


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def summary(config):
    """What is held and what was lost, for ``doctor`` and the heartbeat."""
    held = {"batches": 0, "spans": 0, "bytes": 0, "oldest_unix": None, "by_status": {}}
    for path in batches(config):
        meta = _read_meta(path)
        spans = int(meta.get("spans") or 0)
        held["batches"] += 1
        held["spans"] += spans
        held["bytes"] += _size(path)
        first = meta.get("first_refused_unix")
        if first and (held["oldest_unix"] is None or first < held["oldest_unix"]):
            held["oldest_unix"] = first
        status = str(meta.get("status") or "unknown")
        held["by_status"][status] = held["by_status"].get(status, 0) + spans
    ledger = read_ledger(config)
    held["dropped_spans"] = int(ledger.get("dropped_spans") or 0)
    held["partially_rejected_spans"] = int(ledger.get("partially_rejected_spans") or 0)
    held["spool_dropped_spans"] = int(ledger.get("spool_dropped_spans") or 0)
    return held
