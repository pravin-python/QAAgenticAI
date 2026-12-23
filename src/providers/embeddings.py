from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Literal, Optional

from src.providers.usage_tracker import estimate_tokens, record_model_usage


logger = logging.getLogger(__name__)

InputType = Literal["passage", "query"]

# True inside `realtime_embedding()`: whatever is embedded there goes through the standard (sync) API, never the Batch API.
_force_sync: contextvars.ContextVar[bool] = contextvars.ContextVar("embed_force_sync", default=False)


@contextlib.contextmanager
def realtime_embedding():
    """Embeddings requested while a user waits (a search, a support check) use the standard API for an immediate answer.
    Bulk project ingest does not enter this block, so it keeps the cheaper Batch API."""
    token = _force_sync.set(True)
    try:
        yield
    finally:
        _force_sync.reset(token)

_GEMINI_TERMINAL_STATES = {
    "JOB_STATE_SUCCEEDED",
    "JOB_STATE_PARTIALLY_SUCCEEDED",
    "JOB_STATE_FAILED",
    "JOB_STATE_CANCELLED",
    "JOB_STATE_EXPIRED",
}
_GEMINI_SUCCESS_STATES = {"JOB_STATE_SUCCEEDED", "JOB_STATE_PARTIALLY_SUCCEEDED"}
_OPENAI_TERMINAL_STATES = {"completed", "failed", "expired", "cancelled"}
_OPENAI_SUCCESS_STATES = {"completed"}


def _dedup_texts_for_embed(
    texts: List[str],
    runner: Callable[[List[str]], List[Optional[List[float]]]],
) -> List[Optional[List[float]]]:
    """Deduplicate normalized strings once before hitting any embedding API."""
    if not texts:
        return []
    unique_texts: List[str] = []
    index_by_text: Dict[str, int] = {}
    positions: List[int] = []
    for raw in texts:
        norm = raw[:16000] if raw else " "
        idx = index_by_text.get(norm)
        if idx is None:
            idx = len(unique_texts)
            index_by_text[norm] = idx
            unique_texts.append(norm)
        positions.append(idx)

    unique_vecs = runner(unique_texts)
    if len(unique_vecs) != len(unique_texts):
        raise RuntimeError(f"Embedder runner returned {len(unique_vecs)} vectors for {len(unique_texts)} unique inputs")
    return [unique_vecs[pos] for pos in positions]


def _embed_batches_parallel(
    texts: List[str],
    batch_size: int,
    concurrency: int,
    worker: Callable[[List[str]], List[Optional[List[float]]]],
) -> List[Optional[List[float]]]:
    """Split `texts` into `batch_size` waves and execute up to `concurrency` waves in parallel."""
    if not texts:
        return []
    bsize = max(1, int(batch_size))
    batches = [[t[:16000] if t else " " for t in texts[i : i + bsize]] for i in range(0, len(texts), bsize)]
    workers = max(1, min(int(concurrency), len(batches)))
    if workers == 1 or len(batches) == 1:
        out: List[Optional[List[float]]] = []
        for batch in batches:
            out.extend(worker(batch))
        return out

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(contextvars.copy_context().run, worker, batch) for batch in batches]
        results = [f.result() for f in futures]
    out = []
    for vecs in results:
        out.extend(vecs)
    return out


def _poll_batch_until_done(
    initial_job: Any,
    fetch_fn: Callable[[], Any],
    state_fn: Callable[[Any], str],
    terminal_states: set[str],
    poll_interval: float,
    timeout_seconds: float,
    job_label: str,
) -> tuple[Any, str]:
    """Bounded polling loop shared by Gemini and OpenAI-compatible Batch API jobs."""
    job = initial_job
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while True:
        state_name = state_fn(job)
        if getattr(job, "done", False) or state_name in terminal_states:
            return job, state_name
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{job_label} did not complete within {timeout_seconds}s (state={state_name})")
        time.sleep(max(0.01, float(poll_interval)))
        job = fetch_fn()


