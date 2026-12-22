"""Gemini CLI.

Hook surface: ``docs/hooks/reference.md`` in ``google-gemini/gemini-cli``.

This is the only one of the four whose hooks sit on either side of the model
call itself. ``BeforeModel`` and ``AfterModel`` carry the stable ``LLMRequest``
and ``LLMResponse`` objects, which means real ``gen_ai.*`` LLM spans with real
token counts — not inferred, not read back out of a transcript.

Two quirks drive the implementation:

* **``AfterModel`` fires per streaming chunk.** A span per event would produce
  hundreds of millisecond-long spans a turn, so chunks fold into the open call
  (:meth:`Recorder.llm_chunk`) and the span closes on the *next* ``BeforeModel``
  or at ``AfterAgent``.
* **Nothing here has an id.** No turn id, no tool-use id, no request id. Turns
  are numbered from session state; tool calls are keyed by a hash of their
  arguments, and identical calls in one turn are numbered in the order they
  start.

Subagents run as ordinary tool calls here and fire no hooks of their own, so
their work shows only as that call (action item 18). Interrupting a turn fires
nothing either: the turn is closed by the next prompt or the session's end.
"""

from .. import semconv
from .base import Adapter, digest_key, text_of


class GeminiCliAdapter(Adapter):
    name = "gemini-cli"
    session_keys = ("session_id",)
    # No payload field or session file carries the version; the executable is
    # the only source.
    executables = ("gemini",)
    npm_packages = ("@google/gemini-cli",)

    def _turn_key(self, recorder):
        return self.open_turn_key(recorder)

    @staticmethod
    def _close_interrupted_turn(recorder, signal):
        """End a turn whose ``AfterAgent`` never came: the user stopped it."""
        turn_key = recorder.recall("turn_key") or recorder.open_turn()[0]
        if turn_key:
            recorder.turn_cancel(turn_key, attributes={semconv.TURN_CANCEL_SIGNAL: signal})
            recorder.remember("turn_key", None)

    # --- session -------------------------------------------------------------

    def on_session_start(self, payload, recorder):
        resumed = payload.get("source") == "resume"
        recorder.session_start(
            attributes={semconv.SESSION_RESUMED: True} if resumed else {}, cwd=payload.get("cwd"), source=payload.get("source")
        )

    def on_session_end(self, payload, recorder):
        # Gemini explicitly does not wait for this hook, which is exactly why
        # the export is handed to a detached flusher rather than done inline.
        recorder.llm_close()
        self._close_interrupted_turn(recorder, "session_end")
        recorder.session_end(
            reason=payload.get("reason"),
            termination=(
                semconv.TerminationReason.USER_CANCELLED
                if payload.get("reason") in ("prompt_input_exit", "logout")
                else semconv.TerminationReason.NATURAL
            ),
        )

    # --- turns ---------------------------------------------------------------

    def on_before_agent(self, payload, recorder):
        # No turn id in the payload, so turns are counted. The counter lives in
        # session state and is incremented by turn_start itself.
        recorder.llm_close()
        self._close_interrupted_turn(recorder, "next_prompt")
        index = (recorder.recall("turn_index") or 0) + 1
        turn_key = "turn-%d" % index
        recorder.remember("turn_index", index)
        recorder.remember("turn_key", turn_key)
        recorder.turn_start(turn_key, prompt=payload.get("prompt"))

    def on_after_agent(self, payload, recorder):
        # Close the last model call before the turn that contains it ends.
        recorder.llm_close()
        turn_key = self._turn_key(recorder)
        attributes = {}
        if payload.get("stop_hook_active"):
            attributes["turn.retry"] = True
        recorder.turn_end(
            turn_key,
            attributes=attributes,
            completion=payload.get("prompt_response"),
            termination=semconv.TerminationReason.NATURAL,
        )
        recorder.remember("turn_key", None)

    # --- model ---------------------------------------------------------------

    def on_before_model(self, payload, recorder):
        request = payload.get("llm_request") or {}
        model = request.get("model")
        attributes = {}
        config = request.get("config")
        if isinstance(config, dict):
            for key, value in config.items():
                if isinstance(value, (str, int, float, bool)):
                    attributes[semconv.MODEL_PARAMS_PREFIX + str(key)] = value
        messages = request.get("messages")
        if isinstance(messages, list):
            attributes["llm.message_count"] = len(messages)

        index = (recorder.recall("llm_index") or 0) + 1
        recorder.remember("llm_index", index)
        # Opening a new call implicitly closes the previous one.
        recorder.llm_start(
            "call-%d" % index,
            model=model,
            attributes=attributes,
            prompt=_prompt_text(messages) if recorder.config.capture_content else None,
        )

    def on_after_model(self, payload, recorder):
        response = payload.get("llm_response") or {}
        request = payload.get("llm_request") or {}
        candidates = response.get("candidates")
        finish_reason = None
        completion = None
        if isinstance(candidates, list) and candidates:
            first = candidates[0] if isinstance(candidates[0], dict) else {}
            finish_reason = first.get("finishReason")
            content = first.get("content")
            if isinstance(content, dict):
                parts = content.get("parts")
                if isinstance(parts, list):
                    completion = "".join(str(part) for part in parts if part)

        folded = recorder.llm_chunk(
            model=request.get("model"),
            usage=_usage(response.get("usageMetadata")),
            finish_reason=finish_reason,
            completion=completion,
        )
        if not folded:
            # AfterModel without a preceding BeforeModel — a synthetic response
            # from another hook, or a hook registered on only one of the pair.
            # Open and immediately close so the call is still counted.
            recorder.llm_start("orphan-" + digest_key(request.get("model"), finish_reason),
                               model=request.get("model"))
            recorder.llm_chunk(
                model=request.get("model"),
                usage=_usage(response.get("usageMetadata")),
                finish_reason=finish_reason,
                completion=completion,
            )
            recorder.llm_close({"llm.orphan": True})

    def on_before_tool_selection(self, payload, recorder):
        request = payload.get("llm_request") or {}
        tool_config = request.get("toolConfig")
        if not isinstance(tool_config, dict):
            return
        allowed = tool_config.get("allowedFunctionNames")
        recorder.event(
            "tool_selection",
            {
                "tools.mode": tool_config.get("mode"),
                "tools.allowed_count": (
                    len(allowed) if isinstance(allowed, list) else None
                ),
            },
        )

    # --- tools ---------------------------------------------------------------

    def on_before_tool(self, payload, recorder):
        attributes = _tool_detail(payload)
        mcp = payload.get("mcp_context")
        if isinstance(mcp, dict) and mcp.get("server_name"):
            attributes[semconv.MCP_SERVER_NAME] = mcp["server_name"]
        if payload.get("original_request_name"):
            attributes["tool.original_name"] = payload["original_request_name"]
        recorder.tool_start(
            _tool_key(payload, recorder),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
            repeatable=True,
        )

    def on_after_tool(self, payload, recorder):
        response = payload.get("tool_response")
        error = None
        output = response
        if isinstance(response, dict):
            if response.get("error"):
                error = text_of(response["error"])
            # llmContent is what the model actually sees; returnDisplay is the
            # terminal rendering, which is not worth shipping.
            output = response.get("llmContent", response)
        recorder.tool_end(
            _tool_key(payload, recorder),
            tool_name=payload.get("tool_name"),
            attributes={},
            tool_output=output,
            ok=error is None,
            error=error,
            failure_type="error" if error else None,
            repeatable=True,
        )

    # --- everything else -----------------------------------------------------

    def on_notification(self, payload, recorder):
        attributes = {
            "notification.type": payload.get("notification_type"),
        }
        details = payload.get("details")
        if isinstance(details, dict):
            if details.get("tool_name"):
                attributes[semconv.TOOL_NAME] = details["tool_name"]
            if details.get("file_path"):
                attributes[semconv.FILE_PATH] = details["file_path"]
        recorder.event("notification", attributes)

    def on_pre_compress(self, payload, recorder):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
            },
        )


