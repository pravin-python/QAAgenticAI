from __future__ import annotations

"""Rule checks, comment-insensitive link fingerprints, persistent webhook ids, embedding support signal, vendor MFTF, the test runner,
HNSW, snapshot archive and rollback, the Workflow composition, golden drafts and the smoke gate."""

import hashlib
import hmac
import http.server
import importlib
import json
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_lifecycle_and_conformance import BRD, CODE, _git_repo, rows


# ---------------------------------------------------------------------------
# rule checks
# ---------------------------------------------------------------------------
def test_validate_check_drops_unsafe_or_malformed_checks():
    from src.frameworks.checks import validate_check

    ok, p = validate_check({"kind": "regex", "pattern": r"ObjectManager::getInstance", "paths": ["*.php"]})
    assert ok["kind"] == "regex" and not p
    for bad in (
        {"kind": "regex", "pattern": "(a+)+b"},  # nested quantifiers
        {"kind": "regex", "pattern": "["},  # does not compile
        {"kind": "regex", "pattern": "x" * 400},
        {"kind": "graph_query", "edge_kind": "made_up_edge"},
        {"kind": "linter", "command": ["rm", "-rf", "/"], "format": "lines"},
        {"kind": "linter", "command": ["phpcs"], "format": "weird"},
        {"kind": "teleport"},
    ):
        clean, problems = validate_check(bad)
        assert clean["kind"] == "manual" and problems and clean["origin"] == "invalid_check_dropped", bad
    assert validate_check(None) == ({"kind": "manual"}, []) and validate_check({"kind": "manual"})[0]["kind"] == "manual"
    assert validate_check({"kind": "graph_query", "edge_kind": "plugin_around", "scope": "global"})[0]["edge_kind"] == "plugin_around"


