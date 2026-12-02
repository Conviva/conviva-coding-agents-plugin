"""Codex CLI.

Hook surface: https://learn.chatgpt.com/docs/hooks

Codex's event names mirror Claude Code's, but the payload is friendlier in one
respect and poorer in another:

* **Friendlier:** ``turn_id`` and ``model`` are first-class fields on every
  turn-scoped event, so nothing has to be synthesized or remembered.
* **Poorer:** ``PermissionRequest`` carries ``tool_name`` and ``tool_input``
  but *no* ``tool_use_id``, so the permission wait cannot be attached to its
  tool directly. It is parked under a name-derived key and adopted by the
  matching ``PreToolUse`` (see ``permission_key`` in the recorder).

There is no usage anywhere in the hook surface, but there is a log: Codex
writes every session to a rollout file (``transcript_path``) with a
``token_usage_record`` after each model response. ``Stop`` and ``Interrupt``
read the turn's usage back out of it — see :mod:`..codex_rollout`. Subagent
threads the turn spawned (the approval guardian, mostly) keep their own
rollout files; their usage is read from those and reported on the same turn.

There is no ``PostToolUseFailure`` either — a failed tool arrives as an
ordinary ``PostToolUse`` whose ``tool_response`` happens to describe an error,
which :func:`_response_error` picks apart.
"""

from .. import codex_rollout, semconv
from .base import Adapter, text_of


