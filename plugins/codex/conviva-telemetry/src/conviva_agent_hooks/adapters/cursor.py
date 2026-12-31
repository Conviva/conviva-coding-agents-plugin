"""Cursor.

Hook surface: https://cursor.com/docs/agent/hooks

Cursor has the largest event list of the four and the most useful *derived*
fields — ``duration`` on tool results, ``duration_ms`` and ``tool_call_count``
on subagents, a full context-usage breakdown on ``preCompact``. It is also the
only one that reports a model on every single event.

Three things shape this adapter:

* **The session key is ``conversation_id``, not ``session_id``.**
  ``session_id`` appears only on ``sessionStart``/``sessionEnd``, while
  ``conversation_id`` is a common field. Keying on the latter is what keeps
  every span in one trace.
* **Shell and MCP have dedicated hooks** alongside the generic
  ``preToolUse``/``postToolUse`` pair. Where both fire for one action you get
  two spans. The dedicated one then names the generic call in
  ``tool.duplicate_of``, so a count can leave it out.
* **Cursor launches hooks from the GUI process**, which never sourced a login
  shell. This is the adapter that most needs ``~/.conviva/agent-hooks.json``
  rather than environment variables.
"""

import os
from types import MappingProxyType

from .. import cursor_transcript, redact, semconv
from .base import Adapter, digest_key, input_digest


