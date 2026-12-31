# Changelog

## 1.7.0

### What changes in your data

- **Claude Code's native OTel traces are on by default.** Installs and upgrades
  now add them next to the hook spans, marked
  `conviva.telemetry.source=native`. Their token counts repeat the hooks', so
  filter on that attribute: a dashboard that adds both counts every Claude Code
  turn twice.
- **Claude Code sends these spans itself, so credentials are not scrubbed from
  them.** They include prompts and tool details unless you install with
  `CONVIVA_TRACE_CONTENT=0`.
- **Codex and Gemini CLI spans now have a cost**, from the providers' API list
  prices. Cost totals go up. Under a ChatGPT or Google subscription this is not
  what you pay; set `modelPrices` to use your own rates.
- **Some Claude costs were wrong.** A newer model could get an older one's price:
  `claude-opus-5-6` was charged as `claude-opus-5`, 25% too much. Built-in prices
  now match only their own model, so a model that is not listed has no cost.
- **Gemini costs set through `modelPrices` change.** Cached tokens were charged
  twice, and thinking tokens not at all.
- **Claude Code sends two `compact` markers per compaction**, `compact.phase=pre`
  and `post`. Count one phase.
- **`model_switch` is recorded after the switch**, so one that was blocked is no
  longer reported, and automatic ones now are.
- **Cursor's second span for a shell or MCP call has `tool.duplicate_of`.** Leave
  those out when counting calls.
- **Cursor file reads are recorded by default**, as `file.read` markers with the
  path. Expect more Cursor spans, and a hook start on every read. Set
  `captureFileEvents` to `false` to turn them off; if your config file already
  says `false`, nothing changes.
- **`usage.source` can be `hook`** on Codex, next to `rollout`.

A reinstall no longer switches Claude Code's native traces off.
`--native-otel-claude-code` is still accepted but no longer needed. `--no-native-otel` turns native traces off, and
Claude Code trace settings of your own, or `CLAUDE_CODE_ENABLE_TELEMETRY=0`, are
still left alone. Gemini CLI stays opt-in.

### What is installed around the model

**A `harness` span at the start of each Claude Code, Codex and Cursor session**
lists the skills, plugins, MCP servers and hooks installed on the machine. It
sends names, counts and hashes, never a hook's command or a server's URL,
arguments, headers or environment. Our own hooks and plugin are left out. It is
still sent with `CONVIVA_TRACE_CONTENT=0`; `CONVIVA_AGENT_CAPTURE_HARNESS=0`
turns it off.

### More of what happens in Claude Code

New zero-duration markers under the turn:

- `command`: a command or skill the user typed. Skills Claude starts itself are
  still `Skill` tool calls.
- `skill_shell`: a shell command a skill runs while it loads.
- `task`, with `task.phase` `created` or `completed`, and `teammate_idle`.
- `elicitation`: an MCP server asked the user for input, and whether they
  accepted. What they answered is never sent or written to disk.

They are recorded just before the thing happens, so another hook may still have
stopped it. Task text, command arguments, `skill_shell` commands and the server's
message are left out with `CONVIVA_TRACE_CONTENT=0`; names are not. For a sign-in
request only the URL's host is sent, never the message.

### Data that was wrong or missing

**An interrupted Claude Code turn ends when it is interrupted** (Claude Code
2.1.335 and later), not at the next prompt with an estimated time.
`turn.interrupt_source` and `turn.interrupt_reason` say who stopped it and why. A
tool that was running is reported as cancelled, no longer as denied.

**Codex tokens no longer depend on the rollout file alone.** They also come from
the `PostModelRequest` hook (Codex 0.164.0 and later). Failed model requests are
reported as `llm_request` spans with an error status.

**Measured request times for Codex** with `llmRequestSpans`. Put it in the config
file and run the installer again.

### Upgrading

Run the installer as usual. It approves the new Codex hook. With
`--no-trust-codex-hooks`, approve it in `/hooks`; until then tokens come from the
rollout file as before. Codex waits for this hook after each model request,
about 0.1 seconds on the Mac it was measured on.

