"""Price tables and token estimation.

Prices are USD per 1M tokens, (input, output). Local/self-hosted models are 0.0
because the cost there is GPU time, not tokens — the platform still records the
token counts so the two can be compared.
"""

from __future__ import annotations

from collections.abc import Mapping

PRICES: dict[str, tuple[float, float]] = {
    # hosted examples (edit freely; the point is that prices live in one place)
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    # self-hosted / local
    "local-small": (0.0, 0.0),
    "local-large": (0.0, 0.0),
    "local-embed": (0.0, 0.0),
}


def cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    table: Mapping[str, tuple[float, float]] | None = None,
) -> float:
    """Cost of one request. Unknown model -> 0.0 (never invent a price)."""
    prices = table if table is not None else PRICES
    inp, out = prices.get(model, (0.0, 0.0))
    return round(input_tokens / 1_000_000 * inp + output_tokens / 1_000_000 * out, 8)


def estimate_tokens(text: str) -> int:
    """Cheap, model-agnostic estimate. ~4 chars per token for mixed text.

    Deliberately crude: it exists to fail *early* on quota/context overruns, not
    to be exact. The authoritative count comes back from the provider.
    """
    if not text:
        return 0
    return max(1, len(text) // 4)