class CursorAdapter(Adapter):
    name = "cursor"
    session_keys = ("conversation_id", "session_id")
    #: The whole file, on every read.
    private_fields = MappingProxyType({"beforeReadFile": ("content",)})

    def cwd(self, payload):
        if payload.get("cwd"):
            return payload["cwd"]
        roots = payload.get("workspace_roots")
        if isinstance(roots, list) and roots:
            return str(roots[0])
        return None

    # cursor_version is on every payload, so nothing else is consulted. The
    # executable fallback covers a payload that ever arrives without it.
    executables = ("cursor-agent", "cursor")

    def agent_version(self, payload):
        return payload.get("cursor_version")

    def _base_attributes(self, payload):
        attributes = {}
        model = payload.get("model") or payload.get("model_id")
        if model:
            attributes[semconv.LLM_MODEL] = model
        if payload.get("model_id"):
            # ``model`` can be a label such as "auto"; this is the real one.
            attributes["llm.model_id"] = payload["model_id"]
        params = payload.get("model_params")
        if isinstance(params, list):
            params = {p["id"]: p.get("value") for p in params if isinstance(p, dict) and p.get("id")}
        if isinstance(params, dict):
            for key, value in params.items():
                if isinstance(value, (str, int, float, bool)):
                    attributes[semconv.MODEL_PARAMS_PREFIX + str(key)] = value
        if payload.get("generation_id"):
            attributes[semconv.TURN_ID] = payload["generation_id"]
        parent = _parent_conversation(payload)
        if parent:
            attributes[semconv.SESSION_PARENT_ID] = parent
        return attributes

    def _ensure_turn(self, payload, recorder):
        """Open the turn an event belongs to if its prompt hook never ran.

        Some conversations, subagents' among them, send tool events without a
        ``beforeSubmitPrompt``. Their work then had no turn, and their prompt
        never arrived (action item 9).
        """
        generation_id = payload.get("generation_id")
        if not isinstance(generation_id, str) or not generation_id.strip():
            return
        turn_key = generation_id.strip()
        if recorder.open_turn()[0] == turn_key:
            return
        prompt = None
        if recorder.config.capture_content:
            prompt = cursor_transcript.last_user_prompt(_transcript_path(payload))
        attributes = self._base_attributes(payload)
        if recorder.turn_infer(turn_key, attributes=attributes, prompt=prompt):
            recorder.remember("turn_key", turn_key)
            recorder.prompt_event(
                turn_key, prompt, dict(attributes, **{semconv.TURN_START_INFERRED: True})
            )

    def _turn_key(self, payload, recorder):
        generation_id = payload.get("generation_id")
        if isinstance(generation_id, str) and generation_id.strip():
            return generation_id.strip()
        return self.open_turn_key(recorder)

    @staticmethod
    def _duration_attributes(payload):
        """Cursor reports its own measured duration; keep it alongside ours.

        The span duration is wall-clock between two hook processes and includes
        their own startup. Cursor's number is the tool's actual runtime, and
        the difference between the two is the overhead this plugin adds.
        """
        attributes = {}
        for key, attribute in (
            ("duration", "tool.reported_duration_ms"),
            ("duration_ms", "tool.reported_duration_ms"),
        ):
            value = payload.get(key)
            if isinstance(value, (int, float)):
                attributes[attribute] = int(value)
                break
        return attributes

    # --- session -------------------------------------------------------------

    def on_session_start(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes["background"] = bool(payload.get("is_background_agent"))
        if payload.get("composer_mode"):
            attributes["composer_mode"] = payload["composer_mode"]
        if payload.get("user_email") and recorder.config.capture_content:
            attributes[semconv.ENDUSER_ID] = payload["user_email"]
        recorder.session_start(
            attributes=attributes, cwd=self.cwd(payload), source="cursor"
        )

    def on_session_end(self, payload, recorder):
        attributes = self._base_attributes(payload)
        if payload.get("final_status"):
            attributes["session.final_status"] = payload["final_status"]
        if payload.get("error_message"):
            recorder.text_attribute(
                attributes, "session.error", payload["error_message"]
            )
        if isinstance(payload.get("duration_ms"), (int, float)):
            attributes["session.reported_duration_ms"] = int(
                payload["duration_ms"]
            )
        turn_key = recorder.open_turn()[0]
        if turn_key:
            # `stop` never came. Closed here rather than by session_end to keep
            # the response that was waiting for it.
            recorder.turn_end(
                turn_key,
                attributes={
                    semconv.END_INFERRED: True,
                    semconv.USAGE_UNAVAILABLE: "not reported by cursor",
                },
                completion=recorder.recall("last_response"),
                at_nanos=recorder.last_activity(),
            )
        recorder.session_end(
            attributes=attributes,
            reason=payload.get("reason"),
            termination=semconv.TerminationReason.NATURAL,
        )

    # --- turns ---------------------------------------------------------------

    def on_before_submit_prompt(self, payload, recorder):
        generation_id = payload.get("generation_id")
        turn_key = (
            generation_id.strip() if isinstance(generation_id, str) else ""
        ) or self.new_turn_key(recorder)
        recorder.remember("turn_key", turn_key)
        attributes = self._base_attributes(payload)
        attachments = payload.get("attachments")
        if isinstance(attachments, list):
            attributes["prompt.attachment_count"] = len(attachments)
        recorder.turn_start(
            turn_key, attributes=attributes, prompt=payload.get("prompt")
        )
        # Sent now as well: `stop` does not fire for every conversation.
        recorder.prompt_event(turn_key, payload.get("prompt"), attributes)

    def on_after_agent_response(self, payload, recorder):
        # The response arrives before `stop`, so it is parked on the turn rather
        # than emitted; the turn span does not exist yet.
        if payload.get("text") is not None:
            recorder.remember("last_response", payload["text"][:100000])

    def on_stop(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        attributes = self._base_attributes(payload)
        # No hook, and no file Cursor writes, has token counts (item 18). Said
        # here so the gap is not read as a turn that used none.
        attributes[semconv.USAGE_UNAVAILABLE] = "not reported by cursor"
        if payload.get("status"):
            attributes["turn.status"] = payload["status"]
        if isinstance(payload.get("loop_count"), int):
            attributes[semconv.CHAIN_ITERATION_COUNT] = payload["loop_count"]
        recorder.turn_end(
            turn_key,
            attributes=attributes,
            completion=recorder.recall("last_response"),
            termination=(
                semconv.TerminationReason.USER_CANCELLED
                if payload.get("status") in ("cancelled", "interrupted", "aborted")
                else semconv.TerminationReason.NATURAL
            ),
        )
        recorder.remember("last_response", None)
        recorder.remember("turn_key", None)

    # --- tools ---------------------------------------------------------------

    def on_pre_tool_use(self, payload, recorder):
        self._ensure_turn(payload, recorder)
        attributes = self._base_attributes(payload)
        attributes["span.source"] = "preToolUse"
        attributes[semconv.MCP_SERVER_NAME] = payload.get("mcp_server_name")
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
            attributes[semconv.SHELL_COMMAND] = _shell_command(tool_input["command"])
        if payload.get("agent_message"):
            recorder.text_attribute(
                attributes, "tool.agent_message", payload["agent_message"]
            )
        recorder.tool_start(
            _tool_key(payload, recorder),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
            match_key=_input_key(payload),
            repeatable=not payload.get("tool_use_id"),
        )

    def on_post_tool_use(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(self._duration_attributes(payload))
        recorder.tool_end(
            _tool_key(payload, recorder),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            repeatable=not payload.get("tool_use_id"),
            tool_output=payload.get("tool_output"),
            ok=True,
        )

    def on_post_tool_use_failure(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(self._duration_attributes(payload))
        interrupted = bool(payload.get("is_interrupt"))
        attributes["tool.interrupted"] = interrupted
        recorder.tool_end(
            _tool_key(payload, recorder),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            repeatable=not payload.get("tool_use_id"),
            ok=False,
            error=payload.get("error_message") or "tool failed",
            # ``is_interrupt`` separates "the user stopped it" from "it broke",
            # which are very different numbers to put on an error rate.
            failure_type=(
                "interrupted" if interrupted else (payload.get("failure_type") or "error")
            ),
        )

    # --- shell ---------------------------------------------------------------

    def on_before_shell_execution(self, payload, recorder):
        self._ensure_turn(payload, recorder)
        command = _shell_command(payload.get("command"))
        attributes = self._base_attributes(payload)
        attributes["span.source"] = "beforeShellExecution"
        attributes[semconv.SHELL_COMMAND] = command
        if command:
            attributes[semconv.TOOL_DUPLICATE_OF] = recorder.pair_shell(command)
        if payload.get("sandbox") is not None:
            attributes[semconv.SHELL_SANDBOXED] = bool(payload["sandbox"])
        recorder.tool_start(
            _shell_key(payload), "shell", attributes=attributes, repeatable=True
        )

    def on_after_shell_execution(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(self._duration_attributes(payload))
        recorder.tool_end(
            _shell_key(payload),
            tool_name="shell",
            attributes=attributes,
            tool_output=payload.get("output"),
            ok=True,
            repeatable=True,
        )

    # --- MCP -----------------------------------------------------------------

    def on_before_mcp_execution(self, payload, recorder):
        self._ensure_turn(payload, recorder)
        attributes = self._base_attributes(payload)
        attributes["span.source"] = "beforeMCPExecution"
        attributes[semconv.MCP_SERVER_NAME] = payload.get("mcp_server_name")
        server_url = payload.get("mcp_server_url") or payload.get("url")
        if server_url:
            attributes["mcp.url"] = server_url
        if payload.get("tool_name"):
            attributes[semconv.TOOL_DUPLICATE_OF] = recorder.annotate_tool(
                payload["tool_name"],
                _input_key(payload),
                {semconv.MCP_SERVER_NAME: payload.get("mcp_server_name")},
            )
        recorder.tool_start(
            _mcp_key(payload),
            payload.get("tool_name") or "mcp",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
            repeatable=True,
        )

    def on_after_mcp_execution(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(self._duration_attributes(payload))
        attributes[semconv.MCP_SERVER_NAME] = payload.get("mcp_server_name")
        recorder.tool_end(
            _mcp_key(payload),
            tool_name=payload.get("tool_name") or "mcp",
            attributes=attributes,
            tool_output=payload.get("result_json"),
            ok=True,
            repeatable=True,
        )

    # --- files ---------------------------------------------------------------

    def on_before_read_file(self, payload, recorder):
        # Reads are by far the noisiest event Cursor emits, so they can be
        # switched off without a reinstall.
        if not recorder.config.capture_file_events:
            return
        recorder.event(
            "file.read",
            {semconv.FILE_PATH: payload.get("file_path")},
            span_type=semconv.SpanType.RETRIEVER,
        )

    def on_after_file_edit(self, payload, recorder):
        edits = payload.get("edits")
        attributes = {
            semconv.FILE_PATH: payload.get("file_path"),
            semconv.FILE_EDIT_COUNT: len(edits) if isinstance(edits, list) else None,
        }
        if isinstance(edits, list) and recorder.config.capture_content:
            recorder.text_attribute(attributes, "file.edits", edits)
        recorder.event("file.edit", attributes, span_type=semconv.SpanType.TOOL)

    # --- subagents -----------------------------------------------------------

    def on_subagent_start(self, payload, recorder):
        attributes = self._base_attributes(payload)
        for key, attribute in (
            ("subagent_model", "subagent.model"),
            ("is_parallel_worker", "subagent.parallel"),
            ("git_branch", semconv.VCS_REF_HEAD_NAME),
            ("tool_call_id", semconv.GEN_AI_TOOL_CALL_ID),
        ):
            if payload.get(key) is not None:
                attributes[attribute] = payload[key]
        if payload.get("task") is not None:
            recorder.text_attribute(attributes, semconv.GEN_AI_PROMPT, payload["task"])
        recorder.subagent_start(
            _subagent_key(payload),
            subagent_type=payload.get("subagent_type"),
            attributes=attributes,
            match_key=_subagent_match(payload),
            parent_tool_key=payload.get("tool_call_id"),
        )

    def on_subagent_stop(self, payload, recorder):
        attributes = self._base_attributes(payload)
        for key, attribute in (
            ("message_count", "subagent.message_count"),
            ("tool_call_count", "subagent.tool_call_count"),
            ("loop_count", semconv.CHAIN_ITERATION_COUNT),
            ("duration_ms", "subagent.reported_duration_ms"),
        ):
            value = payload.get(key)
            if isinstance(value, (int, float)):
                attributes[attribute] = int(value)
        modified = payload.get("modified_files")
        if isinstance(modified, list):
            attributes["subagent.modified_file_count"] = len(modified)
        status = payload.get("status")
        # subagentStop does not repeat the id subagentStart gave (item 25).
        recorder.subagent_end(
            _subagent_key(payload),
            attributes=attributes,
            status=status,
            ok=status not in ("failed", "error", "cancelled", "aborted"),
            match_key=_subagent_match(payload),
            subagent_type=payload.get("subagent_type"),
            output=payload.get("summary"),
        )
        self._close_subagent_conversation(payload, recorder)

    @staticmethod
    def _close_subagent_conversation(payload, recorder):
        """End the subagent's own conversation, which gets no ``stop`` of its own.

        Its hooks run under its own conversation id. Left alone, its turn would
        only be closed hours later, as abandoned.
        """
        child = cursor_transcript.subagent_ids(payload.get("agent_transcript_path"))[1]
        if not child or child == recorder.session_key:
            return
        other = recorder.sibling(child)
        turn_key = other.open_turn()[0]
        if turn_key:
            other.turn_end(
                turn_key,
                completion=payload.get("summary"),
                termination=semconv.TerminationReason.NATURAL,
            )
            other.flush()

    # --- compaction ----------------------------------------------------------

    def on_pre_compact(self, payload, recorder):
        attributes = {
            semconv.COMPACT_TRIGGER: payload.get("trigger"),
            semconv.CHAIN_COMPRESSION_EVENT: True,
        }
        for key, attribute in (
            ("context_tokens", semconv.COMPACT_CONTEXT_TOKENS),
            ("context_window_size", semconv.COMPACT_CONTEXT_WINDOW),
            ("context_usage_percent", semconv.CHAIN_CONTEXT_WINDOW_UTILIZATION_PCT),
            ("message_count", "compact.message_count"),
            ("messages_to_compact", "compact.messages_compacted"),
        ):
            value = payload.get(key)
            if isinstance(value, (int, float)):
                attributes[attribute] = value
        if payload.get("is_first_compaction") is not None:
            attributes["compact.first"] = bool(payload["is_first_compaction"])
        recorder.event("compact", attributes)


def _shell_command(command):
    return redact.scrub(str(command or ""))[:2048]


def _transcript_path(payload):
    return payload.get("transcript_path") or os.environ.get("CURSOR_TRANSCRIPT_PATH")


def _parent_conversation(payload):
    """The conversation a subagent's conversation was started from, if it is one."""
    parent = payload.get("parent_conversation_id")
    if not parent:
        parent = cursor_transcript.subagent_ids(_transcript_path(payload))[0]
    return parent if parent != payload.get("conversation_id") else None


def _tool_key(payload, recorder):
    """``tool_use_id``; without it, the arguments and the turn (item 4)."""
    return payload.get("tool_use_id") or digest_key(
        payload.get("generation_id") or recorder.open_turn()[0],
        payload.get("tool_name"),
        payload.get("tool_input"),
    )


def _input_key(payload):
    # Without the tool's name, which the generic and MCP hooks spell differently.
    if payload.get("tool_input") in (None, ""):
        return None
    return input_digest("", payload.get("tool_input"))


def _shell_key(payload):
    """Shell hooks carry no call id, so the command itself is the identity.

    Without ``cwd``: only ``beforeShellExecution`` has it, and a key the after
    hook cannot rebuild leaves every command open.
    """
    return "shell/" + digest_key(payload.get("generation_id"), payload.get("command"))


def _mcp_key(payload):
    return "mcp/" + digest_key(
        payload.get("generation_id"),
        payload.get("mcp_server_name"),
        payload.get("tool_name"),
        payload.get("tool_input"),
    )


def _subagent_match(payload):
    return digest_key(payload.get("subagent_type"), payload.get("task"))


def _subagent_key(payload):
    return (
        payload.get("subagent_id")
        or payload.get("tool_call_id")
        or digest_key(payload.get("subagent_type"), payload.get("task"))
    )
