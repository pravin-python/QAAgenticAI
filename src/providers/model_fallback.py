from __future__ import annotations

"""
Fall back to the next listed model when the configured one is retired (HTTP 410 Gone, or a 404 "model / function not found").

Why: the committed providers.yaml named meta/llama-3.3-70b-instruct, which NVIDIA retired (HTTP 410). On a machine with that
file every question failed while another machine answered with a different model. Now a retired model is skipped for the rest
of the process and the next model in `llm.models` answers; the answer footer names the model that actually answered
(`model_used`), so two machines can see why their answers differ.

Only "this model no longer exists" errors fall back. Rate limits, timeouts, context-length and auth errors are raised as before:
falling back on them would silently change the model for ordinary transient failures.

Transient errors (429 rate limit, timeouts, 5xx) are retried here, on the SAME model, instead of inside LiteLLM: LiteLLM's own
retry capped each wait at 10 s, ignored Retry-After, and its sleeps were invisible to the stage clock, so a rate-limited run
spent most of its time limit waiting (2026-12-09 logs). Here every back-off sleep (and every wait of the optional request
throttle QA_LLM_RPM) is reported to the wait meter of the current run (`use_wait_meter`), which a stage `Deadline` subtracts
from its active time. `bound_model` sets LiteLLM's num_retries to 0 for these models so retries are not stacked.

A provider that rejects the `seed` parameter (factual_generate_config sends QA_LLM_SEED) gets the request once more without it,
and, once that request is answered, the seed is left out for that model for the rest of the process.

Every FallbackLiteLlm request has a bounded timeout (`request_timeout`, QA_LLM_REQUEST_TIMEOUT) unless the caller set one,
since timeouts are retried here.
"""

import asyncio
import contextvars
import email.utils
import logging
import os
import random
import re
import threading
import time
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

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
        _SEED_REJECTED.clear()
        _THROTTLES.clear()




# ----------------------------------------------------------------------------------------------------------------------
# wait accounting: rate-limit back-off and throttle waits are not work, so the stage clock must be able to subtract them
# ----------------------------------------------------------------------------------------------------------------------
class WaitTotal:
    """Process-wide sum of seconds spent waiting for the provider (back-off sleeps and throttle waits)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.seconds = 0.0
        self.waits = 0

    def add_wait(self, seconds: float) -> None:
        with self._lock:
            self.seconds += max(0.0, float(seconds))
            self.waits += 1


PROCESS_WAITS = WaitTotal()
# The meter of the run in progress (a stage Deadline, or anything with `add_wait(seconds)`). A contextvar, not a global: two
# runs in one process (designer and judge, tests) each see only their own waits. asyncio tasks inherit it when they start.
_METER: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("qa_llm_wait_meter", default=None)


def use_wait_meter(meter: Optional[Any]) -> contextvars.Token:
    """Report the waits of the code that runs from here on (in this context) to `meter.add_wait(seconds)`.
    Returns the token for `release_wait_meter`."""
    return _METER.set(meter)


def release_wait_meter(token: contextvars.Token) -> None:
    try:
        _METER.reset(token)
    except (ValueError, RuntimeError):  # a token from another context: nothing to undo here
        pass


def record_wait(seconds: float) -> None:
    """Count `seconds` of provider waiting: process-wide, and on the current run's meter if one is set."""
    if seconds <= 0:
        return
    PROCESS_WAITS.add_wait(seconds)
    meter = _METER.get()
    if meter is not None:
        try:
            meter.add_wait(seconds)
        except Exception:  # noqa: BLE001 - accounting must never break a model request
            pass


# ----------------------------------------------------------------------------------------------------------------------
# optional request throttle (QA_LLM_RPM): spaces requests out instead of running into 429s
# ----------------------------------------------------------------------------------------------------------------------
def _env_float(name: str, default: float, low: float = 0.0) -> float:
    try:
        return max(low, float(os.getenv(name, str(default)) or default))
    except ValueError:
        return default


