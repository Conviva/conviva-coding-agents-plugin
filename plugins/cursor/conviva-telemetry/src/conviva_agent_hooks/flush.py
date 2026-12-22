"""The detached process that actually talks to the collector.

Hooks write spans to the spool and return. This drains the spool. It is started
with ``start_new_session=True`` and its output goes to ``/dev/null``, so it
outlives the hook that spawned it and cannot pollute the agent's terminal.

It is safe to have several of these running at once. Work is claimed by
renaming a spool file aside (:func:`spool.claim`), so two flushers never send
the same batch, and a flusher killed mid-send leaves its claimed file on disk
for the next one to pick up.
"""

import os
import sys
import time

from . import config as config_module
from . import (
    exporter, heartbeat, hookcheck, journal, log, quarantine, recovery, resource, semconv, spool,
    update,
)

#: What :data:`semconv.AGENT` was called before 0.3.0. A spool file written by
#: an older install can still be sitting on disk when the new one runs, and a
#: batch whose agent cannot be identified cannot be routed by a per-agent
#: override. Read on the way out only; never written.
_LEGACY_AGENT_ATTRIBUTE = "codingagent.agent"

#: Only one flusher needs to be doing work at a time. The rest exit instead of
#: queueing, because they will be replaced by the next hook within seconds.
LOCK_NAME = "flush.lock"

#: Abandoned claims older than this are reclaimed — the flusher that owned them
#: died before finishing.
RECLAIM_AFTER_SECONDS = 300.0

#: Stop after this long regardless. A flusher is a background process on a
#: developer's laptop; it should never be the thing that is still running.
MAX_RUNTIME_SECONDS = 120.0

#: Files in a row that could not reach the gateway before a run gives up.
MAX_UNREACHABLE = 3

#: The limits of a flush done inside a hook, which the agent is waiting for.
INLINE_RUNTIME_SECONDS = 3.0
INLINE_TIMEOUT_SECONDS = 2.0

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None


#: How long a final flusher waits for the lock. It is the last process that
#: will ever run for this session, so exiting immediately means whatever it
#: spooled is stranded until an unrelated session happens to flush.
FINAL_LOCK_WAIT_SECONDS = 10.0


def _acquire_lock(config, wait=0.0):
    """Exclusive lock. Returns the handle, or ``None`` if someone else has it."""
    if fcntl is None:
        return True
    path = os.path.join(config.state_dir, LOCK_NAME)
    try:
        os.makedirs(config.state_dir, exist_ok=True)
        handle = open(path, "a+")
    except OSError:
        return True  # cannot lock; proceed and accept a possible duplicate run
    deadline = time.time() + wait
    while True:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if time.time() >= deadline:
                handle.close()
                return None
            time.sleep(0.1)


def _release_lock(handle):
    if handle in (None, True) or fcntl is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _drain_file(config, path, logger, file_values=None, limits=None, stats=None):
    """Export one claimed spool file.

    Returns ``(spans_sent, done)``. ``done`` is false only when the file was
    put back for a later attempt, which is what stops the caller retrying it
    in a loop against a collector that is not answering.
    """
    spans = spool.read_spans(path)
    if not spans:
        spool.discard(path)
        return 0, True

    agent = _agent_of(spans)
    config = _routed(config, agent, file_values)
    stats = {} if stats is None else stats
    try:
        sent = _export(config, _name_of(spans) or agent, spans, logger, stats, **(limits or {}))
        exporter.note_result(config)
    except exporter.ExportError as exc:
        exporter.note_result(config, exc)
        stats["unreachable"] = exc.status is None
        # Whatever went out before the failure stays out; only the rest is
        # kept, or the next attempt would deliver those spans twice.
        remaining = spans[exc.offset:]
        if exc.retryable:
            logger.warn("export failed, will retry: %s" % (exc,))
            if exc.offset:
                spool.write_spans(path, remaining)
            spool.restore(path)
            return 0, False
        # 400/401/403 will fail identically however often the same bytes are
        # sent, so they leave the spool — but for the quarantine, not the bin.
        quarantine.put(config, _stem(path), remaining, exc, agent=agent)
        logger.error(
            "collector refused %d span(s); quarantined for retry: %s" % (len(remaining), exc)
        )
        spool.discard(path)
        return 0, True
    finally:
        quarantine.count(config, "partially_rejected_spans", stats.pop("rejected", 0))
        _quarantine_oversized(config, path, agent, stats, logger)

    spool.discard(path)
    logger.debug("exported %d span(s)" % sent)
    return sent, True


