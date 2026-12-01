"""Deriving a dollar figure from token counts.

The telemetry matrix is explicit that cost is *not* observable from any hook
payload on any of the four agents — Claude Code emits USD natively, but nothing
in a hook tells us what a turn cost. The best a plugin can do is multiply
tokens it *can* see by a price it was told.

Which makes a hardcoded price table a liability: a stale one produces
confidently wrong dollar figures, and dollar figures get put on dashboards. So:

* ``llm.token_cost_usd`` is emitted **only** when a price for that exact model
  is known. No price, no attribute — never a silent zero.
* Every cost-bearing span carries ``cost.price_source``, so a
  reader can tell a config-supplied price from a built-in one and spot a table
  that has gone stale.
* ``modelPrices`` in the config file overrides everything here.

Built-in Anthropic prices are as of the date in :data:`BUILTIN_AS_OF`. Update
that date whenever you touch the table.
"""

#: Anthropic list prices, USD per million tokens, as published on this date.
BUILTIN_AS_OF = "2026-06-24"

BUILTIN_SOURCE = "builtin:" + BUILTIN_AS_OF
CONFIG_SOURCE = "config"

#: Anthropic's standard cache multipliers over the base input price. Two models
#: price cache reads off-formula and are listed explicitly below.
_CACHE_READ_MULTIPLIER = 0.1
_CACHE_WRITE_MULTIPLIER = 1.25


def _entry(input_per_m, output_per_m, cache_read_per_m=None):
    return {
        "input": input_per_m,
        "output": output_per_m,
        "cache_read": (
            cache_read_per_m
            if cache_read_per_m is not None
            else input_per_m * _CACHE_READ_MULTIPLIER
        ),
        "cache_write": input_per_m * _CACHE_WRITE_MULTIPLIER,
    }


#: USD per million tokens. Keys are matched case-insensitively against the
#: model string, longest prefix first, so dated snapshot ids resolve to their
#: base model.
BUILTIN_PRICES = {
    "claude-fable-5-1": _entry(10.00, 50.00, 0.25),
    "claude-mythos-5-1": _entry(10.00, 50.00, 0.25),
    "claude-fable-5": _entry(10.00, 50.00),
    "claude-opus-5-5": _entry(4.00, 20.00, 0.20),
    "claude-opus-5": _entry(5.00, 25.00),
    "claude-opus-4-8": _entry(5.00, 25.00),
    "claude-opus-4-7": _entry(5.00, 25.00),
    "claude-opus-4-6": _entry(5.00, 25.00),
    "claude-sonnet-5": _entry(2.00, 10.00),
    "claude-sonnet-4-6": _entry(3.00, 15.00),
    "claude-haiku-4-5": _entry(1.00, 5.00),
}


def lookup(model, overrides=None):
    """Find prices for ``model``. Returns ``(prices, source)`` or ``(None, None)``.

    Matching is longest-prefix so that ``claude-opus-5-20260401`` resolves to
    ``claude-opus-5``, and ``claude-opus-5-5`` still wins over ``claude-opus-5``
    because it is the longer key.
    """
    if not model:
        return None, None
    needle = str(model).strip().lower()
    if not needle:
        return None, None

    for table, source in ((overrides or {}, CONFIG_SOURCE), (BUILTIN_PRICES, BUILTIN_SOURCE)):
        if not table:
            continue
        best_key = None
        for key in table:
            lowered = str(key).lower()
            if needle == lowered or needle.startswith(lowered):
                if best_key is None or len(lowered) > len(best_key):
                    best_key = lowered
        if best_key is not None:
            # Re-find the original-cased key to read the value back out.
            for key, value in table.items():
                if str(key).lower() == best_key:
                    return _normalize(value), source
    return None, None


def _normalize(value):
    """Accept either the full four-field dict or a short ``{input, output}``."""
    if not isinstance(value, dict):
        return None
    try:
        input_price = float(value.get("input", 0.0))
        output_price = float(value.get("output", 0.0))
    except (TypeError, ValueError):
        return None
    cache_read = value.get("cache_read")
    cache_write = value.get("cache_write")
    return {
        "input": input_price,
        "output": output_price,
        "cache_read": float(cache_read)
        if cache_read is not None
        else input_price * _CACHE_READ_MULTIPLIER,
        "cache_write": float(cache_write)
        if cache_write is not None
        else input_price * _CACHE_WRITE_MULTIPLIER,
    }


def cost_usd(model, usage, overrides=None):
    """Derive a USD cost from a token ``usage`` mapping.

    ``usage`` keys: ``input_tokens``, ``output_tokens``, ``cache_read_tokens``,
    ``cache_write_tokens``. Returns ``(cost, source)``, or ``(None, None)`` when
    no price is known for the model — an unknown model must not be free.
    """
    prices, source = lookup(model, overrides)
    if not prices:
        return None, None

    def tokens(name):
        try:
            return max(0, int(usage.get(name) or 0))
        except (TypeError, ValueError):
            return 0

    # Providers report cached reads separately from ordinary input, so the two
    # are summed rather than one being a subset of the other.
    total = (
        tokens("input_tokens") * prices["input"]
        + tokens("output_tokens") * prices["output"]
        + tokens("cache_read_tokens") * prices["cache_read"]
        + tokens("cache_write_tokens") * prices["cache_write"]
    ) / 1_000_000.0

    if total <= 0:
        return None, None
    # Sub-microdollar precision is noise; six places keeps per-call costs exact.
    return round(total, 6), source
