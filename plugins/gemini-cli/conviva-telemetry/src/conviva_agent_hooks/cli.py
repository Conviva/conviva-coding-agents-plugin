"""``conviva-agent-hook <agent> [event]`` — the entry point every hook calls.

Reads the agent's JSON payload on stdin, routes it to an adapter, and exits.

**This process exits 0 no matter what.** Every one of the four agents treats a
non-zero hook exit as a signal — Claude Code and Gemini read exit code 2 as
"block this tool", Cursor's ``failClosed`` can abort the action outright. A
telemetry plugin that fails loudly would be a telemetry plugin that stops
people from working, so every error path here ends in a log line and a zero.

Stdout is equally reserved: the agents parse it as hook protocol JSON. Nothing
is ever written there.
"""

import json
import sys
import time

from . import adapters
from . import config as config_module
from . import host, journal, limits, log, stats, versions
from .recorder import Recorder, at_time
from .resource import VERSION

USAGE = "usage: conviva-agent-hook <%s> [event-name]" % "|".join(adapters.names())

EXIT_OK = 0


def _read_payload(stream):
    raw = stream.read()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _run(argv, stdin):
    logger = log.bootstrap
    started = time.monotonic()
    handled = False

    if not argv:
        logger.error(USAGE)
        return EXIT_OK

    # Two operator subcommands share this entry point. They are the only paths
    # allowed to return non-zero, because no agent is waiting on them.
    if argv[0] == "install":
        from .install import main as install_main

        return install_main(argv[1:])
    if argv[0] == "native-otel":
        from .native_otel import main as native_main

        return native_main(argv[1:])
    if argv[0] == "doctor":
        return _doctor(argv[1:])
    if argv[0] == "update":
        from .update import main as update_main

        return update_main(argv[1:])
    if argv[0] == "flush":
        # Drains whatever is spooled, in the foreground, reporting the count.
        # Without this the only way to push stranded spans is to trigger a
        # hook, which is not something a user can do on demand.
        from . import flush as flush_module

        sent = flush_module.run(final=True)
        sys.stderr.write("flushed %d span(s)\n" % sent)
        return 0

    adapter = adapters.get(argv[0])
    if adapter is None:
        logger.error('unknown agent "%s". %s' % (argv[0], USAGE))
        return EXIT_OK

    # Checked before anything else so that turning the plugin off is a single
    # environment variable and costs nothing but a process spawn.
    if config_module.is_disabled():
        return EXIT_OK

    payload = _read_payload(stdin)
    event = argv[1] if len(argv) > 1 else adapter.event_name(payload)
    if not event:
        logger.debug("no event name in argv or payload; nothing to do")
        return EXIT_OK
    payload = adapter.without_private_fields(event, payload)

    try:
        config = config_module.resolve(agent=adapter.name)
    except config_module.ConfigError as exc:
        # Not an error worth shouting about on every tool call: an unconfigured
        # machine is the normal state before someone sets a project id.
        logger.debug("telemetry not configured (%s); skipping %s" % (exc, event))
        return EXIT_OK

    logger = log.Logger.for_config(config)
    kept = journal.begin(config, adapter.name, event, payload)
    recorder = _recorder(config, adapter, payload, logger)
    recorder.event_id = kept[1]["id"] if kept else None
    outcome = unhandled = None
    try:
        with limits.time_limit(limits.seconds_for(adapter.name, event)):
            handled = _handle(adapter, event, payload, recorder)
        if not handled:
            logger.debug("%s: no handler for %s" % (adapter.name, event))
            unhandled = event
    except limits.HookTimeout:
        logger.warn("%s/%s ran out of time" % (adapter.name, event))
        outcome = "timeouts"
    except Exception as exc:
        logger.warn("%s/%s failed: %r" % (adapter.name, event, exc))
        outcome = "failures"

    dealt_with = outcome is None or _has_result(event, payload, recorder)
    if not dealt_with:
        journal.failed(kept, VERSION, "timeout" if outcome == "timeouts" else "error")
    left = limits.cleanup_seconds_for(adapter.name, event, time.monotonic() - started)
    if not _save(recorder, kept if dealt_with else None, not dealt_with, left, event, logger):
        outcome = outcome or "failures"
        if dealt_with:
            journal.failed(kept, VERSION, "spool")
    if outcome == "timeouts" and kept:
        recorder.wake_flusher()

    try:
        with limits.time_limit(limits.LAST_TRY_SECONDS):
            stats.note_hook(
                config, adapter.name, (time.monotonic() - started) * 1000, outcome, unhandled
            )
            if handled:
                # When this agent last did anything, for the heartbeat (F1).
                from . import heartbeat

                heartbeat.note_event(config, adapter.name, recorder.agent_version)
    except limits.HookTimeout:
        pass
    return EXIT_OK


