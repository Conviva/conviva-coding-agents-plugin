"""Hooks that go missing from an agent's config (action item E1).

The installer merges hooks into files the agents and their users also write:
``~/.claude/settings.json``, ``~/.cursor/hooks.json`` and so on. A dotfile sync,
a reset, or the agent rewriting its own settings can take them out again, and
nothing would say so: the machine simply goes quiet. An agent installed after
the plugin was never given hooks at all.

So every flush checks each agent the installer wrote into. Missing or broken
hooks are put back when ``repairHooks`` allows (the default), otherwise only
reported, in ``doctor`` and in the heartbeat (F1).

Only installer installs are tracked. Hooks that come with a marketplace plugin
or extension are re-applied by the agent itself (E7), and an agent the user
uninstalled from is never touched again.
"""

import json
import glob
import os
import re
import time

from . import install, locks

#: Kept in ``<state dir>/health``.
DIRECTORY = "health"
REGISTRY = "registry.json"
RESULTS = "hooks.json"

#: The directory an agent creates on first run, as ``install.sh`` detects it.
AGENT_HOMES = {
    "claude-code": os.path.join("~", ".claude"),
    "codex": os.path.join("~", ".codex"),
    "cursor": os.path.join("~", ".cursor"),
    "gemini-cli": os.path.join("~", ".gemini"),
}

OK = "ok"
REPAIRED = "repaired"
ADOPTED = "adopted"
MISSING = "missing"
BROKEN = "broken"
UNREADABLE = "unreadable"
#: In place, but the agent is told not to run them. Someone's choice: reported,
#: never undone.
DISABLED = "disabled"
#: The hooks come from the agent's own plugin or extension instead (E7).
PLUGIN_MANAGED = "plugin_managed"

#: Name of the plugin / extension the hosted marketplace ships.
PLUGIN_NAME = "conviva-telemetry"


def directory(state_dir):
    return os.path.join(state_dir, DIRECTORY)


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp-%d" % os.getpid()
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(temp, path)


# --- the registry: which agents the installer wrote hooks into ----------------


def read_registry(state_dir):
    registry = _read(os.path.join(directory(state_dir), REGISTRY))
    registry.setdefault("agents", {})
    registry.setdefault("removed", [])
    registry.setdefault("removed_unix", {})
    return registry


def registry_lock(state_dir):
    """Hold while changing an agent's hooks, from deciding to to recording it.

    A repair that had read the registry before an uninstall would otherwise put
    the hooks back right after they were taken out (action item 46).
    """
    return locks.held_once(os.path.join(directory(state_dir), REGISTRY + ".lock"))


def record_install(state_dir, agent, target, removed=False, watch_new=None):
    """Called by ``install`` after it writes (or removes) an agent's hooks."""
    try:
        registry = read_registry(state_dir)
        if removed:
            registry["agents"].pop(agent, None)
            if agent not in registry["removed"]:
                registry["removed"].append(agent)
            registry["removed_unix"][agent] = int(time.time())
        else:
            registry["agents"][agent] = {
                "target": os.path.abspath(target),
                "installed_unix": int(time.time()),
            }
            if agent in registry["removed"]:
                registry["removed"].remove(agent)
            registry["removed_unix"].pop(agent, None)
        if watch_new is not None:
            registry["watch_new"] = bool(watch_new)
        _write(os.path.join(directory(state_dir), REGISTRY), registry)
    except (OSError, ValueError, TypeError):
        pass


# --- the check -----------------------------------------------------------------


def _our_commands(entries):
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        for command in [entry.get("command")] + [
            inner.get("command") for inner in entry.get("hooks") or [] if isinstance(inner, dict)
        ]:
            if isinstance(command, str) and install.MARKER in command:
                yield command


def _script_of(command):
    """The hook script a command runs, or ``None`` if it cannot be told."""
    for token in command.split():
        token = token.strip("\"'")
        if install.MARKER in os.path.basename(token):
            return os.path.expanduser(token)
    return None


