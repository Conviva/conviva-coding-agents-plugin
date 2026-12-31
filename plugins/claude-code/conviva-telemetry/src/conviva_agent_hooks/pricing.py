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

Built-in prices are the providers' standard list prices as of the date in
:data:`BUILTIN_AS_OF`. Check every row and update that date whenever you touch
the table. Sources:

* https://platform.claude.com/docs/en/about-claude/pricing
* https://developers.openai.com/api/docs/pricing
* https://ai.google.dev/gemini-api/docs/pricing

They are API prices. Work done under a subscription, in a faster or batch tier,
or at a negotiated rate costs something else.
"""

import re

#: The date the built-in list prices, USD per million tokens, were checked.
BUILTIN_AS_OF = "2026-12-31"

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


#: USD per million tokens. A key covers that model and its dated snapshots, not
#: other models whose names start with it: see :func:`_same_model`.
#:
#: ``above`` is for a model that costs more when one request's prompt is longer
#: than ``tokens``. It applies only where a single request's usage is known.
#: Claude and Codex usage is a whole turn's, so OpenAI's rates for prompts over
#: 272,000 tokens are not applied and such a turn is priced too low. Claude
#: Haiku 5.5 is left out for the same reason: its rate rises fivefold at only
#: 100,000 tokens.
BUILTIN_PRICES = {
    "claude-fable-5-2": _entry(8.00, 40.00, 0.20),
    "claude-mythos-5-2": _entry(8.00, 40.00, 0.20),
    "claude-fable-5-1": _entry(10.00, 50.00, 0.25),
    "claude-mythos-5-1": _entry(10.00, 50.00, 0.25),
    "claude-fable-5": _entry(10.00, 50.00),
    "claude-mythos-5": _entry(10.00, 50.00),
    "claude-opus-5-6": _entry(4.00, 20.00, 0.20),
    "claude-opus-5-5": _entry(4.00, 20.00, 0.20),
    "claude-opus-5": _entry(5.00, 25.00),
    "claude-opus-4-8": _entry(5.00, 25.00),
    "claude-opus-4-7": _entry(5.00, 25.00),
    "claude-opus-4-6": _entry(5.00, 25.00),
    "claude-opus-4-5": _entry(5.00, 25.00),
    "claude-sonnet-5-6": _entry(2.00, 10.00, 0.10),
    "claude-sonnet-5-5": _entry(2.00, 10.00, 0.10),
    "claude-sonnet-5": _entry(2.00, 10.00),
    "claude-sonnet-4-6": _entry(3.00, 15.00),
    "claude-sonnet-4-5": _entry(3.00, 15.00),
    "claude-haiku-4-5": _entry(1.00, 5.00),
    "gpt-6.3-astra": _entry(8.00, 40.00, 0.40),
    "gpt-6.2-astra": _entry(8.00, 40.00, 0.40),
    "gpt-6.2-sol": _entry(2.00, 10.00, 0.10),
    "gpt-6.1-sol": _entry(2.00, 10.00, 0.10),
    "gpt-6.1-terra": _entry(1.00, 5.00, 0.05),
    "gpt-6-astra": _entry(10.00, 50.00),
    "gpt-6-sol": _entry(2.00, 10.00),
    "gpt-6-luna": _entry(0.10, 0.50),
    "gpt-5.6-sol": _entry(5.00, 30.00),
    "gpt-5.6-terra": _entry(2.00, 12.00),
    "gpt-5.6-luna": _entry(0.20, 1.20),
    "gpt-5.5": _entry(5.00, 30.00),
    "gpt-5.4": _entry(2.50, 15.00),
    "gpt-5.4-mini": _entry(0.75, 4.50),
    "gpt-5.4-nano": _entry(0.20, 1.25, 0.02),
    "gpt-5.3-codex": _entry(1.75, 14.00),
    "gpt-5.2": _entry(1.75, 14.00),
    "gpt-5.1": _entry(1.25, 10.00),
    "gemini-4-carbon": _entry(4.00, 20.00, 0.20),
    "gemini-4-neon": _entry(3.00, 15.00, 0.15),
    "gemini-4-hydrogen": _entry(1.50, 7.50, 0.075),
    "gemini-helium": _entry(1.50, 7.50, 0.075),
    # The price from 2027-01-01. Half of it was charged until then.
    "gemini-3.8-flash": _entry(1.50, 7.50),
    "gemini-3.6-flash": _entry(1.50, 7.50),
    "gemini-3.5-flash-lite": _entry(0.30, 2.50),
    "gemini-3.1-flash-lite": _entry(0.25, 1.50),
    "gemini-3.1-pro-preview": dict(
        _entry(2.00, 12.00), above=dict(_entry(4.00, 18.00), tokens=200_000)
    ),
    "gemini-3-flash-preview": _entry(0.50, 3.00),
    "gemini-2.5-flash-lite": _entry(0.10, 0.40),
}
BUILTIN_PRICES["gemini-3.1-pro-preview-customtools"] = BUILTIN_PRICES["gemini-3.1-pro-preview"]

#: What may follow a model's name without making it another model: a snapshot
#: date, ``-latest``, a Bedrock version, Claude Code's ``[1m]``.
_VARIANT = re.compile(
    r"(?:[-@]\d{8}|-\d{4}-\d{2}-\d{2}|-latest)?(?:-v\d+(?::\d+)?)?(?:\[1m\])?"
)


def _same_model(needle, key):
    """Whether built-in ``key`` is the price of ``needle``.

    Not a plain prefix: ``claude-opus-5`` would then price ``claude-opus-5-6``,
    and ``gpt-5.4`` a ``gpt-5.4-pro`` that costs twelve times as much.
    """
    return needle.startswith(key) and _VARIANT.fullmatch(needle, len(key)) is not None


def lookup(model, overrides=None):
    """Find prices for ``model``. Returns ``(prices, source)`` or ``(None, None)``.

    A key in ``overrides`` matches every model that starts with it, the longest
    key first. A built-in one matches only its own model (:func:`_same_model`):
    no cost is better than another model's.
    """
    if not model:
        return None, None
    needle = str(model).strip().lower()
    if not needle:
        return None, None

    for table, source in ((overrides or {}, CONFIG_SOURCE), (BUILTIN_PRICES, BUILTIN_SOURCE)):
        if not table:
            continue
        if source == BUILTIN_SOURCE:
            table = {key: value for key, value in table.items() if _same_model(needle, key)}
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
    prices = {
        "input": input_price,
        "output": output_price,
        "cache_read": float(cache_read)
        if cache_read is not None
        else input_price * _CACHE_READ_MULTIPLIER,
        "cache_write": float(cache_write)
        if cache_write is not None
        else input_price * _CACHE_WRITE_MULTIPLIER,
    }
    if value.get("above"):
        prices["above"] = value["above"]
    return prices


def gemini_billable(usage):
    """Gemini's counts in the terms :func:`cost_usd` prices.

    Gemini counts cached tokens inside the prompt and leaves thinking out of
    the output, but bills cached ones at their own rate and thinking as output.
    """
    usage = usage or {}
    cached = usage.get("cache_read_tokens") or 0
    return {
        "input_tokens": max((usage.get("input_tokens") or 0) - cached, 0),
        "output_tokens": (usage.get("output_tokens") or 0) + (usage.get("reasoning_tokens") or 0),
        "cache_read_tokens": cached,
    }


def cost_usd(model, usage, overrides=None, one_request=False):
    """Derive a USD cost from a token ``usage`` mapping.

    ``usage`` keys: ``input_tokens``, ``output_tokens``, ``cache_read_tokens``,
    ``cache_write_tokens``. Returns ``(cost, source)``, or ``(None, None)`` when
    no price is known for the model — an unknown model must not be free.
    ``one_request`` says ``usage`` is a single request's, so a rate that depends
    on the length of the prompt can be chosen.
    """
    prices, source = lookup(model, overrides)
    if not prices:
        return None, None

    def tokens(name):
        try:
            return max(0, int(usage.get(name) or 0))
        except (TypeError, ValueError):
            return 0

    above = prices.get("above")
    if one_request and above:
        prompt = sum(map(tokens, ("input_tokens", "cache_read_tokens", "cache_write_tokens")))
        if prompt > above["tokens"]:
            prices = above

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