For maintainers: `scripts/check-hooks.py` compares `docs/hooks.json` with the
hooks each agent offers today. Run it before a release.

## 1.6.2

Standalone installs that include Codex now authorize the bundled user hooks
by default and verify the saved hashes with Codex. Use `--no-trust-codex-hooks`
for manual approval. Reinstalls preserve hook positions and saved user
decisions. The installer checks for a compatible Codex executable in a
temporary home before updating files. If automatic approval is unavailable,
installation continues with instructions for manual approval. A failed
Codex configuration check no longer blocks installation of other agents.

## 1.6.1

### What changes in your data

- **More machines send Codex's native traces.** Anyone with an `otel` setting
  in `~/.codex/config.toml`, even one only for logs, was skipped. Now only a
  trace setup of their own is a reason to skip.

### Data that was wrong or missing

**A new customer key reaches Codex's native trace settings.** Once our block
was in `config.toml`, any other `otel` setting in the file made every later
install skip it, so it kept the old endpoint for good. A reinstall now updates
it.

**Codex starts again when you have an `[otel]` table.** Codex does not load a
file that has both that table and our block, so the block now goes inside the
table.

**Your own trace setup still wins.** If you set `trace_exporter`,
`span_attributes` or `headers_helper`, or write `otel = { ... }` on one line,
we add nothing and take out our block if it was there. `headers_helper` is on
the list because Codex would send the headers it prints to our gateway too.

**Uninstall and reinstall cut only our own block.** Our marker text inside one
of your strings was taken for the block, and the settings after it could be
deleted. A `config.toml` that is not valid TOML is now left alone.

A reinstall no longer adds a blank line under the block each time.

## 1.6.0

### What changes in your data

- **Claude Code tool and denial counts drop.** Every approved permission prompt
  also produced a second tool span named `unknown` with
  `permission.decision=denied`. It no longer does. Approved calls now carry
  `permission.decision=approved`.
- **`agent.name` is the application the hooks ran in.** Claude Code hooks run
  by Cursor now say `cursor`, and also carry `agent.host.name=cursor`. To tell
  them from Cursor's own, use the new `agent.hook.adapter`.
  `agentNameFromHost: false` keeps the old value.
- **A refusal is always `denied`.** Claude Code's auto-mode refusals said
  `deny`. The classifier's own word is in `permission.classifier_verdict`.
- **Truncated tool input and output stays valid JSON.** Long values inside it
  are shortened, and the full length is in `<attribute>.original_length`.
- **JSON sent as text is redacted like JSON.** The value of a key such as
  `password` or `token` is now removed there too, not only in structured input.
- **Turns that never got a stop are sent when the session ends**, with
  `end_time.inferred` and no termination reason. They used to be lost.
- **Subagents run longer and sit elsewhere.** A subagent ends at its last
  activity, not at the hook that noticed, and its span hangs off the tool call
  that launched it where the agent names that call.

### Data that was wrong or missing

**Cursor sessions are no longer mixed with Claude Code's.** Cursor also runs
the hooks in `~/.claude/settings.json`, and both adapters shared one state
file: turns were closed as `user_cancelled` and sent again without their
prompt. Each adapter now keeps its own. Both copies are still sent. Span ids are unchanged. Going back to 1.5.0 loses the
start times of whatever is open at that moment.

**Cursor shell commands close**, identical commands included, and Cursor
prompts are sent as they arrive in a `user_prompt` span.

**What the person asked stays on the turn.** Input a running turn receives
later is in `turn.later_inputs`. `message.source` says what started a Claude
Code turn: a person, a finished background task, a schedule.

**Subagents.** Everything done inside one carries `subagent.id`. Claude Code
now runs them in the background: their work stays with the turn that launched
them, and the end of that turn no longer closes them. Cursor subagents close
with their type and duration. Their last message is in `subagent.output`.

**Codex commands** have their output, exit code and duration, read from the
rollout. Waiting for permission is a `permission_wait` span of its own.

