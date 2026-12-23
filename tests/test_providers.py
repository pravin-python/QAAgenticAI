from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from src.providers.embeddings import (
    DeterministicHashEmbedder,
    GeminiEmbedder,
    OpenAICompatibleEmbedder,
    _embed_batches_parallel,
)
from src.providers.models import LLMConfig, ProviderSpec
from src.providers.registry import ProviderRegistry


def test_default_providers_nvidia_llm_gemini_embeddings(monkeypatch):
    """The defaults come from providers.yaml, not from the developer's own `.env` (which may select another provider)."""
    from src.config import AppSettings

    for var in ("ACTIVE_LLM_PROVIDER", "ACTIVE_EMBED_PROVIDER", "ACTIVE_RERANK_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    registry = ProviderRegistry(settings=AppSettings(_env_file=None))
    assert registry.active_llm_provider == "nvidia"
    assert registry.active_embed_provider == "gemini"  # NVIDIA embeddings are unavailable; LLM + rerank stay on NVIDIA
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


def test_bulk_embedding_config_per_provider(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    registry = ProviderRegistry()

    nv = registry.get_embedder(provider_name="nvidia")
    gem = registry.get_embedder(provider_name="gemini")
    oai = registry.get_embedder(provider_name="openai")
    ol = registry.get_embedder(provider_name="ollama")

    assert (nv.batch_size, nv.concurrency, nv.batch_mode) == (64, 4, "batch_api")
    assert nv.uses_async_batch_api is True
    assert (gem.batch_size, gem.concurrency) == (100, 4)
    assert gem.batch_mode == "batch_api"
    assert gem.uses_async_batch_api is True
    assert gem.batch_min_texts == 2
    assert (oai.batch_size, oai.concurrency, oai.batch_mode) == (100, 4, "batch_api")
    assert (ol.batch_size, ol.concurrency, ol.batch_mode) == (32, 2, "sync")

    # Unified EMBED_* env overrides apply identically across all providers
    from src.config import AppSettings

    monkeypatch.setenv("EMBED_BATCH_MODE", "sync")
    monkeypatch.setenv("EMBED_CONCURRENCY", "2")
    monkeypatch.setenv("EMBED_BATCH_SIZE", "32")
    reg_override = ProviderRegistry(settings=AppSettings())
    nv_ovr = reg_override.get_embedder(provider_name="nvidia")
    gem_ovr = reg_override.get_embedder(provider_name="gemini")
    assert (nv_ovr.batch_size, nv_ovr.concurrency, nv_ovr.batch_mode) == (32, 2, "sync")
    assert (gem_ovr.batch_size, gem_ovr.concurrency, gem_ovr.batch_mode) == (32, 2, "sync")


def test_parallel_batches_preserve_order_and_gemini_bisection():
    # 1. Parallel batch runner executes concurrently and preserves exact order
    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def fake_worker(batch):
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        time.sleep(0.03)
        with lock:
            active["now"] -= 1
        return [[float(len(t)), float(idx)] for idx, t in enumerate(batch)]

    texts = [f"item_{i}" for i in range(12)]
    vecs = _embed_batches_parallel(texts, batch_size=3, concurrency=4, worker=fake_worker)
    assert len(vecs) == 12
    assert active["peak"] >= 2  # really ran multiple batches in parallel
    for i, t in enumerate(texts):
        assert vecs[i][0] == float(len(t))

    # 2. GeminiEmbedder binary bisection drops ONLY the single 400-rejected text
    gem = GeminiEmbedder("gemini", "gemini-embedding-001", 3, "fake-key", batch_size=10, concurrency=2)

    class _Err(Exception):
        status_code = 400

    class _FakeModels:
        def embed_content(self, *, model, contents, config):
            if "POISON" in contents:
                raise _Err("400 bad chunk")
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0, 2.0, 3.0]) for _ in contents])

    fake_client = SimpleNamespace(models=_FakeModels())
    out = gem._call_batch(fake_client, ["ok1", "POISON", "ok2", "ok3"], "RETRIEVAL_DOCUMENT")
    assert out == [[1.0, 2.0, 3.0], None, [1.0, 2.0, 3.0], [1.0, 2.0, 3.0]]


