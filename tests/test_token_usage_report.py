"""An ingest returns the tokens its own model calls used (`token_usage`), and the CLI/UI show it."""
from types import SimpleNamespace

from src.providers import usage_tracker
from src.providers.embeddings import GeminiEmbedder
from src.providers.usage_tracker import format_token_usage, with_token_usage


def test_decorator_adds_token_usage_for_the_calls_project(monkeypatch):
    seen = {}
    monkeypatch.setattr(usage_tracker, "usage_baseline", lambda db=None: seen.update(baseline_db=db) or 41)
    monkeypatch.setattr(usage_tracker, "usage_since",
                        lambda baseline, project, db=None: seen.update(since=(baseline, project, db)) or {"total_tokens": 7})

    @with_token_usage
    def ingest(project_id, repo_source, settings=None):
        return {"project_id": project_id, "snapshot_id": 3}

    out = ingest("car", "x", settings=SimpleNamespace(database_url="postgresql://db"))
    assert out["token_usage"] == {"total_tokens": 7}
    assert seen["baseline_db"] == "postgresql://db"
    assert seen["since"] == (41, "car", "postgresql://db")


def test_decorator_leaves_stats_alone_when_the_log_is_unavailable(monkeypatch):
    monkeypatch.setattr(usage_tracker, "usage_baseline", lambda db=None: None)
    monkeypatch.setattr(usage_tracker, "usage_since", lambda *a, **k: None)

    @with_token_usage
    def ingest(project_id):
        return {"project_id": project_id}

    assert "token_usage" not in ingest("car")


def test_format_token_usage_lists_roles_models_and_estimates():
    usage = {
        "total_tokens": 1_500_000, "estimated": True, "error_calls": 2,
        "by_role": {"embed": {"tokens": 1_400_000, "calls": 30, "items": 5000}, "llm": {"tokens": 100_000, "calls": 4, "items": 4}},
        "by_model": [{"provider": "gemini", "model": "gemini-embedding-2", "role": "embed", "total_tokens": 1_400_000}],
    }
    text = format_token_usage(usage)
    assert "1,500,000 total (some counts are estimates)" in text
    assert "1,400,000 tokens  (5,000 items in 30 calls)" in text
    assert "gemini/gemini-embedding-2 (embed): 1,400,000" in text
    assert "2 failed call(s) not counted" in text
    assert "not available" in format_token_usage(None)


def test_gemini_embedding_2_uses_the_call_level_token_count():
    emb = GeminiEmbedder("gemini", "gemini-embedding-2", 3, "k")
    rows = []
    emb._record_embed_usage = lambda **kw: rows.append(kw)

    class _Models:
        def embed_content(self, model, contents, config):
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=[0.1, 0.2, 0.3], statistics=None) for _ in contents],
                usage_metadata=SimpleNamespace(prompt_token_count=25),
            )

    emb._call_batch(SimpleNamespace(models=_Models()), ["a", "b"], "RETRIEVAL_DOCUMENT")
    assert rows[0]["input_tokens"] == 25 and rows[0]["tokens_estimated"] is False
