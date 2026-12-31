"""The span-building API the adapters drive.

Each adapter's job is to translate one agent's hook payload into calls on a
:class:`Recorder`. Everything downstream of that — the span tree, the attribute
vocabulary, timing, cost, spooling — happens here once, so that adding a fifth
agent is a translation layer and nothing else.

The span tree is the same on every agent, and there are two roots:

    turn                 one per user prompt → assistant stop; roots its trace
      llm                one per model call (only where hooks see it)
      tool               one per tool invocation
        subagent         one per delegated sub-agent

    session              one per agent session; its own single-span trace

The turn roots a trace rather than hanging off the session because a trace is
only assembled once its root arrives, and the session span is not written until
``sessionEnd`` — when the user closes the agent, which may be hours away or
never. See :func:`.ids.turn_trace_id`. Every span carries the session id
regardless, so a session is still queryable as a whole.

Spans are **closed-only**. A span is written when it ends, because a hook
process usually dies moments after it runs and there is nobody left to hold an
open span. The start timestamp comes from the state file that the opening hook
wrote; the parent id is derived (:mod:`.ids`) and needs no state at all. That
split is deliberate: losing state costs you durations, not the tree.
"""

import os
import re
import time
from contextlib import contextmanager

from . import gitinfo, host, ids, limits, pricing, redact, resource, semconv, spool, state


#: Inputs kept after a turn's first. They sit in the state file every hook
#: rewrites, so a turn that is fed in a loop must not grow it without limit.
MAX_LATER_INPUTS = 20

#: A stop hook this much later than the subagent's last recorded activity did
#: not run when the subagent stopped.
STALE_STOP_NANOS = 60 * 1_000_000_000

#: Ended turns remembered, so a late event does not reopen one.
MAX_CLOSED_TURNS = 8

#: Background subagents remembered per session.
MAX_BACKGROUND = 64

#: How long a hook may take to close a turn before another may try. Longer than
#: any hook is allowed to run.
CLOSING_NANOS = 10 * 1_000_000_000


#: The time an event being played back happened at, while it is.
_replay_time = None


def now_nanos():
    return _replay_time or time.time_ns()


@contextmanager
def at_time(nanos):
    """Run the block as if it were ``nanos``, for replaying an event."""
    global _replay_time
    previous, _replay_time = _replay_time, nanos
    try:
        yield
    finally:
        _replay_time = previous


def _touch(current, stamp):
    """Note that the agent did something at ``stamp``.

    A turn that is cut off never gets its closing hook, so the only honest end
    time it can be given later is the last moment anything was seen.
    """
    previous = current.get("last_activity_unix_nano") or 0
    current["last_activity_unix_nano"] = max(previous, stamp)
    # The first thing that happens after a permission prompt is the closest
    # stand-in for when it was answered, if the call never reports back.
    for record in (current.get("tools") or {}).values():
        requested = record.get("requested")
        if requested and not record.get("answered") and stamp > requested:
            record["answered"] = stamp


def _open_occurrence(current, base_key):
    """A key of its own for one more call that only ``base_key`` identifies.

    The first keeps ``base_key`` itself; the next in the same turn are
    ``base_key#2``, ``#3`` and so on.
    """
    seen = current.get("occurrences") or {}
    if "counts" not in seen or seen.get("turn") != current.get("current_turn"):
        # Counts are only needed while calls can repeat; keeping every turn's
        # would grow the file each hook rewrites.
        seen = {"turn": current.get("current_turn"), "counts": {}}
    number = seen["counts"].get(base_key, 0) + 1
    seen["counts"][base_key] = number
    current["occurrences"] = seen
    return base_key if number == 1 else "%s#%d" % (base_key, number)


def _oldest_occurrence(records, base_key):
    """The open call of ``base_key`` that started first, or ``None``."""
    matching = [k for k in records if k == base_key or k.startswith(base_key + "#")]
    return min(matching, key=lambda k: records[k].get("start") or 0) if matching else None


def _name_from_placeholder(tool_key):
    """``permission/shell`` → ``shell``: Codex's pre-``PreToolUse`` slot."""
    if isinstance(tool_key, str) and tool_key.startswith("permission/"):
        name, _, number = tool_key[len("permission/"):].rpartition("#")
        return (name if name and number.isdigit() else tool_key[len("permission/"):]) or "unknown"
    return "unknown"


def _turn_last_seen(record, turns, last_seen):
    """The latest an unfinished turn can have been going on.

    When the session was last active, or when the next turn started.
    """
    start = record.get("start") or 0
    later = [t["start"] for t in turns.values() if t and (t.get("start") or 0) > start]
    return max(min(later + ([last_seen] if last_seen else []), default=start), start) or None


def _subagent_last_seen(record, last_seen):
    """When a subagent that never reported its end was last known to be running.

    Its own last tool, or the end of the turn that was waiting for it. Not the
    session's last activity, which can be a day later (action item 23).
    """
    return record.get("seen") or record.get("turn_ended") or last_seen


def _note_subagent(current, attributes, stamp):
    """A tool ran inside a subagent, so the subagent was running."""
    agent_key = (attributes or {}).get(semconv.SUBAGENT_ID)
    record = (current.get("subagents") or {}).get(agent_key)
    if record:
        record["seen"] = max(record.get("seen") or 0, stamp)


def _has_open_work(session_state):
    """Whether a session holds anything that was never emitted."""
    return bool(
        session_state.get("started_unix_nano")
        or session_state.get("turns")
        or session_state.get("tools")
        or session_state.get("subagents")
        or session_state.get("llm")
    )


