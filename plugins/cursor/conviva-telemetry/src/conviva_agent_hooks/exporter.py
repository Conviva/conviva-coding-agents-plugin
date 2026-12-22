"""OTLP/HTTP export to the Conviva agent gateway.

``urllib`` rather than ``requests`` for the same reason the rest of this
package is stdlib-only: nothing to install into whatever interpreter the agent
launches hooks with.

Retry policy is deliberately shallow. This runs in a detached flusher, but the
spool is durable — a batch that fails after a couple of attempts is put back on
disk and retried by the next flush rather than blocking here. Long retry loops
in a background process are how you end up with a hundred stuck flushers.
"""

import gzip
import json
import os
import ssl
import time
import urllib.error
import urllib.request

from . import config as config_module
from . import otlp

#: Retried; the collector is telling us to come back later.
#: 407 is a proxy on the way asking for credentials: the gateway never saw the
#: request, so it says nothing about the spans.
RETRYABLE_STATUS = frozenset((407, 408, 429, 500, 502, 503, 504))

DEFAULT_TIMEOUT = 10.0
DEFAULT_ATTEMPTS = 3

#: Compress anything above this. Traces with captured content are mostly text
#: and compress by 5-10x; below the threshold gzip costs more than it saves.
GZIP_MIN_BYTES = 4096

#: Keep a single request comfortably under any proxy body limit on the way to
#: the gateway. Batches larger than this are split.
MAX_SPANS_PER_REQUEST = 256


#: System trust stores, tried in order when the interpreter has none of its own.
SYSTEM_CA_BUNDLES = (
    "/etc/ssl/cert.pem",  # macOS, BSD
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Alpine
)

#: Substring of the OpenSSL error for "I do not trust this chain", which is
#: worth telling apart from a network failure: one is fixable locally in a
#: minute, the other is not fixable by the user at all.
_VERIFY_FAILED = "CERTIFICATE_VERIFY_FAILED"


#: The gateway's answer to a body over its size limit. Splitting the batch is
#: the fix, so this is handled by halving rather than as a failure.
PAYLOAD_TOO_LARGE = 413


class ExportError(Exception):
    def __init__(self, message, retryable=True, status=None, retry_now=None):
        Exception.__init__(self, message)
        #: How many of the spans passed to :func:`export` were delivered, in
        #: order, before this failure. Only ``spans[offset:]`` still needs
        #: sending; resending the rest would duplicate them.
        self.offset = 0
        #: Worth spooling and trying again on a later flush.
        self.retryable = retryable
        #: Worth trying again *within this export*. Defaults to
        #: :attr:`retryable`; false for failures that cannot resolve in the
        #: second or so an in-run retry would wait.
        self.retry_now = retryable if retry_now is None else retry_now
        self.status = status


def classify(error):
    """One word for why an export failed, safe to report: no URL, no message."""
    status = getattr(error, "status", None)
    if status == 407:
        return "proxy"
    if status:
        return "http_%s" % status
    text = str(error).lower()
    if "tunnel connection failed" in text or "proxy" in text:
        return "proxy"
    if _VERIFY_FAILED.lower() in text:
        return "tls_untrusted"
    if "ssl" in text or "tls" in text:
        return "tls"
    if "nodename nor servname" in text or "name or service" in text or "getaddrinfo" in text or (
        "name resolution" in text
    ):
        return "dns"
    if "timed out" in text:
        return "timeout"
    if "refused" in text:
        return "connection_refused"
    return "network"


def proxy_configured():
    try:
        return bool(urllib.request.getproxies().get("https"))
    except Exception:
        return False


def _health_path(config):
    return os.path.join(config.state_dir, "health", "export.json")


