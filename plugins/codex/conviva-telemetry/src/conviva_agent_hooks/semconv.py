"""Attribute and span-name vocabulary.

Four vocabularies meet here and the precedence between them matters:

1. **Conviva's own contract.** ``cnv.project_id`` and the session-id attribute
   names are what the collector keys on. They are copied from
   ``packages/nodejs/conviva-agent-tracing`` and must not drift.
2. **This repo's AgentSpan model.** ``conviva.span_type``, ``chain.*``,
   ``llm.*``, ``tool.*`` come from ``schema.js``/``schema.py`` in
   ``conviva-agent-sensor``, which the Agentic Observability Library tech spec
   (§8) defines as the wire format.
3. **OpenTelemetry GenAI semconv.** ``gen_ai.*`` is emitted alongside (1) and
   (2) so the spans are also legible to a non-Conviva OTLP backend.
4. **Lantern / OpenInference.** ``openinference.span.kind``, ``input.value``,
   ``output.value`` and the ``cvx.*``/``convID`` identity attributes are what
   Lantern's consumer decodes into the ``traces``/``observations`` ClickHouse
   tables. Emitted so these spans land in Lantern in the same shape as
   ``claude-code-lantern``'s, rather than as a second, differently-named copy
   of the same events.

Anything that has no home in those four is named in the same style, unprefixed:
``tool.use_id``, ``subagent.type``, ``compact.trigger``. Nothing here is
namespaced to this package. A span is attributed to the plugin by
``telemetry.sdk.name`` on the resource and to its agent by ``agent.name``, which
is what a query filters on — the attribute keys themselves are spent on being
readable.
"""

# --- Conviva collector contract (conviva-agent-tracing/src/config.ts) --------

#: Carries the project id inside the payload, mirroring the routing header.
PROJECT_ID_ATTRIBUTE = "cnv.project_id"

#: Attribute names Conviva accepts as the session id. Both are written; see the
#: commentary in ``conviva-agent-tracing/src/session.ts`` for why there are two.
#:
#: ``convID`` and ``c3.convID`` are not decoration: the Conviva gateway routes
#: on ``convID``, and a span without it can be accepted with a 2xx and then
#: land on the bad-events topic. That failure presents as "the gateway took my
#: traces and the UI shows nothing", so every span carries all four.
SESSION_ID_ATTRIBUTES = ("session.id", "gen_ai.conversation.id", "convID", "c3.convID")

#: Per-user identity, in the names Lantern reads. Both are written from the
#: same value; unlike ``claude-code-lantern`` this package does not default
#: them to the OS username — see :mod:`conviva_agent_hooks.resource`.
CVX_USER_ID = "cvx.user_id"
CVX_CLIENT_ID = "cvx.client_id"

# --- AgentSpan model (conviva-agent-sensor/src/schema.ts §8.2) ---------------


class SpanType:
    """The span taxonomy every emitted span is classified against (§8.1)."""

    CHAIN = "CHAIN"
    LLM = "LLM"
    TOOL = "TOOL"
    RETRIEVER = "RETRIEVER"


SPAN_TYPE = "conviva.span_type"
FRAMEWORK = "chain.framework"
USER_ID = "user_id"

LLM_MODEL = "llm.model"
LLM_PROMPT_TOKENS = "llm.prompt_tokens"
LLM_COMPLETION_TOKENS = "llm.completion_tokens"
LLM_REASONING_TOKENS = "llm.reasoning_tokens"
LLM_TOTAL_TOKENS = "llm.total_tokens"
LLM_FINISH_REASON = "llm.finish_reason"
LLM_TOKEN_COST_USD = "llm.token_cost_usd"
LLM_CACHE_READ_TOKENS = "llm.cache_read_tokens"
LLM_CACHE_HIT = "llm.cache_hit"

TOOL_NAME = "tool.name"

CHAIN_ITERATION_COUNT = "chain.iteration_count"
CHAIN_TERMINATION_REASON = "chain.termination_reason"
CHAIN_CONTEXT_WINDOW_UTILIZATION_PCT = "chain.context_window_utilization_pct"
CHAIN_COMPRESSION_EVENT = "chain.compression_event"
CHAIN_TRACE_ORIGIN = "chain.trace_origin"


