# Conviva coding-agent telemetry plugin

The `conviva-telemetry` plugin exports coding-agent sessions, turns, tool calls
and model usage to Conviva as OTLP traces. This repository is a plugin
marketplace for Claude Code, Codex and Cursor, and a Gemini CLI extension
source. Admins point their agent at it once, and users get updates from it.

Requirements: macOS or Linux (Windows through WSL), with `python3` 3.9 or later.
Each user also needs a Conviva config file at `~/.conviva/agent-hooks.json`;
see `INSTALL.md` inside any plugin directory.

## Install

| Agent | Command or admin setting |
| --- | --- |
| Claude Code | `claude plugin marketplace add Conviva/conviva-coding-agents-plugin`, then `claude plugin install conviva-telemetry@conviva` |
| Codex | `codex plugin marketplace add Conviva/conviva-coding-agents-plugin`, then `codex plugin add conviva-telemetry@conviva` |
| Cursor | Dashboard → Plugins & MCPs → import a team marketplace from this repository |
| Gemini CLI | `gemini extensions install https://github.com/Conviva/conviva-coding-agents-plugin --auto-update` |

To push it to every machine instead, Claude Code admins add this to managed
settings:

```json
{
  "extraKnownMarketplaces": {
    "conviva": {
      "source": { "source": "github", "repo": "Conviva/conviva-coding-agents-plugin" },
      "autoUpdate": true
    }
  },
  "enabledPlugins": { "conviva-telemetry@conviva": true }
}
```

## Versions

`main` always holds the latest release. Each release is also a tag (`v1.2.0`,
`v1.3.0`, ...) with a GitHub release carrying the per-agent archives, their
SHA-256 sums and the Gemini CLI extension archives. To pin a version, add
`@v1.2.0` to the marketplace source (Claude Code and Codex) or pass
`--ref v1.2.0` (Gemini CLI). Release notes are in each plugin's `CHANGELOG.md`.

## Layout

```
.claude-plugin/marketplace.json   Claude Code catalog
.agents/plugins/marketplace.json  Codex catalog
.cursor-plugin/marketplace.json   Cursor catalog
plugins/<agent>/conviva-telemetry the plugin, one copy per agent
```
