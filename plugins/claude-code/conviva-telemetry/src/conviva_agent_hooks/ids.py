"""Deterministic trace and span ids.

Every hook invocation is a **separate process**. A tool span started in one
process has to name a parent span created in another, and the session root span
has to be nameable by a hook that has never seen the state file.

Random ids would force all of that through shared state, which then becomes a
correctness dependency: lose the state file mid-session and every later span
either re-parents to nothing or joins a brand new trace.

So ids are derived instead. Both are a keyed hash of identifiers the agent
itself already guarantees are unique and that every hook payload carries — the
session id, the turn id, the tool-use id. Any process can recompute any id it
needs from the payload in front of it, with no I/O and no coordination. State
is then only an optimization (it holds start timestamps, which genuinely cannot
be derived), and losing it degrades timings rather than breaking the tree.

The domain-separation strings below are part of the wire contract in the sense
that changing one re-parents spans; treat them as frozen.
"""

import hashlib

TRACE_ID_BYTES = 16
SPAN_ID_BYTES = 8

_INVALID_TRACE_ID = b"\x00" * TRACE_ID_BYTES
_INVALID_SPAN_ID = b"\x00" * SPAN_ID_BYTES

#: Bumping this re-keys every id, which starts a fresh trace for any session
#: already in flight. Only bump on an intentional, breaking id change.
_SALT = "conviva-agent-hooks/v1"


def _digest(domain: str, parts, size: int) -> bytes:
    hasher = hashlib.sha256()
    hasher.update(_SALT.encode("utf-8"))
    hasher.update(b"\x1f")
    hasher.update(domain.encode("utf-8"))
    for part in parts:
        hasher.update(b"\x1f")
        hasher.update(str(part).encode("utf-8", "replace"))
    return hasher.digest()[:size]


def _trace(parts) -> bytes:
    value = _digest("trace", parts, TRACE_ID_BYTES)
    # An all-zero id is invalid per the spec and would be dropped by collectors.
    return value if value != _INVALID_TRACE_ID else b"\x00" * 15 + b"\x01"


def _segment_parts(session_key, segment):
    # Segment 0 keeps the ids every earlier release derived, so sessions
    # already in flight across an upgrade are not split.
    return (session_key,) if not segment else (session_key, "segment", int(segment))


def trace_id(session_key: str, segment: int = 0) -> bytes:
    """Trace for session-scoped spans — the session span and anything that
    arrives with no turn open.

    ``segment`` counts how many times this session was recovered as abandoned
    and then picked up again (a resumed session keeps its id). Each part gets
    its own session span, so the resumed one cannot collide with the one
    already emitted.
    """
    return _trace(_segment_parts(session_key, segment))


def turn_trace_id(session_key: str, turn_key: str) -> bytes:
    """Trace for one turn, of which the turn span is the root.

    A turn is the largest unit of work that is *guaranteed to finish*: it ends
    when the agent stops replying, seconds to minutes after it began. A session
    ends when the user closes the window, which may be hours later or never —
    so a trace rooted at the session is a trace whose root usually has not
    arrived, and a consumer that waits for a root to assemble a trace shows
    nothing at all. Rooting each turn keeps every trace completable.
    """
    return _trace((session_key, "turn", turn_key))


def harness_trace_id(session_key: str, start_key: str) -> bytes:
    """Trace for what was installed at one start of the session.

    Not the session's own trace, whose root may be hours away or never come.
    """
    return _trace((session_key, "harness", start_key))


def span_id(session_key: str, domain: str, *parts) -> bytes:
    """An 8-byte span id for ``domain`` within ``session_key``.

    ``domain`` separates the namespaces ("session", "turn", "tool", ...) so a
    turn keyed ``"7"`` and a tool keyed ``"7"`` cannot collide.
    """
    value = _digest("span/" + domain, (session_key,) + parts, SPAN_ID_BYTES)
    return value if value != _INVALID_SPAN_ID else b"\x00" * 7 + b"\x01"


def session_span_id(session_key: str, segment: int = 0) -> bytes:
    """Root span of the session. Derivable from the session id alone."""
    if segment:
        return span_id(session_key, "session", "segment", int(segment))
    return span_id(session_key, "session")


def turn_span_id(session_key: str, turn_key: str) -> bytes:
    return span_id(session_key, "turn", turn_key)


def tool_span_id(session_key: str, tool_key: str) -> bytes:
    return span_id(session_key, "tool", tool_key)


def llm_span_id(session_key: str, call_key: str) -> bytes:
    return span_id(session_key, "llm", call_key)


def subagent_span_id(session_key: str, agent_key: str) -> bytes:
    return span_id(session_key, "subagent", agent_key)


def hexify(raw: bytes) -> str:
    return raw.hex()
