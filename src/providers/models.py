from __future__ import annotations

from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field


ProviderKind = Literal["openai_compatible", "google_gemini"]


class LLMConfig(BaseModel):
    default_model: Optional[str] = None
    fast_model: Optional[str] = None
    models: List[str] = Field(default_factory=list)
    temperature: float = 0.1
    max_tokens: int = 4096


class EmbeddingConfig(BaseModel):
    default_model: Optional[str] = None
    dimensions: int = 1024
    input_type_supported: bool = False
    truncate: Optional[str] = None
    batch_size: Optional[int] = None
    concurrency: Optional[int] = None
    batch_mode: Optional[Literal["batch_api", "sync"]] = None
    batch_min_texts: Optional[int] = None
    batch_poll_interval: Optional[float] = None
    batch_timeout_seconds: Optional[float] = None
    batch_fallback_to_sync: Optional[bool] = None


class RerankerConfig(BaseModel):
    default_model: Optional[str] = None
    endpoint: Optional[str] = None


class ProviderSpec(BaseModel):
    kind: ProviderKind
    api_base: Optional[str] = None
    api_key_env: str
    api_key_optional: bool = False
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embeddings: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    reranker: RerankerConfig = Field(default_factory=RerankerConfig)


class ProviderDefaults(BaseModel):
    llm_provider: str = "nvidia"
    embed_provider: str = "nvidia"
    rerank_provider: str = "nvidia"


class TestgenStageConfig(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None


class ProvidersFileConfig(BaseModel):
    defaults: ProviderDefaults = Field(default_factory=ProviderDefaults)
    providers: Dict[str, ProviderSpec] = Field(default_factory=dict)
    testgen_stages: Dict[str, TestgenStageConfig] = Field(default_factory=dict)
