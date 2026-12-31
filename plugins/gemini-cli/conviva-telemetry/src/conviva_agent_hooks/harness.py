"""What is set up around the model: skills, plugins, MCP servers and hooks (CA-19).

No hook payload says any of this, so it is read from the agents' configuration
files, once, when a session starts. Three rules:

* **Names, counts and hashes only.** A hook's command, a server's URL,
  arguments, headers and environment can all hold a token or a user name. They
  are never sent, and a type that is not one we know is sent as ``unknown``.
* **Not ours.** Our own hooks and plugin are left out. Otherwise every session
  would show that a hook is installed.
* **Unknown is not zero.** A file that cannot be read is counted in
  ``unreadable``, and a group with nothing else to go on has no ``count``.

What a file says is not always what is in effect: agents merge more layers than
are read here, and options on the command line are in no file. The locations are
the agents' own and can change with any release.
"""

import hashlib
import json
import os
import re
import stat
import time

from . import redact
from .hookcheck import PLUGIN_NAME
from .install import MARKER

PREFIX = "harness."

#: For all the files together. This runs while the agent waits for its hook.
BUDGET_SECONDS = 0.5

MAX_CONFIG_BYTES = 16 * 1024 * 1024
MAX_SKILL_BYTES = 1024 * 1024
MAX_NAME_CHARS = 200

#: Also the order of the lists, so that what a developer chose is the last to go
#: when a list is too long.
_SCOPES = ("project", "local", "user", "plugin", "builtin")

_CONNECTIONS = ("stdio", "http", "sse", "streamable-http", "ws")


class _Unreadable(Exception):
    """The file is there but cannot be used."""


class _OutOfTime(Exception):
    pass


def _hash(data):
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    return hashlib.sha256(data).hexdigest()[:16]


def _name(value):
    return redact.truncate(redact.scrub(str(value)), MAX_NAME_CHARS)[0]


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _is_ours(plugin):
    return plugin.split("@")[0] == PLUGIN_NAME


class _Files:
    """Reads files within the time allowed, noting the ones that fail."""

    def __init__(self, cwd, env, deadline):
        self.env = env
        self.deadline = deadline
        self.home = env.get("HOME") or os.path.expanduser("~")
        self.unreadable = set()
        self.roots = _roots(cwd)
        self._parsed = {}

    def folder(self, variable, default):
        """An agent's configuration folder, which ``variable`` can move."""
        moved = self.env.get(variable)
        if moved:
            return os.path.join(self.home, moved[2:]) if moved.startswith("~/") else moved
        return os.path.join(self.home, default)

    def in_time(self):
        if time.monotonic() > self.deadline:
            raise _OutOfTime()

    def read(self, path, limit):
        """The file's bytes, or ``None`` if there is no such file."""
        self.in_time()
        try:
            found = os.stat(path)
            # Opening a pipe would wait for someone to write to it.
            if not stat.S_ISREG(found.st_mode) or found.st_size > limit:
                raise _Unreadable()
            with open(path, "rb") as handle:
                return handle.read(limit)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except (OSError, ValueError):
            raise _Unreadable()

    def _decoded(self, path):
        return (self.read(path, MAX_CONFIG_BYTES) or b"").decode("utf-8-sig", "replace")

    def text(self, path):
        try:
            return self._decoded(path)
        except _Unreadable:
            self.unreadable.add(path)
            return ""

    def json(self, path):
        """The object in a JSON file; ``{}`` if it is missing or unreadable."""
        if path not in self._parsed:
            try:
                text = self._decoded(path)
                parsed = json.loads(text) if text.strip() else {}
            except (_Unreadable, ValueError, RecursionError):
                # Remembered as such, for the next group that asks for it.
                parsed = None
            self._parsed[path] = parsed
        if not isinstance(self._parsed[path], dict):
            self.unreadable.add(path)
            return {}
        return self._parsed[path]

    def folders_in(self, path):
        """Names of the visible folders in ``path``, links included."""
        self.in_time()
        try:
            names = sorted(os.listdir(path))
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError:
            self.unreadable.add(path)
            return []
        found = []
        for name in names:
            self.in_time()  # on a network drive each look can be slow
            if name[:1] != "." and os.path.isdir(os.path.join(path, name)):
                found.append(name)
        return found


def _roots(cwd):
    """The repository the session is in, then its folder inside it.

    Project files can be in either. Without a repository, just the folder.
    """
    if not cwd:
        return []
    cwd = folder = os.path.abspath(cwd)
    while not os.path.exists(os.path.join(folder, ".git")):
        parent = os.path.dirname(folder)
        if parent == folder:
            return [cwd]
        folder = parent
    return [folder] if folder == cwd else [folder, cwd]


