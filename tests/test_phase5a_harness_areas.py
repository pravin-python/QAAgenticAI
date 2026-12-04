from __future__ import annotations

"""
Phase 5A leftovers, offline: the paired with/without-glossary comparison (exact McNemar), the harness numbers, and Phase 5B
item 4 (area resolution: composite index + `graph()` area ambiguity). The glossary comparison here runs on a scripted
fixture: it shows the machinery works, it does NOT show that the glossary helps (that needs a real project and 30+ questions).
"""

import importlib
import json
import uuid
from pathlib import Path

import psycopg
import pytest

from src.eval.harness import (
    EvalItem,
    GoldSpan,
    load_items,
    mcnemar_exact,
    paired_comparison,
    run_glossary_paired,
    run_offline_hardening_report,
    score_agent,
)
from src.retrieval.area_resolution import apply_area_resolution, area_qualifier, detect_ambiguous_subjects

ROOT = Path(__file__).resolve().parent.parent
GLOSSARY_FILE = ROOT / "docs" / "eval" / "golden_glossary_questions.example.jsonl"


# ----------------------------------------------------------------------------- McNemar and the paired comparison
@pytest.mark.parametrize(
    "a,b,p",
    [(5, 0, 0.0625), (6, 0, 0.0312), (7, 1, 0.0703), (10, 2, 0.0386), (0, 0, 1.0), (3, 3, 1.0)],
)
def test_exact_mcnemar_matches_the_values_in_doc_10(a, b, p):
    res = mcnemar_exact(a, b)
    assert res["p_value"] == p and res["significant_at_0.05"] == (p < 0.05)
    assert mcnemar_exact(b, a)["p_value"] == p  # two-sided: symmetric


def _items(n: int):
    return [EvalItem(id=f"q{i}", question=f"q{i}", gold=[GoldSpan("code", f"src/g{i}.py", 1, 10)]) for i in range(n)]


def test_paired_comparison_reports_the_table_and_does_not_oversell_a_small_swing():
    items = _items(30)
    base = {it.id: True for it in items[:20]} | {it.id: False for it in items[20:]}
    better = dict(base)
    for it in items[20:23]:  # 3 questions flip: noise on 30 questions
        better[it.id] = True
    res = paired_comparison(items, better, base)
    assert res["n"] == 30 and res["with"]["hits"] == 23 and res["without"]["hits"] == 20
    assert res["only_with"] == ["q20", "q21", "q22"] and res["only_without"] == [] and res["both_hit"] == 20 and res["neither_hit"] == 7
    assert res["mcnemar_exact"]["p_value"] == 0.25 and "no significant difference" in res["reading"]
    for it in items[23:29]:  # 6 more flips: 9-0
        better[it.id] = True
    assert "significantly better" in paired_comparison(items, better, base)["reading"]
    assert "significantly WORSE" in paired_comparison(items, base, better)["reading"]


def test_glossary_question_file_is_a_set_of_business_term_questions():
    items = load_items(GLOSSARY_FILE)
    assert len(items) >= 8 and all(it.gold and it.answerable for it in items)
    assert {it.category for it in items} <= {"business_term", "business_term_hinglish"}
    assert len({it.id for it in items}) == len(items)


def test_run_glossary_paired_runs_offline_on_a_scripted_fixture():
    items = load_items(GLOSSARY_FILE)
    gold_cite = {it.question: next(iter(it.gold)) for it in items}

    def search_fn(question: str, glossary_on: bool):
        g = gold_cite[question]
        # scripted: the glossary lets the code identifier be found for the first 3 business-term questions only
        helped = glossary_on and question in {i.question for i in items[:3]}
        cite = f"{g.key}:{g.start}-{g.end}@abc1234567" if g.kind == "code" and helped else "src/other.py:1-2@abc1234567"
        return {"results": [{"citation": cite, "citable": True}]}

    res = run_glossary_paired(None, GLOSSARY_FILE, search_fn=search_fn)
    assert res["n"] == len(items) and res["with"]["hits"] == 3  # the other five stay misses in this script
    assert res["without"]["hits"] == 0 and res["mcnemar_exact"]["discordant"] == 3 and res["mcnemar_exact"]["significant_at_0.05"] is False
    assert res["metric"].startswith("top-3 gold hit") and "doc 10" in res["acceptance"]
    with pytest.raises(ValueError):
        run_glossary_paired(None, GLOSSARY_FILE)  # real search needs a project