class TerminationReason:
    """Loop termination taxonomy (§4.3), narrowed to what hooks can observe."""

    NATURAL = "natural_completion"
    CONTEXT_OVERFLOW = "context_window_overflow"
    FATAL_TOOL_ERROR = "fatal_tool_error"
    TIMEOUT = "timeout"
    USER_CANCELLED = "user_cancelled"
    #: The agent went away without a session end (crash, kill, closed window,
    #: sleep) and the work was recovered later from what state still held.
    ABANDONED = "abandoned"


# --- OpenTelemetry GenAI + VCS semconv --------------------------------------

GEN_AI_SYSTEM = "gen_ai.system"
GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_AGENT_NAME = "gen_ai.agent.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_RESPONSE_FINISH_REASONS = "gen_ai.response.finish_reasons"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_TOOL_NAME = "gen_ai.tool.name"
GEN_AI_TOOL_CALL_ID = "gen_ai.tool.call.id"
GEN_AI_PROMPT = "gen_ai.prompt"
GEN_AI_COMPLETION = "gen_ai.completion"

# --- Lantern / OpenInference -------------------------------------------------

#: Lantern classifies an observation by this, not by ``conviva.span_type``.
OPENINFERENCE_SPAN_KIND = "openinference.span.kind"


class OpenInferenceKind:
    """The values Lantern's consumer maps onto its observation types.

    ``AGENT`` becomes a trace row, ``LLM`` a ``generation``, ``TOOL`` a
    ``tool_call``.
    """

    AGENT = "AGENT"
    LLM = "LLM"
    TOOL = "TOOL"
    CHAIN = "CHAIN"
    RETRIEVER = "RETRIEVER"


#: ``conviva.span_type`` is this package's taxonomy; Lantern needs its own, and
#: the two disagree on where a session/turn belongs. Anything chain-shaped that
#: is a real unit of agent work is an ``AGENT`` to Lantern.
def openinference_kind(span_name, span_type):
    """Map one of our spans onto a Lantern observation kind."""
    if span_name in (SPAN_SESSION, SPAN_TURN, SPAN_SUBAGENT):
        return OpenInferenceKind.AGENT
    if span_type == SpanType.LLM:
        return OpenInferenceKind.LLM
    if span_type == SpanType.TOOL:
        return OpenInferenceKind.TOOL
    if span_type == SpanType.RETRIEVER:
        return OpenInferenceKind.RETRIEVER
    return OpenInferenceKind.CHAIN


#: Generic content slots. Lantern renders these directly, so the prompt and the
#: completion are written here as well as to their ``gen_ai.*`` names.
INPUT_VALUE = "input.value"
OUTPUT_VALUE = "output.value"
GEN_AI_INPUT = "gen_ai.input"
GEN_AI_OUTPUT = "gen_ai.output"

#: Lantern reads the model from this rather than from ``llm.model``.
LLM_MODEL_NAME = "llm.model_name"

#: The tool slots Lantern reads. :data:`TOOL_INPUT`, :data:`TOOL_OUTPUT` and
#: :data:`TOOL_ERROR` are now these same three names — the aliases collapsed
#: when the prefix went away — so these exist for call sites that mean "the
#: name Lantern reads" rather than "this package's tool input".
LANTERN_TOOL_INPUT = "tool.input"
LANTERN_TOOL_OUTPUT = "tool.output"
LANTERN_TOOL_ERROR = "tool.error"
LANTERN_TOOL_IS_ERROR = "tool.is_error"

def content_aliases(key):
    """Extra names one captured-content attribute should also be written to.

    Lantern reads unprefixed slots (``input.value``, ``tool.output``); the OTel
    GenAI names are what a non-Conviva backend reads. Rather than make every
    call site remember both, the aliasing happens once in
    :meth:`Recorder.text_attribute`.
    """
    return _CONTENT_ALIASES.get(key, ())


