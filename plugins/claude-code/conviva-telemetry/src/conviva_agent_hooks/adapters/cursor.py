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
  two spans; ``span.source`` records which hook produced each, so
  the overlap is visible rather than mysterious.
* **Cursor launches hooks from the GUI process**, which never sourced a login
  shell. This is the adapter that most needs ``~/.conviva/agent-hooks.json``
  rather than environment variables.
"""

from .. import semconv
from .base import Adapter, digest_key, text_of


class CursorAdapter(Adapter):
    name = "cursor"
    session_keys = ("conversation_id", "session_id")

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
        params = payload.get("model_params")
        if isinstance(params, dict):
            for key, value in params.items():
                if isinstance(value, (str, int, float, bool)):
                    attributes[semconv.MODEL_PARAMS_PREFIX + str(key)] = value
        if payload.get("generation_id"):
            attributes[semconv.TURN_ID] = payload["generation_id"]
        return attributes

    def _turn_key(self, payload, recorder):
        generation_id = payload.get("generation_id")
        if isinstance(generation_id, str) and generation_id.strip():
            return generation_id.strip()
        return recorder.recall("turn_key") or "turn-1"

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
        recorder.session_end(
            attributes=attributes,
            reason=payload.get("reason"),
            termination=semconv.TerminationReason.NATURAL,
        )

    # --- turns ---------------------------------------------------------------

    def on_before_submit_prompt(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        recorder.remember("turn_key", turn_key)
        attributes = self._base_attributes(payload)
        attachments = payload.get("attachments")
        if isinstance(attachments, list):
            attributes["prompt.attachment_count"] = len(attachments)
        recorder.turn_start(
            turn_key, attributes=attributes, prompt=payload.get("prompt")
        )

    def on_after_agent_response(self, payload, recorder):
        # The response arrives before `stop`, so it is parked on the turn rather
        # than emitted; the turn span does not exist yet.
        if payload.get("text") is not None:
            recorder.remember("last_response", payload["text"][:100000])

    def on_after_agent_thought(self, payload, recorder):
        attributes = {}
        if isinstance(payload.get("duration_ms"), (int, float)):
            attributes["thought.duration_ms"] = int(payload["duration_ms"])
        recorder.event("thought", attributes)

    def on_stop(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        attributes = self._base_attributes(payload)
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
        attributes = self._base_attributes(payload)
        attributes["span.source"] = "preToolUse"
        if payload.get("agent_message"):
            recorder.text_attribute(
                attributes, "tool.agent_message", payload["agent_message"]
            )
        recorder.tool_start(
            _tool_key(payload),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
        )

    def on_post_tool_use(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(self._duration_attributes(payload))
        recorder.tool_end(
            _tool_key(payload),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
            tool_output=payload.get("tool_output"),
            ok=True,
        )

    def on_post_tool_use_failure(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(self._duration_attributes(payload))
        interrupted = bool(payload.get("is_interrupt"))
        attributes["tool.interrupted"] = interrupted
        recorder.tool_end(
            _tool_key(payload),
            tool_name=payload.get("tool_name"),
            attributes=attributes,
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
        from .. import redact

        command = str(payload.get("command") or "")
        attributes = self._base_attributes(payload)
        attributes["span.source"] = "beforeShellExecution"
        attributes[semconv.SHELL_COMMAND] = redact.scrub(command)[:2048]
        if payload.get("sandbox") is not None:
            attributes[semconv.SHELL_SANDBOXED] = bool(payload["sandbox"])
        recorder.tool_start(
            _shell_key(payload), "shell", attributes=attributes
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
        )

    # --- MCP -----------------------------------------------------------------

    def on_before_mcp_execution(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes["span.source"] = "beforeMCPExecution"
        attributes[semconv.MCP_SERVER_NAME] = payload.get("mcp_server_name")
        server_url = payload.get("mcp_server_url") or payload.get("url")
        if server_url:
            attributes["mcp.url"] = server_url
        recorder.tool_start(
            _mcp_key(payload),
            payload.get("tool_name") or "mcp",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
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
        )

    # --- files ---------------------------------------------------------------

    def on_before_read_file(self, payload, recorder):
        # Reads are by far the noisiest event Cursor emits, so they are opt-in.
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
        if payload.get("summary") is not None:
            recorder.text_attribute(
                attributes, semconv.GEN_AI_COMPLETION, payload["summary"]
            )
        status = payload.get("status")
        recorder.subagent_end(
            _subagent_key(payload),
            attributes=attributes,
            status=status,
            ok=status not in ("failed", "error", "cancelled"),
        )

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


def _tool_key(payload):
    return payload.get("tool_use_id") or digest_key(
        payload.get("tool_name"), payload.get("tool_input")
    )


def _shell_key(payload):
    """Shell hooks carry no call id, so the command itself is the identity."""
    return "shell/" + digest_key(
        payload.get("generation_id"), payload.get("command"), payload.get("cwd")
    )


def _mcp_key(payload):
    return "mcp/" + digest_key(
        payload.get("generation_id"),
        payload.get("mcp_server_name"),
        payload.get("tool_name"),
        payload.get("tool_input"),
    )


def _subagent_key(payload):
    return (
        payload.get("subagent_id")
        or payload.get("tool_call_id")
        or digest_key(payload.get("subagent_type"), payload.get("task"))
    )