def test_run_glossary_paired_switches_only_the_glossary_setting_between_arms(monkeypatch):
    """Without an injected search_fn the real hybrid_search is called twice per question with the setting flipped."""
    hs = importlib.import_module("src.retrieval.hybrid_search")

    seen = []

    def fake_search(project_id, query, scope, top_k, settings):
        seen.append((query, settings.enable_glossary_expansion))
        return {"results": []}

    monkeypatch.setattr(hs, "hybrid_search", fake_search)
    res = run_glossary_paired("proj", GLOSSARY_FILE)
    assert res["with"]["hits"] == 0
    first = [s for s in seen if s[0] == load_items(GLOSSARY_FILE)[0].question]
    assert sorted(flag for _q, flag in first) == [False, True]


def test_offline_hardening_report_numbers():
    rep = run_offline_hardening_report()
    gate = rep["abstention_gate"]
    assert gate["unanswerable"] >= 12 and gate["no_evidence_returns"] == gate["unanswerable"]
    adv = rep["adversarial_citations"]
    assert adv["fabricated_citation_pass_rate"]["hits"] == 0 and adv["citation_accuracy"]["rate"] >= 0.95
    gloss = rep["glossary_paired_offline"]
    assert gloss["n"] >= 8 and gloss["mcnemar_exact"]["discordant"] >= 6 and gloss["mcnemar_exact"]["significant_at_0.05"] is True
    assert "no model" in rep["scope"]


def test_score_agent_reports_citation_accuracy():
    items = [EvalItem(id="a", question="a", gold=[GoldSpan("code", "src/a.py", 1, 9)])]
    res = score_agent(items, lambda q: {"verdict": "grounded", "answer": "x", "valid_citations": ["src/a.py:1-9@abc1234567"], "invalid_citations": []})
    assert res["citations"]["valid"] == 1 and res["citations"]["citation_accuracy"]["rate"] == 1.0


# ----------------------------------------------------------------------------- area resolution (pure)
def _row(kind, src, dst, scope, **extra):
    return {"edge_kind": kind, "src_name": src, "dst_name": dst, "scope": scope, **extra}


def test_qualifier_format():
    assert area_qualifier("frontend") == "(area=frontend)" and area_qualifier(None) == "(area=global)"


def test_no_area_returns_every_area_with_qualifiers_and_flags_the_ambiguity():
    res = {"plugins": [_row("plugin_before", "P", "I::save", "global"), _row("plugin_before", "P", "I::save", "frontend")],
           "preferences": [_row("prefers", "IFace", "ImplA", "global"), _row("prefers", "IFace", "ImplB", "adminhtml"), _row("prefers", "IFace", "ImplC", "graphql")]}
    out = apply_area_resolution(res, "")
    assert out["area_ambiguity"] is True and out["areas"] == ["adminhtml", "frontend", "global", "graphql"]
    assert [p["area_qualifier"] for p in out["preferences"]] == ["(area=global)", "(area=adminhtml)", "(area=graphql)"]
    assert len(out["preferences"]) == 3 and len(out["plugins"]) == 2  # nothing chosen, nothing dropped
    classes = {c["class"]: c["areas"] for c in out["ambiguous_classes"]}
    assert classes["IFace"] == ["adminhtml", "global", "graphql"] and classes["I::save"] == ["frontend", "global"]
    assert "Do not describe a row as global" in out["area_note"]
    assert "area_ambiguity" not in res and "area_qualifier" not in res["plugins"][0]  # the input is not modified


def test_an_explicit_area_filters_to_that_area_plus_global_and_is_not_ambiguous():
    res = {"preferences": [_row("prefers", "IFace", "ImplA", "global"), _row("prefers", "IFace", "ImplB", "adminhtml"), _row("prefers", "IFace", "ImplC", "graphql")]}
    out = apply_area_resolution(res, "AdminHTML")
    assert out["area"] == "adminhtml" and out["area_ambiguity"] is False
    assert {p["dst_name"] for p in out["preferences"]} == {"ImplA", "ImplB"}


def test_single_area_results_are_not_ambiguous_but_still_qualified():
    out = apply_area_resolution({"events": [_row("observes", "Obs", "evt", "global")]}, "")
    assert out["area_ambiguity"] is False and out["events"][0]["area_qualifier"] == "(area=global)" and "area_note" not in out
    only_front = apply_area_resolution({"events": [_row("observes", "Obs", "evt", "frontend")]}, "")
    assert only_front["area_ambiguity"] is False and "Each row carries" in only_front["area_note"]


