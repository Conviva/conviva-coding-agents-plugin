"""A protobuf wire-format writer, just large enough for OTLP traces.

Why hand-roll this rather than depend on ``protobuf`` or the OpenTelemetry SDK:
these hooks run on the critical path of every tool call in the agent, in
whatever interpreter happens to be on PATH. A dependency would have to be
installed into that interpreter, and importing the OTel SDK costs more
wall-clock than the entire rest of a hook invocation.

Only the three wire types OTLP's trace messages use are implemented — varint,
64-bit, and length-delimited. Encoding only, no parser; the tests decode with a
small reader of their own.

Wire format reference: https://protobuf.dev/programming-guides/encoding/
"""

import struct

WIRE_VARINT = 0
WIRE_FIXED64 = 1
WIRE_LENGTH_DELIMITED = 2


def encode_varint(value: int) -> bytes:
    """Base-128 varint. Negative values are not used by OTLP trace messages."""
    if value < 0:
        # Two's complement over 64 bits, which is how protobuf encodes a
        # negative int64 as a varint.
        value += 1 << 64
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _tag(field_number: int, wire_type: int) -> bytes:
    return encode_varint((field_number << 3) | wire_type)


def write_varint(field_number: int, value) -> bytes:
    if value is None:
        return b""
    return _tag(field_number, WIRE_VARINT) + encode_varint(int(value))


def write_bool(field_number: int, value) -> bytes:
    if value is None:
        return b""
    return _tag(field_number, WIRE_VARINT) + encode_varint(1 if value else 0)


def write_fixed64(field_number: int, value) -> bytes:
    """Unsigned fixed64, used for OTLP's nanosecond timestamps."""
    if value is None:
        return b""
    return _tag(field_number, WIRE_FIXED64) + struct.pack("<Q", int(value) & ((1 << 64) - 1))


def write_double(field_number: int, value) -> bytes:
    if value is None:
        return b""
    return _tag(field_number, WIRE_FIXED64) + struct.pack("<d", float(value))


def write_bytes(field_number: int, value) -> bytes:
    if value is None:
        return b""
    return _tag(field_number, WIRE_LENGTH_DELIMITED) + encode_varint(len(value)) + value


def write_string(field_number: int, value) -> bytes:
    if value is None:
        return b""
    encoded = value.encode("utf-8", "replace") if isinstance(value, str) else bytes(value)
    return write_bytes(field_number, encoded)


def write_message(field_number: int, body: bytes) -> bytes:
    """Embed a already-serialized sub-message.

    Empty sub-messages are still written: in OTLP an empty ``Resource`` is
    meaningfully different from an absent one for some receivers, and the cost
    of two bytes is not worth the ambiguity.
    """
    if body is None:
        return b""
    return write_bytes(field_number, body)