def read_health(config):
    """``{"failures", "last_error", "last_error_unix", "last_success_unix"}``."""
    try:
        with open(_health_path(config), "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def note_result(config, error=None, now=None):
    """Record how an export went (action item 45). Only the flusher calls this."""
    now = int(time.time() if now is None else now)
    health = read_health(config)
    if error is None:
        if now - (health.get("last_success_unix") or 0) < 60 and not health.get("failing"):
            return
        health.update(last_success_unix=now, failing=False)
    else:
        health.update(
            last_error=classify(error), last_error_unix=now, failing=True,
            failures=int(health.get("failures") or 0) + 1,
        )
    path = _health_path(config)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp-%d" % os.getpid()
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(health, handle)
        os.replace(temp, path)
    except OSError:
        pass


def trust_store_missing():
    """True if this interpreter has no CA certificates at all.

    The common cause is a python.org macOS build whose ``Install
    Certificates.command`` was never run: the bundle its OpenSSL is compiled to
    look for simply does not exist on disk, so *every* HTTPS call from that
    interpreter fails — while ``curl`` on the same machine works, because it
    uses the system store. ``get_default_verify_paths`` reports ``cafile`` and
    ``capath`` as ``None`` when neither the compiled-in path nor the
    ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` override resolves to something real.
    """
    paths = ssl.get_default_verify_paths()
    return not paths.cafile and not paths.capath


def ca_bundle():
    """A PEM bundle to fall back on, or ``None`` if none can be found."""
    try:
        import certifi
    except ImportError:
        pass
    else:
        try:
            path = certifi.where()
        except Exception:
            path = None
        if path and os.path.exists(path):
            return path
    for candidate in SYSTEM_CA_BUNDLES:
        if os.path.exists(candidate):
            return candidate
    return None


def ssl_context(config=None):
    """The TLS context to verify the gateway with, or ``None`` for the default.

    Verification is never disabled — there is no setting for that, and a
    telemetry plugin quietly trusting any certificate on the network is a worse
    outcome than telemetry that does not arrive. The most this does is point a
    verifying context at a bundle the interpreter could not find on its own.
    """
    explicit = getattr(config, "ca_bundle", None)
    if explicit:
        return ssl.create_default_context(cafile=os.path.expanduser(explicit))
    if trust_store_missing():
        found = ca_bundle()
        if found:
            return ssl.create_default_context(cafile=found)
    return None


def build_body(config, resource_attributes, spans, version=""):
    """Serialize ``spans`` in the configured protocol, returning body + headers."""
    if config.protocol == config_module.PROTOCOL_JSON:
        payload = otlp.encode_json(resource_attributes, spans, version)
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        content_type = "application/json"
    else:
        body = otlp.encode_protobuf(resource_attributes, spans, version)
        content_type = "application/x-protobuf"
    return body, content_type


def rejected_spans(body):
    """Spans the collector threw away *inside* a 2xx, per OTLP ``partialSuccess``.

    A 200 is the gateway's OTLP ack and nothing more — project resolution, and
    the routing that depends on ``convID``, both happen after it. An export
    that was accepted and then dropped is otherwise indistinguishable from one
    that worked, which is the single most confusing way for this to fail.

    Unparseable bodies count as no evidence of rejection: this is a diagnostic
    and must never turn a successful export into an error path.
    """
    if not body:
        return 0
    try:
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        partial = (json.loads(body) or {}).get("partialSuccess")
        return int((partial or {}).get("rejectedSpans") or 0)
    except (ValueError, AttributeError, TypeError):
        return 0


def _tls_advice(reason):
    """Turn an unhelpful OpenSSL string into something a user can act on."""
    if _VERIFY_FAILED not in str(reason):
        return ""
    if trust_store_missing():
        return (
            " — this Python has no CA certificates installed"
            " (run 'Install Certificates.command' from its Applications folder,"
            " or set CONVIVA_CA_BUNDLE to a PEM bundle)"
        )
    return (
        " — the certificate did not verify against this Python's trust store;"
        " if you are behind a TLS-inspecting proxy, set CONVIVA_CA_BUNDLE"
        " to a bundle containing its root certificate"
    )


def _post(url, body, headers, timeout, context=None):
    """POST one batch. Returns ``(status, rejected_span_count)``."""
    request = urllib.request.Request(url, data=body, method="POST")
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            # Only protobuf responses are unreadable as JSON, and those parse
            # to zero rather than raising.
            return response.status, rejected_spans(response.read(2048))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(512).decode("utf-8", "replace")
        except Exception:
            pass
        raise ExportError(
            "collector returned HTTP %s%s" % (exc.code, (": " + detail) if detail else ""),
            retryable=exc.code in RETRYABLE_STATUS,
            status=exc.code,
        )
    except urllib.error.URLError as exc:
        advice = _tls_advice(exc.reason)
        raise ExportError(
            "could not reach collector: %s%s" % (exc.reason, advice),
            retryable=True,
            # Still spooled and retried by the next flush — the trust store may
            # have been fixed by then — but retrying inside this run cannot
            # help, and sleeping between attempts only delays the hook.
            retry_now=not advice,
        )
    except Exception as exc:  # socket timeouts, TLS failures, ...
        raise ExportError("export failed: %s" % (exc,), retryable=True)


def export(
    config,
    resource_attributes,
    spans,
    version="",
    timeout=DEFAULT_TIMEOUT,
    attempts=DEFAULT_ATTEMPTS,
    logger=None,
    stats=None,
):
    """Send ``spans`` to the collector.

    Returns the number of spans accepted. Raises :class:`ExportError` if a
    batch could not be delivered, with ``offset`` saying how many leading
    spans did get through, so the caller keeps only the rest.

    A request the gateway refuses as too large (413) is split in half and the
    halves sent instead (action item C3). A span too large on its own is set
    aside in ``stats["oversized"]`` with its error, and the rest still go.

    ``stats``, if given, also collects ``rejected``: spans the gateway accepted
    the request for and then dropped (OTLP ``partialSuccess``). Which ones is
    not reported, so they can only be counted.
    """
    stats = {} if stats is None else stats
    if not spans:
        return 0

    context = ssl_context(config)
    sent = 0
    done = 0
    pending = [
        spans[start : start + MAX_SPANS_PER_REQUEST]
        for start in range(0, len(spans), MAX_SPANS_PER_REQUEST)
    ]
    while pending:
        batch = pending.pop(0)
        try:
            accepted, rejected = _send(
                config, resource_attributes, batch, version, timeout, attempts,
                context, logger,
            )
        except ExportError as exc:
            if exc.status == PAYLOAD_TOO_LARGE:
                if len(batch) > 1:
                    half = len(batch) // 2
                    if logger:
                        logger.debug("batch of %d too large; splitting" % len(batch))
                    pending[0:0] = [batch[:half], batch[half:]]
                else:
                    stats.setdefault("oversized", []).append((batch[0], exc))
                    done += 1
                continue
            exc.offset = done
            raise
        sent += accepted
        done += len(batch)
        if rejected:
            stats["rejected"] = stats.get("rejected", 0) + rejected
    return sent


def _send(config, resource_attributes, batch, version, timeout, attempts, context, logger):
    """One request, retried in place. Returns ``(accepted, rejected)``."""
    body, content_type = build_body(config, resource_attributes, batch, version)

    headers = dict(config.headers)
    headers["Content-Type"] = content_type
    if len(body) >= GZIP_MIN_BYTES:
        body = gzip.compress(body)
        headers["Content-Encoding"] = "gzip"
    headers["Content-Length"] = str(len(body))

    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            _, rejected = _post(config.traces_url, body, headers, timeout, context)
            if rejected and logger:
                # Not retried: the collector rejected these on their
                # content, so the same bytes would be rejected again.
                logger.warn(
                    "collector accepted the request but rejected %d of %d span(s); "
                    "check the project id and that every span carries convID"
                    % (rejected, len(batch))
                )
            return len(batch) - rejected, rejected
        except ExportError as exc:
            last_error = exc
            if not exc.retry_now or attempt == attempts:
                break
            # Linear backoff: the flusher is detached but not immortal, and
            # the spool keeps whatever is left for the next run anyway.
            delay = 0.5 * attempt
            if logger:
                logger.debug(
                    "export attempt %d/%d failed (%s); retrying in %.1fs"
                    % (attempt, attempts, exc, delay)
                )
            time.sleep(delay)
    raise last_error
