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
worktree events, and so on) fall through to
:meth:`Adapter.handle`'s no-op.
"""

from types import MappingProxyType
from urllib.parse import urlsplit

from .. import redact, semconv, transcript
from ..recorder import now_nanos
from .base import Adapter, input_digest, text_of


#: A tool result written this close to an interrupt was caused by it.
_INTERRUPT_GRACE_NANOS = 2 * 1_000_000_000


class ClaudeCodeAdapter(Adapter):
    name = "claude-code"
    session_keys = ("session_id",)
    executables = ("claude",)
    npm_packages = ("@anthropic-ai/claude-code",)
    #: What the user typed into an MCP server's form.
    private_fields = MappingProxyType({"ElicitationResult": ("content",)})

    def agent_version_from_files(self, payload):
        # Every transcript line carries the version of the process writing it.
        return transcript.claude_code_version(payload.get("transcript_path"))

    # --- helpers -------------------------------------------------------------

    def _turn_key(self, payload, recorder):
        """``prompt_id`` when present; otherwise the turn currently open."""
        return _prompt_id(payload) or self.open_turn_key(recorder)

    def _new_turn_key(self, payload, recorder):
        """Key for the turn a prompt starts, unique even without ``prompt_id``.

        Falling back to the open turn here would fold a new prompt into the
        interrupted turn before it.
        """
        return _prompt_id(payload) or self.new_turn_key(recorder)

    def _base_attributes(self, payload):
        attributes = {}
        if payload.get("permission_mode"):
            attributes[semconv.PERMISSION_MODE] = payload["permission_mode"]
        effort = payload.get("effort")
        if isinstance(effort, dict) and effort.get("level"):
            attributes["effort"] = effort["level"]
        agent_id = payload.get("agent_id")
        if isinstance(agent_id, str) and agent_id:
            # Sent on every event inside a subagent, and only there.
            meta = transcript.subagent_meta(
                transcript_path=payload.get("transcript_path"), agent_id=agent_id
            )
            attributes[semconv.SUBAGENT_ID] = agent_id
            attributes[semconv.SUBAGENT_TYPE] = payload.get("agent_type")
            # Nested subagents say how deep they are; anything here is at least 1.
            attributes[semconv.AGENT_DEPTH] = meta["depth"] or 1
        return attributes

    def _backfill_usage(
        self, payload, recorder, turn_key, suffix="", skip_newest_prompt=False, at_nanos=None
    ):
        """Emit an LLM span from the transcript's usage for this turn."""
        path = payload.get("transcript_path")
        if not path:
            return None
        checkpoint = recorder.recall("transcript_uuid")
        requests = [] if recorder.config.llm_request_spans else None
        found = transcript.usage_since(
            path, after_uuid=checkpoint, skip_newest_prompt=skip_newest_prompt, requests=requests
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
        if requests:
            recorder.llm_requests(requests[::-1])
        return found

    def _close_interrupted_turn(self, payload, recorder, turn_key, signal, at_nanos=None):
        """Close a turn that ended without ``Stop`` (matrix: user interrupts).

        Claude Code before 2.1.335 fires no hook for Esc, and later versions
        skip it in some cases. The turn is then found still open when the next
        prompt or the session end arrives, and closed as ``user_cancelled``.
        Its tokens are read now and kept on this turn, so they are neither lost
        nor added to the next one. ``at_nanos`` is set when ``Interrupt`` did
        fire, and is when the turn really ended.

        The prompt and ``Interrupt`` can run at the same time. The first to
        claim the turn reports it, with its tokens; the other does nothing.
        """
        if not recorder.claim_turn(turn_key):
            return
        try:
            self._report_interrupted_turn(payload, recorder, turn_key, signal, at_nanos)
        except BaseException:
            recorder.unclaim_turn(turn_key)
            raise
        recorder.forget_turn_key(turn_key)

    def _report_interrupted_turn(self, payload, recorder, turn_key, signal, at_nanos):
        # The next prompt may be in the transcript already.
        skip = signal == "interrupt_hook"
        if signal == "next_prompt":
            prompt = payload.get("prompt")
            skip = prompt if isinstance(prompt, str) and prompt.strip() else True
        found = self._backfill_usage(
            payload,
            recorder,
            turn_key,
            skip_newest_prompt=skip,
            at_nanos=at_nanos or recorder.last_activity(),
        )
        # Stopping a running tool gives it the same result as answering No.
        # Only the hook's reason tells the two apart.
        stopped = at_nanos if payload.get("reason") != "permission_denied" else None
        # A No the transcript recorded is closed at the moment it was given;
        # anything still waiting is left to turn_cancel, which ends it with
        # the turn.
        self._close_refused_tools(
            payload, recorder, turn_key, include_unanswered=False, stopped_nanos=stopped
        )
        attributes = self._base_attributes(payload)
        attributes.update(_message_source(payload, turn_key))
        if at_nanos:
            attributes[semconv.TURN_INTERRUPT_SOURCE] = payload.get("source")
            attributes[semconv.TURN_INTERRUPT_REASON] = payload.get("reason")
        elif found and found.get("interrupted"):
            signal = "transcript_marker"
        attributes[semconv.TURN_CANCEL_SIGNAL] = signal
        recorder.turn_cancel(turn_key, attributes=attributes, at_nanos=at_nanos)

    def _close_refused_tools(self, payload, recorder, turn_key, include_unanswered=True,
                             stopped_nanos=None):
        """Close this turn's tool calls the user said No to (action item A2).

        Answering No fires no hook on Claude Code; the only record is the tool
        result in the transcript. When the model carries on after the refusal,
        the turn reaches ``Stop`` with that tool still open. With
        ``stopped_nanos``, a refusal written at that moment is the interrupt
        cutting off a running tool, not an answer.
        """
        open_tools = recorder.open_tools(turn_key)
        if not open_tools:
            return
        results = transcript.tool_results(payload.get("transcript_path"), open_tools)
        for found in results.values():
            if stopped_nanos and abs(stopped_nanos - (found["at"] or 0)) < _INTERRUPT_GRACE_NANOS:
                found["rejected"] = False
        recorder.close_refused_tools(
            {key: found["at"] for key, found in results.items() if found["rejected"]},
            signal="transcript",
        )
        # Any other result means it was allowed to run, so a turn stopped later
        # did not refuse it.
        recorder.permission_approved(
            [key for key, found in results.items() if not found["rejected"]]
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
        source = payload.get("source")
        if source == "resume":
            attributes[semconv.SESSION_RESUMED] = True
        elif source == "fork":
            attributes[semconv.SESSION_PARENT_ID] = self._forked_from(payload)
            recorder.remember("fork_unlinked", not attributes[semconv.SESSION_PARENT_ID])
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

    @staticmethod
    def _forked_from(payload):
        return transcript.forked_from(payload.get("transcript_path"), payload.get("session_id"))

    def on_stop(self, payload, recorder):
        if recorder.recall("fork_unlinked"):
            # At SessionStart the fork's transcript may not have been written.
            parent = self._forked_from(payload)
            if parent:
                recorder.link_session(parent)
            recorder.remember("fork_unlinked", None)
        turn_key = self._turn_key(payload, recorder)
        self._close_refused_tools(payload, recorder, turn_key)
        self._backfill_usage(payload, recorder, turn_key)
        attributes = self._base_attributes(payload)
        attributes.update(_message_source(payload, turn_key))
        recorder.turn_end(
            turn_key,
            attributes=attributes,
            completion=payload.get("last_assistant_message"),
            termination=semconv.TerminationReason.NATURAL,
        )
        recorder.remember("turn_key", None)

    def on_interrupt(self, payload, recorder):
        """The turn was stopped (Claude Code 2.1.335 and later).

        The next prompt can be sent while this runs and may have closed the
        turn already, so only a turn that is still open is closed.
        """
        self._close_interrupted_turn(
            payload, recorder, self._turn_key(payload, recorder), "interrupt_hook",
            at_nanos=now_nanos(),
        )

    def on_stop_failure(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        attributes = self._base_attributes(payload)
        attributes.update(_message_source(payload, turn_key))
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
            _tool_key(payload, recorder),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
            match_key=_match_key(payload),
            repeatable=not payload.get("tool_use_id"),
        )

    def on_permission_request(self, payload, recorder):
        """Note that a tool is waiting for the user.

        This event carries no ``tool_use_id``. Filed under the tool's name, the
        wait matched no call, and every approved prompt was later reported as
        a refused tool called "unknown". A wait that fits no open call is
        dropped: a missing wait is better than a refusal that never happened.
        """
        tool_key = payload.get("tool_use_id") or recorder.waiting_tool(
            payload.get("tool_name") or "unknown", _match_key(payload)
        )
        if tool_key:
            recorder.permission_requested(tool_key)

    def on_permission_denied(self, payload, recorder):
        attributes = self._base_attributes(payload)
        # One spelling for every refusal; the classifier's own word is kept.
        attributes[semconv.PERMISSION_DECISION] = "denied"
        attributes["permission.classifier_verdict"] = payload.get("classifier_verdict")
        recorder.text_attribute(attributes, "permission.reason", payload.get("reason"))
        recorder.tool_end(
            _tool_key(payload, recorder),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            ok=False,
            failure_type="permission_denied",
            error="denied by permission classifier",
            repeatable=not payload.get("tool_use_id"),
        )

    def on_post_tool_use(self, payload, recorder):
        response = payload.get("tool_response")
        if isinstance(response, dict) and response.get("isAsync") and response.get("agentId"):
            recorder.subagent_background(str(response["agentId"]))
        recorder.tool_end(
            _tool_key(payload, recorder),
            tool_name=payload.get("tool_name"),
            attributes=self._base_attributes(payload),
            tool_output=payload.get("tool_response"),
            ok=True,
            reported_ms=payload.get("duration_ms"),
            repeatable=not payload.get("tool_use_id"),
        )

    def on_post_tool_use_failure(self, payload, recorder):
        response = payload.get("tool_response")
        error = text_of(response) or payload.get("error") or "tool failed"
        attributes = self._base_attributes(payload)
        refused = transcript.is_rejection(error if isinstance(error, str) else None)
        if refused:
            attributes[semconv.PERMISSION_DECISION] = "denied"
        recorder.tool_end(
            _tool_key(payload, recorder),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            tool_output=response,
            ok=False,
            error=error,
            failure_type="permission_denied" if refused else "error",
            reported_ms=payload.get("duration_ms"),
            repeatable=not payload.get("tool_use_id"),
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
        own = payload.get("agent_transcript_path")
        meta = transcript.subagent_meta(own, payload.get("transcript_path"), payload.get("agent_id"))
        self._backfill_subagent_usage(payload, recorder, agent_key)
        recorder.subagent_end(
            agent_key,
            attributes=attributes,
            status="completed",
            ok=True,
            subagent_type=payload.get("agent_type"),
            # The call that spawned it, which only this file names (item 20).
            parent_tool_key=meta["tool_use_id"],
            ended_nanos=transcript.last_entry_nanos(own),
            output=payload.get("last_assistant_message"),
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
        requests = [] if recorder.config.llm_request_spans else None
        found = transcript.subagent_usage(
            path,
            after_uuid=progress.get("uuid"),
            # Without a transcript of its own, only the main transcript's
            # sidechain lines for this agent are its calls.
            agent_id=None if own else agent_id,
            # Responses already reported by an earlier stop of this agent. The
            # uuid bound alone fails when lines carry no uuid.
            skip_keys=progress.get("keys") or (),
            requests=requests,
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
        identity = {
            key: value for key, value in self._base_attributes(payload).items()
            if key in (semconv.SUBAGENT_ID, semconv.SUBAGENT_TYPE, semconv.AGENT_DEPTH)
        }
        attributes.update(identity)
        if requests:
            recorder.llm_requests(requests[::-1], identity)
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
        self._compact(payload, recorder, "pre")

    def on_post_compact(self, payload, recorder):
        self._compact(payload, recorder, "post")

    @staticmethod
    def _compact(payload, recorder, phase):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
                semconv.COMPACT_PHASE: phase,
            },
        )

    def on_post_model_switch(self, payload, recorder):
        """The model changed.

        Not ``PreModelSwitch``: another hook can still block that switch, it
        misses the ones Claude Code makes itself, and Claude Code blocks the
        switch if the hook times out.
        """
        recorder.event(
            "model_switch",
            {
                "model.from": payload.get("from_model"),
                "model.to": payload.get("to_model"),
                "model.switch_source": payload.get("source"),
            },
        )
        if payload.get("to_model"):
            recorder.remember_model(payload["to_model"])

    # These run before the thing they announce, so another hook can still stop
    # it. They are markers because nothing reliable says when it ended.

    def on_task_created(self, payload, recorder):
        self._task(payload, recorder, "created")

    def on_task_completed(self, payload, recorder):
        self._task(payload, recorder, "completed")

    def _task(self, payload, recorder, phase):
        attributes = self._base_attributes(payload)
        attributes[semconv.TASK_PHASE] = phase
        attributes[semconv.TASK_ID] = payload.get("task_id")
        attributes[semconv.TEAMMATE_NAME] = payload.get("teammate_name")
        recorder.text_attribute(attributes, semconv.TASK_SUBJECT, payload.get("task_subject"))
        recorder.text_attribute(
            attributes, semconv.TASK_DESCRIPTION, payload.get("task_description")
        )
        recorder.event("task", attributes)

    def on_teammate_idle(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes[semconv.TEAMMATE_NAME] = payload.get("teammate_name")
        recorder.event("teammate_idle", attributes)

    def on_elicitation(self, payload, recorder):
        """An MCP server asks the user for input."""
        attributes = self._elicitation(payload, "request")
        # The host only: a sign-in URL can carry a token. The message often
        # repeats the URL, so it is left out as well.
        attributes[semconv.ELICITATION_URL_HOST] = _url_host(payload.get("url"))
        if not payload.get("url") and payload.get("mode") != "url":
            recorder.text_attribute(
                attributes, semconv.ELICITATION_MESSAGE, payload.get("message")
            )
        recorder.event("elicitation", attributes)

    def on_elicitation_result(self, payload, recorder):
        """The user answered. What they answered is in ``private_fields``."""
        attributes = self._elicitation(payload, "response")
        attributes[semconv.ELICITATION_ACTION] = payload.get("action")
        recorder.event("elicitation", attributes)

    def _elicitation(self, payload, phase):
        attributes = self._base_attributes(payload)
        attributes[semconv.ELICITATION_PHASE] = phase
        attributes[semconv.ELICITATION_ID] = payload.get("elicitation_id")
        attributes[semconv.ELICITATION_MODE] = payload.get("mode")
        attributes[semconv.MCP_SERVER_NAME] = payload.get("mcp_server_name")
        return attributes

    def on_user_prompt_expansion(self, payload, recorder):
        """The user typed a command or skill, which fires no tool hook.

        A skill Claude starts itself is a call of the ``Skill`` tool instead.
        """
        attributes = self._command(payload)
        attributes[semconv.COMMAND_TYPE] = payload.get("expansion_type")
        recorder.text_attribute(
            attributes, semconv.COMMAND_ARGS, payload.get("command_args") or None
        )
        recorder.event("command", attributes)

    def on_pre_skill_shell_command(self, payload, recorder):
        """A shell command a skill runs while it loads; no tool hook has it.

        Unlike a tool's, the command counts as content: the arguments the user
        typed are already filled in.
        """
        attributes = self._command(payload)
        attributes[semconv.COMMAND_INVOKED_BY] = payload.get("invoked_by")
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if recorder.config.capture_content and isinstance(command, str):
            attributes[semconv.SHELL_COMMAND] = redact.scrub(command)[:2048]
        recorder.event("skill_shell", attributes)

    def _command(self, payload):
        attributes = self._base_attributes(payload)
        attributes[semconv.COMMAND_NAME] = payload.get("command_name")
        attributes[semconv.COMMAND_SOURCE] = payload.get("command_source")
        return attributes


def _url_host(url):
    try:
        return urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        return None


def _prompt_id(payload):
    prompt_id = payload.get("prompt_id")
    if isinstance(prompt_id, str) and prompt_id.strip():
        return prompt_id.strip()
    return None


def _message_source(payload, turn_key):
    """Who the turn's prompt came from (action item 11).

    Read when the turn ends: at ``UserPromptSubmit`` the prompt may not be in
    the transcript yet. Turn keys made up for a missing ``prompt_id`` match
    nothing there, which leaves the attribute off.
    """
    found = transcript.prompt_origin(payload.get("transcript_path"), turn_key)
    if not found:
        return {}
    return {
        semconv.MESSAGE_SOURCE: found["source"],
        semconv.MESSAGE_PROMPT_SOURCE: found["prompt_source"],
    }


def _tool_key(payload, recorder):
    """``tool_use_id``, which Claude Code always supplies on tool events.

    Were it missing, the turn keeps the same tool in two turns apart (item 4).
    """
    return payload.get("tool_use_id") or "%s@%s" % (
        payload.get("tool_name") or "tool", _prompt_id(payload) or recorder.open_turn()[0]
    )


def _match_key(payload):
    return input_digest(payload.get("tool_name"), payload.get("tool_input"))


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