def _once(sources):
    """``sources`` without paths seen before: a home folder can be a repository."""
    seen = set()
    for scope, path in sources:
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            yield scope, path


# --- skills ------------------------------------------------------------------


def _skills(files, sources):
    found = []
    for scope, folder in _once(sources):
        for name in files.folders_in(folder):
            item = {"name": _name(name), "scope": scope}
            path = os.path.join(folder, name, "SKILL.md")
            try:
                data = files.read(path, MAX_SKILL_BYTES)
                if data is None:
                    continue
                item["hash"] = _hash(data)
            except _Unreadable:
                files.unreadable.add(path)  # still a skill, only without its hash
            found.append(item)
    return found


# --- MCP servers -------------------------------------------------------------


def _connection(server):
    kind = server.get("type") or server.get("transport")
    if kind in _CONNECTIONS:
        return kind
    if kind:
        return "unknown"
    return "stdio" if server.get("command") else "http" if server.get("url") else "unknown"


def _servers(scope, servers):
    return [
        {"name": _name(name), "scope": scope, "connection": _connection(server)}
        for name, server in _dict(servers).items() if isinstance(server, dict)
    ]


# --- hooks -------------------------------------------------------------------


def _hook_entries(hooks):
    """``(event, command)`` for each hook, flat (Cursor) or nested (the rest)."""
    for event, entries in _dict(hooks).items():
        for entry in _list(entries):
            if not isinstance(entry, dict):
                continue
            for hook in _list(entry.get("hooks")) if "hooks" in entry else [entry]:
                if isinstance(hook, dict):
                    command = hook.get("command")
                    yield event, command if isinstance(command, str) else None


def _hooks(files, declared):
    """One item per event. ``declared`` is what each file has under ``hooks``."""
    home = re.compile(r"(?:%s|\$HOME|\$\{HOME\})(?![\w.-])" % re.escape(files.home.rstrip("/")))
    events = {}
    for hooks in declared:
        for event, command in _hook_entries(hooks):
            if command and MARKER in command:
                continue
            item = events.setdefault(event, {"event": _name(event), "count": 0, "hashes": []})
            item["count"] += 1
            if command:
                # The same hook has the same hash on every machine.
                item["hashes"].append(_hash(home.sub("~", command)))
    return [events[event] for event in sorted(events)]


# --- Claude Code -------------------------------------------------------------


class _ClaudeCode:
    def __init__(self, files):
        self.files = files
        self.folder = files.folder("CLAUDE_CONFIG_DIR", ".claude")
        # Next to the folder by default, but inside one that was moved.
        self.state = os.path.join(
            self.folder if files.env.get("CLAUDE_CONFIG_DIR") else files.home, ".claude.json"
        )

    def _settings(self):
        """Each settings file's content, the ones that win last."""
        sources = [("user", os.path.join(self.folder, "settings.json"))]
        for name in ("settings.json", "settings.local.json"):
            sources += [("project", os.path.join(r, ".claude", name)) for r in self.files.roots]
        return [self.files.json(path) for _, path in _once(sources)]

    def _installed(self):
        """``(id, enabled, entry)`` for the plugins installed for this session."""
        enabled = {}
        for settings in self._settings():
            enabled.update(_dict(settings.get("enabledPlugins")))
        listed = self.files.json(os.path.join(self.folder, "plugins", "installed_plugins.json"))
        here = {os.path.realpath(root) for root in self.files.roots}
        for plugin, entries in sorted(_dict(listed.get("plugins")).items()):
            if _is_ours(plugin):
                continue
            for entry in entries if isinstance(entries, list) else [entries]:
                if not isinstance(entry, dict):
                    continue
                project = entry.get("projectPath")
                if isinstance(project, str) and os.path.realpath(project) not in here:
                    continue  # installed for another repository
                yield plugin, enabled.get(plugin), entry
                break

    def _from_plugins(self, key, default):
        """What each enabled plugin declares as ``key``, in its manifest or a file."""
        for _, enabled, entry in self._installed():
            root = entry.get("installPath")
            if enabled is not True or not isinstance(root, str):
                continue
            manifest = self.files.json(os.path.join(root, ".claude-plugin", "plugin.json"))
            declared = manifest.get(key)
            real = os.path.realpath(root)
            sources = [("plugin", os.path.join(root, default))]
            for value in declared if isinstance(declared, list) else [declared]:
                if isinstance(value, dict):
                    yield value.get(key, value)
                elif isinstance(value, str):
                    path = os.path.join(root, value)
                    if os.path.realpath(path).startswith(real + os.sep):
                        sources.append(("plugin", path))
            for _, path in _once(sources):
                content = self.files.json(path)
                yield content.get(key, content)

    def skills(self):
        return _skills(self.files, [("user", os.path.join(self.folder, "skills"))] + [
            ("project", os.path.join(root, ".claude", "skills")) for root in self.files.roots
        ])

    def plugins(self):
        found = []
        for plugin, enabled, entry in self._installed():
            item = {"name": _name(plugin)}
            if isinstance(enabled, bool):
                item["enabled"] = enabled
            if isinstance(entry.get("version"), str):
                item["version"] = _name(entry["version"])
            found.append(item)
        return found

    def mcp_servers(self):
        state = self.files.json(self.state)
        found = _servers("user", state.get("mcpServers"))
        for root in self.files.roots:
            project = _dict(_dict(state.get("projects")).get(root))
            found += _servers("local", project.get("mcpServers"))
            listed = self.files.json(os.path.join(root, ".mcp.json"))
            found += _servers("project", listed.get("mcpServers"))
        for servers in self._from_plugins("mcpServers", ".mcp.json"):
            found += _servers("plugin", servers)
        return found

    def hooks(self):
        declared = [settings.get("hooks") for settings in self._settings()]
        declared += self._from_plugins("hooks", os.path.join("hooks", "hooks.json"))
        return _hooks(self.files, declared)


