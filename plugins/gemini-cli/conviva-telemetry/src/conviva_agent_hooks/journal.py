"""Every hook event on disk until it has been dealt with (action items 39, 40).

A hook writes its event here before touching it and removes it when done, so
whatever stops it in between, the event is still there: a bug in an adapter, the
agent killing the hook, a machine going down. The hook wrapper writes here too
when Python is missing or will not start. The flusher then plays the events
back through the same adapters, at the time they happened.

* An event an adapter failed on is tried again once the plugin's version
  changes; the same code would only fail the same way.
* One that was cut short, or that Python never saw, is tried at once.

**This is the one place unredacted content is kept.** It is the raw payload:
prompts, tool input and output. So files are readable by the owner only, are
normally gone within milliseconds, never outlive :data:`MAX_AGE_SECONDS`, and
are not written at all when content capture is off or ``journal`` is false.
"""

import json
import os
import re
import time

from . import quarantine

DIRECTORY = "journal"
SUFFIX = ".json"
#: Written by ``scripts/conviva-hook``, which cannot build JSON:
#: ``<unix seconds>-<pid>.<agent>.<event>.raw`` holding just the payload.
RAW_SUFFIX = ".raw"
_RAW_NAME = re.compile(r"^(\d{9,11})-\d+\.([a-z-]+)\.([A-Za-z]+)\.raw$")

MAX_AGE_SECONDS = 7 * 24 * 3600
MAX_BYTES = 64 * 1024 * 1024
MAX_ATTEMPTS = 3

#: An event without an outcome may simply still be being handled.
IN_PROGRESS_SECONDS = 60


def directory(config):
    return os.path.join(config.state_dir, DIRECTORY)


def enabled(config):
    return bool(getattr(config, "journal", True) and config.capture_content)


def _write(path, entry):
    temp = path + ".tmp"
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(entry, stream)
    os.replace(temp, path)


def begin(config, agent, event, payload):
    """Keep one event. Returns a handle for :func:`done` / :func:`failed`."""
    if not enabled(config):
        return None
    stamp = time.time_ns()
    path = os.path.join(directory(config), "%d-%d%s" % (stamp, os.getpid(), SUFFIX))
    entry = {"id": _entry_id(path), "agent": agent, "event": event, "at": stamp,
             "pid": os.getpid(), "payload": payload}
    try:
        os.makedirs(directory(config), mode=0o700, exist_ok=True)
        _write(path, entry)
    except (OSError, ValueError, TypeError):
        return None
    return path, entry


def _entry_id(path):
    """Names one event, the same each time it is handled."""
    return os.path.splitext(os.path.basename(path))[0]


def done(kept):
    if kept:
        _remove(kept[0])


def failed(kept, version, reason):
    """The event was not dealt with; leave it for :func:`replay`."""
    if not kept:
        return
    path, entry = kept
    try:
        _write(path, dict(entry, failed_version=version, reason=reason,
                          attempts=int(entry.get("attempts") or 0)))
    except (OSError, ValueError, TypeError):
        pass


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _load(path):
    """The entry in ``path``, or ``None`` if it cannot be used."""
    name = os.path.basename(path)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict):
        return None
    if name.endswith(RAW_SUFFIX):
        match = _RAW_NAME.match(name)
        if not match:
            return None
        return {"agent": match.group(2), "event": match.group(3), "payload": loaded,
                "at": int(match.group(1)) * 1_000_000_000, "reason": "no_python"}
    if not isinstance(loaded.get("payload"), dict) or not isinstance(loaded.get("at"), int):
        return None
    return loaded


def paths(config):
    """Every kept event, oldest first."""
    folder = directory(config)
    try:
        names = [n for n in os.listdir(folder) if n.endswith((SUFFIX, RAW_SUFFIX))]
    except OSError:
        return []

    def when(name):
        digits = re.match(r"\d+", name)
        number = int(digits.group(0)) if digits else 0
        return (number * 1_000_000_000 if name.endswith(RAW_SUFFIX) else number, name)

    return [os.path.join(folder, name) for name in sorted(names, key=when)]


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def tidy(config, now=None):
    """Drop what is too old or too much, counting it as lost events."""
    now = time.time() if now is None else now
    kept = paths(config)
    total = sum(_size(path) for path in kept)
    lost = 0
    for path in kept:
        try:
            age = now - os.path.getmtime(path)
        except OSError:
            continue
        if age > MAX_AGE_SECONDS or total > MAX_BYTES:
            total -= _size(path)
            _remove(path)
            lost += 1
    quarantine.count(config, "journal_dropped_events", lost)
    try:
        for name in os.listdir(directory(config)):
            path = os.path.join(directory(config), name)
            if name.endswith(".tmp") and now - os.path.getmtime(path) > 3600:
                _remove(path)
    except OSError:
        pass


def _alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def _due(entry, version, now):
    if int(entry.get("attempts") or 0) >= MAX_ATTEMPTS:
        return False
    reason = entry.get("reason")
    if reason == "error":
        return entry.get("failed_version") != version
    if reason:
        return True
    # Nothing recorded: killed outright, or still running.
    return now - entry["at"] / 1e9 > IN_PROGRESS_SECONDS or not _alive(entry.get("pid"))


def replay(config, version, handle, deadline, logger=None, now=None):
    """Play back every event that is due, through ``handle(entry)``.

    ``handle`` raises if the event still cannot be dealt with. Returns how many
    were. The attempt is written down first, so an event that takes the flusher
    down with it is not tried for ever.
    """
    now = time.time() if now is None else now
    tidy(config, now)
    played = 0
    for path in paths(config):
        if time.time() > deadline:
            break
        entry = _load(path)
        if entry is None:
            if not path.endswith(SUFFIX) or now * 1e9 - _stamp(path) > IN_PROGRESS_SECONDS * 1e9:
                _remove(path)
                quarantine.count(config, "journal_dropped_events", 1)
            continue
        if not _due(entry, version, now):
            continue
        target = path
        if path.endswith(RAW_SUFFIX):
            target = path[: -len(RAW_SUFFIX)] + SUFFIX
            target = os.path.join(directory(config), "%d-%s" % (
                entry["at"], os.path.basename(target).replace(".", "-", 2)))
        entry.setdefault("id", _entry_id(target))
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        try:
            _write(target, entry)
            if target != path:
                _remove(path)
        except (OSError, ValueError, TypeError):
            continue
        try:
            handle(entry)
        except Exception as exc:
            if logger:
                logger.warn("could not replay %s/%s: %r" % (
                    entry.get("agent"), entry.get("event"), exc))
            failed((target, entry), version, "error")
            continue
        _remove(target)
        played += 1
    if played and logger:
        logger.debug("replayed %d event(s)" % played)
    return played


def _stamp(path):
    digits = re.match(r"\d+", os.path.basename(path))
    return int(digits.group(0)) if digits else 0


def summary(config):
    kept = paths(config)
    return {
        "events": len(kept),
        "bytes": sum(_size(path) for path in kept),
        "dropped_events": int(
            quarantine.read_ledger(config).get("journal_dropped_events") or 0
        ),
    }