**Calls without an id** (Gemini CLI, some Cursor events) get one span each.

### Nothing lost on the machine

- Two races fixed: ending a session could let two hooks write its state at
  once, and a span written while the flusher took its file was lost.
- Each event is kept in a journal until it is dealt with, so one that hits a
  bug, a time limit or a missing Python is played back later. The journal holds
  the raw event, **before redaction**, readable only by you, usually for
  milliseconds and at most seven days. It is off when content capture is off,
  or with `journal: false`.
- A hook stops itself before the agent kills it.
- The queue holds 256 MB (`spoolMaxMb`) and drops the oldest spans first.
- Hooks send before returning in CI and Claude Code on the web, and at the end
  of a session in a container or where background flushers never run
  (`flushInline`).
- Turn and session spans carry `session.events_received` and
  `session.spans_emitted`, to compare with what was stored. They start again
  when a session is resumed after it had ended, which also reuses its session
  span id with a new start time.

### Installs

- [MDM_ROLLOUT.md](MDM_ROLLOUT.md) and `mdm-install.sh`: rolling out with a
  device manager, which runs scripts as root.
- Running `install.sh` from an installed copy no longer deletes that copy.
- Installing a newer version for one agent no longer breaks the others, whose
  hooks pointed at files the per-agent installer does not carry.
- `doctor` and the installer warn when a plugin and the shell installer are
  both active for an agent, which records everything twice.
- `doctor` shows the last export error by kind (`tls_untrusted`, `proxy`,
  `dns`, ...) and events waiting. The heartbeat adds those, hook timings and
  events the plugin does not know.
- `doctor` and the heartbeat say `disabled` when the agent's own settings stop it
  running hooks (Gemini CLI `hooksConfig`, Claude Code `disableAllHooks`).
- Hooks find Python in the usual places when an application started from the
  Dock has a short `PATH`.
- `update` installs a newer release from `updateUrl`; `autoUpdate` does so
  daily. Both are off until configured.
- `llmRequestSpans` adds a span per model request. Off by default.

## 1.5.0

**Hooks that go missing are put back.** A dotfile sync, a reset or an upgrade
can take the hooks out of an agent's config, and the machine then goes quiet
without anyone knowing. Every flush now checks each agent `install.sh` wrote
into and puts missing or broken hooks back. When `install.sh` found the agents
itself, an agent installed later gets hooks too. `repairHooks: false` (or
`CONVIVA_AGENT_REPAIR_HOOKS=0`) reports instead of repairing. Agents you
uninstalled from, or that get the hooks from their own plugin, are left alone.

**A daily heartbeat per machine and agent.** One diagnostic `heartbeat` span a
day, and at most hourly at session start, with plugin and agent version, hook
status, last event time, spool backlog, quarantine size, spans lost by reason,
native export status and environment type. It tells a machine that stopped
reporting apart from one nobody uses. `heartbeat: false` turns it off.

**Every call a Claude Code subagent makes is counted.** Only its last response
was, so multi-step subagents were undercounted, by about half on real
transcripts. The turn's own usage span is marked
`usage.includes_subagents=false`.

**`true` and `false` in the config file take effect.** JSON booleans were
ignored, so `"captureContent": false` did not stop content capture and
`"captureFileEvents": true` did not start file events. If your config file
uses them, check that the settings are what you want.

**Cursor's file-read hook is installed when file events are on.** Before, it
had to be added by hand and every install removed it again.

Spans dropped because the spool was full are now counted, and hook configs are
written atomically.

## 1.4.0

**Claude Code's native OTel traces are off by default.** Its spans carry the
user's prompt only as `user_prompt` and the agent's reply in no span at all
(only in the `assistant_response` log event, which is not exported), and their
token counts repeat the hooks', so a dashboard adding both counted every Claude
Code turn twice. `install.sh --native-otel-claude-code` turns them back on, and
a reinstall without it removes what an earlier install wrote. Codex stays on by
default and Gemini CLI stays opt-in.

