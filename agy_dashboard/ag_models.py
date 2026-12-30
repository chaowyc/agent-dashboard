"""Model family classification, channel auth mapping, and Vertex/AI Studio USD pricing helpers."""

from __future__ import annotations

import re
from functools import lru_cache


# Model family & relative cost weight (calibrated to Carbon 1x input token baseline).
# Standard LLM billing ratios: Uncached Input = 1.0x, Cache Read = 0.1x, Output/Thinking = 5.0x.
INPUT_WEIGHT = 1.0
CACHE_READ_WEIGHT = 0.10
OUTPUT_WEIGHT = 5.0
USD_TO_HKD_RATE = 7.78


@lru_cache(maxsize=256)
def classify_model(model_name: str) -> tuple[str, float]:
    """Return (quota_group, tier_multiplier) for a model ID."""
    m = (model_name or "").lower()
    if any(k in m for k in ("claude", "gpt", "o1", "o3", "o4", "sonnet", "opus", "haiku")):
        group = "claude_gpt"
        if "opus" in m:
            mult = 4.5
        elif "haiku" in m:
            mult = 0.4
        else:
            mult = 1.5  # sonnet / gpt flagship
        if "xhigh" in m or "max" in m:
            mult *= 1.15
        return group, mult

    # Default: Gemini / Orchestrator pool (calibrated to Carbon/Argon = 1.00x = $4/$20 per 1M)
    group = "gemini"
    if "flash-lite" in m or "lite" in m:
        mult = 0.07
    elif "flash" in m:
        mult = 0.19 if any(k in m for k in ("3.7", "3-7", "3.8", "3-8")) else 0.15
    elif "hydrogen" in m:
        mult = 0.375
    elif "neon" in m:
        mult = 0.75
    elif "argon" in m or "carbon" in m:
        mult = 1.00
    elif "pro" in m:
        mult = 0.50 if any(k in m for k in ("gemini-3", "3.1", "3-pro")) else 0.35
    elif "unspecified" in m:
        mult = 0.375
    else:
        mult = 1.00
    return group, mult


def weighted_equiv(model: str, in_tok: int, cache_tok: int, out_tok: int) -> float:
    """Compute cost-weighted token equivalent in Carbon-Input units."""
    _, mult = classify_model(model)
    return mult * (
        in_tok * INPUT_WEIGHT
        + cache_tok * CACHE_READ_WEIGHT
        + out_tok * OUTPUT_WEIGHT
    )


@lru_cache(maxsize=256)
def _vertex_rates_usd(model_name: str, prompt_gt_200k: bool) -> tuple[float, float, float]:
    m = (model_name or "").lower()
    if "opus" in m:
        if any(k in m for k in ("5-5", "5.5", "opus-5", "5-0", "5.0")):
            # Claude Opus 5.5 ($4.00 / $0.20 cache read / $20.00 out)
            return 4.00, 0.20, 20.00
        if any(k in m for k in ("4-5", "4.5", "4-6", "4.6")):
            return 5.00, 0.50, 25.00
        return 15.00, 1.50, 75.00
    if "sonnet" in m:
        if any(k in m for k in ("5-5", "5.5", "sonnet-5")):
            # Claude Sonnet 5.5 ($2.00 / $0.10 cache read / $10.00 out)
            return 2.00, 0.10, 10.00
        if prompt_gt_200k and "sonnet-4" in m:
            return 6.00, 0.60, 22.50
        return 3.00, 0.30, 15.00
    if "haiku" in m:
        if any(k in m for k in ("5-5", "5.5", "4-5", "4.5")):
            return 1.00, 0.10, 5.00
        return 0.80, 0.08, 4.00
    if "argon" in m or "carbon" in m:
        return 4.00, 0.20, 20.00
    if "neon" in m:
        return 3.00, 0.15, 15.00
    if "hydrogen" in m:
        return 1.50, 0.075, 7.50
    if "flash-lite" in m or "lite" in m:
        if "3.1" in m or "3-1" in m:
            return 0.25, 0.025, 1.50
        return 0.10, 0.01, 0.40
    if "flash" in m:
        if any(k in m for k in ("3.7", "3-7", "3.8", "3-8")):
            return 0.75, 0.075, 3.75
        if "gemini-3" in m:
            return 0.50, 0.05, 3.00
        return 0.30, 0.03, 2.50
    if "pro" in m and any(k in m for k in ("gemini-3", "3.1", "3-pro")):
        if prompt_gt_200k:
            return 4.00, 0.40, 18.00
        return 2.00, 0.20, 12.00
    if "pro" in m:
        if prompt_gt_200k:
            return 2.50, 0.25, 15.00
        return 1.25, 0.125, 10.00
    if "gemini" in m and "unspecified" in m:
        return 1.50, 0.075, 7.50
    return 0.30, 0.03, 2.50


