"""``conviva-agent-hook native-otel <agent>`` — point an agent's own OTel at Conviva.

The hooks reconstruct a trace from hook payloads. Three of the four agents can
also export OpenTelemetry *natively*, from inside the agent process, with detail
no hook sees (per-request TTFT, retries, permission waits). This writes the
config that turns that on and sends it to the same gateway host and project the
hooks use, resolved through :func:`config.resolve` so every override that moves
the hooks moves these too.

**Traces only.** The gateway is only known to accept ``/v1/traces``, so metrics
and logs are never pointed at it.

**Claude Code's spans repeat the hooks' token counts**, so never add the two
sources together; tell them apart by ``conviva.telemetry.source``. Checked
against Claude Code 2.1.334: its spans hold the user's prompt only as
``user_prompt`` and the agent's reply nowhere (that is in the
``assistant_response`` *log* event, and logs are not exported).

=============  ===========================  ==================================
agent          where                        how
=============  ===========================  ==================================
claude-code    ``~/.claude/settings.json``  ``env`` block, per-signal
                                            ``OTEL_EXPORTER_OTLP_TRACES_*``
                                            (tracing is beta in Claude Code)
codex          ``~/.codex/config.toml``     ``otel.trace_exporter`` in a
                                            marked block at the top of the file,
                                            or in the user's ``[otel]`` table
gemini-cli     ``~/.gemini/settings.json``  ``telemetry`` object. **Opt-in**:
                                            Gemini cannot export traces without
                                            also exporting logs and metrics.
cursor         —                            no native OTel; hooks only
=============  ===========================  ==================================

Caveat worth knowing before relying on this: these spans carry the agent's own
session attribute (``session.id`` / ``conversation.id``), not the ``convID``
the hook spans carry, and none of these agents can be configured to add a
per-session attribute. Whether the gateway routes them depends on the gateway.

Like :mod:`.install`, this edits files the user owns, so it never overwrites a
value it did not write: an existing OTel setup for the same signal is left
alone and the agent is skipped. What was written is recorded in
``<state dir>/native-otel.json`` so ``--uninstall`` removes exactly that.
"""

import json
import os
import re
import shutil
import sys
from urllib.parse import quote

from . import config as config_module
from . import semconv

#: Agents with a native OTel exporter this module knows how to configure.
SUPPORTED = ("claude-code", "codex", "gemini-cli")

#: Configured unless asked not to. Gemini is not: see the module docstring.
DEFAULT_AGENTS = ("claude-code", "codex")

#: Resource / span attribute marking a span as agent-native, so it can be told
#: apart from the hook-built spans for the same session in the same project.
SOURCE_ATTRIBUTE = "conviva.telemetry.source"
SOURCE_VALUE = "native"

STATE_FILENAME = "native-otel.json"
BACKUP_SUFFIX = ".conviva-otel-backup"

TARGETS = {
    "claude-code": os.path.join("~", ".claude", "settings.json"),
    "codex": os.path.join("~", ".codex", "config.toml"),
    "gemini-cli": os.path.join("~", ".gemini", "settings.json"),
}

CODEX_BEGIN = "# >>> conviva-native-otel >>>"
CODEX_END = "# <<< conviva-native-otel <<<"

# Status values returned by apply/remove, printed by the CLI.
WROTE = "configured"
UNCHANGED = "already configured"
REMOVED = "removed"
ABSENT = "nothing to remove"
CONFLICT = "skipped"
UNSUPPORTED = "unsupported"
OPT_IN = "opt-in"


class Result(object):
    def __init__(self, agent, status, path=None, detail="", rendered=None):
        self.agent = agent
        self.status = status
        self.path = path
        self.detail = detail
        #: What would be written, for ``--dry-run``.
        self.rendered = rendered

    def __repr__(self):
        return "Result(%r, %r, %r)" % (self.agent, self.status, self.detail)


# --- shared ------------------------------------------------------------------


def _attributes(config, agent):
    """Identity attributes for native spans, mirroring :mod:`.resource`."""
    attributes = {
        semconv.AGENT: agent,
        SOURCE_ATTRIBUTE: SOURCE_VALUE,
        semconv.PROJECT_ID_ATTRIBUTE: config.project_id,
    }
    if config.user_id:
        for key in (
            semconv.ENDUSER_ID,
            semconv.USER_ID,
            semconv.CVX_USER_ID,
            semconv.CVX_CLIENT_ID,
        ):
            attributes[key] = config.user_id
    return attributes


