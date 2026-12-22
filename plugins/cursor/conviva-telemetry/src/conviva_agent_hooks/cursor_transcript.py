"""What Cursor's own transcript files can tell us.

Cursor writes each conversation to
``~/.cursor/projects/<project>/agent-transcripts/<conversation>/…jsonl`` and a
subagent's to ``<conversation>/subagents/<subagent conversation>.jsonl``. Lines
hold only ``role`` and ``message``: no tokens, no times, no ids. The path is
therefore the only record of which conversation a subagent belongs to.

Not a public format, so anything unexpected gives ``None``.
"""

import json
import os
import re

from .transcript import tail_lines

_SUBAGENT_PATH = re.compile(r"[/\\]agent-transcripts[/\\]([^/\\]+)[/\\]subagents[/\\]([^/\\]+)\.jsonl$")


def subagent_ids(path):
    """``(parent conversation, subagent conversation)`` from a transcript path."""
    match = _SUBAGENT_PATH.search(path) if isinstance(path, str) else None
    return (match.group(1), match.group(2)) if match else (None, None)


def last_user_prompt(path):
    """The newest user message's text, for a turn whose prompt hook never ran."""
    if not isinstance(path, str) or not os.path.isfile(path):
        return None
    for line in tail_lines(path, max_bytes=4 * 1024 * 1024):
        if b'"user"' not in line:
            continue
        try:
            entry = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("role") != "user":
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else message
        if isinstance(content, str):
            return content or None
        if isinstance(content, list):
            text = "\n".join(
                block["text"] for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            )
            if text:
                return text
    return None