def test_gemini_jsonl_batch_api_upload_poll_download_and_dedup(monkeypatch):
    uploaded_payloads: list[str] = []
    deleted_files: list[str] = []
    batch_calls: list[dict] = []
    sync_calls: list[list[str]] = []
    poll_count = {"n": 0}
    fail_batch = {"flag": False}

    class _FakeFiles:
        def upload(self, *, file, config=None):
            uploaded_payloads.append(Path(file).read_text(encoding="utf-8"))
            return SimpleNamespace(name="files/in_batch_123")

        def download(self, *, file):
            assert file == "files/out_batch_123"
            # Returned out-of-order + includes 1 per-item error
            return "\n".join(
                [
                    json.dumps({"key": "request_2", "error": {"message": "too complex"}}),
                    json.dumps({"key": "request_1", "response": {"embedding": {"values": [0.2, 0.4, 0.6]}}}),
                    json.dumps({"key": "request_0", "response": {"embedding": {"values": [0.1, 0.3, 0.5]}}}),
                ]
            ).encode("utf-8")

        def delete(self, *, name):
            deleted_files.append(name)

    class _FakeBatches:
        def create_embeddings(self, *, model, src, config=None):
            batch_calls.append({"model": model, "src": src})
            return SimpleNamespace(name="batches/job_999", state=SimpleNamespace(name="JOB_STATE_QUEUED"), done=False)

        def get(self, *, name):
            poll_count["n"] += 1
            if fail_batch["flag"]:
                return SimpleNamespace(name=name, state=SimpleNamespace(name="JOB_STATE_FAILED"), done=True, error="boom")
            if poll_count["n"] == 1:
                return SimpleNamespace(name=name, state=SimpleNamespace(name="JOB_STATE_RUNNING"), done=False)
            return SimpleNamespace(
                name=name,
                state=SimpleNamespace(name="JOB_STATE_SUCCEEDED"),
                done=True,
                dest=SimpleNamespace(file_name="files/out_batch_123"),
            )

    class _FakeModels:
        def embed_content(self, *, model, contents, config):
            sync_calls.append(list(contents))
            return SimpleNamespace(
                embeddings=[SimpleNamespace(values=[0.9, 0.8, 0.7]) for _ in contents]
            )

    class _FakeClient:
        def __init__(self, **kwargs):
            self.files = _FakeFiles()
            self.batches = _FakeBatches()
            self.models = _FakeModels()

    import google.genai as real_genai

    monkeypatch.setattr(real_genai, "Client", _FakeClient)

    gem = GeminiEmbedder(
        "gemini",
        "gemini-embedding-001",
        3,
        "fake-key",
        batch_mode="batch_api",
        batch_min_texts=2,
        batch_poll_interval=0.01,
        batch_timeout_seconds=10.0,
    )

    # 1. Passages with duplicate text -> deduplicated into 3 unique JSONL lines, then mapped to 4 outputs
    vecs = gem.embed_texts(["chunk A", "chunk B", "chunk A", "bad chunk"], input_type="passage")
    assert vecs == [
        [0.1, 0.3, 0.5],
        [0.2, 0.4, 0.6],
        [0.1, 0.3, 0.5],  # scattered from dedup without double-billing!
        None,
    ]
    assert len(uploaded_payloads) == 1
    lines = [json.loads(ln) for ln in uploaded_payloads[0].splitlines() if ln.strip()]
    assert [ln["key"] for ln in lines] == ["request_0", "request_1", "request_2"]
    assert lines[0]["request"]["output_dimensionality"] == 3
    assert lines[0]["request"]["task_type"] == "RETRIEVAL_DOCUMENT"
    assert batch_calls == [{"model": "gemini-embedding-001", "src": {"file_name": "files/in_batch_123"}}]
    assert deleted_files == ["files/in_batch_123"]
    assert sync_calls == []

    # 2. Interactive queries bypass JSONL batch job and run synchronously for low latency
    qvec = gem.embed_query("where is checkout?")
    assert qvec == [0.9, 0.8, 0.7]
    assert sync_calls == [["where is checkout?"]]

    # 3. Failed batch job falls back cleanly to sync parallel embed_content when fallback enabled
    fail_batch["flag"] = True
    fallback_vecs = gem.embed_texts(["p1", "p2"], input_type="passage")
    assert fallback_vecs == [[0.9, 0.8, 0.7], [0.9, 0.8, 0.7]]


