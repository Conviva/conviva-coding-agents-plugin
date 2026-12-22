"""A daily health span per machine and agent (action item F1).

A machine that stops reporting looks exactly like a machine nobody uses. The
heartbeat tells them apart: it says the plugin is there, which version, whether
the agent's hooks are still in place, when the agent last produced an event,
and what is queued, held or lost on the way to the gateway.

It is sent by the flusher, once a day per agent and again (at most hourly) when
a session starts, and routed like that agent's spans. It is marked
``diagnostic`` so nothing that counts real work counts it.

There is no daemon: a heartbeat goes out when a flush runs, which is when some
agent on the machine fires a hook. An agent whose hooks are gone still gets
its heartbeat from another agent's flush, saying so; a machine where no agent
runs at all sends nothing, which is the "nobody uses it" case.
"""

import json
import os
import time

from . import (
    exporter, hookcheck, ids, journal, native_otel, quarantine, semconv, spool, stats,
)
from .host import environment_type

DAILY_SECONDS = 24 * 3600

#: A session start asks for a heartbeat, but a burst of sessions sends one.
SESSION_START_MIN_SECONDS = 3600

#: The per-hook "seen" stamp is rewritten at most this often.
SEEN_MIN_SECONDS = 60

SENT = "heartbeat.json"
PREFIX = "heartbeat."


def _dir(config):
    return hookcheck.directory(config.state_dir)


def machine_id(config):
    """A random id for this machine's install, made once and kept.

    Separates machines in a fleet view without publishing anything about
    them: it is not derived from the hostname, MAC or user. A new state
    directory is a new machine, which is what it is to the plugin too.
    """
    import uuid

    path = os.path.join(_dir(config), "machine-id")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = handle.read().strip()
        if value:
            return value
    except OSError:
        pass
    value = uuid.uuid4().hex[:16]
    try:
        os.makedirs(_dir(config), exist_ok=True)
        # O_EXCL: two flushers racing here must agree on one id.
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(handle, value.encode("ascii"))
        finally:
            os.close(handle)
    except FileExistsError:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip() or value
    except OSError:
        pass
    return value


def _seen_path(config, agent):
    return os.path.join(_dir(config), "seen-%s.json" % agent)


def _due_path(config, agent):
    return os.path.join(_dir(config), "due-%s" % agent)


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
        json.dump(data, handle)
    os.replace(temp, path)


# --- what the hooks leave behind ---------------------------------------------


def note_event(config, agent, agent_version=None, now=None):
    """Called after every handled hook: the agent is alive. Never raises."""
    now = now or time.time()
    path = _seen_path(config, agent)
    try:
        if now - os.path.getmtime(path) < SEEN_MIN_SECONDS:
            return
    except OSError:
        pass
    try:
        previous = _read(path)
        _write(
            path,
            {
                "last_event_unix": int(now),
                "agent_version": agent_version or previous.get("agent_version"),
            },
        )
    except (OSError, ValueError, TypeError):
        pass


def request(config, agent):
    """A session started: send a heartbeat with the next flush."""
    try:
        os.makedirs(_dir(config), exist_ok=True)
        with open(_due_path(config, agent), "w"):
            pass
    except OSError:
        pass


# --- the span ------------------------------------------------------------------


def _agents(config):
    registry = hookcheck.read_registry(config.state_dir)
    known = set(registry["agents"])
    known.update(hookcheck.last_results(config.state_dir))
    try:
        for name in os.listdir(_dir(config)):
            if name.startswith("seen-") and name.endswith(".json"):
                known.add(name[len("seen-"):-len(".json")])
            elif name.startswith("due-"):
                known.add(name[len("due-"):])
    except OSError:
        pass
    # An agent uninstalled from is gone, unless it has fired a hook since
    # (moved to the marketplace plugin, say): its old seen stamp must not keep
    # it reporting forever.
    for agent in registry["removed"]:
        removed_at = registry["removed_unix"].get(agent, 0)
        last_event = _read(_seen_path(config, agent)).get("last_event_unix") or 0
        if last_event <= removed_at:
            known.discard(agent)
    return sorted(agent for agent in known if agent in hookcheck.AGENT_HOMES)


