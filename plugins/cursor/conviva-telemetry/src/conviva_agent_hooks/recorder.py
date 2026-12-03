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
import time

from . import gitinfo, ids, pricing, redact, resource, semconv, spool, state


def now_nanos():
    return time.time_ns()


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


def _name_from_placeholder(tool_key):
    """``permission/shell`` → ``shell``: Codex's pre-``PreToolUse`` slot."""
    if isinstance(tool_key, str) and tool_key.startswith("permission/"):
        return tool_key[len("permission/"):] or "unknown"
    return "unknown"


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

    # --- session identity ----------------------------------------------------

    @property
    def segment(self):
        """Times this session was recovered as abandoned and then resumed."""
        if self._segment is None:
            try:
                value = state.read(self.config, self.session_key).get("session_segment")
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
        attributes = {
            semconv.AGENT: self.agent,
            semconv.FRAMEWORK: self.agent,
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
        if not isinstance(value, str):
            try:
                import json

                value = json.dumps(
                    redact.scrub_structure(value), separators=(",", ":"), default=str
                )
            except (TypeError, ValueError):
                value = str(value)
        else:
            value = redact.scrub(value)
        clipped, was_clipped = redact.truncate(value, self.config.max_attribute_chars)
        attributes[key] = clipped
        if was_clipped:
            attributes[key + semconv.TRUNCATED_SUFFIX] = True
        # The same text under the names Lantern renders. Written here rather
        # than at each call site so no capture path can forget one.
        for alias in semconv.content_aliases(key):
            attributes.setdefault(alias, clipped)

    def _usage_attributes(self, attributes, model, usage):
        """Token counts in both vocabularies, plus a derived cost when priced."""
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

        cost, source = pricing.cost_usd(model, usage, self.config.model_prices)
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
        state.update(self.config, self.session_key, mutate)
        state.prune(self.config)

    def session_end(self, attributes=None, reason=None, termination=None):
        """Emit the root span and retire the session's state."""
        session_state = state.read(self.config, self.session_key)

        if session_state.get("recovered_unix") and not session_state.get("started_unix_nano"):
            # Everything this session did was already emitted by recovery, and
            # nothing happened since. A second, empty session span would only
            # count the same session twice.
            self.flush(final=True)
            state.discard(self.config, self.session_key)
            return

        # Tools still marked open at session end never got their closing hook —
        # the agent was interrupted or killed. Emit them so the work is not
        # invisible, flagged so nobody reads the duration as a real one.
        for tool_key, record in (session_state.get("tools") or {}).items():
            self._close_orphan_tool(tool_key, record, session_state)

        merged = dict(attributes or {})
        merged.update(resource.process_attributes())
        self._emit_session(session_state, None, merged, reason, termination)
        self.flush(final=True)
        state.discard(self.config, self.session_key)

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
                            "session_attributes", "turn_count")
            }
            adapter = dict(current.get("adapter") or {})
            adapter.pop("turn_key", None)
            current.clear()
            current.update(state._empty())
            current.update(keep)
            current["adapter"] = adapter
            current["session_segment"] = int(snapshot.get("session_segment") or 0) + 1
            current["recovered_unix"] = int(time.time())
            return snapshot

        _, snapshot = state.update(
            self.config, self.session_key, mutate, write_if_none=False
        )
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
                self._emit_unfinished_subagent(key, subagents.pop(key), end, trace, parent)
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
            self._emit_unfinished_subagent(key, subagent, end, trace, parent)

        if snapshot.get("started_unix_nano") or snapshot.get("turn_count"):
            self._emit_session(
                snapshot, end, inferred, "abandoned", semconv.TerminationReason.ABANDONED
            )
        return len(self._pending) - before

    # --- turns ---------------------------------------------------------------

    def turn_start(self, turn_key, attributes=None, prompt=None):
        start = now_nanos()

        def mutate(current):
            turns = current.setdefault("turns", {})
            if turn_key not in turns:
                current["turn_count"] = current.get("turn_count", 0) + 1
                turns[turn_key] = {
                    "start": start,
                    "index": current["turn_count"],
                    "attributes": dict(attributes or {}),
                }
            current["current_turn"] = turn_key
            _touch(current, start)
            # A user prompt is the one reliable session-start signal on agents
            # whose SessionStart hook is unreliable or absent.
            current["started_unix_nano"] = current.get("started_unix_nano") or start
            return turns[turn_key]

        _, record = state.update(self.config, self.session_key, mutate)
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
            if turn is not None:
                turn.setdefault("attributes", {}).update(holder)

        state.update(self.config, self.session_key, mutate)

    def turn_end(self, turn_key, attributes=None, completion=None, termination=None):
        """Close a turn and emit its span."""
        end = now_nanos()

        def mutate(current):
            turns = current.get("turns") or {}
            record = turns.pop(turn_key, None)
            if current.get("current_turn") == turn_key:
                current["current_turn"] = None
            return record

        _, record = state.update(self.config, self.session_key, mutate)
        return self._emit_turn(turn_key, record or {}, end, attributes, completion, termination)

    def turn_cancel(self, turn_key, attributes=None,
                    termination=semconv.TerminationReason.USER_CANCELLED):
        """Close a turn whose closing hook will never come.

        Claude Code fires no ``Stop`` when the user presses Esc, so the turn is
        only known to be over when the next prompt (or the session end)
        arrives. The turn, and every tool and subagent still open inside it,
        is closed at the last moment the agent was seen doing anything rather
        than now, which may be minutes later. Tools still waiting on approval
        were refused: answering No and pressing Esc at the prompt both end the
        turn this way.
        """
        fallback = now_nanos()

        def mutate(current):
            record = (current.get("turns") or {}).pop(turn_key, None)
            if current.get("current_turn") == turn_key:
                current["current_turn"] = None
            tools = current.get("tools") or {}
            open_tools = {k: v for k, v in tools.items() if v.get("turn") == turn_key}
            for key in open_tools:
                tools.pop(key)
            subagents = current.get("subagents") or {}
            open_subagents = {
                k: v for k, v in subagents.items() if v.get("turn") == turn_key
            }
            for key in open_subagents:
                subagents.pop(key)
            return record, open_tools, open_subagents, current.get("last_activity_unix_nano")

        session_state, (record, open_tools, open_subagents, last_seen) = state.update(
            self.config, self.session_key, mutate
        )
        record = record or {}
        end = last_seen or fallback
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
        merged[semconv.END_INFERRED] = True
        return self._emit_turn(turn_key, record, end, merged, None, termination)

    def open_tools(self, turn_key=None):
        """Tools still open, optionally only those started in ``turn_key``."""
        tools = state.read(self.config, self.session_key).get("tools") or {}
        return {
            key: dict(record)
            for key, record in tools.items()
            if turn_key is None or record.get("turn") in (turn_key, None)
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

        session_state, popped = state.update(self.config, self.session_key, mutate)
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
            refused = outcome is None and bool(tool.get("requested"))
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
            if tool.get("requested") and end > tool["requested"]:
                merged[semconv.PERMISSION_WAIT_MS] = int((end - tool["requested"]) / 1_000_000)
            message = "the user did not approve this tool call"
        elif outcome == "abandoned":
            merged[semconv.TOOL_FAILURE_TYPE] = "abandoned"
            message = "the agent stopped before this tool finished"
        else:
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

    # --- tools ---------------------------------------------------------------

    def permission_requested(self, tool_key):
        """Mark the instant a tool started waiting on a human (matrix item 31).

        Nothing reports the wait directly; it is the gap between this and the
        tool actually starting, which is why the timestamp has to be parked in
        state by whichever hook sees the prompt.
        """
        requested = now_nanos()

        def mutate(current):
            tools = current.setdefault("tools", {})
            record = tools.setdefault(tool_key, {})
            record["requested"] = requested
            record.pop("answered", None)
            # Codex parks the wait before the tool exists; without the turn a
            # refusal could not be put back inside it.
            record.setdefault("turn", current.get("current_turn"))
            _touch(current, requested)

        state.update(self.config, self.session_key, mutate)

    def tool_start(
        self, tool_key, tool_name, attributes=None, tool_input=None, permission_key=None
    ):
        start = now_nanos()
        stored = dict(attributes or {})
        if tool_input is not None:
            self.text_attribute(stored, semconv.TOOL_INPUT, tool_input)

        def mutate(current):
            tools = current.setdefault("tools", {})
            record = tools.setdefault(tool_key, {})
            record["start"] = start
            record["name"] = tool_name
            record["attributes"] = stored
            record["turn"] = current.get("current_turn")
            _touch(current, start)
            if permission_key and permission_key != tool_key:
                # Codex's PermissionRequest carries no tool_use_id, so the wait
                # is parked under a name-based key and adopted here, once the
                # real id finally shows up on PreToolUse.
                placeholder = tools.pop(permission_key, None)
                if placeholder and placeholder.get("requested"):
                    record["requested"] = placeholder["requested"]
            return record

        _, record = state.update(self.config, self.session_key, mutate)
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
    ):
        end = now_nanos()

        def mutate(current):
            _touch(current, end)
            return (current.get("tools") or {}).pop(tool_key, None)

        session_state, record = state.update(self.config, self.session_key, mutate)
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

        requested = record.get("requested")
        start = record.get("start")
        if requested and start and start > requested:
            merged[semconv.PERMISSION_WAIT_MS] = int((start - requested) / 1_000_000)

        trace, parent = self._turn_scope(session_state, record.get("turn"))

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

        state.update(self.config, self.session_key, mutate)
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

        _, found = state.update(self.config, self.session_key, mutate)
        return found

    def llm_close(self, attributes=None):
        """Emit the open LLM span, if there is one. Idempotent."""

        def mutate(current):
            record = current.pop("llm", None)
            current["llm"] = None
            return record

        session_state, record = state.update(self.config, self.session_key, mutate)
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
        self._usage_attributes(merged, model, record.get("usage"))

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
        session_state = state.read(self.config, self.session_key)
        merged = dict(attributes or {})
        merged[semconv.BACKFILLED] = True
        if model:
            merged[semconv.LLM_MODEL] = model
            merged[semconv.LLM_MODEL_NAME] = model
            merged[semconv.GEN_AI_RESPONSE_MODEL] = model
        merged[semconv.GEN_AI_OPERATION_NAME] = "chat"
        merged[semconv.GEN_AI_SYSTEM] = self.agent
        self._usage_attributes(merged, model, usage)

        trace, turn_parent = self._turn_scope(session_state)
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

    # --- subagents -----------------------------------------------------------

    def subagent_start(self, agent_key, subagent_type=None, attributes=None):
        start = now_nanos()

        def mutate(current):
            subagents = current.setdefault("subagents", {})
            subagents[agent_key] = {
                "start": start,
                "type": subagent_type,
                "attributes": dict(attributes or {}),
                "turn": current.get("current_turn"),
            }
            _touch(current, start)

        state.update(self.config, self.session_key, mutate)

    def subagent_end(self, agent_key, attributes=None, status=None, ok=True):
        end = now_nanos()

        def mutate(current):
            _touch(current, end)
            return (current.get("subagents") or {}).pop(agent_key, None)

        session_state, record = state.update(self.config, self.session_key, mutate)
        record = record or {}

        merged = dict(record.get("attributes") or {})
        merged.update(attributes or {})
        merged[semconv.SUBAGENT_ID] = agent_key
        if record.get("type") or merged.get(semconv.SUBAGENT_TYPE) is None:
            merged[semconv.SUBAGENT_TYPE] = record.get("type") or "unknown"
        if status:
            merged[semconv.SUBAGENT_STATUS] = status

        trace, parent = self._turn_scope(session_state)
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
        session_state = state.read(self.config, self.session_key)
        merged = dict(attributes or {})
        merged["event"] = name
        trace, parent = self._turn_scope(session_state)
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

    def remember(self, key, value):
        """Park an adapter-specific value in session state for a later hook."""

        def mutate(current):
            current.setdefault("adapter", {})[key] = value

        state.update(self.config, self.session_key, mutate)

    def open_turn(self):
        """``(turn_key, turns_started)`` for this session as state has it."""
        session_state = state.read(self.config, self.session_key)
        return session_state.get("current_turn"), session_state.get("turn_count") or 0

    def last_activity(self):
        """When the agent was last seen doing anything, in nanoseconds."""
        return state.read(self.config, self.session_key).get("last_activity_unix_nano")

    def recall(self, key, default=None):
        session_state = state.read(self.config, self.session_key)
        return (session_state.get("adapter") or {}).get(key, default)

    def remember_model(self, model):
        """Cache the model name so spans that never see it can still report it."""
        if not model:
            return

        def mutate(current):
            current["model"] = model

        state.update(self.config, self.session_key, mutate)

    # --- flushing ------------------------------------------------------------

    def flush(self, final=False):
        """Spool the spans this process produced and hand off the network work."""
        if not self._pending:
            if final:
                self._spawn_flusher(final=True)
            return 0
        # A root span completes a trace, and the throttle below would otherwise
        # hold it back: roots are written by the hook that *ends* a turn, which
        # usually runs seconds after a tool already triggered a flush. Holding
        # the root back leaves every child of that trace unassembled at the
        # far end, so this never waits for the interval.
        completes_trace = any(s.get("parent_span_id") is None for s in self._pending)
        count = spool.append(self.config, self.session_key, self._pending)
        self.logger.debug("spooled %d span(s) for %s" % (count, self.session_key))
        self._pending = []
        if final or completes_trace or self._should_flush_now():
            self._spawn_flusher(final=final)
        return count

    #: Flush at least this often during a live session. Waiting for
    #: ``SessionEnd`` alone would mean a day-long session shows nothing in the
    #: backend until the developer quits — and loses everything if the agent is
    #: killed instead of exiting cleanly.
    FLUSH_INTERVAL_SECONDS = 30.0
    FLUSH_BYTES = 256 * 1024

    def _should_flush_now(self):
        try:
            if spool.pending_bytes(self.config, self.session_key) > self.FLUSH_BYTES:
                return True
            return spool.seconds_since_flush(self.config) > self.FLUSH_INTERVAL_SECONDS
        except OSError:
            return False

    def _spawn_flusher(self, final=False):
        """Start the detached flusher.

        Detached and not waited on: a hook that blocks on an HTTPS round-trip
        adds the collector's latency to every tool call the user is watching.
        """
        if not self.spawn_flusher:
            return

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
