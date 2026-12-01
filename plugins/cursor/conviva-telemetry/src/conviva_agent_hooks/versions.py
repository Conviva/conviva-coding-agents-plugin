"""Which version of the coding agent produced a span.

Only Cursor puts its version in the hook payload. The others leave it on disk:

* **Claude Code** stamps ``"version"`` on every transcript line.
* **Codex** records ``cli_version`` in the rollout file's ``session_meta``.
* **Any agent** can be traced back from the executable on ``PATH``: native
  installers keep one directory per version (``…/claude/versions/2.1.332``,
  ``…/Caskroom/codex/0.169.0``) and npm installs sit next to a
  ``package.json``.

The first two describe the process that is actually running. The executable
only says what is installed now, which can differ after an upgrade mid-session,
so it is the last resort and is labelled as such on the span
(``agent.version_source``).

A version is looked up once per session and kept in session state. Every
lookup is a few stats and a short file read; nothing here starts a process,
because this runs inside a hook.
"""

import json
import os
import re
import shutil

#: ``2.1.332``, ``0.169.0``, ``1.7.0-beta.2``, ``2026.09.15-d2fe57e``.
_VERSION_DIR = re.compile(r"^v?(\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?)$")

#: How far up from the executable to look for a version directory or package.
_MAX_DEPTH = 6

#: Session-state key the resolved ``{"version", "source"}`` is cached under.
_STATE_KEY = "agent_version"


def from_executable(names, packages=(), env=None):
    """The version of the first of ``names`` found on ``PATH``, or ``None``.

    ``packages`` are the npm package names whose ``package.json`` counts as the
    agent's own; any other ``package.json`` met on the way up is ignored.
    """
    env = os.environ if env is None else env
    search = env.get("PATH")
    for name in names:
        try:
            found = shutil.which(name, path=search)
        except Exception:
            found = None
        if not found:
            continue
        version = _version_near(os.path.realpath(found), packages)
        if version:
            return version
    return None


def _version_near(path, packages):
    directory = path if os.path.isdir(path) else os.path.dirname(path)
    candidates = [path, directory]
    for _ in range(_MAX_DEPTH):
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        candidates.append(parent)
        directory = parent
    for candidate in candidates:
        if packages:
            version = _package_version(os.path.join(candidate, "package.json"), packages)
            if version:
                return version
        match = _VERSION_DIR.match(os.path.basename(candidate))
        if match:
            return match.group(1)
    return None


def _package_version(path, packages):
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(256 * 1024).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("name") not in packages:
        return None
    version = data.get("version")
    return version if isinstance(version, str) and version else None


def resolve(adapter, payload, recorder, env=None):
    """``(version, source)`` for this session, or ``(None, None)``.

    Order: the payload (fresh on every hook), then the session's cached value,
    then the adapter's own files, then the executable.
    """
    version = adapter.agent_version(payload)
    if version:
        return str(version), "payload"

    try:
        cached = recorder.recall(_STATE_KEY)
    except Exception:
        cached = None
    if not (isinstance(cached, dict) and cached.get("version")):
        cached = None
    # A session-file answer is final. One from the executable is provisional:
    # at SessionStart the transcript may not exist yet, so later hooks keep
    # trying for the better source and replace it once they find one.
    if cached and cached.get("source") == "session_file":
        return cached["version"], cached["source"]

    found = None
    try:
        version = adapter.agent_version_from_files(payload)
        if version:
            found = {"version": str(version), "source": "session_file"}
        elif cached:
            return cached["version"], cached.get("source")
        else:
            version = from_executable(adapter.executables, adapter.npm_packages, env=env)
            if version:
                found = {"version": version, "source": "executable"}
    except Exception:
        found = None

    if not found:
        return None, None
    try:
        recorder.remember(_STATE_KEY, found)
    except Exception:
        pass
    return found["version"], found["source"]
