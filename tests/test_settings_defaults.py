from __future__ import annotations

"""
The project must run with an EMPTY environment and an EMPTY `.env`: every setting has a default in `src/config.py`.
Only secrets (API keys, WEBHOOK_SECRET, DATABASE_URL credentials) are the user's to supply.

These tests also keep `.env.example` honest: every setting is documented there, with its default.
"""

from pathlib import Path

import pytest

from src.config import ROOT_DIR, AppSettings


def _clean_env(monkeypatch) -> None:
    for field in AppSettings.model_fields.values():
        monkeypatch.delenv(field.alias or "", raising=False)


def test_settings_build_from_an_empty_environment_and_an_empty_env_file(monkeypatch):
    _clean_env(monkeypatch)
    s = AppSettings(_env_file=None)
    # storage, database and configuration files
    assert s.database_url.startswith("postgresql://") and Path(s.providers_config_path).exists() and Path(s.agent_mcp_config_path).exists()
    assert s.data_dir == ROOT_DIR / "data" and s.raw_dir.name == "raw" and s.wiki_dir.name == "wiki"
    # answer safety defaults: the sandbox and strict grounding are on, the experimental gates are off
    assert s.source_data_sandbox is True and s.strict_grounding is True
    assert (s.critic_gate, s.enable_crag, s.enable_cag_tier, s.strict_support, s.use_llm_support_judge) == (False, False, False, False, False)
    assert s.enable_support_check is True and s.support_use_embeddings is True and (s.support_min_overlap, s.support_sim_high, s.support_sim_low) == (0.5, 0.75, 0.35)
    # knowledge management: useful features on, risky ones off
    assert (s.enable_glossary_expansion, s.auto_glossary_propose, s.glossary_max_identifiers) == (True, True, 8)
    assert (s.enable_query_cache, s.enable_fast_model_shadow, s.enable_session_summary) == (False, False, False)
    assert (s.nightly_reconcile_enabled, s.nightly_reconcile_repair, s.nightly_gc_expire, s.nightly_gc_purge) == (True, False, True, False)
    assert (s.nightly_gc_retention_days, s.nightly_gc_max_share, s.auto_promote_lessons) == (14, 0.2, True)
    # ingest, embedding and vector search
    assert (s.ingest_auto_resume, s.ingest_stale_building_minutes, s.enable_vector_branch, s.vector_coverage_warn) == (True, 120, True, 0.9)
    assert s.ingest_embed_batch_size >= 1 and s.enable_pdf_ocr is False
    # the knobs that used to need an OS environment variable
    assert (s.lesson_promotion_mode, s.lesson_required_confirmations) == ("two_confirmations", 2)
    assert (s.mcp_transport, s.mcp_host, s.mcp_port, s.framework_pack_prefix) == ("stdio", "127.0.0.1", 8000, "_fw_")
    assert s.vision_provider is None and s.vision_model is None
    # secrets have NO default: nothing is ever invented for them
    assert s.webhook_secret is None and s.github_token is None and s.jira_api_token is None and s.linear_api_key is None


def test_unset_fusion_weights_resolve_to_the_research_defaults(monkeypatch, tmp_path: Path):
    from src.retrieval.hybrid_search import DEFAULT_RRF_K, DEFAULT_SYMBOL_WEIGHT, fusion_params

    _clean_env(monkeypatch)
    s = AppSettings(_env_file=None, DATA_DIR=str(tmp_path))  # an empty data dir: no tune-fusion output yet
    assert (s.fusion_symbol_weight, s.fusion_rrf_k) == (None, None)
    assert fusion_params(s) == (DEFAULT_SYMBOL_WEIGHT, DEFAULT_RRF_K) == (1.2, 60.0)
    (tmp_path / "fusion_weights.json").write_text('{"symbol_weight": 1.5, "rrf_k": 40}', encoding="utf-8")
    assert fusion_params(s) == (1.5, 40.0)  # `tune-fusion --apply` output wins over the defaults


def test_values_in_the_env_file_now_reach_the_modules_that_used_to_read_only_the_os_environment(monkeypatch, tmp_path: Path):
    from src.execution.vision_triage import load_vision_config
    from src.ingestion import lesson_trust as lt

    _clean_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text("LESSON_PROMOTION_MODE=single_run\nLESSON_REQUIRED_CONFIRMATIONS=3\nVISION_PROVIDER=openai\nVISION_MODEL=my-vision\n", encoding="utf-8")
    s = AppSettings(_env_file=str(env_file))
    assert lt.promotion_mode(s) == lt.SINGLE_RUN and lt.required_confirmations(s) == 3
    cfg = load_vision_config(s)
    assert cfg["provider"] == "openai" and cfg["model"] == "my-vision"

    # a real environment variable still wins over `.env`, and an empty `.env` gives the defaults
    monkeypatch.setenv("LESSON_PROMOTION_MODE", "two_confirmations")
    assert lt.promotion_mode(s) == lt.TWO_CONFIRMATIONS
    monkeypatch.delenv("LESSON_PROMOTION_MODE")
    empty = AppSettings(_env_file=None)
    assert lt.promotion_mode(empty) == lt.TWO_CONFIRMATIONS and lt.required_confirmations(empty) == 2


def test_pack_prefix_default_and_override(monkeypatch):
    from src.frameworks.registry import pack_id

    _clean_env(monkeypatch)
    from src.config import get_settings

    get_settings.cache_clear()
    assert pack_id("magento2", "2.4.7") == "_fw_magento2_2_4"
    monkeypatch.setenv("FRAMEWORK_PACK_PREFIX", "_fwtest_")
    assert pack_id("magento2", "2.4.7") == "_fwtest_magento2_2_4"  # what the test suite relies on to never touch a real pack
    get_settings.cache_clear()


def test_mcp_server_defaults_come_from_settings(monkeypatch):
    import mcp_servers.knowledge_mcp.server as srv

    _clean_env(monkeypatch)
    seen = {}

    class _Server:
        def run(self, transport, **kw):
            seen["transport"], seen["kw"] = transport, kw

    monkeypatch.setattr(srv, "server", _Server())
    from src.config import get_settings

    get_settings.cache_clear()
    srv.main()
    assert seen["transport"] == "stdio"
    monkeypatch.setenv("MCP_HOST", "0.0.0.0")
    srv.main("streamable-http")
    assert seen["transport"] == "streamable-http" and seen["kw"] == {"host": "0.0.0.0", "port": 8000}
    get_settings.cache_clear()


def test_every_setting_is_documented_in_env_example_with_its_default():
    text = (ROOT_DIR / ".env.example").read_text(encoding="utf-8")
    assert text.startswith("# Every variable in this file is OPTIONAL")
    missing = [f.alias for f in AppSettings.model_fields.values() if f.alias and f.alias not in text]
    assert not missing, f"settings that .env.example does not mention: {missing}"
    # and the documented default of a few important ones is the real default
    s = AppSettings(_env_file=None)
    for line in ("# NIGHTLY_GC_RETENTION_DAYS=14", "# VECTOR_COVERAGE_WARN=0.9", "# SOURCE_DATA_SANDBOX=true", "# LESSON_PROMOTION_MODE=two_confirmations",
                 "# FUSION_SYMBOL_WEIGHT=1.2", "# FUSION_RRF_K=60", "# INGEST_EMBED_FLUSH_SIZE=5000"):
        assert line in text, line
    assert (s.nightly_gc_retention_days, s.vector_coverage_warn, s.source_data_sandbox) == (14, 0.9, True)
