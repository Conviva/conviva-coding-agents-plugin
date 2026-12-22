"""Truncation and secret scrubbing for captured content.

Content capture is off by default. When it is switched on
(``CONVIVA_TRACE_CONTENT=1``) the material flowing through these hooks is
somebody's prompts, source files and shell commands, so everything on the way
to an attribute passes through here first.

Scrubbing is best-effort pattern matching, not a guarantee. It catches the
credential shapes that actually turn up in coding-agent traffic — provider API
keys, cloud keys, bearer tokens, ``KEY=value`` assignments, PEM blocks. It will
not catch a secret that looks like ordinary prose. Treat it as reducing
exposure, not eliminating it, and keep content capture off for sensitive repos.
"""

import json
import re

REDACTED = "[redacted]"

_PATTERNS = (
    # Provider API keys with recognizable prefixes.
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAIza[A-Za-z0-9_\-]{30,}"),
    # AWS access key id, and the secret that usually sits beside it.
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(
        r"(?i)\baws_secret_access_key\b\s*[:=]\s*[\"']?(?P<v>[A-Za-z0-9/+=]{30,})"
    ),
    # Authorization headers.
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{16,}"),
    # JSON Web Tokens.
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    # Generic assignment of anything named like a credential. The name is kept
    # and only the value captured, so a reader can still see what was dropped.
    re.compile(
        r"(?i)\b[a-z0-9_\-]*(?:api[_\-]?key|apikey|secret|passwd|password|token|"
        r"credential|private[_\-]?key)\b\s*[:=]\s*[\"']?(?P<v>[^\s\"',;]{8,})"
    ),
    # Whole PEM blocks.
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
)

#: Keys whose values are dropped outright wherever they appear in a structured
#: tool input, regardless of what the value looks like.
_SENSITIVE_KEYS = re.compile(
    r"(?i)(api[_\-]?key|apikey|secret|passwd|password|token|credential|authorization|"
    r"private[_\-]?key|session[_\-]?key)"
)


def _replace(match):
    """Blank the ``v`` group if the pattern named one, else the whole match."""
    try:
        value = match.group("v")
    except IndexError:  # the pattern has no "v" group
        value = None
    if value is None:
        return REDACTED
    start, end = match.span("v")
    return match.group(0)[: start - match.start()] + REDACTED + match.group(0)[end - match.start() :]


def scrub(text):
    """Replace credential-shaped substrings in ``text``."""
    if not text:
        return text
    scrubbed = text
    for pattern in _PATTERNS:
        scrubbed = pattern.sub(_replace, scrubbed)
    return scrubbed


def truncate(text, limit):
    """Clip ``text`` to ``limit`` characters, returning ``(text, was_clipped)``."""
    if text is None:
        return None, False
    if limit and len(text) > limit:
        return text[:limit] + "…", True
    return text, False


def parse_structure(text):
    """The object or array ``text`` is the JSON of, or ``None``."""
    stripped = text.strip() if isinstance(text, str) else ""
    if not (stripped[:1] + stripped[-1:] in ("{}", "[]")):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def dump(value):
    return json.dumps(value, separators=(",", ":"), default=str)


def truncate_structure(value, limit):
    """``value`` as JSON of at most ``limit`` characters that still parses.

    Cutting the text of a JSON document leaves something no reader can load.
    Long strings are shortened first, then long lists and objects, each saying
    what was left out. Returns ``(json_text, original_length)``, the length
    being ``None`` when nothing was cut.
    """
    text = dump(value)
    if not limit or len(text) <= limit:
        return text, None
    string_cap, item_cap = limit, 1024
    while string_cap >= 16:
        shorter = dump(_shorten(value, string_cap, item_cap))
        if len(shorter) <= limit:
            return shorter, len(text)
        string_cap //= 2
        item_cap = max(item_cap // 2, 4)
    return dump({"truncated": True}), len(text)


def _shorten(value, string_cap, item_cap, depth=0):
    if isinstance(value, str):
        return value if len(value) <= string_cap else value[:string_cap] + "…"
    if depth > 8 and isinstance(value, (dict, list)):
        return "…"
    if isinstance(value, dict):
        kept = {
            str(key)[:string_cap]: _shorten(item, string_cap, item_cap, depth + 1)
            for key, item in list(value.items())[:item_cap]
        }
        if len(value) > item_cap:
            kept["…"] = "%d more" % (len(value) - item_cap)
        return kept
    if isinstance(value, (list, tuple)):
        kept = [_shorten(item, string_cap, item_cap, depth + 1) for item in value[:item_cap]]
        if len(value) > item_cap:
            kept.append("… %d more" % (len(value) - item_cap))
        return kept
    return value


#: Nothing real nests this deep, and what is not looked at is not sent.
MAX_SCRUB_DEPTH = 64


def scrub_structure(value, depth=0):
    """Scrub recursively through dicts and lists from a tool input payload."""
    if depth > MAX_SCRUB_DEPTH and isinstance(value, (dict, list)):
        return REDACTED
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if isinstance(key, str) and _SENSITIVE_KEYS.search(key):
                cleaned[key] = REDACTED
            else:
                cleaned[scrub(key) if isinstance(key, str) else key] = scrub_structure(
                    item, depth + 1
                )
        return cleaned
    if isinstance(value, list):
        return [scrub_structure(item, depth + 1) for item in value]
    if isinstance(value, str):
        return scrub(value)
    return value