VCS_REPOSITORY_URL = "vcs.repository.url.full"
VCS_REF_HEAD_NAME = "vcs.ref.head.name"
VCS_REF_HEAD_REVISION = "vcs.ref.head.revision"

SERVICE_NAME = "service.name"
SERVICE_VERSION = "service.version"
TELEMETRY_SDK_NAME = "telemetry.sdk.name"
TELEMETRY_SDK_LANGUAGE = "telemetry.sdk.language"
TELEMETRY_SDK_VERSION = "telemetry.sdk.version"
HOST_NAME = "host.name"
OS_TYPE = "os.type"
ENDUSER_ID = "enduser.id"

# --- Plugin-specific --------------------------------------------------------

#: ``agent.name`` rather than a bare ``agent`` so it does not collide with
#: ``agent.version``: a backend that maps attributes into a nested document
#: cannot have ``agent`` be a string and an object at once.
AGENT = "agent.name"
AGENT_VERSION = "agent.version"
#: Which set of hooks produced the span, as against the application they ran
#: in: Cursor also runs the hooks in ``~/.claude/settings.json``.
HOOK_ADAPTER = "agent.hook.adapter"
#: The application the hooks ran in, and what gave it away: ``payload``,
#: ``transcript_path`` or ``process``.
HOST_APPLICATION = "agent.host.name"
DETECTION_SOURCE = "agent.detection_source"
#: Where ``agent.version`` came from: ``payload``, ``session_file`` (the
#: transcript or rollout the running process writes) or ``executable`` (what is
#: installed on PATH, which can lag a long-running session). Not
#: ``agent.version.source``, for the same nested-document reason as above.
AGENT_VERSION_SOURCE = "agent.version_source"
#: Version of this telemetry plugin. Also on the resource as
#: ``telemetry.sdk.version``; repeated on each span because not every consumer
#: reads resource attributes.
PLUGIN_VERSION = "plugin.version"
CWD = "cwd"
PERMISSION_MODE = "permission_mode"
SESSION_SOURCE = "session.source"
SESSION_END_REASON = "session.end_reason"
TURN_INDEX = "turn.index"
#: Inputs a running turn received after its first, in order, as a string list.
TURN_LATER_INPUTS = "turn.later_inputs"
TURN_ID = "turn.id"
#: Set when the turn's opening hook never ran and it was opened by a later one.
TURN_START_INFERRED = "turn.start_inferred"
#: Who a turn's prompt came from, as the agent itself recorded it: ``human``,
#: ``task-notification``, ``peer``, ``sdk``. Absent when the agent says nothing.
MESSAGE_SOURCE = "message.source"
#: The agent's finer word for the same thing (Claude Code's ``promptSource``).
MESSAGE_PROMPT_SOURCE = "message.prompt_source"
#: The session this one was started from: a subagent's parent conversation, or
#: the session a fork was taken from.
SESSION_PARENT_ID = "session.parent_id"
#: The session continues an earlier one (same id) instead of starting fresh.
SESSION_RESUMED = "session.resumed"
#: Why a span has no token counts: the agent does not record them anywhere.
USAGE_UNAVAILABLE = "usage.unavailable"
TOOL_USE_ID = "tool.use_id"
TOOL_OK = "tool.ok"
#: The same three names Lantern reads. Before the prefix was dropped these were
#: distinct keys aliased onto the Lantern ones by :data:`_CONTENT_ALIASES`;
#: unprefixed they are simply the same attribute, written once.
TOOL_ERROR = LANTERN_TOOL_ERROR
TOOL_FAILURE_TYPE = "tool.failure_type"
TOOL_EXIT_CODE = "tool.exit_code"
TOOL_STDERR = "tool.stderr"
#: Where a result the hook did not carry was read from.
TOOL_RESULT_SOURCE = "tool.result_source"
#: On Cursor's dedicated shell or MCP span when the generic tool hooks report
#: the same call: that call's ``tool.use_id``. Leave these spans out of counts
#: and duration sums.
TOOL_DUPLICATE_OF = "tool.duplicate_of"
#: Everything on a per-request span sits under this, and the span is not typed
#: as an LLM call. The turn's summary already holds the same tokens under the
#: usual names, so anything adding those up must not find them twice.
LLM_REQUEST_PREFIX = "llm_request."
#: How long the turn's model requests took together, as measured by hooks.
LLM_REQUESTS_DURATION_MS = "llm.requests_duration_ms"
TOOL_INPUT = LANTERN_TOOL_INPUT
TOOL_OUTPUT = LANTERN_TOOL_OUTPUT

