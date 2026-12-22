"""Reading token usage out of the Claude Code transcript.

Matrix items 18 and 19 (token counts, cache tokens) are marked reachable on
Claude Code *only via the transcript*. No Claude Code hook payload carries
usage — but ``Stop`` and ``SubagentStop`` hand over ``transcript_path``, and the
transcript is JSONL where each assistant entry carries the real ``usage`` block
the API returned.

So this is the one place the plugin gets ground truth for tokens on Claude
Code, and by extension the only place a derived cost has real inputs.

Two things shape the implementation:

* Transcripts grow to megabytes over a long session and this runs inside a
  hook, so the file is read **backwards** from the end and stops as soon as it
  has what it needs, rather than parsing the whole thing.
* The format is not a public contract. Everything is defensive; an unreadable
  or restructured transcript yields ``None`` and the span simply carries no
  token attributes.
"""

import json
import os
import re

#: Read the tail in chunks this size. A few assistant entries with content
#: comfortably fit, and the common case is satisfied by the first chunk.
_CHUNK_BYTES = 256 * 1024

#: Never read more than this from the end, however long the session got.
_MAX_TAIL_BYTES = 4 * 1024 * 1024


def tail_lines(path, max_bytes=_MAX_TAIL_BYTES):
    """Yield complete lines from the end of ``path``, newest first.

    Shared with :mod:`.codex_rollout`, which reads Codex's session log the same
    way.
    """
    try:
        size = os.path.getsize(path)
        handle = open(path, "rb")
    except OSError:
        return
    try:
        position = size
        remainder = b""
        read = 0
        while position > 0 and read < max_bytes:
            step = min(_CHUNK_BYTES, position, max_bytes - read)
            position -= step
            read += step
            handle.seek(position)
            block = handle.read(step) + remainder
            lines = block.split(b"\n")
            # The first element may be a partial line continuing further back;
            # hold it over until the next chunk supplies its beginning.
            remainder = lines[0] if position > 0 else b""
            start = 1 if position > 0 else 0
            for line in reversed(lines[start:]):
                if line.strip():
                    yield line
        if remainder.strip():
            yield remainder
    finally:
        handle.close()


def _as_json(line):
    try:
        entry = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def _find_usage(entry):
    """Locate a ``usage`` mapping wherever this transcript version put it."""
    for container in (entry, entry.get("message")):
        if isinstance(container, dict):
            usage = container.get("usage")
            if isinstance(usage, dict):
                return usage
    return None


def _normalize_usage(usage):
    """Map an Anthropic ``usage`` block onto this package's token names."""

    def count(*names):
        for name in names:
            value = usage.get(name)
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                return int(value)
        return 0

    normalized = {
        "input_tokens": count("input_tokens"),
        "output_tokens": count("output_tokens"),
        "cache_read_tokens": count("cache_read_input_tokens"),
        "cache_write_tokens": count("cache_creation_input_tokens"),
    }
    # An entry with every counter at zero is a placeholder, not a real call.
    if not any(normalized.values()):
        return None
    normalized["total_tokens"] = (
        normalized["input_tokens"]
        + normalized["output_tokens"]
        + normalized["cache_read_tokens"]
        + normalized["cache_write_tokens"]
    )
    return normalized


def last_assistant_usage(path):
    """Usage from the most recent assistant entry.

    Returns ``{"model": str|None, "usage": {...}, "stop_reason": str|None}`` or
    ``None`` when the transcript has nothing usable.
    """
    if not path or not os.path.isfile(path):
        return None
    for line in tail_lines(path):
        entry = _as_json(line)
        if entry is None:
            continue
        if entry.get("type") not in (None, "assistant"):
            continue
        usage = _find_usage(entry)
        if not usage:
            continue
        normalized = _normalize_usage(usage)
        if not normalized:
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        return {
            "model": message.get("model") or entry.get("model"),
            "usage": normalized,
            "stop_reason": message.get("stop_reason") or entry.get("stop_reason"),
        }
    return None


#: How far back :func:`usage_since` may read. Larger than the default because a
#: single long turn (big file reads, long tool output) can exceed 4 MB, and
#: lines that cannot matter are skipped without being parsed.
_MAX_USAGE_TAIL_BYTES = 16 * 1024 * 1024

