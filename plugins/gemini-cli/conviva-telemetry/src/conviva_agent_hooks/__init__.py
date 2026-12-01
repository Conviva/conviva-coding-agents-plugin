"""Conviva agent hooks — coding-agent hook callbacks to Conviva OTLP traces.

The engine behind the Claude Code, Codex, Cursor and Gemini CLI plugins that
sit beside it in ``src/``. Each plugin registers the same executable against
its own hook events; this package normalizes the four payload dialects into one
event model, assembles spans from them, and exports over OTLP to the Conviva
agent gateway.

Design constraints worth knowing before changing anything here:

* **A hook must never break the agent.** Every entry point catches everything
  and exits 0. A dropped trace is a bug; a blocked tool call is an outage.
* **A hook must never block on the network.** Hook events append spans to an
  on-disk spool; a detached flusher does the HTTP. The only synchronous export
  is at session end, where there is no next tool call to slow down.
* **Hooks are separate processes with no shared memory.** Span ids are derived
  deterministically from the agent's own identifiers (see :mod:`.ids`) so that
  a child span can name its parent without reading any state.
"""

__version__ = "1.2.0"

__all__ = ["__version__"]
