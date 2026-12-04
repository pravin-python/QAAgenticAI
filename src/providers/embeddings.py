from __future__ import annotations

import hashlib
import logging
import math
import re
from abc import ABC, abstractmethod
from typing import List, Literal, Optional

logger = logging.getLogger(__name__)


InputType = Literal["passage", "query"]


class BaseEmbedder(ABC):
    """Unified interface for all embedding providers (NVIDIA NIM, Gemini, OpenAI, Ollama)."""

    provider_name: str
    model_name: str
    dimensions: int

    @property
    def model_id(self) -> str:
        return f"{self.provider_name}:{self.model_name}:{self.dimensions}"

    @abstractmethod
    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[List[float]]:
        """Embed a batch of texts and return normalized float vectors."""

    def embed_query(self, query: str) -> List[float]:
        return self.embed_texts([query], input_type="query")[0]


class OpenAICompatibleEmbedder(BaseEmbedder):
    """Works with NVIDIA NIM (/v1/embeddings), OpenAI, Ollama, and custom OpenAI-compatible servers."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        dimensions: int,
        api_base: str,
        api_key: str,
        input_type_supported: bool = False,
        truncate: Optional[str] = None,
        batch_size: int = 32,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.dimensions = dimensions
        self.api_base = api_base
        self.api_key = api_key or "not-needed"
        self.input_type_supported = input_type_supported
        self.truncate = truncate
        self.batch_size = batch_size

    def _call_batch(
        self,
        client,
        batch: List[str],
        extra_body: dict,
    ) -> List[Optional[List[float]]]:
        """
        Call OpenAI-compatible embeddings endpoint with automatic binary bisection on
        HTTP 400/422 content-safety or malformed-input errors so 1 rejected chunk never
        aborts an entire batch of valid code chunks.
        """
        kwargs = {
            "model": self.model_name,
            "input": batch,
            "encoding_format": "float",
        }
        if extra_body:
            kwargs["extra_body"] = extra_body
        elif self.provider_name == "openai" and self.dimensions:
            kwargs["dimensions"] = self.dimensions

        try:
            resp = client.embeddings.create(**kwargs)
            # Map every vector to its input by the item's own index, so a reply that drops or reorders an item can never
            # shift the surviving vectors onto the wrong texts; a gap is a None (the caller retries and reports it).
            vecs: List[Optional[List[float]]] = [None] * len(batch)
            for item in resp.data:
                vec = list(item.embedding)
                if len(vec) != self.dimensions:
                    self.dimensions = len(vec)
                idx = int(item.index)
                if 0 <= idx < len(batch):
                    vecs[idx] = vec
            if any(v is None for v in vecs):
                logger.warning(
                    "Embedding provider %s returned %d vector(s) for %d input(s); the missing ones are retried and reported.",
                    self.provider_name, len(resp.data), len(batch),
                )
            return vecs
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status not in (400, 422):
                raise
            if len(batch) == 1:
                # indexed_text opens with a "File: <path> (lang: ..., lines ...)" header,
                # so the first line identifies the offending chunk without extra plumbing.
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
            return self._call_batch(client, batch[:mid], extra_body) + self._call_batch(
                client, batch[mid:], extra_body
            )

    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[Optional[List[float]]]:
        if not texts:
            return []
        from openai import OpenAI

        client = OpenAI(base_url=self.api_base, api_key=self.api_key)
        all_vectors: List[Optional[List[float]]] = []

        extra_body = {}
        if self.input_type_supported:
            extra_body["input_type"] = input_type
        if self.truncate:
            extra_body["truncate"] = self.truncate

        for i in range(0, len(texts), self.batch_size):
            batch = [t[:16000] if t else " " for t in texts[i : i + self.batch_size]]
            all_vectors.extend(self._call_batch(client, batch, extra_body))

        return all_vectors


class GeminiEmbedder(BaseEmbedder):
    """Google Gemini embeddings via google-genai SDK."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        dimensions: int,
        api_key: str,
        batch_size: int = 32,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.dimensions = dimensions
        self.api_key = api_key
        self.batch_size = batch_size

    def embed_texts(self, texts: List[str], input_type: InputType = "passage") -> List[List[float]]:
        if not texts:
            return []
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        task_type = "RETRIEVAL_QUERY" if input_type == "query" else "RETRIEVAL_DOCUMENT"
        all_vectors: List[List[float]] = []

        for i in range(0, len(texts), self.batch_size):
            batch = [t[:16000] if t else " " for t in texts[i : i + self.batch_size]]
            resp = client.models.embed_content(
                model=self.model_name,
                contents=batch,
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=self.dimensions,
                ),
            )
            if len(resp.embeddings) != len(batch):  # never let a short reply shift vectors onto the wrong texts
                raise RuntimeError(f"Gemini returned {len(resp.embeddings)} embeddings for {len(batch)} inputs")
            for emb in resp.embeddings:
                vec = list(emb.values)
                if len(vec) != self.dimensions:
                    self.dimensions = len(vec)
                all_vectors.append(vec)

        return all_vectors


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
