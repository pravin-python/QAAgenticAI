from __future__ import annotations

from src.providers.embeddings import DeterministicHashEmbedder
from src.providers.models import LLMConfig, ProviderSpec
from src.providers.registry import ProviderRegistry


def test_default_provider_is_nvidia():
    registry = ProviderRegistry()
    assert registry.active_llm_provider == "nvidia"
    assert registry.active_embed_provider == "nvidia"
    assert registry.active_rerank_provider == "nvidia"
    assert set(["nvidia", "gemini", "openai", "ollama"]).issubset(
        set(registry.list_providers().keys())
    )


def test_dynamic_runtime_provider_registration(monkeypatch):
    registry = ProviderRegistry()
    registry.register_provider(
        "custom_vllm",
        ProviderSpec(
            kind="openai_compatible",
            api_base="http://localhost:8000/v1",
            api_key_env="CUSTOM_VLLM_KEY",
            api_key_optional=True,
            llm=LLMConfig(default_model="custom/coder-32b"),
        ),
    )
    client = registry.get_llm_client(provider_name="custom_vllm")
    assert client.provider_name == "custom_vllm"
    assert client.model_name == "custom/coder-32b"


def test_offline_hash_embedder_deterministic():
    emb = DeterministicHashEmbedder(dimensions=64)
    v1 = emb.embed_query("payment checkout service")
    v2 = emb.embed_query("payment checkout service")
    assert len(v1) == 64
    assert v1 == v2