def test_openai_compatible_jsonl_batch_api_upload_poll_download_and_fallback(monkeypatch):
    import openai as real_openai

    uploaded_lines: list[list[dict]] = []
    batch_create_calls: list[dict] = []
    deleted_ids: list[str] = []
    sync_calls: list[list[str]] = []
    poll_count = {"n": 0}
    mode_flag = {"unsupported_404": False}

    class _NotFound(Exception):
        status_code = 404

    class _FakeFiles:
        def create(self, *, file, purpose):
            assert purpose == "batch"
            raw = file.read().decode("utf-8")
            uploaded_lines.append([json.loads(ln) for ln in raw.splitlines() if ln.strip()])
            if mode_flag["unsupported_404"]:
                raise _NotFound("404 /v1/files not supported on NIM")
            return SimpleNamespace(id="file_in_nv_1")

        def content(self, file_id):
            assert file_id == "file_out_nv_1"
            body = "\n".join(
                [
                    json.dumps(
                        {
                            "custom_id": "request_2",
                            "response": None,
                            "error": {"message": "safety block"},
                        }
                    ),
                    json.dumps(
                        {
                            "custom_id": "request_1",
                            "response": {
                                "status_code": 200,
                                "body": {"data": [{"index": 0, "embedding": [0.4, 0.5, 0.6]}]},
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "custom_id": "request_0",
                            "response": {
                                "status_code": 200,
                                "body": {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]},
                            },
                        }
                    ),
                ]
            )
            return SimpleNamespace(text=body)

        def delete(self, file_id):
            deleted_ids.append(file_id)

    class _FakeBatches:
        def create(self, *, input_file_id, endpoint, completion_window):
            batch_create_calls.append(
                {
                    "input_file_id": input_file_id,
                    "endpoint": endpoint,
                    "completion_window": completion_window,
                }
            )
            return SimpleNamespace(id="batch_nv_1", status="validating")

        def retrieve(self, batch_id):
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return SimpleNamespace(id=batch_id, status="in_progress")
            return SimpleNamespace(id=batch_id, status="completed", output_file_id="file_out_nv_1")

    class _FakeEmbeddings:
        def create(self, *, model, input, encoding_format, **extra):
            sync_calls.append(list(input))
            return SimpleNamespace(
                data=[SimpleNamespace(index=i, embedding=[0.7, 0.8, 0.9]) for i, _ in enumerate(input)]
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.files = _FakeFiles()
            self.batches = _FakeBatches()
            self.embeddings = _FakeEmbeddings()

    monkeypatch.setattr(real_openai, "OpenAI", _FakeOpenAI)

    nv = OpenAICompatibleEmbedder(
        "nvidia",
        "nvidia/nemotron-3.5-embed-1b",
        3,
        "https://integrate.api.nvidia.com/v1",
        "fake-key",
        input_type_supported=True,
        truncate="END",
        batch_size=64,
        concurrency=4,
        batch_mode="batch_api",
        batch_min_texts=2,
        batch_poll_interval=0.01,
        batch_timeout_seconds=10.0,
    )

    # 1. Passages use files.create -> batches.create -> retrieve -> files.content, deduped cleanly
    vecs = nv.embed_texts(["alpha", "beta", "alpha", "bad"], input_type="passage")
    assert vecs == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6], [0.1, 0.2, 0.3], None]
    assert len(uploaded_lines) == 1
    assert [row["custom_id"] for row in uploaded_lines[0]] == ["request_0", "request_1", "request_2"]
    assert uploaded_lines[0][0]["method"] == "POST"
    assert uploaded_lines[0][0]["url"] == "/v1/embeddings"
    assert uploaded_lines[0][0]["body"]["input_type"] == "passage"
    assert batch_create_calls == [
        {"input_file_id": "file_in_nv_1", "endpoint": "/v1/embeddings", "completion_window": "24h"}
    ]
    assert deleted_ids == ["file_in_nv_1"]
    assert sync_calls == []

    # 2. Queries always stay fast sync embeddings.create
    assert nv.embed_query("checkout bug") == [0.7, 0.8, 0.9]
    assert sync_calls == [["checkout bug"]]

    # 3. HTTP 404/405 (e.g. hosted NIM without /v1/batches) permanently caches fallback and runs fast sync
    mode_flag["unsupported_404"] = True
    out = nv.embed_texts(["x1", "x2"], input_type="passage")
    assert out == [[0.7, 0.8, 0.9], [0.7, 0.8, 0.9]]
    assert nv.uses_async_batch_api is False
    # Next call skips files.create probe completely!
    calls_before = len(uploaded_lines)
    nv.embed_texts(["y1", "y2"], input_type="passage")
    assert len(uploaded_lines) == calls_before


