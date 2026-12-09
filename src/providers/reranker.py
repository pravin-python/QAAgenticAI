from __future__ import annotations

import hashlib
import logging
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

import httpx

from src.providers.usage_tracker import estimate_tokens, record_model_usage


logger = logging.getLogger(__name__)

# The provider's content-safety filter refuses some passages because of their first line (a path / symbol header such as
# ".../Helper/Data.php"), not their code. Measured on the embedding side: the body of every refused unit was accepted.
# So a refused passage is retried once WITHOUT its first line and keeps a real score instead of being dropped, and the
# passage's hash is remembered for the life of the process so later queries skip the refused attempt (the bisection used to
# repeat ~6 calls per refused passage, on every query).
_HEADERLESS: set = set()
_HEADERLESS_LOCK = threading.Lock()
_HEADERLESS_MAX = 5000


# Passages refused even without their header line. They are never sent again in this process: one run re-sent the same refused
# passage (idx=6) ~15 times, each time paying a bisection chain (~6 calls). Skipping is per passage only: every other passage
# is still reranked; the search never falls back to un-reranked order because of a refusal (that order is far worse:
# top-10 recall 0-3 against 6).
_REFUSED: set = set()


def refused_count() -> int:
    with _HEADERLESS_LOCK:
        return len(_REFUSED)


def _passage_hash(text: str) -> str:
    return hashlib.sha1((text or "")[:6000].encode("utf-8", errors="replace")).hexdigest()


def _without_first_line(text: str) -> str:
    head, sep, rest = (text or "").partition("\n")
    return rest.strip() if sep and rest.strip() else text



@dataclass
class RerankItem:
    index: int
    score: float


class BaseReranker(ABC):
    provider_name: str
    model_name: str

    @abstractmethod
    def rerank(self, query: str, passages: List[str], top_k: int = 10) -> List[RerankItem]:
        """Return reordered passage indices with relevance scores."""


