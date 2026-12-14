from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parent.parent

# LiteLLM downloads its model cost map from GitHub when it is first imported; on a slow or offline network that times
# out and prints a warning. The cost map shipped with the package is enough here, so use it unless the environment
# or .env says otherwise. Set LITELLM_LOCAL_MODEL_COST_MAP=False to download it again.
if "LITELLM_LOCAL_MODEL_COST_MAP" not in os.environ:
    from dotenv import dotenv_values

    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = (
        dotenv_values(ROOT_DIR / ".env").get("LITELLM_LOCAL_MODEL_COST_MAP") or "True"
    )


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

    # Deployment profile. In production, pg_textsearch (BM25) is required and init-db fails without it.
    app_env: str = Field(default="development", alias="APP_ENV")
    require_pg_textsearch: Optional[bool] = Field(default=None, alias="REQUIRE_PG_TEXTSEARCH")

    # Compose root agent pipelines as ADK Workflows (sub-agent pipelines stay legacy Sequential/Parallel agents)
    adk_use_workflow: bool = Field(default=False, alias="ADK_USE_WORKFLOW")

    # Per-claim support check (checker first, optional LLM judge for disputed pairs)
    enable_support_check: bool = Field(default=True, alias="ENABLE_SUPPORT_CHECK")
    strict_support: bool = Field(default=False, alias="STRICT_SUPPORT")
    support_min_overlap: float = Field(default=0.5, alias="SUPPORT_MIN_OVERLAP")
    support_dispute_band: float = Field(default=0.2, alias="SUPPORT_DISPUTE_BAND")
    use_llm_support_judge: bool = Field(default=False, alias="USE_LLM_SUPPORT_JUDGE")
    support_use_embeddings: bool = Field(default=True, alias="SUPPORT_USE_EMBEDDINGS")
    support_sim_high: float = Field(default=0.75, alias="SUPPORT_SIM_HIGH")
    support_sim_low: float = Field(default=0.35, alias="SUPPORT_SIM_LOW")

    # Phase 5A hardening. Everything below is OFF (or the previous behaviour) by default; see docs/eval/PHASE5A_HARDENING.md.
    # ANSWER_PROFILE=production switches on strict support, the LLM judge and the critic gate together (explicit opt-in only).
    answer_profile: str = Field(default="default", alias="ANSWER_PROFILE")
    # Fresh-context critic: one independent temperature-0 call per claim, sees only (claim + cited span)
    critic_gate: bool = Field(default=False, alias="CRITIC_GATE")
    critic_scope: str = Field(default="disputed", alias="CRITIC_SCOPE")  # disputed | all
    critic_fail_closed: bool = Field(default=False, alias="CRITIC_FAIL_CLOSED")
    critic_provider: Optional[str] = Field(default=None, alias="CRITIC_PROVIDER")
    critic_model: Optional[str] = Field(default=None, alias="CRITIC_MODEL")
    # CRAG low-confidence loop (HyDE + second pass, then abstain / clarify). Eval-gated: off by default.
    enable_crag: bool = Field(default=False, alias="ENABLE_CRAG")
    crag_min_top3_score: float = Field(default=0.0, alias="CRAG_MIN_TOP3_SCORE")  # cross-encoder logit scale; calibrate on the golden set
    crag_on_low: str = Field(default="abstain", alias="CRAG_ON_LOW")  # abstain | clarify
    # Tiered CAG (single small scope preloaded, otherwise hybrid search). Eval-gated: off by default.
    enable_cag_tier: bool = Field(default=False, alias="ENABLE_CAG_TIER")
    cag_token_threshold: int = Field(default=100_000, alias="CAG_TOKEN_THRESHOLD")
    # Wrap retrieved code / PDF text / MCP output in <source_data> delimiters (security control: leave on)
    source_data_sandbox: bool = Field(default=True, alias="SOURCE_DATA_SANDBOX")

    # Fusion weights. Unset = the built-in defaults (trigram symbol weight 1.2, RRF k = 60, from the retrieval research). Order of
    # precedence: `fusion_weights.json` in DATA_DIR (written by `qa_kb.py tune-fusion --apply`), then these, then the defaults.
    fusion_symbol_weight: Optional[float] = Field(default=None, alias="FUSION_SYMBOL_WEIGHT")
    fusion_rrf_k: Optional[float] = Field(default=None, alias="FUSION_RRF_K")

    # Knobs that used to be read straight from the OS environment (so a value in `.env` was silently ignored). They now live
    # here with their defaults; a real environment variable still wins over `.env`, and `.env` wins over the default.
    # Lesson promotion: two_confirmations (default, doc 03 Phase 5A) | single_run (the older, weaker rule)
    lesson_promotion_mode: str = Field(default="two_confirmations", alias="LESSON_PROMOTION_MODE")
    lesson_required_confirmations: int = Field(default=2, alias="LESSON_REQUIRED_CONFIRMATIONS")
    # Vision triage of failure screenshots: unset = the first provider in providers.yaml that has `llm.vision_model` and a key
    vision_provider: Optional[str] = Field(default=None, alias="VISION_PROVIDER")
    vision_model: Optional[str] = Field(default=None, alias="VISION_MODEL")
    # Knowledge MCP server: stdio for a local agent; http-style transports listen on host:port
    mcp_transport: str = Field(default="stdio", alias="MCP_TRANSPORT")
    mcp_host: str = Field(default="127.0.0.1", alias="MCP_HOST")
    mcp_port: int = Field(default=8000, alias="MCP_PORT")
    # Pseudo-project prefix of framework packs. Only the tests change it (so they can never touch a real pack).
    framework_pack_prefix: str = Field(default="_fw_", alias="FRAMEWORK_PACK_PREFIX")

    # Webhooks and integrations (all off until configured)
    webhook_secret: Optional[str] = Field(default=None, alias="WEBHOOK_SECRET")
    webhook_config_path: Path = Field(default=ROOT_DIR / "webhooks.yaml", alias="WEBHOOK_CONFIG_PATH")
    # Nightly KB reconciliation scheduler (hosted in serve-webhook) & post-test-run auto-promotion
    nightly_reconcile_enabled: bool = Field(default=True, alias="NIGHTLY_RECONCILE_ENABLED")
    nightly_reconcile_interval_hours: float = Field(default=24.0, alias="NIGHTLY_RECONCILE_INTERVAL_HOURS")
    nightly_reconcile_repair: bool = Field(default=False, alias="NIGHTLY_RECONCILE_REPAIR")
    nightly_gc_expire: bool = Field(default=True, alias="NIGHTLY_GC_EXPIRE")
    nightly_gc_purge: bool = Field(default=False, alias="NIGHTLY_GC_PURGE")
    nightly_gc_retention_days: int = Field(default=14, alias="NIGHTLY_GC_RETENTION_DAYS")
    nightly_gc_max_share: float = Field(default=0.20, alias="NIGHTLY_GC_MAX_SHARE")
    auto_promote_lessons: bool = Field(default=True, alias="AUTO_PROMOTE_LESSONS")
    github_token: Optional[str] = Field(default=None, alias="GITHUB_TOKEN")
    jira_base_url: Optional[str] = Field(default=None, alias="JIRA_BASE_URL")
    jira_email: Optional[str] = Field(default=None, alias="JIRA_EMAIL")
    jira_api_token: Optional[str] = Field(default=None, alias="JIRA_API_TOKEN")
    jira_project_key: Optional[str] = Field(default=None, alias="JIRA_PROJECT_KEY")
    linear_api_key: Optional[str] = Field(default=None, alias="LINEAR_API_KEY")
    linear_team_id: Optional[str] = Field(default=None, alias="LINEAR_TEAM_ID")

    # Dynamic provider selection (overrides providers.yaml defaults when set)
    active_llm_provider: Optional[str] = Field(default=None, alias="ACTIVE_LLM_PROVIDER")
    active_embed_provider: Optional[str] = Field(default=None, alias="ACTIVE_EMBED_PROVIDER")
    active_rerank_provider: Optional[str] = Field(default=None, alias="ACTIVE_RERANK_PROVIDER")

    # Optional model overrides
    active_llm_model: Optional[str] = Field(default=None, alias="ACTIVE_LLM_MODEL")
    active_fast_llm_model: Optional[str] = Field(default=None, alias="ACTIVE_FAST_LLM_MODEL")
    active_embed_model: Optional[str] = Field(default=None, alias="ACTIVE_EMBED_MODEL")
    active_rerank_model: Optional[str] = Field(default=None, alias="ACTIVE_RERANK_MODEL")

    # Storage paths
    data_dir: Path = Field(default=ROOT_DIR / "data", alias="DATA_DIR")
    default_project_slug: str = Field(default="demo-project", alias="DEFAULT_PROJECT_SLUG")

    # Feature toggles
    enable_hinglish_rewrite: bool = Field(default=True, alias="ENABLE_HINGLISH_REWRITE")
    enable_glossary_expansion: bool = Field(default=True, alias="ENABLE_GLOSSARY_EXPANSION")
    auto_glossary_propose: bool = Field(default=True, alias="AUTO_GLOSSARY_PROPOSE")
    glossary_max_identifiers: int = Field(default=8, alias="GLOSSARY_MAX_IDENTIFIERS")
    # Exact-match re-verified answer cache (doc 10 §4): OFF by default
    enable_query_cache: bool = Field(default=False, alias="ENABLE_QUERY_CACHE")
    # Shadow-mode paired comparison for fast_model on single mode (doc 10 §5.4): OFF by default
    enable_fast_model_shadow: bool = Field(default=False, alias="ENABLE_FAST_MODEL_SHADOW")
    # Multi-turn session tool-result clearing threshold (doc 10 §6.3)
    session_clear_tools_tokens: int = Field(default=32000, alias="SESSION_CLEAR_TOOLS_TOKENS")
    enable_chat_turn_log: bool = Field(default=True, alias="ENABLE_CHAT_TURN_LOG")
    enable_model_usage_log: bool = Field(default=True, alias="ENABLE_MODEL_USAGE_LOG")
    # Phase 5B/5F durability (all safe by default)
    # Optional second compaction step: summarise OLDER turns when history is still over the trigger. OFF by default.
    enable_session_summary: bool = Field(default=False, alias="ENABLE_SESSION_SUMMARY")
    session_summary_tokens: int = Field(default=48000, alias="SESSION_SUMMARY_TOKENS")
    # A `building` snapshot with no live owner for this many minutes is stale (may be cleared, never the active one).
    ingest_stale_building_minutes: int = Field(default=120, alias="INGEST_STALE_BUILDING_MINUTES")
    ingest_auto_resume: bool = Field(default=True, alias="INGEST_AUTO_RESUME")
    ingest_embed_batch_size: int = Field(default=256, alias="INGEST_EMBED_BATCH_SIZE")
    embed_batch_size: Optional[int] = Field(default=None, alias="EMBED_BATCH_SIZE")
    embed_concurrency: Optional[int] = Field(default=None, alias="EMBED_CONCURRENCY")
    embed_batch_mode: Optional[str] = Field(default=None, alias="EMBED_BATCH_MODE")
    embed_batch_min_texts: Optional[int] = Field(default=None, alias="EMBED_BATCH_MIN_TEXTS")
    embed_batch_poll_seconds: Optional[float] = Field(default=None, alias="EMBED_BATCH_POLL_SECONDS")
    embed_batch_timeout_seconds: Optional[float] = Field(default=None, alias="EMBED_BATCH_TIMEOUT_SECONDS")
    embed_batch_fallback_to_sync: Optional[bool] = Field(default=None, alias="EMBED_BATCH_FALLBACK_TO_SYNC")
    # Units embedded and flushed per slice (memory bound only; every unit is always covered). None = module default of 5000.
    ingest_embed_flush_size: Optional[int] = Field(default=None, alias="INGEST_EMBED_FLUSH_SIZE")
    # Vector branch of hybrid search. Turn off only to measure what the vectors add (`eval --vector-compare` does it for you).
    enable_vector_branch: bool = Field(default=True, alias="ENABLE_VECTOR_BRANCH")
    # `search` reports `vector_coverage_low:<ratio>` in `degraded` when fewer than this share of the units in scope has a vector
    # (ignored for projects smaller than `vector_coverage_min_units`, where one refused chunk would be noise).
    vector_coverage_warn: float = Field(default=0.9, alias="VECTOR_COVERAGE_WARN")
    vector_coverage_min_units: int = Field(default=20, alias="VECTOR_COVERAGE_MIN_UNITS")
    # ask_data: an agent writes a read-only SQL query for exact questions that `query_facts` has no query_type for.
    # It sees only views scoped to one project's active snapshot, runs in a READ ONLY transaction, and returns the SQL it ran.
    # When the citation gate rejects a draft only because some lines cite a span no tool returned, keep the verified lines and say
    # which were removed (instead of replacing the whole answer by "No evidence found"). Always off under ANSWER_PROFILE=production.
    salvage_partial_answers: bool = Field(default=True, alias="SALVAGE_PARTIAL_ANSWERS")
    enable_ask_data: bool = Field(default=True, alias="ENABLE_ASK_DATA")
    ask_data_max_rows: int = Field(default=100, alias="ASK_DATA_MAX_ROWS")
    ask_data_timeout_ms: int = Field(default=8000, alias="ASK_DATA_TIMEOUT_MS")
    # The working-memory index (short notes from people and earlier sessions) is put in front of every question as untrusted context.
    memory_auto_inject: bool = Field(default=True, alias="MEMORY_AUTO_INJECT")
    memory_inject_max_chars: int = Field(default=1500, alias="MEMORY_INJECT_MAX_CHARS")
    # The system writes working-memory notes itself (ingest result, task, abstained question, concept approved / stale): src/ingestion/auto_memory.py
    auto_memory_notes: bool = Field(default=True, alias="AUTO_MEMORY_NOTES")
    # "What is going on?" questions get a separate answer built from the notes, labelled "Working memory se (unverified)", never grounded
    allow_working_memory_answers: bool = Field(default=True, alias="ALLOW_WORKING_MEMORY_ANSWERS")
    # Optional OCR for image-only PDF pages (needs the tesseract binary + pytesseract/Pillow + a renderer; skipped if absent)
    enable_pdf_ocr: bool = Field(default=False, alias="ENABLE_PDF_OCR")
    enable_context_prefixes: bool = Field(default=False, alias="ENABLE_CONTEXT_PREFIXES")
    enable_wiki_llm_compile: bool = Field(default=True, alias="ENABLE_WIKI_LLM_COMPILE")
    # Automatically trigger Google ADK parallel framework research during ingest-repo / ingest-project
    # when a detected framework has an allowlisted seed list but no fresh verified pack yet.
    auto_framework_research: bool = Field(default=False, alias="AUTO_FRAMEWORK_RESEARCH")
    framework_research_concurrency: int = Field(default=5, alias="FRAMEWORK_RESEARCH_CONCURRENCY")
    # When true, an answer that still fails citation verification after one retry is replaced
    # by an explicit abstention. When false, it is returned with grounded=false.
    strict_grounding: bool = Field(default=True, alias="STRICT_GROUNDING")

    @property
    def pg_textsearch_required(self) -> bool:
        if self.require_pg_textsearch is not None:
            return bool(self.require_pg_textsearch)
        return self.app_env.strip().lower() in {"production", "prod"}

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