**Interrupted Claude Code turns are closed.** Pressing Esc fires no `Stop`
hook, so the turn, its open tools and subagents were never sent and the
tokens already spent were lost. The next prompt (or `SessionEnd`) now closes
them as `user_cancelled`, ending them at the last thing the agent did and
marking `end_time.inferred=true`. The interrupt marker in the transcript is no
longer mistaken for a prompt, and the turn's tokens are backfilled up to it.

**Tool calls the user refuses are closed as denied.** A rejected Claude Code or
Codex tool call used to stay open forever. It now ends with
`permission.decision=denied`, `tool.failure_type=permission_denied` and the time
the user answered, recognised from the transcript or from Codex's next event.

**Sessions that never end are recovered.** When an agent is killed or the
machine sleeps through `SessionEnd`, the session is closed after 12 idle hours
(`CONVIVA_AGENT_ABANDON_AFTER_HOURS` or `abandonAfterHours`): open model calls,
tools, subagents and turns are sent as `abandoned`, and the session span with
`session.end_reason=abandoned`. A session resumed afterwards continues as a new
segment with its own span ids, so nothing is sent twice.

**Spans the gateway refuses are kept, not deleted.** A 4xx from the gateway
(for example a project without entitlement) used to discard the batch. Those
spans now go to a quarantine directory (capped at 64 MB) and are retried when
the endpoint, project or headers change, or after a backoff of 1 to 24 hours.
`doctor` shows what is held. A batch the gateway calls too large (413) is split
until it fits, a failure part way through a file keeps only the spans not yet
sent, and spans rejected through `partialSuccess` are counted.

## 1.3.0

**Claude Code token counts are correct.** Claude Code writes one transcript
line per content block and repeats the response's full usage on each, so a
turn's `llm` span summed the same tokens two to three times. Usage is now
counted once per API response (by `message.id`, then `requestId`). The scan no
longer stops after 400 lines, stops at the previous turn's boundary instead of
counting earlier history, and skips subagent entries that `SubagentStop`
already reports. If a turn is longer than 16 MB of transcript, the span is
marked `usage.truncated=true`. On six real transcripts the totals now match an
independent count exactly; before, four were 4-18x high and one 21% low.

**Every span says which agent version and plugin version produced it.**
`agent.version` was set only for Cursor. Claude Code, Codex and Gemini CLI now
set it too, read from the session file or, failing that, the installed
executable. `agent.version_source` says which (`payload`, `session_file` or
`executable`). `plugin.version` repeats `telemetry.sdk.version` on every span.

