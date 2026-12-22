"""Reading token usage out of the Codex rollout file.

No Codex hook payload carries usage. But Codex writes every session to a
"rollout" log — ``$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<ts>-<session_id>.jsonl``
— and hooks are handed its path as ``transcript_path``. After every model
response the log gets a ``token_usage_record`` line::

    {"type": "token_usage_record",
     "payload": {"turn_id": "...", "response_id": "...",
                 "usage":            {...this one response...},
                 "turn_token_usage": {...running total for the turn...}}}

with the counters ``input_tokens``, ``cached_input_tokens``,
``cache_write_input_tokens``, ``output_tokens``, ``reasoning_output_tokens`` and
``total_tokens``.

Because ``turn_token_usage`` is cumulative, the newest record for a turn is
the whole turn's usage, so the file only has to be read back as far as that
record. ``turn_id`` is on every turn-scoped hook payload, so matching needs no
checkpoint.

The counters use OpenAI's convention, not Anthropic's: cached input is a
*subset* of ``input_tokens`` and reasoning is a subset of ``output_tokens``.
:func:`normalize_usage` maps them onto this package's convention (the one
:mod:`.transcript` produces and :mod:`.pricing` assumes), where
``input_tokens`` means uncached input only.

Codex also runs **subagent threads** inside a session — most often the
guardian that reviews approval requests (``thread_source: guardian_review``).
Each writes its own rollout file whose ``session_meta`` names the parent in
``parent_thread_id``, and whose usage records carry the parent's
``session_id`` and the parent turn in ``root_turn_id``. Their tokens are billed
like any other but never appear in the parent's rollout, so
:func:`subagent_rollouts` and :func:`subagent_turn_usage` find them and the
parent turn reports them, each thread under its own span. Hooks that fire
inside a subagent thread do not backfill (:func:`is_subagent_rollout`), so
nothing is counted twice.

The format is not a public contract, just like the Claude Code transcript.
Everything here is defensive: an unreadable or restructured log yields
``None``, and the turn simply carries no ``llm`` span.
"""

import glob
import hashlib
import json
import os
import re

from .transcript import tail_lines

#: Where Codex keeps its state when ``CODEX_HOME`` is not set.
DEFAULT_CODEX_HOME = os.path.join("~", ".codex")

#: Codex session ids are UUIDs. Anything else is refused before it reaches a
#: glob pattern.
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

#: How far back to look for the turn's newest usage record. It is written right
#: after each response, so in practice it is within the last few lines, but a
#: large tool output can sit between it and the end of the file.
_MAX_TAIL_BYTES = 8 * 1024 * 1024


def find_rollout(session_id=None, transcript_path=None, env=None):
    """The rollout file for this session, or ``None``.

    ``transcript_path`` from the hook payload wins. Codex sends it, but it is
    allowed to be null, so the fallback is to look the session up by id under
    ``$CODEX_HOME/sessions``.
    """
    if isinstance(transcript_path, str) and os.path.isfile(transcript_path):
        return transcript_path
    if not isinstance(session_id, str) or not _SAFE_SESSION_ID.match(session_id):
        return None
    env = os.environ if env is None else env
    home = os.path.expanduser(env.get("CODEX_HOME") or DEFAULT_CODEX_HOME)
    pattern = os.path.join(home, "sessions", "*", "*", "*", "rollout-*-%s.jsonl" % session_id)
    try:
        matches = glob.glob(pattern)
    except OSError:
        return None
    if not matches:
        return None
    # A resumed session can in principle have more than one file. Prefer the
    # one being written to.
    return max(matches, key=_mtime)


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def normalize_usage(usage):
    """Map a Codex usage block onto this package's token names.

    Returns ``None`` for anything that is not a usage block or is all zeros.
    """
    if not isinstance(usage, dict):
        return None

    def count(name):
        value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return max(int(value), 0)

    input_total = count("input_tokens")
    cache_read = count("cached_input_tokens")
    cache_write = count("cache_write_input_tokens")
    output = count("output_tokens")
    reasoning = count("reasoning_output_tokens")

    if not (input_total or cache_read or cache_write or output):
        return None

    uncached = max(input_total - cache_read - cache_write, 0)
    normalized = {
        "input_tokens": uncached,
        "output_tokens": output,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        # Reported for information. It is already part of output_tokens, which
        # is how it is billed, so pricing must not add it again.
        "reasoning_tokens": reasoning,
    }
    normalized["total_tokens"] = uncached + cache_read + cache_write + output
    return normalized


