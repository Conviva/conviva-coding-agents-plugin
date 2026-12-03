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

from . import adapters
from . import config as config_module
from . import log, versions
from .recorder import Recorder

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

    try:
        config = config_module.resolve(agent=adapter.name)
    except config_module.ConfigError as exc:
        # Not an error worth shouting about on every tool call: an unconfigured
        # machine is the normal state before someone sets a project id.
        logger.debug("telemetry not configured (%s); skipping %s" % (exc, event))
        return EXIT_OK

    logger = log.Logger.for_config(config)
    session_key = adapter.session_key(payload)
    recorder = Recorder(
        config=config,
        agent=adapter.name,
        session_key=session_key,
        logger=logger,
    )
    # Best effort: a version that cannot be found leaves the attribute absent.
    recorder.agent_version, recorder.agent_version_source = versions.resolve(
        adapter, payload, recorder
    )

    try:
        handled = adapter.handle(event, payload, recorder)
    except Exception as exc:
        logger.warn("%s/%s failed: %r" % (adapter.name, event, exc))
        # Whatever the adapter managed to produce before failing is still
        # worth keeping; a half-built trace beats no trace.
        try:
            recorder.flush()
        except Exception:
            pass
        return EXIT_OK

    if not handled:
        logger.debug("%s: no handler for %s" % (adapter.name, event))
        return EXIT_OK

    try:
        recorder.flush()
    except Exception as exc:
        logger.warn("could not spool spans for %s: %r" % (event, exc))
    # When this agent last did anything, for the heartbeat (F1).
    from . import heartbeat

    heartbeat.note_event(config, adapter.name, recorder.agent_version)
    return EXIT_OK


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


def _hooks_line(agent, config):
    """Whether the agent's config still has our hooks (E1)."""
    import os

    from . import hookcheck, install

    entry = hookcheck.read_registry(config.state_dir)["agents"].get(agent)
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
