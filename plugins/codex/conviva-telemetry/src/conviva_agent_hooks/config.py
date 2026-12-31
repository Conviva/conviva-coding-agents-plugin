"""Configuration resolution.

The environment-variable names, the gateway host formula, the routing header
and the endpoint-normalization rules are all taken from
``packages/nodejs/conviva-agent-tracing/src/config.ts``. They are duplicated
rather than imported because that is a Node package and this is a stdlib-only
Python one, so keep the two in sync when either changes.

One addition over the Node package: a **config file**. Cursor and the IDE-hosted
agents launch hooks from a GUI process that does not source a login shell, so
``export CONVIVA_CUSTOMER_KEY=...`` in ``.zshrc`` is not visible to them.
``~/.conviva/agent-hooks.json`` gives those agents somewhere to read from.
Environment variables still win where both are present.

A second addition: **built-in defaults for the destination**. The four plugins
ship pointed at one gateway host and one project, so that an install with no
configuration at all still reports. See :data:`DEFAULT_CUSTOMER_KEY` and
:data:`DEFAULT_PROJECT_ID`.
"""

import json
import os

# --- Environment variables (shared with conviva-agent-tracing) --------------

CUSTOMER_KEY_ENV = "CONVIVA_CUSTOMER_KEY"
PROJECT_ID_ENV = "CONVIVA_PROJECT_ID"
ENDPOINT_ENV = "CONVIVA_OTLP_ENDPOINT"
TRACE_CONTENT_ENV = "CONVIVA_TRACE_CONTENT"
LOG_LEVEL_ENV = "CONVIVA_TRACE_LOG_LEVEL"
CA_BUNDLE_ENV = "CONVIVA_CA_BUNDLE"

# --- Environment variables specific to the coding-agent hooks ---------------

DISABLED_ENV = "CONVIVA_AGENT_HOOKS_DISABLED"
SERVICE_NAME_ENV = "CONVIVA_AGENT_SERVICE_NAME"
PROTOCOL_ENV = "CONVIVA_OTLP_PROTOCOL"
STATE_DIR_ENV = "CONVIVA_AGENT_STATE_DIR"
CONFIG_FILE_ENV = "CONVIVA_AGENT_CONFIG"
USER_ID_ENV = "CONVIVA_AGENT_USER_ID"
MAX_ATTR_CHARS_ENV = "CONVIVA_AGENT_MAX_ATTRIBUTE_CHARS"
ABANDON_AFTER_ENV = "CONVIVA_AGENT_ABANDON_AFTER_HOURS"
CAPTURE_GIT_ENV = "CONVIVA_AGENT_CAPTURE_GIT"
CAPTURE_HARNESS_ENV = "CONVIVA_AGENT_CAPTURE_HARNESS"
REPAIR_HOOKS_ENV = "CONVIVA_AGENT_REPAIR_HOOKS"
HEARTBEAT_ENV = "CONVIVA_AGENT_HEARTBEAT"
CAPTURE_FILE_EVENTS_ENV = "CONVIVA_AGENT_CAPTURE_FILE_EVENTS"
UPDATE_URL_ENV = "CONVIVA_AGENT_UPDATE_URL"
AUTO_UPDATE_ENV = "CONVIVA_AGENT_AUTO_UPDATE"
JOURNAL_ENV = "CONVIVA_AGENT_JOURNAL"
SPOOL_MAX_MB_ENV = "CONVIVA_AGENT_SPOOL_MAX_MB"
FLUSH_INLINE_ENV = "CONVIVA_AGENT_FLUSH_INLINE"
NAME_FROM_HOST_ENV = "CONVIVA_AGENT_NAME_FROM_HOST"
LLM_REQUEST_SPANS_ENV = "CONVIVA_AGENT_LLM_REQUEST_SPANS"
RESOURCE_ATTRS_ENV = "OTEL_RESOURCE_ATTRIBUTES"

# --- Collector contract -----------------------------------------------------

