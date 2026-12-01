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
        self.trace_id = ids.trace_id(session_key)
        self.session_span_id = ids.session_span_id(session_key)
        self._pending = []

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

        state.update(self.config, self.session_key, mutate)
        # A good moment to sweep abandoned sessions: once per session, off the
        # per-tool-call path.
        state.prune(self.config)

    def session_end(self, attributes=None, reason=None, termination=None):
        """Emit the root span and retire the session's state."""
        session_state = state.read(self.config, self.session_key)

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
        merged.update(resource.process_attributes())

        # Tools still marked open at session end never got their closing hook —
        # the agent was interrupted or killed. Emit them so the work is not
        # invisible, flagged so nobody reads the duration as a real one.
        for tool_key, record in (session_state.get("tools") or {}).items():
            self._close_orphan_tool(tool_key, record, session_state)

        self._span(
            name=semconv.SPAN_SESSION,
            span_id=self.session_span_id,
            parent_span_id=None,
            span_type=semconv.SpanType.CHAIN,
            start_nanos=session_state.get("started_unix_nano"),
            attributes=merged,
            kind=semconv.SpanKind.SERVER,
        )
        self.flush(final=True)
        state.discard(self.config, self.session_key)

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

        session_state, record = state.update(self.config, self.session_key, mutate)
        record = record or {}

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
            tools.setdefault(tool_key, {})["requested"] = requested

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
            end_nanos=record.get("end"),
            attributes=merged,
            kind=semconv.SpanKind.CLIENT,
        )

    def record_usage(self, model, usage, call_key, attributes=None, parent_tool_key=None):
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
        end = now_nanos()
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

        state.update(self.config, self.session_key, mutate)

    def subagent_end(self, agent_key, attributes=None, status=None, ok=True):
        end = now_nanos()

        def mutate(current):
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
