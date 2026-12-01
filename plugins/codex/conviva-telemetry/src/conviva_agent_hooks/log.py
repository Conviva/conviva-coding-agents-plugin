"""Diagnostics.

Hooks run with their stdout reserved for the agent's own protocol, so anything
we say goes to stderr (which every one of the three agents routes to a debug
log and nowhere else) and, when a state directory is known, to a rolling file
the user can actually find.
"""

import os
import sys
import time

LOG_LEVEL_ENV = "CONVIVA_TRACE_LOG_LEVEL"

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "error": 40, "none": 100}
_DEFAULT_LEVEL = "warn"

#: Stop the debug log from growing without bound. Rotated by truncation — these
#: are diagnostics, not an audit trail, so losing the oldest lines is fine.
MAX_LOG_BYTES = 1 << 20


def _threshold(level=None) -> int:
    raw = (level or os.environ.get(LOG_LEVEL_ENV) or _DEFAULT_LEVEL).strip().lower()
    return _LEVELS.get(raw, _LEVELS[_DEFAULT_LEVEL])


class Logger:
    """Writes to stderr and, if given one, to ``<state_dir>/conviva-hooks.log``."""

    def __init__(self, log_path=None, level=None):
        self.log_path = log_path
        self.threshold = _threshold(level)

    @classmethod
    def for_config(cls, config):
        # The level can come from the config file as well as the environment,
        # because the agent that is hardest to debug — Cursor, launched from a
        # GUI — is exactly the one that cannot see your shell's exports.
        return cls(config.log_path, getattr(config, "log_level", None))

    def _emit(self, level_name: str, level: int, message: str) -> None:
        if level < self.threshold:
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
        line = "[conviva-hooks] %sZ %-5s %s" % (stamp, level_name.upper(), message)
        try:
            print(line, file=sys.stderr)
        except Exception:
            pass
        if not self.log_path:
            return
        try:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            if os.path.exists(self.log_path) and os.path.getsize(self.log_path) > MAX_LOG_BYTES:
                os.remove(self.log_path)
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            # Diagnostics must never be the thing that takes a hook down.
            pass

    def debug(self, message: str) -> None:
        self._emit("debug", 10, message)

    def info(self, message: str) -> None:
        self._emit("info", 20, message)

    def warn(self, message: str) -> None:
        self._emit("warn", 30, message)

    def error(self, message: str) -> None:
        self._emit("error", 40, message)


#: Used before configuration is resolved (and therefore before a log path is known).
bootstrap = Logger()