**Admins can install and update the plugin from a marketplace.** The plugin is
published at
[Conviva/conviva-coding-agents-plugin](https://github.com/Conviva/conviva-coding-agents-plugin),
which is a marketplace for Claude Code, Codex and Cursor and an extension
source for Gemini CLI. An admin registers it once in managed settings or the
team dashboard, and users receive updates from it.

## 1.2.0

**One installer for everything.** `install-conviva-all.sh` installs the hooks
for every agent found on the machine and turns on each agent's native
OpenTelemetry traces in the same run. The per-agent installers do the same
for their one agent.

**Codex now reports token counts.** No Codex hook payload carries usage, and
the Codex README said there was nothing to read it from. That was wrong: Codex
logs every session to a rollout file (`transcript_path`), with a
`token_usage_record` after each model response that includes a running total
for the turn. `Stop` and `Interrupt` now read that back and emit one backfilled
`llm` span per turn (`usage.source=rollout`), with input, cache-read,
cache-write, output and reasoning tokens and `llm.calls`.

Codex counts cached input inside `input_tokens`. The adapter subtracts it, so
`llm.prompt_tokens` means uncached input on every agent. Cost is emitted only
when the model is priced through `modelPrices`, because the built-in table
covers Anthropic models only.

**Codex subagent threads are counted too.** Codex runs its approval guardian
(and any other subagent) as a separate thread with its own rollout file, so
those tokens never appeared in the session's rollout. In the sessions measured
while building this, they were about 3% of all Codex tokens. The turn that spawned the
thread now reports each subagent turn as its own `llm` span, with
`subagent.type` (e.g. `guardian`) and `subagent.id`. A hook firing inside a
subagent thread does not backfill, so nothing is counted twice.

Cursor is unchanged. Neither its hooks nor its local transcripts carry usage.

**The installer now turns on each agent's own OpenTelemetry traces.** Claude
Code (beta tracing) and Codex are configured to export spans natively to the
same gateway host and `X-Conviva-Project-Id` the hooks use. Only traces are
sent: metrics and logs are not. Gemini CLI is opt-in with
`--native-otel-gemini`, because it cannot export traces alone. Cursor has no
native OTel. An existing trace setup is never overwritten, and `--uninstall`
removes only what was written. There is a new `native-otel` subcommand, and
`doctor` reports whether native export is on for each agent. `--no-native-otel`
skips all of this.

Native spans do not carry `convID`. See INSTALL.md before relying on them
showing up in a project.

**Native spans are not scrubbed.** The agent exports them itself, so
`redact.py`, clipping and the git-remote cleanup apply to hook spans only. With
content on (the default), Claude Code's native spans include prompts and tool
details, and Gemini CLI logs prompts. Install with `CONVIVA_TRACE_CONTENT=0` or
`--no-native-otel` to keep content out of them. `CONVIVA_AGENT_HOOKS_DISABLED`
stops the hooks only: native traces keep going until
`native-otel <agent...> --uninstall`. README.md, INSTALL.md and each agent's
README now describe both approaches side by side.

**`doctor` no longer sends a test span by default.** It now checks the
configuration only. `doctor --send`, or `install.sh --test-export`, still
proves export end to end, and each run adds a `conviva-doctor-<agent>` entry
to the project.

## 1.1.0

**Every agent now reports to a single project by default.** The four plugins
used to file under four built-in projects, one per agent. They now share one,
`eeQqMxPxoIZWpHl4OpkY2`, on the same gateway as before
(`b3507c67da9ed18910bb0be2ff5b03b59adb8204.agw.conviva.com`). Agents are told
apart by `agent.name`, which is on every span.

`DEFAULT_PROJECT_IDS` is replaced by `DEFAULT_PROJECT_ID` in `config.py`.
All the overrides are unchanged: `CONVIVA_PROJECT_ID`,
`CONVIVA_PROJECT_ID_<AGENT>`, `CONVIVA_CUSTOMER_KEY`, `CONVIVA_OTLP_ENDPOINT`
and the matching config-file keys still win over the defaults.

Because every caller now has a project, `config.resolve()` no longer takes
`require_project_id`, and spans from an agent the flusher does not recognise
go to the default project rather than staying spooled.

## 0.3.0

**Prompts and model output are now captured by default.** This is why the UI
showed turns with no user message on them. The attribute keys were never the
problem — `input.value`, `output.value`, `gen_ai.input` and `gen_ai.output` are
the same four `lantern-cc-plugin` writes — but `captureContent` defaulted to
false, so `Recorder.text_attribute` returned before writing any of them and
every content slot shipped empty.

A turn with no prompt on it records that work happened and nothing about what it
was, which is not worth collecting. Capture still goes through `redact.py` and is
clipped at `maxAttributeChars`. `CONVIVA_TRACE_CONTENT=0` turns it off.

**Spans are attributed to the OS username by default.** Previously identity was
opt-in, so `cvx.user_id`, `cvx.client_id` and `enduser.id` were absent unless
`CONVIVA_AGENT_USER_ID` was set — and with nothing on a span saying who ran it,
a shared project is one anonymous stream that cannot be filtered by person.
`lantern-cc-plugin` has always defaulted this to the username; both now land on
the same identity. Set `CONVIVA_AGENT_USER_ID` to something more useful (an
email) or to `none` to opt out — spelt out because an empty string is folded to
"unset", which selects the default rather than clearing it.

**The `codingagent.` prefix is gone from attribute keys too.** 0.2.0 dropped it
from span names and kept it on attributes; it is now gone everywhere.

* `codingagent.tool.use_id` → `tool.use_id`, `codingagent.subagent.type` →
  `subagent.type`, and so on for every key.
* `codingagent.agent` → **`agent.name`**, not a bare `agent`, so it cannot
  collide with `agent.version` in a backend that maps attributes into a nested
  document.
* `codingagent.tool.input` / `.output` / `.error` collapsed into the Lantern
  names `tool.input` / `tool.output` / `tool.error` they used to be aliased
  onto. One key each now, written once.
* `codingagent.error.type` became `error.type`, which is the OTel semconv name.

**Event spans kept the prefix through 0.2.0 and now lose it.** `compact`,
`notification`, `model_switch`, `file.read` and `file.edit` were built as
`"codingagent." + name` in `Recorder.event`, so 0.2.0's rename missed them. The
test that guards the rename now checks every span name *and* every attribute
key, on spans that include these.

Breaking for anything querying the old keys. The flusher still reads
`codingagent.agent` when routing a spool file written by an older install, so
an upgrade does not strand spans that were already on disk.

## 0.2.0

**Traces are now rooted at the turn, not the session.** This is why spans other
than `doctor` did not appear in the dashboard before this release.

A trace is only assembled once its root arrives. The session span is the root of
nothing until `sessionEnd` fires, and `sessionEnd` fires when the user closes the
agent — hours later, or never. Every turn and tool span was therefore shipping as
a child of a span that did not exist yet, and a consumer that waits for a root saw
nothing at all. Doctor spans were the only roots, and the only thing visible.

Each turn is now the root of its own trace. A turn is the largest unit of work
guaranteed to finish: it ends when the agent stops replying, seconds to minutes
after it began. The session span is still emitted, as a separate single-span
trace, and every span still carries the session id.

Upgrading re-parents spans. Traces that straddle the upgrade will be split.

### Span names lost the `codingagent.` prefix

`codingagent.turn` → `turn`, and likewise `session`, `tool`, `llm`, `subagent`,
`doctor`. A span name is a label a person reads in a trace view; nothing routes
or classifies on it. The collector routes on `convID` and the project header,
the span's role is on `conviva.span_type` / `openinference.span.kind`, and which
agent produced it is on `codingagent.agent` — so a shared project is still
filterable without spending the name on it.

**Attribute** names are unchanged and keep the prefix: there it is a namespace,
and it is what stops `codingagent.tool.input` colliding with the unprefixed
`tool.input` that Lantern reads off the same span.

### Also fixed

* **Spans stranded in the spool.** Two bugs compounded, and both hit the trace
  root hardest. A hook that spooled while another flusher held the lock spawned a
  flusher that exited immediately, leaving its batch for whenever a later hook
  happened to run; and the 30-second throttle held back the hook that *ends* a
  turn, which is the one that writes the root. Flushers now re-scan until the
  spool is empty, a final flush waits up to 10s for the lock, and a batch
  containing a root bypasses the throttle.

* **Doctor spans counted as turns.** The diagnostic span declared
  `conviva.span_type = CHAIN`, identical to a real turn, so every `doctor` run
  injected agent activity that never happened into the dashboard. It now carries
  `codingagent.diagnostic = true` and no span type.

* **`CERTIFICATE_VERIFY_FAILED` on a Python with no trust store.** A python.org
  build that never ran *Install Certificates.command* trusts no CA, so every
  export died on a certificate error while `curl` to the same host worked — which
  reads as a gateway outage and is in fact a missing file. The exporter now falls
  back to certifi or the system bundle, `CONVIVA_CA_BUNDLE` overrides it, and
  `doctor` prints a `tls trust` line. Verification is never disabled and there is
  no setting to disable it.

### Added

* `conviva-agent-hook flush` — drains the spool in the foreground and reports the
  count. Previously the only way to push stranded spans was to trigger a hook.

## 0.1.0

First release. Claude Code, Codex, Cursor and Gemini CLI.
