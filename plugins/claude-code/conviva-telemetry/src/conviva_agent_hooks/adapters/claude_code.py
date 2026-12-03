"""Claude Code.

Hook surface: https://code.claude.com/docs/en/hooks

Two things make this the richest of the four adapters:

* Every payload carries ``prompt_id``, so a turn has a real identity rather
  than a synthesized one.
* ``transcript_path`` is on every payload, and the transcript is where token
  counts live. Nothing in a Claude Code hook payload reports usage (matrix
  items 18/19), so ``Stop`` reads them back out of the JSONL and emits a
  backfilled LLM span. That is also the only path by which a derived cost gets
  real inputs on this agent.

Events are matched by name; the ones this file does not implement (``Setup``,
``TeammateIdle``, worktree events, and so on) fall through to
:meth:`Adapter.handle`'s no-op.
"""

from .. import semconv, transcript
from ..recorder import now_nanos
from .base import Adapter, text_of


class ClaudeCodeAdapter(Adapter):
    name = "claude-code"
    session_keys = ("session_id",)
    executables = ("claude",)
    npm_packages = ("@anthropic-ai/claude-code",)

    def agent_version_from_files(self, payload):
        # Every transcript line carries the version of the process writing it.
        return transcript.claude_code_version(payload.get("transcript_path"))

    # --- helpers -------------------------------------------------------------

    def _turn_key(self, payload, recorder):
        """``prompt_id`` when present; otherwise the turn currently open."""
        prompt_id = _prompt_id(payload)
        if prompt_id:
            return prompt_id
        open_key = recorder.recall("turn_key") or recorder.open_turn()[0]
        if open_key:
            return open_key
        # A Stop whose prompt was never seen. A fixed fallback such as
        # "turn-1" would give every such turn the same trace and span ids.
        return "turn-unmatched-%x" % now_nanos()

    def _new_turn_key(self, payload, recorder):
        """Key for the turn a prompt starts, unique even without ``prompt_id``.

        Falling back to the open turn here would fold a new prompt into the
        interrupted turn before it.
        """
        prompt_id = _prompt_id(payload)
        if prompt_id:
            return prompt_id
        _, started = recorder.open_turn()
        return "turn-%d-%x" % (started + 1, now_nanos())

    def _base_attributes(self, payload):
        attributes = {}
        if payload.get("permission_mode"):
            attributes[semconv.PERMISSION_MODE] = payload["permission_mode"]
        effort = payload.get("effort")
        if isinstance(effort, dict) and effort.get("level"):
            attributes["effort"] = effort["level"]
        return attributes

    def _backfill_usage(
        self, payload, recorder, turn_key, suffix="", skip_newest_prompt=False, at_nanos=None
    ):
        """Emit an LLM span from the transcript's usage for this turn."""
        path = payload.get("transcript_path")
        if not path:
            return None
        checkpoint = recorder.recall("transcript_uuid")
        found = transcript.usage_since(
            path, after_uuid=checkpoint, skip_newest_prompt=skip_newest_prompt
        )
        if not found:
            return None
        if found.get("last_uuid"):
            recorder.remember("transcript_uuid", found["last_uuid"])
        if not found.get("usage"):
            return found
        attributes = {
            "llm.calls": found.get("calls"),
            "usage.source": "transcript",
            # The main loop's calls only: each subagent's are on its own span.
            "usage.includes_subagents": False,
        }
        if found.get("truncated"):
            # The scan ran out before reaching this turn's start: a lower bound.
            attributes["usage.truncated"] = True
        recorder.record_usage(
            model=found.get("model"),
            usage=found["usage"],
            call_key=turn_key + suffix,
            attributes=attributes,
            at_nanos=at_nanos,
        )
        return found

    def _close_interrupted_turn(self, payload, recorder, turn_key, signal):
        """Close a turn that ended without ``Stop`` (matrix: user interrupts).

        Esc fires no hook on Claude Code. The turn is found still open when the
        next prompt or the session end arrives, and closed then as
        ``user_cancelled``. Its tokens are read now and kept on this turn, so
        they are neither lost nor added to the next one.
        """
        skip = False
        if signal == "next_prompt":
            prompt = payload.get("prompt")
            skip = prompt if isinstance(prompt, str) and prompt.strip() else True
        found = self._backfill_usage(
            payload,
            recorder,
            turn_key,
            skip_newest_prompt=skip,
            at_nanos=recorder.last_activity(),
        )
        # A No the transcript recorded is closed at the moment it was given;
        # anything still waiting is left to turn_cancel, which ends it with
        # the turn.
        self._close_refused_tools(payload, recorder, turn_key, include_unanswered=False)
        attributes = self._base_attributes(payload)
        attributes[semconv.TURN_CANCEL_SIGNAL] = (
            "transcript_marker" if found and found.get("interrupted") else signal
        )
        recorder.turn_cancel(turn_key, attributes=attributes)
        recorder.remember("turn_key", None)

    def _close_refused_tools(self, payload, recorder, turn_key, include_unanswered=True):
        """Close this turn's tool calls the user said No to (action item A2).

        Answering No fires no hook on Claude Code; the only record is the tool
        result in the transcript. When the model carries on after the refusal,
        the turn reaches ``Stop`` with that tool still open.
        """
        open_tools = recorder.open_tools(turn_key)
        if not open_tools:
            return
        results = transcript.tool_results(payload.get("transcript_path"), open_tools)
        recorder.close_refused_tools(
            {key: found["at"] for key, found in results.items() if found["rejected"]},
            signal="transcript",
        )
        if include_unanswered:
            # Still waiting for approval when the turn finished, and nothing
            # came back: the prompt was dismissed.
            recorder.close_refused_tools(
                {
                    key: None
                    for key, record in open_tools.items()
                    if key not in results and record.get("requested")
                },
                signal="unanswered",
            )

    # --- session -------------------------------------------------------------

    def on_session_start(self, payload, recorder):
        attributes = self._base_attributes(payload)
        if payload.get("model"):
            attributes[semconv.LLM_MODEL] = payload["model"]
        recorder.session_start(
            attributes=attributes,
            cwd=payload.get("cwd"),
            source=payload.get("source"),
        )
        if payload.get("model"):
            recorder.remember_model(payload["model"])

    def on_session_end(self, payload, recorder):
        open_key = recorder.recall("turn_key") or recorder.open_turn()[0]
        if open_key:
            self._close_interrupted_turn(payload, recorder, open_key, "session_end")
        recorder.session_end(
            attributes=self._base_attributes(payload),
            reason=payload.get("reason"),
            termination=(
                semconv.TerminationReason.USER_CANCELLED
                if payload.get("reason") in ("prompt_input_exit", "logout")
                else semconv.TerminationReason.NATURAL
            ),
        )

    # --- turns ---------------------------------------------------------------

    def on_user_prompt_submit(self, payload, recorder):
        turn_key = self._new_turn_key(payload, recorder)
        previous = recorder.recall("turn_key") or recorder.open_turn()[0]
        if previous and previous != turn_key:
            # The last turn never reached Stop: the user interrupted it.
            self._close_interrupted_turn(payload, recorder, previous, "next_prompt")
        recorder.remember("turn_key", turn_key)
        # The documented payload for this event is the common fields only, so
        # the prompt text may or may not be there; the transcript has it either
        # way.
        prompt = payload.get("prompt")
        if prompt is None and recorder.config.capture_content:
            prompt = transcript.last_user_prompt(payload.get("transcript_path"))
        recorder.turn_start(
            turn_key, attributes=self._base_attributes(payload), prompt=prompt
        )

    def on_stop(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        self._close_refused_tools(payload, recorder, turn_key)
        self._backfill_usage(payload, recorder, turn_key)
        recorder.turn_end(
            turn_key,
            attributes=self._base_attributes(payload),
            completion=payload.get("last_assistant_message"),
            termination=semconv.TerminationReason.NATURAL,
        )
        recorder.remember("turn_key", None)

    def on_stop_failure(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        attributes = self._base_attributes(payload)
        attributes["error.type"] = payload.get("error_type")
        attributes["error.message"] = payload.get("error_message")
        # The error taxonomy is Claude Code's; map the two that have a
        # termination meaning and leave the rest as a generic failure.
        termination = {
            "context_overflow": semconv.TerminationReason.CONTEXT_OVERFLOW,
            "timeout": semconv.TerminationReason.TIMEOUT,
        }.get(payload.get("error_type"), semconv.TerminationReason.FATAL_TOOL_ERROR)
        recorder.turn_end(turn_key, attributes=attributes, termination=termination)
        recorder.remember("turn_key", None)

    # --- tools ---------------------------------------------------------------

    def on_pre_tool_use(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(_tool_detail(payload))
        recorder.tool_start(
            _tool_key(payload),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
        )

    def on_permission_request(self, payload, recorder):
        recorder.permission_requested(_tool_key(payload))

    def on_permission_denied(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes[semconv.PERMISSION_DECISION] = payload.get("classifier_verdict") or "deny"
        recorder.tool_end(
            _tool_key(payload),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            ok=False,
            failure_type="permission_denied",
            error="denied by permission classifier",
        )

    def on_post_tool_use(self, payload, recorder):
        recorder.tool_end(
            _tool_key(payload),
            tool_name=payload.get("tool_name"),
            attributes=self._base_attributes(payload),
            tool_output=payload.get("tool_response"),
            ok=True,
        )

    def on_post_tool_use_failure(self, payload, recorder):
        response = payload.get("tool_response")
        error = text_of(response) or payload.get("error") or "tool failed"
        attributes = self._base_attributes(payload)
        refused = transcript.is_rejection(error if isinstance(error, str) else None)
        if refused:
            attributes[semconv.PERMISSION_DECISION] = "denied"
        recorder.tool_end(
            _tool_key(payload),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            tool_output=response,
            ok=False,
            error=error,
            failure_type="permission_denied" if refused else "error",
        )

    # --- subagents -----------------------------------------------------------

    def on_subagent_start(self, payload, recorder):
        recorder.subagent_start(
            payload.get("agent_id") or payload.get("agent_type") or "subagent",
            subagent_type=payload.get("agent_type"),
            attributes=self._base_attributes(payload),
        )

    def on_subagent_stop(self, payload, recorder):
        agent_key = payload.get("agent_id") or payload.get("agent_type") or "subagent"
        attributes = self._base_attributes(payload)
        self._backfill_subagent_usage(payload, recorder, agent_key)
        recorder.subagent_end(
            agent_key, attributes=attributes, status="completed", ok=True
        )

    def _backfill_subagent_usage(self, payload, recorder, agent_key):
        """Emit an LLM span for every call the subagent made (action item B2).

        The subagent's own transcript holds all of its calls; the main loop's
        ``Stop`` skips them, so this is the only place they are counted.
        """
        own = payload.get("agent_transcript_path")
        agent_id = payload.get("agent_id")
        if not own and not agent_id:
            # Only the main transcript, and no way to tell this subagent's
            # lines from the main loop's, which the turn already counts.
            return
        path = own or payload.get("transcript_path")
        if not path:
            return
        progress_key = "subagent_usage/" + agent_key
        progress = recorder.recall(progress_key) or {}
        found = transcript.subagent_usage(
            path,
            after_uuid=progress.get("uuid"),
            # Without a transcript of its own, only the main transcript's
            # sidechain lines for this agent are its calls.
            agent_id=None if own else agent_id,
            # Responses already reported by an earlier stop of this agent. The
            # uuid bound alone fails when lines carry no uuid.
            skip_keys=progress.get("keys") or (),
        )
        if not found:
            return
        stops = int(progress.get("stops") or 0)
        recorder.remember(
            progress_key,
            {
                "uuid": found.get("last_uuid") or progress.get("uuid"),
                "keys": list(progress.get("keys") or []) + found["keys"],
                "stops": stops + 1,
            },
        )
        attributes = {
            "usage.source": "subagent_transcript",
            "llm.calls": found["calls"],
        }
        if found.get("truncated"):
            attributes["usage.truncated"] = True
        call_key = "subagent/" + agent_key
        if stops:
            # Resumed and stopped again: a span of its own for the new calls.
            call_key += "/%d" % stops
        recorder.record_usage(
            model=found.get("model"),
            usage=found["usage"],
            call_key=call_key,
            attributes=attributes,
        )

    # --- everything else -----------------------------------------------------

    def on_notification(self, payload, recorder):
        recorder.event(
            "notification",
            {"notification.type": payload.get("notification_type")},
        )

    def on_pre_compact(self, payload, recorder):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
            },
        )

    def on_pre_model_switch(self, payload, recorder):
        recorder.event(
            "model_switch",
            {
                "model.from": payload.get("from_model"),
                "model.to": payload.get("to_model"),
            },
        )
        if payload.get("to_model"):
            recorder.remember_model(payload["to_model"])


def _prompt_id(payload):
    prompt_id = payload.get("prompt_id")
    if isinstance(prompt_id, str) and prompt_id.strip():
        return prompt_id.strip()
    return None


def _tool_key(payload):
    """Claude Code always supplies ``tool_use_id`` on tool events."""
    return payload.get("tool_use_id") or (payload.get("tool_name") or "tool")


def _tool_detail(payload):
    """Pull the few tool-input fields worth promoting to their own attribute."""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return {}
    detail = {}
    name = payload.get("tool_name") or ""
    if name == "Bash" and isinstance(tool_input.get("command"), str):
        # The command is the single most useful attribute on a coding-agent
        # trace, and it is not content in the sense the capture flag guards —
        # but it can still contain a token, so it is scrubbed on the way in.
        from .. import redact

        detail[semconv.SHELL_COMMAND] = redact.scrub(tool_input["command"])[:2048]
    for key in ("file_path", "path", "notebook_path"):
        if isinstance(tool_input.get(key), str):
            detail[semconv.FILE_PATH] = tool_input[key]
            break
    if name.startswith("mcp__"):
        parts = name.split("__")
        if len(parts) > 1:
            detail[semconv.MCP_SERVER_NAME] = parts[1]
    return detail
