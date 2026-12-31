# Installing the Conviva coding-agent telemetry plugin

This plugin makes your coding agent report what it did — sessions, turns, tool
calls, subagents, tokens where the agent exposes them — to Conviva as
OpenTelemetry traces.

It works in two ways at once:

- **Hooks** (every agent): the plugin turns the agent's hook events into spans,
  and scrubs credentials before sending.
- **Native OpenTelemetry** (Claude Code and Codex; Gemini CLI with
  `--native-otel-gemini`; Cursor has none): the installer turns on the agent's
  own trace export and points it at the same place. These spans add request
  latency, time to first token and retries. They are sent by the agent
  directly, so the plugin's credential scrubbing does not apply to them. See
  [Native OpenTelemetry traces](#native-opentelemetry-traces).

Choose a native plugin or extension bundle if you want it to appear in your
agent's plugin UI. The standalone shell installers below instead register
user-level hooks directly. Both paths run the same telemetry engine.

## Authorize the standalone Codex hooks at install time

Run this as the user who will run Codex, after reviewing the bundled hooks
and approving telemetry collection. By default it includes prompts, tool
arguments and model output. See the content controls below.

```sh
sh install-conviva-codex.sh
# From a checkout, use sh scripts/install.sh codex
```

Standalone installs that include Codex authorize the bundled hooks by default.
Use `--no-trust-codex-hooks` to skip authorization and review them in `/hooks`.
This does not revoke existing approvals or disable native trace export.
The previous `--trust-codex-hooks` flag still works. Dry runs, uninstall and
background repairs never grant trust.

Before changing your installation, the installer checks the Codex executables
bundled with ChatGPT and Codex on macOS, then Codex on PATH. It tests all
bundled events and verifies saved approvals in a temporary home. It uses the
first compatible executable. To select a specific installation, set
`CONVIVA_CODEX_BIN` to its absolute path. The installer will only try that
executable. It checks the executable format, owner, and write permissions
of the file and its directories. These checks do not verify a publisher
signature. Only use a Codex installation you trust.

Reinstalls keep existing commands in their original slots, including shared
groups. Only missing events are appended. Disabled hooks stay disabled even
when trusted. Review modified or duplicate Conviva entries before reinstalling.
The installer verifies saved approvals in a fresh process.
Restart Codex to load changes. This check does not test telemetry delivery.

If no suitable executable is available or Codex cannot confirm approval,
installation continues. Review the Conviva entries in `/hooks` after restarting
Codex. Existing approvals are kept. If hooks are disabled in `[features]`,
the installer leaves them disabled and skips approval.

If automatic setup detects an unsafe configuration, such as a symlinked
`config.toml`, invalid configuration or a different `CODEX_HOME`, it skips
Codex before editing its settings. Other agents still install. The command
returns nonzero so you can correct the issue and retry.

An existing config is backed up before the authorization write. Reconcile any
later edits before restoring that backup. Uninstall removes the commands and
leaves Codex's stored trust decisions in place.

## Native local plugins and extension

Run `./scripts/build-release.sh` from this package to generate self-contained
bundles in `dist/plugins/<agent>/conviva-telemetry/` and matching zip files in
`dist/`. Each bundle includes the engine, hook wrapper, native manifest, and
hook definitions. Share the relevant zip or use the local directory.

| Agent | Local installation | Where to find it |
|---|---|---|
| Cursor | Copy `dist/plugins/cursor/conviva-telemetry` to `~/.cursor/plugins/local/conviva-telemetry`, then reload Cursor | Customize → Plugins |
| Codex | Run `codex plugin marketplace add <absolute-path-to-packages/coding-agents/dist>`; install `conviva-telemetry` from the `Conviva Local` source in the Codex Plugins browser | Plugins browser |
| Claude Code | Run `claude plugin marketplace add <absolute-path-to-packages/coding-agents/dist>` then `claude plugin install conviva-telemetry@conviva-local` | `/plugin` → Installed |
| Gemini CLI | Run `gemini extensions install <absolute-path-to-packages/coding-agents/dist/plugins/gemini-cli/conviva-telemetry>` | `/extensions list` |

Restart the agent after installing. Cursor can also use **Developer: Reload
Window**. Cursor local imports may need to be enabled by your team admin.
Codex asks you to review and trust plugin hooks before it runs them. Gemini
copies the extension on install; use `gemini extensions update conviva-telemetry`
after rebuilding.

If you previously used a standalone shell installer for the same agent, remove
its hook entries before enabling the native plugin, or both copies will report
the same events. For example:

```sh
~/.conviva/coding-agents/current/scripts/install.sh cursor --uninstall
```

The other agent names are `codex`, `claude-code`, and `gemini-cli`.

## Standalone hook installers

You need **one file** to install standalone hooks. No repository access, no
`pip install`, no network anything except the traces themselves.

| Your agent | File to run |
|---|---|
| Claude Code | `install-conviva-claude-code.sh` |
| Codex CLI | `install-conviva-codex.sh` |
| Cursor | `install-conviva-cursor.sh` |
| Gemini CLI | `install-conviva-gemini-cli.sh` |
| More than one | `install-conviva-all.sh` |

## Requirements

- macOS or Linux (on Windows, run it inside WSL)
- Python 3.9 or newer on `PATH` as `python3` — check with `python3 -V`
  (if yours lives elsewhere: `CONVIVA_PYTHON=/path/to/python3 sh install-….sh`)
- The agent itself, already run at least once, so its config directory exists

## Install

```sh
sh install-conviva-cursor.sh
```

That is the whole thing. It prints what it did and finishes by sending one test
span, so you know it works before you close the terminal:

```
Conviva coding-agent telemetry 1.7.0
Installed 1.7.0 to ~/.conviva/coding-agents/1.7.0
Installed into ~/.cursor/hooks.json

cursor       project eeQqMxPxoIZWpHl4OpkY2
             export OK

export OK — 1 test span(s) accepted
```

**Restart any agent session that was already running.** All four agents read
their hook config at startup.

Want to see exactly what it would change first?

```sh
sh install-conviva-cursor.sh --dry-run
```

## What it changes

Three things, all in your home directory. Nothing is installed system-wide and
nothing needs `sudo`.

1. **The plugin files** go to `~/.conviva/coding-agents/<version>/`, with a
   `current` symlink. They are copied out of the installer, so you can delete
   the installer afterwards.

2. **Your agent's hook config** gets the Conviva entries merged in:

   | Agent | File |
   |---|---|
   | Claude Code | `~/.claude/settings.json` |
   | Codex CLI | `~/.codex/hooks.json` |
   | Cursor | `~/.cursor/hooks.json` |
   | Gemini CLI | `~/.gemini/settings.json` |

   Merged, not replaced: hooks you wrote yourself are left alone, and the file
   is copied to `<name>.conviva-backup` before it is touched.

   The entries are also **kept** there. If a dotfile sync, a reset or anything
   else takes them out, the next flush from any agent puts them back. Run with
   no agents named, the installer also gives hooks to an agent you install
   later; naming agents (`install.sh cursor`) turns that off. See `repairHooks` under [Configuration](#configuration) to report instead.

3. **The agent's own OpenTelemetry trace export** is switched on and pointed
   at the same gateway and project as the hooks. See
   [Native OpenTelemetry traces](#native-opentelemetry-traces).

At runtime the hooks also use `~/.conviva/agent-hooks/` for the span queue,
some small session state, a log, and `health/`: which agents were installed
into, the result of the last hook check, and when each heartbeat went out.

## Native OpenTelemetry traces

Claude Code and Codex can export OpenTelemetry traces themselves, from inside
the agent process. Those spans include detail that no hook payload carries:
per-request latency and time to first token, retries, permission waits, and
startup phases. The installer turns this on and sends it to the same
`https://<customerKey>.agw.conviva.com/v1/traces` with the same
`X-Conviva-Project-Id`, resolved from the same settings as the hooks. Only
**traces** are configured. Metrics and logs are never pointed at the gateway.

| Agent | File | What is written |
|---|---|---|
| Claude Code | `~/.claude/settings.json` | `env`: `CLAUDE_CODE_ENABLE_TELEMETRY`, `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA`, `OTEL_TRACES_EXPORTER=otlp`, `OTEL_EXPORTER_OTLP_TRACES_{ENDPOINT,PROTOCOL,HEADERS}`, `OTEL_RESOURCE_ATTRIBUTES`; `OTEL_METRICS_EXPORTER`/`OTEL_LOGS_EXPORTER=none` if you have not set them; `OTEL_LOG_USER_PROMPTS`/`OTEL_LOG_TOOL_DETAILS` unless `CONVIVA_TRACE_CONTENT=0` |
| Codex CLI | `~/.codex/config.toml` | A marked block at the top, or inside your `[otel]` table if you have one: `otel.trace_exporter` (OTLP/HTTP, full traces URL) and `otel.span_attributes`. Skipped, and taken out if already there, when you set `otel.trace_exporter`, `otel.span_attributes` or `otel.headers_helper` yourself, or write `otel = { ... }` on one line |
| Gemini CLI | `~/.gemini/settings.json` | **Only with `--native-otel-gemini`.** A `telemetry` object. Gemini cannot export traces without also exporting logs and metrics, so it is off by default. |
| Cursor | — | No native OpenTelemetry; hooks only. |

Native spans carry `conviva.telemetry.source=native`, `agent.name` and your
user id, so you can tell them apart from the hook-built spans for the same
session. They carry the agent's own session attribute (`session.id` for Claude
Code, `conversation.id` for Codex), **not `convID`**. None of these agents can
be configured to add a per-session attribute. Native spans therefore only show
up in a project if the gateway routes on those attributes.

**Do not add Claude Code's two sources together.** The token counts on its
native spans repeat the hooks', so a view that adds both counts every turn
twice. Filter on `conviva.telemetry.source`. The native spans hold the user's
prompt only in a `user_prompt` attribute, and the agent's reply in no span (only
in a log event, and logs are not exported). The hook spans carry both, on
`input.value` / `output.value`.

Claude Code's native traces are on by default since 1.7.0. Install commands that
still pass `--native-otel-claude-code` keep working. Installing with
`--no-native-otel` removes what an earlier install wrote for Claude Code.

Claude Code's tracing is a beta feature: span names and attributes can change
between releases. Restart the agent after installing, because both agents read
this configuration only at startup.

**Your own OTel setup always wins.** If an agent already exports traces
somewhere (a trace exporter or traces endpoint in its config, or one in your
shell environment), that agent is skipped and reported as `skipped`. The same
applies if you have set `CLAUDE_CODE_ENABLE_TELEMETRY=0`. The one exception is
`OTEL_TRACES_EXPORTER=none`, which exports nothing: the installer takes it over
and restores it on uninstall. What was written is recorded in
`~/.conviva/agent-hooks/native-otel.json`, and the file is backed up to
`<name>.conviva-otel-backup` first.

```sh
./install.sh --no-native-otel        # hooks only
./install.sh --native-otel-gemini    # include Gemini CLI
PYTHONPATH=~/.conviva/coding-agents/current/src python3 -m conviva_agent_hooks native-otel claude-code --uninstall
```

## What gets captured

**By default, content is captured.** Prompts, tool arguments and model output
are sent after credential-shape redaction and clipping. Set
`CONVIVA_TRACE_CONTENT=0` to capture only the shape of the work:

- session, turn, tool-call and subagent spans with their timings and outcomes
- which tools ran, and whether they succeeded
- model names, and token counts where the agent reports them
- git repository name, branch and commit — never the remote's credentials
- your machine's hostname, OS and agent version

Your OS username is collected by default. Override it with
`CONVIVA_AGENT_USER_ID=you@conviva.com`, or use `=none` to omit it.

In hook spans, anything that looks like a credential (API keys, bearer tokens,
AWS keys, JWTs, `user:token@` in a git remote) is stripped before it becomes an
attribute. Until a hook has dealt with an event, the raw event is kept in
`~/.conviva/agent-hooks/journal`, not yet redacted and readable only by you. It
normally exists for milliseconds; one that could not be processed stays up to
seven days. `CONVIVA_AGENT_JOURNAL=0` turns that off. Answers typed into an MCP
server's form and the contents of files Cursor reads are never kept or sent.

Native spans are sent by the agent itself and are **not** scrubbed. With content
on, Claude Code includes prompts and tool details in them
(`OTEL_LOG_USER_PROMPTS`, `OTEL_LOG_TOOL_DETAILS`) and Gemini CLI logs prompts.
Codex keeps its own default. To keep content out of native spans, install with
`CONVIVA_TRACE_CONTENT=0`, or use `--no-native-otel`.

Telemetry never blocks your agent. Hooks write to a local queue and a detached
background process does the network; a hook that fails logs and exits 0, because
a blocked tool call is worse than a missing trace.

## Check it is working

```sh
PYTHONPATH=~/.conviva/coding-agents/current/src python3 -m conviva_agent_hooks doctor
```

`doctor` prints the endpoint, how much is queued or held locally, and for each
agent its project, native trace status and whether its hooks are still in its
config (`hooks  ok`, or `missing` with the events that are gone). It sends
nothing, so it is safe to run as often as you like.

Each machine also reports itself once a day: a `heartbeat` span per agent with
the plugin and agent version, hook status, when the agent last ran and anything
queued, held or lost. It is marked `diagnostic=true`, so it is not counted as
activity.

To prove spans actually reach the collector, add `--send`: it exports one test
span per agent and tells you whether it was accepted. Each one shows up in your
project as a `conviva-doctor-<agent>` entry under your user id, which is why it
is not the default. The installer does the same with `--test-export`.

If something is not showing up:

| Symptom | Likely cause |
|---|---|
| `doctor --send` says OK, dashboard empty | Give it a minute — the flusher batches. |
| `export REJECTED` | The project id is not entitled for this customer. |
| Nothing at all, no log file | The agent is not running the hook. Restart the session; `doctor` says whether the entries are in the config file above. |
| `doctor` says `INSTALLED TWICE` | A plugin and the shell installer are both active, so everything is recorded twice. Follow the advice it prints. |
| `doctor` says `last export … FAILING` | The word in brackets is the cause: `tls_untrusted` (see below), `proxy`, `dns`, `timeout`. Spans wait in the queue until it works. |
| `doctor` says `hooks disabled` | The agent is told not to run hooks: `hooksConfig` in Gemini CLI's settings, or `disableAllHooks` in Claude Code's. |
| `doctor` says `hooks missing` | Something rewrote the config. The next flush from any agent puts them back; run the installer to do it now. |
| `python3: command not found` in the agent's log | Set `CONVIVA_PYTHON` and re-run the installer. |
| `CERTIFICATE_VERIFY_FAILED`, but `curl` to the same host works | See below. |

### `CERTIFICATE_VERIFY_FAILED`

Two causes, and `doctor` prints a `tls trust` line telling you which:

- **`tls trust MISSING`** — your Python has no CA certificates at all. This is
  the usual state of a fresh python.org install on macOS whose *Install
  Certificates.command* was never run; `curl` works because it uses the system
  store and Python does not. The plugin falls back to `certifi`'s bundle or
  `/etc/ssl/cert.pem` automatically, so this normally repairs itself — if
  neither exists, run that command from `/Applications/Python 3.x/`.
- **No `tls trust` line, but exports still fail** — something is inspecting
  TLS between you and the gateway (a corporate proxy). Point the plugin at a
  bundle containing its root:

  ```sh
  export CONVIVA_CA_BUNDLE=/path/to/corporate-roots.pem
  ```

Verification is never disabled, and there is no setting to disable it.

The hooks' own log is `~/.conviva/agent-hooks/conviva-hooks.log`. Turn it up
with `CONVIVA_TRACE_LOG_LEVEL=debug`.

## Configuration

Everything has a working default; you only set these to change something.

| Variable | Default | Effect |
|---|---|---|
| `CONVIVA_AGENT_HOOKS_DISABLED` | unset | `1` turns the plugin off without uninstalling |
| `CONVIVA_AGENT_USER_ID` | OS username | Who spans are attributed to; `none` attributes them to nobody |
| `CONVIVA_TRACE_CONTENT` | `true` | `false` stops capturing prompts, tool arguments and output |
| `CONVIVA_AGENT_CAPTURE_FILE_EVENTS` | `true` | `false` stops recording the files Cursor *reads* (high volume). Use `"captureFileEvents": false` in the config file, and re-run the installer to remove the hook as well |
| `CONVIVA_AGENT_CAPTURE_GIT` | `true` | `false` stops shelling out to git |
| `CONVIVA_AGENT_CAPTURE_HARNESS` | `true` | `false` stops the `harness` span, which lists the names of installed skills, plugins, MCP servers and hooks at session start |
| `CONVIVA_AGENT_REPAIR_HOOKS` | `true` | `false` reports hooks missing from an agent's config instead of putting them back |
| `CONVIVA_AGENT_HEARTBEAT` | `true` | `false` stops the daily `heartbeat` span |
| `CONVIVA_AGENT_JOURNAL` | `true` | `false` stops keeping raw events on disk until they are processed. Off too when content capture is off |
| `CONVIVA_AGENT_SPOOL_MAX_MB` | `256` | How much may queue while the gateway cannot be reached; the oldest spans go first |
| `CONVIVA_AGENT_FLUSH_INLINE` | `auto` | `always` makes hooks send before they return, `never` leaves it to the background process. See [CI](#ci-containers-and-cloud-agents) |
| `CONVIVA_AGENT_LLM_REQUEST_SPANS` | `false` | `true` adds a span per model request (Claude Code, Codex). For Codex, put `"llmRequestSpans": true` in the config file and re-run the installer, which then adds the hook that measures their start |
| `CONVIVA_AGENT_NAME_FROM_HOST` | `true` | `agent.name` is the application that ran the hooks, e.g. `cursor` for Claude Code hooks run by Cursor. `false` puts the hooks' own agent there |
| `CONVIVA_AGENT_UPDATE_URL` | unset | Where to look for newer releases. See [Upgrade](#upgrade) |
| `CONVIVA_AGENT_AUTO_UPDATE` | `false` | `true` installs them once a day |
| `CONVIVA_PROJECT_ID` | `eeQqMxPxoIZWpHl4OpkY2` | Overrides the project for every agent |
| `CONVIVA_PROJECT_ID_<AGENT>` | unset | Overrides one agent, e.g. `CONVIVA_PROJECT_ID_CURSOR` |
| `CONVIVA_CUSTOMER_KEY` | `b3507c67…8204` | The `<key>.agw.conviva.com` gateway to send to |
| `CONVIVA_OTLP_ENDPOINT` | unset | Send somewhere else entirely — a local collector, say |
| `CONVIVA_TRACE_LOG_LEVEL` | `warn` | `debug`, `info`, `warn`, `error`, `silent` |
| `CONVIVA_CA_BUNDLE` | auto | PEM bundle to verify the gateway against |
| `CONVIVA_PYTHON` | `python3` | Interpreter the hooks run under |

### Cursor, and anything launched from a GUI

Cursor starts hooks from the application process, which never sourced your
shell profile — so `export …` in `.zshrc` is invisible to it. Put settings in
`~/.conviva/agent-hooks.json` instead:

```json
{
  "captureContent": true,
  "captureFileEvents": true,
  "userId": "you@conviva.com",
  "logLevel": "warn"
}
```

Environment variables still win where both are set. The other keys are
`projectId`, `projectIds` (per agent, e.g. `{"cursor": "…"}`), `customerKey`,
`endpoint`, `captureGit`, `captureHarness`, `serviceName`, `stateDir`, `caBundle`,
`maxAttributeChars`, `modelPrices`, `abandonAfterHours`, `repairHooks`,
`heartbeat`, `journal`, `spoolMaxMb`, `flushInline`, `llmRequestSpans`,
`agentNameFromHost`, `updateUrl` and `autoUpdate`. `true`/`false` may be written as JSON booleans.

`abandonAfterHours` (default 12, or `CONVIVA_AGENT_ABANDON_AFTER_HOURS`) is how
long a session can go without any hook before it is treated as gone: a crash,
a killed process, a closed terminal or a sleeping laptop all end a session
without telling anyone. Whatever it still had open is then sent, marked
`abandoned`. A session picked up again later simply carries on as a new part
with its own session span.

`repairHooks` (default `true`, or `CONVIVA_AGENT_REPAIR_HOOKS`) puts back hooks
that went missing from an agent's config: a dotfile sync or a reset that
overwrote the file, or an upgrade that deleted the directory they pointed at.
The next flush, from any agent on the machine, checks every agent `install.sh`
wrote into. When `install.sh` found the agents itself (no agents named), an
agent installed later is given hooks too. With `false` they are only reported,
by `doctor` and the heartbeat. An agent you ran `install.sh --uninstall` for,
or one getting the hooks from its own plugin or extension, is left alone.

`heartbeat` (default `true`, or `CONVIVA_AGENT_HEARTBEAT`) sends one diagnostic
`heartbeat` span per agent a day, and at most hourly when a session starts:
plugin and agent version, whether the hooks are in place, when the agent was
last seen, spool backlog, quarantine size, spans lost by reason, native export
status and environment type (`desktop`, `ssh`, `container`, `ci`, ...). It is
what tells a machine that stopped reporting apart from one nobody uses.

If `doctor` reports **quarantined** spans, the gateway refused them, usually
because the project id is wrong or not yet entitled. Fix the project id (or
have the project enabled) and they are sent automatically: at once after a
configuration change, otherwise within a day.

### CI, containers and cloud agents

A background process does the sending, and a CI job or a cloud agent's machine
may be gone before it runs. In CI and in Claude Code on the web, hooks therefore
send at the end of every turn, and in a container at the end of the session,
waiting about three seconds at most. If yours is not recognised, set
`CONVIVA_AGENT_FLUSH_INLINE=always`.

Install as part of the image or the job, for the user the agent runs as, and
allow `https://<customer key>.agw.conviva.com` through the network policy.
Hooks in a remote machine or container need the plugin there: an install on
your laptop does not cover it.

## Where the data goes

All four agents report to the same Conviva gateway and the same project:

| Setting | Default | Override |
|---|---|---|
| Customer key | `b3507c67da9ed18910bb0be2ff5b03b59adb8204` | `CONVIVA_CUSTOMER_KEY` |
| Project | `eeQqMxPxoIZWpHl4OpkY2` | `CONVIVA_PROJECT_ID`, or `CONVIVA_PROJECT_ID_<AGENT>` for one agent |

Traces go to
`https://b3507c67da9ed18910bb0be2ff5b03b59adb8204.agw.conviva.com/v1/traces`.
Every span carries `agent.name`, so the agents can still be told apart within
the one project. To give an agent a project of its own, set e.g.
`CONVIVA_PROJECT_ID_CURSOR=…` (or `"projectIds": {"cursor": "…"}` in
`~/.conviva/agent-hooks.json`).

The gateway hostname is how the traffic is authenticated; there is no API key
to set up.

## Upgrade

Run the new installer. It drops the new version in beside the old one and moves
the `current` symlink, so nothing in your agent config needs rewriting.

The earlier version stops being used at once. To go back, run its installer
again. Queued spans and open sessions carry over.

To roll it out with a device manager, see [MDM_ROLLOUT.md](MDM_ROLLOUT.md).

### Updating without one

Where your organisation hosts releases, set `updateUrl` to its `latest.json`
(built next to the release tarball) and run:

```sh
PYTHONPATH=~/.conviva/coding-agents/current/src python3 -m conviva_agent_hooks update
```

`--check` only looks. With `"autoUpdate": true` it happens once a day. The
archive must come over HTTPS from the same host and match its checksum, and a
new major version is never installed this way. Whoever controls that host
controls the code your hooks run. Plugins and extensions are updated by the
agent instead.

## Turn it off, or remove it

```sh
export CONVIVA_AGENT_HOOKS_DISABLED=1          # hooks off, keeps everything in place
```

`CONVIVA_AGENT_HOOKS_DISABLED` stops the **hooks** only. The agents' native
traces keep going until you remove them:

```sh
PYTHONPATH=~/.conviva/coding-agents/current/src python3 -m conviva_agent_hooks native-otel claude-code codex gemini-cli --uninstall
```

```sh
~/.conviva/coding-agents/current/scripts/install.sh --uninstall   # remove the hooks
rm -rf ~/.conviva/coding-agents ~/.conviva/agent-hooks            # remove the files
```

Uninstall takes out only the entries the installer added, including the native
OpenTelemetry settings, and leaves the rest of your config exactly as it was.
To take the hooks out of one agent, run `install.sh --uninstall <agent>`, not a
hand edit: hooks deleted by hand are put back by the next flush, while an agent
you uninstalled from is never touched again.

## Questions

`#agent-observability`, or the team that sent you this file.