def _as_json(line):
    try:
        entry = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def turn_usage(path, turn_id, max_bytes=_MAX_TAIL_BYTES):
    """Token usage for one turn.

    Returns ``{"usage", "model", "calls", "response_id"}`` or ``None``.
    ``calls`` is the number of model responses in the turn, and is ``None``
    when the start of the turn lies beyond the part of the file that was read.
    ``model`` is ``None`` when the turn's ``turn_context`` was not reached.
    """
    if not path or not turn_id or not os.path.isfile(path):
        return None

    newest = None
    calls = 0
    model = None
    reached_start = False

    for line in tail_lines(path, max_bytes=max_bytes):
        # Cheap filter before parsing: most lines are tool output and
        # reasoning that do not mention this turn at all.
        if turn_id.encode("utf-8") not in line:
            continue
        entry = _as_json(line)
        if entry is None:
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict) or payload.get("turn_id") != turn_id:
            continue
        kind = entry.get("type")
        if kind == "token_usage_record":
            calls += 1
            if newest is None:
                newest = payload
        elif kind == "turn_context":
            if isinstance(payload.get("model"), str):
                model = payload["model"]
        elif kind == "event_msg" and payload.get("type") == "task_started":
            reached_start = True
            break

    if newest is None:
        return None
    # Older logs may lack the running total. The newest response alone is then
    # the best available figure, not the turn's, so the call count is dropped
    # to avoid presenting it as a full turn.
    usage = normalize_usage(newest.get("turn_token_usage"))
    if usage is None:
        usage = normalize_usage(newest.get("usage"))
        calls = 1
        reached_start = True
    if usage is None:
        return None
    return {
        "usage": usage,
        "model": model,
        "calls": calls if reached_start else None,
        "response_id": newest.get("response_id"),
    }


#: How far back a finished tool's own record is looked for. It is written as
#: the tool ends, so it is close to the end of the file.
_RESULT_TAIL_BYTES = 2 * 1024 * 1024


def _duration_ms(value):
    if not isinstance(value, dict):
        return None
    secs, nanos = value.get("secs"), value.get("nanos")
    if not isinstance(secs, (int, float)) or not isinstance(nanos, (int, float)):
        return None
    return secs * 1000 + nanos / 1_000_000


def command_key(command):
    """A digest to recognise a command by, without keeping the command.

    It can hold credentials, and a call waiting for its result sits in the
    state file, which is written with content capture off too.
    """
    if command is None:
        return None
    if isinstance(command, (list, tuple)):
        command = " ".join(str(part) for part in command)
    return hashlib.sha256(str(command).encode("utf-8", "replace")).hexdigest()[:32]


def _runs(item, wanted):
    """Whether a ``CommandExecution`` item ran the command with key ``wanted``.

    The item has the full argv (``["zsh", "-lc", "make"]``), the hook usually
    only the command line.
    """
    argv = item.get("command")
    if isinstance(argv, str):
        return command_key(argv) == wanted
    if not isinstance(argv, list) or not argv:
        return False
    return wanted in (command_key(argv[-1]), command_key(argv))