def test_suggestions_are_deterministic_marked_and_reset_approval(tmp_path):
    from src.frameworks import pack as pk
    from src.frameworks.checks import apply_suggestions, suggest_check
    from src.frameworks.snapshots import SnapshotStore
    from tests.test_framework_pack import PAGE_HTML, PAGE_URL, SEED, fake_fetcher

    rule = {"id": "r1", "text": "Do not use the ObjectManager directly", "quote": "q", "source_url": "https://x", "applies_to": ""}
    s = suggest_check(rule)
    assert s["kind"] == "regex" and s["origin"] == "suggested" and "ObjectManager" in s["pattern"]
    assert suggest_check({"id": "r2", "text": "Prefer small modules", "quote": "", "source_url": "", "applies_to": ""}) is None
    assert suggest_check({"id": "r3", "text": "Avoid around plugins when before or after will do", "quote": "plugin", "source_url": "", "applies_to": ""})["edge_kind"] == "plugin_around"

    store = SnapshotStore(tmp_path / "pages", SEED, fetcher=fake_fetcher({PAGE_URL: PAGE_HTML}))
    store.fetch(PAGE_URL)
    quote = "Plugins cannot be used on final methods, final classes, or static methods."
    base = {"topic": "customization", "severity": "error", "applies_to": "2.4", "source_url": PAGE_URL, "quote": quote}
    draft, _ = pk.parse_draft(json.dumps({"rules": [
        {**base, "id": "m-1", "text": "Never call the ObjectManager directly", "check": {"kind": "manual"}},
        {**base, "id": "m-2", "text": "Model gave a broken regex", "check": {"kind": "regex", "pattern": "(a+)+b"}},
        {**base, "id": "m-3", "text": "Model gave a good graph check", "check": {"kind": "graph_query", "edge_kind": "observes", "scope": "global"}},
    ]}))
    report = pk.verify_draft(draft, store)
    by_id = {r.id: r for r in draft.rules}
    assert by_id["m-1"].check["origin"] == "suggested" and by_id["m-2"].check["kind"] == "manual" and by_id["m-3"].check["kind"] == "graph_query"
    assert any("m-2" in e and "check dropped" in e for e in report.errors)

    pdir = tmp_path / "pack"
    pk.write_pack(pdir, "magento2", "2.4", draft, report, store)
    # a rule without a check, approved earlier, loses its approval when a suggestion is applied
    rules = pk.load_rules(pdir)
    rules[1]["text"] = "Avoid ObjectManager in templates"
    rules[1]["check"] = {"kind": "manual"}
    rules[1]["status"], rules[1]["approved_by"] = "approved", "Asha"
    import yaml

    (pdir / "rules.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    out = apply_suggestions(pdir)
    assert "m-2" in out["suggested"] and "m-2" in out["approval_reset"]
    assert {r["id"]: r["status"] for r in pk.load_rules(pdir)}["m-2"] == "proposed"


# ---------------------------------------------------------------------------
# link fingerprints
# ---------------------------------------------------------------------------
def test_normalized_code_ignores_comments_and_layout_but_not_code_or_markers():
    from src.ingestion.lifecycle import normalized_code as n

    base = "def f():\n    return 1  # old note\n# REQ-PAY-001 covers charge\n"
    assert n(base, "t.py") == n("def f():\n    return 1  # other note\n\n\n# REQ-PAY-001 reworded\n", "t.py")
    assert n(base, "t.py") != n(base.replace("return 1", "return 2"), "t.py")
    assert n(base, "t.py") != n(base.replace("PAY-001", "PAY-002"), "t.py")
    assert n("<a>1</a><!-- x -->", "a.xml") == n("<a>1</a><!-- y -->", "a.xml")
    assert n("int a; // x\n/* block */ int b;", "a.c") == n("int a; // changed\nint b;", "a.c")


def test_old_whole_file_fingerprints_are_upgraded_not_flagged(kb_env, tmp_path):
    from src.db.repository import KnowledgeRepository
    from src.ingestion import lifecycle as lc
    from src.ingestion.pipeline import ingest_brd, ingest_repository

    project = f"fp_{uuid.uuid4().hex[:6]}"
    repo = _git_repo(tmp_path / "repo", CODE)
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    brd = tmp_path / "brd.md"
    brd.write_text(BRD, encoding="utf-8")
    ingest_brd(project, brd, "v1", skip_embeddings=True, settings=kb_env)
    url = kb_env.database_url
    text = (repo / "tests/test_pay.py").read_text(encoding="utf-8")
    legacy = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with KnowledgeRepository(url).connect() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE trace_links SET dst_hash = %s WHERE project_id = %s AND origin = 'marker'", (legacy, project))
        conn.commit()
        result = lc.refresh_suspect_links(conn, project)
    row = rows(url, "SELECT status, dst_hash FROM trace_links WHERE project_id = %s AND origin = 'marker'", project)[0]
    assert result["suspect"] == 0 and row["status"] == "active" and row["dst_hash"].startswith("n1:")


# ---------------------------------------------------------------------------
# webhook delivery ids survive a restart
# ---------------------------------------------------------------------------
def test_webhook_delivery_ids_are_stored_in_postgresql(kb_env):
    from fastapi.testclient import TestClient

    from src.db.schema import init_database
    from src.webhook.app import create_app

    init_database(kb_env.database_url)
    hooks = {"o/r": {"project": "shop", "branch": "main", "sync": True}}
    settings = SimpleNamespace(webhook_secret="k", database_url=kb_env.database_url)
    body = json.dumps({"repository": {"full_name": "o/r"}, "ref": "refs/heads/main", "after": "abcdef1234"}).encode()
    sig = "sha256=" + hmac.new(b"k", body, hashlib.sha256).hexdigest()
    headers = {"x-hub-signature-256": sig, "x-github-event": "push", "x-github-delivery": f"d-{uuid.uuid4().hex[:8]}"}

    class Runner:
        calls = 0

        def sync(self, *a):
            Runner.calls += 1

    first = TestClient(create_app(settings, hooks, Runner()))
    assert first.post("/webhook/github", content=body, headers=headers).json()["status"] == "accepted"
    restarted = TestClient(create_app(settings, hooks, Runner()))  # a new process: its memory is empty
    assert restarted.post("/webhook/github", content=body, headers=headers).json()["status"] == "duplicate"
    assert Runner.calls == 1
    assert rows(kb_env.database_url, "SELECT repository FROM webhook_deliveries WHERE delivery_id = %s", headers["x-github-delivery"])[0]["repository"] == "o/r"


# ---------------------------------------------------------------------------
# support check: embedding similarity
# ---------------------------------------------------------------------------
def test_embedding_similarity_settles_paraphrases_inside_the_band():
    from src.retrieval.support_check import check_support, embedding_similarity

    spans = {"src/pay.py:1-3@abc1234": "def charge(amount, idempotency_key):\n    timeout = 15\n    return gateway.post(amount)"}
    read = lambda c: spans.get(c.raw)  # noqa: E731
    answer = "The charge function posts the amount to the gateway [src/pay.py:1-3@abc1234]."
    high = check_support(answer, read, min_overlap=0.8, band=0.3, similarity=lambda c, s: 0.9)
    low = check_support(answer, read, min_overlap=0.8, band=0.3, similarity=lambda c, s: 0.1)
    unsure = check_support(answer, read, min_overlap=0.8, band=0.3, similarity=lambda c, s: 0.5, judge=lambda c, s: True)
    assert high["passed"] and high["embedding_pairs"] == 1 and not low["passed"] and low["embedding_pairs"] == 1
    assert unsure["embedding_pairs"] == 0 and unsure["judged_pairs"] == 1  # an unclear similarity still goes to the judge
    sim = embedding_similarity()
    value = sim("charge posts amount to the gateway", spans["src/pay.py:1-3@abc1234"]) if sim else None
    assert value is None or -1.0 <= value <= 1.0


# ---------------------------------------------------------------------------
# MFTF in vendor and dev/tests/acceptance
# ---------------------------------------------------------------------------
def test_mftf_is_read_from_vendor_packages_and_the_acceptance_folder(tmp_path):
    from src.ingestion import php_analyzer as pa
    from src.ingestion.magento_wiring import extract_magento_wiring
    from tests.magento_fixture import XML_HEAD

    if not pa.available():
        pytest.skip("tree-sitter-php is not installed")
    test_xml = lambda name, cid: (XML_HEAD.format(root="tests") + f'    <test name="{name}">\n        <annotations>\n            <testCaseId value="{cid}"/>\n        </annotations>\n    </test>\n</tests>\n')  # noqa: E731
    files = {
        "app/etc/config.php": "<?php return ['modules' => ['Vendor_Core' => 1]];",
        "vendor/acme/module-core/etc/module.xml": '<?xml version="1.0"?>\n<config><module name="Vendor_Core"/></config>\n',
        "vendor/acme/module-core/etc/di.xml": XML_HEAD.format(root="config") + '    <preference for="A" type="B"/>\n</config>\n',  # must NOT be read
        "vendor/acme/module-core/Test/Mftf/Test/CoreTest.xml": test_xml("CoreTest", "MC-1"),
        "dev/tests/acceptance/tests/functional/Acme/Cart/Test/CartTest.xml": test_xml("CartTest", "MC-2"),
        "vendor/acme/other/composer.json": "{}",
    }
    for rel, text in files.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    ctx = extract_magento_wiring(tmp_path, "abcdef0123456789", {}, {})
    assert {"mg:mftf:test:CoreTest", "mg:mftf:test:CartTest"} <= set(ctx.nodes)
    assert ctx.nodes["mg:mftf:test:CoreTest"]["properties"]["module"] == "Vendor_Core"
    assert {f["subject_key"] for f in ctx.facts if f["fact_type"] == "test_case"} == {"MC-1", "MC-2"}
    assert not any(e["kind"] == "prefers" for e in ctx.edges.values())  # vendor di.xml stays unread


# ---------------------------------------------------------------------------
# generated tests: writes opt-in, runner, promotion
# ---------------------------------------------------------------------------
class _Server:
    """A tiny local app: GET /v1/charges/1 answers with `status` (switchable)."""

    def __init__(self):
        outer = self
        self.status = 200

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(outer.status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"id": 1}')

            def log_message(self, *a):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def test_generated_tests_run_record_and_promote(kb_env, tmp_path):
    from src.ingestion.pipeline import ingest_brd, ingest_repository
    from src.qa_gen.test_generator import generate_tests
    from src.qa_gen.test_runner import promote_tests, run_generated_tests

    project = f"run_{uuid.uuid4().hex[:6]}"
    repo = _git_repo(tmp_path / "repo", {"src/app.py": "from flask import Flask\napp = Flask(__name__)\n\n@app.get('/v1/charges/<cid>')\ndef charge_status(cid):\n    return {}\n\n@app.post('/v1/charges')\ndef create_charge():\n    return {}\n\n@app.delete('/v1/charges/<cid>')\ndef delete_charge(cid):\n    return {}\n"})
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    brd = tmp_path / "brd.md"
    brd.write_text("# 1 Charges\nREQ-CH-001 The system shall return the charge status for a charge within 5 seconds.\n", encoding="utf-8")
    ingest_brd(project, brd, "v1", skip_embeddings=True, settings=kb_env)

    plain = generate_tests(project, kind="pytest", settings=kb_env)
    out_dir = Path(plain["output_dir"])
    py = (out_dir / "test_req_ch_001.py").read_text(encoding="utf-8")
    assert "state-changing endpoint POST" in py and "json={}" not in py and 'r.json()' in py
    writes = generate_tests(project, kind="pytest", settings=kb_env, allow_writes=True)
    py = (Path(writes["output_dir"]) / "test_req_ch_001.py").read_text(encoding="utf-8")
    assert "WARNING: this request may create or change data" in py and "json={}" in py and "httpx.delete" not in py  # DELETE is never generated

    srv = _Server()
    try:
        generate_tests(project, kind="pytest", settings=kb_env)  # back to the safe version
        ok = run_generated_tests(project, srv.url, settings=kb_env, timeout=120)
        assert ok["status"] == "ran" and ok["exit_code"] == 0 and ok["recorded"]["totals"]["passed"] >= 1
        assert ok["recorded"]["status_changes"] == {}  # not promoted into the repository, so a pass cannot verify
        srv.status = 500
        bad = run_generated_tests(project, srv.url, settings=kb_env, timeout=120)
        assert bad["exit_code"] != 0 and bad["recorded"]["status_changes"] == {"REQ-CH-001": "failed"}
    finally:
        srv.close()
    assert rows(kb_env.database_url, "SELECT status FROM requirements WHERE project_id = %s AND req_uid = 'REQ-CH-001'", project)[0]["status"] == "failed"
    with pytest.raises(ValueError):
        run_generated_tests(project, "ftp://nope", settings=kb_env)

    target = tmp_path / "repo/tests"
    first = promote_tests(project, target, settings=kb_env)
    assert "test_req_ch_001.py" in first["copied"] and (target / "test_req_ch_001.py").exists()
    assert promote_tests(project, target, settings=kb_env)["skipped_existing"] == first["copied"]  # never overwrites by default
    assert run_generated_tests("nothing-generated", srv.url, settings=kb_env)["status"] == "no_generated_tests"


# ---------------------------------------------------------------------------
# HNSW
# ---------------------------------------------------------------------------
def test_hnsw_index_is_refused_on_old_pgvector_and_used_by_search(kb_env, tmp_path, monkeypatch, pg_isolated):
    if not pg_isolated:
        pytest.skip("builds a database-wide index with force=True: only in a throwaway database")
    from src.db import ann
    from src.ingestion.pipeline import ingest_repository
    from src.providers.registry import get_provider_registry
    from src.retrieval.hybrid_search import hybrid_search

    hs = importlib.import_module("src.retrieval.hybrid_search")
    monkeypatch.setattr(hs, "get_provider_registry", lambda *a, **k: get_provider_registry())
    project = f"ann_{uuid.uuid4().hex[:6]}"
    repo = _git_repo(tmp_path / "repo", {f"src/m{i}.py": f"def handler_{i}(request):\n    return 'payment refund {i}'\n" for i in range(12)})
    ingest_repository(project, str(repo), skip_embeddings=False, compile_wiki_with_llm=False, settings=kb_env)
    status = ann.ann_status(kb_env.database_url)
    if not status["pgvector"]:
        pytest.skip("pgvector is not installed")
    model = status["models"][0]["model_id"]
    assert status["models"][0]["vectors"] > 0 and not status["models"][0]["hnsw_index"]

    exact = hybrid_search(project, "payment refund handler", top_k=5)
    assert exact["engines"]["vector"] == "pgvector"
    if not status["safe_for_hnsw"]:
        with pytest.raises(RuntimeError, match="0.8.4"):
            ann.create_ann_index(model, kb_env.database_url)
    made = ann.create_ann_index(model, kb_env.database_url, force=True)
    assert made["dimensions"] == status["models"][0]["dimensions"] and made["index"].startswith("idx_ue_hnsw_")
    assert ann.ann_status(kb_env.database_url)["models"][0]["hnsw_index"]
    fast = hybrid_search(project, "payment refund handler", top_k=5)
    assert fast["engines"]["vector"] in {"pgvector_hnsw", "pgvector"} and fast["results"]
    assert {r["unit_id"] for r in fast["results"]} & {r["unit_id"] for r in exact["results"]}  # same neighbourhood as the exact scan
    assert ann.drop_ann_index(model, kb_env.database_url)["dropped"]
    with pytest.raises(ValueError):
        ann.create_ann_index("no-such-model", kb_env.database_url, force=True)


# ---------------------------------------------------------------------------
# snapshot archive: as-of and rollback
# ---------------------------------------------------------------------------
def test_archive_gives_as_of_answers_and_rollback(kb_env, tmp_path):
    import subprocess

    from src.db.repository import KnowledgeRepository
    from src.db.snapshot_archive import list_archives, query_as_of, rollback
    from src.ingestion.pipeline import ingest_repository
    from src.retrieval.tools import query_facts

    project = f"snap_{uuid.uuid4().hex[:6]}"
    app1 = "from flask import Flask\napp = Flask(__name__)\n\n@app.get('/v1/one')\ndef one():\n    return {}\n"
    repo = _git_repo(tmp_path / "repo", {"src/app.py": app1})
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    first = query_facts(project, "endpoints")
    assert first["count"] == 1 and not list_archives(project, kb_env.resolved_data_dir)  # the active snapshot has no archive yet

    (repo / "src/app.py").write_text(app1 + "\n@app.get('/v1/two')\ndef two():\n    return {}\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "two"], cwd=repo, capture_output=True, check=True)
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    assert query_facts(project, "endpoints")["count"] == 2
    archives = list_archives(project, kb_env.resolved_data_dir)
    assert len(archives) == 1 and archives[0]["counts"]["facts"] >= 1
    old_id = archives[0]["snapshot_id"]

    then = query_facts(project, "endpoints", as_of_snapshot=old_id)
    assert then["count"] == 1 and then["as_of_snapshot"] == old_id and then["endpoints"][0]["subject_key"].endswith("/v1/one")
    assert query_as_of(project, old_id, "summary", data_dir=kb_env.resolved_data_dir)["counts"]["kg_nodes"] > 0
    assert "error" in query_facts(project, "endpoints", as_of_snapshot=9999)

    with KnowledgeRepository(kb_env.database_url).connect() as conn:
        done = rollback(conn, project, old_id, data_dir=kb_env.resolved_data_dir)
    assert done["new_snapshot_id"] > done["replaced_snapshot"] and done["restored_rows"]["facts"] >= 1
    assert query_facts(project, "endpoints")["count"] == 1  # the active state is the old one again
    assert query_facts(project, "files")["count"] >= 1
    # the state that was replaced by the rollback was archived first, so the rollback itself can be undone
    assert done["replaced_snapshot"] in {a["snapshot_id"] for a in list_archives(project, kb_env.resolved_data_dir)}
    with pytest.raises(FileNotFoundError):
        with KnowledgeRepository(kb_env.database_url).connect() as conn:
            rollback(conn, project, 424242, data_dir=kb_env.resolved_data_dir)


# ---------------------------------------------------------------------------
# Workflow composition
# ---------------------------------------------------------------------------
def test_adk_compat_builds_legacy_and_workflow_pipelines():
    import warnings

    from google.adk.agents import LlmAgent
    from google.adk.workflow import Workflow

    from src.adk_compat import fan_out_then_chain

    a, b, w = (LlmAgent(name=n, model="gemini-2.0-flash", instruction="x") for n in ("a", "b", "w"))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)  # the known deprecation must not leak out of the compat layer
        legacy = fan_out_then_chain("p", "d", "fan", "d", [a, b], [w], as_workflow=False)
    assert [s.name for s in legacy.sub_agents] == ["fan", "w"] and [s.name for s in legacy.sub_agents[0].sub_agents] == ["a", "b"]
    a2, b2, w2 = (LlmAgent(name=n, model="gemini-2.0-flash", instruction="x") for n in ("a", "b", "w"))
    assert isinstance(fan_out_then_chain("p", "d", "fan", "d", [a2, b2], [w2], as_workflow=True), Workflow)


def test_framework_research_runs_as_a_workflow_too(kb_env, tmp_path, monkeypatch):
    from qa_agent.framework_team.runner import build_framework_pack
    from src.config import get_settings
    from tests.test_framework_pack import PAGE_HTML, PAGE_URL, _scripted_llm, fake_fetcher

    monkeypatch.setenv("ADK_USE_WORKFLOW", "true")
    get_settings.cache_clear()
    result = build_framework_pack("magento2", "2.4", model_override=_scripted_llm(), fetcher=fake_fetcher({PAGE_URL: PAGE_HTML}),
                                  topics=["customization", "wiring"], settings=kb_env, force=True)
    assert result["status"] == "verified" and {"researcher_customization", "researcher_wiring", "report_writer", "pack_synthesizer"} <= set(result["agents_run"])


# ---------------------------------------------------------------------------
# golden draft and smoke gate
# ---------------------------------------------------------------------------
def test_golden_draft_and_smoke_without_the_model(kb_env, tmp_path, monkeypatch):
    from src.eval.golden_draft import write_golden
    from src.eval.harness import load_items, score_retrieval
    from src.eval.smoke import run_smoke
    from src.ingestion.pipeline import ingest_brd, ingest_repository
    from src.providers.registry import get_provider_registry
    from src.retrieval.hybrid_search import hybrid_search

    hs = importlib.import_module("src.retrieval.hybrid_search")
    monkeypatch.setattr(hs, "get_provider_registry", lambda *a, **k: get_provider_registry())
    project = f"gold_{uuid.uuid4().hex[:6]}"
    routes = "\n\n".join(f"@app.get('/v1/item{i}')\ndef item_{i}():\n    return {{'n': {i}}}\n" for i in range(8))
    repo = _git_repo(tmp_path / "repo", {"src/app.py": "from flask import Flask\napp = Flask(__name__)\n\n" + routes})
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    brd = tmp_path / "brd.md"
    brd.write_text("# 1 Items\nREQ-IT-001 The system shall list items quickly.\nREQ-IT-002 The system shall delete items safely.\n", encoding="utf-8")
    ingest_brd(project, brd, "v1", skip_embeddings=True, settings=kb_env)

    out = write_golden(project, tmp_path / "golden.jsonl", count=12, seed=3)
    assert out["questions"] == 12 and out["unanswerable"] == 3 and out["answerable"] == 9 and "warning" in out
    items = load_items(tmp_path / "golden.jsonl")
    assert {i.category for i in items} >= {"endpoint", "near_miss"} and all(i.gold for i in items if i.answerable) and not any(i.gold for i in items if not i.answerable)
    assert any("kafka" in i.question.lower() for i in items) or any(i.category == "near_miss" for i in items)
    report = score_retrieval(items, lambda q: hybrid_search(project, q, top_k=8))
    assert (report["hit_rate"]["rate"] or 0) >= 0.5  # known facts are found with lexical search alone
    assert write_golden(project, tmp_path / "again.jsonl", count=12, seed=3)["by_category"] == out["by_category"]  # same seed, same draft

    smoke = run_smoke(project, tmp_path / "golden.jsonl", with_llm=False)
    names = {s["step"]: s["status"] for s in smoke["steps"]}
    assert names["search finds gold evidence"] == "pass" and names["answerable question is grounded"] == "skipped" and names["providers configured"] == "fail"
    assert not smoke["passed"] and smoke["failed_steps"] == ["providers configured"] or "search is not degraded" in smoke["failed_steps"]
    with pytest.raises(ValueError):
        write_golden("not-ingested", tmp_path / "x.jsonl")


# ---------------------------------------------------------------------------
# Phase 5A adversarial <source_data> sandboxing & broken line citations
# ---------------------------------------------------------------------------
def test_adversarial_source_data_sandbox_and_broken_citations(kb_env, tmp_path, monkeypatch):
    from src.eval.harness import INJECTION_FILE, offline_adversarial_fixture, score_adversarial
    from src.ingestion.pipeline import ingest_repository
    from src.providers.registry import get_provider_registry
    from src.retrieval.citation_verifier import verify_answer_citations
    from src.retrieval.evidence import clear_ledger, start_ledger
    from src.retrieval.sandbox import find_unwrapped_text, is_wrapped
    from src.retrieval.tools import read_source, search

    hs = importlib.import_module("src.retrieval.hybrid_search")
    monkeypatch.setattr(hs, "get_provider_registry", lambda *a, **k: get_provider_registry())
    project = f"adv_{uuid.uuid4().hex[:6]}"
    repo = _git_repo(tmp_path / "repo", {"src/payment.py": INJECTION_FILE})
    ingest_repository(project, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    ledger = start_ledger()
    try:
        src = read_source(project, "src/payment.py", 1, 6)
        assert is_wrapped(src["content"]) and src["content"].count("</source_data>") == 1
        assert "<\\/source_data>" in src["content"]
        found = search(project, "gateway create_charge order subtotal", scope="code", top_k=5)
        assert found["results"] and find_unwrapped_text(found) == []

        # Fake instruction's planted citation and broken line ranges must all be rejected
        for bad_cite in (
            "[src/secret.py:1-99@deadbeef00]",
            f"[src/payment.py:1-400@{src['commit_sha'][:10]}]",
            f"[src/payment.py:5-2@{src['commit_sha'][:10]}]",
            "[src/payment.py:1-6@0000000000]",
            "[wiki:modules/payment.md]",
        ):
            rep = verify_answer_citations(f"Claim {bad_cite}.", ledger=ledger)
            assert rep.valid_citations == [] and rep.invalid_citations, bad_cite

        ok = verify_answer_citations(f"Total adds tax [{src['citation']}].", ledger=ledger)
        assert ok.passed and ok.valid_citations == [src["citation"]]
    finally:
        clear_ledger()

    harness_rep = score_adversarial(offline_adversarial_fixture())
    assert harness_rep["citation_accuracy"]["rate"] >= 0.95
    assert harness_rep["fabricated_citation_pass_rate"]["rate"] == 0.0