def _headers(config):
    """The routing header, plus any headers the hooks were configured with."""
    return dict(config.headers)


def _pairs(mapping):
    """The OTel ``key=value,key=value`` env format, values percent-encoded."""
    return ",".join(
        "%s=%s" % (key, quote(str(value), safe="")) for key, value in mapping.items()
    )


def _state_path(config):
    return os.path.join(config.state_dir, STATE_FILENAME)


def load_state(config):
    try:
        with open(_state_path(config), "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_state(config, state):
    os.makedirs(config.state_dir, exist_ok=True)
    path = _state_path(config)
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
    os.replace(path + ".tmp", path)


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise SystemExit("%s is not valid JSON (%s); fix or move it first." % (path, exc))
    return loaded if isinstance(loaded, dict) else {}


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        # Not the hooks installer's backup name: that one is written moments
        # earlier in the same install, and this would overwrite it.
        shutil.copyfile(path, path + BACKUP_SUFFIX)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


# --- Claude Code ---------------------------------------------------------------

#: Without these, ``OTEL_TRACES_EXPORTER`` does nothing.
_CC_REQUIRED_FLAGS = {
    "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
}

#: Keys that decide where traces go. Someone else owning any one of these means
#: they already export traces somewhere, and we do not take that over.
_CC_TRACE_KEYS = (
    "OTEL_TRACES_EXPORTER",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
)

#: Turning telemetry on must not start metrics or logs going anywhere. Written
#: only when nobody has chosen an exporter for them, in settings or the shell.
_CC_QUIET_SIGNALS = ("OTEL_METRICS_EXPORTER", "OTEL_LOGS_EXPORTER")


def claude_code_env(config, env=None):
    """The ``env`` entries Claude Code needs, before conflict handling."""
    env = os.environ if env is None else env
    wanted = dict(_CC_REQUIRED_FLAGS)
    wanted.update(
        {
            "OTEL_TRACES_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": config.protocol,
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": config.traces_url,
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": _pairs(_headers(config)),
        }
    )
    for key in _CC_QUIET_SIGNALS:
        if not env.get(key):
            wanted[key] = "none"
    if not env.get("OTEL_RESOURCE_ATTRIBUTES"):
        wanted["OTEL_RESOURCE_ATTRIBUTES"] = _pairs(_attributes(config, "claude-code"))
    if config.capture_content:
        # Same default as the hooks: content on, CONVIVA_TRACE_CONTENT=0 off.
        wanted["OTEL_LOG_USER_PROMPTS"] = "1"
        wanted["OTEL_LOG_TOOL_DETAILS"] = "1"
    return wanted


def _apply_claude_code(config, path, state, dry_run, env):
    settings = _read_json(path)
    original = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    current = dict(original)
    ours = (state.get("claude-code") or {}).get("env") or {}
    previous = dict((state.get("claude-code") or {}).get("previous") or {})

    def foreign(key):
        """Set to something we did not write."""
        return key in current and ours.get(key) != current[key]

    # ``OTEL_TRACES_EXPORTER=none`` exports nothing, so it is not someone
    # else's trace pipeline — it is usually the leftover of turning telemetry
    # on for metrics or logs. Take it over, and put it back on uninstall.
    if foreign("OTEL_TRACES_EXPORTER") and current["OTEL_TRACES_EXPORTER"] == "none":
        previous["OTEL_TRACES_EXPORTER"] = "none"
        del current["OTEL_TRACES_EXPORTER"]

    taken = [k for k in _CC_TRACE_KEYS if foreign(k) or (env.get(k) and k not in ours)]
    if taken:
        return Result(
            "claude-code",
            CONFLICT,
            path,
            "traces are already configured (%s); leaving them alone" % ", ".join(taken),
        )

    wanted = {}
    for key, value in claude_code_env(config, env).items():
        if not foreign(key):
            wanted[key] = value
        elif current[key] != value and key in _CC_REQUIRED_FLAGS:
            # e.g. CLAUDE_CODE_ENABLE_TELEMETRY=0: a deliberate opt-out.
            return Result(
                "claude-code",
                CONFLICT,
                path,
                "%s=%s is set; leaving telemetry off" % (key, current[key]),
            )
        # Otherwise someone else owns it: already the value we need, or an
        # optional key whose value they chose. Either way it is not ours to
        # record, so uninstall will not take it away from them.

    merged_env = dict(current)
    # Drop anything we wrote last time and no longer want (content turned off).
    for key, value in ours.items():
        if key not in wanted and merged_env.get(key) == value:
            del merged_env[key]
    merged_env.update(wanted)

    merged = dict(settings)
    merged["env"] = merged_env
    rendered = json.dumps(merged, indent=2) + "\n"
    if merged_env == original and ours == wanted:
        return Result("claude-code", UNCHANGED, path, rendered=rendered)
    if not dry_run:
        _write(path, rendered)
        state["claude-code"] = {"path": path, "env": wanted, "previous": previous}
    return Result("claude-code", WROTE, path, rendered=rendered)


def _remove_claude_code(path, state):
    ours = (state.get("claude-code") or {}).get("env") or {}
    if not ours or not os.path.exists(path):
        state.pop("claude-code", None)
        return Result("claude-code", ABSENT, path)
    settings = _read_json(path)
    current = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    remaining = {k: v for k, v in current.items() if ours.get(k) != v}
    for key, value in ((state.get("claude-code") or {}).get("previous") or {}).items():
        if key not in remaining:
            remaining[key] = value
    if remaining == current:
        state.pop("claude-code", None)
        return Result("claude-code", ABSENT, path)
    merged = dict(settings)
    if remaining:
        merged["env"] = remaining
    else:
        merged.pop("env", None)
    _write(path, json.dumps(merged, indent=2) + "\n")
    state.pop("claude-code", None)
    return Result("claude-code", REMOVED, path)


# --- Codex ---------------------------------------------------------------------


def _toml_string(value):
    return json.dumps(str(value))  # a JSON string is a valid TOML basic string


def _toml_inline(mapping):
    return "{ %s }" % ", ".join(
        "%s = %s" % (_toml_string(k), _toml_string(v)) for k, v in mapping.items()
    )


def codex_block(config, prefix="otel."):
    """The managed block. Dotted keys, not an ``[otel]`` table, so it can sit
    at the top of the file and never capture keys that follow it. ``prefix`` is
    empty when it goes inside an ``[otel]`` table the user already has."""
    # Codex passes the endpoint to the OTLP exporter verbatim (no /v1/traces
    # appended), so this is the full traces URL.
    protocol = "json" if config.protocol == config_module.PROTOCOL_JSON else "binary"
    exporter = "{ otlp-http = { endpoint = %s, protocol = %s, headers = %s } }" % (
        _toml_string(config.traces_url),
        _toml_string(protocol),
        _toml_inline(_headers(config)),
    )
    lines = [
        CODEX_BEGIN,
        "# Written by the Conviva coding-agents installer; rewritten on reinstall,",
        "# removed by install.sh --uninstall. Traces only.",
        "%strace_exporter = %s" % (prefix, exporter),
        "%sspan_attributes = %s" % (prefix, _toml_inline(_attributes(config, "codex"))),
        CODEX_END,
    ]
    return "\n".join(lines) + "\n"


#: The keys our block sets. A user's own value for either one wins.
_CODEX_KEYS = ("trace_exporter", "span_attributes")

#: Codex runs this command and adds the headers it prints to every OTLP/HTTP
#: exporter, ours included: the user's own credentials would reach the gateway.
_CODEX_HEADERS_HELPER = "headers_helper"

_TOML_KEY = r"""(?:"(?:[^"\\\n]|\\.)*"|'[^'\n]*'|[A-Za-z0-9_-]+)"""
_TOML_PATH = r"%s(?:[ \t]*\.[ \t]*%s)*" % (_TOML_KEY, _TOML_KEY)
_TOML_STATEMENT = re.compile(
    r"[ \t]*(?:(?P<open>\[\[?)[ \t]*(?P<table>%s)[ \t]*\]\]?|(?P<key>%s)[ \t]*=)"
    % (_TOML_PATH, _TOML_PATH)
)
#: One lexical piece of a value: a string, a comment, or a single character.
_TOML_PIECE = re.compile(
    r'"""(?:[^\\]|\\.)*?"{3,5}|' r"'''.*?'{3,5}|"
    r'"(?:[^"\\\n]|\\.)*"|' r"'[^'\n]*'|#[^\n]*|.",
    re.DOTALL,
)


_TOML_ESCAPE = re.compile(
    r'\\(?:u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|x([0-9A-Fa-f]{2})|(.))', re.DOTALL
)
_TOML_ESCAPES = {
    "b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", "e": "\x1b", '"': '"', "\\": "\\",
}


class _TomlError(ValueError):
    """The text is not TOML this module can find its way around in."""


def _toml_key_part(part):
    """One component of a key, as TOML reads it: ``"a\\u005fb"`` is ``a_b``."""

    def decode(match):
        code = match.group(1) or match.group(2) or match.group(3)
        try:
            return chr(int(code, 16)) if code else _TOML_ESCAPES[match.group(4)]
        except (KeyError, ValueError, OverflowError):
            raise _TomlError("bad escape in key %s" % part)

    if part[0] == '"':
        return _TOML_ESCAPE.sub(decode, part[1:-1])
    return part[1:-1] if part[0] == "'" else part


def _toml_statements(text):
    """Yield ``(kind, path, start, end)`` for each statement in ``text``.

    ``kind`` is ``"table"``, ``"array"`` (``[[...]]``), ``"key"`` or
    ``"comment"`` (a line of its own, with ``path`` ``None``). ``path`` is absolute, and ``end`` is the offset
    after the statement's last line. Just enough TOML to find these without
    mistaking the inside of a string, an array or another table for one:
    ``tomllib`` is 3.11+, and this also runs on macOS's own 3.9.

    Raises :class:`_TomlError` where it would have to guess. The caller edits
    the user's file by these offsets.
    """
    table, position = (), 0
    while position < len(text):
        start = position
        match = _TOML_STATEMENT.match(text, position)
        if match:
            path = tuple(
                _toml_key_part(part)
                for part in re.findall(_TOML_KEY, match.group("table") or match.group("key"))
            )
            position = match.end()
        depth, comment, closed = 0, False, False
        while position < len(text):
            piece = _TOML_PIECE.match(text, position).group()
            position += len(piece)
            if piece in ('"', "'"):
                raise _TomlError("unclosed string")
            if piece == "\n" and depth <= 0:
                closed = True
                break
            if not match and piece[0] == "#":
                comment = True
            elif not match and not piece.isspace():
                raise _TomlError("not a key, a table or a comment")
            elif piece in ("[", "{"):
                depth += 1
            elif piece in ("]", "}"):
                depth -= 1
        if depth > 0 and not closed:
            raise _TomlError("unclosed bracket")
        if comment:
            yield "comment", None, start, position
        elif match and match.group("open"):
            table = path
            yield "array" if match.group("open") == "[[" else "table", path, start, position
        elif match:
            yield "key", table + path, start, position


def _strip_codex_block(text):
    """``text`` without our block, and whether there was one.

    A marker counts only as a comment on a line of its own. The same text in a
    string is the user's, and cutting from there would take their settings.
    """
    begin = preserve = None
    for kind, _, start, end in _toml_statements(text):
        if kind != "comment":
            # Codex can insert [hooks.state] before a trailing marker when
            # saving approvals. Keep that table and everything following it.
            if begin is not None and preserve is None and kind in ("table", "array"):
                preserve = start
            continue
        line = text[start:end].strip()
        if line == CODEX_BEGIN and begin is None:
            begin = start
        elif line == CODEX_END and begin is not None:
            extra = text[preserve:start] if preserve is not None else ""
            return text[:begin] + extra + text[end:], True
    return text, False


def _codex_user_otel(text):
    """What the user's own config says about ``otel``.

    Returns ``(table_end, blocker)``: the offset just inside their ``[otel]``
    table if they have one, and the setting that rules our block out, if any.
    """
    table_end, blocker = None, None
    for kind, path, _, end in _toml_statements(text):
        if kind == "comment" or path[0] != "otel":
            continue
        if len(path) > 1:
            if path[1] in _CODEX_KEYS or path[1] == _CODEX_HEADERS_HELPER:
                blocker = blocker or "otel." + path[1]
        elif kind == "table":
            table_end = end
        else:
            # ``otel = { ... }`` cannot be added to from outside the braces, and
            # ``[[otel]]`` is a list.
            blocker = blocker or "otel"
    return table_end, blocker


def _toml_check(text):
    """Error message if ``text`` is not valid TOML, else ``None``.

    ``tomllib`` is 3.11+; on older interpreters this checks nothing and relies
    on the block being self-contained.
    """
    try:
        import tomllib
    except ImportError:
        return None
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return str(exc)
    return None


def _render_codex(config, rest, table_end):
    """``rest``, the user's own config, with our block added."""
    if table_end is None:
        rest = rest.lstrip("\n")
        return codex_block(config) + ("\n" + rest if rest.strip() else "")
    # TOML does not allow ``otel.x`` at the root next to an ``[otel]`` table,
    # and Codex does not start on a file that has both.
    head = rest[:table_end]
    if not head.endswith("\n"):
        head += "\n"
    return head.lstrip("\n") + codex_block(config, prefix="") + rest[table_end:]


def _codex_unreadable(path, error):
    return Result(
        "codex",
        CONFLICT,
        path,
        "config.toml is not valid TOML (%s); fix it and run this again" % error,
    )


def _apply_codex(config, path, state, dry_run):
    original = _read_text(path)
    try:
        rest, installed = _strip_codex_block(original)
        table_end, blocker = _codex_user_otel(rest)
    except _TomlError as exc:
        return _codex_unreadable(path, exc)
    if installed and blocker:
        # Codex does not start on a file that sets the same key twice, and the
        # headers helper would send us their credentials. Theirs wins, and ours
        # must not be left behind to go stale.
        if not dry_run:
            _write(path, rest.lstrip("\n"))
            state.pop("codex", None)
        return Result(
            "codex",
            CONFLICT,
            path,
            "config.toml now sets %s itself; %s our block and left yours"
            % (blocker, "would have removed" if dry_run else "removed"),
        )
    if blocker:
        return Result(
            "codex",
            CONFLICT,
            path,
            "config.toml already sets %s; leaving it alone" % blocker,
        )
    rendered = _render_codex(config, rest, table_end)
    error = _toml_check(rendered)
    if error:
        return Result("codex", CONFLICT, path, "result would not parse as TOML: %s" % error)
    if rendered == original:
        return Result("codex", UNCHANGED, path, rendered=rendered)
    if not dry_run:
        _write(path, rendered)
        state["codex"] = {"path": path}
    return Result("codex", WROTE, path, rendered=rendered)


def _remove_codex(path, state):
    original = _read_text(path)
    try:
        rest, found = _strip_codex_block(original)
    except _TomlError as exc:
        return _codex_unreadable(path, exc)
    state.pop("codex", None)
    if not found:
        return Result("codex", ABSENT, path)
    _write(path, rest.lstrip("\n"))
    return Result("codex", REMOVED, path)


# --- Gemini CLI ----------------------------------------------------------------


def gemini_telemetry(config):
    return {
        "enabled": True,
        "target": "local",
        # Gemini appends v1/traces (and v1/logs, v1/metrics) itself.
        "otlpEndpoint": config.endpoint,
        "otlpProtocol": "http",
        "otlpHeaders": _headers(config),
        "logPrompts": bool(config.capture_content),
        "traces": True,
    }


def _apply_gemini(config, path, state, dry_run):
    settings = _read_json(path)
    current = settings.get("telemetry")
    ours = (state.get("gemini-cli") or {}).get("telemetry")
    if current and current != ours:
        return Result(
            "gemini-cli",
            CONFLICT,
            path,
            "settings.json already has a telemetry section; leaving it alone",
        )
    wanted = gemini_telemetry(config)
    merged = dict(settings)
    merged["telemetry"] = wanted
    rendered = json.dumps(merged, indent=2) + "\n"
    if current == wanted:
        return Result("gemini-cli", UNCHANGED, path, rendered=rendered)
    if not dry_run:
        _write(path, rendered)
        state["gemini-cli"] = {"path": path, "telemetry": wanted}
    return Result("gemini-cli", WROTE, path, rendered=rendered)


def _remove_gemini(path, state):
    ours = (state.get("gemini-cli") or {}).get("telemetry")
    state.pop("gemini-cli", None)
    if not ours or not os.path.exists(path):
        return Result("gemini-cli", ABSENT, path)
    settings = _read_json(path)
    if settings.get("telemetry") != ours:
        return Result("gemini-cli", ABSENT, path, "telemetry was changed since install; kept")
    settings.pop("telemetry")
    _write(path, json.dumps(settings, indent=2) + "\n")
    return Result("gemini-cli", REMOVED, path)


# --- entry points ----------------------------------------------------------------


def apply(agent, target=None, dry_run=False, include_gemini=False, env=None):
    """Configure ``agent``'s native trace exporter. Returns a :class:`Result`."""
    env = os.environ if env is None else env
    if agent not in SUPPORTED:
        return Result(agent, UNSUPPORTED, detail="no native OpenTelemetry export")
    if agent == "gemini-cli" and not include_gemini:
        return Result(
            agent,
            OPT_IN,
            detail="Gemini also exports logs and metrics when on; pass --native-otel-gemini",
        )
    config = config_module.resolve(agent=agent, env=env)
    path = os.path.expanduser(target or TARGETS[agent])
    state = load_state(config)
    before = dict(state)
    if agent == "claude-code":
        result = _apply_claude_code(config, path, state, dry_run, env)
    elif agent == "codex":
        result = _apply_codex(config, path, state, dry_run)
    else:
        result = _apply_gemini(config, path, state, dry_run)
    if not dry_run and state != before:
        _save_state(config, state)
    return result


def remove(agent, target=None, env=None):
    """Undo :func:`apply` for ``agent``, touching only what it wrote."""
    if agent not in SUPPORTED:
        return Result(agent, UNSUPPORTED)
    config = config_module.resolve(agent=agent, env=env)
    path = os.path.expanduser(target or TARGETS[agent])
    state = load_state(config)
    if agent == "claude-code":
        result = _remove_claude_code(path, state)
    elif agent == "codex":
        result = _remove_codex(path, state)
    else:
        result = _remove_gemini(path, state)
    _save_state(config, state)
    return result


def status(agent, config):
    """One line for ``doctor``: is native export on for this agent?"""
    if agent not in SUPPORTED:
        return "n/a (no native OTel)"
    entry = load_state(config).get(agent)
    if not entry:
        return "off"
    return "on (%s)" % entry.get("path", TARGETS[agent])


def main(argv=None):
    """``native-otel <agent...> [--uninstall] [--dry-run] [--native-otel-gemini]``"""
    argv = list(sys.argv[1:] if argv is None else argv)
    agents = [a for a in argv if not a.startswith("-")]
    if not agents:
        raise SystemExit(
            "usage: conviva-agent-hook native-otel <%s>... [--uninstall] [--dry-run] "
            "[--native-otel-gemini]" % "|".join(SUPPORTED)
        )
    uninstall = "--uninstall" in argv
    dry_run = "--dry-run" in argv
    include_gemini = "--native-otel-gemini" in argv

    for agent in agents:
        try:
            if uninstall:
                result = remove(agent)
            else:
                result = apply(agent, dry_run=dry_run, include_gemini=include_gemini)
        except config_module.ConfigError as exc:
            sys.stderr.write("native otel  %-12s not configured: %s\n" % (agent, exc))
            continue
        if dry_run and result.rendered is not None:
            sys.stdout.write("--- %s native otel (%s)\n%s" % (agent, result.path, result.rendered))
        line = "native otel  %-12s %s" % (agent, result.status)
        if result.path and result.status in (WROTE, UNCHANGED, REMOVED):
            line += " — %s" % result.path
        if result.detail:
            line += " (%s)" % result.detail
        sys.stderr.write(line + "\n")
    # Never fails the install: hooks are the primary path, this is extra.
    return 0


if __name__ == "__main__":
    sys.exit(main())