def tool_result(path, turn_id, tool_use_id=None, command=None, started_nanos=None,
                max_bytes=_RESULT_TAIL_BYTES):
    """What the rollout recorded about one finished tool call, or ``None``.

    MCP items carry the hook's call id. Command items have an id of their own
    (``exec-…``), so they are matched by command, taking the one that started
    closest to the hook's own start; identical commands stay apart that way.
    ``command`` is its :func:`command_key`.

    Returns ``{"output", "stderr", "exit_code", "duration_ms"}``. Output that
    Codex streamed while the command kept running is only in
    ``aggregated_output``: ``stdout`` is empty then.
    """
    if not path or not turn_id or not os.path.isfile(path):
        return None
    needle = turn_id.encode("utf-8")
    best, best_gap = None, None
    for line in tail_lines(path, max_bytes=max_bytes):
        if needle not in line:
            continue
        if b'"task_started"' in line:
            break
        if b'"item_completed"' not in line:
            continue
        entry = _as_json(line)
        payload = entry.get("payload") if entry else None
        item = payload.get("item") if isinstance(payload, dict) else None
        if not isinstance(item, dict) or payload.get("turn_id") != turn_id:
            continue
        if tool_use_id and item.get("id") == tool_use_id:
            best = item
            break
        if command is None or item.get("type") != "CommandExecution" or not _runs(item, command):
            continue
        began = payload.get("started_at_ms")
        if not isinstance(began, (int, float)) or not started_nanos:
            gap = 0
        else:
            gap = abs(began - started_nanos / 1_000_000)
            if began < started_nanos / 1_000_000 - 1000:
                continue  # an earlier run of the same command
        if best is None or gap < best_gap:
            best, best_gap = item, gap
    if best is None:
        return None
    exit_code = best.get("exit_code")
    result = best.get("result") if best.get("type") == "McpToolCall" else None
    return {
        "output": best.get("stdout") or best.get("aggregated_output") or result,
        "stderr": best.get("stderr") or None,
        "exit_code": exit_code if isinstance(exit_code, int) else None,
        "duration_ms": _duration_ms(best.get("duration")),
    }


_OPENS_REQUEST = ("function_call_output", "custom_tool_call_output", "task_started",
                  "user_message")


def turn_requests(path, turn_id, max_bytes=_MAX_TAIL_BYTES):
    """Every model response of a turn, oldest first (item 17).

    ``[{"key", "model", "usage", "end", "start", "tool_call_ids"}]``. A
    response's items are written before its usage record; what precedes them is
    what the model was answering.
    """
    from .transcript import _timestamp_nanos

    if not path or not turn_id or not os.path.isfile(path):
        return []
    found, current, model = [], None, None
    for line in tail_lines(path, max_bytes=max_bytes):
        if current is None and turn_id.encode("utf-8") not in line:
            continue
        entry = _as_json(line)
        payload = entry.get("payload") if entry else None
        if not isinstance(payload, dict):
            continue
        kind, what = entry.get("type"), payload.get("type")
        stamp = _timestamp_nanos(entry.get("timestamp"))
        if kind == "token_usage_record" and payload.get("turn_id") == turn_id:
            usage = normalize_usage(payload.get("usage"))
            current = {"key": payload.get("response_id") or "line-%s" % stamp, "model": None,
                       "usage": usage, "end": stamp, "start": None, "tool_call_ids": []}
            if usage:
                found.append(current)
        elif kind == "turn_context" and payload.get("turn_id") == turn_id:
            model = payload.get("model")
        elif current is not None and what in ("function_call", "custom_tool_call"):
            if current["start"] is None and payload.get("call_id"):
                current["tool_call_ids"].insert(0, payload["call_id"])
        elif current is not None and current["start"] is None and what in _OPENS_REQUEST:
            current["start"] = stamp
        if what == "task_started" and payload.get("turn_id") == turn_id:
            break
    for request in found:
        request["model"] = model if isinstance(model, str) else None
    return found[::-1]


def subtract(usage, already):
    """``usage`` minus what was already reported for the same turn.

    Codex can fire ``Stop`` more than once for one turn (a Stop hook may send
    the agent back to work). The running total then keeps growing, and only
    the growth is new.
    """
    if not already:
        return usage
    delta = {}
    for key, value in usage.items():
        previous = already.get(key) or 0
        delta[key] = max(int(value) - int(previous), 0)
    if not any(delta[key] for key in delta if key not in ("total_tokens", "reasoning_tokens")):
        return None
    return delta