def _save(recorder, kept, failed, seconds, event, logger):
    """Spool what the hook produced. Returns whether it is safely on disk.

    Whatever an adapter produced before failing is still worth keeping; a
    half-built trace beats no trace. ``kept`` is the journal entry this
    settles. It goes only once the spans are on disk, so that a failure here
    does not lose the event, but before they are sent, so that a hook killed
    while sending does not have it played back as well.
    """
    on_disk = []

    def spooled():
        on_disk.append(True)
        journal.done(kept)

    try:
        with limits.time_limit(seconds):
            if failed:
                try:
                    recorder.count_failure()
                except Exception:
                    pass
            recorder.flush(on_spooled=spooled)
    except limits.HookTimeout:
        # Waiting for the session's state, most likely; the spool does not.
        try:
            with limits.time_limit(limits.LAST_TRY_SECONDS):
                recorder.flush(on_spooled=spooled, counted=False)
        except (Exception, limits.HookTimeout) as exc:
            if not on_disk:
                logger.warn("could not spool spans for %s in time: %r" % (event, exc))
                return False
    except Exception as exc:
        if not on_disk:
            logger.warn("could not spool spans for %s: %r" % (event, exc))
            return False
    if not on_disk:
        journal.done(kept)  # there was nothing to spool
    return True


def _recorder(config, adapter, payload, logger, spawn_flusher=True):
    return Recorder(
        config=config, agent=adapter.name, session_key=adapter.session_key(payload),
        logger=logger, spawn_flusher=spawn_flusher,
    )


def _handle(adapter, event, payload, recorder):
    recorder.host, recorder.host_source = host.detect(adapter, payload, recorder)
    # Best effort: a version that cannot be found leaves the attribute absent.
    if recorder.host and recorder.host != adapter.name:
        # These hooks run inside another application. The version this adapter
        # would look up is of a program that had no part in it (item 36).
        version = payload.get("cursor_version") if recorder.host == host.CURSOR else None
        recorder.agent_version = str(version) if version else None
        recorder.agent_version_source = "payload" if version else None
    else:
        recorder.agent_version, recorder.agent_version_source = versions.resolve(
            adapter, payload, recorder
        )
    if adapter.has_handler(event):
        recorder.count_event()
    return adapter.handle(event, payload, recorder)


def _has_result(event, payload, recorder):
    """Whether a hook that failed had already produced what its event is for.

    If so, playing the event back would send that a second time. Only the span
    this very event ends counts: a prompt also closes the turn interrupted
    before it, and a tool's hook the calls that were waiting for their result.
    """
    from . import semconv
    from .adapters.base import _snake

    name = _snake(event)
    if name in ("stop", "stop_failure", "interrupt", "after_agent"):
        return recorder.has_pending(semconv.SPAN_TURN)
    if name == "session_end":
        return recorder.has_pending(semconv.SPAN_SESSION)
    if name == "post_model_request":
        return recorder.has_pending(semconv.SPAN_LLM_REQUEST)
    if name == "subagent_stop":
        return recorder.has_pending(semconv.SPAN_SUBAGENT)
    return name.startswith(("post_", "after_", "permission_denied")) and recorder.has_pending(
        semconv.SPAN_TOOL, payload.get("tool_use_id")
    )


def replay_event(entry, logger, file_values=None):
    """Play one journaled event back (called by the flusher).

    Raises if it still cannot be dealt with, which keeps it in the journal.
    """
    adapter = adapters.get(entry.get("agent"))
    if adapter is None or not adapter.has_handler(entry.get("event")):
        return
    payload = entry["payload"]
    config = config_module.resolve(agent=adapter.name, file_values=file_values)
    recorder = _recorder(config, adapter, payload, logger, spawn_flusher=False)
    recorder.event_id = entry.get("id")
    recorder.late = (recorder.last_activity() or 0) > entry["at"]
    with at_time(entry["at"]):
        try:
            _handle(adapter, entry["event"], payload, recorder)
        finally:
            recorder.flush()


#: ``doctor`` only sends a test span when asked to with this flag.
DOCTOR_SEND_FLAG = "--send"


