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


#: Cursor's file-read hook fires on every read, so it is only installed when
#: file events are captured (``captureFileEvents``). Without this, turning
#: them on meant adding the hook by hand, and every install or repair took it
#: out again.
FILE_READ_HOOKS = {"cursor": "beforeReadFile"}


def _file_events_on(env=None):
    from . import config as config_module

    env = os.environ if env is None else env
    try:
        file_values = config_module.load_config_file()
    except config_module.ConfigError:
        file_values = {}
    value = config_module._first(
        env.get(config_module.CAPTURE_FILE_EVENTS_ENV), file_values.get("captureFileEvents")
    )
    return config_module._as_bool(value, False)


def load_manifest(agent, file_events=None):
    filename, _ = TARGETS[agent]
    directory = plugin_dir(agent)
    path = os.path.join(directory, filename)
    with open(path, "r", encoding="utf-8") as handle:
        raw = handle.read()
    resolved = raw.replace(PLACEHOLDER, directory)
    resolved = resolved.replace(PLUGIN_ROOT_PLACEHOLDER, directory)
    manifest = json.loads(resolved)
    event = FILE_READ_HOOKS.get(agent)
    if event and (file_events if file_events is not None else _file_events_on()):
        manifest.setdefault("hooks", {})[event] = [
            {
                "command": "%s/scripts/%s %s %s" % (directory, MARKER, agent, event),
                "timeout": 5,
            }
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


def merge(existing, manifest, remove_only=False):
    """Fold ``manifest["hooks"]`` into ``existing``, replacing our own entries."""
    merged = dict(existing)
    hooks = dict(merged.get("hooks") or {})
    incoming = manifest.get("hooks") or {}

    for event in set(list(hooks) + list(incoming)):
        kept = [e for e in (hooks.get(event) or []) if not _is_ours(e)]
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
    manifest = load_manifest(agent)
    existing = _read_existing(path)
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
