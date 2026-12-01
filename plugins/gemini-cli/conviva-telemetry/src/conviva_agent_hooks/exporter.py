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
RETRYABLE_STATUS = frozenset((408, 429, 500, 502, 503, 504))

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


class ExportError(Exception):
    def __init__(self, message, retryable=True, status=None, retry_now=None):
        Exception.__init__(self, message)
        #: Worth spooling and trying again on a later flush.
        self.retryable = retryable
        #: Worth trying again *within this export*. Defaults to
        #: :attr:`retryable`; false for failures that cannot resolve in the
        #: second or so an in-run retry would wait.
        self.retry_now = retryable if retry_now is None else retry_now
        self.status = status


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
):
    """Send ``spans`` to the collector.

    Returns the number of spans accepted. Raises :class:`ExportError` if a
    batch could not be delivered, so the caller can spool it again.
    """
    if not spans:
        return 0

    context = ssl_context(config)
    sent = 0
    for start in range(0, len(spans), MAX_SPANS_PER_REQUEST):
        batch = spans[start : start + MAX_SPANS_PER_REQUEST]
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
                sent += len(batch) - rejected
                last_error = None
                break
            except ExportError as exc:
                last_error = exc
                if not exc.retry_now or attempt == attempts:
                    break
                # Linear backoff: the flusher is detached but not immortal, and
                # the spool will retry the whole batch anyway.
                delay = 0.5 * attempt
                if logger:
                    logger.debug(
                        "export attempt %d/%d failed (%s); retrying in %.1fs"
                        % (attempt, attempts, exc, delay)
                    )
                time.sleep(delay)
        if last_error is not None:
            raise last_error
    return sent
