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
from . import exporter, log, resource, semconv, spool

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


def _drain_file(config, path, logger, file_values=None):
    """Export one claimed spool file.

    Returns ``(spans_sent, done)``. ``done`` is false only when the file was
    put back for a later attempt, which is what stops the caller retrying it
    in a loop against a collector that is not answering.
    """
    spans = spool.read_spans(path)
    if not spans:
        spool.discard(path)
        return 0, True

    # Spool files are named per session, and a session belongs to one agent, so
    # the agent name is uniform within a file.
    agent = None
    for span in spans:
        attributes = span.get("attributes") or {}
        agent = attributes.get(semconv.AGENT) or attributes.get(_LEGACY_AGENT_ATTRIBUTE)
        if agent:
            break

    # Every agent shares one project by default, but any of them can be routed
    # elsewhere with CONVIVA_PROJECT_ID_<AGENT>, and this flusher drains
    # whatever is on disk regardless of which hook spawned it, so the routing
    # header is decided per file rather than once at startup.
    project_id = config_module.resolve_project_id(agent, file_values=file_values)
    config = config.with_project_id(project_id)

    attributes = resource.build(config, agent=agent)
    try:
        sent = exporter.export(
            config, attributes, spans, version=resource.VERSION, logger=logger
        )
    except exporter.ExportError as exc:
        if exc.retryable:
            logger.warn("export failed, will retry: %s" % (exc,))
            spool.restore(path)
            return 0, False
        # 400/401/403 will fail identically forever — retrying would just
        # wedge the spool behind a batch that can never leave.
        logger.error("dropping %d span(s), collector rejected them: %s" % (len(spans), exc))
        spool.discard(path)
        return 0, True

    spool.discard(path)
    logger.debug("exported %d span(s)" % sent)
    return sent, True


def run(final=False):
    """Drain everything currently spooled. Returns the number of spans sent."""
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

    lock = _acquire_lock(config, FINAL_LOCK_WAIT_SECONDS if final else 0.0)
    if lock is None:
        logger.debug("another flusher holds the lock; exiting")
        return 0

    deadline = time.time() + MAX_RUNTIME_SECONDS
    sent = 0
    try:
        # Marked up front, not on success: the point is to rate-limit how often
        # hooks spawn a flusher, and a failed attempt still counts as an attempt.
        spool.mark_flushed(config)
        spool.enforce_cap(config)

        # Files a dead flusher left claimed, before new work.
        for path in spool.list_claimed(config, older_than=RECLAIM_AFTER_SECONDS):
            if time.time() > deadline:
                break
            logger.debug("reclaiming abandoned batch %s" % os.path.basename(path))
            sent += _drain_file(config, path, logger, file_values)[0]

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
        while True:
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
                drained, done = _drain_file(config, claimed, logger, file_values)
                sent += drained
                if not done:
                    failed.add(os.path.basename(path))
            if not progressed:
                break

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
