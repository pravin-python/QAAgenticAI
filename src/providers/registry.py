from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional, Union

import yaml

from src.config import AppSettings, get_settings
from src.providers.embeddings import (
    BaseEmbedder,
    DeterministicHashEmbedder,
    GeminiEmbedder,
    OpenAICompatibleEmbedder,
)
from src.providers.llm import BaseLLMClient, GeminiLLMClient, OpenAICompatibleLLMClient
from src.providers.models import ProviderSpec, ProvidersFileConfig
from src.providers.reranker import BaseReranker, NoOpReranker, NvidiaNimReranker


class ProviderRegistry:
    """
    Dynamic Multi-Provider Registry & Factory.

    Supports switching LLM (Google ADK + direct), Embeddings, and Reranker
    independently via providers.yaml + .env, defaulting to NVIDIA NIM while
    supporting Google Gemini, OpenAI GPT, Ollama, or any newly added OpenAI-compatible provider.
    """

    def __init__(self, settings: Optional[AppSettings] = None) -> None:
        self.settings = settings or get_settings()
        self.config = self._load_config(self.settings.providers_config_path)

    @staticmethod
    def _load_config(path: Path) -> ProvidersFileConfig:
        if not path.exists():
            raise FileNotFoundError(f"Provider configuration file not found: {path}")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return ProvidersFileConfig.model_validate(raw)

    def register_provider(self, name: str, spec: ProviderSpec) -> None:
        """Dynamically register or override a provider at runtime."""
        self.config.providers[name] = spec

    def list_providers(self) -> Dict[str, ProviderSpec]:
        return dict(self.config.providers)

    def _get_spec(self, provider_name: str) -> ProviderSpec:
        if provider_name not in self.config.providers:
            available = ", ".join(sorted(self.config.providers.keys()))
            raise ValueError(
                f"Unknown provider '{provider_name}'. Available providers: {available}"
            )
        return self.config.providers[provider_name]

    def _resolve_api_key(self, spec: ProviderSpec, required: bool = True) -> str:
        key = os.getenv(spec.api_key_env, "").strip()
        if not key and required and not spec.api_key_optional:
            raise RuntimeError(
                f"Missing API key environment variable '{spec.api_key_env}'. "
                f"Set it in your .env file."
            )
        return key

    # ------------------------------------------------------------------
    # Active provider resolution
    # ------------------------------------------------------------------
    @property
    def active_llm_provider(self) -> str:
        return (
            self.settings.active_llm_provider or self.config.defaults.llm_provider
        ).strip()

    @property
    def active_embed_provider(self) -> str:
        return (
            self.settings.active_embed_provider or self.config.defaults.embed_provider
        ).strip()

    @property
    def active_rerank_provider(self) -> str:
        return (
            self.settings.active_rerank_provider or self.config.defaults.rerank_provider
        ).strip()

    # ------------------------------------------------------------------
    # 1. Google ADK Model Factory (Native Gemini OR LiteLlm for NVIDIA/GPT/Ollama)
    # ------------------------------------------------------------------
    def get_adk_model(
        self,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> Union[str, Any]:
        """Return a model object directly accepted by google.adk.agents.LlmAgent."""
        pname = provider_name or self.active_llm_provider
        spec = self._get_spec(pname)
        env_override = self.settings.active_llm_model if pname == self.active_llm_provider else ""
        mname = model_name or env_override or spec.llm.default_model
        if not mname:
            raise ValueError(f"No default LLM model configured for provider '{pname}'.")

        if spec.kind == "google_gemini":
            api_key = self._resolve_api_key(spec, required=True)
            os.environ.setdefault("GOOGLE_API_KEY", api_key)
            return mname

        # OpenAI-compatible (NVIDIA NIM, OpenAI GPT, Ollama, OpenRouter, vLLM). A retired model (HTTP 410) falls back to the
        # next model listed in providers.yaml `llm.models` (src/providers/model_fallback.py); the footer names the one that answered.
        from src.providers.model_fallback import fallback_lite_llm

        api_key = self._resolve_api_key(spec, required=not spec.api_key_optional)

        def _lite(name: str) -> str:
            return name if name.startswith("openai/") else f"openai/{name}"

        litellm_model = _lite(mname)
        kwargs: Dict[str, Any] = {
            "model": litellm_model,
            "api_key": api_key or "ollama",
        }
        if spec.api_base:
            kwargs["api_base"] = spec.api_base
        fallbacks = [] if model_name else [_lite(m) for m in (spec.llm.models or []) if _lite(m) != litellm_model]
        return fallback_lite_llm(fallbacks, **kwargs)

    # ------------------------------------------------------------------
    # 2. Direct LLM Client Factory (for query rewriting & wiki compilation)
    # ------------------------------------------------------------------
    def get_llm_client(
        self,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> BaseLLMClient:
        pname = provider_name or self.active_llm_provider
        spec = self._get_spec(pname)
        env_override = self.settings.active_llm_model if pname == self.active_llm_provider else ""
        mname = model_name or env_override or spec.llm.default_model
        if not mname:
            raise ValueError(f"No LLM model configured for provider '{pname}'.")

        api_key = self._resolve_api_key(spec, required=not spec.api_key_optional)
        if spec.kind == "google_gemini":
            return GeminiLLMClient(
                provider_name=pname,
                model_name=mname,
                api_key=api_key,
                default_temperature=spec.llm.temperature,
                default_max_tokens=spec.llm.max_tokens,
                usage_db_url=self.settings.database_url,
            )

        if not spec.api_base:
            raise ValueError(f"Provider '{pname}' requires 'api_base' in providers.yaml.")
        return OpenAICompatibleLLMClient(
            provider_name=pname,
            model_name=mname,
            api_base=spec.api_base,
            api_key=api_key,
            default_temperature=spec.llm.temperature,
            default_max_tokens=spec.llm.max_tokens,
            usage_db_url=self.settings.database_url,
        )

    def resolve_llm_model(
        self,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        fast: bool = False,
    ) -> tuple[str, str]:
        """Return `(provider_name, resolved_model_id)` for default or fast LLM tier."""
        pname = provider_name or self.active_llm_provider
        spec = self._get_spec(pname)
        if fast:
            env_fast = (
                getattr(self.settings, "active_fast_llm_model", None)
                if pname == self.active_llm_provider
                else ""
            )
            env_default = self.settings.active_llm_model if pname == self.active_llm_provider else ""
            mname = model_name or env_fast or spec.llm.fast_model or env_default or spec.llm.default_model
        else:
            env_override = self.settings.active_llm_model if pname == self.active_llm_provider else ""
            mname = model_name or env_override or spec.llm.default_model
        if not mname:
            raise ValueError(f"No LLM model configured for provider '{pname}'.")
        return pname, mname

    def get_fast_llm_client(
        self,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> BaseLLMClient:
        """Fast/small model tier (doc 10 §5.3a): used first for Hinglish query rewrite only."""
        pname, mname = self.resolve_llm_model(
            provider_name=provider_name, model_name=model_name, fast=True
        )
        return self.get_llm_client(provider_name=pname, model_name=mname)

    # ------------------------------------------------------------------
    # 3. Embedder Factory
    # ------------------------------------------------------------------
    def get_embedder(
        self,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
        allow_offline_fallback: bool = False,
    ) -> BaseEmbedder:
        pname = provider_name or self.active_embed_provider
        if pname == "offline_hash":
            return DeterministicHashEmbedder()

        spec = self._get_spec(pname)
        env_override = self.settings.active_embed_model if pname == self.active_embed_provider else ""
        mname = model_name or env_override or spec.embeddings.default_model
        if not mname:
            raise ValueError(f"No embedding model configured for provider '{pname}'.")

        api_key = self._resolve_api_key(spec, required=not (allow_offline_fallback or spec.api_key_optional))
        if not api_key and allow_offline_fallback and not spec.api_key_optional:
            return DeterministicHashEmbedder(dimensions=256)

        def _pick(env_val, spec_val, default_val):
            return env_val if env_val is not None else (spec_val if spec_val is not None else default_val)

        default_sync_batch = 100 if spec.kind == "google_gemini" else 64
        batch_kwargs = {
            "batch_size": int(_pick(getattr(self.settings, "embed_batch_size", None), spec.embeddings.batch_size, default_sync_batch)),
            "concurrency": int(_pick(getattr(self.settings, "embed_concurrency", None), spec.embeddings.concurrency, 4)),
            "batch_mode": str(_pick(getattr(self.settings, "embed_batch_mode", None), spec.embeddings.batch_mode, "batch_api" if spec.kind == "google_gemini" else "sync")),
            "batch_min_texts": int(_pick(getattr(self.settings, "embed_batch_min_texts", None), spec.embeddings.batch_min_texts, 2)),
            "batch_poll_interval": float(_pick(getattr(self.settings, "embed_batch_poll_seconds", None), spec.embeddings.batch_poll_interval, 5.0)),
            "batch_timeout_seconds": float(_pick(getattr(self.settings, "embed_batch_timeout_seconds", None), spec.embeddings.batch_timeout_seconds, 1800.0)),
            "batch_fallback_to_sync": bool(_pick(getattr(self.settings, "embed_batch_fallback_to_sync", None), spec.embeddings.batch_fallback_to_sync, True)),
        }

        if spec.kind == "google_gemini":
            return GeminiEmbedder(
                provider_name=pname,
                model_name=mname,
                dimensions=spec.embeddings.dimensions,
                api_key=api_key,
                usage_db_url=self.settings.database_url,
                **batch_kwargs,
            )

        if not spec.api_base:
            raise ValueError(f"Provider '{pname}' requires 'api_base' for embeddings.")
        return OpenAICompatibleEmbedder(
            provider_name=pname,
            model_name=mname,
            dimensions=spec.embeddings.dimensions,
            api_base=spec.api_base,
            api_key=api_key,
            input_type_supported=spec.embeddings.input_type_supported,
            truncate=spec.embeddings.truncate,
            usage_db_url=self.settings.database_url,
            **batch_kwargs,
        )

    # ------------------------------------------------------------------
    # 4. Reranker Factory
    # ------------------------------------------------------------------
    def get_reranker(
        self,
        provider_name: Optional[str] = None,
        model_name: Optional[str] = None,
    ) -> BaseReranker:
        pname = provider_name or self.active_rerank_provider
        if not pname or pname in ("none", "noop"):
            return NoOpReranker("disabled")

        spec = self._get_spec(pname)
        env_override = self.settings.active_rerank_model if pname == self.active_rerank_provider else ""
        mname = model_name or env_override or spec.reranker.default_model
        if not mname or not spec.reranker.endpoint:
            return NoOpReranker(f"no-reranker-for-{pname}")

        api_key = self._resolve_api_key(spec, required=False)
        if not api_key:
            return NoOpReranker(f"missing-key-{spec.api_key_env}")

        return NvidiaNimReranker(
            provider_name=pname,
            model_name=mname,
            endpoint=spec.reranker.endpoint,
            api_key=api_key,
            usage_db_url=self.settings.database_url,
        )

    def summary(self) -> Dict[str, Any]:
        """Return active provider configuration for CLI/status display."""
        llm_spec = self._get_spec(self.active_llm_provider)
        emb_spec = self._get_spec(self.active_embed_provider)
        rr_spec = (
            self.config.providers.get(self.active_rerank_provider)
            if self.active_rerank_provider not in ("none", "noop")
            else None
        )
        return {
            "llm": {
                "provider": self.active_llm_provider,
                "model": self.settings.active_llm_model or llm_spec.llm.default_model,
                "key_set": bool(os.getenv(llm_spec.api_key_env)) or llm_spec.api_key_optional,
            },
            "embeddings": {
                "provider": self.active_embed_provider,
                "model": self.settings.active_embed_model or emb_spec.embeddings.default_model,
                "dimensions": emb_spec.embeddings.dimensions,
                "key_set": bool(os.getenv(emb_spec.api_key_env)) or emb_spec.api_key_optional,
            },
            "reranker": {
                "provider": self.active_rerank_provider,
                "model": (
                    self.settings.active_rerank_model
                    or (rr_spec.reranker.default_model if rr_spec else None)
                ),
                "key_set": bool(rr_spec and os.getenv(rr_spec.api_key_env)),
            },
            "registered_providers": sorted(self.config.providers.keys()),
        }


_registry_singleton: Optional[ProviderRegistry] = None


def get_provider_registry(refresh: bool = False) -> ProviderRegistry:
    global _registry_singleton
    if _registry_singleton is None or refresh:
        _registry_singleton = ProviderRegistry()
    return _registry_singleton
