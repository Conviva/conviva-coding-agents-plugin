"""Adapter registry.

One entry per supported coding agent. The key is what appears on the command
line (``conviva-agent-hook claude-code``) and in the ``agent.name`` attribute.
"""

from .base import Adapter
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .cursor import CursorAdapter
from .gemini_cli import GeminiCliAdapter

ADAPTERS = {
    ClaudeCodeAdapter.name: ClaudeCodeAdapter,
    CodexAdapter.name: CodexAdapter,
    CursorAdapter.name: CursorAdapter,
    GeminiCliAdapter.name: GeminiCliAdapter,
}

#: Spellings people will reasonably type or that an agent may pass through.
ALIASES = {
    "claude": "claude-code",
    "claude_code": "claude-code",
    "claudecode": "claude-code",
    "codex-cli": "codex",
    "openai-codex": "codex",
    "cursor-agent": "cursor",
    "gemini": "gemini-cli",
    "gemini_cli": "gemini-cli",
    "geminicli": "gemini-cli",
}


def get(name):
    """Instantiate the adapter for ``name``, or ``None`` if there isn't one."""
    if not name:
        return None
    key = str(name).strip().lower()
    key = ALIASES.get(key, key)
    factory = ADAPTERS.get(key)
    return factory() if factory else None


def names():
    return sorted(ADAPTERS)


__all__ = ["Adapter", "ADAPTERS", "ALIASES", "get", "names"]
