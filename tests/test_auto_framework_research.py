from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from google.adk.agents import ParallelAgent, SequentialAgent

from qa_agent.framework_team.agents import build_framework_research_pipeline
from qa_agent.framework_team.runner import ensure_framework_packs_for_repo
from src.frameworks.detector import FrameworkFact
from src.frameworks.registry import TOPICS, get_seed
from src.frameworks.snapshots import SnapshotStore


def test_parallel_research_wave_batching_covers_all_10_topics(tmp_path: Path):
    seed = get_seed("django")
    assert seed is not None
    store = SnapshotStore(tmp_path / "pages", seed)
    fact = FrameworkFact(framework="django", display="Django", version="4.2")

    pipeline = build_framework_research_pipeline(
        fact,
        seed,
        store,
        model_override="gemini-2.5-flash",
        max_parallel_researchers=5,
    )
    assert isinstance(pipeline, SequentialAgent)
    # 2 parallel waves of 5 researchers + report_writer + pack_synthesizer
    assert len(pipeline.sub_agents) == 4
    wave1, wave2, writer, synth = pipeline.sub_agents
    assert isinstance(wave1, ParallelAgent)
    assert isinstance(wave2, ParallelAgent)
    assert len(wave1.sub_agents) == 5
    assert len(wave2.sub_agents) == 5
    all_names = [a.name for a in wave1.sub_agents] + [a.name for a in wave2.sub_agents]
    assert all_names == [f"researcher_{t.topic_id}" for t in TOPICS]
    assert writer.name == "report_writer"
    assert synth.name == "pack_synthesizer"


def test_snapshot_store_thread_safe_dedup_and_shared_links(tmp_path: Path):
    seed = get_seed("django")
    assert seed is not None
    calls = {"count": 0}

    def fake_fetcher(url: str):
        calls["count"] += 1
        html = (
            "<html><head><title>Django Docs</title></head>"
            "<body><p>Official Django documentation.</p>"
            "<a href='https://docs.djangoproject.com/en/stable/topics/http/views/'>Views</a>"
            "</body></html>"
        )
        return url, 200, "text/html", html

    store = SnapshotStore(tmp_path / "pages", seed, fetcher=fake_fetcher)
    url = "https://docs.djangoproject.com/en/stable/"

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda _: store.fetch(url), range(10)))

    # Underlying HTTP fetcher runs only ONCE despite 10 parallel researchers!
    assert calls["count"] == 1
    # Every parallel researcher receives the snapshot AND the extracted official links
    assert len(store.snapshots()) == 1
    for snap, links in results:
        assert snap.url == url
        assert "https://docs.djangoproject.com/en/stable/topics/http/views/" in links


def test_auto_framework_research_safety_matrix(tmp_path: Path):
    calls = []

    def fake_builder(framework, version, **kwargs):
        calls.append((framework, version))
        if framework == "fastapi":
            raise RuntimeError("transient network error")
        return {"status": "verified", "pack_project_id": f"_fw_{framework}_{version}"}

    detected = [
        FrameworkFact(framework="django", display="Django", version="4.2.1"),
        # Duplicate major.minor in a second sub-root -> must deduplicate
        FrameworkFact(framework="django", display="Django", version="4.2.9"),
        # Unknown custom framework with no allowlisted seed -> must skip cleanly
        FrameworkFact(framework="my_internal_fw", display="InternalFW", version="1.0"),
        # Simulated network error -> must record failed status without crashing ingest
        FrameworkFact(framework="fastapi", display="FastAPI", version="0.115"),
    ]
    fake_settings = SimpleNamespace(resolved_data_dir=tmp_path, auto_framework_research=True)

    out = ensure_framework_packs_for_repo(
        detected_frameworks=detected,
        repo_dir=tmp_path,
        settings=fake_settings,
        builder=fake_builder,
    )
    by_fw = {r["framework"]: r for r in out}
    assert calls == [("django", "4.2"), ("fastapi", "0.115")]
    assert by_fw["django"]["status"] == "verified"
    assert by_fw["my_internal_fw"]["status"] == "skipped_no_seed"
    assert by_fw["fastapi"]["status"] == "failed"
    assert "transient network error" in by_fw["fastapi"]["error"]


def test_modules_and_language_packs_inside_a_project_do_not_start_framework_research(tmp_path: Path):
    """wpro: the project root is Magento 2.4.7; app/code/Info (no version) and i18n/<lang> (constraint `100.0`) must not research
    'latest' and '100.0' packs of their own."""
    calls = []

    def fake_builder(framework, version, **kwargs):
        calls.append((framework, version))
        return {"status": "verified"}

    detected = [
        FrameworkFact(framework="magento2", display="Magento 2", sub_root=".", role="project", version="2.4.7-p4"),
        FrameworkFact(framework="magento2", display="Magento 2", sub_root="app/code/Info", role="module", version=None),
        FrameworkFact(framework="magento2", display="Magento 2", sub_root="i18n/magentodanmark/da_dk", role="library", version="100.0"),
    ]
    settings = SimpleNamespace(resolved_data_dir=tmp_path, auto_framework_research=True)
    out = ensure_framework_packs_for_repo(detected_frameworks=detected, repo_dir=tmp_path, settings=settings, builder=fake_builder)
    assert calls == [("magento2", "2.4")]
    skipped = [r for r in out if r["status"] == "skipped_not_project_root"]
    assert {r["sub_root"] for r in skipped} == {"app/code/Info", "i18n/magentodanmark/da_dk"}

    # a repository that IS a single module (no project root) still gets one pack, as before
    calls.clear()
    only_module = [FrameworkFact(framework="magento2", display="Magento 2", sub_root=".", role="module", version=None)]
    out = ensure_framework_packs_for_repo(detected_frameworks=only_module, repo_dir=tmp_path, settings=settings, builder=fake_builder)
    assert calls == [("magento2", "latest")] and out[0]["status"] == "verified"