def _stem(path):
    return os.path.basename(spool.original_path(path))[: -len(spool.SPOOL_SUFFIX)]


def _quarantine_oversized(config, path, agent, stats, logger):
    """Spans too large to send even alone; kept, since a limit can be raised."""
    for span, error in stats.pop("oversized", ()):
        quarantine.put(config, _stem(path) + "-oversized", [span], error, agent=agent)
        logger.error("a span is too large for the gateway even alone; quarantined: %s" % error)


def _agent_of(spans):
    # Whose hooks these are, which decides the project they go to. Spool files
    # are named per agent and session, so it is uniform within a file (bar one
    # left over from before 1.5.1).
    for span in spans:
        attributes = span.get("attributes") or {}
        agent = (
            attributes.get(semconv.HOOK_ADAPTER)
            or attributes.get(semconv.AGENT)
            or attributes.get(_LEGACY_AGENT_ATTRIBUTE)
        )
        if agent:
            return agent
    return None


def _name_of(spans):
    """The ``agent.name`` the spans carry, for the resource to agree with."""
    names = {(span.get("attributes") or {}).get(semconv.AGENT) for span in spans}
    return names.pop() if len(names) == 1 else None


def _routed(config, agent, file_values):
    # Every agent shares one project by default, but any of them can be routed
    # elsewhere with CONVIVA_PROJECT_ID_<AGENT>, and this flusher drains
    # whatever is on disk regardless of which hook spawned it, so the routing
    # header is decided per file rather than once at startup.
    project_id = config_module.resolve_project_id(agent, file_values=file_values)
    return config.with_project_id(project_id)


def _export(config, agent, spans, logger, stats, **limits):
    attributes = resource.build(config, agent=agent)
    return exporter.export(
        config, attributes, spans, version=resource.VERSION, logger=logger, stats=stats, **limits
    )


def _retry_quarantine(config, logger, file_values, deadline):
    """Try quarantined batches whose config changed or whose backoff ran out."""
    sent = 0

    def config_for(agent):
        return _routed(config, agent, file_values)

    for path in quarantine.batches(config):
        if time.time() > deadline:
            break
        why = quarantine.due(config_for, path)
        if not why:
            continue
        spans = spool.read_spans(path)
        if not spans:
            quarantine.remove(path)
            continue
        agent = quarantine.agent_of(path) or _agent_of(spans)
        routed = config_for(agent)
        stats = {}
        try:
            sent += _export(routed, _name_of(spans) or agent, spans, logger, stats)
        except exporter.ExportError as exc:
            remaining = spans[exc.offset:]
            if exc.retryable:
                # The gateway is unreachable, which says nothing about whether
                # it would accept these. Keep the batch as it is.
                if exc.offset:
                    spool.write_spans(path, remaining)
                break
            quarantine.refused_again(routed, path, remaining, exc)
            logger.debug("quarantined batch refused again (%s): %s" % (why, exc))
            continue
        finally:
            quarantine.count(config, "partially_rejected_spans", stats.get("rejected", 0))
            oversized = stats.pop("oversized", ())
        if oversized:
            # Still too large: keep just those, backed off further.
            quarantine.refused_again(routed, path, [span for span, _ in oversized],
                                     oversized[0][1])
            sent += len(spans) - len(oversized)
            continue
        logger.warn("delivered %d quarantined span(s) (%s)" % (len(spans), why))
        quarantine.remove(path)
    return sent


def _replay_journal(config, logger, file_values, deadline):
    from . import cli

    return journal.replay(
        config, resource.VERSION,
        lambda entry: cli.replay_event(entry, logger, file_values),
        deadline, logger,
    )


def _upkeep(config, logger, file_values, deadline):
    """Everything besides sending. One part failing must not stop the rest."""
    # Events no hook finished with first: they can belong to sessions the sweep
    # would otherwise close without them.
    steps = (
        ("journal replay", lambda: _replay_journal(config, logger, file_values, deadline)),
        # Sessions that went away without SessionEnd, spooled here so this
        # same run sends them.
        ("recovery sweep", lambda: recovery.sweep(config, logger, file_values=file_values)),
        # Hooks that went missing from an agent's config are put back (E1),
        # and then the heartbeat (F1) reports the result, sent by this run.
        ("hook check", lambda: hookcheck.check(
            config.state_dir, repair=config.repair_hooks, logger=logger)),
        ("heartbeat", lambda: heartbeat.maybe_send(config, logger)),
        ("update", lambda: update.maybe_update(config, logger)),
    )
    for name, step in steps:
        try:
            step()
        except Exception as exc:
            logger.debug("%s failed: %r" % (name, exc))