def test_nvidia_reranker_422_bisects_single_bad_passage_and_preserves_indices(monkeypatch):
    import httpx
    from src.providers.reranker import NvidiaNimReranker

    class _FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=None, response=None)

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            texts = [p["text"] for p in json["passages"]]
            if any("SAFETY_TRIGGER" in t for t in texts):
                return _FakeResp(422, text='{"error":{"message":"input rejected by content safety screening"}}')
            return _FakeResp(
                200,
                payload={
                    "rankings": [
                        {"index": i, "logit": 10.0 if "GOLD" in t else float(t[-1])}
                        for i, t in enumerate(texts)
                    ]
                },
            )

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    rr = NvidiaNimReranker("nvidia", "nvidia/nemotron-3.5-rerank-1b", "http://x/rerank", "fake")
    items = rr.rerank("query", ["p0", "SAFETY_TRIGGER_p1", "p2", "GOLD_p3"], top_k=3)
    # Valid items keep exact original indices (3, 2, 0) and highest logit (idx=3) wins!
    assert [it.index for it in items] == [3, 2, 0]
    assert items[0].score == 10.0


def test_gemini_embedding_2_has_no_task_type_and_uses_prompt_prefixes():
    emb = GeminiEmbedder("gemini", "gemini-embedding-2", 3072, "fake-key")
    assert emb._is_embedding_v2
    assert emb._format_for_task(["hello"], "query") == ["task: search result | query: hello"]
    assert emb._format_for_task(["hello"], "passage") == ["title: none | text: hello"]

    legacy = GeminiEmbedder("gemini", "gemini-embedding-001", 1024, "fake-key")
    assert legacy._format_for_task(["hello"], "query") == ["hello"]

    seen = {}

    class _Models:
        def embed_content(self, model, contents, config):
            seen["config"] = config
            return type("R", (), {"embeddings": [type("E", (), {"values": [0.1, 0.2, 0.3], "statistics": None})() for _ in contents]})()

    client = type("C", (), {"models": _Models()})()
    emb._call_batch(client, ["x"], "RETRIEVAL_QUERY")
    assert seen["config"].task_type is None
    assert seen["config"].output_dimensionality == 3072


def test_gemini_embedding_2_sends_one_content_per_text():
    """gemini-embedding-2 merges a list of plain strings into a single embedding, so each text must be its own Content."""
    emb = GeminiEmbedder("gemini", "gemini-embedding-2", 3, "fake-key")
    seen = {}

    class _Models:
        def embed_content(self, model, contents, config):
            seen["contents"] = contents
            return type("R", (), {"embeddings": [type("E", (), {"values": [0.1, 0.2, 0.3], "statistics": None})() for _ in contents]})()

    client = type("C", (), {"models": _Models()})()
    out = emb._call_batch(client, ["a", "b", "c"], "RETRIEVAL_DOCUMENT")
    assert len(out) == 3
    assert [c.parts[0].text for c in seen["contents"]] == ["a", "b", "c"]


def test_gemini_bulk_passages_use_batch_but_live_calls_use_the_standard_api():
    """Project ingest (several passages) -> Batch API; a query or anything under realtime_embedding() -> sync."""
    emb = GeminiEmbedder("gemini", "gemini-embedding-2", 3, "k", batch_mode="batch_api", batch_min_texts=2)
    calls = {"batch": 0, "sync": 0}

    def _fake_batch(client, texts, task_type):
        calls["batch"] += 1
        return [[0.1, 0.2, 0.3] for _ in texts]

    def _fake_sync(client, texts, task_type):
        calls["sync"] += 1
        return [[0.1, 0.2, 0.3] for _ in texts]

    emb._run_batch_job = _fake_batch
    emb._call_batch = _fake_sync
    import google.genai as genai

    real_client = genai.Client
    genai.Client = lambda *a, **k: object()
    try:
        emb.embed_texts(["p1", "p2", "p3"], input_type="passage")
        assert calls == {"batch": 1, "sync": 0}                     # bulk ingest
        emb.embed_query("where is checkout?")
        assert calls == {"batch": 1, "sync": 1}                     # live search query
        emb.embed_realtime(["a", "b", "c"], input_type="passage")
        assert calls == {"batch": 1, "sync": 2}                     # several passages, but a user is waiting
        emb.embed_texts(["q1", "q2"], input_type="passage")
        assert calls["batch"] == 2                                   # and ingest goes back to batch afterwards
    finally:
        genai.Client = real_client