class BaseEmbedder(ABC):
    """Unified base class for all embedding providers (batching, dedup, bisection, JSONL polling)."""

    provider_name: str
    model_name: str
    dimensions: int
    batch_size: int = 64
    concurrency: int = 4
    batch_mode: str = "sync"
    batch_min_texts: int = 2
    batch_poll_interval: float = 5.0
    batch_timeout_seconds: float = 1800.0
    batch_fallback_to_sync: bool = True
    usage_db_url: Optional[str] = None
    _batch_api_unsupported: bool = False

    def _configure_batching(
        self,
        *,
        batch_size: int,
        concurrency: int,
        max_batch_size: Optional[int] = None,
        batch_mode: str = "sync",
        batch_min_texts: int = 2,
        batch_poll_interval: float = 5.0,
        batch_timeout_seconds: float = 1800.0,
        batch_fallback_to_sync: bool = True,
        usage_db_url: Optional[str] = None,
    ) -> None:
        capped = max(1, int(batch_size))
        self.batch_size = min(capped, max_batch_size) if max_batch_size else capped
        self.concurrency = max(1, int(concurrency))
        mode = (batch_mode or "sync").strip().lower()
        self.batch_mode = mode if mode in {"batch_api", "sync"} else "sync"
        self.batch_min_texts = max(1, int(batch_min_texts))
        self.batch_poll_interval = max(0.01, float(batch_poll_interval))
        self.batch_timeout_seconds = max(1.0, float(batch_timeout_seconds))
        self.batch_fallback_to_sync = bool(batch_fallback_to_sync)
        self.usage_db_url = usage_db_url
        self._batch_api_unsupported = False

    def _record_embed_usage(
        self,
        *,
        operation: str,
        input_tokens: int,
        total_tokens: Optional[int] = None,
        tokens_estimated: bool = False,
        item_count: int = 1,
        latency_ms: float = 0.0,
        status: str = "ok",
        error_message: Optional[str] = None,
    ) -> None:
        record_model_usage(
            provider=self.provider_name,
            model_name=self.model_name,
            role="embed",
            operation=operation,
            input_tokens=input_tokens,
            output_tokens=0,
            total_tokens=total_tokens,
            tokens_estimated=tokens_estimated,
            item_count=item_count,
            latency_ms=latency_ms,
            status=status,
            error_message=error_message,
            database_url=self.usage_db_url,
        )

    @property
    def model_id(self) -> str:
        return f"{self.provider_name}:{self.model_name}:{self.dimensions}"

    @property
    def uses_async_batch_api(self) -> bool:
        return self.batch_mode == "batch_api" and not self._batch_api_unsupported

    def _normalize_vector(self, values: Any) -> Optional[List[float]]:
        if not values:
            return None
        vec = [float(v) for v in values]
        if len(vec) != self.dimensions:
            self.dimensions = len(vec)
        return vec

    def _call_with_bisection(
        self,
        batch: List[str],
        send_fn: Callable[[List[str]], List[Optional[List[float]]]],
    ) -> List[Optional[List[float]]]:
        """Binary-bisect batches on HTTP 400/422 so one rejected chunk never aborts valid neighbors."""
        try:
            return send_fn(batch)
        except Exception as exc:
            status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
            if status not in (400, 422):
                raise
            if len(batch) == 1:
                origin = (batch[0] or "").split("\n", 1)[0][:160].strip() or "<unknown>"
                logger.warning(
                    "Embedding provider %s rejected chunk [%s] (HTTP %s: %s); skipping vector for this chunk.",
                    self.provider_name,
                    origin,
                    status,
                    str(exc)[:160],
                )
                return [None]
            mid = len(batch) // 2
            return self._call_with_bisection(batch[:mid], send_fn) + self._call_with_bisection(batch[mid:], send_fn)

    def _parse_keyed_jsonl(
        self,
        raw_text: str,
        count: int,
        *,
        id_field: str,
        extract_values_fn: Callable[[dict, str], Any],
    ) -> List[Optional[List[float]]]:
        vecs: List[Optional[List[float]]] = [None] * count
        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            item = json.loads(stripped)
            key = str(item.get(id_field) or "")
            if not key.startswith("request_"):
                continue
            try:
                idx = int(key.split("_", 1)[1])
            except ValueError:
                continue
            if not (0 <= idx < count):
                continue
            if item.get("error"):
                logger.warning(
                    "%s Batch API rejected chunk key=%s (%s); skipping vector for this chunk.",
                    self.provider_name,
                    key,
                    str(item.get("error"))[:160],
                )
                continue
            vecs[idx] = self._normalize_vector(extract_values_fn(item, key))
        return vecs

    def _with_temp_jsonl(
        self,
        lines: List[str],
        prefix: str,
        fn: Callable[[str], List[Optional[List[float]]]],
    ) -> List[Optional[List[float]]]:
        jsonl_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".jsonl",
                prefix=prefix,
                encoding="utf-8",
                delete=False,
            ) as tmp:
                jsonl_path = tmp.name
                for line in lines:
                    tmp.write(line + "\n")
            return fn(jsonl_path)
        finally:
            if jsonl_path and os.path.exists(jsonl_path):
                try:
                    os.unlink(jsonl_path)
                except OSError:
                    pass

    def _embed_with_batch_or_sync(
        self,
        texts: List[str],
        input_type: InputType,
        *,
        sync_worker: Callable[[List[str]], List[Optional[List[float]]]],
        batch_job_fn: Callable[[List[str]], List[Optional[List[float]]]],
    ) -> List[Optional[List[float]]]:
        """Unified router: dedup -> Batch API for bulk passages (with 404/fallback) -> parallel sync waves.
        Queries, and anything inside `realtime_embedding()`, always use the sync path."""
        if not texts:
            return []

        def _run_unique(unique: List[str]) -> List[Optional[List[float]]]:
            if (
                input_type == "passage"
                and not _force_sync.get()
                and self.uses_async_batch_api
                and len(unique) >= self.batch_min_texts
            ):
                try:
                    return batch_job_fn(unique)
                except Exception as exc:
                    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                    if status in (404, 405, 501):
                        self._batch_api_unsupported = True
                    if not self.batch_fallback_to_sync:
                        raise
                    logger.warning(
                        "%s JSONL Batch API unavailable/failed (%s); falling back to parallel sync (%d×%d).",
                        self.provider_name,
                        exc,
                        self.batch_size,
                        self.concurrency,
                    )
            return _embed_batches_parallel(unique, self.batch_size, self.concurrency, sync_worker)

        return _dedup_texts_for_embed(texts, _run_unique)

    @abstractmethod
    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[Optional[List[float]]]:
        """Embed a batch of texts and return normalized float vectors."""

    def embed_query(self, query: str) -> List[float]:
        """A live search query: standard API, answered immediately."""
        with realtime_embedding():
            return self.embed_texts([query], input_type="query")[0]

    def embed_realtime(self, texts: List[str], input_type: InputType = "query") -> List[Optional[List[float]]]:
        """Like embed_texts, for a user who is waiting: never the Batch API, even for several passages."""
        with realtime_embedding():
            return self.embed_texts(texts, input_type=input_type)


