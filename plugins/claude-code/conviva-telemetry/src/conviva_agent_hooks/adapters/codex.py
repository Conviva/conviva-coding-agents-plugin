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

``PostModelRequest`` (Codex 0.164.0 and later) carries each request's usage.
Codex also writes every session to a rollout file (``transcript_path``) with a
``token_usage_record`` after each model response. ``Stop`` and ``Interrupt``
report the turn's usage once, from whichever of the two saw more of it: an
older Codex, or one where the hook was not approved yet, has only the rollout —
see :mod:`..codex_rollout`. Subagent
threads the turn spawned (the approval guardian, mostly) keep their own
rollout files; their usage is read from those and reported on the same turn.

The same log has what ``PostToolUse`` leaves out: the output of commands that
were still running when Codex first answered, stderr, the exit code and how
long each call took (action items 18 and 28).

There is no ``PostToolUseFailure`` either — a failed tool arrives as an
ordinary ``PostToolUse`` whose ``tool_response`` happens to describe an error,
which :func:`_response_error` picks apart.
"""

from .. import codex_rollout, semconv, transcript
from ..recorder import now_nanos
from .base import Adapter, input_digest, text_of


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
        if isinstance(payload.get("agent_id"), str) and payload["agent_id"]:
            # On subagent events. Not documented on tool events, but used there
            # if Codex sends it.
            attributes[semconv.SUBAGENT_ID] = payload["agent_id"]
            attributes[semconv.SUBAGENT_TYPE] = payload.get("agent_type")
            attributes[semconv.AGENT_DEPTH] = 1
        return attributes

    def _turn_key(self, payload, recorder):
        turn_id = payload.get("turn_id")
        if isinstance(turn_id, str) and turn_id.strip():
            return turn_id.strip()
        return self.open_turn_key(recorder)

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
        hooked = (recorder.recall("model_requests") or {}).get(turn_key) or {}
        source = "rollout"
        seen = hooked.get("usage")
        if seen and (not found or seen["total_tokens"] >= found["usage"]["total_tokens"]):
            # Both are running totals of the same requests, so one or the other,
            # never their sum. The hook misses requests made before it was
            # approved; the rollout's format may change.
            source = "hook"
            found = dict(found or {"model": None}, usage=seen, calls=hooked["calls"])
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
        if recorder.config.llm_request_spans:
            # A repeated Stop sends earlier requests again, with the same id
            # and start, which the backend keeps once.
            recorder.llm_requests(_merge_requests(
                codex_rollout.turn_requests(path, turn_key), hooked.get("requests") or {}
            ))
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
                "usage.source": source,
                semconv.LLM_REQUESTS_DURATION_MS: (
                    hooked.get("duration_ms") if count == 0 else None
                ),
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
        attributes = self._base_attributes(payload)
        if payload.get("source") == "resume":
            attributes[semconv.SESSION_RESUMED] = True
        recorder.session_start(
            attributes=attributes,
            cwd=payload.get("cwd"),
            source=payload.get("source"),
        )
        if payload.get("model"):
            recorder.remember_model(payload["model"])

    def on_session_end(self, payload, recorder):
        self._settle_results(payload, recorder, final=True)
        turn_key = recorder.open_turn()[0]
        if turn_key:
            # Neither Stop nor Interrupt came; session_end closes the turn.
            self._close_refused_tools(recorder, turn_key)
            self._backfill_usage(payload, recorder, turn_key)
        recorder.session_end(
            attributes=self._base_attributes(payload),
            reason=payload.get("reason"),
            termination=semconv.TerminationReason.NATURAL,
        )

    # --- turns ---------------------------------------------------------------

    def on_user_prompt_submit(self, payload, recorder):
        self._settle_results(payload, recorder, final=True)
        previous = recorder.recall("turn_key")
        if isinstance(payload.get("turn_id"), str) and payload["turn_id"].strip():
            turn_key = payload["turn_id"].strip()
        else:
            turn_key = self.new_turn_key(recorder)
        self._link_session(payload, recorder)
        if previous and previous != turn_key:
            self._close_refused_tools(recorder, previous)
        recorder.remember("turn_key", turn_key)
        recorder.turn_start(
            turn_key,
            attributes=self._base_attributes(payload),
            prompt=payload.get("prompt"),
        )

    @staticmethod
    def _link_session(payload, recorder):
        """The thread this session was forked from or runs under (item 15).

        Only the rollout's first line says, and it need not exist yet when
        ``SessionStart`` fires, so it is looked up at the first prompt.
        """
        if recorder.recall("link_checked"):
            return
        meta = codex_rollout.read_meta(
            codex_rollout.find_rollout(payload.get("session_id"), payload.get("transcript_path"))
            or ""
        )
        if meta is None:
            return
        recorder.remember("link_checked", True)
        parent = meta.get("forked_from_id") or meta.get("parent_thread_id")
        if isinstance(parent, str) and parent and parent != payload.get("session_id"):
            recorder.link_session(parent)

    def on_stop(self, payload, recorder):
        self._settle_results(payload, recorder, final=True)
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
        self._settle_results(payload, recorder, final=True)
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
        match_key = _match_key(payload)
        # Already started, if PreToolUse ran first; otherwise parked for it.
        started = recorder.waiting_tool(
            payload.get("tool_name") or "unknown", match_key, exact_only=True
        )
        if started:
            recorder.permission_requested(started)
        else:
            recorder.permission_requested(
                _permission_key(payload), match_key=match_key, repeatable=True
            )

    def on_pre_tool_use(self, payload, recorder):
        self._settle_results(payload, recorder)
        attributes = self._base_attributes(payload)
        attributes.update(_tool_detail(payload))
        recorder.tool_start(
            _tool_key(payload, recorder),
            payload.get("tool_name") or "unknown",
            attributes=attributes,
            tool_input=payload.get("tool_input"),
            permission_key=_permission_key(payload),
            match_key=_match_key(payload),
            repeatable=not payload.get("tool_use_id"),
        )

    def on_post_tool_use(self, payload, recorder):
        self._settle_results(payload, recorder)
        tool_use_id = payload.get("tool_use_id")
        turn_id = payload.get("turn_id")
        tool_input = payload.get("tool_input")
        finished = {
            "id": tool_use_id,
            "key": _tool_key(payload, recorder),
            "name": payload.get("tool_name"),
            "turn": turn_id,
            "command": codex_rollout.command_key(
                tool_input.get("command") if isinstance(tool_input, dict) else None
            ),
            "start": (recorder.open_tools().get(tool_use_id) or {}).get("start"),
            "end": now_nanos(),
            "attributes": self._base_attributes(payload),
        }
        response = payload.get("tool_response")
        recorded = self._recorded_result(payload, finished)
        if recorded is None and _is_empty(response) and tool_use_id and turn_id:
            # The log may be a moment behind. The call stays open and the next
            # hook closes it, at the time it really ended.
            recorder.revise("late_results", lambda late: ((late or []) + [finished], None))
            return
        self._finish_tool(recorder, finished, response, recorded)

    @staticmethod
    def _recorded_result(payload, finished):
        path = codex_rollout.find_rollout(
            session_id=payload.get("session_id"),
            transcript_path=payload.get("transcript_path"),
        )
        return codex_rollout.tool_result(
            path, finished["turn"], finished["id"], finished["command"], finished["start"]
        )

    def _settle_results(self, payload, recorder, final=False):
        """Close calls that were waiting for their result to be logged (item 28).

        ``final`` closes them regardless: the turn is over, so a result that is
        still not there is not coming.
        """
        if not recorder.recall("late_results"):
            return
        # Taken in one step, so two hooks at once cannot both close a call.
        waiting = recorder.revise("late_results", lambda late: ([], late or []))
        unsettled = []
        for finished in waiting:
            recorded = self._recorded_result(payload, finished)
            if recorded is None and not final:
                unsettled.append(finished)
            else:
                self._finish_tool(recorder, finished, None, recorded)
        if unsettled:
            recorder.revise("late_results", lambda late: ((late or []) + unsettled, None))

    @staticmethod
    def _finish_tool(recorder, finished, response, recorded):
        attributes = dict(finished["attributes"])
        error = _response_error(response)
        reported_ms = None
        if recorded:
            reported_ms = recorded["duration_ms"]
            attributes[semconv.TOOL_EXIT_CODE] = recorded["exit_code"]
            if recorded["stderr"]:
                recorder.text_attribute(attributes, semconv.TOOL_STDERR, recorded["stderr"])
            if recorded["exit_code"] and not error:
                error = "exited with status %d" % recorded["exit_code"]
            if _is_empty(response) and recorded["output"] is not None:
                response = recorded["output"]
                attributes[semconv.TOOL_RESULT_SOURCE] = "rollout"
        recorder.tool_end(
            finished["key"],
            tool_name=finished["name"],
            attributes=attributes,
            tool_output=response,
            ok=error is None,
            error=error,
            failure_type="error" if error else None,
            repeatable=not finished["id"],
            reported_ms=reported_ms,
            at_nanos=finished["end"],
        )

    # --- model requests ------------------------------------------------------

    def on_pre_model_request(self, payload, recorder):
        """Note when a request started. Subscribed only with ``llmRequestSpans``."""
        turn_id, key = payload.get("turn_id"), _request_key(payload)
        started = now_nanos()

        def change(turns):
            turns = dict(turns or {})
            _request_turn(turns, turn_id)["open"][key] = started
            return turns, None

        if turn_id and not _in_subagent_thread(payload):
            recorder.revise("model_requests", change)

    def on_post_model_request(self, payload, recorder):
        """Add up what the turn's requests used, and report one that failed.

        Kept for ``Stop`` rather than sent now: the turn's one ``llm`` span is
        where its tokens are counted. A subagent thread's are left to its
        rollout, which says which turn they belong to.
        """
        turn_id, key = payload.get("turn_id"), _request_key(payload)
        if not turn_id:
            return
        ended = now_nanos()
        # The first releases with this hook send no request id. The event's own
        # then tells an event played back from another request just like it.
        counted = key or recorder.event_id
        usage = codex_rollout.normalize_usage(payload.get("token_usage"))
        response_id = payload.get("response_id")

        def change(turns):
            turns = dict(turns or {})
            turn = _request_turn(turns, turn_id)
            started = turn["open"].pop(key, None)
            if counted and counted in turn["counted"]:
                return turns, started  # played back from the journal
            if usage:
                if counted:
                    turn["counted"] = (turn["counted"] + [counted])[-_MAX_TURN_REQUESTS:]
                total = turn["usage"] or {}
                turn["usage"] = {
                    name: value + (total.get(name) or 0) for name, value in usage.items()
                }
                turn["calls"] += 1
            if started:
                turn["duration_ms"] = (turn["duration_ms"] or 0) + (ended - started) // 1_000_000
            if usage and recorder.config.llm_request_spans:
                requests = turn["requests"]
                requests[response_id or counted or "%s/%d" % (turn_id, ended)] = {
                    "model": payload.get("model"), "usage": usage, "start": started, "end": ended,
                    "measured": bool(started), "named": bool(response_id),
                }
                while len(requests) > _MAX_TURN_REQUESTS:
                    del requests[next(iter(requests))]
            return turns, started

        started = None
        if not _in_subagent_thread(payload):
            started = recorder.revise("model_requests", change)
        if payload.get("status") == "failed":
            attributes = self._base_attributes(payload)
            attributes[semconv.LLM_REQUEST_PREFIX + "attempt"] = payload.get("attempt_number")
            attributes[semconv.LLM_REQUEST_PREFIX + "kind"] = payload.get("kind")
            recorder.llm_request_failed(
                counted or "%s/%d" % (turn_id, ended),
                model=payload.get("model"),
                start=started,
                error=text_of(payload.get("error")),
                attributes=attributes,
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
        own = payload.get("agent_transcript_path")
        task = codex_rollout.subagent_task(own) if recorder.config.capture_content else None
        if task:
            recorder.text_attribute(attributes, semconv.GEN_AI_PROMPT, task)
        recorder.subagent_end(
            payload.get("agent_id") or "subagent",
            attributes=attributes,
            status="completed",
            subagent_type=payload.get("agent_type"),
            ended_nanos=transcript.last_entry_nanos(own),
            output=payload.get("last_assistant_message"),
        )

    # --- everything else -----------------------------------------------------

    def on_pre_compact(self, payload, recorder):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
                semconv.COMPACT_PHASE: "pre",
            },
        )

    def on_post_compact(self, payload, recorder):
        recorder.event(
            "compact",
            {
                semconv.COMPACT_TRIGGER: payload.get("trigger"),
                semconv.CHAIN_COMPRESSION_EVENT: True,
                semconv.COMPACT_PHASE: "post",
            },
        )


#: Turns, and requests in one, whose measurements are kept in session state.
_MAX_REQUEST_TURNS = 8
_MAX_TURN_REQUESTS = 200


def _request_key(payload):
    """One attempt at one request, or ``""`` on a Codex that sends no id."""
    request_id = payload.get("request_id")
    return "%s/%s" % (request_id, payload.get("attempt_number") or 1) if request_id else ""


def _merge_requests(logged, hooked):
    """The rollout's requests with the hook's times, and the ones it lacks.

    Both name a request by its response id. A request that cannot be matched
    for want of one is only used when the rollout has none at all.
    """
    for request in logged:
        seen = hooked.get(request["key"])
        if seen and seen["measured"]:
            request.update(start=seen["start"], end=seen["end"], measured=True)
    known = {request["key"] for request in logged}
    matchable = not any(key.startswith("line-") for key in known)
    missing = [
        dict(seen, key=key) for key, seen in hooked.items()
        if key not in known and (not logged or (matchable and seen["named"]))
    ]
    if not missing:
        return logged
    return sorted(logged + missing, key=lambda request: request.get("end") or 0)


def _in_subagent_thread(payload):
    return payload.get("thread_id") not in (None, payload.get("session_id"))


def _request_turn(turns, turn_id):
    if turn_id not in turns:
        turns[turn_id] = {
            "open": {}, "counted": [], "usage": None, "calls": 0, "duration_ms": None,
            "requests": {},
        }
        while len(turns) > _MAX_REQUEST_TURNS:
            del turns[next(iter(turns))]
    return turns[turn_id]


def _is_empty(response):
    """Whether a ``tool_response`` says nothing about what the tool printed."""
    if isinstance(response, dict):
        return not any(isinstance(v, (str, list, dict)) and v for v in response.values())
    return not response or (isinstance(response, str) and not response.strip())


def _tool_key(payload, recorder):
    """``tool_use_id``; without it, the tool and its turn (item 4)."""
    return payload.get("tool_use_id") or "%s@%s" % (
        payload.get("tool_name") or "tool", payload.get("turn_id") or recorder.open_turn()[0]
    )


def _match_key(payload):
    return input_digest(payload.get("tool_name"), payload.get("tool_input"))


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
