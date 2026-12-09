from __future__ import annotations

"""
Fall back to the next listed model when the configured one is retired (HTTP 410 Gone, or a 404 "model / function not found").

Why: the committed providers.yaml named meta/llama-3.3-70b-instruct, which NVIDIA retired (HTTP 410). On a machine with that
file every question failed while another machine answered with a different model. Now a retired model is skipped for the rest
of the process and the next model in `llm.models` answers; the answer footer names the model that actually answered
(`model_used`), so two machines can see why their answers differ.

Only "this model no longer exists" errors fall back. Rate limits, timeouts, context-length and auth errors are raised as before:
falling back on them would silently change the model for ordinary transient failures.
"""

import logging
import re
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_GONE: Dict[str, str] = {}  # retired model -> reason
_USED: Dict[str, str] = {}  # configured model -> model that answered instead

_NOT_FOUND = re.compile(r"(model|function)[^\n]{0,80}(not found|does not exist|is not available|retired|deprecated|end of life)", re.I)


def is_gone_error(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc)
    if status == 410 or re.search(r"\b410\b", text) and re.search(r"gone|end of life|retired|deprecated|no longer", text, re.I):
        return True
    return (status == 404 or re.search(r"\b404\b", text) is not None) and bool(_NOT_FOUND.search(text))


def mark_gone(model: str, reason: str) -> None:
    with _LOCK:
        _GONE[model] = reason[:200]


def is_gone(model: str) -> bool:
    with _LOCK:
        return model in _GONE


def model_used(configured: str) -> str:
    """The model that actually answers for `configured` (itself unless it was retired and a fallback took over)."""
    with _LOCK:
        return _USED.get(configured) or _USED.get(f"openai/{configured}") or configured


def fallback_report() -> Dict[str, Any]:
    with _LOCK:
        return {"retired": dict(_GONE), "replaced_by": dict(_USED)}


def reset() -> None:
    with _LOCK:
        _GONE.clear()
        _USED.clear()


def fallback_lite_llm(fallback_models: List[str], **kwargs: Any) -> Any:
    """A google.adk LiteLlm that retries the request on the next model of `fallback_models` when the current one is retired."""
    from google.adk.models.lite_llm import LiteLlm
    from pydantic import PrivateAttr

    class FallbackLiteLlm(LiteLlm):
        _qa_fallbacks: List[str] = PrivateAttr(default_factory=list)

        async def generate_content_async(self, llm_request: Any, stream: bool = False):  # type: ignore[override]
            configured = self.model
            candidates = [configured] + [m for m in self._qa_fallbacks if m != configured]
            last_exc: Optional[BaseException] = None
            for i, model in enumerate(candidates):
                if is_gone(model) and i < len(candidates) - 1:
                    continue
                llm_request.model = model
                try:
                    async for resp in super().generate_content_async(llm_request, stream=stream):
                        yield resp
                except Exception as exc:  # noqa: BLE001 - only "model retired" errors fall through, the rest re-raise
                    if not is_gone_error(exc):
                        raise
                    mark_gone(model, str(exc))
                    last_exc = exc
                    logger.warning("Model %s is retired (%s); trying the next listed model.", model, str(exc)[:160])
                    continue
                if model != configured:
                    with _LOCK:
                        _USED[configured] = model
                return
            if last_exc is not None:
                raise last_exc

    llm = FallbackLiteLlm(**kwargs)
    llm._qa_fallbacks = list(fallback_models)
    return llm
