from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from google.adk.agents import LlmAgent, ParallelAgent, SequentialAgent

from qa_agent.agent import build_qa_agent
from qa_agent.team.orchestrator import (
    build_coordinator_agent,
    build_parallel_research_pipeline,
    classify_query_complexity,
)
from src.ingestion.living_memory import record_decision, record_lesson, record_task
from src.ingestion.sync_engine import compute_sync_impact
from src.ingestion.wiki_compiler import WikiCompiler


class _FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def complete(self, prompt: str, system_prompt: str = "", max_tokens: int = 700) -> str:
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return self.responses[idx]


def test_wiki_compiler_retry_loop_and_14_folders(tmp_path: Path):
    wiki_dir = tmp_path / "wiki"
    # Attempt 1 hallucinates `GhostPaymentEngine`; Attempt 2 uses only real symbols
    llm = _FakeLLM(
        [
            "This module uses `GhostPaymentEngine` to charge users.",
            "This module implements `charge_card` in `src/pay.py`.",
        ]
    )
    compiler = WikiCompiler(wiki_dir, llm_client=llm)
    nodes = [
        {
            "node_id": "sym:src/pay.py::charge_card",
            "node_kind": "function",
            "name": "charge_card",
            "source_path": "src/pay.py",
            "line_start": 10,
            "line_end": 30,
            "community_id": "payments",
            "body_sha256": "a" * 64,
            "callers_sha256": "b" * 64,
        },
        {
            "node_id": "sym:src/pay.py::PaymentOrder",
            "node_kind": "class",
            "name": "PaymentOrder",
            "source_path": "src/pay.py",
            "line_start": 1,
            "line_end": 8,
            "community_id": "payments",
            "body_sha256": "c" * 64,
            "callers_sha256": "d" * 64,
        },
    ]
    edges = [
        {
            "src_node_id": "sym:src/pay.py::charge_card",
            "dst_node_id": "sym:src/pay.py::PaymentOrder",
            "edge_kind": "calls",
            "provenance_tag": "EXTRACTED",
            "evidence_span": "src/pay.py:15@abcdef1234",
        }
    ]
    facts = [
        {
            "fact_type": "endpoint",
            "subject_key": "POST /api/charge",
            "predicate": "handled_by",
            "object_value": {"method": "POST", "path": "/api/charge", "handler": "src/pay.py::charge_card"},
            "evidence_span": "src/pay.py:10@abcdef1234",
        },
        {
            "fact_type": "tech_stack",
            "subject_key": "requirements.txt",
            "predicate": "declares_dependencies",
            "object_value": ["fastapi", "psycopg"],
            "evidence_span": "requirements.txt:1@abcdef1234",
        },
    ]
    mod_chunks = compiler.compile_code_modules(
        project_id="demo",
        snapshot_id=1,
        commit_sha="abcdef1234567890",
        nodes=nodes,
        edges=edges,
        communities={"payments": [n["node_id"] for n in nodes]},
        use_llm=True,
    )
    assert llm.calls == 2
    assert mod_chunks[0]["trust_tier"] == "derived_verified"
    assert "ENTITY VERIFIED" in (wiki_dir / "modules" / "payments.md").read_text(encoding="utf-8")

    arch_chunks = compiler.compile_architecture_and_workflows(
        project_id="demo",
        snapshot_id=1,
        commit_sha="abcdef1234567890",
        nodes=nodes,
        edges=edges,
        facts=facts,
    )
    assert len(arch_chunks) == 4
    compiler.rebuild_index_and_overview("demo", 1, [], facts, 0, 1)

    for rel in [
        "PROJECT_OVERVIEW.md",
        "INDEX.md",
        "schema.md",
        "architecture/API_CATALOG.md",
        "architecture/TECH_STACK.md",
        "architecture/DATA_MODELS.md",
        "workflows/EXECUTION_FLOWS.md",
        "modules/payments.md",
        "concepts/_README.md",
        "tasks/_README.md",
        "decisions/_README.md",
        "lessons/_README.md",
    ]:
        assert (wiki_dir / rel).exists(), f"Missing expected wiki file: {rel}"


def test_agent6_sync_impact_reverse_blast_radius():
    prev_nodes = [
        {"node_id": "n_db", "community_id": "db", "body_sha256": "v1", "callers_sha256": "c1"},
        {"node_id": "n_pay", "community_id": "payments", "body_sha256": "p1", "callers_sha256": "c2"},
        {"node_id": "n_auth", "community_id": "auth", "body_sha256": "a1", "callers_sha256": "c3"},
    ]
    edges = [{"src_node_id": "n_pay", "dst_node_id": "n_db", "edge_kind": "calls"}]
    new_nodes = [
        {"node_id": "n_db", "community_id": "db", "body_sha256": "v2_CHANGED", "callers_sha256": "c1"},
        {"node_id": "n_pay", "community_id": "payments", "body_sha256": "p1", "callers_sha256": "c2"},
        {"node_id": "n_auth", "community_id": "auth", "body_sha256": "a1", "callers_sha256": "c3"},
    ]
    report = compute_sync_impact(prev_nodes, edges, new_nodes, edges)
    assert report.has_changes is True
    assert report.modified_body_nodes == ["n_db"]
    assert "n_pay" in report.blast_radius_nodes
    assert report.impacted_communities == {"db", "payments"}
    assert report.unchanged_communities == {"auth"}