def test_results_without_edge_rows_are_returned_as_they_are():
    for res in ({"error": "x"}, {"matches": [], "message": "No matching class."}, {"communities": []}):
        assert apply_area_resolution(res, "frontend") == res
    assert detect_ambiguous_subjects([]) == []


# ----------------------------------------------------------------------------- the composite index (migration-safe)
def test_composite_index_is_created_on_fresh_and_migrated_databases(pg_url: str):
    from src.db.schema import MIGRATIONS_SQL, init_database

    def columns(conn, schema: str) -> list:
        row = conn.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = %s AND indexname = 'idx_kg_edges_area_resolution'", (schema,)).fetchone()
        assert row, "index missing"
        return [c.strip() for c in row[0].split("(", 1)[1].rstrip(")").split(",")]

    expected = ["project_id", "snapshot_id", "edge_kind", "dst_node_id", "scope"]
    init_database(pg_url)
    init_database(pg_url)  # idempotent
    with psycopg.connect(pg_url) as conn:
        assert columns(conn, "public") == expected

    # an older database whose kg_edges has no `scope` column yet: the migration adds the column first, then the index
    schema = f"oldidx_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
        conn.execute(f'SET search_path TO "{schema}"')
        conn.execute(
            "CREATE TABLE kg_edges (project_id TEXT NOT NULL, snapshot_id BIGINT NOT NULL, src_node_id TEXT NOT NULL, dst_node_id TEXT NOT NULL, "
            "edge_kind TEXT NOT NULL, provenance_tag TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0, evidence_span TEXT, "
            "PRIMARY KEY (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind))"
        )
        conn.execute(MIGRATIONS_SQL)
        conn.execute(MIGRATIONS_SQL)
        assert columns(conn, schema) == expected
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


# ----------------------------------------------------------------------------- graph() on the Magento fixture
def test_graph_wiring_flags_area_ambiguity_instead_of_assuming_global(kb_env, tmp_path, monkeypatch):
    from src.ingestion import php_analyzer as pa

    if not pa.available():
        pytest.skip("tree-sitter-php is not installed")
    from src.ingestion.pipeline import ingest_repository
    from src.providers.registry import get_provider_registry
    from src.retrieval.tools import graph
    from tests.magento_fixture import build_fixture

    hs = importlib.import_module("src.retrieval.hybrid_search")
    monkeypatch.setattr(hs, "get_provider_registry", lambda *a, **k: get_provider_registry())
    project = f"area_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(build_fixture(tmp_path / "shop")), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    iface = "Acme\\Catalog\\Api\\ProductRepositoryInterface"

    res = graph(project, "plugins_for", iface)
    scopes = {p["scope"] for p in res["plugins"]}
    assert {"global", "frontend"} <= scopes  # the fixture declares the same plugin target in two areas
    assert res["area_ambiguity"] is True and "frontend" in res["areas"] and "global" in res["areas"]
    assert all(p["area_qualifier"] == f"(area={p['scope']})" for p in res["plugins"])
    assert res["ambiguous_classes"] and "Do not describe a row as global" in res["area_note"]

    front = graph(project, "plugins_for", iface, area="frontend")
    assert front["area_ambiguity"] is False and front["area"] == "frontend"
    assert {p["scope"] for p in front["plugins"]} <= {"global", "frontend"} and any(p["scope"] == "frontend" for p in front["plugins"])
    admin = graph(project, "plugins_for", iface, area="adminhtml")
    assert admin["area_ambiguity"] is False and {p["scope"] for p in admin["plugins"]} == {"global"}  # frontend row not shown for adminhtml


def test_graph_area_filter_pushes_scope_predicate_into_sql():
    """Explicit area must filter e.scope inside SQL so the composite index can be used before LIMIT 80."""
    from src.retrieval.tools import _wiring_operation

    queries = []

    class FakeCur:
        def execute(self, sql, params=None):
            queries.append((sql, params))
            self._sql = sql

        def fetchall(self):
            if "FROM kg_nodes" in self._sql:
                return [{"node_id": "php:IFace", "node_kind": "php_interface", "name": "IFace", "source_path": "a.php", "line_start": 1}]
            return []

    _wiring_operation(FakeCur(), "plugins_for", "p", 1, "IFace", 2, area="Frontend")
    edge_sql, edge_params = queries[-1]
    assert "e.scope = ANY(%s)" in edge_sql
    assert ["frontend", "global"] in edge_params

    queries.clear()
    _wiring_operation(FakeCur(), "plugins_for", "p", 1, "IFace", 2, area="")
    edge_sql_all, _ = queries[-1]
    assert "e.scope = ANY(%s)" not in edge_sql_all