class Throttle:
    """A token bucket (GCRA form) shared by every request to one API base in this process.

    `rpm` requests per minute on average, `burst` back-to-back requests allowed. `reserve()` books the next slot under a
    thread lock (each asyncio.run has its own loop, so an asyncio.Lock could not be shared) and returns how long the caller
    must sleep before sending. rpm <= 0 means no throttle."""

    def __init__(self, rpm: float, burst: int = 1, clock: Callable[[], float] = time.monotonic) -> None:
        self.rpm = float(rpm)
        self.burst = max(1, int(burst))
        self.clock = clock
        self._lock = threading.Lock()
        self._tat = 0.0  # theoretical arrival time of the next request

    def reserve(self) -> float:
        if self.rpm <= 0:
            return 0.0
        interval = 60.0 / self.rpm
        with self._lock:
            now = self.clock()
            tat = max(self._tat, now)
            delay = max(0.0, tat - (self.burst - 1) * interval - now)
            self._tat = tat + interval
        return delay


_THROTTLES: Dict[Tuple[str, float, int], Throttle] = {}


def throttle_for(key: str) -> Optional[Throttle]:
    """The process-wide throttle for `key` (the API base), from QA_LLM_RPM / QA_LLM_BURST; None when QA_LLM_RPM is 0 or unset."""
    rpm = _env_float("QA_LLM_RPM", 0.0)
    if rpm <= 0:
        return None
    burst = int(_env_float("QA_LLM_BURST", 1, 1))
    with _LOCK:
        th = _THROTTLES.get((key, rpm, burst))
        if th is None:
            th = _THROTTLES[(key, rpm, burst)] = Throttle(rpm, burst)
        return th


async def throttle_wait(key: str, sleep: Callable[[float], Any] = asyncio.sleep) -> float:
    """Sleep until the throttle allows the next request to `key`; the wait is recorded. Returns the seconds waited."""
    th = throttle_for(key)
    delay = th.reserve() if th is not None else 0.0
    if delay > 0:
        await sleep(delay)
        record_wait(delay)
    return delay


# ----------------------------------------------------------------------------------------------------------------------
# transient-error retry policy
# ----------------------------------------------------------------------------------------------------------------------
_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
_RETRY_NAMES = {"RateLimitError", "Timeout", "APITimeoutError", "APIConnectionError", "ServiceUnavailableError",
                "InternalServerError", "TimeoutError", "ReadTimeout", "ConnectTimeout", "RemoteProtocolError"}
_RETRY_TEXT = re.compile(r"\b429\b|rate.?limit|too many requests|timed? ?out|temporarily unavailable|overloaded", re.I)
_NOT_TRANSIENT = re.compile(r"context.?length|maximum context|invalid api key|unauthori[sz]ed|authentication|\b401\b|\b403\b", re.I)


