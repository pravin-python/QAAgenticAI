from __future__ import annotations

"""
End to end on a real PostgreSQL: ingest the Magento fixture, then query it through the same tools the
agents use. Runs against a throwaway database (see conftest.py); all providers are offline.
"""

import importlib
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest

from src.ingestion import php_analyzer as pa
from tests.magento_fixture import build_fixture

pytestmark = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")

IFACE = "Acme\\Catalog\\Api\\ProductRepositoryInterface"
REPO = "Acme\\Catalog\\Model\\ProductRepository"


@pytest.fixture()
def ingested(kb_env, tmp_path: Path, monkeypatch):
    from src.ingestion.pipeline import ingest_repository

    source = build_fixture(tmp_path / "shop")
    project = f"mg_{uuid.uuid4().hex[:8]}"
    stats = ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    # search() builds its own registry; keep it offline and without a reranker
    hs = importlib.import_module("src.retrieval.hybrid_search")
    from src.providers.registry import get_provider_registry

    monkeypatch.setattr(hs, "get_provider_registry", lambda *a, **k: get_provider_registry())
    return project, stats, kb_env


def _rows(db_url: str, sql: str, *params):
    with psycopg.connect(db_url) as conn:
        return conn.execute(sql, params).fetchall()


def test_ingest_stores_framework_wiring_and_findings(ingested):
    project, stats, settings = ingested
    assert stats["frameworks"][0]["framework"] == "magento2" and stats["frameworks"][0]["version"] == "2.4.7"
    assert stats["wiring_findings"] >= 3
    assert not any("tree-sitter" in w for w in stats["analysis_warnings"])

    kinds = dict(_rows(settings.database_url, "SELECT edge_kind, count(*) FROM kg_edges WHERE project_id = %s GROUP BY 1", project))
    for expected in ("prefers", "plugin_before", "plugin_around", "plugin_after", "observes", "routes_to", "uses_template", "mixin_of", "calls"):
        assert kinds.get(expected, 0) > 0, expected
    scopes = {r[0] for r in _rows(settings.database_url, "SELECT DISTINCT scope FROM kg_edges WHERE project_id = %s", project)}
    assert {"global", "frontend", "adminhtml", "crontab", "graphql"} <= scopes
    # communities are Magento modules, and classes outside the repository sit in 'external'
    comms = {r[0] for r in _rows(settings.database_url, "SELECT DISTINCT community_id FROM kg_nodes WHERE project_id = %s", project)}
    assert {"Acme_Catalog", "external"} <= comms


def test_graph_wiring_operations_answer_with_evidence(ingested):
    project, _stats, _s = ingested
    from src.retrieval.tools import graph

    plugins = graph(project, "plugins_for", IFACE)["plugins"]
    methods = {(p["edge_kind"], p["dst_name"], p["scope"]) for p in plugins}
    assert ("plugin_before", f"{IFACE}::save", "global") in methods
    assert ("plugin_before", f"{REPO}::save", "global") in methods  # reaches the implementation too
    plugin = next(p for p in plugins if p["edge_kind"] == "plugin_before" and p["scope"] == "frontend")
    assert plugin["properties"]["disabled"] is True
    assert plugin["evidence_span"].startswith("app/code/Acme/Catalog/etc/") and plugin["read_with"]["ref"].endswith("di.xml")

    prefs = graph(project, "preference_for", IFACE)["preferences"]
    assert any(p["edge_kind"] == "prefers" and p["dst_name"] == REPO for p in prefs)

    events = graph(project, "observers_for", "acme_catalog_product_saved")["events"]
    assert {e["edge_kind"] for e in events} == {"observes", "dispatches"}

    trace = graph(project, "route_trace", "acmecatalog")["steps"]
    chain = {(s["src_name"], s["edge_kind"], s["dst_name"]) for s in trace}
    assert ("frontend:acmecatalog", "routes_to", "Acme\\Catalog\\Controller\\Index\\Index") in chain
    assert ("Acme\\Catalog\\Controller\\Index\\Index", "uses_handle", "frontend:acmecatalog_index_index") in chain
    assert ("acme.widget", "uses_template", "Acme_Catalog::widget.phtml") in chain
    assert ("Acme_Catalog::widget.phtml", "initializes_js", "Acme_Catalog/js/widget") in chain

    mixins = graph(project, "mixins_for", "Acme_Catalog/js/widget")["mixins"]
    assert any(m["edge_kind"] == "mixin_of" and m["src_name"].endswith("widget-mixin") for m in mixins)

    tpl = graph(project, "template_chain", "Acme_Catalog::widget.phtml")["chain"]
    assert any(t["edge_kind"] == "defined_in" for t in tpl) and any(t["edge_kind"] == "calls_block_method" for t in tpl)


