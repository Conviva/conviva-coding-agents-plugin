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


def _is_prompt(entry):
    """A user entry that someone typed, as opposed to a tool result or meta."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    if "toolUseResult" in entry:
        return False
    message = entry.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(block, dict) and block.get("type") == "text" for block in content
        )
    return False


def usage_since(path, after_uuid=None, max_bytes=_MAX_USAGE_TAIL_BYTES):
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

    Returns ``{"model", "usage", "last_uuid", "calls", "truncated"}`` or
    ``None``. ``truncated`` is true when ``max_bytes`` ran out before either
    boundary was reached, so the totals are a lower bound.
    """
    if not path or not os.path.isfile(path):
        return None

    marker = after_uuid.encode("utf-8") if after_uuid else None
    responses = {}
    model = None
    last_uuid = None
    bounded = False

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
        if not after_uuid and _is_prompt(entry):
            bounded = True
            break
        if entry.get("type") not in (None, "assistant") or entry.get("isSidechain"):
            continue
        usage = _find_usage(entry)
        if not usage:
            continue
        normalized = _normalize_usage(usage)
        if not normalized:
            continue
        key = _message_key(entry)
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

    if not responses:
        return None
    totals = {name: sum(r[name] for r in responses.values()) for name in _TOKEN_KEYS}
    totals["total_tokens"] = sum(totals.values())
    truncated = not bounded and os.path.getsize(path) > max_bytes
    return {
        "model": model,
        "usage": totals,
        "last_uuid": last_uuid,
        "calls": len(responses),
        "truncated": truncated,
    }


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
        if entry is None or entry.get("type") != "user":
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
