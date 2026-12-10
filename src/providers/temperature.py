from __future__ import annotations

"""
Temperature policy (Phase 5A item 1).

Factual Q&A, code analysis and verification must be as repeatable as the provider allows, so they always run at
temperature 0.0. `providers.yaml` keeps 0.1 as the default for generative work (wiki summaries and similar); this module
is the one place that says which calls are factual.

  * `FACTUAL_TEMPERATURE` is a constant, not a setting: a deployment cannot raise it by accident.
  * `factual_generate_config()` is what the ADK agents (Q&A, specialists, synthesizer, teacher) pass as
    `generate_content_config`.
  * `factual_complete()` forces 0.0 on a direct LLM client call (judge, critic, rewrite, HyDE).

Temperature 0.0 reduces run-to-run variation; it does not make a model deterministic or correct. Nothing here is a
measured quality gain.
"""

import os
from typing import Any, Optional

FACTUAL_TEMPERATURE = 0.0
DEFAULT_SEED = 7


def factual_seed() -> Optional[int]:
    """The sampling seed for ADK agents: QA_LLM_SEED (default 7); 'off' / 'none' / '' disables it.

    Why: temperature 0 alone still let runs of the same input differ; a fixed seed removes the sampling part of that
    variation where the provider honours it (ADK maps GenerateContentConfig.seed to LiteLLM's `seed`). A provider that
    rejects the parameter gets the request again without it (src/providers/model_fallback.py), so it is safe to send."""
    raw = os.getenv("QA_LLM_SEED")
    if raw is None:
        return DEFAULT_SEED
    raw = raw.strip().lower()
    if raw in {"", "off", "none", "no", "false", "disabled"}:
        return None
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_SEED


def factual_generate_config(**extra: Any) -> Any:
    """`google.genai.types.GenerateContentConfig` with temperature locked to 0.0 and the factual seed (None if the SDK is
    missing). A caller's own `seed=` wins."""
    try:
        from google.genai import types

        if "seed" not in extra:
            seed = factual_seed()
            if seed is not None:
                extra["seed"] = seed
        return types.GenerateContentConfig(temperature=FACTUAL_TEMPERATURE, **extra)
    except Exception:
        return None


def factual_complete(client: Any, prompt: str, system_prompt: Optional[str] = None, max_tokens: Optional[int] = None) -> str:
    """Direct LLM call at the locked factual temperature. Any caller-side temperature is deliberately not accepted."""
    kwargs: dict = {"temperature": FACTUAL_TEMPERATURE}
    if system_prompt is not None:
        kwargs["system_prompt"] = system_prompt
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    return client.complete(prompt, **kwargs)