def build(config, agent, trigger, now=None, env=None):
    """The heartbeat span for ``agent``, as a spool-ready dict."""
    from .resource import VERSION

    now = now or time.time()
    stamp = int(now * 1_000_000_000)
    seen = _read(_seen_path(config, agent))
    hooks = hookcheck.last_results(config.state_dir).get(agent) or {}
    held = quarantine.summary(config)
    spooled = spool.list_files(config)
    last_event = seen.get("last_event_unix")

    attributes = {
        semconv.DIAGNOSTIC: True,
        semconv.AGENT: agent,
        PREFIX + "trigger": trigger,
        PREFIX + "plugin_version": VERSION,
        PREFIX + "environment": environment_type(env),
        PREFIX + "install_method": (
            "installer" if agent in hookcheck.read_registry(config.state_dir)["agents"]
            else "agent_plugin"
        ),
        PREFIX + "hooks_status": hooks.get("status") or "unchecked",
        PREFIX + "native_otel": native_otel.status(agent, config).split(" ")[0],
        PREFIX + "spool_files": len(spooled),
        PREFIX + "spool_bytes": spool.total_bytes(config),
        PREFIX + "quarantine_spans": held["spans"],
        PREFIX + "quarantine_bytes": held["bytes"],
        PREFIX + "dropped.spool_full": held["spool_dropped_spans"],
        PREFIX + "dropped.quarantine_full": held["dropped_spans"],
        PREFIX + "dropped.partially_rejected": held["partially_rejected_spans"],
        PREFIX + "capture_content": bool(config.capture_content),
    }
    attributes.update(_hook_attributes(stats.read(config, agent)))
    kept = journal.summary(config)
    attributes[PREFIX + "journal_events"] = kept["events"]
    attributes[PREFIX + "dropped.journal_events"] = kept["dropped_events"]
    oldest = spool.oldest_unix(config)
    if oldest:
        attributes[PREFIX + "spool_oldest_hours"] = round(max(now - oldest, 0) / 3600, 2)
    attributes.update(_export_attributes(exporter.read_health(config), now))
    twice = hookcheck.double_install(config.state_dir, agent)
    if twice:
        attributes[PREFIX + "double_install"] = twice
    if seen.get("agent_version"):
        attributes[PREFIX + "agent_version"] = seen["agent_version"]
        attributes[semconv.AGENT_VERSION] = seen["agent_version"]
    if last_event:
        attributes[PREFIX + "last_event_unix"] = int(last_event)
        attributes[PREFIX + "hours_since_last_event"] = round((now - last_event) / 3600, 2)
    if hooks.get("missing_events"):
        attributes[PREFIX + "hooks_missing_events"] = ",".join(hooks["missing_events"])
    if hooks.get("repairs"):
        attributes[PREFIX + "hooks_repairs"] = int(hooks["repairs"])
    if held["oldest_unix"]:
        attributes[PREFIX + "quarantine_oldest_hours"] = round(
            (now - held["oldest_unix"]) / 3600, 2
        )
    for status, count in held["by_status"].items():
        attributes[PREFIX + "quarantine_spans.http_" + status] = count

    # One thread per machine and agent, one trace per day: a fleet view reads
    # the latest per machine, and the session list gains one entry per machine.
    machine = machine_id(config)
    attributes[PREFIX + "machine_id"] = machine
    session_key = "conviva-heartbeat-%s-%s" % (agent, machine)
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    for key in semconv.SESSION_ID_ATTRIBUTES:
        attributes[key] = session_key
    return {
        "name": semconv.SPAN_HEARTBEAT,
        "trace_id": ids.trace_id(session_key + "/" + day),
        "span_id": ids.session_span_id(session_key + "/" + str(stamp)),
        "parent_span_id": None,
        "kind": semconv.SpanKind.INTERNAL,
        "start_time_unix_nano": stamp,
        "end_time_unix_nano": stamp,
        "attributes": attributes,
    }


def _hook_attributes(counted):
    """How the hooks themselves are doing (action items 41 and 50)."""
    timing = counted.get("timing") or {}
    attributes = {
        PREFIX + "hooks_run": int(counted.get("hooks") or 0),
        PREFIX + "hook_timeouts": int(counted.get("timeouts") or 0),
        PREFIX + "hook_failures": int(counted.get("failures") or 0),
    }
    for name, share in (("hook_ms_p50", 0.5), ("hook_ms_p95", 0.95)):
        value = stats.percentile(timing, share)
        if value is not None:
            attributes[PREFIX + name] = value
    if timing.get("max") is not None:
        attributes[PREFIX + "hook_ms_max"] = timing["max"]
    unhandled = counted.get("unhandled") or {}
    if unhandled:
        # One string: the names are the agent's, not ours to make keys of.
        attributes[PREFIX + "unhandled_events"] = ",".join(
            "%s:%d" % item for item in sorted(unhandled.items())
        )
    return attributes


def _export_attributes(health, now):
    """Why sending failed, told once it works again (action item 45)."""
    attributes = {PREFIX + "export_failures": int(health.get("failures") or 0)}
    if health.get("last_error"):
        attributes[PREFIX + "last_export_error"] = health["last_error"]
        attributes[PREFIX + "hours_since_export_error"] = round(
            max(now - (health.get("last_error_unix") or now), 0) / 3600, 2
        )
    attributes[PREFIX + "proxy_configured"] = exporter.proxy_configured()
    return attributes


def maybe_send(config, logger=None, now=None, env=None):
    """Spool a heartbeat for each agent that is due one. Returns how many."""
    if not getattr(config, "heartbeat", True):
        return 0
    now = now or time.time()
    sent_path = os.path.join(_dir(config), SENT)
    sent = _read(sent_path)
    due = []
    for agent in _agents(config):
        last = float(sent.get(agent) or 0)
        requested = os.path.exists(_due_path(config, agent))
        if now - last >= DAILY_SECONDS:
            due.append((agent, "daily"))
        elif requested and now - last >= SESSION_START_MIN_SECONDS:
            due.append((agent, "session_start"))
    # All built before any is spooled, so none reports the others as backlog.
    built = []
    for agent, trigger in due:
        try:
            built.append((agent, build(config, agent, trigger, now=now, env=env)))
        except Exception as exc:
            if logger:
                logger.debug("heartbeat for %s failed: %r" % (agent, exc))
    count = 0
    for agent, span in built:
        try:
            spool.append(config, span["attributes"]["session.id"], [span])
        except Exception as exc:
            if logger:
                logger.debug("heartbeat for %s failed: %r" % (agent, exc))
            continue
        sent[agent] = int(now)
        stats.reset_timing(config, agent)
        count += 1
        try:
            os.unlink(_due_path(config, agent))
        except OSError:
            pass
    if count:
        try:
            _write(sent_path, sent)
        except OSError:
            pass
    return count