# --- subagent threads ----------------------------------------------------------

#: Only the first line of a rollout is read to identify its thread; it is the
#: ``session_meta`` entry, which embeds the base instructions and so can be
#: tens of kilobytes.
_META_MAX_BYTES = 512 * 1024

#: ``rollout-<local timestamp>-<thread id>.jsonl``. The timestamp sorts
#: lexicographically in time order.
_ROLLOUT_NAME = re.compile(r"^rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-[A-Za-z0-9_-]+\.jsonl$")

#: Day directories are ``sessions/YYYY/MM/DD``.
_DAY_PARTS = (re.compile(r"^\d{4}$"), re.compile(r"^\d{2}$"), re.compile(r"^\d{2}$"))

#: Bound on the per-session cache of inspected file names.
_MAX_CACHED_NAMES = 4096


def read_meta(path):
    """The ``session_meta`` payload at the top of a rollout, or ``None``."""
    try:
        with open(path, "rb") as handle:
            head = handle.readline(_META_MAX_BYTES)
    except OSError:
        return None
    entry = _as_json(head)
    if not entry or entry.get("type") != "session_meta":
        return None
    payload = entry.get("payload")
    return payload if isinstance(payload, dict) else None


def is_subagent_rollout(path):
    """Whether ``path`` belongs to a subagent thread rather than a session."""
    meta = read_meta(path) if path else None
    return bool(meta and meta.get("parent_thread_id"))


def subagent_kind(meta):
    """A short name for what spawned the thread, e.g. ``guardian``."""
    source = meta.get("source")
    if isinstance(source, dict):
        sub = source.get("subagent")
        if isinstance(sub, dict) and sub:
            other = sub.get("other")
            if isinstance(other, str) and other:
                return other
            return next(iter(sub))
        if isinstance(sub, str) and sub:
            return sub
    thread_source = meta.get("thread_source")
    if isinstance(thread_source, str) and thread_source:
        return thread_source
    return "subagent"


def _day_dirs(parent_day):
    """``parent_day`` and every later ``YYYY/MM/DD`` directory beside it."""
    sessions = os.path.dirname(os.path.dirname(os.path.dirname(parent_day)))
    parts = os.path.relpath(parent_day, sessions).split(os.sep)
    if len(parts) != 3 or not all(rx.match(part) for rx, part in zip(_DAY_PARTS, parts)):
        return [parent_day]
    try:
        days = glob.glob(os.path.join(sessions, "[0-9]" * 4, "[0-9]" * 2, "[0-9]" * 2))
    except OSError:
        return [parent_day]
    floor = tuple(parts)
    return sorted(
        day for day in days
        if tuple(os.path.relpath(day, sessions).split(os.sep)) >= floor
    )


def subagent_rollouts(parent_path, session_id, cache=None):
    """The rollout files of subagent threads spawned by this session.

    Looks at rollouts created at or after the parent's, in its day directory
    and any later one, and keeps those whose ``session_meta`` names this
    session (or one of its subagents) as ``parent_thread_id``.

    ``cache`` maps file names already inspected to their verdict (a kind
    string for a subagent, ``False`` otherwise); a thread's meta never changes,
    so each file's first line is read once per session. Returns
    ``(children, cache)`` where ``children`` is a list of ``(path, kind)``.
    """
    cache = dict(cache or {})
    if not parent_path or not isinstance(session_id, str):
        return [], cache
    parent_name = os.path.basename(parent_path)
    match = _ROLLOUT_NAME.match(parent_name)
    if not match:
        return [], cache
    floor = match.group(1)
    parent_day = os.path.dirname(parent_path)

    candidates = []
    for day in _day_dirs(parent_day):
        try:
            names = os.listdir(day)
        except OSError:
            continue
        for name in names:
            found = _ROLLOUT_NAME.match(name)
            if not found or name == parent_name:
                continue
            if day == parent_day and found.group(1) < floor:
                continue
            candidates.append((found.group(1), name, os.path.join(day, name)))
    # Oldest first, so a nested subagent's parent is known before it is seen.
    candidates.sort()

    family = {session_id}
    for _, name, path in candidates:
        if name in cache:
            continue
        meta = read_meta(path)
        if meta is None:
            # Possibly still being created; look again next time.
            continue
        thread_id = meta.get("id")
        if meta.get("parent_thread_id") in family:
            cache[name] = subagent_kind(meta)
        else:
            cache[name] = False
        if cache[name] and isinstance(thread_id, str):
            family.add(thread_id)

    if len(cache) > _MAX_CACHED_NAMES:
        cache = {name: kind for name, kind in cache.items() if kind}

    children = [(path, cache[name]) for _, name, path in candidates if cache.get(name)]
    return children, cache


