"""What the hooks are running inside: the application, and the kind of machine.

**The application** (action item 36). Hooks do not only run in the agent they
were written for. Cursor runs the ones in ``~/.claude/settings.json`` as well
as its own, and the Claude Code adapter then reported a Claude Code version
for work Claude Code had no part in. The evidence, strongest first:

* ``payload``: only Cursor sends ``cursor_version``;
* ``transcript_path``: each application writes below a directory of its own;
* ``process``: the nearest ancestor that is a known application. Asked for only
  when the others are silent, since it starts a process, and once a session.

**The machine** (items 59, 61, 62). On a laptop the detached flusher finishes
whenever it likes. A CI job or a cloud agent's machine is gone the moment the
agent exits, taking the spool with it, so there the hook waits for the send.
"""

import os
import re
import subprocess

CLAUDE_CODE = "claude-code"
CURSOR = "cursor"
CODEX = "codex"
GEMINI = "gemini-cli"

_PATHS = (
    (re.compile(r"[/\\]\.cursor[/\\]"), CURSOR),
    (re.compile(r"[/\\]\.claude[/\\]"), CLAUDE_CODE),
    (re.compile(r"[/\\]\.codex[/\\]"), CODEX),
    (re.compile(r"[/\\]\.gemini[/\\]"), GEMINI),
)

#: Matched against each ancestor's executable, as a name and as a path (native
#: Claude Code builds are files named by version).
_PROCESSES = (
    (re.compile(r"^(cursor|cursor-agent|cursor helper.*)$", re.I), CURSOR),
    (re.compile(r"^claude$|[/\\]claude[/\\]versions[/\\]", re.I), CLAUDE_CODE),
    (re.compile(r"^codex$", re.I), CODEX),
    (re.compile(r"^gemini$", re.I), GEMINI),
)

_MAX_ANCESTORS = 8
_STATE_KEY = "host_process"


def detect(adapter, payload, recorder=None, processes=None):
    """``(application, source)`` running this hook, or ``(None, None)``."""
    if payload.get("cursor_version"):
        return CURSOR, "payload"
    path = payload.get("transcript_path")
    if isinstance(path, str):
        for pattern, name in _PATHS:
            if pattern.search(path):
                return name, "transcript_path"
    if recorder is None:
        return None, None
    # Once per session: the answer cannot change, and asking costs a process.
    known = recorder.recall(_STATE_KEY)
    if known is None:
        known = _from_processes(processes or _process_table) or ""
        recorder.remember(_STATE_KEY, known)
    return (known, "process") if known else (None, None)


def _process_table():
    """``{pid: (parent pid, command name)}`` for every process."""
    try:
        listed = subprocess.run(
            ["ps", "-Ao", "pid=,ppid=,comm="], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=1.0, check=False,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return {}
    table = {}
    for line in listed.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return table


def _from_processes(processes):
    table = processes()
    pid = os.getppid()
    for _ in range(_MAX_ANCESTORS):
        if pid not in table:
            return None
        pid, command = table[pid]
        for pattern, name in _PROCESSES:
            if pattern.search(command) or pattern.search(os.path.basename(command)):
                return name
    return None


# --- the machine ----------------------------------------------------------------

#: Set by the CI systems themselves.
_CI = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL", "TF_BUILD")


def environment_type(env=None):
    """Where the agent runs, coarsely: the thing that explains odd fleets."""
    env = os.environ if env is None else env
    if any(env.get(name) for name in _CI):
        return "ci"
    if (env.get("CLAUDE_CODE_REMOTE") or "").lower() == "true":
        # Claude Code on the web: the one cloud agent that documents a sign.
        return "cloud_agent"
    if env.get("CODESPACES"):
        return "codespace"
    if env.get("REMOTE_CONTAINERS") or os.path.exists("/.dockerenv") or os.path.exists(
        "/run/.containerenv"
    ):
        return "container"
    if env.get("WSL_DISTRO_NAME"):
        return "wsl"
    if env.get("SSH_CONNECTION") or env.get("SSH_TTY"):
        return "ssh"
    return "desktop"


def must_send_now(setting, completes_session, env=None):
    """Whether this hook should wait for its spans to be sent.

    ``setting`` is ``flushInline``: ``always``, ``never``, or ``auto``. Auto
    waits after every turn where the machine may vanish with the agent, and
    at the session's end in a container, which may.
    """
    if setting in ("always", "never"):
        return setting == "always"
    kind = environment_type(env)
    return kind in ("ci", "cloud_agent") or (kind == "container" and completes_session)
