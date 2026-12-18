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

Requests are streamed (QA_LLM_STREAM, default on) even when the caller asked for one whole answer: the caller still gets only
the final, complete responses (the partial chunks are dropped here), but bytes keep flowing while the model works. Why: a
non-streamed request to a reasoning model (nemotron-3.5-super with thinking on) sends nothing until the whole answer is ready;
the NVIDIA gateway closed such silent connections after 340 s, every time, so the designer failed with "Connection error"
on all 6 identical attempts (2026-12-14). With streaming the request timeout is the longest silence between chunks, not the
whole answer. A stream that ends without a finish reason (cut off) is retried like a dropped connection.

An answer that loops (LiteLLM: "The model is repeating the same chunk = aaaaaaaa") is a model failure, not a timeout or an
overload: at temperature 0 with a fixed seed the identical request loops the same way every time, so such a request is re-asked
(QA_LLM_REPEAT_RETRIES, default 3) with a new seed and a higher temperature, and without thinking from the second re-ask.

A request that failed only after a long time (QA_LLM_LONG_ATTEMPT, default 120 s: a dropped connection or a timeout, not a
quick 5xx) is not simply sent again, since the same request tends to fail the same way. If the model's thinking can be
switched off (providers.yaml testgen_stages.<stage>.thinking: true), the next attempt goes without thinking, and once such
an attempt is answered the model stays without thinking for the rest of the process. Otherwise only QA_LLM_LONG_RETRIES
(default 1) more identical attempts are made before the error is raised.
"""

import asyncio
import contextlib
import contextvars
import email.utils
import logging
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

try:
    import litellm as _litellm
    if os.getenv("QA_LLM_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}:
        _litellm.turn_on_debug()
except Exception:  # noqa: BLE001 - never break the import
    pass

_LOCK = threading.Lock()
_GONE: Dict[str, str] = {}  # retired model -> reason
_USED: Dict[str, str] = {}  # configured model -> model that answered instead
_DEGRADED: Dict[str, str] = {}  # model -> what was turned off after long dropped requests ("thinking off")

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
        return {"retired": dict(_GONE), "replaced_by": dict(_USED), "degraded": dict(_DEGRADED)}


def reset() -> None:
    with _LOCK:
        _GONE.clear()
        _USED.clear()
        _SEED_REJECTED.clear()
        _THROTTLES.clear()
        _DEGRADED.clear()




# ----------------------------------------------------------------------------------------------------------------------
# wait accounting: rate-limit back-off and throttle waits are not work, so the stage clock must be able to subtract them
# ----------------------------------------------------------------------------------------------------------------------
class WaitTotal:
    """Process-wide sum of seconds spent waiting for the provider (back-off sleeps and throttle waits)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.seconds = 0.0
        self.waits = 0
        self.by_kind: Dict[str, float] = {}  # seconds per kind: "failed_attempt", "backoff", "throttle"

    def add_wait(self, seconds: float, kind: str = "") -> None:
        with self._lock:
            self.seconds += max(0.0, float(seconds))
            self.waits += 1
            if kind:
                self.by_kind[kind] = self.by_kind.get(kind, 0.0) + max(0.0, float(seconds))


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


def record_wait(seconds: float, kind: str = "") -> None:
    """Count `seconds` of provider waiting: process-wide, and on the current run's meter if one is set. `kind` says why
    (failed_attempt: a request that timed out or lost its connection; backoff: the sleep before a retry; throttle:
    QA_LLM_RPM spacing), so the stage summary can show where the waiting went."""
    if seconds <= 0:
        return
    PROCESS_WAITS.add_wait(seconds, kind)
    meter = _METER.get()
    if meter is not None:
        try:
            try:
                meter.add_wait(seconds, kind)
            except TypeError:  # a meter that only knows add_wait(seconds)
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
        record_wait(delay, "throttle")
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


_RATELIMIT_TEXT = re.compile(r"\b429\b|rate.?limit|too many requests|quota", re.I)
_RATELIMIT_NAMES = {"RateLimitError"}


def is_rate_limit_error(exc: BaseException) -> bool:
    """True when the error is specifically a rate limit (429 / quota), not a generic timeout or 5xx.
    Used to choose a longer backoff: NVIDIA NIM's free tier allows ~5 RPM, so the minimum safe
    spacing between retries is 12 s (60 s / 5). A timeout that is NOT a 429 uses the shorter base."""
    status = _status(exc)
    if status == 429:
        return True
    text = f"{type(exc).__name__}: {exc}"
    return any(c.__name__ in _RATELIMIT_NAMES for c in type(exc).__mro__) or bool(_RATELIMIT_TEXT.search(text))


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
    """Retries of one model request after a transient error (QA_LLM_RETRIES, default 5)."""
    return int(_env_float("QA_LLM_RETRIES", 5, 0))