#: Header the Conviva collector routes an export to a project by.
PROJECT_ID_HEADER = "X-Conviva-Project-Id"
GATEWAY_DOMAIN = "agw.conviva.com"
TRACES_PATH = "/v1/traces"

PROTOCOL_PROTOBUF = "http/protobuf"
PROTOCOL_JSON = "http/json"

DEFAULT_SERVICE_NAME = "coding-agent"
DEFAULT_CONFIG_PATH = os.path.join("~", ".conviva", "agent-hooks.json")
DEFAULT_STATE_DIR = os.path.join("~", ".conviva", "agent-hooks")

# --- Built-in destination ----------------------------------------------------
#
# All four agents report to one gateway host and one project. They are told
# apart by ``agent.name``, which is on every span. A deployment that wants a
# project per agent can still have one: ``CONVIVA_PROJECT_ID_<AGENT>`` (or
# ``projectIds`` in the config file) routes a single agent elsewhere.
#
# These are defaults, not constants: every one of them loses to an explicitly
# configured value. The point is that a developer who installs a plugin and
# sets nothing still sends traces somewhere correct, rather than silently
# sending none.

#: First hostname label of the gateway, and the whole of how the gateway
#: authenticates the traffic — there is no API key and no auth header.
DEFAULT_CUSTOMER_KEY = "b3507c67da9ed18910bb0be2ff5b03b59adb8204"

#: Project every agent files under unless one is configured.
DEFAULT_PROJECT_ID = "eeQqMxPxoIZWpHl4OpkY2"


def project_id_env(agent):
    """Per-agent override variable, e.g. ``CONVIVA_PROJECT_ID_CLAUDE_CODE``."""
    return "%s_%s" % (PROJECT_ID_ENV, agent.upper().replace("-", "_"))


#: Tool inputs and assistant messages can be enormous. Cap what any single
#: attribute contributes so one pathological span cannot blow the collector's
#: request limit for a whole batch.
DEFAULT_MAX_ATTRIBUTE_CHARS = 8192

#: A session with no hook for this long is treated as gone: whatever it still
#: had open is emitted as abandoned. Long enough that an overnight pause is not
#: mistaken for a crash too often; a session resumed later simply continues as
#: a new segment.
DEFAULT_ABANDON_AFTER_HOURS = 12.0

_TRUTHY = {"1", "true", "yes", "on", "enabled"}
_FALSY = {"0", "false", "no", "off", "disabled"}


class ConfigError(Exception):
    """Configuration is absent or unusable. Always non-fatal to the agent."""


def _clean(value):
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


#: Value of ``CONVIVA_AGENT_USER_ID`` (or ``userId``) that means "attribute
#: nothing to me". An empty string cannot carry that meaning: :func:`_clean`
#: already folds it to unset, which is what selects the default.
USER_ID_NONE = "none"


def _os_username():
    """The account the agent is running under, or ``None`` if it is unknowable.

    Used as the default identity. ``getpass.getuser`` consults the environment
    before the password database, so it can raise or return something
    meaningless in a container with no passwd entry — a missing user id is a
    span that cannot be attributed, never a failed hook.
    """
    try:
        import getpass

        return _clean(getpass.getuser())
    except Exception:
        return None


def _resolve_user_id(configured):
    """Configured identity, else the OS username, else nothing."""
    if configured is None:
        return _os_username()
    if configured.strip().lower() == USER_ID_NONE:
        return None
    return configured


def _first(*values):
    for value in values:
        if isinstance(value, bool):
            # A JSON true/false from the config file. _clean() would drop it
            # as not-a-string, and "captureContent": false was then ignored.
            return "true" if value else "false"
        cleaned = _clean(value)
        if cleaned is not None:
            return cleaned
    return None


def _as_bool(value, default):
    cleaned = _clean(value)
    if cleaned is None:
        return default
    lowered = cleaned.lower()
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False
    return default


