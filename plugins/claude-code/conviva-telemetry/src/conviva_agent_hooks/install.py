"""``conviva-agent-hook install <agent>`` — merge a hook manifest into place.

None of these agents can find the plugin on their own, so every manifest ships
with a placeholder where its own directory goes and this turns the placeholder
into an absolute path: ``CONVIVA_HOOK_DIR`` for Codex, Cursor and Gemini, and
``${CLAUDE_PLUGIN_ROOT}`` for Claude Code.

Claude Code is the one agent that can also substitute for itself, but only when
the plugin is loaded *as a plugin* — through a marketplace. Installed the way
everyone else is, straight into ``~/.claude/settings.json``, nothing expands
that variable and the hooks would silently never run. So it is substituted here
too, and the manifest keeps the plugin-native spelling for the day it ships
through a marketplace.

Merging matters more than it sounds. These config files are shared — a user may
already have their own hooks in ``~/.cursor/hooks.json`` — so this merges by
event and removes only entries it previously wrote (recognized by the
``conviva-hook`` marker in the command), rather than replacing the file.
"""

import json
import os
import re
import shutil
import sys

PLACEHOLDER = "CONVIVA_HOOK_DIR"

#: Claude Code's own name for the same thing.
PLUGIN_ROOT_PLACEHOLDER = "${CLAUDE_PLUGIN_ROOT}"

#: Marks a command as ours, for idempotent re-install and for ``--uninstall``.
MARKER = "conviva-hook"

#: agent -> (manifest file inside the plugin dir, default install target)
TARGETS = {
    "codex": ("hooks.json", os.path.join("~", ".codex", "hooks.json")),
    "cursor": ("hooks.json", os.path.join("~", ".cursor", "hooks.json")),
    "gemini-cli": (
        "settings.hooks.json",
        os.path.join("~", ".gemini", "settings.json"),
    ),
    "claude-code": ("hooks/hooks.json", os.path.join("~", ".claude", "settings.json")),
}


def plugin_dir(agent):
    """The plugin directory for ``agent``, a sibling of this package."""
    src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(src, agent)


#: Events an older agent complains about, and the first version that has them.
#: Before then Claude Code opens every terminal session with a warning about an
#: unknown hook event in its settings. Codex and Cursor ignore what they do not
#: know. For the versions of all events see ``docs/hooks.json``.
MIN_VERSIONS = {
    "claude-code": {
        "TaskCompleted": (2, 1, 33),
        "TeammateIdle": (2, 1, 33),
        "Elicitation": (2, 1, 76),
        "ElicitationResult": (2, 1, 76),
        "TaskCreated": (2, 1, 84),
        "UserPromptExpansion": (2, 1, 116),
        "PostModelSwitch": (2, 1, 251),
        "PreSkillShellCommand": (2, 1, 332),
        "Interrupt": (2, 1, 335),
    }
}

#: Where agents are commonly installed. A hook or an MDM script may run with a
#: ``PATH`` that lacks them.
_USUAL_BINS = (os.path.join("~", ".local", "bin"), "/opt/homebrew/bin", "/usr/local/bin")


def agent_version(agent, env=None):
    """The installed agent's version as a tuple of numbers, or ``None``."""
    from . import adapters, versions

    adapter = adapters.get(agent)
    env = os.environ if env is None else env
    path = [env.get("PATH") or ""] + [os.path.expanduser(p) for p in _USUAL_BINS]
    found = versions.from_executable(
        adapter.executables, adapter.npm_packages, env={"PATH": os.pathsep.join(path)}
    )
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", found or "")
    return tuple(int(part) for part in match.groups()) if match else None


def supported_manifest(agent, version=None):
    """The manifest without the events this machine's agent does not know.

    With no version to go by they are left out as well: the adapters work
    without them. The hook check adds them once the agent is new enough.
    """
    manifest = load_manifest(agent)
    needed = MIN_VERSIONS.get(agent)
    if needed:
        version = version or agent_version(agent) or ()
        for event, minimum in needed.items():
            if version < minimum:
                manifest["hooks"].pop(event, None)
    return manifest


#: Cursor's file-read hook fires on every read, so it is left out when
#: ``captureFileEvents`` is off rather than started for nothing.
FILE_READ_HOOKS = {"cursor": "beforeReadFile"}

