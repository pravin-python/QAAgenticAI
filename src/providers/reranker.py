from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional

import httpx

from src.providers.usage_tracker import estimate_tokens, record_model_usage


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
    """NVIDIA NIM Cross-Encoder Reranker (e.g., nvidia/nemotron-3.5-rerank-1b)."""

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

    def rerank(self, query: str, passages: List[str], top_k: int = 10) -> List[RerankItem]:
        if not passages:
            return []
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model_name,
            "query": {"text": query},
            "passages": [{"text": p[:6000]} for p in passages],
            "truncate": "END",
        }
        t0 = time.perf_counter()
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(self.endpoint, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()

            usage = data.get("usage") if isinstance(data, dict) else None
            if isinstance(usage, dict) and (usage.get("prompt_tokens") or usage.get("total_tokens")):
                in_tok = int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)
                tot_tok = int(usage.get("total_tokens") or in_tok)
                estimated = False
            else:
                in_tok = estimate_tokens([query] + [p[:6000] for p in passages])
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
                item_count=len(passages),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                database_url=self.usage_db_url,
            )

            rankings = data.get("rankings", [])
            items = [
                RerankItem(index=int(r["index"]), score=float(r.get("logit", r.get("score", 0.0))))
                for r in rankings
            ]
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