def _as_int(value, default):
    cleaned = _clean(str(value) if value is not None else None)
    if cleaned is None:
        return default
    try:
        parsed = int(cleaned)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _is_dns_label(value: str) -> bool:
    """Mirrors the ``DNS_LABEL`` regex in ``conviva-agent-tracing``."""
    if not value or len(value) > 63:
        return False
    if not (value[0].isalnum() and value[-1].isalnum()):
        return False
    return all(char.isalnum() or char == "-" for char in value)


def parse_key_pairs(raw: str):
    """Parse the OTLP ``key=value,key=value`` environment-variable format."""
    from urllib.parse import unquote

    parsed = {}
    for pair in raw.split(","):
        trimmed = pair.strip()
        if not trimmed:
            continue
        separator = trimmed.find("=")
        if separator <= 0:
            continue
        key = trimmed[:separator].strip()
        if not key:
            continue
        try:
            parsed[key] = unquote(trimmed[separator + 1 :].strip())
        except Exception:
            parsed[key] = trimmed[separator + 1 :].strip()
    return parsed


def normalize_endpoint(raw: str, source: str) -> str:
    """Accept either a collector base URL or a full OTLP traces URL."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(
            '%s must be an http or https URL, got "%s".' % (source, raw)
        )
    path = parts.path.rstrip("/")
    if path.endswith(TRACES_PATH):
        path = path[: -len(TRACES_PATH)]
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")).rstrip("/")


def load_config_file(path=None):
    """Read the JSON config file, returning ``{}`` when there isn't a usable one."""
    resolved = _first(path, os.environ.get(CONFIG_FILE_ENV)) or DEFAULT_CONFIG_PATH
    resolved = os.path.expanduser(resolved)
    try:
        with open(resolved, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise ConfigError("config file %s is not readable JSON: %s" % (resolved, exc))
    if not isinstance(loaded, dict):
        raise ConfigError("config file %s must contain a JSON object" % resolved)
    return loaded


class Config(object):
    """Resolved, validated settings for one hook invocation."""

    def __init__(
        self,
        project_id,
        endpoint,
        headers,
        customer_key=None,
        capture_content=True,
        capture_git=True,
        capture_file_events=True,
        service_name=DEFAULT_SERVICE_NAME,
        protocol=PROTOCOL_PROTOBUF,
        state_dir=None,
        user_id=None,
        max_attribute_chars=DEFAULT_MAX_ATTRIBUTE_CHARS,
        resource_attributes=None,
        model_prices=None,
        abandon_after_seconds=DEFAULT_ABANDON_AFTER_HOURS * 3600,
        log_level=None,
        ca_bundle=None,
        repair_hooks=True,
        heartbeat=True,
        llm_request_spans=False,
        journal=True,
        spool_max_bytes=None,
        flush_inline="auto",
        name_from_host=True,
        update_url=None,
        auto_update=False,
        capture_harness=True,
    ):
        self.project_id = project_id
        self.endpoint = endpoint
        self.traces_url = endpoint + TRACES_PATH
        self.headers = headers
        self.customer_key = customer_key
        self.capture_content = capture_content
        self.capture_git = capture_git
        #: File *reads* are the highest-frequency event any of these agents
        #: emit — a single Cursor turn can read dozens. On by default;
        #: ``captureFileEvents: false`` turns them off. File *edits* are
        #: always recorded.
        self.capture_file_events = capture_file_events
        self.service_name = service_name
        self.protocol = protocol
        self.state_dir = state_dir or os.path.expanduser(DEFAULT_STATE_DIR)
        self.user_id = user_id
        #: ``None`` means "whatever the environment says"; see :mod:`.log`.
        self.log_level = log_level
        #: PEM bundle to verify the gateway against. ``None`` means "whatever
        #: this interpreter already trusts", with the fallback search in
        #: :func:`.exporter.ca_bundle` if it turns out to trust nothing.
        self.ca_bundle = ca_bundle
        self.max_attribute_chars = max_attribute_chars
        self.resource_attributes = resource_attributes or {}
        #: ``{model: {input, output, cache_read?, cache_write?}}`` in USD per
        #: million tokens, overriding the built-in table in :mod:`.pricing`.
        self.model_prices = model_prices or {}
        self.abandon_after_seconds = abandon_after_seconds
        #: Put back hooks that went missing from an agent's config (E1). Off
        #: means they are only reported, in ``doctor`` and the heartbeat.
        self.repair_hooks = repair_hooks
        #: Send a daily health span per agent (F1).
        self.heartbeat = heartbeat
        #: One span per model request next to each turn's summary (item 17).
        self.llm_request_spans = llm_request_spans
        #: Keep each raw event on disk until it is dealt with (items 39, 40).
        #: Never written when ``capture_content`` is off.
        self.journal = journal
        #: ``None`` means :data:`.spool.MAX_SPOOL_BYTES`.
        self.spool_max_bytes = spool_max_bytes
        #: ``auto``, ``always`` or ``never``: see :func:`.host.must_send_now`.
        self.flush_inline = flush_inline
        #: ``agent.name`` is the application the hooks ran in. ``False`` keeps
        #: the adapter there, as before 1.6.0; ``agent.hook.adapter`` has the
        #: adapter either way.
        self.name_from_host = name_from_host
        #: Where newer releases are announced, and whether the flusher may
        #: install them (item 63). See :mod:`.update`.
        self.update_url = update_url
        self.auto_update = auto_update
        #: Send the names of installed skills, plugins, MCP servers and hooks
        #: when a session starts. See :mod:`.harness`.
        self.capture_harness = capture_harness

    def with_project_id(self, project_id):
        """A copy routed at a different project.

        The flusher drains spool files belonging to several agents in one run,
        and each agent files under its own project, so the routing header has
        to be rewritten per batch rather than fixed at resolve time.
        """
        import copy

        clone = copy.copy(self)
        clone.project_id = project_id
        clone.headers = dict(self.headers)
        for key in [k for k in clone.headers if k.lower() == PROJECT_ID_HEADER.lower()]:
            del clone.headers[key]
        if project_id:
            clone.headers[PROJECT_ID_HEADER] = project_id
        return clone

    @property
    def spool_dir(self):
        return os.path.join(self.state_dir, "spool")

    @property
    def sessions_dir(self):
        return os.path.join(self.state_dir, "sessions")

    @property
    def log_path(self):
        return os.path.join(self.state_dir, "conviva-hooks.log")

    def __repr__(self):
        return "Config(project_id=%r, traces_url=%r, protocol=%r)" % (
            self.project_id,
            self.traces_url,
            self.protocol,
        )


def is_disabled(env=None):
    env = os.environ if env is None else env
    return _as_bool(env.get(DISABLED_ENV), False)


def resolve_project_id(agent=None, env=None, file_values=None):
    """Which project this agent's spans belong to.

    Most specific wins, so that overriding one agent never means restating the
    other three:

    1. ``CONVIVA_PROJECT_ID_<AGENT>`` — this agent only
    2. ``"projectIds": {"<agent>": ...}`` in the config file — this agent only
    3. ``CONVIVA_PROJECT_ID`` — every agent on this machine
    4. ``"projectId"`` in the config file — every agent on this machine
    5. :data:`DEFAULT_PROJECT_ID` — the built-in project shared by every agent
    """
    env = os.environ if env is None else env
    file_values = file_values or {}
    file_map = file_values.get("projectIds")
    if not isinstance(file_map, dict):
        file_map = {}
    return _first(
        env.get(project_id_env(agent)) if agent else None,
        file_map.get(agent) if agent else None,
        env.get(PROJECT_ID_ENV),
        file_values.get("projectId"),
        DEFAULT_PROJECT_ID,
    )


def resolve(agent=None, env=None, file_values=None):
    """Resolve configuration, environment first and config file second.

    ``agent`` is an adapter name; it selects the per-agent project id and so
    should be passed whenever the caller knows which agent it is running for.
    The flusher is the exception — it does not know which agent a spool file
    belongs to until it reads one — so it resolves without one and re-routes
    each batch with :meth:`Config.with_project_id`.

    Raises :class:`ConfigError` when the destination cannot be determined.
    Callers are expected to treat that as "skip this hook", never as fatal.
    """
    env = os.environ if env is None else env
    if file_values is None:
        file_values = load_config_file(env.get(CONFIG_FILE_ENV))

    def setting(env_name, file_key):
        return _first(env.get(env_name), file_values.get(file_key))

    project_id = resolve_project_id(agent, env, file_values)

    # Falls back to the shared gateway host the four plugins ship pointed at.
    # An explicit endpoint override below still wins over both.
    customer_key = setting(CUSTOMER_KEY_ENV, "customerKey") or DEFAULT_CUSTOMER_KEY

    override = _first(
        env.get(ENDPOINT_ENV),
        file_values.get("endpoint"),
        env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
        env.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
    )
    if override:
        if _clean(env.get(ENDPOINT_ENV)):
            source = ENDPOINT_ENV
        elif _clean(file_values.get("endpoint")):
            source = '"endpoint" in the config file'
        elif _clean(env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
            source = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
        else:
            source = "OTEL_EXPORTER_OTLP_ENDPOINT"
        endpoint = normalize_endpoint(override, source)
    else:
        if not _is_dns_label(customer_key):
            raise ConfigError(
                'Conviva customer key "%s" is not a valid hostname label — '
                'it becomes the "<customerKey>.%s" subdomain.'
                % (customer_key, GATEWAY_DOMAIN)
            )
        endpoint = "https://%s.%s" % (customer_key, GATEWAY_DOMAIN)

    headers = {}
    for name in ("OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"):
        raw = _clean(env.get(name))
        if raw:
            headers.update(parse_key_pairs(raw))
    file_headers = file_values.get("headers")
    if isinstance(file_headers, dict):
        headers.update({str(k): str(v) for k, v in file_headers.items()})

    # HTTP header names are case-insensitive but this dict is not, so drop any
    # differently-cased copy before writing the canonical routing header.
    for key in [k for k in headers if k.lower() == PROJECT_ID_HEADER.lower()]:
        del headers[key]
    headers[PROJECT_ID_HEADER] = project_id

    protocol = (setting(PROTOCOL_ENV, "protocol") or PROTOCOL_PROTOBUF).lower()
    if protocol not in (PROTOCOL_PROTOBUF, PROTOCOL_JSON):
        raise ConfigError(
            '%s must be "%s" or "%s", got "%s".'
            % (PROTOCOL_ENV, PROTOCOL_PROTOBUF, PROTOCOL_JSON, protocol)
        )

    resource_attributes = {}
    raw_resource = _clean(env.get(RESOURCE_ATTRS_ENV))
    if raw_resource:
        resource_attributes.update(parse_key_pairs(raw_resource))
    file_resource = file_values.get("resourceAttributes")
    if isinstance(file_resource, dict):
        resource_attributes.update({str(k): v for k, v in file_resource.items()})

    state_dir = setting(STATE_DIR_ENV, "stateDir") or DEFAULT_STATE_DIR

    # Model prices come from the config file only. There is no sane env-var
    # encoding for a nested price table, and prices are a deployment-wide
    # setting rather than a per-invocation one.
    file_prices = file_values.get("modelPrices")
    model_prices = file_prices if isinstance(file_prices, dict) else {}

    return Config(
        project_id=project_id,
        endpoint=endpoint,
        headers=headers,
        customer_key=customer_key,
        # Content is prompts, tool arguments and model output. On by default:
        # a trace with no prompt on it shows a turn happened and nothing about
        # what it was, which is not worth collecting, and the existing
        # ``lantern-cc-plugin`` already sends this same text to this same
        # gateway. Everything captured goes through :mod:`redact` first.
        # ``CONVIVA_TRACE_CONTENT=0`` turns it off.
        capture_content=_as_bool(
            _first(env.get(TRACE_CONTENT_ENV), file_values.get("captureContent")),
            True,
        ),
        capture_git=_as_bool(
            _first(env.get(CAPTURE_GIT_ENV), file_values.get("captureGit")), True
        ),
        capture_file_events=_as_bool(
            _first(
                env.get(CAPTURE_FILE_EVENTS_ENV), file_values.get("captureFileEvents")
            ),
            True,
        ),
        service_name=setting(SERVICE_NAME_ENV, "serviceName") or DEFAULT_SERVICE_NAME,
        protocol=protocol,
        state_dir=os.path.expanduser(state_dir),
        # Defaults to the OS username, matching ``lantern-cc-plugin`` — spans
        # with no identity on them cannot be grouped or filtered by person, so
        # in a shared project every engineer's work looks like one anonymous
        # stream. ``CONVIVA_AGENT_USER_ID=none`` opts out.
        user_id=_resolve_user_id(setting(USER_ID_ENV, "userId")),
        log_level=setting(LOG_LEVEL_ENV, "logLevel"),
        ca_bundle=setting(CA_BUNDLE_ENV, "caBundle"),
        max_attribute_chars=_as_int(
            _first(env.get(MAX_ATTR_CHARS_ENV), file_values.get("maxAttributeChars")),
            DEFAULT_MAX_ATTRIBUTE_CHARS,
        ),
        resource_attributes=resource_attributes,
        model_prices=model_prices,
        abandon_after_seconds=_as_hours(
            _first(
                env.get(ABANDON_AFTER_ENV),
                # JSON gives a number here, which _first would skip.
                _number_text(file_values.get("abandonAfterHours")),
            ),
            DEFAULT_ABANDON_AFTER_HOURS,
        ),
        repair_hooks=_as_bool(
            _first(env.get(REPAIR_HOOKS_ENV), file_values.get("repairHooks")), True
        ),
        heartbeat=_as_bool(
            _first(env.get(HEARTBEAT_ENV), file_values.get("heartbeat")), True
        ),
        llm_request_spans=_as_bool(
            _first(env.get(LLM_REQUEST_SPANS_ENV), file_values.get("llmRequestSpans")), False
        ),
        journal=_as_bool(_first(env.get(JOURNAL_ENV), file_values.get("journal")), True),
        spool_max_bytes=_as_int(
            _first(env.get(SPOOL_MAX_MB_ENV), _number_text(file_values.get("spoolMaxMb"))), 0
        ) * 1024 * 1024 or None,
        flush_inline=_flush_inline(
            _first(env.get(FLUSH_INLINE_ENV), file_values.get("flushInline"))
        ),
        name_from_host=_as_bool(
            _first(env.get(NAME_FROM_HOST_ENV), file_values.get("agentNameFromHost")), True
        ),
        update_url=setting(UPDATE_URL_ENV, "updateUrl"),
        auto_update=_as_bool(
            _first(env.get(AUTO_UPDATE_ENV), file_values.get("autoUpdate")), False
        ),
        capture_harness=_as_bool(
            _first(env.get(CAPTURE_HARNESS_ENV), file_values.get("captureHarness")), True
        ),
    )


def state_dir(env=None, file_values=None):
    """Where state lives, for commands that run without a full config.

    ``install`` needs it to record which agents it wrote hooks into, and must
    work on a machine with no project id yet.
    """
    env = os.environ if env is None else env
    if file_values is None:
        try:
            file_values = load_config_file()
        except ConfigError:
            file_values = {}
    chosen = _clean(env.get(STATE_DIR_ENV)) or _clean(file_values.get("stateDir"))
    return os.path.expanduser(chosen or DEFAULT_STATE_DIR)


def _flush_inline(value):
    lowered = (value or "auto").lower()
    if lowered in _TRUTHY or lowered == "always":
        return "always"
    if lowered in _FALSY or lowered == "never":
        return "never"
    return "auto"


def _number_text(value):
    if isinstance(value, bool):
        return None
    return str(value) if isinstance(value, (int, float)) else value


def _as_hours(value, default):
    """Hours → seconds. Anything unusable, or not positive, gives the default."""
    try:
        hours = float(value)
    except (TypeError, ValueError):
        hours = default
    if not hours > 0:
        hours = default
    return hours * 3600