def stream_requests() -> bool:
    """Stream every request, even when the caller wants one whole answer (QA_LLM_STREAM, default on; 0 turns it off)."""
    return os.getenv("QA_LLM_STREAM", "1").strip().lower() not in {"0", "false", "no", "off"}


def long_attempt_seconds() -> float:
    """A transient failure that came after this many seconds (QA_LLM_LONG_ATTEMPT, default 120) is a long failure: a
    dropped connection or a timeout on a slow request, which the identical request tends to repeat."""
    return _env_float("QA_LLM_LONG_ATTEMPT", 120.0, 0.01)


def long_retries() -> int:
    """Identical attempts allowed after long failures, once nothing is left to switch off (QA_LLM_LONG_RETRIES, default 1)."""
    return int(_env_float("QA_LLM_LONG_RETRIES", 1, 0))


_REPETITION = re.compile(r"repeating the same chunk|repeating the same (?:text|token|content)", re.I)


def is_repetition_error(exc: BaseException) -> bool:
    """LiteLLM cut the stream because the model looped on one chunk (`The model is repeating the same chunk = aaaaaaaa`)."""
    return bool(_REPETITION.search(f"{type(exc).__name__}: {exc}"))


def repetition_retries() -> int:
    """Re-asks of a request whose answer looped (QA_LLM_REPEAT_RETRIES, default 3), each with changed sampling."""
    return int(_env_float("QA_LLM_REPEAT_RETRIES", 3, 0))


def is_degraded(model: str) -> bool:
    with _LOCK:
        return model in _DEGRADED


class StreamCutOff(ConnectionError):
    """A streamed answer that ended without a finish reason: the connection was closed before the model finished."""


_CUT_OFF = re.compile(r"stream ended without a finish reason|stream carrying them most likely ended early", re.I)


async def final_responses(responses: AsyncIterator[Any]) -> AsyncIterator[Any]:
    """The complete responses of a streamed request, as a non-streamed request would give them: partial chunks are dropped,
    and an answer the stream cut off raises StreamCutOff (a ConnectionError, so it is retried)."""
    async for resp in responses:
        if getattr(resp, "partial", False):
            continue
        if _CUT_OFF.search(str(getattr(resp, "error_message", "") or "")):
            raise StreamCutOff(f"Connection closed before the answer was complete: {resp.error_message}")
        yield resp


# Per-stage model overrides -----------------------------------------------------------------------
# Configure in providers.yaml under `testgen_stages:`.
# Resolution order: CLI --provider/--model flag > providers.yaml testgen_stages > registry default.

_STAGE_YAML_CACHE: Optional[Dict[str, Any]] = None
_STAGE_YAML_LOCK = threading.Lock()


def _load_stage_yaml() -> Dict[str, Any]:
    """Lazy-load testgen_stages from providers.yaml (cached for the process lifetime)."""
    global _STAGE_YAML_CACHE
    with _STAGE_YAML_LOCK:
        if _STAGE_YAML_CACHE is not None:
            return _STAGE_YAML_CACHE
        try:
            import yaml
            root = Path(__file__).parent.parent.parent
            cfg = yaml.safe_load((root / "providers.yaml").read_text(encoding="utf-8")) or {}
            _STAGE_YAML_CACHE = {k: v or {} for k, v in (cfg.get("testgen_stages") or {}).items()}
        except Exception:  # noqa: BLE001 - missing or malformed file: fall back to registry default
            _STAGE_YAML_CACHE = {}
        return _STAGE_YAML_CACHE


def stage_provider(stage: str, override_provider: Optional[str] = None) -> Optional[str]:
    """Provider for *stage*: CLI override > providers.yaml testgen_stages > None (registry default)."""
    if override_provider:
        return override_provider
    return _load_stage_yaml().get(stage, {}).get("provider") or None


def stage_model(stage: str, override_model: Optional[str] = None) -> Optional[str]:
    """Model for *stage*: CLI override > providers.yaml testgen_stages > None (registry default)."""
    if override_model:
        return override_model
    return _load_stage_yaml().get(stage, {}).get("model") or None


def stage_thinking(stage: str) -> Optional[bool]:
    """`thinking:` of *stage* in providers.yaml testgen_stages (False turns a reasoning model's thinking off); None if unset."""
    v = _load_stage_yaml().get(stage, {}).get("thinking")
    return v if isinstance(v, bool) else None


