from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parent.parent


class AppSettings(BaseSettings):
    """Central runtime configuration loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = Field(
        default="postgresql://postgres:postgres@localhost:5432/qa_agentic_ai",
        alias="DATABASE_URL",
    )

    providers_config_path: Path = Field(
        default=ROOT_DIR / "providers.yaml",
        alias="PROVIDERS_CONFIG_PATH",
    )

    # External MCP servers for the ADK agents (see src/mcp_config.py)
    agent_mcp_config_path: Path = Field(
        default=ROOT_DIR / "agent_mcp.yaml",
        alias="AGENT_MCP_CONFIG_PATH",
    )

    # Dynamic provider selection (overrides providers.yaml defaults when set)
    active_llm_provider: Optional[str] = Field(default=None, alias="ACTIVE_LLM_PROVIDER")
    active_embed_provider: Optional[str] = Field(default=None, alias="ACTIVE_EMBED_PROVIDER")
    active_rerank_provider: Optional[str] = Field(default=None, alias="ACTIVE_RERANK_PROVIDER")

    # Optional model overrides
    active_llm_model: Optional[str] = Field(default=None, alias="ACTIVE_LLM_MODEL")
    active_embed_model: Optional[str] = Field(default=None, alias="ACTIVE_EMBED_MODEL")
    active_rerank_model: Optional[str] = Field(default=None, alias="ACTIVE_RERANK_MODEL")

    # Storage paths
    data_dir: Path = Field(default=ROOT_DIR / "data", alias="DATA_DIR")
    default_project_slug: str = Field(default="demo-project", alias="DEFAULT_PROJECT_SLUG")

    # Feature toggles
    enable_hinglish_rewrite: bool = Field(default=True, alias="ENABLE_HINGLISH_REWRITE")
    enable_context_prefixes: bool = Field(default=False, alias="ENABLE_CONTEXT_PREFIXES")
    enable_wiki_llm_compile: bool = Field(default=True, alias="ENABLE_WIKI_LLM_COMPILE")
    # When true, an answer that still fails citation verification after one retry is replaced
    # by an explicit abstention. When false, it is returned with grounded=false.
    strict_grounding: bool = Field(default=True, alias="STRICT_GROUNDING")

    @property
    def raw_dir(self) -> Path:
        return self.resolved_data_dir / "raw"

    @property
    def wiki_dir(self) -> Path:
        return self.resolved_data_dir / "wiki"

    @property
    def resolved_data_dir(self) -> Path:
        if self.data_dir.is_absolute():
            return self.data_dir
        return (ROOT_DIR / self.data_dir).resolve()


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    return AppSettings()
