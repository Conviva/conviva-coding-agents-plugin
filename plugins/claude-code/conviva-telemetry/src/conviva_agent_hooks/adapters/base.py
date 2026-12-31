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
from types import MappingProxyType

from .. import recorder as recorder_module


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

    @staticmethod
    def open_turn_key(recorder):
        """The turn an event without a turn id belongs to.

        When none is open, a key of its own: a fixed fallback such as
        ``turn-1`` gives every such turn the same trace and span ids (item 4).
        """
        return (
            recorder.recall("turn_key")
            or recorder.open_turn()[0]
            or "turn-unmatched-%x" % recorder_module.now_nanos()
        )

    @staticmethod
    def new_turn_key(recorder):
        """A key for the turn a prompt without a turn id starts."""
        return "turn-%d-%x" % (recorder.open_turn()[1] + 1, recorder_module.now_nanos())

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

    #: Payload fields this adapter must never send, by event. They are dropped
    #: as soon as the payload is read, because the journal keeps it unredacted.
    #: ``keep()`` in the ``conviva-hook`` scripts skips the same events.
    private_fields = MappingProxyType({})

    def without_private_fields(self, event, payload):
        private = self.private_fields.get(event, ())
        return {key: value for key, value in payload.items() if key not in private}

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


def input_digest(tool_name, tool_input):
    """Identifies a call by what it does, for matching two hooks' views of it.

    One hook may give the input as an object and another as its JSON text, and
    a permission prompt may add a ``description`` for the person reading it.
    """
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            pass
    if isinstance(tool_input, dict):
        tool_input = {k: v for k, v in tool_input.items() if k != "description"}
    return digest_key(tool_name, tool_input)


def digest_key(*parts):
    """A short stable key for agents that do not hand out tool-call ids.

    Gemini CLI and Cursor's shell hooks identify a call only by its arguments,
    so the key is a hash of those. Two *identical* calls inside one turn share
    it; pass ``repeatable=True`` to the recorder, which then numbers them.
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