class Recorder(object):
    #: The journal's name for the event being handled, the same when it is played
    #: back. ``None`` when the journal is off, and then nothing is played back.
    event_id = None

    def __init__(
        self,
        config,
        agent,
        session_key,
        logger,
        agent_version=None,
        spawn_flusher=True,
        agent_version_source=None,
    ):
        self.config = config
        self.agent = agent
        self.session_key = session_key
        self.logger = logger
        self.agent_version = agent_version
        self.agent_version_source = agent_version_source
        #: Tests drive the spool directly and must not fork a process that
        #: tries to reach a real collector.
        self.spawn_flusher = spawn_flusher
        self._segment = None
        self._pending = []
        #: Set by spans that must leave now rather than at the next interval.
        self._urgent = False
        #: Events this process received and has not yet counted in state.
        self._uncounted = 0
        #: Playing back an event older than what the session has done since.
        #: It may add to the session but not change where it stands.
        self.late = False
        #: Application the hook ran in, when that is known, and how it is.
        self.host = None
        self.host_source = None
        state.adopt_legacy(config, session_key, agent)

    def sibling(self, session_key):
        """A recorder for another session of the same agent."""
        return Recorder(
            self.config, self.agent, session_key, self.logger,
            agent_version=self.agent_version,
            spawn_flusher=self.spawn_flusher,
            agent_version_source=self.agent_version_source,
        )

    # --- state ---------------------------------------------------------------

    def _read(self):
        return state.read(self.config, self.session_key, self.agent)

    def _update(self, mutate, write_if_none=True):
        def counted(current):
            result = mutate(current)
            if self._uncounted and (write_if_none or result is not None):
                # Along with the hook's own first write rather than one more.
                counts = current.setdefault("counts", {})
                counts["events"] = counts.get("events", 0) + self._uncounted
                self._uncounted = 0
            return result

        return state.update(
            self.config, self.session_key, counted, write_if_none=write_if_none, agent=self.agent
        )

    def count_event(self):
        """An event arrived for this session (action item 47)."""
        self._uncounted += 1

    def count_failure(self):
        def mutate(current):
            counts = current.setdefault("counts", {})
            counts["failed"] = counts.get("failed", 0) + 1

        self._update(mutate)

    def _count_spans(self):
        """Count what is about to be spooled, and say so on root spans.

        A backend can then compare what it stored for a session with what the
        session sent. On turns as well, since many sessions never send theirs.
        """
        amount = len(self._pending)
        # A hook that has written no state yet is counted by this very update.
        uncounted = self._uncounted

        def mutate(current):
            counts = current.setdefault("counts", {})
            counts["spans"] = counts.get("spans", 0) + amount
            return dict(counts)

        counts = self._update(mutate)[1]
        totals = {
            semconv.EVENTS_RECEIVED: counts.get("events", 0) + uncounted,
            semconv.SPANS_EMITTED: counts["spans"],
        }
        if counts.get("failed"):
            totals[semconv.EVENTS_FAILED] = counts["failed"]
        for reason, lost in (counts.get("dropped") or {}).items():
            totals[semconv.SPANS_DROPPED_PREFIX + reason] = lost
        for span in self._pending:
            if span["name"] in (semconv.SPAN_TURN, semconv.SPAN_SESSION):
                span["attributes"].update(totals)

    # --- session identity ----------------------------------------------------

    @property
    def segment(self):
        """Times this session was recovered as abandoned and then resumed."""
        if self._segment is None:
            try:
                value = self._read().get("session_segment")
                self._segment = int(value or 0)
            except (TypeError, ValueError):
                self._segment = 0
        return self._segment

    @property
    def trace_id(self):
        return ids.trace_id(self.session_key, self.segment)

    @property
    def session_span_id(self):
        return ids.session_span_id(self.session_key, self.segment)

    # --- attribute plumbing --------------------------------------------------

    def _common(self):
        name = self.host if self.config.name_from_host and self.host else self.agent
        attributes = {
            semconv.AGENT: name,
            semconv.FRAMEWORK: name,
            semconv.HOOK_ADAPTER: self.agent,
            semconv.PROJECT_ID_ATTRIBUTE: self.config.project_id,
        }
        # On every span, not just the root: the gateway routes on ``convID``,
        # and a span missing it can be accepted and then dropped on the
        # bad-events topic rather than reaching the project.
        for name in semconv.SESSION_ID_ATTRIBUTES:
            attributes[name] = self.session_key
        attributes[semconv.PLUGIN_VERSION] = resource.VERSION
        if self.agent_version:
            attributes[semconv.AGENT_VERSION] = self.agent_version
            if self.agent_version_source:
                attributes[semconv.AGENT_VERSION_SOURCE] = self.agent_version_source
        if self.host and self.host != self.agent:
            # Only when it is news: these hooks run inside another application.
            attributes[semconv.HOST_APPLICATION] = self.host
            attributes[semconv.DETECTION_SOURCE] = self.host_source
        if _replay_time:
            attributes[semconv.REPLAYED] = True
        if self.config.user_id:
            attributes[semconv.USER_ID] = self.config.user_id
            attributes[semconv.CVX_USER_ID] = self.config.user_id
            attributes[semconv.CVX_CLIENT_ID] = self.config.user_id
        return attributes

    def text_attribute(self, attributes, key, value):
        """Add captured content: scrubbed, truncated, and flagged if clipped.

        A no-op unless content capture was explicitly enabled — the default for
        somebody else's prompts and source files is not to ship them anywhere.
        """
        if not self.config.capture_content or value is None:
            return
        limit = self.config.max_attribute_chars
        structure, original_length = None, None
        if not isinstance(value, str):
            structure = value
        else:
            # Some agents hand over JSON as text. Cut and redact inside it, not
            # across it. Left exactly as it came when there is nothing to do.
            structure = redact.parse_structure(value)
            if structure is not None and not (limit and len(value) > limit):
                try:
                    if redact.scrub_structure(structure) == structure:
                        attributes[key] = value
                        for alias in semconv.content_aliases(key):
                            attributes.setdefault(alias, value)
                        return
                except RecursionError:
                    structure = None
        if structure is not None:
            try:
                clipped, original_length = redact.truncate_structure(
                    redact.scrub_structure(structure), limit
                )
            except (TypeError, ValueError, RecursionError):
                structure, value = None, str(value)
        if structure is None:
            value = redact.scrub(value)
            clipped, was_clipped = redact.truncate(value, limit)
            original_length = len(value) if was_clipped else None
        attributes[key] = clipped
        if original_length:
            attributes[key + semconv.TRUNCATED_SUFFIX] = True
            attributes[key + semconv.ORIGINAL_LENGTH_SUFFIX] = original_length
        # The same text under the names Lantern renders. Written here rather
        # than at each call site so no capture path can forget one.
        for alias in semconv.content_aliases(key):
            attributes.setdefault(alias, clipped)

    def _usage_attributes(self, attributes, model, usage, billable=None):
        """Token counts in both vocabularies, plus a derived cost when priced.

        ``billable`` is one request's usage as it is billed, where the agent
        counts differently from how :mod:`.pricing` does.
        """
        if not usage:
            return
        mapping = (
            ("input_tokens", semconv.LLM_PROMPT_TOKENS, semconv.GEN_AI_USAGE_INPUT_TOKENS),
            ("output_tokens", semconv.LLM_COMPLETION_TOKENS, semconv.GEN_AI_USAGE_OUTPUT_TOKENS),
            ("total_tokens", semconv.LLM_TOTAL_TOKENS, None),
            ("cache_read_tokens", semconv.LLM_CACHE_READ_TOKENS, None),
            ("reasoning_tokens", semconv.LLM_REASONING_TOKENS, None),
        )
        for source_key, conviva_key, otel_key in mapping:
            value = usage.get(source_key)
            if value is None:
                continue
            attributes[conviva_key] = int(value)
            if otel_key:
                attributes[otel_key] = int(value)
        if usage.get("cache_write_tokens") is not None:
            attributes["llm.cache_write_tokens"] = int(usage["cache_write_tokens"])
        if usage.get("cache_read_tokens") is not None:
            attributes[semconv.LLM_CACHE_HIT] = int(usage["cache_read_tokens"]) > 0

        cost, source = pricing.cost_usd(
            model, billable or usage, self.config.model_prices, one_request=billable is not None
        )
        if cost is not None:
            attributes[semconv.LLM_TOKEN_COST_USD] = cost
            # Without this a stale built-in price table is indistinguishable
            # from an operator-supplied one on the dashboard.
            attributes["cost.price_source"] = source

    # --- span construction ---------------------------------------------------

    def _span(
        self,
        name,
        span_id,
        parent_span_id,
        span_type,
        start_nanos,
        end_nanos=None,
        attributes=None,
        kind=semconv.SpanKind.INTERNAL,
        status_code=None,
        status_message=None,
        events=None,
        trace_id=None,
    ):
        end_nanos = end_nanos or now_nanos()
        if start_nanos is None:
            # The opening hook never ran, or its state was lost. A zero-length
            # span at the close time is still correctly placed in the tree, and
            # the flag below stops anyone reading the duration as real.
            start_nanos = end_nanos
            lost_start = True
        else:
            lost_start = False

        merged = self._common()
        merged[semconv.SPAN_TYPE] = span_type
        # Lantern classifies observations by this rather than by
        # ``conviva.span_type``; both are written so one payload satisfies both
        # consumers.
        merged[semconv.OPENINFERENCE_SPAN_KIND] = semconv.openinference_kind(name, span_type)
        if attributes:
            merged.update({k: v for k, v in attributes.items() if v is not None})
        if lost_start:
            merged["duration_unknown"] = True

        span = {
            "name": name,
            "trace_id": trace_id or self.trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "kind": kind,
            "start_time_unix_nano": int(start_nanos),
            "end_time_unix_nano": int(max(end_nanos, start_nanos)),
            "attributes": merged,
        }
        if status_code:
            span["status_code"] = status_code
            if status_message:
                span["status_message"] = status_message[:512]
        if events:
            span["events"] = events
        self._pending.append(span)
        return span

    def _turn_scope(self, session_state, turn_key=None):
        """``(trace_id, parent_span_id)`` for anything that belongs to a turn.

        Each turn is its own trace, rooted at the turn span — see
        :func:`.ids.turn_trace_id` for why the session is not the root.

        Codex and Cursor do not expose a turn boundary on every event, so a
        tool can legitimately arrive with no turn open. Those fall back to the
        session trace, which is the one place a late root is unavoidable.
        """
        current = turn_key or (session_state or {}).get("current_turn")
        if current:
            return (
                ids.turn_trace_id(self.session_key, current),
                ids.turn_span_id(self.session_key, current),
            )
        return self.trace_id, self.session_span_id

    @staticmethod
    def _turn_of(current, attributes=None):
        """The turn work belongs to: for a subagent's, the one that launched it.

        A background subagent outlives that turn, and by then the current turn
        is another one or none.
        """
        agent_key = (attributes or {}).get(semconv.SUBAGENT_ID)
        subagent = (current.get("subagents") or {}).get(agent_key) or {}
        return subagent.get("turn") or current.get("current_turn")

    def subagent_background(self, agent_key):
        """The turn will not wait for this subagent, nor end it when it ends."""

        def mutate(current):
            known = [key for key in current.get("background") or [] if key != agent_key]
            current["background"] = (known + [agent_key])[-MAX_BACKGROUND:]

        self._update(mutate)

    @staticmethod
    def _in_background(current, record):
        agent_key = (record.get("attributes") or {}).get(semconv.SUBAGENT_ID)
        return agent_key is not None and agent_key in (current.get("background") or ())

    def _turn_parent(self, session_state):
        """Back-compat shim for call sites that only need the parent."""
        return self._turn_scope(session_state)[1]

    # --- session -------------------------------------------------------------

    def session_start(self, attributes=None, cwd=None, source=None):
        """Record the session's start. The span itself is emitted at the end."""
        start = now_nanos()
        git = gitinfo.collect(cwd) if self.config.capture_git else {}

        def mutate(current):
            current["started_unix_nano"] = current.get("started_unix_nano") or start
            current["agent"] = self.agent
            current["cwd"] = cwd
            current["source"] = source
            current["git"] = git or current.get("git")
            current["session_attributes"] = dict(attributes or {})
            current["links"] = {
                key: value for key, value in (attributes or {}).items()
                if key in (semconv.SESSION_PARENT_ID, semconv.SESSION_RESUMED) and value
            }

        # A good moment to sweep abandoned sessions: once per session, off the
        # per-tool-call path. Before this session's own update, so that a
        # session resumed after a long idle is recovered and then continues as
        # a new segment instead of stretching one span across the gap.
        from . import recovery

        recovery.sweep(self.config, self.logger)
        # The flusher this session spawns sends a heartbeat (F1).
        from . import heartbeat

        heartbeat.request(self.config, self.agent)
        self._segment = None
        self._update(mutate)
        state.prune(self.config)
        # Last, so that a slow disk costs this and not the session.
        self._harness(cwd, source)

    def _harness(self, cwd, source):
        """Report what is installed around the model (CA-19)."""
        if not self.config.capture_harness or source == "compact":
            return  # after a compaction the same session just carries on
        if self.host and self.host != self.agent:
            return  # not the application whose files we would read
        from . import harness

        try:
            attributes = harness.collect(
                self.agent, cwd, max_chars=self.config.max_attribute_chars
            )
        except Exception as exc:
            self.logger.debug("could not read the harness: %r" % (exc,))
            return
        if not attributes:
            return
        attributes[semconv.SESSION_SOURCE] = source
        stamp = now_nanos()
        # The same when the event is played back, so it is not counted twice.
        key = self.event_id or str(stamp)
        self._span(
            name=semconv.SPAN_HARNESS,
            span_id=ids.span_id(self.session_key, "harness", key),
            parent_span_id=None,
            trace_id=ids.harness_trace_id(self.session_key, key),
            span_type=semconv.SpanType.CHAIN,
            start_nanos=stamp,
            end_nanos=stamp,
            attributes=attributes,
        )

    def session_end(self, attributes=None, reason=None, termination=None):
        """Emit the root span and retire the session's state."""
        session_state = self._read()

        if session_state.get("recovered_unix") and not session_state.get("started_unix_nano"):
            # Everything this session did was already emitted by recovery, and
            # nothing happened since. A second, empty session span would only
            # count the same session twice.
            self.flush(final=True)
            state.discard(self.config, self.session_key, self.agent)
            return

        # Tools still marked open at session end never got their closing hook —
        # the agent was interrupted or killed. Emit them so the work is not
        # invisible, flagged so nobody reads the duration as a real one.
        for tool_key, record in (session_state.get("tools") or {}).items():
            self._close_orphan_tool(tool_key, record, session_state)
        # Likewise subagents, ended when they were last seen active.
        last_seen = session_state.get("last_activity_unix_nano")
        for agent_key, record in (session_state.get("subagents") or {}).items():
            trace, parent = self._turn_scope(session_state, record.get("turn"))
            self._emit_unfinished_subagent(
                agent_key, record, _subagent_last_seen(record, last_seen), trace, parent
            )
        # And turns that never got their stop: the state goes away below, and
        # with it the last chance to send them. Why they stopped is not known,
        # so no termination reason is given.
        turns = session_state.get("turns") or {}
        for turn_key, record in turns.items():
            self._emit_turn(
                turn_key, record or {}, _turn_last_seen(record or {}, turns, last_seen),
                {semconv.END_INFERRED: True}, None, None,
            )

        merged = dict(attributes or {})
        merged.update(resource.process_attributes())
        self._emit_session(session_state, None, merged, reason, termination)
        self.flush(final=True)
        state.discard(self.config, self.session_key, self.agent)

    def _emit_session(self, session_state, end, attributes, reason, termination):
        merged = dict(session_state.get("session_attributes") or {})
        merged.update(attributes or {})
        merged[semconv.CHAIN_ITERATION_COUNT] = session_state.get("turn_count", 0)
        if reason:
            merged[semconv.SESSION_END_REASON] = reason
        if termination:
            merged[semconv.CHAIN_TERMINATION_REASON] = termination
        if session_state.get("cwd"):
            merged[semconv.CWD] = session_state["cwd"]
        if session_state.get("source"):
            merged[semconv.SESSION_SOURCE] = session_state["source"]
        if session_state.get("model"):
            merged[semconv.LLM_MODEL] = session_state["model"]
        merged.update(gitinfo.attributes(session_state.get("git")))
        if self.segment:
            merged["session.segment"] = self.segment
        return self._span(
            name=semconv.SPAN_SESSION,
            span_id=self.session_span_id,
            parent_span_id=None,
            span_type=semconv.SpanType.CHAIN,
            start_nanos=session_state.get("started_unix_nano"),
            end_nanos=end,
            attributes=merged,
            kind=semconv.SpanKind.SERVER,
        )

    def recover_if_idle(self, idle_before_unix):
        """Emit what an abandoned session left open (action item A4).

        Crashes, killed processes, closed windows and sleeping laptops all end
        a session without ``SessionEnd``, and until now its session span and
        any open turn, tool, subagent or model call were never written; state
        was pruned unsent a week later.

        One locked step takes a snapshot of the state and replaces it with a
        tombstone, so a hook arriving at the same moment either lands before
        (and the session is no longer idle) or after (and starts a new
        segment). Nothing is ever emitted twice. Everything is ended at the
        last moment the agent was seen doing anything.

        Returns the number of spans emitted.
        """

        def mutate(current):
            if (current.get("updated_unix") or 0) >= idle_before_unix:
                return None
            if not _has_open_work(current):
                return None
            snapshot = dict(current)
            keep = {
                key: current.get(key)
                for key in ("agent", "cwd", "source", "git", "model",
                            "session_attributes", "turn_count", "links", "closed_turns")
            }
            # The session span sent next reports the whole session's totals.
            keep["counts"] = current.get("counts") or {}
            adapter = dict(current.get("adapter") or {})
            adapter.pop("turn_key", None)
            current.clear()
            current.update(state._empty())
            current.update(keep)
            current["adapter"] = adapter
            current["session_segment"] = int(snapshot.get("session_segment") or 0) + 1
            current["recovered_unix"] = int(time.time())
            return snapshot

        _, snapshot = self._update(mutate, write_if_none=False)
        if not snapshot:
            return 0
        self._segment = int(snapshot.get("session_segment") or 0)
        before = len(self._pending)
        end = snapshot.get("last_activity_unix_nano") or (
            int(snapshot.get("updated_unix") or time.time()) * 1_000_000_000
        )
        inferred = {semconv.END_INFERRED: True}

        if snapshot.get("llm"):
            self._emit_llm(snapshot["llm"], snapshot, {"llm.orphan": True}, end)

        tools = dict(snapshot.get("tools") or {})
        subagents = dict(snapshot.get("subagents") or {})
        for turn_key, record in (snapshot.get("turns") or {}).items():
            trace, parent = self._turn_scope(snapshot, turn_key)
            for key in [k for k, t in tools.items() if t.get("turn") == turn_key]:
                self._emit_unfinished_tool(
                    key, tools.pop(key), end, trace, parent, outcome="abandoned"
                )
            for key in [k for k, a in subagents.items() if a.get("turn") == turn_key]:
                subagent = subagents.pop(key)
                self._emit_unfinished_subagent(
                    key, subagent, _subagent_last_seen(subagent, end), trace, parent
                )
            self._emit_turn(
                turn_key, record or {}, end, inferred, None,
                semconv.TerminationReason.ABANDONED,
            )
        # Work whose turn was already closed or never known: the session scope.
        for key, tool in tools.items():
            trace, parent = self._turn_scope(snapshot, tool.get("turn"))
            self._emit_unfinished_tool(key, tool, end, trace, parent, outcome="abandoned")
        for key, subagent in subagents.items():
            trace, parent = self._turn_scope(snapshot, subagent.get("turn"))
            self._emit_unfinished_subagent(
                key, subagent, _subagent_last_seen(subagent, end), trace, parent
            )

        if snapshot.get("started_unix_nano") or snapshot.get("turn_count"):
            self._emit_session(
                snapshot, end, inferred, "abandoned", semconv.TerminationReason.ABANDONED
            )
        return len(self._pending) - before

    # --- turns ---------------------------------------------------------------

    def turn_start(self, turn_key, attributes=None, prompt=None, only_if_none_open=False):
        """Open a turn, or make an open one current again.

        With ``only_if_none_open`` it does nothing, and returns ``None``, when
        any turn is open or this one has ended. Checked under the lock, so of
        several hooks trying at once exactly one opens it.
        """
        start = now_nanos()

        def mutate(current):
            turns = current.setdefault("turns", {})
            if only_if_none_open and (
                current.get("current_turn") or turn_key in (current.get("closed_turns") or ())
            ):
                return None
            if self.late and turn_key in (current.get("closed_turns") or ()):
                return None  # already sent
            if turn_key not in turns:
                current["turn_count"] = current.get("turn_count", 0) + 1
                turns[turn_key] = {
                    "start": start,
                    "index": current["turn_count"],
                    # Repeated here because a session span may never be sent.
                    "attributes": dict(current.get("links") or {}, **(attributes or {})),
                }
            if not (self.late and current.get("current_turn")):
                current["current_turn"] = turn_key
            _touch(current, start)
            # A user prompt is the one reliable session-start signal on agents
            # whose SessionStart hook is unreliable or absent.
            current["started_unix_nano"] = current.get("started_unix_nano") or start
            return turns[turn_key]

        _, record = self._update(mutate)
        if record is None:
            return None
        if prompt is not None:
            # Stored rather than emitted: the prompt belongs on the turn span,
            # which does not exist until the turn closes.
            self._remember_prompt(turn_key, prompt)
        return record

    def _remember_prompt(self, turn_key, prompt):
        if not self.config.capture_content:
            return
        holder = {}
        self.text_attribute(holder, semconv.GEN_AI_PROMPT, prompt)

        def mutate(current):
            turn = (current.get("turns") or {}).get(turn_key)
            if turn is None:
                return
            attributes = turn.setdefault("attributes", {})
            if semconv.GEN_AI_PROMPT not in attributes:
                attributes.update(holder)
                return
            # More input for a turn already running, such as a subagent
            # reporting back. What the person asked stays the turn's prompt.
            later = attributes.setdefault(semconv.TURN_LATER_INPUTS, [])
            if len(later) < MAX_LATER_INPUTS:
                later.append(holder[semconv.GEN_AI_PROMPT])

        self._update(mutate)

    def turn_end(self, turn_key, attributes=None, completion=None, termination=None,
                 at_nanos=None, only_open=False):
        """Close a turn and emit its span.

        With ``only_open``, nothing is sent for a turn that is not open.
        """
        end = at_nanos or now_nanos()

        def mutate(current):
            turns = current.get("turns") or {}
            record = turns.pop(turn_key, None)
            closed = [key for key in current.get("closed_turns") or [] if key != turn_key]
            current["closed_turns"] = (closed + [turn_key])[-MAX_CLOSED_TURNS:]
            if current.get("current_turn") == turn_key:
                current["current_turn"] = None
            for agent_key, subagent in (current.get("subagents") or {}).items():
                if subagent.get("turn") == turn_key and agent_key not in (
                    current.get("background") or ()
                ):
                    subagent.setdefault("turn_ended", end)
            return record

        _, record = self._update(mutate)
        if only_open and record is None:
            return None  # another hook closed it first
        return self._emit_turn(turn_key, record or {}, end, attributes, completion, termination)

    def claim_turn(self, turn_key):
        """Whether the caller may close ``turn_key``; only one hook at a time may.

        A turn's end is worked out from several files before it is written. Two
        hooks that both see it (an interrupt and the prompt sent right after)
        would otherwise both report it. A claim lapses, so a hook that is
        killed does not keep the turn open.
        """
        now = time.time_ns()

        def mutate(current):
            record = (current.get("turns") or {}).get(turn_key)
            if record is None or now - (record.get("closing") or 0) < CLOSING_NANOS:
                return None
            record["closing"] = now
            return True

        return bool(self._update(mutate, write_if_none=False)[1])

    def unclaim_turn(self, turn_key):
        """Closing it failed; leave it to the next hook that finds it open."""

        def mutate(current):
            record = (current.get("turns") or {}).get(turn_key) or {}
            return record.pop("closing", None)

        self._update(mutate, write_if_none=False)

    def forget_turn_key(self, turn_key):
        """Drop the remembered turn, unless a newer one has taken its place."""

        def mutate(current):
            values = current.get("adapter") or {}
            return values.pop("turn_key") if values.get("turn_key") == turn_key else None

        self._update(mutate, write_if_none=False)

    def turn_cancel(self, turn_key, attributes=None,
                    termination=semconv.TerminationReason.USER_CANCELLED, at_nanos=None):
        """Close a turn that was stopped before it finished.

        ``at_nanos`` is when it was stopped, where a hook reports that. Without
        it the closing hook never came: the turn is only known to be over when
        the next prompt (or the session end) arrives. The turn, and every tool
        and subagent still open inside it, is closed at the last moment the
        agent was seen doing anything rather than now, which may be minutes
        later. Tools still waiting on approval were refused: answering No and
        pressing Esc at the prompt both end the turn this way. A turn that is
        no longer open has been reported, and is left alone.
        """
        if self.late and not at_nanos:
            return None  # that turn is newer than the event being played back
        fallback = now_nanos()

        def mutate(current):
            record = (current.get("turns") or {}).pop(turn_key, None)
            if record is None:
                return None
            if current.get("current_turn") == turn_key:
                current["current_turn"] = None
            tools = current.get("tools") or {}
            open_tools = {
                k: v for k, v in tools.items()
                if v.get("turn") == turn_key and not self._in_background(current, v)
            }
            for key in open_tools:
                tools.pop(key)
            subagents = current.get("subagents") or {}
            open_subagents = {
                k: v for k, v in subagents.items()
                if v.get("turn") == turn_key and k not in (current.get("background") or ())
            }
            for key in open_subagents:
                subagents.pop(key)
            return record, open_tools, open_subagents, current.get("last_activity_unix_nano")

        session_state, closed = self._update(mutate, write_if_none=False)
        if closed is None:
            return None
        record, open_tools, open_subagents, last_seen = closed
        end = at_nanos or last_seen or fallback
        if record.get("start") and end < record["start"]:
            end = record["start"]
        trace, parent = self._turn_scope(session_state, turn_key)

        for tool_key, tool in open_tools.items():
            tool_end = min(tool.get("answered") or end, end) if tool.get("requested") else end
            self._emit_unfinished_tool(
                tool_key, tool, tool_end, trace, parent,
                signal="unanswered" if tool.get("requested") else None,
            )

        for agent_key, subagent in open_subagents.items():
            self._emit_unfinished_subagent(agent_key, subagent, end, trace, parent)

        merged = dict(attributes or {})
        if not at_nanos:
            merged[semconv.END_INFERRED] = True
        return self._emit_turn(turn_key, record, end, merged, None, termination)

    def open_tools(self, turn_key=None):
        """Tools still open, optionally only those started in ``turn_key``."""
        current = self._read()
        return {
            key: dict(record)
            for key, record in (current.get("tools") or {}).items()
            if turn_key is None or (
                record.get("turn") in (turn_key, None)
                and not self._in_background(current, record)
            )
        }

    def close_refused_tools(self, refused, signal):
        """Close tool calls the user refused, which no hook reports.

        ``refused`` maps each tool key to when the refusal happened, or
        ``None`` to use the first event after the permission prompt, or failing
        that the hook that found the refusal. A refusal
        has no ``PostToolUse`` on Claude Code and no ``PreToolUse`` either on
        Codex, so without this the call stays open until the session ends and
        is then reported as abandoned rather than denied.
        """
        if not refused:
            return []

        found_at = now_nanos()

        def mutate(current):
            tools = current.get("tools") or {}
            return {key: tools.pop(key) for key in list(refused) if key in tools}

        session_state, popped = self._update(mutate)
        spans = []
        for tool_key, tool in popped.items():
            end = refused.get(tool_key) or tool.get("answered") or found_at
            trace, parent = self._turn_scope(session_state, tool.get("turn"))
            spans.append(
                self._emit_unfinished_tool(
                    tool_key, tool, end, trace, parent, signal=signal, refused=True
                )
            )
        return spans

    def _emit_unfinished_tool(
        self, tool_key, tool, end, trace, parent, signal=None, refused=None, outcome=None
    ):
        """A tool span closed by a later hook because its own never fired.

        A call that was waiting for approval counts as refused: answering No
        and stopping the turn at the prompt both end it that way. With
        ``outcome="abandoned"`` the agent itself went away, so nothing is
        assumed about what the user decided.
        """
        if refused is None:
            refused = (
                outcome is None and bool(tool.get("requested")) and not tool.get("approved")
            )
        merged = dict(tool.get("attributes") or {})
        name = tool.get("name") or _name_from_placeholder(tool_key)
        merged[semconv.TOOL_NAME] = name
        merged[semconv.GEN_AI_TOOL_NAME] = name
        merged[semconv.TOOL_USE_ID] = tool_key
        merged[semconv.GEN_AI_TOOL_CALL_ID] = tool_key
        merged[semconv.TOOL_OK] = False
        merged[semconv.LANTERN_TOOL_IS_ERROR] = True
        merged[semconv.END_INFERRED] = True
        start = tool.get("start") or tool.get("requested")
        if refused:
            merged[semconv.PERMISSION_DECISION] = "denied"
            merged[semconv.TOOL_FAILURE_TYPE] = "permission_denied"
            if signal:
                merged[semconv.PERMISSION_DECISION_SIGNAL] = signal
            merged.update(self._permission_wait(tool_key, tool, trace, end))
            message = "the user did not approve this tool call"
        elif outcome == "abandoned":
            merged[semconv.TOOL_FAILURE_TYPE] = "abandoned"
            message = "the agent stopped before this tool finished"
        else:
            if tool.get("approved"):
                merged[semconv.PERMISSION_DECISION] = "approved"
                merged.update(
                    self._permission_wait(tool_key, tool, trace, tool.get("answered"), True)
                )
            merged[semconv.TOOL_FAILURE_TYPE] = "user_cancelled"
            message = "turn was interrupted while the tool was running"
        return self._span(
            name=semconv.SPAN_TOOL,
            span_id=ids.tool_span_id(self.session_key, tool_key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.TOOL,
            start_nanos=start,
            end_nanos=end,
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
            status_code=semconv.StatusCode.ERROR,
            status_message=message,
        )

    def _emit_unfinished_subagent(self, agent_key, subagent, end, trace, parent):
        merged = dict(subagent.get("attributes") or {})
        merged[semconv.SUBAGENT_ID] = agent_key
        merged[semconv.SUBAGENT_TYPE] = subagent.get("type") or "unknown"
        merged[semconv.SUBAGENT_STATUS] = "cancelled"
        merged[semconv.END_INFERRED] = True
        if subagent.get("parent_tool"):
            merged[semconv.GEN_AI_TOOL_CALL_ID] = subagent["parent_tool"]
            parent = ids.tool_span_id(self.session_key, subagent["parent_tool"])
        return self._span(
            name=semconv.SPAN_SUBAGENT,
            span_id=ids.subagent_span_id(self.session_key, agent_key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.CHAIN,
            start_nanos=subagent.get("start"),
            end_nanos=end,
            attributes=merged,
            status_code=semconv.StatusCode.ERROR,
        )

    def _emit_turn(self, turn_key, record, end, attributes, completion, termination):
        merged = dict(record.get("attributes") or {})
        merged.update(attributes or {})
        merged[semconv.TURN_ID] = turn_key
        if record.get("index"):
            merged[semconv.TURN_INDEX] = record["index"]
        if termination:
            merged[semconv.CHAIN_TERMINATION_REASON] = termination
        if completion is not None:
            self.text_attribute(merged, semconv.GEN_AI_COMPLETION, completion)

        return self._span(
            name=semconv.SPAN_TURN,
            span_id=ids.turn_span_id(self.session_key, turn_key),
            # The root of its own trace. Parenting it to the session span
            # instead would make every trace depend on a span that is only
            # emitted when the user closes the agent.
            parent_span_id=None,
            trace_id=ids.turn_trace_id(self.session_key, turn_key),
            span_type=semconv.SpanType.CHAIN,
            start_nanos=record.get("start"),
            end_nanos=end,
            attributes=merged,
        )

    def prompt_event(self, turn_key, prompt, attributes=None):
        """Send a prompt as it is submitted, apart from its turn.

        A turn span is only written when the turn is seen to end. Where that
        never happens the prompt was lost with it. This is a span of its own,
        never an early copy of the turn: the backend keeps one span per id and
        start time, and would drop the later copy, which has the answer.
        """
        stamp = now_nanos()
        merged = dict(attributes or {})
        merged["event"] = semconv.SPAN_USER_PROMPT
        merged[semconv.TURN_ID] = turn_key
        if prompt is not None:
            self.text_attribute(merged, semconv.GEN_AI_PROMPT, prompt)
        self._urgent = True
        return self._span(
            name=semconv.SPAN_USER_PROMPT,
            span_id=ids.span_id(
                self.session_key, "event", semconv.SPAN_USER_PROMPT, turn_key, str(stamp)
            ),
            parent_span_id=ids.turn_span_id(self.session_key, turn_key),
            trace_id=ids.turn_trace_id(self.session_key, turn_key),
            span_type=semconv.SpanType.CHAIN,
            start_nanos=stamp,
            end_nanos=stamp,
            attributes=merged,
        )

    def turn_infer(self, turn_key, attributes=None, prompt=None):
        """Open a turn whose opening hook was never seen.

        Does nothing while another turn is open (the agent may just label its
        events inconsistently) or for a turn that already ended (a late tool
        event must not send it twice). An inferred turn that gives way to a new
        one is closed here, since nothing else will.
        Returns whether the turn was opened.
        """
        session_state = self._read()
        current = session_state.get("current_turn")
        if current == turn_key or turn_key in (session_state.get("closed_turns") or ()):
            return False
        if current:
            record = (session_state.get("turns") or {}).get(current) or {}
            if not (record.get("attributes") or {}).get(semconv.TURN_START_INFERRED):
                return False
            self.turn_end(
                current,
                attributes={semconv.END_INFERRED: True},
                at_nanos=session_state.get("last_activity_unix_nano"),
                only_open=True,
            )
        merged = dict(attributes or {})
        merged[semconv.TURN_START_INFERRED] = True
        return self.turn_start(
            turn_key, attributes=merged, prompt=prompt, only_if_none_open=True
        ) is not None

    # --- tools ---------------------------------------------------------------

    def waiting_tool(self, tool_name, match_key, exact_only=False):
        """The open tool a permission prompt without a call id is about.

        The newest one with the same name and input; failing that (a hook may
        have rewritten the input) the only one open with that name, unless
        ``exact_only``. ``None`` when it cannot be told.
        """
        named = {
            key: record
            for key, record in self.open_tools().items()
            if record.get("name") == tool_name and not record.get("requested")
        }
        exact = [key for key, record in named.items() if record.get("match") == match_key]
        if exact:
            return max(exact, key=lambda key: named[key].get("start") or 0)
        if exact_only:
            return None
        return next(iter(named)) if len(named) == 1 else None

    def annotate_tool(self, tool_name, match_key, attributes):
        """Add what another hook knows to the open call it is also about.

        Cursor names the MCP server only on its MCP hooks, not on the generic
        tool hook for the same call (action item 32). The generic one may call
        the tool ``MCP:search`` where the other says ``search``. The input has
        to be the same; only where a hook gave none is the one open call with
        that name taken.
        """

        def mutate(current):
            tools = {
                key: record for key, record in (current.get("tools") or {}).items()
                if "/" not in key and not record.get("paired")
                and re.split(r"[:/]|__", record.get("name") or "")[-1] == tool_name
            }
            exact = [k for k, record in tools.items()
                     if match_key and record.get("match") == match_key]
            unknown = [k for k, record in tools.items() if not (match_key and record.get("match"))]
            chosen = exact[-1] if exact else unknown[0] if len(unknown) == 1 else None
            if chosen is None:
                return None
            tools[chosen].setdefault("attributes", {}).update(attributes)
            # Taken, so an identical call running beside it finds its own.
            tools[chosen]["paired"] = True
            return chosen

        return self._update(mutate, write_if_none=False)[1]

    def pair_shell(self, command):
        """The open generic call that is running ``command``, or ``None``.

        For Cursor's shell hooks, which report a call the generic tool hooks
        already did. Each call is given out once, oldest first.
        """

        def mutate(current):
            same = {
                key: record for key, record in (current.get("tools") or {}).items()
                if "/" not in key and not record.get("paired")
                and (record.get("attributes") or {}).get(semconv.SHELL_COMMAND) == command
            }
            if not same:
                return None
            chosen = min(same, key=lambda key: same[key].get("start") or 0)
            same[chosen]["paired"] = True
            return chosen

        return self._update(mutate, write_if_none=False)[1]

    def permission_approved(self, tool_keys):
        """The user said yes to these, though nothing since says they finished."""

        def mutate(current):
            tools = current.get("tools") or {}
            marked = [key for key in tool_keys if (tools.get(key) or {}).get("requested")]
            for key in marked:
                tools[key]["approved"] = True
            return marked or None

        self._update(mutate, write_if_none=False)

    def _permission_wait(self, tool_key, record, trace, answered, inferred=False):
        """A span for the time a call waited on a person (action item 29).

        Returns the attributes for the call itself.
        """
        requested = record.get("requested")
        if not requested or not answered or answered <= requested:
            return {}
        attributes = {semconv.PERMISSION_WAIT_MS: int((answered - requested) / 1_000_000)}
        if inferred:
            attributes[semconv.PERMISSION_WAIT_INFERRED] = True
        name = record.get("name") or _name_from_placeholder(tool_key)
        self._span(
            name=semconv.SPAN_PERMISSION_WAIT,
            span_id=ids.span_id(self.session_key, "permission", tool_key),
            parent_span_id=ids.tool_span_id(self.session_key, tool_key),
            trace_id=trace,
            span_type=semconv.SpanType.CHAIN,
            start_nanos=requested,
            end_nanos=answered,
            attributes=dict(
                attributes,
                **{"event": semconv.SPAN_PERMISSION_WAIT, semconv.TOOL_NAME: name,
                   semconv.TOOL_USE_ID: tool_key}
            ),
        )
        return attributes

    def permission_requested(self, tool_key, match_key=None, repeatable=False):
        """Mark the instant a tool started waiting on a human (matrix item 31).

        Nothing reports the wait directly; it is the gap between this and the
        tool actually starting, which is why the timestamp has to be parked in
        state by whichever hook sees the prompt.
        """
        requested = now_nanos()

        def mutate(current):
            tools = current.setdefault("tools", {})
            key = _open_occurrence(current, tool_key) if repeatable else tool_key
            record = tools.setdefault(key, {})
            record["requested"] = requested
            record.pop("answered", None)
            if match_key:
                record.setdefault("match", match_key)
            # Codex parks the wait before the tool exists; without the turn a
            # refusal could not be put back inside it.
            record.setdefault("turn", current.get("current_turn"))
            _touch(current, requested)

        self._update(mutate)

    def tool_start(
        self, tool_key, tool_name, attributes=None, tool_input=None, permission_key=None,
        repeatable=False, match_key=None,
    ):
        """Note that a tool started.

        ``repeatable`` is for agents that give a call no id, where ``tool_key``
        is derived from its arguments and identical calls share it. Each start
        then opens its own span, and :meth:`tool_end` closes the oldest.
        ``match_key`` lets :meth:`waiting_tool` find the call by its input.
        """
        start = now_nanos()
        stored = dict(attributes or {})
        if tool_input is not None:
            self.text_attribute(stored, semconv.TOOL_INPUT, tool_input)

        def mutate(current):
            tools = current.setdefault("tools", {})
            key = _open_occurrence(current, tool_key) if repeatable else tool_key
            record = tools.setdefault(key, {})
            record["start"] = start
            record["name"] = tool_name
            record["attributes"] = stored
            record["turn"] = self._turn_of(current, stored)
            if match_key:
                record["match"] = match_key
            _touch(current, start)
            _note_subagent(current, stored, start)
            if permission_key and permission_key != tool_key:
                # Codex's PermissionRequest carries no tool_use_id, so the wait
                # is parked under a name-based key and adopted here, once the
                # real id finally shows up on PreToolUse.
                # The one with this input, else the one that has waited longest.
                waits = {
                    k: t for k, t in tools.items()
                    if k == permission_key or k.startswith(permission_key + "#")
                }
                same = {k: t for k, t in waits.items() if match_key and t.get("match") == match_key}
                adopted = _oldest_occurrence(same or waits, permission_key)
                placeholder = tools.pop(adopted, None)
                if placeholder and placeholder.get("requested"):
                    record["requested"] = placeholder["requested"]
            return record

        _, record = self._update(mutate)
        return record

    def tool_end(
        self,
        tool_key,
        tool_name=None,
        attributes=None,
        tool_output=None,
        ok=True,
        error=None,
        failure_type=None,
        repeatable=False,
        reported_ms=None,
        at_nanos=None,
    ):
        """Close a tool call and emit its span.

        ``reported_ms`` is the agent's own measure of how long the tool ran,
        without any wait for approval. ``at_nanos`` is when it ended, for a
        result that is only written down later.
        """
        end = at_nanos or now_nanos()

        def mutate(current):
            _touch(current, end)
            _note_subagent(current, attributes, end)
            tools = current.get("tools") or {}
            key = tool_key
            if repeatable:
                # With none open its start was never seen: still a call of its
                # own, so it must not reuse an id already sent.
                key = _oldest_occurrence(tools, tool_key) or _open_occurrence(current, tool_key)
            return key, tools.pop(key, None)

        session_state, (tool_key, record) = self._update(mutate)
        record = record or {}

        name = tool_name or record.get("name") or "unknown"
        merged = dict(record.get("attributes") or {})
        merged.update(attributes or {})
        merged[semconv.TOOL_NAME] = name
        merged[semconv.GEN_AI_TOOL_NAME] = name
        merged[semconv.TOOL_USE_ID] = tool_key
        merged[semconv.GEN_AI_TOOL_CALL_ID] = tool_key
        merged[semconv.TOOL_OK] = bool(ok)
        merged[semconv.LANTERN_TOOL_IS_ERROR] = not ok
        if error:
            self.text_attribute(merged, semconv.TOOL_ERROR, error)
            if not self.config.capture_content:
                # Even with content off, that a tool failed is operational data
                # rather than user content, so the type survives.
                merged[semconv.TOOL_ERROR] = "[redacted]"
        if failure_type:
            merged[semconv.TOOL_FAILURE_TYPE] = failure_type
        if tool_output is not None:
            self.text_attribute(merged, semconv.TOOL_OUTPUT, tool_output)

        if isinstance(reported_ms, (int, float)) and not isinstance(reported_ms, bool):
            merged["tool.reported_duration_ms"] = int(reported_ms)
        else:
            reported_ms = None
        start = record.get("start")
        trace, parent = self._turn_scope(
            session_state, record.get("turn") or self._turn_of(session_state, merged)
        )
        if record.get("requested"):
            inferred = False
            if failure_type == "permission_denied":
                answered = end
            elif start and start > record["requested"]:
                answered = start
            elif reported_ms is not None:
                answered = end - int(reported_ms * 1_000_000)
            else:
                answered, inferred = record.get("answered"), True
            merged.update(self._permission_wait(
                tool_key, dict(record, name=name), trace, answered, inferred
            ))
            if failure_type != "permission_denied":
                merged.setdefault(semconv.PERMISSION_DECISION, "approved")

        return self._span(
            name=semconv.SPAN_TOOL,
            span_id=ids.tool_span_id(self.session_key, tool_key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.TOOL,
            start_nanos=start,
            end_nanos=end,
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
            status_code=None if ok else semconv.StatusCode.ERROR,
            status_message=None if ok else (str(error) if error else "tool failed"),
        )

    def _close_orphan_tool(self, tool_key, record, session_state):
        merged = dict(record.get("attributes") or {})
        merged[semconv.TOOL_NAME] = record.get("name") or "unknown"
        merged[semconv.TOOL_USE_ID] = tool_key
        merged[semconv.TOOL_OK] = False
        merged[semconv.TOOL_FAILURE_TYPE] = "abandoned"
        merged[semconv.BACKFILLED] = True
        trace, parent = self._turn_scope(session_state, record.get("turn"))
        self._span(
            name=semconv.SPAN_TOOL,
            span_id=ids.tool_span_id(self.session_key, tool_key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.TOOL,
            start_nanos=record.get("start"),
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
            status_code=semconv.StatusCode.ERROR,
            status_message="no completion hook fired for this tool",
        )

    # --- LLM calls -----------------------------------------------------------

    def llm_start(self, call_key, model=None, attributes=None, prompt=None):
        """Open an LLM span, closing any previous one first.

        Only Gemini CLI's ``BeforeModel``/``AfterModel`` actually wrap the model
        call, so on the other three this is driven from whatever proxy signal
        the adapter has.
        """
        start = now_nanos()
        stored = dict(attributes or {})
        if prompt is not None:
            self.text_attribute(stored, semconv.GEN_AI_PROMPT, prompt)

        previous = self.llm_close()

        def mutate(current):
            current["llm"] = {
                "key": call_key,
                "start": start,
                "model": model,
                "attributes": stored,
                "turn": current.get("current_turn"),
                "usage": {},
                "chunks": 0,
            }
            if model:
                current["model"] = model

        self._update(mutate)
        return previous

    def llm_chunk(self, model=None, usage=None, finish_reason=None, completion=None):
        """Fold one streaming response event into the open LLM call.

        Gemini's ``AfterModel`` fires per chunk. Creating a span per event would
        produce hundreds of one-millisecond spans per turn, so events accumulate
        and the span closes lazily.
        """

        def mutate(current):
            record = current.get("llm")
            if not record:
                return False
            record["chunks"] = record.get("chunks", 0) + 1
            record["end"] = now_nanos()
            if model:
                record["model"] = model
                current["model"] = model
            if finish_reason:
                record["finish_reason"] = finish_reason
            if usage:
                # Providers resend cumulative totals per chunk rather than
                # deltas, so the last value wins instead of summing.
                for key, value in usage.items():
                    if value is not None:
                        record.setdefault("usage", {})[key] = value
            if completion is not None and self.config.capture_content:
                record["completion"] = (record.get("completion") or "") + str(completion)
            return True

        _, found = self._update(mutate)
        return found

    def llm_close(self, attributes=None):
        """Emit the open LLM span, if there is one. Idempotent."""

        def mutate(current):
            record = current.pop("llm", None)
            current["llm"] = None
            return record

        session_state, record = self._update(mutate)
        if not record:
            return None
        return self._emit_llm(record, session_state, attributes)

    def _emit_llm(self, record, session_state, attributes=None, end=None):
        merged = dict(record.get("attributes") or {})
        merged.update(attributes or {})
        model = record.get("model")
        if model:
            merged[semconv.LLM_MODEL] = model
            merged[semconv.LLM_MODEL_NAME] = model
            merged[semconv.GEN_AI_REQUEST_MODEL] = model
            merged[semconv.GEN_AI_RESPONSE_MODEL] = model
        merged[semconv.GEN_AI_OPERATION_NAME] = "chat"
        merged[semconv.GEN_AI_SYSTEM] = self.agent
        if record.get("finish_reason"):
            merged[semconv.LLM_FINISH_REASON] = record["finish_reason"]
            merged[semconv.GEN_AI_RESPONSE_FINISH_REASONS] = [record["finish_reason"]]
        if record.get("chunks"):
            merged["llm.chunks"] = record["chunks"]
        if record.get("completion"):
            self.text_attribute(merged, semconv.GEN_AI_COMPLETION, record["completion"])
        # Only Gemini CLI has hooks around the request, so only it gets here.
        self._usage_attributes(
            merged, model, record.get("usage"), pricing.gemini_billable(record.get("usage"))
        )

        trace, parent = self._turn_scope(session_state, record.get("turn"))
        return self._span(
            name=semconv.SPAN_LLM,
            span_id=ids.llm_span_id(self.session_key, record.get("key") or "0"),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.LLM,
            start_nanos=record.get("start"),
            end_nanos=record.get("end") or end,
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
        )

    def record_usage(
        self, model, usage, call_key, attributes=None, parent_tool_key=None, at_nanos=None
    ):
        """Emit a complete LLM span from usage discovered after the fact.

        This is the Claude Code path: usage is not in any hook payload, it is
        read back out of the transcript once the turn stops (matrix items
        18/19). The span is marked backfilled because its boundaries come from
        the surrounding turn, not from observing the call.
        """
        if not usage:
            return None
        session_state = self._read()
        merged = dict(attributes or {})
        merged[semconv.BACKFILLED] = True
        if model:
            merged[semconv.LLM_MODEL] = model
            merged[semconv.LLM_MODEL_NAME] = model
            merged[semconv.GEN_AI_RESPONSE_MODEL] = model
        merged[semconv.GEN_AI_OPERATION_NAME] = "chat"
        merged[semconv.GEN_AI_SYSTEM] = self.agent
        self._usage_attributes(merged, model, usage)

        trace, turn_parent = self._turn_scope(
            session_state, self._turn_of(session_state, merged)
        )
        # A tool-scoped call still belongs to the turn's trace; only its parent
        # differs.
        parent = (
            ids.tool_span_id(self.session_key, parent_tool_key)
            if parent_tool_key
            else turn_parent
        )
        # ``at_nanos`` keeps a call inside a turn that was closed after the
        # fact, rather than stamped minutes past that turn's end.
        end = at_nanos or now_nanos()
        return self._span(
            name=semconv.SPAN_LLM,
            span_id=ids.llm_span_id(self.session_key, call_key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.LLM,
            start_nanos=end,
            end_nanos=end,
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
        )

    def llm_requests(self, requests, attributes=None):
        """One span per model request, beside the turn's summary (item 17)."""
        session_state = self._read()
        trace, parent = self._turn_scope(
            session_state, self._turn_of(session_state, attributes)
        )
        prefix = semconv.LLM_REQUEST_PREFIX
        for index, request in enumerate(requests):
            merged = dict(attributes or {})
            merged["event"] = semconv.SPAN_LLM_REQUEST
            merged[prefix + "id"] = request["key"]
            merged[prefix + "index"] = index + 1
            merged[prefix + "model"] = request.get("model")
            merged[prefix + "stop_reason"] = request.get("stop_reason")
            merged[prefix + "tool_call_ids"] = request.get("tool_call_ids") or None
            for name, value in (request.get("usage") or {}).items():
                merged[prefix + name] = value
            if request.get("measured"):
                merged[prefix + "timing_source"] = "hook"
            end = request.get("end") or now_nanos()
            self._span(
                name=semconv.SPAN_LLM_REQUEST,
                span_id=ids.span_id(self.session_key, "llm_request", request["key"]),
                parent_span_id=parent,
                trace_id=trace,
                span_type=semconv.SpanType.CHAIN,
                start_nanos=request.get("start"),
                end_nanos=end,
                attributes=merged,
                kind=semconv.SpanKind.CLIENT,
            )

    def llm_request_failed(self, key, model=None, start=None, error=None, attributes=None):
        """A model request that gave no response, which no usage record shows."""
        end = now_nanos()
        session_state = self._read()
        trace, parent = self._turn_scope(session_state)
        prefix = semconv.LLM_REQUEST_PREFIX
        merged = dict(attributes or {})
        merged["event"] = semconv.SPAN_LLM_REQUEST
        merged[prefix + "id"] = key
        merged[prefix + "model"] = model
        merged[prefix + "status"] = "failed"
        if error:
            self.text_attribute(merged, prefix + "error", error)
        return self._span(
            name=semconv.SPAN_LLM_REQUEST,
            span_id=ids.span_id(self.session_key, "llm_request", key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.CHAIN,
            start_nanos=start,
            end_nanos=end,
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
            status_code=semconv.StatusCode.ERROR,
            status_message="model request failed",
        )

    # --- subagents -----------------------------------------------------------

    def subagent_start(
        self, agent_key, subagent_type=None, attributes=None, match_key=None,
        parent_tool_key=None,
    ):
        """Note that a subagent started.

        ``match_key`` is for agents whose stop event does not repeat the
        subagent's id; :meth:`subagent_end` finds the start by it.
        ``parent_tool_key`` is the tool call that spawned it, used only if that
        call was actually seen, so a span is never hung off a missing parent.
        """
        start = now_nanos()

        def mutate(current):
            subagents = current.setdefault("subagents", {})
            record = {
                "start": start,
                "type": subagent_type,
                "attributes": dict(attributes or {}),
                "turn": current.get("current_turn"),
            }
            if match_key:
                record["match"] = match_key
            spawner = (current.get("tools") or {}).get(parent_tool_key)
            if spawner:
                record["parent_tool"] = parent_tool_key
                record["turn"] = spawner.get("turn") or record["turn"]
            subagents[agent_key] = record
            _touch(current, start)

        self._update(mutate)

    @staticmethod
    def _started_subagent(subagents, match_key, subagent_type):
        """Which open subagent a stop without an id is about, or ``None``.

        The oldest with the same type and task; failing that (the agent may
        word the task differently at the end) the only one open of that type.
        """
        exact = [k for k, record in subagents.items() if record.get("match") == match_key]
        if exact:
            return min(exact, key=lambda k: subagents[k].get("start") or 0)
        same_type = [k for k, r in subagents.items() if r.get("type") == subagent_type]
        return same_type[0] if len(same_type) == 1 else None

    def subagent_end(self, agent_key, attributes=None, status=None, ok=True, match_key=None,
                     subagent_type=None, parent_tool_key=None, ended_nanos=None, output=None):
        """Close a subagent and emit its span.

        ``ended_nanos`` is the last thing the subagent itself recorded. The
        stop hook can run hours later (a sleeping laptop, a parked agent), and
        then that is the truer end (action item 23).
        """
        now = now_nanos()

        def mutate(current):
            _touch(current, now)
            subagents = current.get("subagents") or {}
            key = agent_key
            if match_key and key not in subagents:
                key = (
                    self._started_subagent(subagents, match_key, subagent_type)
                    or _open_occurrence(current, agent_key)
                )
            return key, subagents.pop(key, None)

        session_state, (agent_key, record) = self._update(mutate)
        record = record or {}
        end = now
        attributes = dict(attributes or {})
        if ended_nanos and (record.get("start") or 0) < ended_nanos < now - STALE_STOP_NANOS:
            end = ended_nanos
            attributes[semconv.SUBAGENT_END_SOURCE] = "transcript"
        if output is not None:
            self.text_attribute(attributes, semconv.SUBAGENT_OUTPUT, output)
            self.text_attribute(attributes, semconv.GEN_AI_COMPLETION, output)

        merged = dict(record.get("attributes") or {})
        merged.update(attributes or {})
        merged[semconv.SUBAGENT_ID] = agent_key
        if record.get("type") or merged.get(semconv.SUBAGENT_TYPE) is None:
            merged[semconv.SUBAGENT_TYPE] = record.get("type") or subagent_type or "unknown"
        if status:
            merged[semconv.SUBAGENT_STATUS] = status

        # The turn it started in, which a background subagent can outlive.
        trace, parent = self._turn_scope(session_state, record.get("turn"))
        parent_tool_key = parent_tool_key or record.get("parent_tool")
        if parent_tool_key:
            merged[semconv.GEN_AI_TOOL_CALL_ID] = parent_tool_key
            parent = ids.tool_span_id(self.session_key, parent_tool_key)
        return self._span(
            name=semconv.SPAN_SUBAGENT,
            span_id=ids.subagent_span_id(self.session_key, agent_key),
            parent_span_id=parent,
            trace_id=trace,
            span_type=semconv.SpanType.CHAIN,
            start_nanos=record.get("start"),
            end_nanos=end,
            attributes=merged,
            status_code=None if ok else semconv.StatusCode.ERROR,
        )

    # --- point-in-time events ------------------------------------------------

    def event(self, name, attributes=None, span_type=semconv.SpanType.CHAIN):
        """Emit a zero-duration span for something with no natural duration.

        Notifications and context compaction are instants, not intervals. They
        are still spans rather than span events because the thing they belong
        to — the session — has not been written yet and cannot be amended once
        it has.
        """
        stamp = now_nanos()
        session_state = self._read()
        merged = dict(attributes or {})
        merged["event"] = name
        trace, parent = self._turn_scope(session_state, self._turn_of(session_state or {}, merged))
        return self._span(
            name=name,
            span_id=ids.span_id(self.session_key, "event", name, str(stamp)),
            parent_span_id=parent,
            trace_id=trace,
            span_type=span_type,
            start_nanos=stamp,
            end_nanos=stamp,
            attributes=merged,
        )

    def link_session(self, parent):
        """Record the session this one was forked from, once it is known."""

        def mutate(current):
            link = {semconv.SESSION_PARENT_ID: parent}
            current.setdefault("links", {}).update(link)
            current.setdefault("session_attributes", {}).update(link)
            for turn in (current.get("turns") or {}).values():
                turn.setdefault("attributes", {}).update(link)

        self._update(mutate)

    def remember(self, key, value):
        """Park an adapter-specific value in session state for a later hook."""

        if self.late and key == "turn_key":
            return

        def mutate(current):
            current.setdefault("adapter", {})[key] = value

        self._update(mutate)

    def revise(self, key, change):
        """Replace an adapter value with ``change(value)`` in one locked step.

        For lists and counters: reading with :meth:`recall` and writing back
        with :meth:`remember` loses an update when two hooks do it at once.
        Returns whatever ``change`` gives as ``(new value, result)``'s result.
        """

        def mutate(current):
            values = current.setdefault("adapter", {})
            values[key], result = change(values.get(key))
            return (result,)

        return self._update(mutate)[1][0]

    def open_turn(self):
        """``(turn_key, turns_started)`` for this session as state has it."""
        session_state = self._read()
        return session_state.get("current_turn"), session_state.get("turn_count") or 0

    def last_activity(self):
        """When the agent was last seen doing anything, in nanoseconds."""
        return self._read().get("last_activity_unix_nano")

    def recall(self, key, default=None):
        session_state = self._read()
        return (session_state.get("adapter") or {}).get(key, default)

    def remember_model(self, model):
        """Cache the model name so spans that never see it can still report it."""
        if not model:
            return

        def mutate(current):
            current["model"] = model

        self._update(mutate)

    # --- flushing ------------------------------------------------------------

    def flush(self, final=False, on_spooled=None, counted=True):
        """Spool the spans this process produced and hand off the network work.

        ``on_spooled`` runs once they are on disk, before anything is sent.
        ``counted=False`` leaves the session's counters alone, which is the
        only part that can have to wait for another hook.
        """
        if not self._pending:
            if self._uncounted and counted:
                self._update(lambda current: None)
            if final:
                self._spawn_flusher(final=True)
            return 0
        # A root span completes a trace, and the throttle below would otherwise
        # hold it back: roots are written by the hook that *ends* a turn, which
        # usually runs seconds after a tool already triggered a flush. Holding
        # the root back leaves every child of that trace unassembled at the
        # far end, so this never waits for the interval.
        # Except the harness span: nothing waits for it, and in CI it would hold
        # up the start of the session until it was sent.
        completes_trace = self._urgent or any(
            s.get("parent_span_id") is None and s["name"] != semconv.SPAN_HARNESS
            for s in self._pending
        )
        completes_session = final or any(
            s["name"] == semconv.SPAN_SESSION for s in self._pending
        )
        self._urgent = False
        if counted:
            self._count_spans()
        count = spool.append(
            self.config, self.session_key, self._pending, agent=self.agent
        )
        self.logger.debug("spooled %d span(s) for %s" % (count, self.session_key))
        self._pending = []
        if on_spooled:
            on_spooled()
        if final or completes_trace or self._should_flush_now():
            self._spawn_flusher(
                final=final,
                inline=completes_trace
                and host.must_send_now(self.config.flush_inline, completes_session),
            )
        return count

    #: Flush at least this often during a live session. Waiting for
    #: ``SessionEnd`` alone would mean a day-long session shows nothing in the
    #: backend until the developer quits — and loses everything if the agent is
    #: killed instead of exiting cleanly.
    FLUSH_INTERVAL_SECONDS = 30.0
    FLUSH_BYTES = 256 * 1024

    def _should_flush_now(self):
        try:
            if spool.pending_bytes(self.config, self.session_key, self.agent) > self.FLUSH_BYTES:
                return True
            return spool.seconds_since_flush(self.config) > self.FLUSH_INTERVAL_SECONDS
        except OSError:
            return False

    def has_pending(self, name, tool_use_id=None):
        """Whether a span called ``name`` was produced but not yet spooled."""
        return any(
            span["name"] == name
            and tool_use_id in (None, span["attributes"].get(semconv.TOOL_USE_ID))
            for span in self._pending
        )

    def wake_flusher(self):
        self._spawn_flusher()

    def _flush_here(self):
        """Send from this process, briefly. For when nobody else will."""
        from . import flush

        # The send has limits of its own, and stopping it halfway would leave
        # its batch to be sent a second time.
        limits.cancel()
        try:
            return flush.run(inline=True)
        except Exception as exc:
            self.logger.debug("inline flush failed: %r" % (exc,))
            return 0

    def _spawn_flusher(self, final=False, inline=False):
        """Start the detached flusher.

        Detached and not waited on: a hook that blocks on an HTTPS round-trip
        adds the collector's latency to every tool call the user is watching.
        The exceptions are ``inline``, for machines that disappear with the
        agent, and the end of a session on a machine where the flushers started
        so far never ran (action item 43): this is then the last chance.
        """
        if not self.spawn_flusher:
            return
        if inline or (final and spool.flusher_stuck(self.config)):
            self._flush_here()
        spool.mark_spawned(self.config)

        import subprocess
        import sys

        command = [sys.executable, "-m", "conviva_agent_hooks.flush"]
        if final:
            command.append("--final")
        try:
            environment = dict(os.environ)
            # The child re-resolves config from the environment, so make sure
            # it lands on the same state directory this process used even if
            # the value came from the config file.
            environment["CONVIVA_AGENT_STATE_DIR"] = self.config.state_dir
            # The wrapper scripts put this package on ``sys.path`` directly
            # rather than installing it, and ``sys.path`` is not inherited.
            package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            existing = environment.get("PYTHONPATH")
            environment["PYTHONPATH"] = (
                package_root + os.pathsep + existing if existing else package_root
            )
            devnull = subprocess.DEVNULL
            kwargs = {
                "stdin": devnull,
                "stdout": devnull,
                "stderr": devnull,
                "env": environment,
                "cwd": os.path.expanduser("~"),
            }
            if os.name == "posix":
                # New session, so the flusher survives the agent killing the
                # hook's process group when the tool call finishes.
                kwargs["start_new_session"] = True
            subprocess.Popen(command, **kwargs)
        except Exception as exc:
            self.logger.debug("could not start flusher: %s" % (exc,))
            if final:
                self._flush_here()