_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _message_key(entry):
    """Identity of the API response an assistant entry belongs to.

    Claude Code writes one transcript line per content block (thinking, text,
    each ``tool_use``) and repeats the response's full ``usage`` on every one
    of them, so summing lines counts one request two or three times over.
    ``message.id`` is the response id and is shared by those lines.
    """
    message = entry.get("message")
    if isinstance(message, dict) and message.get("id"):
        return "msg:" + str(message["id"])
    if entry.get("requestId"):
        return "req:" + str(entry["requestId"])
    # No id at all: count the line on its own rather than guess.
    return "line:" + str(entry.get("uuid") or id(entry))


#: What Claude Code writes as a user entry when Esc stops a turn. It is the
#: only trace an interrupt leaves: no ``Stop`` hook fires for that turn.
#: Seen as ``[Request interrupted by user]`` and ``… for tool use]``.
_INTERRUPT_MARKER = "[Request interrupted by user"


def _user_texts(entry):
    """The text blocks of a main-loop user entry, or ``None`` if it is not one."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return None
    if "toolUseResult" in entry:
        return None
    message = entry.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [
            block.get("text") or ""
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
    return None


def _is_interrupt(entry):
    """The marker Claude Code leaves when the user stops a turn."""
    texts = [text.strip() for text in (_user_texts(entry) or ()) if text.strip()]
    return bool(texts) and all(text.startswith(_INTERRUPT_MARKER) for text in texts)


def _is_prompt(entry):
    """A user entry that someone typed, as opposed to a tool result or meta.

    The interrupt marker is a user entry with text too, but it ends a turn
    rather than starting one, so it is not a prompt.
    """
    texts = _user_texts(entry)
    if not texts or not any(text.strip() for text in texts):
        return False
    return not _is_interrupt(entry)


def _note_request(requests, entry, key=None, usage=None):
    """Fold one entry, met newest first, into the per-request list (item 17).

    A response's lines are stamped as they complete, so its newest line is its
    end, and the entry just before its oldest line is what the model was
    answering, which is its start.
    """
    stamp = _timestamp_nanos(entry.get("timestamp"))
    last = requests[-1] if requests else None
    if key is None or (last and last["key"] != key):
        if last and last["start"] is None:
            last["start"] = stamp
    if key is None:
        return
    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    if not last or last["key"] != key:
        last = {"key": key, "model": message.get("model"), "usage": usage, "end": stamp,
                "start": None, "tool_call_ids": [], "stop_reason": message.get("stop_reason")}
        requests.append(last)
    content = message.get("content")
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
            last["tool_call_ids"].insert(0, block["id"])


def usage_since(
    path, after_uuid=None, max_bytes=_MAX_USAGE_TAIL_BYTES, skip_newest_prompt=False,
    requests=None,
):
    """Sum usage over the API calls made since the previous turn ended.

    A single Claude Code turn is several API round-trips — one per tool-use
    cycle — so the turn's real cost is the sum over the responses that turn
    added, not just the last one. Each response is counted **once**, however
    many transcript lines it was split across (see :func:`_message_key`).

    Scanning runs newest-first and stops at the first of:

    * ``after_uuid``, the entry the previous ``Stop`` ended on. Anything newer
      was billed since then, including a turn that was interrupted before its
      own ``Stop`` could fire.
    * Without a checkpoint (first turn, resumed session, lost state): the
      prompt that started the current turn, so earlier history is not
      attributed to it.

    Subagent (sidechain) entries are skipped; ``SubagentStop`` reports those.

    ``skip_newest_prompt`` is for closing a turn that was interrupted, from the
    ``UserPromptSubmit`` of the turn after it. By then the transcript may
    already hold the new prompt, which would otherwise end the scan before it
    reached the interrupted turn's responses. A prompt met before any response
    or interrupt marker is that new prompt and is stepped over once. Pass the
    new prompt's text instead of ``True`` to step over it only on a match.

    Returns ``{"model", "usage", "last_uuid", "calls", "truncated",
    "interrupted"}`` or ``None``. ``usage`` is ``None`` when the range held no
    billed response. ``truncated`` is true when ``max_bytes`` ran out before
    either boundary was reached, so the totals are a lower bound.
    ``interrupted`` is true when the range holds Claude Code's interrupt
    marker.

    A list passed as ``requests`` is filled with each response on its own,
    newest first; see :func:`_note_request`.
    """
    if not path or not os.path.isfile(path):
        return None

    marker = after_uuid.encode("utf-8") if after_uuid else None
    responses = {}
    model = None
    last_uuid = None
    bounded = False
    interrupted = False
    skip_prompt = bool(skip_newest_prompt)
    skip_text = skip_newest_prompt.strip() if isinstance(skip_newest_prompt, str) else None

    for line in tail_lines(path, max_bytes=max_bytes):
        # Most lines are tool results, attachments and bookkeeping. Parse only
        # those that could change the answer.
        if not (
            last_uuid is None
            or b'"usage"' in line
            or b'"user"' in line
            or (marker is not None and marker in line)
        ):
            continue
        entry = _as_json(line)
        if entry is None:
            continue
        uuid = entry.get("uuid")
        if after_uuid and uuid == after_uuid:
            bounded = True
            break
        if last_uuid is None and uuid:
            last_uuid = uuid
        if _is_interrupt(entry):
            interrupted = True
            continue
        if not after_uuid and _is_prompt(entry):
            skip_prompt, skipping = False, skip_prompt and not responses and not interrupted
            if skipping and skip_text is not None:
                skipping = "\n".join(_user_texts(entry)).strip() == skip_text
            if skipping:
                continue
            bounded = True
            if requests is not None:
                _note_request(requests, entry)
            break
        if entry.get("type") not in (None, "assistant") or entry.get("isSidechain"):
            if requests is not None and entry.get("type") == "user":
                _note_request(requests, entry)
            continue
        usage = _find_usage(entry)
        if not usage:
            continue
        normalized = _normalize_usage(usage)
        if not normalized:
            continue
        key = _message_key(entry)
        if requests is not None:
            _note_request(requests, entry, key, normalized)
        previous = responses.get(key)
        if previous is None:
            responses[key] = normalized
        else:
            # Same response seen again. The counts should be identical; if a
            # streaming line carried a partial count, keep the larger one.
            for name in _TOKEN_KEYS:
                previous[name] = max(previous[name], normalized[name])
        if model is None:
            message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            model = message.get("model") or entry.get("model")

    if not responses and not interrupted:
        return None
    totals = None
    if responses:
        totals = {name: sum(r[name] for r in responses.values()) for name in _TOKEN_KEYS}
        totals["total_tokens"] = sum(totals.values())
    truncated = not bounded and os.path.getsize(path) > max_bytes
    return {
        "model": model,
        "usage": totals,
        "last_uuid": last_uuid,
        "calls": len(responses),
        "truncated": truncated,
        "interrupted": interrupted,
    }


def subagent_usage(
    path, after_uuid=None, agent_id=None, skip_keys=(), max_bytes=_MAX_USAGE_TAIL_BYTES,
    requests=None,
):
    """Sum usage over every API call a subagent made (action item B2).

    A subagent is a loop of its own: one call per tool-use cycle, each written
    to its transcript like the main loop's. Reading only the last response
    undercounted every subagent that made more than one call. Each response
    is counted once, by the same rule as :func:`usage_since`.

    ``path`` is the subagent's own transcript (``agent_transcript_path``),
    where every line belongs to it. When only the main transcript is
    available, pass ``agent_id``: older Claude Code versions wrote subagent
    lines inline there, marked ``isSidechain`` and carrying ``agentId``, and
    only those lines are counted.

    ``after_uuid`` is where the previous ``SubagentStop`` for this agent ended,
    so an agent that is resumed and stops again reports only what it added.
    ``skip_keys`` are response keys an earlier stop already reported; they are
    skipped wherever they appear, for transcripts whose lines carry no uuid.

    Returns ``{"model", "usage", "last_uuid", "calls", "keys", "truncated"}``
    or ``None`` when the range holds no new billed response.
    """
    if not path or not os.path.isfile(path):
        return None
    skip = set(skip_keys or ())
    marker = after_uuid.encode("utf-8") if after_uuid else None
    wanted_agent = agent_id.encode("utf-8") if agent_id else None
    responses = {}
    model = None
    last_uuid = None
    bounded = False
    for line in tail_lines(path, max_bytes=max_bytes):
        if marker is not None and marker in line:
            entry = _as_json(line)
            if entry is not None and entry.get("uuid") == after_uuid:
                bounded = True
                break
        if b'"usage"' not in line and (requests is None or b'"user"' not in line):
            continue
        if wanted_agent is not None and wanted_agent not in line:
            continue
        entry = _as_json(line)
        if entry is None or entry.get("type") not in (None, "assistant"):
            if entry is not None and requests and entry.get("type") == "user":
                _note_request(requests, entry)
            continue
        if agent_id is not None and not (
            entry.get("isSidechain") and entry.get("agentId") == agent_id
        ):
            continue
        usage = _find_usage(entry)
        normalized = _normalize_usage(usage) if usage else None
        if not normalized:
            continue
        key = _message_key(entry)
        if key in skip:
            continue
        if requests is not None:
            _note_request(requests, entry, key, normalized)
        if last_uuid is None and entry.get("uuid"):
            last_uuid = entry["uuid"]
        previous = responses.get(key)
        if previous is None:
            responses[key] = normalized
        else:
            for name in _TOKEN_KEYS:
                previous[name] = max(previous[name], normalized[name])
        if model is None:
            message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            model = message.get("model") or entry.get("model")
    if not responses:
        return None
    totals = {name: sum(r[name] for r in responses.values()) for name in _TOKEN_KEYS}
    totals["total_tokens"] = sum(totals.values())
    return {
        "model": model,
        "usage": totals,
        "last_uuid": last_uuid,
        "calls": len(responses),
        "keys": sorted(responses),
        "truncated": not bounded and os.path.getsize(path) > max_bytes,
    }


#: Subagent ids reach a file name, so only plain ones are used.
_SAFE_AGENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

#: Tool results Claude Code writes when the user answers No to a permission
#: prompt. The first is the model-facing text; the second is ``toolUseResult``.
_REJECTION_MARKERS = (
    "The user doesn't want to proceed with this tool use",
    "User rejected tool use",
)


def is_rejection(text):
    """Whether a tool result or error is Claude Code's 'user said No'."""
    return isinstance(text, str) and any(marker in text for marker in _REJECTION_MARKERS)