def test_backslash_names_are_matched_literally(ingested):
    project, _s, _x = ingested
    from src.retrieval.tools import graph

    # a LIKE pattern would read '\C' as an escaped C and match nothing
    callers = graph(project, "callers", f"{REPO}::save")
    assert callers.get("matched_nodes"), callers
    assert callers["matched_nodes"][0]["name"] == f"{REPO}::save"


def test_query_facts_lists_endpoints_with_totals(ingested):
    project, _s, _x = ingested
    from src.retrieval.tools import query_facts

    res = query_facts(project, "endpoints")
    subjects = {r["subject_key"] for r in res["endpoints"]}
    assert "GET /V1/acme/products/:id" in subjects and "ANY /acme/index/index" in subjects
    assert res["count"] == len(res["endpoints"]) and res["truncated"] is False


def test_wiring_files_are_searchable_and_citable(ingested):
    project, _stats, _s = ingested
    from src.retrieval.evidence import start_ledger, clear_ledger
    from src.retrieval.tools import read_source, search

    # the XML files are indexed as line-numbered chunks, so wiring can be found by a token only they contain
    units = _rows(
        _s.database_url,
        "SELECT line_start, line_end FROM knowledge_units WHERE project_id = %s AND unit_type = 'code_file' "
        "AND symbol_or_path = 'app/code/Acme/Catalog/etc/di.xml'",
        project,
    )
    assert units and units[0][0] == 1

    ledger = start_ledger()
    try:
        res = search(project, "AcmeLogger virtualType", scope="code", top_k=8)
        assert res["degraded"], "BM25 / vectors are off in this environment and the response must say so"
        cites = [r["citation"] for r in res["results"] if r["citable"]]
        assert any("etc/di.xml:" in c for c in cites), cites
        src = read_source(project, "app/code/Acme/Catalog/etc/di.xml", 1, 12)
        assert src["citable"] and "preference" in src["content"]
        assert ledger.covers_code("app/code/Acme/Catalog/etc/di.xml", 3, 6, src["commit_sha"])
    finally:
        clear_ledger()


def test_wiki_has_customizations_overview_and_no_external_module(ingested):
    project, stats, settings = ingested
    wiki = settings.wiki_dir / project
    for name in ("overrides", "plugins", "observers", "routes_and_layout", "frontend", "problems"):
        page = wiki / "customizations" / f"{name}.md"
        assert page.exists(), name
    plugins = (wiki / "customizations" / "plugins.md").read_text(encoding="utf-8")
    assert "ProductRepositoryPlugin" in plugins and "DISABLED" in plugins and "inherited from" in plugins
    assert "@" in plugins and "di.xml:" in plugins  # every row cites file:line@commit
    problems = (wiki / "customizations" / "problems.md").read_text(encoding="utf-8")
    assert "final method" in problems and "static method" in problems and "missing.phtml" in problems
    overview = (wiki / "PROJECT_OVERVIEW.md").read_text(encoding="utf-8")
    assert "Magento 2" in overview and "2.4.7" in overview and "customizations/" in overview
    assert not (wiki / "modules" / "external.md").exists()
    assert (wiki / "modules" / "Acme_Catalog.md").exists()
    assert len(overview.splitlines()) <= 200


def test_second_ingest_reports_incremental_impact_for_a_changed_di_xml(ingested, tmp_path: Path):
    project, _stats, settings = ingested
    from src.ingestion.pipeline import sync_repository

    di = settings.raw_dir / project / "git_mirror" / "app/code/Acme/Catalog/etc/di.xml"
    # sync pulls from the original folder; change it there and re-sync
    shop = tmp_path / "shop"
    (shop / "app/code/Acme/Catalog/etc/di.xml").write_text(
        (shop / "app/code/Acme/Catalog/etc/di.xml").read_text(encoding="utf-8").replace('sortOrder="10"', 'sortOrder="20"'), encoding="utf-8"
    )
    stats = sync_repository(project, str(shop), skip_embeddings=True, compile_wiki_with_llm=False, settings=settings)
    assert stats["incremental"] is True and di.exists()
    impact = stats["impact"]
    assert impact["has_changes"] and "Acme_Catalog" in impact["impacted_communities"]
    rows = _rows(settings.database_url, "SELECT count(*) FROM kg_edges WHERE project_id = %s AND properties->>'sortOrder' = '20'", project)
    assert rows[0][0] > 0


def test_failed_ingest_leaves_the_active_snapshot_intact(ingested, tmp_path: Path, monkeypatch):
    project, stats, settings = ingested
    from src.ingestion import pipeline
    from src.retrieval.tools import query_facts

    before = query_facts(project, "summary")["counts"]
    monkeypatch.setattr(pipeline, "compile_customizations", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        pipeline.ingest_repository(project, str(tmp_path / "shop"), skip_embeddings=True, compile_wiki_with_llm=False, settings=settings)
    assert query_facts(project, "summary")["counts"] == before
    status = _rows(settings.database_url, "SELECT status FROM snapshots WHERE project_id = %s ORDER BY snapshot_id DESC LIMIT 1", project)[0][0]
    assert status == "failed"