def inspect(agent, target):
    """``(status, missing_events)`` for one agent's config file."""
    if not os.path.exists(target):
        return MISSING, sorted((install.supported_manifest(agent).get("hooks") or {}))
    try:
        with open(target, "r", encoding="utf-8") as handle:
            existing = json.load(handle)
    except (OSError, ValueError):
        return UNREADABLE, []
    if not isinstance(existing, dict):
        return UNREADABLE, []
    hooks = existing.get("hooks") if isinstance(existing.get("hooks"), dict) else {}
    wanted = install.supported_manifest(agent).get("hooks") or {}
    missing = []
    broken = False
    for event in wanted:
        commands = list(_our_commands(hooks.get(event)))
        if not commands:
            missing.append(event)
            continue
        for command in commands:
            script = _script_of(command)
            if script and not os.path.exists(script):
                broken = True
    if missing:
        return MISSING, sorted(missing)
    if broken:
        return BROKEN, []
    if _switched_off(agent, existing, hooks):
        return DISABLED, []
    return OK, []


def _switched_off(agent, settings, hooks):
    """Does the agent's own config stop it running the hooks it lists?"""
    if agent == "claude-code":
        return settings.get("disableAllHooks") is True
    if agent != "gemini-cli":
        return False
    switches = settings.get("hooksConfig")
    if not isinstance(switches, dict):
        return False
    if switches.get("enabled") is False:
        return True
    # ``/hooks disable`` lists hooks here by name, or command without one.
    disabled = switches.get("disabled")
    if not isinstance(disabled, list):
        return False
    return any(
        (hook.get("name") or hook.get("command")) in disabled
        for entries in hooks.values() if isinstance(entries, list)
        for entry in entries if isinstance(entry, dict)
        for hook in entry.get("hooks") or () if isinstance(hook, dict)
        and install.MARKER in str(hook.get("command"))
    )


def plugin_managed(agent, target):
    """Is this agent getting our hooks from its plugin system instead?

    Then hooks missing from the config file were taken out on purpose, when
    moving to the plugin, and putting them back would record everything twice.
    """
    if agent == "claude-code":
        try:
            with open(target, "r", encoding="utf-8") as handle:
                enabled = json.load(handle).get("enabledPlugins") or {}
        except (OSError, ValueError, AttributeError):
            return False
        return any(
            str(key).split("@")[0] == PLUGIN_NAME and value
            for key, value in (enabled.items() if isinstance(enabled, dict) else ())
        )
    if agent == "gemini-cli":
        return os.path.isdir(os.path.expanduser(os.path.join("~", ".gemini", "extensions", PLUGIN_NAME)))
    if agent == "codex":
        try:
            path = os.path.join(os.path.dirname(target), "config.toml")
            with open(path, "r", encoding="utf-8") as handle:
                return _codex_plugin_enabled(handle.read())
        except OSError:
            return False
    if agent == "cursor":
        plugins = os.path.join(os.path.dirname(target), "plugins")
        return any(
            glob.glob(os.path.join(glob.escape(plugins), *pattern, PLUGIN_NAME))
            for pattern in (("local",), ("cache", "*"))
        )
    return False


def _codex_plugin_enabled(text):
    """Whether ``[plugins."conviva-telemetry@…"]`` is there and not disabled.

    Read by hand: ``tomllib`` needs Python 3.11 and this runs on 3.9.
    """
    ours = False
    enabled = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            ours = re.match(r'^\[plugins\."?%s(@|"|\])' % re.escape(PLUGIN_NAME), line) is not None
            enabled = enabled or ours
        elif ours and re.match(r"^enabled\s*=\s*false\b", line):
            return False
    return enabled


# --- installed twice (action item 6) --------------------------------------------