def _timestamp_nanos(value):
    """``2026-11-25T17:27:22.707Z`` → Unix nanoseconds, or ``None``."""
    if not isinstance(value, str) or not value:
        return None
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(parsed.timestamp() * 1_000_000_000)


def _result_text(block):
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text") or ""
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def tool_results(path, tool_use_ids, max_bytes=_CHUNK_BYTES * 4):
    """What the transcript says became of each tool call in ``tool_use_ids``.

    Returns ``{tool_use_id: {"rejected": bool, "is_error": bool, "at": nanos}}``
    for the ids that have a result. A tool the user refused has a result even
    though no ``PostToolUse`` fired for it, and ``at`` is when the refusal was
    written, which is when the wait for approval ended.
    """
    wanted = {key for key in tool_use_ids if key}
    found = {}
    if not wanted or not path or not os.path.isfile(path):
        return found
    for line in tail_lines(path, max_bytes=max_bytes):
        if len(found) == len(wanted):
            break
        if b'"tool_result"' not in line:
            continue
        entry = _as_json(line)
        if entry is None or entry.get("type") != "user":
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        summary = entry.get("toolUseResult")
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            key = block.get("tool_use_id")
            if key not in wanted or key in found:
                continue
            found[key] = {
                "rejected": is_rejection(_result_text(block)) or is_rejection(summary),
                "is_error": bool(block.get("is_error")),
                "at": _timestamp_nanos(entry.get("timestamp")),
            }
    return found