#: Item 31 of the telemetry matrix: how long the turn sat blocked on a human.
#: Derived, not reported — the gap between a permission request and the tool
#: actually starting.
PERMISSION_DECISION = "permission.decision"
PERMISSION_WAIT_MS = "permission.wait_ms"
#: Set when the end of the wait was worked out rather than seen: the first
#: thing the agent did afterwards.
PERMISSION_WAIT_INFERRED = "permission.wait_inferred"

SUBAGENT_ID = "subagent.id"
SUBAGENT_TYPE = "subagent.type"
SUBAGENT_STATUS = "subagent.status"
#: A subagent's final report to whoever started it.
SUBAGENT_OUTPUT = "subagent.output"
#: How many subagents deep the work ran: 1 for one the main loop started.
#: Absent on the main loop's own spans.
AGENT_DEPTH = "agent.depth"
#: ``transcript`` when a subagent's end is its last recorded activity, because
#: the stop hook ran long after.
SUBAGENT_END_SOURCE = "subagent.end_source"

COMPACT_TRIGGER = "compact.trigger"
#: ``pre`` or ``post``. An agent with both hooks sends two markers for one
#: compaction, so count only one of the phases.
COMPACT_PHASE = "compact.phase"
COMPACT_CONTEXT_TOKENS = "compact.context_tokens"
COMPACT_CONTEXT_WINDOW = "compact.context_window"

MCP_SERVER_NAME = "mcp.server"
SHELL_COMMAND = "shell.command"
SHELL_SANDBOXED = "shell.sandbox"
FILE_PATH = "file.path"
FILE_EDIT_COUNT = "file.edit_count"

#: ``created`` or ``completed``: one marker each, so count one of the phases.
TASK_PHASE = "task.phase"
TASK_ID = "task.id"
TASK_SUBJECT = "task.subject"
TASK_DESCRIPTION = "task.description"
TEAMMATE_NAME = "teammate.name"

#: ``request`` or ``response``. A request another hook answers, or that is still
#: open when the turn ends, has no response.
ELICITATION_PHASE = "elicitation.phase"
ELICITATION_ID = "elicitation.id"
ELICITATION_MODE = "elicitation.mode"
ELICITATION_ACTION = "elicitation.action"
ELICITATION_MESSAGE = "elicitation.message"
ELICITATION_URL_HOST = "elicitation.url_host"

COMMAND_NAME = "command.name"
COMMAND_TYPE = "command.type"
COMMAND_SOURCE = "command.source"
COMMAND_ARGS = "command.args"
COMMAND_INVOKED_BY = "command.invoked_by"

MODEL_PARAMS_PREFIX = "model.param."

#: Set when a value was truncated to fit ``max_attribute_chars``, so a reader
#: can tell a short tool output from a clipped one.
TRUNCATED_SUFFIX = ".truncated"
#: With it, how many characters the value had before it was cut.
ORIGINAL_LENGTH_SUFFIX = ".original_length"

#: Marks spans reconstructed from a transcript after the fact (matrix item 42)
#: rather than observed live. Their timings come from transcript stamps.
BACKFILLED = "backfilled"

#: Set on spans made from an event the hook could not deal with at the time and
#: the flusher played back later. Their times are the event's own.
REPLAYED = "replayed"

#: What a session has produced so far, on its turn and session spans, so what
#: was stored can be compared with what was sent (item 47). The span they are
#: on is included.
EVENTS_RECEIVED = "session.events_received"
EVENTS_FAILED = "session.events_failed"
SPANS_EMITTED = "session.spans_emitted"
SPANS_DROPPED_PREFIX = "session.spans_dropped."