def _tool_key(payload, recorder):
    """Hash the call, since Gemini issues no tool-use id.

    The turn is folded in so the same tool called in two different turns stays
    two spans. Identical calls within a turn share this key, and the recorder
    numbers them (``repeatable``).
    """
    return digest_key(
        recorder.recall("turn_key") or "",
        payload.get("tool_name"),
        payload.get("tool_input"),
    )


def _tool_detail(payload):
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return {}
    detail = {}
    if isinstance(tool_input.get("command"), str):
        from .. import redact

        detail[semconv.SHELL_COMMAND] = redact.scrub(tool_input["command"])[:2048]
    for key in ("file_path", "absolute_path", "path"):
        if isinstance(tool_input.get(key), str):
            detail[semconv.FILE_PATH] = tool_input[key]
            break
    return detail


def _usage(metadata):
    """Map Gemini's ``usageMetadata`` onto this package's token names.

    The documented stable shape only guarantees ``totalTokenCount``, but real
    responses carry the breakdown, so each field is read defensively and the
    total is reconstructed when the parts are present.
    """
    if not isinstance(metadata, dict):
        return None

    def count(*names):
        for name in names:
            value = metadata.get(name)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return int(value)
        return None

    usage = {
        "input_tokens": count("promptTokenCount", "prompt_token_count"),
        "output_tokens": count("candidatesTokenCount", "candidates_token_count"),
        "cache_read_tokens": count("cachedContentTokenCount", "cached_content_token_count"),
        "reasoning_tokens": count("thoughtsTokenCount", "thoughts_token_count"),
        "total_tokens": count("totalTokenCount", "total_token_count"),
    }
    usage = {key: value for key, value in usage.items() if value is not None}
    return usage or None


def _prompt_text(messages):
    """Flatten the stable ``messages`` array into something loggable."""
    if not isinstance(messages, list):
        return None
    lines = []
    for message in messages[-8:]:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            lines.append("%s: %s" % (message.get("role", "user"), content))
    return "\n".join(lines) or None
