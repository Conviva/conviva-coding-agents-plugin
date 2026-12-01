"""The adapter contract.

An adapter owns exactly one thing: turning one agent's hook payload into calls
on a :class:`~conviva_agent_hooks.recorder.Recorder`. It builds no spans, knows
no attribute names beyond the ones its agent supplies, and never touches the
network.

That boundary is what keeps four agents from becoming four telemetry
implementations, and it is why the per-agent files below read as tables of
"this field goes there" rather than as instrumentation code.
"""

import hashlib
import json
import re


class Adapter(object):
    #: Value of the ``agent.name`` attribute, and the name used on the
    #: command line: ``conviva-agent-hook <name> [event]``.
    name = "unknown"

    #: Payload keys to try, in order, when deriving the session key. The first
    #: non-empty one wins.
    session_keys = ("session_id",)

    def session_key(self, payload):
        for key in self.session_keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        # A session we cannot name still produces a valid, if lonely, trace.
        return "unknown-session"

    def event_name(self, payload):
        return payload.get("hook_event_name")

    def cwd(self, payload):
        return payload.get("cwd") or None

    #: Executable names to trace the agent's version back from, and the npm
    #: package names that count as the agent's own ``package.json``. See
    #: :mod:`..versions`.
    executables = ()
    npm_packages = ()

    def agent_version(self, payload):
        """The agent's version when the hook payload states it."""
        return None

    def agent_version_from_files(self, payload):
        """The running agent's version from a file it writes, or ``None``."""
        return None

    def has_handler(self, event):
        """Would :meth:`handle` do anything for ``event``?

        Used to check the shipped manifests against the adapters: subscribing
        to an event nobody implements costs a process spawn per occurrence and
        produces nothing.
        """
        return bool(event) and getattr(self, "on_" + _snake(event), None) is not None

    def handle(self, event, payload, recorder):
        """Dispatch one hook event. Unknown events are ignored, not an error.

        Hook APIs gain events between releases; an adapter that raised on an
        unrecognized name would start failing the moment its agent shipped a
        new one.
        """
        method = getattr(self, "on_" + _snake(event), None) if event else None
        if method is None:
            return False
        method(payload, recorder)
        return True


def _snake(event):
    """``preToolUse``/``PreToolUse`` → ``pre_tool_use``.

    The second substitution is what keeps acronyms readable: Cursor's
    ``beforeMCPExecution`` becomes ``before_mcp_execution`` rather than
    ``before_m_c_p_execution``.
    """
    spaced = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", event)
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", spaced)
    return spaced.lower().replace("-", "_").replace(".", "_")


def digest_key(*parts):
    """A short stable key for agents that do not hand out tool-call ids.

    Gemini CLI and Cursor's shell hooks identify a call only by its arguments,
    so the key is a hash of those. Two *identical* calls inside one turn
    therefore collapse into one span — an accepted limitation, recorded here
    because it is invisible at the call site.
    """
    hasher = hashlib.sha256()
    for part in parts:
        if not isinstance(part, str):
            try:
                part = json.dumps(part, sort_keys=True, default=str)
            except (TypeError, ValueError):
                part = str(part)
        hasher.update(part.encode("utf-8", "replace"))
        hasher.update(b"\x1f")
    return hasher.hexdigest()[:16]


def text_of(value):
    """Best-effort string for a field an agent may send as text or as JSON."""
    if value is None or isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)[:100000]
    except (TypeError, ValueError):
        return str(value)