class NvidiaNimReranker(BaseReranker):
    """NVIDIA NIM Cross-Encoder Reranker (e.g., nvidia/nemotron-3.5-rerank-1b) with 400/422 bisection."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        endpoint: str,
        api_key: str,
        timeout: float = 30.0,
        usage_db_url: Optional[str] = None,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.endpoint = endpoint
        self.api_key = api_key
        self.timeout = timeout
        self.usage_db_url = usage_db_url
        self._tls = threading.local()  # per-thread: parallel specialists share one reranker object
        self.last_stats: dict = {}

    @property
    def _refused_now(self) -> List[Tuple[int, Any, str]]:
        if not hasattr(self._tls, "refused"):
            self._tls.refused = []
        return self._tls.refused

    def _score_subset(
        self,
        client: httpx.Client,
        headers: dict,
        query: str,
        subset: List[Tuple[int, str]],
        last_422: List[Optional[Exception]],
    ) -> List[RerankItem]:
        payload = {
            "model": self.model_name,
            "query": {"text": query},
            "passages": [{"text": text[:6000] if text else " "} for _idx, text in subset],
            "truncate": "END",
        }
        t0 = time.perf_counter()
        resp = client.post(self.endpoint, headers=headers, json=payload)
        if getattr(resp, "status_code", None) in (400, 422):
            if len(subset) == 1:
                orig_idx, text = subset[0]
                stripped = _without_first_line(text)
                if stripped != text:  # retry once without the header line; remember the passage so the next query skips the refused attempt
                    retry = self._score_subset_once(client, headers, query, (orig_idx, stripped))
                    if retry:
                        with _HEADERLESS_LOCK:
                            if len(_HEADERLESS) > _HEADERLESS_MAX:
                                _HEADERLESS.clear()
                            _HEADERLESS.add(_passage_hash(text))
                        return retry
                err_msg = ""
                try:
                    err_msg = str(resp.text)[:180]
                    resp.raise_for_status()
                except Exception as exc:
                    last_422[0] = exc
                with _HEADERLESS_LOCK:
                    if len(_REFUSED) > _HEADERLESS_MAX:
                        _REFUSED.clear()
                    _REFUSED.add(_passage_hash(text))
                self._refused_now.append((orig_idx, resp.status_code, err_msg or (text or "")[:80]))
                return []
            mid = len(subset) // 2
            return self._score_subset(client, headers, query, subset[:mid], last_422) + self._score_subset(
                client, headers, query, subset[mid:], last_422
            )

        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict) and (usage.get("prompt_tokens") or usage.get("total_tokens")):
            in_tok = int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)
            tot_tok = int(usage.get("total_tokens") or in_tok)
            estimated = False
        else:
            in_tok = estimate_tokens([query] + [t[:6000] for _i, t in subset])
            tot_tok = in_tok
            estimated = True

        record_model_usage(
            provider=self.provider_name,
            model_name=self.model_name,
            role="rerank",
            operation="rerank",
            input_tokens=in_tok,
            output_tokens=0,
            total_tokens=tot_tok,
            tokens_estimated=estimated,
            item_count=len(subset),
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            database_url=self.usage_db_url,
        )

        items: List[RerankItem] = []
        for r in data.get("rankings", []):
            local_idx = int(r["index"])
            if 0 <= local_idx < len(subset):
                items.append(
                    RerankItem(
                        index=subset[local_idx][0],
                        score=float(r.get("logit", r.get("score", 0.0))),
                    )
                )
        return items

    def _score_subset_once(self, client: httpx.Client, headers: dict, query: str, item: Tuple[int, str]) -> List[RerankItem]:
        """Score one passage; a 400/422 or any transport error returns [] (the caller then drops that passage)."""
        try:
            resp = client.post(
                self.endpoint,
                headers=headers,
                json={"model": self.model_name, "query": {"text": query}, "passages": [{"text": item[1][:6000] or " "}], "truncate": "END"},
            )
            if getattr(resp, "status_code", None) in (400, 422):
                return []
            resp.raise_for_status()
            rankings = resp.json().get("rankings", [])
            if not rankings:
                return []
            r = rankings[0]
            return [RerankItem(index=item[0], score=float(r.get("logit", r.get("score", 0.0))))]
        except Exception:
            return []

    def rerank(self, query: str, passages: List[str], top_k: int = 10) -> List[RerankItem]:
        if not passages:
            return []
        with _HEADERLESS_LOCK:
            known = set(_HEADERLESS)
            refused = set(_REFUSED)
        hashes = [_passage_hash(p) for p in passages]
        skipped = [i for i, h in enumerate(hashes) if h in refused]
        if known:
            passages = [_without_first_line(p) if h in known else p for p, h in zip(passages, hashes)]
        self._tls.refused = []
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        skip = set(skipped)
        indexed = [(i, p) for i, p in enumerate(passages) if i not in skip]
        last_422: List[Optional[Exception]] = [None]
        t0 = time.perf_counter()
        try:
            items: List[RerankItem] = []
            if indexed:
                with httpx.Client(timeout=self.timeout) as client:
                    items = self._score_subset(client, headers, query, indexed, last_422)
            if not items and last_422[0] is not None:
                raise last_422[0]
            if skipped or self._refused_now:  # one line per query, not one per passage
                logger.warning(
                    "Reranker %s: %d of %d passages not scored (%d skipped from the refused cache, %d newly refused: idx %s); "
                    "every other passage was reranked.",
                    self.model_name, len(skipped) + len(self._refused_now), len(passages), len(skipped), len(self._refused_now),
                    ",".join(str(i) for i, _st, _m in self._refused_now[:8]) or "-",
                )
            self.last_stats = {"passages": len(passages), "skipped_cached": len(skipped), "newly_refused": len(self._refused_now)}
            items.sort(key=lambda x: x.score, reverse=True)
            return items[:top_k]
        except Exception as exc:
            record_model_usage(
                provider=self.provider_name,
                model_name=self.model_name,
                role="rerank",
                operation="rerank",
                input_tokens=estimate_tokens([query] + [p[:6000] for p in passages]),
                tokens_estimated=True,
                item_count=len(passages),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                status="error",
                error_message=str(exc),
                database_url=self.usage_db_url,
            )
            raise


class NoOpReranker(BaseReranker):
    """Pass-through reranker used when reranking is disabled or unavailable."""

    def __init__(self, reason: Optional[str] = None) -> None:
        self.provider_name = "noop"
        self.model_name = reason or "passthrough"

    def rerank(self, query: str, passages: List[str], top_k: int = 10) -> List[RerankItem]:
        return [
            RerankItem(index=i, score=1.0 / (i + 1))
            for i in range(min(top_k, len(passages)))
        ]
