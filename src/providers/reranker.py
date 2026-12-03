from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional

import httpx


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
    """NVIDIA NIM Cross-Encoder Reranker (e.g., nvidia/llama-3.2-nv-rerankqa-1b-v2)."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        endpoint: str,
        api_key: str,
        timeout: float = 30.0,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.endpoint = endpoint
        self.api_key = api_key
        self.timeout = timeout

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
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(self.endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        rankings = data.get("rankings", [])
        items = [
            RerankItem(index=int(r["index"]), score=float(r.get("logit", r.get("score", 0.0))))
            for r in rankings
        ]
        items.sort(key=lambda x: x.score, reverse=True)
        return items[:top_k]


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
