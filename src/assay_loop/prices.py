"""The list prices and the context windows the loop knows, per model id.

Prices are USD per million tokens, the Claude API's first-party list prices
as the `claude-api` skill gave them (its model table, cached 2026-11-03, and
its migration guide for the cache rates): a cache read is the model's stated
rate (0.1x input unless the skill names another), a cache write is the
5-minute write, 1.25x input. Claude Haiku 5.5 has two rate cards chosen by
the prompt's length: up to 100,000 prompt tokens $0.10 / $0.50, above it
$0.50 / $2.50, with the cache rates scaled the same way. The prompt is the
request's input, cache-read and cache-write tokens together.

A model missing here has no cost figure, and so no dollar cap: the loop
says so on stderr.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping


@dataclasses.dataclass(frozen=True)
class Rates:
    input: float
    output: float
    cache_read: float
    cache_write: float


@dataclasses.dataclass(frozen=True)
class Price:
    base: Rates
    # The rate card above `long_above` prompt tokens, when the model has one.
    long: Rates | None = None
    long_above: int = 0


def _rates(input_rate: float, output_rate: float, cache_read: float | None = None) -> Rates:
    return Rates(
        input=input_rate,
        output=output_rate,
        cache_read=input_rate * 0.1 if cache_read is None else cache_read,
        cache_write=input_rate * 1.25,
    )


PRICES: dict[str, Price] = {
    "claude-fable-5-2": Price(_rates(8.0, 40.0, 0.20)),
    "claude-mythos-5-2": Price(_rates(8.0, 40.0, 0.20)),
    "claude-fable-5-1": Price(_rates(10.0, 50.0, 0.25)),
    "claude-mythos-5-1": Price(_rates(10.0, 50.0, 0.25)),
    "claude-fable-5": Price(_rates(10.0, 50.0, 1.00)),
    "claude-mythos-5": Price(_rates(10.0, 50.0, 1.00)),
    "claude-opus-5-5": Price(_rates(4.0, 20.0, 0.20)),
    "claude-opus-5": Price(_rates(5.0, 25.0)),
    "claude-opus-4-8": Price(_rates(5.0, 25.0)),
    "claude-opus-4-7": Price(_rates(5.0, 25.0)),
    "claude-opus-4-6": Price(_rates(5.0, 25.0)),
    "claude-sonnet-5-5": Price(_rates(2.0, 10.0, 0.10)),
    "claude-sonnet-5": Price(_rates(2.0, 10.0)),
    "claude-sonnet-4-6": Price(_rates(3.0, 15.0)),
    "claude-haiku-5-5": Price(_rates(0.10, 0.50), long=_rates(0.50, 2.50), long_above=100_000),
    "claude-haiku-4-5": Price(_rates(1.0, 5.0)),
}

# Context windows in tokens; every model above has 1M except Claude Haiku 4.5.
WINDOWS: dict[str, int] = {model: 1_000_000 for model in PRICES}
WINDOWS["claude-haiku-4-5"] = 200_000
DEFAULT_WINDOW = 200_000

# Models that take `thinking: {"type": "adaptive"}` and `output_config.effort`;
# Claude Haiku 4.5 takes neither (it has `budget_tokens` thinking only).
ADAPTIVE: frozenset[str] = frozenset(model for model in PRICES if model != "claude-haiku-4-5")


def known(model: str) -> bool:
    return model in PRICES


def window(model: str) -> int:
    return WINDOWS.get(model, DEFAULT_WINDOW)


def prompt_tokens(usage: Mapping[str, int]) -> int:
    return (
        int(usage.get("input_tokens", 0))
        + int(usage.get("cache_read_input_tokens", 0))
        + int(usage.get("cache_creation_input_tokens", 0))
    )


def cost(model: str, usage: Mapping[str, int]) -> float | None:
    """The dollars of one request's usage, or None for a model without a price."""
    price = PRICES.get(model)
    if price is None:
        return None
    rates = price.base
    if price.long is not None and prompt_tokens(usage) > price.long_above:
        rates = price.long
    total = (
        int(usage.get("input_tokens", 0)) * rates.input
        + int(usage.get("output_tokens", 0)) * rates.output
        + int(usage.get("cache_read_input_tokens", 0)) * rates.cache_read
        + int(usage.get("cache_creation_input_tokens", 0)) * rates.cache_write
    )
    return total / 1_000_000