# --- Codex -------------------------------------------------------------------

_KEY = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|[A-Za-z0-9_-]+)"""
_HEADER = re.compile(r"^\[\s*(%s(?:\s*\.\s*%s)*)\s*\]\s*(?:#.*)?$" % (_KEY, _KEY))
_VALUE = re.compile(r"^(%s)\s*=\s*(.*)$" % _KEY)


_ESCAPE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|([btnfr\"\\]))")
_ESCAPED = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def _unescape(match):
    if match.group(3):
        return _ESCAPED[match.group(3)]
    code = int(match.group(1) or match.group(2), 16)
    if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        return match.group(0)  # not a character
    return chr(code)


def _toml_key(key):
    """What a key says: only double quotes have escapes."""
    if key[:1] == '"':
        return _ESCAPE.sub(_unescape, key[1:-1])
    return key[1:-1] if key[:1] == "'" else key


def toml_tables(text, section):
    """``{name: {key: raw value}}`` for the ``[section.name]`` tables in ``text``.

    Read by hand: ``tomllib`` needs Python 3.11 and this runs on 3.9. Codex
    writes these as tables; the inline forms TOML also allows are not read.
    """
    tables = {}
    current = None
    quotes = None  # the marker that ends the multi-line string we are in
    for line in text.splitlines():
        line = line.strip()
        if quotes:
            if line.count(quotes) % 2:
                quotes = None
            continue
        if line.startswith("["):
            header = _HEADER.match(line)
            parts = [_toml_key(p) for p in re.findall(_KEY, header.group(1))] if header else []
            current = None
            if len(parts) > 1 and parts[0] == section:
                table = tables.setdefault(parts[1], {})
                current = table if len(parts) == 2 else None
            continue
        value = _VALUE.match(line)
        if not value:
            continue
        for marker in ('"""', "'''"):
            if value.group(2).startswith(marker) and value.group(2).count(marker) % 2:
                quotes = marker
        if current is not None:
            current[_toml_key(value.group(1))] = value.group(2)
    return tables


class _Codex:
    def __init__(self, files):
        self.files = files
        self.folder = files.folder("CODEX_HOME", ".codex")

    def _tables(self, section):
        return sorted(toml_tables(
            self.files.text(os.path.join(self.folder, "config.toml")), section
        ).items())

    def skills(self):
        skills = os.path.join(self.folder, "skills")
        return _skills(self.files, [
            ("user", skills),
            ("builtin", os.path.join(skills, ".system")),
            ("user", os.path.join(self.files.home, ".agents", "skills")),
        ] + [("project", os.path.join(root, ".agents", "skills")) for root in self.files.roots])

    def plugins(self):
        found = []
        for plugin, table in self._tables("plugins"):
            if _is_ours(plugin):
                continue
            off = re.match(r"false\b", table.get("enabled", ""))
            item = {"name": _name(plugin), "enabled": not off}
            name, _, marketplace = plugin.partition("@")
            versions = self.files.folders_in(
                os.path.join(self.folder, "plugins", "cache", marketplace, name)
            ) if marketplace else []
            if len(versions) == 1:
                item["version"] = _name(versions[0])
            found.append(item)
        return found

    def mcp_servers(self):
        return _servers("user", {
            # Only whether these are there, never what they say.
            name: {key: True for key in ("command", "url") if key in table}
            for name, table in self._tables("mcp_servers")
        })

    def hooks(self):
        listed = self.files.json(os.path.join(self.folder, "hooks.json"))
        return _hooks(self.files, [listed.get("hooks")])