def estimate_vertex_cost_usd(model_name: str, in_tok: int, cache_tok: int, out_tok: int) -> float:
    """Estimate USD API cost using standard Vertex AI / Anthropic per-1M pricing (2026-12)."""
    r_in, r_cache, r_out = _vertex_rates_usd(model_name, (in_tok + cache_tok) > 200_000)
    return (in_tok * r_in + cache_tok * r_cache + out_tok * r_out) / 1_000_000.0


estimate_api_cost_usd = estimate_vertex_cost_usd


_AISTUDIO_CUSTOM_MODEL_RE = re.compile(
    r"^(?:gemini-api:)(?:.*?/models/(.+)|(?:.*/)?([^/]+))$",
    re.IGNORECASE,
)
_AISTUDIO_AUTH_METHODS = frozenset(
    {
        "gemini_api_key",
        "gemini-api-key",
        "gemini_api",
        "gemini-api",
        "api_key",
        "api-key",
        "aistudio",
    }
)


@lru_cache(maxsize=256)
def is_aistudio_auth_method(auth_method: str) -> bool:
    """Return True if an AGY CLI authMethod identifies Google AI Studio API Key auth."""
    return (auth_method or "").strip().lower() in _AISTUDIO_AUTH_METHODS


@lru_cache(maxsize=256)
def provider_from_auth_method(auth_method: str) -> str:
    """Map AGY CLI authMethod string to canonical channel ('subscription' | 'vertex' | 'aistudio')."""
    m = (auth_method or "").strip().lower()
    if m == "adc":
        return "vertex"
    if is_aistudio_auth_method(m):
        return "aistudio"
    return "subscription"


@lru_cache(maxsize=256)
def is_aistudio_custom_model(model_name: str) -> bool:
    """Detect AGY CLI `gemini-api:` custom model specs targeting Gemini Developer API."""
    return bool(_AISTUDIO_CUSTOM_MODEL_RE.match((model_name or "").strip()))


@lru_cache(maxsize=256)
def normalize_aistudio_model_name(model_name: str) -> str:
    """Strip `gemini-api:...` endpoint wrapper to canonical Gemini model ID."""
    raw = (model_name or "").strip()
    m = _AISTUDIO_CUSTOM_MODEL_RE.match(raw)
    if not m:
        return raw
    return (m.group(1) or m.group(2) or raw).strip()


@lru_cache(maxsize=256)
def _aistudio_rates_usd(
    model_name: str, prompt_gt_200k: bool
) -> tuple[float, float, float]:
    m = normalize_aistudio_model_name(model_name).lower()
    if "argon" in m or "carbon" in m:
        return 4.00, 0.20, 20.00
    if "neon" in m:
        return 3.00, 0.15, 15.00
    if "hydrogen" in m:
        return 1.50, 0.075, 7.50
    if "flash-lite" in m or "lite" in m:
        if "3.1" in m or "3-1" in m:
            return 0.25, 0.025, 1.50
        return 0.10, 0.01, 0.40
    if "flash" in m:
        if any(k in m for k in ("3.7", "3-7", "3.8", "3-8")):
            return 0.75, 0.075, 3.75
        if any(k in m for k in ("gemini-3", "3.1", "3-1", "3.5", "3-5")):
            return 0.50, 0.05, 3.00
        return 0.30, 0.03, 2.50
    if "pro" in m:
        if any(k in m for k in ("gemini-3", "3.1", "3-1", "3-pro")):
            if prompt_gt_200k:
                return 4.00, 0.40, 18.00
            return 2.00, 0.20, 12.00
        if prompt_gt_200k:
            return 2.50, 0.25, 15.00
        return 1.25, 0.125, 10.00
    if "gemini" in m and "unspecified" in m:
        return 1.50, 0.075, 7.50
    return 0.30, 0.03, 2.50


def aistudio_model_rates_usd(
    model_name: str, prompt_total: int = 0
) -> tuple[float, float, float]:
    """Return Gemini Developer API (Google AI Studio) Paid Tier USD per-1M rates."""
    return _aistudio_rates_usd(model_name, prompt_total > 200_000)


def estimate_aistudio_cost_usd(
    model_name: str, in_tok: int, cache_tok: int, out_tok: int
) -> float:
    """Estimate Google AI Studio (Gemini Developer API) Paid Tier USD cost."""
    r_in, r_cache, r_out = aistudio_model_rates_usd(
        model_name, prompt_total=in_tok + cache_tok
    )
    return (in_tok * r_in + cache_tok * r_cache + out_tok * r_out) / 1_000_000.0
