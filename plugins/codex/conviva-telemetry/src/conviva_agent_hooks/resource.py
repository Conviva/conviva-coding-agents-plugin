"""OTLP ``Resource`` attributes — the properties of the emitting process.

These describe *where* the telemetry came from, not what happened, so they are
identical for every span in a batch and are serialized once per export rather
than per span.

The set is deliberately small. A coding-agent hook runs on a developer's laptop,
and a resource block is the easiest place to accidentally ship things nobody
asked to publish, so what is here is here on purpose: hostname and the OS
username, which is what lets a shared project be filtered by person.
``CONVIVA_AGENT_USER_ID`` overrides the username with something more useful
(an email, say), and ``=none`` removes it.
"""

import os
import platform
import socket

from . import semconv


def _version():
    from . import __version__

    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover - Python 3.7
        return __version__
    try:
        return version("conviva-agent-hooks")
    except PackageNotFoundError:
        # Not pip-installed. That is the normal case for this package: both the
        # plugin and the release tarball run it straight off PYTHONPATH. Report
        # the literal in __init__ rather than a placeholder, or every span from
        # every real install would claim an unknown version and rollout would be
        # impossible to track.
        return __version__


VERSION = _version()


def _hostname():
    try:
        return socket.gethostname()
    except Exception:
        return None


def build(config, agent=None, agent_version=None, extra=None):
    """Assemble the resource attribute mapping for an export."""
    attributes = {
        semconv.SERVICE_NAME: config.service_name,
        semconv.SERVICE_VERSION: VERSION,
        semconv.TELEMETRY_SDK_NAME: "conviva-agent-hooks",
        semconv.TELEMETRY_SDK_LANGUAGE: "python",
        semconv.TELEMETRY_SDK_VERSION: VERSION,
        # Mirrors the routing header inside the payload, the same way
        # conviva-agent-tracing does, so a span is still attributable if it is
        # ever forwarded on without its original headers.
        semconv.PROJECT_ID_ATTRIBUTE: config.project_id,
    }

    host = _hostname()
    if host:
        attributes[semconv.HOST_NAME] = host
    attributes[semconv.OS_TYPE] = platform.system().lower() or "unknown"

    if agent:
        attributes[semconv.AGENT] = agent
    if agent_version:
        attributes[semconv.AGENT_VERSION] = agent_version

    if config.user_id:
        attributes[semconv.ENDUSER_ID] = config.user_id
        attributes[semconv.USER_ID] = config.user_id
        # The names Lantern reads for per-user identity, defaulted to the OS
        # username in :func:`config._resolve_user_id` exactly as
        # ``lantern-cc-plugin`` does, so spans from both land on the same
        # person. The gateway routes on convID, not on these.
        attributes[semconv.CVX_USER_ID] = config.user_id
        attributes[semconv.CVX_CLIENT_ID] = config.user_id

    # Operator-supplied attributes go on last so OTEL_RESOURCE_ATTRIBUTES and
    # the config file can override anything derived above — including
    # service.name and host.name, which some deployments need to rewrite.
    if config.resource_attributes:
        attributes.update(config.resource_attributes)
    if extra:
        attributes.update({k: v for k, v in extra.items() if v is not None})

    return attributes


def process_attributes():
    """Host-process detail worth attaching to the session span, not the resource."""
    return {
        "process.runtime.name": "cpython",
        "process.runtime.version": platform.python_version(),
        "pid": os.getpid(),
    }