#: Set when a span was closed by a later hook because its own closing hook
#: never fired (an interrupted turn, say). Its end time is the last moment the
#: agent was seen doing anything, not an observed end.
END_INFERRED = "end_time.inferred"

#: How a turn closed without its ``Stop`` was recognized as cancelled:
#: ``interrupt_hook`` when Claude Code's ``Interrupt`` said so at the time,
#: ``transcript_marker`` when only its transcript did, or ``next_prompt`` / ``session_end`` when only the later event says so.
TURN_CANCEL_SIGNAL = "turn.cancel_signal"
#: Who or what stopped the turn (``user``, ``session``, ``system``) and why
#: (``stop``, ``permission_denied``, ``rewind``, ``other``), in Claude Code's words.
TURN_INTERRUPT_SOURCE = "turn.interrupt_source"
TURN_INTERRUPT_REASON = "turn.interrupt_reason"

#: How a refused tool call was recognized when no hook reported the refusal:
#: ``transcript`` when Claude Code's tool result says the user said No,
#: ``unanswered`` when the call was still waiting for approval when its turn
#: ended.
PERMISSION_DECISION_SIGNAL = "permission.decision_signal"

#: Consulted by :func:`content_aliases`. Defined here, below every name it
#: refers to, so the table cannot reference an attribute that does not exist.
#:
#: ``TOOL_INPUT`` and ``LANTERN_TOOL_INPUT`` are now one key, so the entries
#: that used to bridge them are gone; what remains is the genuine fan-out from
#: one captured string to the several slots different consumers read.
_CONTENT_ALIASES = {
    GEN_AI_PROMPT: (INPUT_VALUE, GEN_AI_INPUT),
    GEN_AI_COMPLETION: (OUTPUT_VALUE, GEN_AI_OUTPUT),
    TOOL_INPUT: (INPUT_VALUE,),
    TOOL_OUTPUT: (OUTPUT_VALUE,),
}

# --- Span names -------------------------------------------------------------
#
# Deliberately unprefixed. A span name is a label a person reads in a trace
# view, and nothing routes or classifies on it — the collector routes on
# ``convID`` and the project header, and the span's role is carried by
# :data:`SPAN_TYPE` and :data:`OPENINFERENCE_SPAN_KIND`. Which agent produced a
# span is on :data:`AGENT`, so a shared project stays filterable without
# spending the name on it.
#
# These are not read back anywhere, by this package or by the collector.

SPAN_SESSION = "session"
SPAN_TURN = "turn"
SPAN_TOOL = "tool"
SPAN_LLM = "llm"
#: A prompt the moment it was submitted. The turn span carries it too, but only
#: once the turn has ended, which not every turn is seen to do.
SPAN_USER_PROMPT = "user_prompt"
#: Time a tool call spent waiting for a person, as a child of the call.
SPAN_PERMISSION_WAIT = "permission_wait"
#: One model request (item 17). Off by default: ``llmRequestSpans``.
SPAN_LLM_REQUEST = "llm_request"
SPAN_SUBAGENT = "subagent"
#: Emitted only by ``doctor``. Never by a hook.
SPAN_DOCTOR = "doctor"
#: One per machine and agent, daily and at session start (F1). Diagnostic.
SPAN_HEARTBEAT = "heartbeat"
#: The skills, plugins, MCP servers and hooks installed when a session started,
#: under ``harness.*``: see :mod:`.harness`. In a trace of its own.
SPAN_HARNESS = "harness"

#: Marks a span the plugin invented to test itself, so it can be excluded from
#: anything that counts real work. ``doctor`` has to send a span that routes
#: exactly like a real one to prove the path — which is precisely what makes it
#: indistinguishable from real activity unless it says so.
DIAGNOSTIC = "diagnostic"


class SpanKind:
    """OTLP ``Span.SpanKind`` enum values."""

    INTERNAL = 1
    SERVER = 2
    CLIENT = 3


class StatusCode:
    """OTLP ``Status.StatusCode`` enum values."""

    UNSET = 0
    OK = 1
    ERROR = 2