def subagent_meta(agent_transcript_path=None, transcript_path=None, agent_id=None):
    """What Claude Code noted about a subagent when it started it.

    ``<session>/subagents/agent-<id>.meta.json`` sits beside the subagent's own
    transcript and names the tool call that spawned it (``toolUseId``), which
    no hook payload does, and how deep it is nested (``spawnDepth``).
    Returns ``{"tool_use_id", "depth"}``, each possibly ``None``.
    """
    path = None
    if isinstance(agent_transcript_path, str) and agent_transcript_path.endswith(".jsonl"):
        path = agent_transcript_path[: -len(".jsonl")] + ".meta.json"
    elif (
        isinstance(transcript_path, str)
        and transcript_path.endswith(".jsonl")
        and isinstance(agent_id, str)
        and _SAFE_AGENT_ID.match(agent_id)
    ):
        path = os.path.join(
            transcript_path[: -len(".jsonl")], "subagents", "agent-%s.meta.json" % agent_id
        )
    loaded = None
    if path:
        try:
            with open(path, "rb") as handle:
                loaded = _as_json(handle.read(64 * 1024))
        except OSError:
            pass
    loaded = loaded or {}
    tool_use_id, depth = loaded.get("toolUseId"), loaded.get("spawnDepth")
    return {
        "tool_use_id": tool_use_id if isinstance(tool_use_id, str) and tool_use_id else None,
        "depth": depth if isinstance(depth, int) and not isinstance(depth, bool) else None,
    }