def double_install(state_dir, agent):
    """``plugin`` or ``two_copies`` if every event is recorded twice, else ``None``."""
    entry = read_registry(state_dir)["agents"].get(agent) or {}
    target = entry.get("target") or os.path.expanduser(install.TARGETS[agent][1])
    hooks = _read(target).get("hooks")
    if not isinstance(hooks, dict):
        return None
    ours = [
        {_script_of(command) for command in _our_commands(entries)}
        for entries in hooks.values() if isinstance(entries, list)
    ]
    if not any(ours):
        return None
    if plugin_managed(agent, target):
        return "plugin"
    return "two_copies" if any(len(scripts) > 1 for scripts in ours) else None


def double_install_advice(agent, kind):
    if kind == "plugin":
        return (
            "the %s plugin and the shell installer are both active, so everything is "
            "recorded twice. Keep one: disable the plugin in %s, or run "
            "'conviva-agent-hook install %s --uninstall'" % (PLUGIN_NAME, agent, agent)
        )
    return "its config runs the hooks of two copies of this plugin; reinstall to keep one"


def check(state_dir, repair=True, logger=None, now=None):
    """Check, and where allowed repair, every agent the installer wrote into.

    Returns ``{agent: result}`` as also written to ``health/hooks.json``.
    """
    now = int(now or time.time())
    registry = read_registry(state_dir)
    previous = _read(os.path.join(directory(state_dir), RESULTS))
    results = {}

    candidates = dict(registry["agents"])
    if registry.get("watch_new"):
        # Installed after the plugin: give it hooks the way install.sh would
        # have, had it been there at the time.
        for agent, home in AGENT_HOMES.items():
            if (
                agent not in candidates
                and agent not in registry["removed"]
                and os.path.isdir(os.path.expanduser(home))
                and os.path.isdir(install.plugin_dir(agent))
            ):
                candidates[agent] = {"target": os.path.expanduser(install.TARGETS[agent][1]),
                                     "new": True}

    for agent, entry in sorted(candidates.items()):
        if agent not in install.TARGETS or not os.path.isdir(install.plugin_dir(agent)):
            continue
        target = entry.get("target") or os.path.expanduser(install.TARGETS[agent][1])
        try:
            status, missing = inspect(agent, target)
        except Exception as exc:  # a manifest this engine cannot read
            if logger:
                logger.debug("hook check for %s failed: %r" % (agent, exc))
            continue
        if status in (MISSING, BROKEN) and plugin_managed(agent, target):
            status, missing = PLUGIN_MANAGED, []
        result = dict(previous.get(agent) or {})
        result.update({"status": status, "checked_unix": now, "target": target})
        result.pop("missing_events", None)
        if missing:
            result["missing_events"] = missing
        if status in (MISSING, BROKEN) and repair:
            try:
                with registry_lock(state_dir):
                    # An uninstall may have finished since the registry was read.
                    if agent in read_registry(state_dir)["removed"]:
                        continue
                    install.install(agent, target=target, state_dir=state_dir)
                result["status"] = ADOPTED if entry.get("new") else REPAIRED
                result["repaired_unix"] = now
                result["repairs"] = int(result.get("repairs") or 0) + 1
                if logger:
                    logger.warn(
                        "%s hooks were %s in %s; put back"
                        % (agent, status, target)
                    )
            except (Exception, SystemExit) as exc:
                if logger:
                    logger.warn("could not repair %s hooks in %s: %r" % (agent, target, exc))
        elif status in (MISSING, BROKEN) and logger:
            logger.warn(
                "%s hooks are %s in %s (repair is off)" % (agent, status, target)
            )
        if entry.get("new") and result["status"] not in (ADOPTED, PLUGIN_MANAGED):
            # A new agent we were not allowed to touch is worth reporting but
            # is not "missing" anything yet.
            result["status"] = "not_installed"
        results[agent] = result

    try:
        _write(os.path.join(directory(state_dir), RESULTS), results)
    except OSError:
        pass
    return results


def last_results(state_dir):
    return _read(os.path.join(directory(state_dir), RESULTS))