def stage_max_output_tokens(stage: Optional[str]) -> int:
    """Most tokens one answer of *stage* may generate (thinking included): providers.yaml testgen_stages.<stage>.
    max_output_tokens > QA_LLM_MAX_OUTPUT_TOKENS > 65536; 0 = the provider's own limit. Without a cap a reasoning model
    caught in a loop generates until the provider's ceiling (seen live: the designer's answer and its repair turn each ran
    to 131,072 tokens, 34 minutes, and neither was JSON); a good designer answer is 20-30k."""
    v = _load_stage_yaml().get(stage, {}).get("max_output_tokens") if stage else None
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return v
    return int(_env_float("QA_LLM_MAX_OUTPUT_TOKENS", 65536, 0))


_NO_THINKING: "contextvars.ContextVar[bool]" = contextvars.ContextVar("qa_no_thinking", default=False)


@contextlib.contextmanager
def no_thinking() -> Iterator[None]:
    """Requests made inside go without thinking when the stage's model allows switching it off (testgen_stages.<stage>.
    thinking: true): for a turn that only reformats (a JSON repair), where thinking adds time and the risk of a loop."""
    token = _NO_THINKING.set(True)
    try:
        yield
    finally:
        _NO_THINKING.reset(token)


def backoff_delay(attempt: int, retry_after: Optional[float] = None, rate_limited: bool = False,
                  rng: Optional[random.Random] = None) -> float:
    """Seconds to sleep before retry number `attempt` (0-based).

    - Retry-After header present → use it (+ up to 1 s jitter so parallel runs don't all fire at once).
    - Rate-limit error (429 / quota) → exponential from QA_LLM_RATELIMIT_WAIT (default 12 s, one slot
      at NVIDIA's 5 RPM free tier): 12, 24, 48, 96, 120 s. Override if your plan allows more.
    - Other transient error (timeout, 5xx) → exponential from QA_LLM_RETRY_BASE (default 2 s): 2, 4, 8 …
    All are capped at QA_LLM_RETRY_MAX_WAIT (default 120 s)."""
    rnd = (rng or random).random()
    cap = _env_float("QA_LLM_RETRY_MAX_WAIT", 120.0, 1.0)
    if retry_after is not None:
        return min(cap, retry_after + rnd)
    if rate_limited:
        base = _env_float("QA_LLM_RATELIMIT_WAIT", 12.0, 1.0)
    else:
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
                            rng: Optional[random.Random] = None,
                            degrade: Optional[Callable[[], Optional[str]]] = None,
                            vary: Optional[Callable[[int], Optional[str]]] = None) -> AsyncIterator[Any]:
    """Run `factory()` (one model request) and yield its responses; on a transient error before anything was yielded, sleep
    and try again, up to `retries` times and QA_LLM_RETRY_TOTAL_WAIT (default 900 s) of sleeping in total. Every sleep, and
    the time of each failed transient attempt (e.g. a request timeout), is recorded with `record_wait`. A seed rejection
    gets one retry without the seed; the model is remembered as seedless (for the process) only once that retry got an
    answer, so a 400 about something else does not turn the seed off. Other errors are raised unchanged (the
    model-retired fallback is decided by the caller).

    A long failure (a transient error after `long_attempt_seconds()`, other than a rate limit) is not resent as it was:
    `degrade()` is called once to make the request lighter (it returns what it turned off, e.g. "thinking off", or None when
    nothing can be). Once a lightened request is answered, the model is remembered as degraded for the process. When nothing
    could be lightened, at most `long_retries()` identical attempts follow long failures.

    A looping answer (`is_repetition_error`: the model wrote one chunk over and over until LiteLLM cut it) is not resent as it
    was either: at temperature 0 with a fixed seed the identical request loops identically (4 of 4 attempts, 2026-12-15).
    `vary(n)` changes the sampling for re-ask number n (new seed, higher temperature; from the second re-ask also without
    thinking) and returns what it changed, or None when it cannot. At most `repetition_retries()` re-asks are made; the
    change is for this request only (nothing is remembered for the process)."""
    retries = llm_retries() if retries is None else retries
    total_cap = _env_float("QA_LLM_RETRY_TOTAL_WAIT", 900.0, 0.0)
    attempt, slept, seed_retry_used = 0, 0.0, False
    seed_pending: Optional[str] = None  # the seed rejection message, until a seedless request gets an answer
    degraded: Optional[str] = None  # what degrade() turned off, until a lightened request gets an answer
    degrade_tried, long_identical, loops = False, 0, 0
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
                if not yielded and degraded is not None:
                    with _LOCK:
                        _DEGRADED[model] = degraded
                    logger.warning("Model %s answered with %s after a long dropped request; it keeps %s for the rest of "
                                   "this run.", model, degraded, degraded)
                    degraded = None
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
            failed_s = time.monotonic() - started
            if is_repetition_error(exc):
                record_wait(failed_s, "failed_attempt")
                loops += 1
                changed = None
                if loops <= repetition_retries() and attempt < retries:
                    try:
                        changed = vary(loops) if vary is not None else None
                    except Exception:  # noqa: BLE001 - a failed change just leaves the request as it was
                        changed = None
                if not changed:
                    logger.warning("Model %s: the answer looped (%s) after %.1f s and the request cannot be changed any "
                                   "more (re-ask %d of QA_LLM_REPEAT_RETRIES=%d); giving up instead of sending the same "
                                   "request again.", model, str(exc)[:120], failed_s, loops, repetition_retries())
                    raise
                logger.warning("Model %s: the answer looped (%s, the failed attempt took %.1f s); asking again with %s.",
                               model, str(exc)[:120], failed_s, changed)
                attempt += 1
                continue
            if transient:  # a timed-out / refused request is provider time, not the run's work: the Deadline skips it
                record_wait(failed_s, "failed_attempt")
            if attempt >= retries or not transient or slept >= total_cap:
                raise
            rl = is_rate_limit_error(exc)
            if not rl and failed_s >= long_attempt_seconds():
                # The same request would most likely be dropped again after the same wait: lighten it, else stop soon.
                lightened = None
                if not degrade_tried and degrade is not None:
                    degrade_tried = True
                    try:
                        lightened = degrade()
                    except Exception:  # noqa: BLE001 - a failed switch just leaves the request as it was
                        lightened = None
                if lightened:
                    degraded = lightened
                    logger.warning("Model %s: %s (the failed attempt took %.1f s); sending it again with %s instead of "
                                   "the same request.", model, str(exc)[:160], failed_s, lightened)
                    attempt += 1
                    continue
                long_identical += 1
                if long_identical > long_retries():
                    logger.warning("Model %s: %s after %.1f s again; not sending the same request once more "
                                   "(QA_LLM_LONG_RETRIES=%d).", model, str(exc)[:160], failed_s, long_retries())
                    raise
            delay = min(backoff_delay(attempt, retry_after_seconds(exc), rate_limited=rl, rng=rng),
                        max(0.0, total_cap - slept))
            kind = "rate-limited" if rl else "transient"
            logger.warning("Model %s: %s (%s, the failed attempt took %.1f s); retry %d of %d in %.1f s.", model,
                           str(exc)[:160], kind, failed_s, attempt + 1, retries, delay)
            t0, done = time.monotonic(), False
            try:
                await sleep(delay)
                done = True
            finally:  # a cancelled sleep still counts for the part that was waited
                waited = delay if done else time.monotonic() - t0
                record_wait(waited, "backoff")
                slept += waited
            attempt += 1