class CodexAdapter(Adapter):
    name = "codex"
    session_keys = ("session_id",)
    executables = ("codex",)
    npm_packages = ("@openai/codex",)

    def agent_version_from_files(self, payload):
        # The rollout's first line, session_meta, records cli_version.
        path = codex_rollout.find_rollout(
            session_id=payload.get("session_id"),
            transcript_path=payload.get("transcript_path"),
        )
        meta = codex_rollout.read_meta(path) if path else None
        version = meta.get("cli_version") if meta else None
        return version if isinstance(version, str) and version else None

    def _base_attributes(self, payload):
        attributes = {}
        if payload.get("permission_mode"):
            attributes[semconv.PERMISSION_MODE] = payload["permission_mode"]
        if payload.get("model"):
            attributes[semconv.LLM_MODEL] = payload["model"]
        return attributes

    def _turn_key(self, payload, recorder):
        turn_id = payload.get("turn_id")
        if isinstance(turn_id, str) and turn_id.strip():
            return turn_id.strip()
        return recorder.recall("turn_key") or "turn-1"

    def _backfill_usage(self, payload, recorder, turn_key):
        """Emit LLM spans from the rollout files' usage for this turn."""
        path = codex_rollout.find_rollout(
            session_id=payload.get("session_id"),
            transcript_path=payload.get("transcript_path"),
        )
        # A hook firing inside a subagent thread leaves its usage to the
        # parent session's turn, which reports it; counting it here too would
        # count it twice.
        if path and codex_rollout.is_subagent_rollout(path):
            return None
        found = self._backfill_turn_usage(payload, recorder, turn_key, path)
        self._backfill_subagent_usage(payload, recorder, turn_key, path)
        return found

    def _backfill_turn_usage(self, payload, recorder, turn_key, path):
        found = codex_rollout.turn_usage(path, turn_key)
        if not found:
            return None

        # A second Stop for the same turn reports only what the turn added
        # since the first, under its own span id.
        reported = recorder.recall("usage_reported") or {}
        if reported.get("turn") != turn_key:
            reported = {"turn": turn_key, "usage": None, "count": 0}
        usage = codex_rollout.subtract(found["usage"], reported.get("usage"))
        if not usage:
            return None
        count = int(reported.get("count") or 0)
        recorder.remember(
            "usage_reported",
            {"turn": turn_key, "usage": found["usage"], "count": count + 1},
        )

        recorder.record_usage(
            model=payload.get("model") or found.get("model"),
            usage=usage,
            call_key=turn_key if count == 0 else "%s/%d" % (turn_key, count + 1),
            attributes={
                # Only meaningful for the first report of a turn; a later one
                # is a delta, not a full turn.
                "llm.calls": found.get("calls") if count == 0 else None,
                "usage.source": "rollout",
            },
        )
        return found

    def _backfill_subagent_usage(self, payload, recorder, turn_key, path):
        """One LLM span per subagent turn that ran for this turn.

        Like the turn's own usage, a repeated Stop reports only growth.
        """
        session_id = payload.get("session_id")
        children, cache = codex_rollout.subagent_rollouts(
            path, session_id, recorder.recall("subagent_rollouts")
        )
        recorder.remember("subagent_rollouts", cache)
        if not children:
            return

        reported = recorder.recall("subagent_usage_reported") or {}
        if reported.get("turn") != turn_key:
            reported = {"turn": turn_key, "usage": {}}
        already = dict(reported.get("usage") or {})

        for child_path, kind in children:
            for found in codex_rollout.subagent_turn_usage(child_path, session_id, turn_key):
                child_turn = found["turn_id"]
                previous = already.get(child_turn) or {}
                usage = codex_rollout.subtract(found["usage"], previous.get("usage"))
                if not usage:
                    continue
                count = int(previous.get("count") or 0)
                already[child_turn] = {"usage": found["usage"], "count": count + 1}
                call_key = "%s/subagent/%s" % (turn_key, child_turn)
                if count:
                    call_key = "%s/%d" % (call_key, count + 1)
                recorder.record_usage(
                    model=found.get("model"),
                    usage=usage,
                    call_key=call_key,
                    attributes={
                        "llm.calls": found.get("calls") if not count else None,
                        "usage.source": "rollout",
                        semconv.SUBAGENT_TYPE: kind,
                        semconv.SUBAGENT_ID: child_turn,
                    },
                )

        recorder.remember("subagent_usage_reported", {"turn": turn_key, "usage": already})

    def _close_refused_tools(self, recorder, turn_key):
        """Close permission waits the user said No to (action item A2).

        Codex's ``PermissionRequest`` has no ``tool_use_id``, so the wait sits
        under a name-based placeholder until ``PreToolUse`` adopts it. A
        refused call never reaches ``PreToolUse``; a placeholder still there
        when the turn is over is a refusal.
        """
        recorder.close_refused_tools(
            {
                key: None
                for key in recorder.open_tools(turn_key)
                if key.startswith(_PERMISSION_PREFIX)
            },
            signal="unanswered",
        )

    # --- session -------------------------------------------------------------

    def on_session_start(self, payload, recorder):
        recorder.session_start(
            attributes=self._base_attributes(payload),
            cwd=payload.get("cwd"),
            source=payload.get("source"),
        )
        if payload.get("model"):
            recorder.remember_model(payload["model"])

    def on_session_end(self, payload, recorder):
        recorder.session_end(
            attributes=self._base_attributes(payload),
            reason=payload.get("reason"),
            termination=semconv.TerminationReason.NATURAL,
        )

    # --- turns ---------------------------------------------------------------

    def on_user_prompt_submit(self, payload, recorder):
        previous = recorder.recall("turn_key")
        turn_key = self._turn_key(payload, recorder)
        if previous and previous != turn_key:
            self._close_refused_tools(recorder, previous)
        recorder.remember("turn_key", turn_key)
        recorder.turn_start(
            turn_key,
            attributes=self._base_attributes(payload),
            prompt=payload.get("prompt"),
        )

    def on_stop(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        self._close_refused_tools(recorder, turn_key)
        self._backfill_usage(payload, recorder, turn_key)
        recorder.turn_end(
            turn_key,
            attributes=self._base_attributes(payload),
            completion=payload.get("last_assistant_message"),
            termination=semconv.TerminationReason.NATURAL,
        )
        recorder.remember("turn_key", None)

    def on_interrupt(self, payload, recorder):
        turn_key = self._turn_key(payload, recorder)
        self._close_refused_tools(recorder, turn_key)
        # Responses that completed before the interrupt were still billed.
        self._backfill_usage(payload, recorder, turn_key)
        recorder.turn_end(
            turn_key,
            attributes=self._base_attributes(payload),
            termination=semconv.TerminationReason.USER_CANCELLED,
        )
        recorder.remember("turn_key", None)

    # --- tools ---------------------------------------------------------------

    def on_permission_request(self, payload, recorder):
        recorder.permission_requested(_permission_key(payload))

    def on_pre_tool_use(self, payload, recorder):
        attributes = self._base_attributes(payload)
        attributes.update(_tool_detail(payload))
        recorder.tool_start(
            _tool_key(payload),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
            permission_key=_permission_key(payload),
        )

    def on_post_tool_use(self, payload, recorder):
        response = payload.get("tool_response")
        error = _response_error(response)
        recorder.tool_end(
            _tool_key(payload),
            tool_name=payload.get("tool_name"),
            attributes=self._base_attributes(payload),
            tool_output=response,
            ok=error is None,
            error=error,
            failure_type="error" if error else None,
        )

    # --- subagents -----------------------------------------------------------

    def on_subagent_start(self, payload, recorder):
        recorder.subagent_start(
            payload.get("agent_id") or "subagent",
            subagent_type=payload.get("agent_type"),
            attributes=self._base_attributes(payload),
        )

    def on_subagent_stop(self, payload, recorder):
        attributes = self._base_attributes(payload)
        if payload.get("last_assistant_message") is not None:
            recorder.text_attribute(
                attributes, semconv.GEN_AI_COMPLETION, payload["last_assistant_message"]
            )
        recorder.subagent_end(
            payload.get("agent_id") or "subagent",
            attributes=attributes,
            status="completed",
        )

    # --- everything else -----------------------------------------------------

    def on_pre_compact(self, payload, recorder):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
                "compact.phase": "pre",
            },
        )

    def on_post_compact(self, payload, recorder):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
                "compact.phase": "post",
            },
        )