class OpenAICompatibleEmbedder(BaseEmbedder):
    """NVIDIA NIM, OpenAI, Ollama, and custom OpenAI-compatible servers."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        dimensions: int,
        api_base: str,
        api_key: str,
        input_type_supported: bool = False,
        truncate: Optional[str] = None,
        batch_size: int = 64,
        concurrency: int = 4,
        batch_mode: str = "sync",
        batch_min_texts: int = 2,
        batch_poll_interval: float = 5.0,
        batch_timeout_seconds: float = 1800.0,
        batch_fallback_to_sync: bool = True,
        usage_db_url: Optional[str] = None,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.dimensions = dimensions
        self.api_base = api_base
        self.api_key = api_key or "not-needed"
        self.input_type_supported = input_type_supported
        self.truncate = truncate
        self._configure_batching(
            batch_size=batch_size,
            concurrency=concurrency,
            batch_mode=batch_mode,
            batch_min_texts=batch_min_texts,
            batch_poll_interval=batch_poll_interval,
            batch_timeout_seconds=batch_timeout_seconds,
            batch_fallback_to_sync=batch_fallback_to_sync,
            usage_db_url=usage_db_url,
        )

    def _call_batch(self, client: Any, batch: List[str], extra_body: dict) -> List[Optional[List[float]]]:
        def _send(chunk: List[str]) -> List[Optional[List[float]]]:
            kwargs: Dict[str, Any] = {
                "model": self.model_name,
                "input": chunk,
                "encoding_format": "float",
            }
            if extra_body:
                kwargs["extra_body"] = extra_body
            elif self.provider_name == "openai" and self.dimensions:
                kwargs["dimensions"] = self.dimensions
            t0 = time.perf_counter()
            try:
                resp = client.embeddings.create(**kwargs)
                usage = getattr(resp, "usage", None)
                if usage is not None and (getattr(usage, "prompt_tokens", 0) or getattr(usage, "total_tokens", 0)):
                    in_tok = int(getattr(usage, "prompt_tokens", 0) or getattr(usage, "total_tokens", 0) or 0)
                    tot_tok = getattr(usage, "total_tokens", None)
                    estimated = False
                else:
                    in_tok = estimate_tokens(chunk)
                    tot_tok = in_tok
                    estimated = True
                self._record_embed_usage(
                    operation="embed_sync",
                    input_tokens=in_tok,
                    total_tokens=tot_tok,
                    tokens_estimated=estimated,
                    item_count=len(chunk),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
            except Exception as exc:
                self._record_embed_usage(
                    operation="embed_sync",
                    input_tokens=estimate_tokens(chunk),
                    tokens_estimated=True,
                    item_count=len(chunk),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    status="error",
                    error_message=str(exc),
                )
                raise
            vecs: List[Optional[List[float]]] = [None] * len(chunk)
            for item in resp.data:
                vec = self._normalize_vector(item.embedding)
                idx = int(item.index)
                if 0 <= idx < len(chunk):
                    vecs[idx] = vec
            if any(v is None for v in vecs):
                logger.warning(
                    "Embedding provider %s returned %d vector(s) for %d input(s); the missing ones are retried and reported.",
                    self.provider_name,
                    len(resp.data),
                    len(chunk),
                )
            return vecs

        return self._call_with_bisection(batch, _send)

    def _run_batch_job(self, client: Any, texts: List[str], extra_body: dict) -> List[Optional[List[float]]]:
        def _build_line(idx: int, txt: str) -> str:
            body: Dict[str, Any] = {"model": self.model_name, "input": txt, "encoding_format": "float"}
            if extra_body:
                body.update(extra_body)
            elif self.provider_name == "openai" and self.dimensions:
                body["dimensions"] = self.dimensions
            return json.dumps(
                {"custom_id": f"request_{idx}", "method": "POST", "url": "/v1/embeddings", "body": body},
                ensure_ascii=False,
            )

        token_acc = {"in": 0, "tot": 0, "seen_usage": False}

        def _extract_values(item: dict, key: str) -> Any:
            resp = item.get("response") or {}
            status_code = resp.get("status_code")
            if status_code is not None and int(status_code) >= 400:
                logger.warning("%s Batch API HTTP %s on key=%s; skipping vector.", self.provider_name, status_code, key)
                return None
            body_obj = resp.get("body") or {}
            usage = body_obj.get("usage")
            if isinstance(usage, dict) and (usage.get("prompt_tokens") or usage.get("total_tokens")):
                token_acc["in"] += int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)
                token_acc["tot"] += int(usage.get("total_tokens") or usage.get("prompt_tokens") or 0)
                token_acc["seen_usage"] = True
            data = body_obj.get("data") or []
            return data[0].get("embedding") if (data and isinstance(data[0], dict)) else None

        def _submit_and_read(jsonl_path: str) -> List[Optional[List[float]]]:
            batch_input_file = None
            t0 = time.perf_counter()
            try:
                with open(jsonl_path, "rb") as fh:
                    batch_input_file = client.files.create(file=fh, purpose="batch")
                job = client.batches.create(
                    input_file_id=batch_input_file.id,
                    endpoint="/v1/embeddings",
                    completion_window="24h",
                )
                job_id = getattr(job, "id", None)
                logger.info("Submitted %s JSONL batch job %s for %d passage(s).", self.provider_name, job_id, len(texts))
                job, status_name = _poll_batch_until_done(
                    job,
                    fetch_fn=lambda: client.batches.retrieve(job_id),
                    state_fn=lambda j: str(getattr(j, "status", "") or "").lower(),
                    terminal_states=_OPENAI_TERMINAL_STATES,
                    poll_interval=self.batch_poll_interval,
                    timeout_seconds=self.batch_timeout_seconds,
                    job_label=f"{self.provider_name} batch job {job_id}",
                )
                if status_name not in _OPENAI_SUCCESS_STATES:
                    raise RuntimeError(f"{self.provider_name} batch job {job_id} ended with status={status_name}")
                output_file_id = getattr(job, "output_file_id", None)
                if not output_file_id:
                    raise RuntimeError(f"{self.provider_name} batch job {job_id} completed without output_file_id.")
                resp = client.files.content(output_file_id)
                raw_text = getattr(resp, "text", None)
                if raw_text is None:
                    content = getattr(resp, "content", resp)
                    raw_text = content.decode("utf-8") if isinstance(content, (bytes, bytearray)) else str(content or "")
                vecs = self._parse_keyed_jsonl(raw_text, len(texts), id_field="custom_id", extract_values_fn=_extract_values)
                in_tok = token_acc["in"] if token_acc["seen_usage"] else estimate_tokens(texts)
                tot_tok = token_acc["tot"] if token_acc["seen_usage"] else in_tok
                self._record_embed_usage(
                    operation="embed_batch",
                    input_tokens=in_tok,
                    total_tokens=tot_tok,
                    tokens_estimated=not token_acc["seen_usage"],
                    item_count=len(texts),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return vecs
            except Exception as exc:
                self._record_embed_usage(
                    operation="embed_batch",
                    input_tokens=estimate_tokens(texts),
                    tokens_estimated=True,
                    item_count=len(texts),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    status="error",
                    error_message=str(exc),
                )
                raise
            finally:
                if batch_input_file is not None and getattr(batch_input_file, "id", None):
                    try:
                        client.files.delete(batch_input_file.id)
                    except Exception:
                        pass

        lines = [_build_line(i, txt) for i, txt in enumerate(texts)]
        return self._with_temp_jsonl(lines, f"{self.provider_name}_embed_", _submit_and_read)

    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[Optional[List[float]]]:
        from openai import OpenAI

        client = OpenAI(base_url=self.api_base, api_key=self.api_key)
        extra_body: Dict[str, Any] = {}
        if self.input_type_supported:
            extra_body["input_type"] = input_type
        if self.truncate:
            extra_body["truncate"] = self.truncate

        return self._embed_with_batch_or_sync(
            texts,
            input_type,
            sync_worker=lambda batch: self._call_batch(client, batch, extra_body),
            batch_job_fn=lambda unique: self._run_batch_job(client, unique, extra_body),
        )


class GeminiEmbedder(BaseEmbedder):
    """Google Gemini bulk embeddings via google-genai SDK (JSONL Batch API + sync fallback)."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        dimensions: int,
        api_key: str,
        batch_size: int = 100,
        concurrency: int = 4,
        batch_mode: str = "batch_api",
        batch_min_texts: int = 2,
        batch_poll_interval: float = 5.0,
        batch_timeout_seconds: float = 1800.0,
        batch_fallback_to_sync: bool = True,
        usage_db_url: Optional[str] = None,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.dimensions = dimensions
        self.api_key = api_key
        self._configure_batching(
            batch_size=batch_size,
            concurrency=concurrency,
            max_batch_size=100,
            batch_mode=batch_mode,
            batch_min_texts=batch_min_texts,
            batch_poll_interval=batch_poll_interval,
            batch_timeout_seconds=batch_timeout_seconds,
            batch_fallback_to_sync=batch_fallback_to_sync,
            usage_db_url=usage_db_url,
        )

    @property
    def _is_embedding_v2(self) -> bool:
        """gemini-embedding-2 has no `task_type`: the task is stated inside the text (see `_format_for_task`)."""
        return "embedding-2" in (self.model_name or "").lower()

    def _format_for_task(self, texts: List[str], input_type: InputType) -> List[str]:
        """gemini-embedding-2 prompt formats: queries `task: search result | query: ...`, passages `title: none | text: ...`."""
        if not self._is_embedding_v2:
            return texts
        prefix = "task: search result | query: " if input_type == "query" else "title: none | text: "
        return [prefix + (t or " ") for t in texts]

    def _call_batch(self, client: Any, batch: List[str], task_type: str) -> List[Optional[List[float]]]:
        from google.genai import types

        def _send(chunk: List[str]) -> List[Optional[List[float]]]:
            t0 = time.perf_counter()
            try:
                cfg_kwargs: Dict[str, Any] = {"output_dimensionality": self.dimensions}
                if not self._is_embedding_v2:
                    cfg_kwargs["task_type"] = task_type
                # gemini-embedding-2 folds a list of plain strings into ONE embedding; one Content per text keeps them separate.
                contents: Any = (
                    [types.Content(parts=[types.Part(text=t)]) for t in chunk] if self._is_embedding_v2 else chunk
                )
                resp = client.models.embed_content(
                    model=self.model_name,
                    contents=contents,
                    config=types.EmbedContentConfig(**cfg_kwargs),
                )
                if len(resp.embeddings) != len(chunk):
                    raise RuntimeError(f"Gemini returned {len(resp.embeddings)} embeddings for {len(chunk)} inputs")
                stat_tokens = sum(
                    int(getattr(getattr(emb, "statistics", None), "token_count", 0) or 0)
                    for emb in resp.embeddings
                )
                if stat_tokens <= 0:  # gemini-embedding-2 reports the billed count once per call, not per embedding
                    stat_tokens = int(getattr(getattr(resp, "usage_metadata", None), "prompt_token_count", 0) or 0)
                in_tok = stat_tokens if stat_tokens > 0 else estimate_tokens(chunk)
                self._record_embed_usage(
                    operation="embed_sync",
                    input_tokens=in_tok,
                    total_tokens=in_tok,
                    tokens_estimated=stat_tokens <= 0,
                    item_count=len(chunk),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return [self._normalize_vector(emb.values) for emb in resp.embeddings]
            except Exception as exc:
                self._record_embed_usage(
                    operation="embed_sync",
                    input_tokens=estimate_tokens(chunk),
                    tokens_estimated=True,
                    item_count=len(chunk),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    status="error",
                    error_message=str(exc),
                )
                raise

        return self._call_with_bisection(batch, _send)

    def _run_batch_job(self, client: Any, texts: List[str], task_type: str) -> List[Optional[List[float]]]:
        from google.genai import types

        def _build_line(idx: int, txt: str) -> str:
            req: Dict[str, Any] = {"content": {"parts": [{"text": txt}]}}
            if self.dimensions:
                req["output_dimensionality"] = int(self.dimensions)
            if task_type and not self._is_embedding_v2:
                req["task_type"] = task_type
            return json.dumps({"key": f"request_{idx}", "request": req}, ensure_ascii=False)

        token_acc = {"in": 0, "seen_usage": False}

        def _extract_gem_values(item: dict, _key: str) -> Any:
            resp = item.get("response") or {}
            usage_md = resp.get("usageMetadata") or resp.get("usage_metadata") or {}  # gemini-embedding-2 reports it here
            tc = resp.get("tokenCount") or resp.get("token_count") or usage_md.get("promptTokenCount") or usage_md.get("prompt_token_count")
            if tc:
                token_acc["in"] += int(tc)
                token_acc["seen_usage"] = True
            return (resp.get("embedding") or {}).get("values")

        def _submit_and_read(jsonl_path: str) -> List[Optional[List[float]]]:
            uploaded = None
            t0 = time.perf_counter()
            try:
                uploaded = client.files.upload(
                    file=jsonl_path,
                    config=types.UploadFileConfig(display_name="qa_kb_embeddings", mime_type="jsonl"),
                )
                job = client.batches.create_embeddings(model=self.model_name, src={"file_name": uploaded.name})
                job_name = getattr(job, "name", None)
                logger.info("Submitted Gemini JSONL batch job %s for %d passage(s).", job_name, len(texts))
                job, state_name = _poll_batch_until_done(
                    job,
                    fetch_fn=lambda: client.batches.get(name=job_name),
                    state_fn=lambda j: getattr(getattr(j, "state", None), "name", None) or str(getattr(j, "state", "") or ""),
                    terminal_states=_GEMINI_TERMINAL_STATES,
                    poll_interval=self.batch_poll_interval,
                    timeout_seconds=self.batch_timeout_seconds,
                    job_label=f"Gemini batch job {job_name}",
                )
                if state_name not in _GEMINI_SUCCESS_STATES:
                    raise RuntimeError(f"Gemini batch job {job_name} ended with state={state_name}: {getattr(job, 'error', None)}")
                dest = getattr(job, "dest", None)
                result_file = getattr(dest, "file_name", None) if dest is not None else None
                if result_file:
                    raw = client.files.download(file=result_file)
                    text_body = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
                    vecs = self._parse_keyed_jsonl(
                        text_body,
                        len(texts),
                        id_field="key",
                        extract_values_fn=_extract_gem_values,
                    )
                    in_tok = token_acc["in"] if token_acc["seen_usage"] else estimate_tokens(texts)
                    self._record_embed_usage(
                        operation="embed_batch",
                        input_tokens=in_tok,
                        total_tokens=in_tok,
                        tokens_estimated=not token_acc["seen_usage"],
                        item_count=len(texts),
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    return vecs
                inlined = getattr(dest, "inlined_embed_content_responses", None) if dest is not None else None
                if inlined is not None and len(inlined) == len(texts):
                    inlined_tok = sum(int(getattr(e, "token_count", 0) or getattr(getattr(e, "response", None), "token_count", 0) or 0) for e in inlined)
                    in_tok = inlined_tok if inlined_tok > 0 else estimate_tokens(texts)
                    self._record_embed_usage(
                        operation="embed_batch",
                        input_tokens=in_tok,
                        total_tokens=in_tok,
                        tokens_estimated=inlined_tok <= 0,
                        item_count=len(texts),
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    return [
                        self._normalize_vector(getattr(getattr(getattr(e, "response", None), "embedding", None), "values", None))
                        for e in inlined
                    ]
                raise RuntimeError(f"Gemini batch job {job_name} returned no destination file or responses.")
            except Exception as exc:
                self._record_embed_usage(
                    operation="embed_batch",
                    input_tokens=estimate_tokens(texts),
                    tokens_estimated=True,
                    item_count=len(texts),
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    status="error",
                    error_message=str(exc),
                )
                raise
            finally:
                if uploaded is not None and getattr(uploaded, "name", None):
                    try:
                        client.files.delete(name=uploaded.name)
                    except Exception:
                        pass

        lines = [_build_line(i, txt) for i, txt in enumerate(texts)]
        return self._with_temp_jsonl(lines, "gemini_embed_", _submit_and_read)

    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[Optional[List[float]]]:
        from google import genai

        client = genai.Client(api_key=self.api_key)
        task_type = "RETRIEVAL_QUERY" if input_type == "query" else "RETRIEVAL_DOCUMENT"
        texts = self._format_for_task(texts, input_type)
        return self._embed_with_batch_or_sync(
            texts,
            input_type,
            sync_worker=lambda batch: self._call_batch(client, batch, task_type),
            batch_job_fn=lambda unique: self._run_batch_job(client, unique, task_type),
        )


class DeterministicHashEmbedder(BaseEmbedder):
    """Offline deterministic fallback embedder for unit tests and zero-key smoke runs."""

    def __init__(self, dimensions: int = 256) -> None:
        self.provider_name = "offline_hash"
        self.model_name = "sha256-bow"
        self.dimensions = dimensions

    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[List[float]]:
        vectors: List[List[float]] = []
        for text in texts:
            vec = [0.0] * self.dimensions
            tokens = re.findall(r"[a-zA-Z0-9_]+", (text or "").lower())
            for tok in tokens:
                digest = hashlib.sha256(tok.encode("utf-8")).digest()
                bucket = int.from_bytes(digest[:4], "big") % self.dimensions
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                vec[bucket] += sign
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
        return vectors