#: Codex waits for this one before every model request, and all it adds is the
#: request's start time, so it is installed only for ``llmRequestSpans``.
REQUEST_TIMING_HOOKS = {"codex": "PreModelRequest"}


def _file_events_on(env=None):
    from . import config as config_module

    return _switched_on(config_module.CAPTURE_FILE_EVENTS_ENV, "captureFileEvents", env, True)


def _request_spans_on(env=None):
    from . import config as config_module

    return _switched_on(config_module.LLM_REQUEST_SPANS_ENV, "llmRequestSpans", env)


def _switched_on(variable, key, env=None, default=False):
    from . import config as config_module

    env = os.environ if env is None else env
    try:
        file_values = config_module.load_config_file()
    except config_module.ConfigError:
        file_values = {}
    value = config_module._first(env.get(variable), file_values.get(key))
    return config_module._as_bool(value, default)


def load_manifest(agent, file_events=None, command_dir=None, request_spans=None):
    filename, _ = TARGETS[agent]
    directory = plugin_dir(agent)
    path = os.path.join(directory, filename)
    with open(path, "r", encoding="utf-8") as handle:
        raw = handle.read()
    resolved = raw.replace(PLACEHOLDER, command_dir or directory)
    resolved = resolved.replace(PLUGIN_ROOT_PLACEHOLDER, directory)
    manifest = json.loads(resolved)
    event = FILE_READ_HOOKS.get(agent)
    if event and not (file_events if file_events is not None else _file_events_on()):
        manifest["hooks"].pop(event, None)
    event = REQUEST_TIMING_HOOKS.get(agent)
    if event and (request_spans if request_spans is not None else _request_spans_on()):
        command = "%s/scripts/%s %s %s" % (command_dir or directory, MARKER, agent, event)
        manifest["hooks"][event] = [
            {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
        ]
    return manifest


def _read_existing(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise SystemExit("%s is not valid JSON (%s); fix or move it first." % (path, exc))
    return loaded if isinstance(loaded, dict) else {}


def _is_ours(entry):
    """Does this hook entry belong to us?"""
    if not isinstance(entry, dict):
        return False
    if MARKER in str(entry.get("command", "")):
        return True
    # Claude Code / Codex / Gemini nest the commands one level deeper.
    return any(
        MARKER in str(inner.get("command", ""))
        for inner in entry.get("hooks", [])
        if isinstance(inner, dict)
    )


def _known_codex_hook(item, expected, event):
    """Accept only the current definition or a known migration."""
    command = item.get("command", "")
    if command != expected["command"]:
        # A removed, versioned plugin directory can be repaired in place.
        script = command.partition(" ")[0]
        if (not re.fullmatch(r"/[^ ]+/\d+\.\d+\.\d+/src/codex/scripts/conviva-hook", script)
                or command != f"{script} codex {event}" or os.path.exists(script)):
            return False
        item = dict(item, command=expected["command"])
    # These two timeouts changed between the 1.5.x and 1.6.x manifests.
    old_timeout = {"Interrupt": 10, "SessionEnd": 15}.get(event)
    return item == expected or (old_timeout is not None and item == dict(expected, timeout=old_timeout))


def merge_codex(existing, manifest):
    """Codex keys decisions by (event, group index, command index).

    Keep matching commands in their slots, including in shared groups. Never
    overwrite a custom command or silently authorize a modified definition.
    """
    hooks = dict(existing.get("hooks") or {})
    for event, incoming in manifest["hooks"].items():
        expected = incoming[0]["hooks"][0]
        groups = list(hooks.get(event, []))
        found = False
        for i, group in enumerate(groups):
            for j, item in enumerate(group.get("hooks", [])):
                command = item.get("command", "")
                if not isinstance(command, str) or "/scripts/conviva-hook codex " not in command:
                    continue
                if found or set(group) != {"hooks"} or not _known_codex_hook(item, expected, event):
                    raise ValueError(f"Review modified or duplicate Conviva {event} hook in /hooks")
                commands = list(group["hooks"])
                commands[j] = expected
                groups[i] = dict(group, hooks=commands)
                found = True
        hooks[event] = groups if found else groups + incoming
    return dict(existing, hooks=hooks)


def merge(existing, manifest, remove_only=False):
    """Fold ``manifest["hooks"]`` into ``existing``, replacing our own entries."""
    merged = dict(existing)
    hooks = dict(merged.get("hooks") or {})
    incoming = manifest.get("hooks") or {}

    for event in set(list(hooks) + list(incoming)):
        kept = []
        for entry in hooks.get(event) or []:
            if not _is_ours(entry):
                kept.append(entry)
            elif isinstance(entry.get("hooks"), list):
                # A matcher can contain both Conviva and user commands.
                others = [cmd for cmd in entry["hooks"] if not _is_ours(cmd)]
                if others:
                    kept.append(dict(entry, hooks=others))
        if not remove_only:
            kept = kept + list(incoming.get(event) or [])
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)

    if hooks:
        merged["hooks"] = hooks
    else:
        merged.pop("hooks", None)
    if "version" in manifest and not remove_only:
        merged.setdefault("version", manifest["version"])
    return merged


def install(agent, target=None, remove=False, dry_run=False, state_dir=None, watch_new=None):
    """Merge ``agent``'s hooks into its config (or take them out).

    With ``state_dir``, the agent is also recorded as installed (or removed),
    which is what lets each flush notice the hooks going missing later (E1).
    """
    if agent not in TARGETS:
        raise SystemExit(
            "unknown agent %r; expected one of %s" % (agent, ", ".join(sorted(TARGETS)))
        )
    if state_dir and not dry_run:
        from . import hookcheck

        with hookcheck.registry_lock(state_dir):
            return _install(agent, target, remove, dry_run, state_dir, watch_new)
    return _install(agent, target, remove, dry_run, state_dir, watch_new)


def _install(agent, target, remove, dry_run, state_dir, watch_new):
    path = os.path.expanduser(target or TARGETS[agent][1])
    manifest = supported_manifest(agent)
    existing = _read_existing(path)
    if agent == "codex" and not remove:
        try:
            merged = merge_codex(existing, manifest)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    else:
        merged = merge(existing, manifest, remove_only=remove)
    rendered = json.dumps(merged, indent=2) + "\n"

    if dry_run:
        sys.stdout.write(rendered)
        return path

    # Write through a symlink (a dotfiles manager's, say) rather than replace
    # it: os.replace below swaps whatever is at the path it is given.
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        # These are files people hand-edit. Keep one copy before touching them.
        shutil.copyfile(path, path + ".conviva-backup")
    # Atomically: the agent itself may read this file at any moment, and a
    # repair (E1) runs while the agent is live.
    temp = path + ".conviva-tmp-%d" % os.getpid()
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(rendered)
    if os.path.exists(path):
        shutil.copymode(path, temp)
    os.replace(temp, path)
    if state_dir:
        from . import hookcheck

        hookcheck.record_install(state_dir, agent, path, removed=remove, watch_new=watch_new)
    return path


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        raise SystemExit(
            "usage: conviva-agent-hook install <%s> [--target PATH] [--uninstall] "
            "[--dry-run]" % "|".join(sorted(TARGETS))
        )
    agent = argv.pop(0)
    target = None
    if "--target" in argv:
        index = argv.index("--target")
        try:
            target = argv[index + 1]
        except IndexError:
            raise SystemExit("--target needs a path")
    from . import config as config_module

    watch_new = None
    if "--watch-new" in argv:
        watch_new = True
    elif "--no-watch-new" in argv or "--stop-watching" in argv:
        watch_new = False
    path = install(
        agent,
        target=target,
        remove="--uninstall" in argv,
        dry_run="--dry-run" in argv,
        state_dir=config_module.state_dir(),
        watch_new=watch_new,
    )
    if "--dry-run" not in argv:
        verb = "Removed from" if "--uninstall" in argv else "Installed into"
        sys.stderr.write("%s %s\n" % (verb, path))
        if verb == "Installed into":
            from . import hookcheck

            twice = hookcheck.double_install(config_module.state_dir(), agent)
            if twice:
                sys.stderr.write(
                    "WARNING: %s\n" % hookcheck.double_install_advice(agent, twice)
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
