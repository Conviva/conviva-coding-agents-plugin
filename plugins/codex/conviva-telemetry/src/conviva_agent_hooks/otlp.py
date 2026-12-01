"""Serialize spans into an OTLP ``ExportTraceServiceRequest``.

Two encodings are produced from the same input:

* ``http/protobuf`` — the default, because it is what
  ``conviva-agent-tracing``'s exporter sends and therefore the encoding the
  Conviva gateway is known to accept.
* ``http/json`` — opt-in via ``CONVIVA_OTLP_PROTOCOL``, useful when debugging
  against a collector you can read the request body of.

Field numbers come from ``opentelemetry/proto/trace/v1/trace.proto`` and
``.../common/v1/common.proto``. They are part of the wire format and never
change; the comments record which message each block belongs to.
"""

from . import protobuf as pb

SCOPE_NAME = "conviva-agent-hooks"


# --- common.v1.AnyValue / KeyValue ------------------------------------------


def _any_value_pb(value) -> bytes:
    """AnyValue: string=1, bool=2, int=3, double=4, array=5, kvlist=6."""
    # bool first: bool is a subclass of int in Python, and an int_value of 1 is
    # not the same thing to a backend as a bool_value of true.
    if isinstance(value, bool):
        return pb.write_bool(2, value)
    if isinstance(value, int):
        return pb.write_varint(3, value)
    if isinstance(value, float):
        return pb.write_double(4, value)
    if isinstance(value, (list, tuple)):
        # ArrayValue { repeated AnyValue values = 1 }
        inner = b"".join(pb.write_message(1, _any_value_pb(item)) for item in value)
        return pb.write_message(5, inner)
    return pb.write_string(1, "" if value is None else str(value))


def _attributes_pb(attributes, field_number: int = 1) -> bytes:
    """A run of ``repeated KeyValue`` entries at ``field_number``.

    KeyValue { string key = 1; AnyValue value = 2 }
    """
    if not attributes:
        return b""
    encoded = b""
    for key, value in attributes.items():
        key_value = pb.write_string(1, str(key)) + pb.write_message(2, _any_value_pb(value))
        encoded += pb.write_message(field_number, key_value)
    return encoded


# --- trace.v1.Span ----------------------------------------------------------


def _event_pb(event) -> bytes:
    """Span.Event { fixed64 time = 1; string name = 2; repeated KeyValue attrs = 3 }."""
    body = pb.write_fixed64(1, event.get("time_unix_nano"))
    body += pb.write_string(2, event.get("name", ""))
    body += _attributes_pb(event.get("attributes"), 3)
    return body


def _status_pb(span) -> bytes:
    """Status { string message = 2; StatusCode code = 3 }."""
    code = span.get("status_code")
    if not code:
        return b""
    body = pb.write_string(2, span.get("status_message")) if span.get("status_message") else b""
    body += pb.write_varint(3, code)
    return pb.write_message(15, body)


def _span_pb(span) -> bytes:
    body = pb.write_bytes(1, span["trace_id"])
    body += pb.write_bytes(2, span["span_id"])
    if span.get("parent_span_id"):
        body += pb.write_bytes(4, span["parent_span_id"])
    body += pb.write_string(5, span.get("name", ""))
    body += pb.write_varint(6, span.get("kind", 1))
    body += pb.write_fixed64(7, span["start_time_unix_nano"])
    body += pb.write_fixed64(8, span["end_time_unix_nano"])
    body += _attributes_pb(span.get("attributes"), 9)
    for event in span.get("events") or ():
        body += pb.write_message(11, _event_pb(event))
    body += _status_pb(span)
    return body


def encode_protobuf(resource_attributes, spans, scope_version="") -> bytes:
    """Build a binary ``ExportTraceServiceRequest`` for one resource."""
    # Resource { repeated KeyValue attributes = 1 }
    resource = _attributes_pb(resource_attributes, 1)

    # InstrumentationScope { string name = 1; string version = 2 }
    scope = pb.write_string(1, SCOPE_NAME) + pb.write_string(2, scope_version)

    # ScopeSpans { InstrumentationScope scope = 1; repeated Span spans = 2 }
    scope_spans = pb.write_message(1, scope)
    for span in spans:
        scope_spans += pb.write_message(2, _span_pb(span))

    # ResourceSpans { Resource resource = 1; repeated ScopeSpans scope_spans = 2 }
    resource_spans = pb.write_message(1, resource) + pb.write_message(2, scope_spans)

    # ExportTraceServiceRequest { repeated ResourceSpans resource_spans = 1 }
    return pb.write_message(1, resource_spans)


# --- OTLP/JSON --------------------------------------------------------------


def _any_value_json(value):
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        # OTLP/JSON requires 64-bit integers to be sent as strings.
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_any_value_json(item) for item in value]}}
    return {"stringValue": "" if value is None else str(value)}


def _attributes_json(attributes):
    if not attributes:
        return []
    return [{"key": str(k), "value": _any_value_json(v)} for k, v in attributes.items()]


def _span_json(span):
    encoded = {
        "traceId": span["trace_id"].hex(),
        "spanId": span["span_id"].hex(),
        "name": span.get("name", ""),
        "kind": span.get("kind", 1),
        "startTimeUnixNano": str(span["start_time_unix_nano"]),
        "endTimeUnixNano": str(span["end_time_unix_nano"]),
        "attributes": _attributes_json(span.get("attributes")),
    }
    if span.get("parent_span_id"):
        encoded["parentSpanId"] = span["parent_span_id"].hex()
    events = span.get("events") or ()
    if events:
        encoded["events"] = [
            {
                "timeUnixNano": str(event.get("time_unix_nano")),
                "name": event.get("name", ""),
                "attributes": _attributes_json(event.get("attributes")),
            }
            for event in events
        ]
    if span.get("status_code"):
        status = {"code": span["status_code"]}
        if span.get("status_message"):
            status["message"] = span["status_message"]
        encoded["status"] = status
    return encoded


def encode_json(resource_attributes, spans, scope_version=""):
    """Build the OTLP/JSON body as a plain dict, ready for ``json.dumps``."""
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attributes_json(resource_attributes)},
                "scopeSpans": [
                    {
                        "scope": {"name": SCOPE_NAME, "version": scope_version},
                        "spans": [_span_json(span) for span in spans],
                    }
                ],
            }
        ]
    }
