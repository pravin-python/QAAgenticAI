from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from src.db.schema import init_database
from src.providers.embeddings import GeminiEmbedder, OpenAICompatibleEmbedder
from src.providers.llm import GeminiLLMClient, OpenAICompatibleLLMClient
from src.providers.reranker import NvidiaNimReranker
from src.providers.usage_tracker import flush_model_usage_logs, summarize_model_usage, usage_scope


def test_model_usage_log_tracks_exact_and_estimated_tokens_non_blocking(kb_env, monkeypatch):
    init_database(kb_env.database_url)
    # 1. OpenAI-compatible LLM (exact usage)
    import openai as real_openai

    class _FakeOAI:
        def __init__(self, **kw):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **kw: SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
                        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30, total_tokens=150),
                    )
                )
            )
            self.embeddings = SimpleNamespace(
                create=lambda **kw: SimpleNamespace(
                    data=[SimpleNamespace(index=i, embedding=[0.1, 0.2, 0.3]) for i, _ in enumerate(kw["input"])],
                    usage=SimpleNamespace(prompt_tokens=44, total_tokens=44),
                )
            )

    monkeypatch.setattr(real_openai, "OpenAI", _FakeOAI)

    # 2. Gemini LLM (exact usage_metadata) + Gemini JSONL Batch (exact tokenCount)
    import google.genai as real_genai

    class _FakeGeminiClient:
        def __init__(self, **kw):
            self.models = SimpleNamespace(
                generate_content=lambda **kw: SimpleNamespace(
                    text="gemini answer",
                    usage_metadata=SimpleNamespace(prompt_token_count=200, candidates_token_count=50, total_token_count=250),
                ),
                embed_content=lambda **kw: SimpleNamespace(
                    embeddings=[SimpleNamespace(values=[0.5, 0.6, 0.7]) for _ in kw["contents"]]
                ),
            )
            self.files = SimpleNamespace(
                upload=lambda *, file, config=None: SimpleNamespace(name="files/in_tok_1"),
                download=lambda *, file: "\n".join(
                    [
                        json.dumps({"key": "request_0", "response": {"tokenCount": 75, "embedding": {"values": [0.1, 0.2, 0.3]}}}),
                        json.dumps({"key": "request_1", "response": {"tokenCount": 85, "embedding": {"values": [0.4, 0.5, 0.6]}}}),
                    ]
                ).encode("utf-8"),
                delete=lambda *, name: None,
            )
            self.batches = SimpleNamespace(
                create_embeddings=lambda **kw: SimpleNamespace(
                    name="batches/tok_1",
                    state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
                    done=True,
                    dest=SimpleNamespace(file_name="files/out_tok_1"),
                )
            )

    monkeypatch.setattr(real_genai, "Client", _FakeGeminiClient)

    # 3. NVIDIA NIM Reranker (omits usage -> estimated fallback)
    import httpx

    class _FakeHttpxResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"rankings": [{"index": 0, "logit": 4.2}, {"index": 1, "logit": 1.1}]}

    class _FakeHttpxClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            return _FakeHttpxResp()

    monkeypatch.setattr(httpx, "Client", _FakeHttpxClient)

    # Run all calls inside `usage_scope` (including multi-thread sync waves) and verify queue does not block
    t0 = time.perf_counter()
    with usage_scope(project_id="proj_tok", snapshot_id=77, database_url=kb_env.database_url):
        oai_llm = OpenAICompatibleLLMClient("nvidia", "llama-3.3-70b", "http://x/v1", "k", usage_db_url=kb_env.database_url)
        assert oai_llm.complete("Where is checkout?") == "ok"

        gem_llm = GeminiLLMClient("gemini", "gemini-2.5-flash", "k", usage_db_url=kb_env.database_url)
        assert gem_llm.complete("Summarize rule") == "gemini answer"

        # Force 2 parallel sync batches to confirm ThreadPoolExecutor preserves usage_scope context
        nv_emb = OpenAICompatibleEmbedder(
            "nvidia", "nemotron-embed", 3, "http://x/v1", "k", batch_size=2, concurrency=2, batch_mode="sync",
            usage_db_url=kb_env.database_url,
        )
        assert len(nv_emb.embed_texts(["u1", "u2", "u3"], input_type="passage")) == 3

        gem_emb = GeminiEmbedder(
            "gemini", "gemini-embedding-001", 3, "k", batch_mode="batch_api", batch_min_texts=2,
            usage_db_url=kb_env.database_url,
        )
        assert len(gem_emb.embed_texts(["g1", "g2"], input_type="passage")) == 2

        rr = NvidiaNimReranker("nvidia", "nvidia/nemotron-3.5-rerank-1b", "http://x/rerank", "k", usage_db_url=kb_env.database_url)
        assert len(rr.rerank("checkout price", ["a" * 40, "b" * 40])) == 2

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 5000.0  # fast non-blocking queueing

    summary = summarize_model_usage(project_id="proj_tok", days=7, database_url=kb_env.database_url)
    totals = summary["totals"]
    assert totals["total_calls"] == 6  # 1 OAI llm + 1 Gemini llm + 2 NV sync embed waves + 1 Gem batch + 1 rerank
    # Exact tokens: OAI llm (120+30=150) + Gem llm (200+50=250) + 2 NV embed waves (44+44=88) + Gem batch (75+85=160)
    # Plus estimated rerank (len("checkout price") + 40 + 40 = 94 chars // 4 = 23)
    assert totals["input_tokens"] == 120 + 200 + 88 + 160 + 23
    assert totals["output_tokens"] == 30 + 50
    assert totals["total_tokens"] == 150 + 250 + 88 + 160 + 23
    assert totals["estimated_calls"] == 1

    by_key = {(r["provider"], r["model_name"], r["role"], r["operation"]): r for r in summary["by_model"]}
    assert by_key[("gemini", "gemini-embedding-001", "embed", "embed_batch")]["input_tokens"] == 160
    assert by_key[("gemini", "gemini-embedding-001", "embed", "embed_batch")]["estimated_calls"] == 0
    assert by_key[("nvidia", "nemotron-embed", "embed", "embed_sync")]["calls"] == 2
    assert by_key[("nvidia", "nvidia/nemotron-3.5-rerank-1b", "rerank", "rerank")]["estimated_calls"] == 1


def test_token_usage_cli_command_prints_table(kb_env, monkeypatch):
    from typer.testing import CliRunner
    from src.cli import app
    from src.providers.usage_tracker import record_model_usage

    record_model_usage(
        provider="gemini",
        model_name="gemini-2.5-flash",
        role="llm",
        operation="generate_content",
        input_tokens=310,
        output_tokens=90,
        total_tokens=400,
        project_id="cli_proj",
        database_url=kb_env.database_url,
    )
    flush_model_usage_logs()
    monkeypatch.setattr("src.cli_eval.get_settings", lambda: kb_env)

    res = CliRunner().invoke(
        app,
        ["token-usage", "--project", "cli_proj", "--days", "7"],
        env={"COLUMNS": "160"},
    )
    assert res.exit_code == 0, res.output
    assert "gemini-2.5-flash" in res.output
    assert "400" in res.output
