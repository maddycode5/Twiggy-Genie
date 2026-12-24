"""Configurable token pricing and cost estimation for evaluation runs.

Prices are approximate USD per 1M tokens for reporting estimates only and can be
overridden via CLI flags when provider pricing changes.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPricing:
    input_per_1m_usd: float
    output_per_1m_usd: float
    basis: str


# Default public reference estimates (USD per 1M tokens).
MODEL_PRICING_USD_PER_1M: dict[str, ModelPricing] = {
    "gemini-2.5-flash": ModelPricing(
        input_per_1m_usd=0.30,
        output_per_1m_usd=2.50,
        basis="reference_estimate_gemini_2_5_flash",
    ),
    "gemini-2.5-flash-lite": ModelPricing(
        input_per_1m_usd=0.10,
        output_per_1m_usd=0.40,
        basis="reference_estimate_gemini_2_5_flash_lite",
    ),
    "gemini-2.5-pro": ModelPricing(
        input_per_1m_usd=1.25,
        output_per_1m_usd=10.00,
        basis="reference_estimate_gemini_2_5_pro",
    ),
    "llama-3.3-70b-versatile": ModelPricing(
        input_per_1m_usd=0.59,
        output_per_1m_usd=0.79,
        basis="reference_estimate_groq_llama_3_3_70b",
    ),
    "local-eval-adapter-v1": ModelPricing(
        input_per_1m_usd=0.0,
        output_per_1m_usd=0.0,
        basis="offline_local_adapter_zero_api_cost",
    ),
}


def estimate_cost_usd(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    override_input_per_1m: float | None = None,
    override_output_per_1m: float | None = None,
) -> tuple[float, str]:
    """Compute estimated USD cost for a turn or run from token counts."""
    if override_input_per_1m is not None or override_output_per_1m is not None:
        in_rate = override_input_per_1m if override_input_per_1m is not None else 0.0
        out_rate = override_output_per_1m if override_output_per_1m is not None else 0.0
        cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
        return round(cost, 8), "cli_override"

    pricing = MODEL_PRICING_USD_PER_1M.get(model)
    if pricing is None:
        return 0.0, "unknown_model_pricing"

    cost = (
        prompt_tokens * pricing.input_per_1m_usd
        + completion_tokens * pricing.output_per_1m_usd
    ) / 1_000_000.0
    return round(cost, 8), pricing.basis