def request_timeout() -> float:
    """Seconds one model request may take when the caller set no timeout (QA_LLM_REQUEST_TIMEOUT, default 400).
    Raised from 60 s because the 120B model on the NVIDIA free tier needs minutes for large prompts. The cost: NIM hangs
    for the full timeout when it is overloaded instead of returning 429, so a hung request now waits 400 s before the retry.
    Lower QA_LLM_REQUEST_TIMEOUT if you prefer fast retries."""
    return _env_float("QA_LLM_REQUEST_TIMEOUT", 400.0, 10.0)


def _record_response_tokens(resp: Any) -> None:
    """Extract token counts from an ADK LlmResponse and push to the active stage tally.

    ADK fills response.usage_metadata (GenerateContentResponseUsageMetadata) with
    prompt_token_count / candidates_token_count when streaming with include_usage=True.
    This bridges the gap between LiteLLM's callback (which may see 0s from NVIDIA NIM)
    and the actual counts ADK already has.
    """
    try:
        usage = getattr(resp, "usage_metadata", None)
        if usage is None:
            return
        inp = int(getattr(usage, "prompt_token_count", 0) or 0)
        out = int(getattr(usage, "candidates_token_count", 0) or 0)
        if inp == 0 and out == 0:
            return
        try:
            from src.qa_gen.agentic.run_log import push_tokens
            push_tokens(inp, out)
        except Exception:  # noqa: BLE001 - never break a model call
            pass
    except Exception:  # noqa: BLE001
        pass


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
    if _env_float("QA_LLM_FRESH_CONNECTION", 1.0, 0.0):
        # NVIDIA closes idle connections; reusing one hangs until the request timeout and ends as "Connection error".
        # "Connection: close" gives every request a new connection (about 0.1 s of TLS) and removes that failure.
        kwargs["extra_headers"] = {"Connection": "close", **(kwargs.get("extra_headers") or {})}
    from google.adk.models.lite_llm import LiteLlm
    from pydantic import PrivateAttr

    class FallbackLiteLlm(LiteLlm):
        _qa_fallbacks: List[str] = PrivateAttr(default_factory=list)
        _qa_owns_retries: bool = PrivateAttr(default=True)  # bound_model reads this and turns LiteLLM's num_retries off
        _qa_default_timeout: bool = PrivateAttr(default=False)  # the timeout is request_timeout(), not the caller's
        # Thinking can be switched off per request (chat_template_kwargs.enable_thinking, as providers.yaml
        # testgen_stages.<stage>.thinking does); bound_model sets it for a stage configured with `thinking: true`.
        _qa_thinking_switch: bool = PrivateAttr(default=False)

        def _qa_thinking_off(self, llm_request: Any) -> Optional[str]:
            """Send this request without thinking; returns "thinking off", or None when it cannot be switched off here."""
            if not self._qa_thinking_switch:
                return None
            cfg = getattr(llm_request, "config", None)
            if cfg is None:
                return None
            from google.genai import types

            opts = cfg.http_options or types.HttpOptions()
            # http_options.extra_body replaces the model's extra_body in the request, so carry the model's over.
            body = {**(self._additional_args.get("extra_body") or {}), **(opts.extra_body or {})}
            body["chat_template_kwargs"] = {**(body.get("chat_template_kwargs") or {}), "enable_thinking": False}
            opts.extra_body = body
            cfg.http_options = opts
            return "thinking off"

        def _qa_vary(self, llm_request: Any, n: int) -> Optional[str]:
            """Change the sampling of a request whose answer looped: a new seed and a temperature of 0.2 (re-ask 1), 0.4
            (re-ask 2), 0.6 (re-ask 3), 0.8 (4), 0.9 (5+); from the second re-ask also without thinking when that can be
            switched off here."""
            cfg = getattr(llm_request, "config", None)
            if cfg is None:
                return None
            temp = min(0.9, 0.2 * n)
            did = [f"temperature {temp:g}"]
            try:
                cfg.temperature = temp
                if getattr(cfg, "seed", None) is not None:
                    cfg.seed = int(cfg.seed) + 1000 * n
                    did.append(f"seed {cfg.seed}")
            except Exception:  # noqa: BLE001 - a frozen config: nothing could be changed
                return None
            if n >= 2:
                off = self._qa_thinking_off(llm_request)
                if off:
                    did.append(off)
            return ", ".join(did)

        async def generate_content_async(self, llm_request: Any, stream: bool = False):  # type: ignore[override]
            configured = self.model
            candidates = [configured] + [m for m in self._qa_fallbacks if m != configured]
            parent = super().generate_content_async
            # Streamed even when the caller wants one whole answer, so the connection never sits silent (module doc).
            inner_stream = stream or stream_requests()

            def request() -> AsyncIterator[Any]:
                if inner_stream and not stream:
                    return final_responses(parent(llm_request, stream=True))
                return parent(llm_request, stream=stream)
            key = str(self._additional_args.get("api_base") or "") or configured
            if self._additional_args.get("timeout") is None:  # timeouts are retried: never wait LiteLLM's 6000 s
                self._additional_args["timeout"] = request_timeout()
                self._qa_default_timeout = True
            last_exc: Optional[BaseException] = None
            for i, model in enumerate(candidates):
                if is_gone(model) and i < len(candidates) - 1:
                    continue
                llm_request.model = model
                if is_degraded(model) or _NO_THINKING.get():
                    self._qa_thinking_off(llm_request)
                try:
                    last_resp: Optional[Any] = None
                    async for resp in call_with_retries(request, llm_request, model, key,
                                                        degrade=lambda: self._qa_thinking_off(llm_request),
                                                        vary=lambda n: self._qa_vary(llm_request, n)):
                        last_resp = resp
                        yield resp
                    # ADK sets usage_metadata on the final LlmResponse when streaming with include_usage=True.
                    # Push directly to the active stage tally so counts are never 0.
                    if last_resp is not None:
                        _record_response_tokens(last_resp)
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