def _tool_key(payload):
    return payload.get("tool_use_id") or (payload.get("tool_name") or "tool")


_PERMISSION_PREFIX = "permission/"


def _permission_key(payload):
    """Name-derived slot for a permission wait that has no ``tool_use_id`` yet."""
    return _PERMISSION_PREFIX + (payload.get("tool_name") or "tool")


def _tool_detail(payload):
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return {}
    detail = {}
    command = tool_input.get("command")
    if command is not None:
        from .. import redact

        # Codex reports shell commands as an argv list rather than a string.
        if isinstance(command, (list, tuple)):
            command = " ".join(str(part) for part in command)
        detail[semconv.SHELL_COMMAND] = redact.scrub(str(command))[:2048]
    for key in ("path", "file_path"):
        if isinstance(tool_input.get(key), str):
            detail[semconv.FILE_PATH] = tool_input[key]
            break
    if isinstance(tool_input.get("description"), str):
        detail["tool.description"] = tool_input["description"][:512]
    return detail


def _response_error(response):
    """Decide whether a ``tool_response`` describes a failure.

    Codex has no dedicated failure event, so this is the only signal that a
    tool went wrong. It is intentionally conservative: a false positive would
    mark healthy tool calls as errors on every dashboard that counts them.
    """
    if not isinstance(response, dict):
        return None
    for key in ("error", "error_message", "stderr"):
        value = response.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict) and value:
            return text_of(value)
    if response.get("success") is False or response.get("is_error") is True:
        return text_of(response.get("output")) or "tool reported failure"
    exit_code = response.get("exit_code")
    if isinstance(exit_code, int) and exit_code != 0:
        return "exited with status %d" % exit_code
    return None
