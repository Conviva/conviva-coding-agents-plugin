"""Counters the hooks keep for the heartbeat (action items 41, 50).

One small file per agent, ``health/stats-<agent>.json``. Event counts only ever
grow, like the loss counters next to them on the heartbeat. Timings start over
with each heartbeat, so a slow day is not averaged away by a good month.
"""

import json
import os
import re

from . import locks

#: Upper bounds, in milliseconds, of the timing buckets.
BUCKETS = (10, 25, 50, 100, 250, 500, 1000, 2500, 5000)

#: Event names come from the agent. Anything odd or beyond this many is pooled.
MAX_EVENT_NAMES = 20
_EVENT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


def _path(config, agent):
    return os.path.join(config.state_dir, "health", "stats-%s.json" % agent)


def read(config, agent):
    try:
        with open(_path(config, agent), "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _change(config, agent, change):
    path = _path(config, agent)
    try:
        with locks.held(path + ".lock"):
            current = read(config, agent)
            change(current)
            temp = path + ".tmp-%d" % os.getpid()
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(current, handle)
            os.replace(temp, path)
    except (OSError, ValueError, TypeError):
        pass


def note_hook(config, agent, milliseconds, outcome=None, unhandled=None):
    """One hook ran. ``outcome`` is ``timeouts`` or ``failures`` if it did not finish."""

    def change(current):
        current["hooks"] = int(current.get("hooks") or 0) + 1
        timing = current.setdefault("timing", {"buckets": {}, "max": 0})
        bucket = next((str(b) for b in BUCKETS if milliseconds <= b), "more")
        timing["buckets"][bucket] = timing["buckets"].get(bucket, 0) + 1
        timing["max"] = max(timing.get("max") or 0, int(milliseconds))
        if outcome:
            current[outcome] = int(current.get(outcome) or 0) + 1
        if unhandled:
            names = current.setdefault("unhandled", {})
            name = unhandled if _EVENT_NAME.match(unhandled) else "other"
            if name not in names and len(names) >= MAX_EVENT_NAMES:
                name = "other"
            names[name] = names.get(name, 0) + 1

    _change(config, agent, change)


def percentile(timing, share):
    """The bucket bound ``share`` of the hooks stayed within, in milliseconds."""
    buckets = (timing or {}).get("buckets") or {}
    total = sum(buckets.values())
    if not total:
        return None
    seen = 0
    for bound in BUCKETS:
        seen += buckets.get(str(bound), 0)
        if seen >= total * share:
            return min(bound, timing.get("max") or bound)
    return timing.get("max")


def reset_timing(config, agent):
    _change(config, agent, lambda current: current.pop("timing", None))