def test_workflow3_living_memory_preserves_overview(tmp_path: Path):
    fake_settings = SimpleNamespace(wiki_dir=tmp_path / "wiki")
    overview_path = fake_settings.wiki_dir / "demo" / "PROJECT_OVERVIEW.md"
    overview_path.parent.mkdir(parents=True, exist_ok=True)
    overview_path.write_text("# Overview\nOriginal line\n", encoding="utf-8")

    t = record_task(
        project_id="demo",
        task_id="TASK-101",
        title="Implement refund webhook",
        status="in_progress",
        req_ids=["REQ-PAY-001"],
        settings=fake_settings,
    )
    assert (fake_settings.wiki_dir / "demo" / t["wiki_file"]).exists()

    l1 = record_lesson(
        project_id="demo",
        module_slug="payments",
        symptom="Duplicate refund charge",
        root_cause="Missing idempotency key check",
        fix="Enforce unique idempotency key on refund table",
        evidence_span="src/pay.py:42@abc1234",
        test_ref="tests/test_refund.py::test_idempotent",
        verified_by_test=True,
        settings=fake_settings,
    )
    assert l1["confirmation_count"] == 1

    l2 = record_lesson(
        project_id="demo",
        module_slug="payments",
        symptom="Duplicate refund charge on retry",
        root_cause="Missing idempotency key check",
        fix="Enforce unique idempotency key on refund table",
        evidence_span="src/pay.py:42@def5678",
        test_ref="tests/test_refund.py::test_idempotent",
        verified_by_test=True,
        settings=fake_settings,
    )
    assert l2["confirmation_count"] == 2

    d = record_decision(
        project_id="demo",
        adr_id="ADR-001",
        title="Use PostgreSQL 17 Tri-Store",
        context="Need atomic snapshots and hybrid search",
        decision="Adopt single PostgreSQL 17 with pgvector and pg_trgm",
        settings=fake_settings,
    )
    assert (fake_settings.wiki_dir / "demo" / d["wiki_file"]).exists()
    # Rule 3: record_lesson MUST NEVER append to PROJECT_OVERVIEW.md
    assert overview_path.read_text(encoding="utf-8") == "# Overview\nOriginal line\n"


def test_google_adk_multi_agent_team_topology(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-dummy-test")

    assert classify_query_complexity("Where is login defined?") == "single"
    assert classify_query_complexity("Design a refund flow and check blast radius against BRD") == "team"
    assert classify_query_complexity("Compare BRD requirements vs code for edge cases") == "team"

    pipeline = build_parallel_research_pipeline(project_id="demo", provider_name="nvidia")
    assert isinstance(pipeline, SequentialAgent)
    assert len(pipeline.sub_agents) == 2
    fanout, synth = pipeline.sub_agents
    assert isinstance(fanout, ParallelAgent)
    assert [a.name for a in fanout.sub_agents] == [
        "ba_specialist_agent",
        "tech_lead_specialist_agent",
        "qa_troubleshooter_agent",
    ]
    assert isinstance(synth, LlmAgent)
    assert synth.name == "solutions_architect_synthesizer"

    single = build_qa_agent(project_id="demo", provider_name="nvidia")
    coord = build_coordinator_agent(single_agent=single, project_id="demo", provider_name="nvidia")
    assert isinstance(coord, LlmAgent)
    assert coord.name == "qa_coordinator_agent"
    assert [a.name for a in coord.sub_agents] == ["qa_knowledge_agent", "multi_agent_analysis_team", "teacher_agent"]


def test_graph_visualizer_renders_self_contained_html(tmp_path: Path):
    from src.ingestion.graph_visualizer import render_graph_html

    out = render_graph_html(
        project_id="demo-proj",
        snapshot_id=7,
        commit_sha="1234567890abcdef",
        nodes=[
            {
                "node_id": "sym:a.py::foo",
                "name": "foo",
                "node_kind": "function",
                "community_id": "core",
                "source_path": "a.py",
                "line_start": 1,
                "line_end": 10,
            },
            {
                "node_id": "sym:b.py::bar",
                "name": "bar",
                "node_kind": "function",
                "community_id": "core",
                "source_path": "b.py",
                "line_start": 5,
                "line_end": 20,
            },
        ],
        edges=[
            {
                "src_node_id": "sym:a.py::foo",
                "dst_node_id": "sym:b.py::bar",
                "edge_kind": "calls",
                "provenance_tag": "INFERRED",
                "evidence_span": "a.py:4@1234567890",
            }
        ],
        output_path=tmp_path / "graph.html",
    )
    html = out.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in html
    assert "demo-proj" in html
    assert "sym:a.py::foo" in html
    assert "sym:b.py::bar" in html
    assert "1234567890" in html