def _doctor(argv=()):
    """``conviva-agent-hook doctor [agent...] [--send]`` — check the setup.

    Resolves config and prints where spans would go, per agent. With
    ``--send`` it also exports one real span per agent and reports whether the
    collector accepted it — the end-to-end proof for a user staring at an empty
    dashboard.

    Sending is opt-in. A test span is real data in the customer's project: every
    run used to leave a ``conviva-doctor-<agent>`` thread in the UI, under the
    developer's own user id, and installs and agents running ``doctor`` while
    debugging piled those up. A health check should not write to the thing it
    is checking unless told to.

    Every agent is checked by default, because each one can be routed to its
    own project and a working Claude Code install says nothing about Cursor.
    """
    from . import exporter, native_otel, spool

    send = DOCTOR_SEND_FLAG in argv
    wanted = [name for name in argv if not name.startswith("-")] or list(adapters.names())
    unknown = [name for name in wanted if adapters.get(name) is None]
    if unknown:
        sys.stderr.write('unknown agent "%s". %s\n' % (unknown[0], USAGE))
        return 1

    try:
        base = config_module.resolve(agent=wanted[0])
    except config_module.ConfigError as exc:
        sys.stderr.write("not configured: %s\n" % exc)
        return 1

    sys.stderr.write("endpoint          %s\n" % base.traces_url)
    sys.stderr.write("protocol          %s\n" % base.protocol)
    sys.stderr.write("state dir         %s\n" % base.state_dir)
    sys.stderr.write("capture content   %s\n" % base.capture_content)
    # Named explicitly because the failure it causes — every export dying on a
    # certificate error while curl to the same host works — reads as a gateway
    # outage and is in fact a missing file on this machine.
    if base.ca_bundle:
        sys.stderr.write("tls trust         %s (CONVIVA_CA_BUNDLE)\n" % base.ca_bundle)
    elif exporter.trust_store_missing():
        sys.stderr.write(
            "tls trust         MISSING — this Python trusts no CA; using %s\n"
            % (exporter.ca_bundle() or "nothing, exports will fail",)
        )
    sys.stderr.write("spooled spans     %d bytes\n" % spool.total_bytes(base))
    sys.stderr.write("quarantined       %s\n" % _quarantine_line(base))
    sys.stderr.write("last export       %s\n" % _export_line(base))
    sys.stderr.write("unprocessed       %s\n" % _journal_line(base))
    if config_module.is_disabled():
        sys.stderr.write("\nhooks are DISABLED via %s\n" % config_module.DISABLED_ENV)
        return 0

    if not send:
        for name in wanted:
            try:
                config = config_module.resolve(agent=name)
            except config_module.ConfigError as exc:
                sys.stderr.write("\n%-12s not configured: %s\n" % (name, exc))
                return 1
            sys.stderr.write("\n%-12s project %s\n" % (name, config.project_id))
            sys.stderr.write(
                "%-12s native otel %s\n" % ("", native_otel.status(name, config))
            )
            sys.stderr.write("%-12s hooks       %s\n" % ("", _hooks_line(name, base)))
        sys.stderr.write(
            "\nconfig OK — no test span sent. Run with %s to prove export end to end\n"
            "(it adds a conviva-doctor-<agent> entry to your project).\n" % DOCTOR_SEND_FLAG
        )
        return 0

    failures = 0
    for name in wanted:
        failures += _doctor_one(name)
    if failures:
        sys.stderr.write("\n%d of %d agent(s) FAILED\n" % (failures, len(wanted)))
        return 1
    sys.stderr.write("\nexport OK — %d test span(s) accepted\n" % len(wanted))
    return 0


def _ago(unix):
    return "%.1fh ago" % (max(time.time() - unix, 0) / 3600)


def _export_line(config):
    """How sending has gone, and what to do about it (item 45)."""
    from . import exporter

    health = exporter.read_health(config)
    parts = []
    if health.get("last_success_unix"):
        parts.append("worked %s" % _ago(health["last_success_unix"]))
    if health.get("last_error"):
        parts.append("%s %s%s" % (
            "FAILING" if health.get("failing") else "failed",
            _ago(health["last_error_unix"]),
            " (%s%s)" % (health["last_error"], _EXPORT_ADVICE.get(health["last_error"], "")),
        ))
    if exporter.proxy_configured():
        parts.append("through a proxy")
    return "; ".join(parts) or "none yet"


_EXPORT_ADVICE = {
    "tls_untrusted": ": set CONVIVA_CA_BUNDLE to your root certificate",
    "proxy": ": check HTTPS_PROXY, or allow the gateway through it",
    "dns": ": the gateway's name does not resolve here",
}


def _journal_line(config):
    kept = journal.summary(config)
    line = "%d event(s) waiting to be played back" % kept["events"]
    if kept["dropped_events"]:
        line += "; %d LOST" % kept["dropped_events"]
    return line