def _status(exc: BaseException) -> Optional[int]:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def is_transient_error(exc: BaseException) -> bool:
    """A rate limit, timeout, connection drop or 5xx: worth the same request again after a pause. Context-length and auth
    errors are not (the same request fails the same way)."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    text = f"{type(exc).__name__}: {exc}"
    if _NOT_TRANSIENT.search(text):
        return False
    status = _status(exc)
    if status is not None:
        return status in _RETRY_STATUS
    return any(c.__name__ in _RETRY_NAMES for c in type(exc).__mro__) or bool(_RETRY_TEXT.search(text))


def _headers(exc: BaseException) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for src in (getattr(exc, "headers", None), getattr(getattr(exc, "response", None), "headers", None),
                getattr(exc, "litellm_response_headers", None)):
        try:
            for k, v in dict(src or {}).items():
                out.setdefault(str(k).lower(), str(v))
        except Exception:  # noqa: BLE001 - odd header objects are skipped
            continue
    return out


def retry_after_seconds(exc: BaseException, now: Optional[float] = None) -> Optional[float]:
    """Seconds the provider asked us to wait: Retry-After (seconds or HTTP date), retry-after-ms, or 'retry after N s' in
    the message. None when the provider said nothing."""
    h = _headers(exc)
    if h.get("retry-after-ms"):
        try:
            return max(0.0, float(h["retry-after-ms"]) / 1000.0)
        except ValueError:
            pass
    raw = h.get("retry-after")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            try:
                when = email.utils.parsedate_to_datetime(raw).timestamp()
                return max(0.0, when - (time.time() if now is None else now))
            except (TypeError, ValueError, IndexError, OverflowError):
                pass
    m = re.search(r"retry (?:after|in) (\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|sec|seconds?)?\b", str(exc), re.I)
    if m:
        value = float(m.group(1))
        return value / 1000.0 if (m.group(2) or "").lower().startswith("m") else value
    return None


def llm_retries() -> int:
    """Retries of one model request after a transient error (QA_LLM_RETRIES, default 8; same variable as before)."""
    return int(_env_float("QA_LLM_RETRIES", 8, 0))


def backoff_delay(attempt: int, retry_after: Optional[float] = None, rng: Optional[random.Random] = None) -> float:
    """Seconds to sleep before retry number `attempt` (0-based): Retry-After when the provider sent one (plus up to 1 s of
    jitter so parallel runs do not all come back at once), else exponential 2, 4, 8 ... s with +-20 % jitter. Capped at
    QA_LLM_RETRY_MAX_WAIT (default 120 s)."""
    rnd = (rng or random).random()
    cap = _env_float("QA_LLM_RETRY_MAX_WAIT", 120.0, 1.0)
    if retry_after is not None:
        return min(cap, retry_after + rnd)
    base = _env_float("QA_LLM_RETRY_BASE", 2.0, 0.01)
    return min(cap, base * (2 ** max(0, attempt)) * (0.8 + 0.4 * rnd))


# ----------------------------------------------------------------------------------------------------------------------
# seed: sent when QA_LLM_SEED is on; dropped (once, then for the process) when the provider rejects it
# ----------------------------------------------------------------------------------------------------------------------
_SEED_REJECTED: Dict[str, str] = {}  # model -> provider message
# The message must name `seed` next to a rejection word: a 400 about another parameter (or a validation error that echoes
# the request body, '"seed": 7' included) is not a seed rejection.
_REJECT_WORDS = (r"(?:unsupported|not supported|unrecognized|unrecognised|unknown|unexpected|not permitted|not allowed|"
                 r"extra_forbidden|extra (?:inputs|fields?)|does not support|doesn't support)")
_SEED_ERROR = re.compile(rf"{_REJECT_WORDS}[^\n]{{0,60}}\bseed\b|\bseed\b[^\n]{{0,60}}{_REJECT_WORDS}", re.I)


def is_seed_error(exc: BaseException) -> bool:
    """A 400 / 422 whose message says the `seed` parameter is not accepted."""
    status = _status(exc)
    bad = status == 400 or status == 422 or "BadRequest" in type(exc).__name__ or "UnprocessableEntity" in type(exc).__name__
    return bool(bad and _SEED_ERROR.search(str(exc)))


def seed_rejected(model: str) -> bool:
    with _LOCK:
        return model in _SEED_REJECTED


def _request_seed(llm_request: Any) -> Optional[int]:
    return getattr(getattr(llm_request, "config", None), "seed", None)


def _drop_seed(llm_request: Any) -> None:
    cfg = getattr(llm_request, "config", None)
    if cfg is not None and getattr(cfg, "seed", None) is not None:
        try:
            cfg.seed = None
        except Exception:  # noqa: BLE001 - a frozen config: nothing to drop
            pass


async def call_with_retries(factory: Callable[[], AsyncIterator[Any]], llm_request: Any, model: str, key: str = "",
                            retries: Optional[int] = None, sleep: Callable[[float], Any] = asyncio.sleep,
                            rng: Optional[random.Random] = None) -> AsyncIterator[Any]:
    """Run `factory()` (one model request) and yield its responses; on a transient error before anything was yielded, sleep
    and try again, up to `retries` times and QA_LLM_RETRY_TOTAL_WAIT (default 900 s) of sleeping in total. Every sleep, and
    the time of each failed transient attempt (e.g. a request timeout), is recorded with `record_wait`. A seed rejection
    gets one retry without the seed; the model is remembered as seedless (for the process) only once that retry got an
    answer, so a 400 about something else does not turn the seed off. Other errors are raised unchanged (the
    model-retired fallback is decided by the caller)."""
    retries = llm_retries() if retries is None else retries
    total_cap = _env_float("QA_LLM_RETRY_TOTAL_WAIT", 900.0, 0.0)
    attempt, slept, seed_retry_used = 0, 0.0, False
    seed_pending: Optional[str] = None  # the seed rejection message, until a seedless request gets an answer
    while True:
        if seed_rejected(model):
            _drop_seed(llm_request)
        await throttle_wait(key or model, sleep)
        yielded = False
        started = time.monotonic()
        try:
            async for resp in factory():
                if not yielded and seed_pending is not None:
                    with _LOCK:
                        _SEED_REJECTED[model] = seed_pending
                    logger.warning("Model %s rejected the seed parameter (%s); sending requests without it.", model,
                                   seed_pending[:160])
                    seed_pending = None
                yielded = True
                yield resp
            return
        except Exception as exc:  # noqa: BLE001 - sorted below; unknown errors re-raise
            if yielded:  # part of the answer was streamed: a retry would duplicate it
                raise
            if not seed_retry_used and _request_seed(llm_request) is not None and is_seed_error(exc):
                seed_pending = str(exc)[:200]
                _drop_seed(llm_request)
                seed_retry_used = True
                continue
            transient = is_transient_error(exc)
            if transient:  # a timed-out / refused request is provider time, not the run's work: the Deadline skips it
                record_wait(time.monotonic() - started)
            if attempt >= retries or not transient or slept >= total_cap:
                raise
            delay = min(backoff_delay(attempt, retry_after_seconds(exc), rng), max(0.0, total_cap - slept))
            logger.warning("Model %s: %s; retry %d of %d in %.1f s.", model, str(exc)[:160], attempt + 1, retries, delay)
            t0, done = time.monotonic(), False
            try:
                await sleep(delay)
                done = True
            finally:  # a cancelled sleep still counts for the part that was waited
                waited = delay if done else time.monotonic() - t0
                record_wait(waited)
                slept += waited
            attempt += 1


def request_timeout() -> float:
    """Seconds one model request may take when the caller set no timeout (QA_LLM_REQUEST_TIMEOUT, default 300). LiteLLM's
    own default is 6000 s; with timeouts retried here, a provider that accepts the connection and never answers would hold
    a question for up to (retries + 1) x 6000 s."""
    return _env_float("QA_LLM_REQUEST_TIMEOUT", 300.0, 10.0)


def fallback_lite_llm(fallback_models: List[str], **kwargs: Any) -> Any:
    """A google.adk LiteLlm that retries transient errors itself (see the module doc) and moves to the next model of
    `fallback_models` when the current one is retired.

    Because timeouts are retried, every request has a bounded timeout: the caller's `timeout`, else `request_timeout()`
    (bound_model may replace that default with the stage's own). LiteLLM's retries are off (num_retries 0) unless the
    caller asks for them, so the two retry layers do not multiply."""
    default_timeout = kwargs.get("timeout") is None
    if default_timeout:
        kwargs["timeout"] = request_timeout()
    kwargs.setdefault("num_retries", 0)
    from google.adk.models.lite_llm import LiteLlm
    from pydantic import PrivateAttr

    class FallbackLiteLlm(LiteLlm):
        _qa_fallbacks: List[str] = PrivateAttr(default_factory=list)
        _qa_owns_retries: bool = PrivateAttr(default=True)  # bound_model reads this and turns LiteLLM's num_retries off
        _qa_default_timeout: bool = PrivateAttr(default=False)  # the timeout is request_timeout(), not the caller's

        async def generate_content_async(self, llm_request: Any, stream: bool = False):  # type: ignore[override]
            configured = self.model
            candidates = [configured] + [m for m in self._qa_fallbacks if m != configured]
            parent = super().generate_content_async
            key = str(self._additional_args.get("api_base") or "") or configured
            if self._additional_args.get("timeout") is None:  # timeouts are retried: never wait LiteLLM's 6000 s
                self._additional_args["timeout"] = request_timeout()
                self._qa_default_timeout = True
            last_exc: Optional[BaseException] = None
            for i, model in enumerate(candidates):
                if is_gone(model) and i < len(candidates) - 1:
                    continue
                llm_request.model = model
                try:
                    async for resp in call_with_retries(lambda: parent(llm_request, stream=stream), llm_request, model, key):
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
    llm._qa_default_timeout = default_timeout
    return llm
