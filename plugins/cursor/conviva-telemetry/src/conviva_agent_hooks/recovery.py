"""Recovering sessions that never ended (action item A4).

``SessionEnd`` is best-effort on every agent. A crash, a killed process, a
closed terminal or a laptop that goes to sleep ends the session without it,
and until this module existed whatever was still open — the session span, the
turn in flight, its tools and subagents — was never written. The state file
was simply deleted a week later.

The sweep looks for sessions with no hook for ``abandon_after_seconds`` and
emits what they left open, marked ``abandoned`` and ended at the last moment
the agent was seen doing anything (:meth:`Recorder.recover_if_idle`). It runs
from the flusher, which every active agent starts every few seconds, and from
``SessionStart``. It is cheap when there is nothing to do: one ``listdir`` and
one ``stat`` per session file.
"""

import os
import time

from . import config as config_module
from . import state


def sweep(config, logger, now=None, file_values=None):
    """Recover every idle session. Returns the number of spans spooled."""
    now = time.time() if now is None else now
    cutoff = now - config.abandon_after_seconds
    emitted = 0
    for path in state.list_paths(config):
        try:
            # The file is rewritten on every hook, so its mtime is a lock-free
            # first filter; the real test is repeated under the lock.
            if os.path.getmtime(path) >= cutoff:
                continue
        except OSError:
            continue
        snapshot = state.read_path(path)
        session_key = snapshot.get("session_key")
        if not session_key or path not in (
            state.path_for(config, session_key, snapshot.get("agent")),
            # Written before 1.5.1; the recorder adopts it.
            state.path_for(config, session_key),
        ):
            continue
        try:
            emitted += _recover(config, logger, session_key, snapshot, cutoff, file_values)
        except Exception as exc:  # one bad file must not stop the sweep
            logger.debug("could not recover %s: %s" % (session_key, exc))
    return emitted


def _recover(config, logger, session_key, snapshot, cutoff, file_values):
    from .recorder import Recorder

    agent = snapshot.get("agent") or "unknown"
    try:
        project_id = config_module.resolve_project_id(agent, file_values=file_values)
        config = config.with_project_id(project_id)
    except Exception:
        pass
    cached = (snapshot.get("adapter") or {}).get("agent_version")
    if not isinstance(cached, dict):
        cached = {}
    recorder = Recorder(
        config=config,
        agent=agent,
        session_key=session_key,
        logger=logger,
        agent_version=cached.get("version"),
        agent_version_source=cached.get("source"),
        spawn_flusher=False,
    )
    count = recorder.recover_if_idle(cutoff)
    if count:
        recorder.flush()
        logger.debug("recovered %d span(s) from abandoned session %s" % (count, session_key))
    return count