def run(final=False, inline=False):
    """Drain everything currently spooled. Returns the number of spans sent.

    ``inline`` is for a hook sending its own spans: one short try each and no
    upkeep, which is left to a flusher nobody is waiting for.
    """
    logger = log.bootstrap
    if config_module.is_disabled():
        return 0
    try:
        file_values = config_module.load_config_file()
        config = config_module.resolve(file_values=file_values)
    except config_module.ConfigError as exc:
        # Spans keep accumulating until someone configures a destination; the
        # cap in enforce_cap() is what stops that becoming a disk problem.
        logger.debug("flusher has no destination: %s" % (exc,))
        return 0

    logger = log.Logger.for_config(config)

    wait = FINAL_LOCK_WAIT_SECONDS if final else 1.0 if inline else 0.0
    lock = _acquire_lock(config, wait)
    if lock is None:
        logger.debug("another flusher holds the lock; exiting")
        return 0

    deadline = time.time() + (INLINE_RUNTIME_SECONDS if inline else MAX_RUNTIME_SECONDS)
    limits = {"timeout": INLINE_TIMEOUT_SECONDS, "attempts": 1} if inline else None
    sent = 0
    try:
        # Marked up front, not on success: the point is to rate-limit how often
        # hooks spawn a flusher, and a failed attempt still counts as an attempt.
        spool.mark_flushed(config)
        if not inline:
            _upkeep(config, logger, file_values, deadline)
        spool.enforce_cap(config)

        # Files a dead flusher left claimed, before new work.
        for path in spool.list_claimed(config, older_than=RECLAIM_AFTER_SECONDS):
            if time.time() > deadline:
                break
            logger.debug("reclaiming abandoned batch %s" % os.path.basename(path))
            sent += _drain_file(config, path, logger, file_values, limits)[0]

        # Re-scan until the spool is empty. A hook that spools while this
        # flusher holds the lock spawns a flusher of its own, which finds the
        # lock taken and exits — so if we drain only what existed at entry,
        # that batch sits there until some later hook happens to spawn another
        # flusher. The span most often lost that way is the one written by the
        # *last* hook of a session, after which no further hook ever runs.
        # Only *failed* names are skipped on re-scan. Spool files are named per
        # session, so a hook that spools while this flusher is draining creates
        # a new file with a name already seen — skipping by "seen" would miss
        # exactly the batch this loop exists to catch.
        failed = set()
        unreachable = 0
        while unreachable < MAX_UNREACHABLE:
            fresh = [p for p in spool.list_files(config) if os.path.basename(p) not in failed]
            if not fresh or time.time() > deadline:
                break
            progressed = False
            for path in fresh:
                if time.time() > deadline:
                    logger.warn("flusher hit its time budget; leaving the rest spooled")
                    break
                claimed = spool.claim(path)
                if claimed is None:
                    continue  # another flusher got there first
                progressed = True
                stats = {}
                drained, done = _drain_file(
                    config, claimed, logger, file_values, limits, stats
                )
                sent += drained
                if not done:
                    failed.add(os.path.basename(path))
                unreachable = unreachable + 1 if stats.get("unreachable") else 0
                if unreachable >= MAX_UNREACHABLE:
                    # No connection. A week offline can leave hundreds of
                    # files; waiting for each to time out helps nobody.
                    break
            if not progressed:
                break

        # Last, so a live session's spans are never held up behind batches
        # that may be refused again.
        if not inline and unreachable < MAX_UNREACHABLE and time.time() < deadline:
            try:
                sent += _retry_quarantine(config, logger, file_values, deadline)
            except Exception as exc:
                logger.debug("quarantine retry failed: %s" % (exc,))

        if final:
            spool.enforce_cap(config)
    finally:
        _release_lock(lock)
    return sent


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        run(final="--final" in argv)
    except Exception as exc:  # never let a background process die noisily
        log.bootstrap.debug("flusher failed: %s" % (exc,))
    return 0


if __name__ == "__main__":
    sys.exit(main())