def last_entry_nanos(path):
    """When the newest timestamped line of a transcript or rollout was written."""
    if not isinstance(path, str) or not os.path.isfile(path):
        return None
    for line in tail_lines(path, max_bytes=_CHUNK_BYTES * 4):
        if b'"timestamp"' not in line:
            continue
        entry = _as_json(line)
        stamp = _timestamp_nanos(entry.get("timestamp")) if entry else None
        if stamp:
            return stamp
    return None


#: A fork's copied history is at the top of its file.
_FORK_HEAD_LINES = 200


def forked_from(path, session_id):
    """The session this transcript was forked from, or ``None``.

    No hook payload names it. A fork starts with a copy of the original's
    entries, which either say ``forkedFrom`` or keep the original's
    ``sessionId``.
    """
    if not isinstance(path, str) or not session_id:
        return None
    try:
        with open(path, "rb") as handle:
            for number, line in enumerate(handle):
                if number >= _FORK_HEAD_LINES:
                    break
                entry = _as_json(line)
                if not entry:
                    continue
                origin = entry.get("forkedFrom")
                if isinstance(origin, dict):
                    origin = origin.get("sessionId")
                for candidate in (origin, entry.get("sessionId")):
                    if isinstance(candidate, str) and candidate and candidate != session_id:
                        return candidate
    except OSError:
        pass
    return None


def prompt_origin(path, prompt_id, max_bytes=_MAX_USAGE_TAIL_BYTES):
    """Who sent the prompt ``prompt_id``: ``{"source", "prompt_source"}`` or ``None``.

    No hook payload says whether a person typed a prompt. The transcript does:
    ``origin.kind`` (``human``, ``task-notification``, ``peer``) and
    ``promptSource`` (``typed``, ``system``, ``sdk``). A headless prompt has
    only the second. Every entry of a turn can share its prompt id, so the
    oldest one is the prompt that started it.
    """
    if not path or not prompt_id or not os.path.isfile(path):
        return None
    wanted = prompt_id.encode("utf-8")
    found = None
    for line in tail_lines(path, max_bytes=max_bytes):
        if b'"promptSource"' not in line or wanted not in line:
            continue
        entry = _as_json(line)
        if entry is None or entry.get("type") != "user" or entry.get("isMeta"):
            continue
        if entry.get("promptId") != prompt_id:
            continue
        origin = entry.get("origin")
        kind = origin.get("kind") if isinstance(origin, dict) else None
        prompt_source = entry.get("promptSource")
        prompt_source = prompt_source if isinstance(prompt_source, str) else None
        source = kind if isinstance(kind, str) and kind else prompt_source
        if source:
            found = {"source": source, "prompt_source": prompt_source}
    return found


def claude_code_version(path, max_bytes=_CHUNK_BYTES // 4):
    """The Claude Code version stamped on the newest transcript lines."""
    if not path or not os.path.isfile(path):
        return None
    for line in tail_lines(path, max_bytes=max_bytes):
        if b'"version"' not in line:
            continue
        entry = _as_json(line)
        version = entry.get("version") if entry else None
        if isinstance(version, str) and version:
            return version
    return None


def last_user_prompt(path):
    """The most recent user message text, for turn-level prompt capture."""
    if not path or not os.path.isfile(path):
        return None
    for line in tail_lines(path, max_bytes=_CHUNK_BYTES * 4):
        entry = _as_json(line)
        if entry is None or entry.get("type") != "user" or _is_interrupt(entry):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                block.get("text")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            joined = "\n".join(part for part in parts if part)
            if joined:
                return joined
    return None