#: How far into a subagent's rollout its task is looked for.
_TASK_MAX_BYTES = 4 * 1024 * 1024


def subagent_task(path):
    """The task a subagent thread was given, from the top of its own rollout.

    The spawning call's arguments can be encrypted, but the thread's first user
    message is what the subagent actually read (action item 26). A forked
    thread starts with a copy of its parent's history; the entries before
    ``subagent_history_start_ordinal`` are skipped, or the parent's own prompt
    would be reported as the task.
    """
    meta = read_meta(path) if path else None
    if not meta or not meta.get("parent_thread_id"):
        return None
    own_from = meta.get("subagent_history_start_ordinal")
    own_from = own_from if isinstance(own_from, int) else 0
    read = 0
    try:
        with open(path, "rb") as handle:
            for number, line in enumerate(handle):
                read += len(line)
                if read > _TASK_MAX_BYTES:
                    return None
                if number < own_from or b'"UserMessage"' not in line:
                    continue
                entry = _as_json(line)
                payload = entry.get("payload") if entry else None
                item = payload.get("item") if isinstance(payload, dict) else None
                if not isinstance(item, dict) or item.get("type") != "UserMessage":
                    continue
                content = item.get("content")
                if isinstance(content, str):
                    return content or None
                text = "\n".join(
                    block["text"] for block in content or ()
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                )
                return text or None
    except (OSError, TypeError):
        pass
    return None


def subagent_turn_usage(path, session_id, root_turn_id, max_bytes=_MAX_TAIL_BYTES):
    """Usage of each subagent turn in ``path`` that ran for ``root_turn_id``.

    Returns a list of ``{"turn_id", "usage", "model", "calls"}``, one per
    subagent turn, using that turn's newest running total.
    """
    if not path or not root_turn_id or not os.path.isfile(path):
        return []
    needle = root_turn_id.encode("utf-8")
    newest = {}
    calls = {}
    models = {}
    order = []
    for line in tail_lines(path, max_bytes=max_bytes):
        if needle not in line and b"turn_context" not in line:
            continue
        entry = _as_json(line)
        if entry is None:
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = entry.get("type")
        turn_id = payload.get("turn_id")
        if kind == "token_usage_record":
            if payload.get("root_turn_id") != root_turn_id:
                continue
            if session_id and payload.get("session_id") not in (None, session_id):
                continue
            if not isinstance(turn_id, str):
                continue
            calls[turn_id] = calls.get(turn_id, 0) + 1
            if turn_id not in newest:
                newest[turn_id] = payload
                order.append(turn_id)
        elif kind == "turn_context" and turn_id in newest and turn_id not in models:
            if isinstance(payload.get("model"), str):
                models[turn_id] = payload["model"]

    found = []
    for turn_id in reversed(order):
        record = newest[turn_id]
        usage = normalize_usage(record.get("turn_token_usage"))
        if usage is None:
            usage = normalize_usage(record.get("usage"))
        if usage is None:
            continue
        found.append({
            "turn_id": turn_id,
            "usage": usage,
            "model": models.get(turn_id),
            "calls": calls.get(turn_id),
        })
    return found