# --- Cursor ------------------------------------------------------------------


class _Cursor:
    def __init__(self, files):
        self.files = files
        self.folder = os.path.join(files.home, ".cursor")

    def skills(self):
        return _skills(self.files, [
            ("user", os.path.join(self.folder, "skills")),
            # The ones Cursor ships and updates itself.
            ("builtin", os.path.join(self.folder, "skills-cursor")),
            ("user", os.path.join(self.files.home, ".agents", "skills")),
        ])

    def _version(self, folder):
        for manifest in (os.path.join(".cursor-plugin", "plugin.json"), "plugin.json",
                         os.path.join(".claude-plugin", "plugin.json")):
            version = self.files.json(os.path.join(folder, manifest)).get("version")
            if isinstance(version, str):
                return _name(version)
        return None

    def plugins(self):
        """What is on disk. Cursor records nowhere we know of what is enabled."""
        copies = {}
        local = os.path.join(self.folder, "plugins", "local")
        for name in self.files.folders_in(local):
            copies[name] = [os.path.join(local, name)]
        cache = os.path.join(self.folder, "plugins", "cache")
        for marketplace in self.files.folders_in(cache):
            for name in self.files.folders_in(os.path.join(cache, marketplace)):
                folder = os.path.join(cache, marketplace, name)
                copies["%s@%s" % (name, marketplace)] = [
                    os.path.join(folder, copy) for copy in self.files.folders_in(folder)
                ]
        found = []
        for plugin, folders in sorted(copies.items()):
            if _is_ours(plugin):
                continue
            item = {"name": _name(plugin)}
            version = self._version(folders[0]) if len(folders) == 1 else None
            if version:
                item["version"] = version
            found.append(item)
        return found

    def mcp_servers(self):
        found = []
        for scope, path in _once(
            [("user", os.path.join(self.folder, "mcp.json"))]
            + [("project", os.path.join(r, ".cursor", "mcp.json")) for r in self.files.roots]
        ):
            found += _servers(scope, self.files.json(path).get("mcpServers"))
        return found

    def hooks(self):
        listed = self.files.json(os.path.join(self.folder, "hooks.json"))
        return _hooks(self.files, [listed.get("hooks")])


# --- the span's attributes ---------------------------------------------------

_READERS = {"claude-code": _ClaudeCode, "codex": _Codex, "cursor": _Cursor}
_GROUPS = ("skills", "plugins", "mcp_servers", "hooks")


def _order(item):
    scope = item.get("scope")
    return (_SCOPES.index(scope) if scope else 0, item.get("name") or item.get("event"))


def _dump(items, max_chars):
    """``(json, whether items were left out)``, cut between items."""
    kept, size = [], 2
    for item in items:
        text = redact.dump(item)
        size += len(text) + bool(kept)
        if size > max_chars:
            return "[%s]" % ",".join(kept), True
        kept.append(text)
    return "[%s]" % ",".join(kept), False


def collect(agent, cwd=None, env=None, max_chars=8192, seconds=BUDGET_SECONDS):
    """The ``harness`` span's attributes, or ``{}`` for an agent not covered."""
    if agent not in _READERS:
        return {}
    files = _Files(cwd, os.environ if env is None else env, time.monotonic() + seconds)
    reader = _READERS[agent](files)
    attributes = {}
    for group in _GROUPS:
        files.unreadable = set()
        try:
            items = sorted(getattr(reader, group)(), key=_order)
        except _OutOfTime:
            attributes[PREFIX + "incomplete"] = True
            break
        key = PREFIX + group
        if files.unreadable:
            attributes[key + ".unreadable"] = len(files.unreadable)
            if not items:
                continue
        # Hooks are listed by event, and an event can have several.
        attributes[key + ".count"] = sum(item.get("count", 1) for item in items)
        attributes[key + ".items"], cut = _dump(items, max_chars)
        if cut:
            attributes[key + ".truncated"] = True
    return attributes