def _hooks_line(agent, config):
    """Whether the agent's config still has our hooks (E1)."""
    import os

    from . import hookcheck, install

    entry = hookcheck.read_registry(config.state_dir)["agents"].get(agent)
    twice = hookcheck.double_install(config.state_dir, agent)
    if twice:
        return "INSTALLED TWICE: %s" % hookcheck.double_install_advice(agent, twice)
    if not entry:
        return "not installed by install.sh (plugin installs are checked by the agent)"
    if not os.path.isdir(install.plugin_dir(agent)):
        return "cannot check from this engine (it does not ship the %s plugin)" % agent
    try:
        status, missing = hookcheck.inspect(agent, entry["target"])
    except Exception as exc:
        return "cannot check: %r" % (exc,)
    line = "%s in %s" % (status, entry["target"])
    if missing:
        line += " (missing: %s)" % ", ".join(missing)
    if status != hookcheck.OK:
        line += "; the next flush %s" % (
            "puts them back" if config.repair_hooks else "only reports them (repair is off)"
        )
    return line


def _quarantine_line(config):
    """Spans the gateway refused and that are waiting to be retried."""
    from . import quarantine

    held = quarantine.summary(config)
    parts = []
    if held["spans"]:
        import time

        age_hours = (time.time() - (held["oldest_unix"] or time.time())) / 3600
        statuses = ", ".join(
            "HTTP %s: %d" % (status, spans) for status, spans in sorted(held["by_status"].items())
        )
        parts.append(
            "%d span(s) refused by the gateway, oldest %.1fh ago (%s); retried "
            "automatically, at once if the project or endpoint changes"
            % (held["spans"], age_hours, statuses)
        )
    if held["dropped_spans"]:
        parts.append("%d span(s) LOST because the quarantine was full" % held["dropped_spans"])
    if held.get("spool_dropped_spans"):
        parts.append("%d span(s) LOST because the spool was full" % held["spool_dropped_spans"])
    if held["partially_rejected_spans"]:
        parts.append(
            "%d span(s) accepted then discarded by the gateway (partial success)"
            % held["partially_rejected_spans"]
        )
    return "; ".join(parts) if parts else "none"


def _doctor_one(agent):
    """Send one real span for ``agent``. Returns 1 on failure, 0 on success."""
    from . import ids, resource, semconv
    from .exporter import ExportError, export

    try:
        config = config_module.resolve(agent=agent)
    except config_module.ConfigError as exc:
        sys.stderr.write("\n%-12s not configured: %s\n" % (agent, exc))
        return 1

    sys.stderr.write("\n%-12s project %s\n" % (agent, config.project_id))

    session_key = "conviva-doctor-" + agent
    stamp = __import__("time").time_ns()
    span = {
        "name": semconv.SPAN_DOCTOR,
        "trace_id": ids.trace_id(session_key + str(stamp)),
        "span_id": ids.session_span_id(session_key + str(stamp)),
        "parent_span_id": None,
        "kind": semconv.SpanKind.INTERNAL,
        "start_time_unix_nano": stamp,
        "end_time_unix_nano": stamp + 1_000_000,
        "attributes": {
            # Deliberately *not* classified as CHAIN. A diagnostic span that
            # declares the same span type as a turn is counted as a turn, and
            # every doctor run then shows up in the customer's dashboard as
            # agent activity that never happened.
            semconv.DIAGNOSTIC: True,
            semconv.AGENT: agent,
            semconv.PROJECT_ID_ATTRIBUTE: config.project_id,
        },
    }
    # Routing attributes, exactly as a real span carries them.
    for key in semconv.SESSION_ID_ATTRIBUTES:
        span["attributes"][key] = session_key

    try:
        accepted = export(
            config,
            resource.build(config, agent=agent),
            [span],
            version=resource.VERSION,
            logger=log.Logger.for_config(config),
        )
    except ExportError as exc:
        sys.stderr.write("%-12s export FAILED: %s\n" % ("", exc))
        return 1
    if not accepted:
        # A 2xx that rejected the span. Reporting this as success is how people
        # end up debugging the dashboard instead of the payload.
        sys.stderr.write(
            "%-12s export REJECTED — 2xx but the collector kept no spans.\n"
            "             Check that the project id exists (an unknown one is\n"
            "             refused, not created) and that this customer is entitled.\n"
            % ("",)
        )
        return 1
    sys.stderr.write("%-12s export OK\n" % ("",))
    return 0


def main(argv=None, stdin=None):
    try:
        return _run(
            sys.argv[1:] if argv is None else argv,
            sys.stdin if stdin is None else stdin,
        )
    except Exception as exc:
        # The outermost net. Nothing below here is allowed to reach the agent.
        try:
            log.bootstrap.error("hook crashed: %r" % (exc,))
        except Exception:
            pass
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
