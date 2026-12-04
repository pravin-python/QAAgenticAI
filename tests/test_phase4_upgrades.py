from __future__ import annotations

"""
Comprehensive tests for Phase 4A (Multi-Framework Detector & Wiring Extractors),
Phase 4B (Atomic Tables, Semantic Dedup, Cross-Repo Links, CAG Router, Search Extensions),
and Phase 4C (E-Commerce Playbooks, Sandboxed Playwright Runner, Closed-Loop Failure Triage).
"""

import json
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.execution.playwright_runner import ExecutionSafetyError, RunExecutionOutput, run_live_qa_suite, validate_target_url
from src.execution.triage_loop import admit_verified_fix, triage_failed_run
from src.frameworks.detector import detect_frameworks
from src.frameworks.playbooks import get_playbook, list_playbooks, render_playbook_playwright_spec, routes_for_framework
from src.frameworks.registry import get_seed
from src.ingestion.brd_parser import parse_brd_document
from src.ingestion.code_analyzer import analyze_repository
from src.ingestion.cross_repo import get_cross_repo_links, link_cross_repo_contracts
from src.ingestion.lesson_gate import find_semantic_duplicate, text_similarity
from src.ingestion.living_memory import record_lesson
from src.ingestion.pipeline import ingest_repository
from src.retrieval.context_router import build_cag_tool_results, choose_retrieval_mode
from src.retrieval.evidence import clear_ledger, start_ledger
from src.retrieval.hybrid_search import hybrid_search


def _init_git(repo: Path) -> None:
    for cmd in (["init"], ["config", "user.email", "qa@test.local"], ["config", "user.name", "QA"], ["add", "."], ["commit", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=repo, capture_output=True, check=True)


# ======================================================================
# Phase 4A — Multi-Framework Detection & 5 Wiring Extractors
# ======================================================================
def test_detector_and_registry_support_shopify_and_shopware(tmp_path: Path):
    # Shopify theme + app markers
    sh = tmp_path / "shopify_store"
    (sh / "config").mkdir(parents=True)
    (sh / "layout").mkdir()
    (sh / "config" / "settings_schema.json").write_text(json.dumps([{"name": "Cart", "settings": [{"id": "cart_type"}]}]), encoding="utf-8")
    (sh / "layout" / "theme.liquid").write_text("{% section 'header' %}\n{% render 'cart-drawer' %}\n", encoding="utf-8")
    (sh / "shopify.app.toml").write_text('name = "demo"\napi_version = "2025-01"\n[[webhooks.subscriptions]]\ntopics = ["orders/create"]\nuri = "/webhooks/orders"\n', encoding="utf-8")
    facts = detect_frameworks(sh)
    assert any(f.framework == "shopify" for f in facts)
    assert get_seed("shopify") is not None and "shopify.dev" in get_seed("shopify").allow_domains

    # Shopware 6 composer detection
    sw = tmp_path / "shopware_store"
    sw.mkdir()
    (sw / "composer.json").write_text(json.dumps({"require": {"shopware/core": "^6.6"}}), encoding="utf-8")
    sw_facts = detect_frameworks(sw)
    assert any(f.framework == "shopware6" and f.version == "6.6" for f in sw_facts)
    assert get_seed("shopware6") is not None and "developer.shopware.com" in get_seed("shopware6").allow_domains


def test_shopify_wiring_extractor(tmp_path: Path):
    repo = tmp_path / "shop"
    (repo / "config").mkdir(parents=True)
    (repo / "layout").mkdir()
    (repo / "snippets").mkdir()
    (repo / "app").mkdir()
    (repo / "config" / "settings_schema.json").write_text(json.dumps([{"name": "Checkout", "settings": [{"id": "enable_coupon"}]}]), encoding="utf-8")
    (repo / "layout" / "theme.liquid").write_text("{% section 'header' %}\n{% render 'price-badge' %}\n", encoding="utf-8")
    (repo / "snippets" / "price-badge.liquid").write_text("<span>{{ product.price }}</span>\n", encoding="utf-8")
    (repo / "shopify.app.toml").write_text(
        'api_version = "2025-01"\n[[webhooks.subscriptions]]\ntopics = ["orders/create", "refunds/create"]\nuri = "/webhooks/orders"\n',
        encoding="utf-8",
    )
    (repo / "app" / "queries.graphql").write_text("query GetCart($id: ID!) { cart(id: $id) { id } }\n", encoding="utf-8")

    res = analyze_repository("p_shopify", 1, "src1", repo, "abc1234567")
    edge_kinds = {e["edge_kind"] for e in res.edges}
    assert {"renders", "declares_setting", "handles_webhook", "calls_graphql"} <= edge_kinds
    assert any(f["subject_key"] == "WEBHOOK orders/create" for f in res.facts)


def test_shopware_wiring_extractor(tmp_path: Path):
    repo = tmp_path / "sw6"
    (repo / "src" / "Resources" / "config").mkdir(parents=True)
    (repo / "src" / "Resources" / "views" / "storefront").mkdir(parents=True)
    (repo / "composer.json").write_text(json.dumps({"require": {"shopware/core": "^6.6"}}), encoding="utf-8")
    (repo / "src" / "Resources" / "config" / "services.xml").write_text(
        """<container><services>
        <service id="Acme\\Plugin\\CartSubscriber">
            <argument type="service" id="Shopware\\Core\\Checkout\\Cart\\SalesChannel\\CartService"/>
            <tag name="kernel.event_subscriber"/>
        </service>
        <service id="Acme\\Plugin\\CustomDefinition">
            <tag name="shopware.entity.definition" entity="acme_custom"/>
        </service>
        </services></container>""",
        encoding="utf-8",
    )
    (repo / "src" / "Resources" / "views" / "storefront" / "cart.html.twig").write_text(
        "{% sw_extends '@Storefront/storefront/page/checkout/cart/index.html.twig' %}\n{% sw_include '@Acme/component/coupon.html.twig' %}\n",
        encoding="utf-8",
    )

    res = analyze_repository("p_sw6", 1, "src1", repo, "abc1234567")
    edge_kinds = {e["edge_kind"] for e in res.edges}
    assert {"injects", "observes", "defines_entity", "extends_template", "renders"} <= edge_kinds


def test_wordpress_and_laravel_blade_extractors(tmp_path: Path):
    # WordPress + WooCommerce hooks
    wp = tmp_path / "wp"
    wp.mkdir()
    (wp / "wp-config.php").write_text("<?php // wp\n", encoding="utf-8")
    (wp / "plugin.php").write_text(
        """<?php
        add_action('woocommerce_before_checkout_form', 'acme_apply_vip_discount', 20);
        add_filter('woocommerce_cart_total', [CheckoutHelper::class, 'adjust_total'], 15);
        add_shortcode('vip_banner', 'render_vip_banner');
        register_rest_route('acme/v1', '/discount', ['methods' => 'POST']);
        do_action('acme_discount_applied');
        """,
        encoding="utf-8",
    )
    wp_res = analyze_repository("p_wp", 1, "src1", wp, "abc1234567")
    wp_kinds = {e["edge_kind"] for e in wp_res.edges}
    assert {"observes", "filters", "dispatches", "routes_to"} <= wp_kinds
    assert any(f["subject_key"] == "REST /wp-json/acme/v1/discount" for f in wp_res.facts)

    # Laravel Blade templates
    lv = tmp_path / "laravel_app"
    (lv / "resources" / "views").mkdir(parents=True)
    (lv / "composer.json").write_text(json.dumps({"require": {"laravel/framework": "^11.0"}}), encoding="utf-8")
    (lv / "resources" / "views" / "checkout.blade.php").write_text(
        "@extends('layouts.app')\n@include('partials.coupon-box')\n<x-alert-banner />\n",
        encoding="utf-8",
    )
    lv_res = analyze_repository("p_lv", 1, "src1", lv, "abc1234567")
    lv_kinds = {e["edge_kind"] for e in lv_res.edges}
    assert {"extends_template", "renders"} <= lv_kinds


def test_python_web_and_js_ts_extractors(tmp_path: Path):
    # FastAPI + Django extras
    py_repo = tmp_path / "py_web"
    py_repo.mkdir()
    (py_repo / "requirements.txt").write_text("fastapi==0.115.0\ndjango==5.1.0\n", encoding="utf-8")
    (py_repo / "api.py").write_text(
        """from fastapi import APIRouter, Depends, FastAPI
app = FastAPI()
router = APIRouter(prefix="/api/v1")
def get_db():
    return None
@router.post("/cart")
def add_to_cart(db=Depends(get_db)):
    return {"ok": True}
app.include_router(router, prefix="/shop")
""",
        encoding="utf-8",
    )
    (py_repo / "settings.py").write_text('MIDDLEWARE = ["django.middleware.security.SecurityMiddleware", "app.mw.AuditMiddleware"]\n', encoding="utf-8")
    (py_repo / "serializers.py").write_text(
        "class OrderSerializer(ModelSerializer):\n    class Meta:\n        model = Order\nclass OrderViewSet(ModelViewSet):\n    serializer_class = OrderSerializer\n",
        encoding="utf-8",
    )
    py_res = analyze_repository("p_py", 1, "src1", py_repo, "abc1234567")
    py_kinds = {e["edge_kind"] for e in py_res.edges}
    assert {"routes_to", "injects", "mounts_router", "uses_middleware", "serializes", "uses_serializer"} <= py_kinds
    assert any(f["subject_key"] == "POST /api/v1/cart" for f in py_res.facts)

    # Full-stack JS/TS (Next.js + Express + Zustand + fetch('/api/cart') bridge)
    js_repo = tmp_path / "mern"
    (js_repo / "app" / "api" / "cart").mkdir(parents=True)
    (js_repo / "components").mkdir()
    (js_repo / "store").mkdir()
    (js_repo / "package.json").write_text(json.dumps({"dependencies": {"next": "15.0.0", "express": "4.21.0"}}), encoding="utf-8")
    (js_repo / "app" / "api" / "cart" / "route.ts").write_text("export async function POST(req) { return Response.json({}); }\n", encoding="utf-8")
    (js_repo / "components" / "CartButton.tsx").write_text("export function add() { return fetch('/api/cart', { method: 'POST' }); }\n", encoding="utf-8")
    (js_repo / "store" / "cartStore.ts").write_text("export const useCartStore = create((set) => ({ items: [] }));\n", encoding="utf-8")
    (js_repo / "server.js").write_text("app.use(cors);\napp.get('/api/health', healthHandler);\n", encoding="utf-8")
    js_res = analyze_repository("p_js", 1, "src1", js_repo, "abc1234567")
    js_kinds = {e["edge_kind"] for e in js_res.edges}
    assert {"routes_to", "calls_api", "defines_store", "uses_middleware"} <= js_kinds
    # Frontend fetch('/api/cart') linked directly to the Next.js /api/cart backend route node
    assert any(e["edge_kind"] == "calls_api" and e["dst_node_id"] == "next:route:POST /api/cart" for e in js_res.edges)


# ======================================================================
# Phase 4B — Atomic Tables, Semantic Dedup, Cross-Repo, CAG, Search Extensions
# ======================================================================
def test_brd_parser_keeps_tables_atomic_as_brd_table(tmp_path: Path):
    brd = tmp_path / "tax_brd.md"
    brd.write_text(
        "# 1. Tax Rules\n"
        "The system shall calculate VAT according to the country schedule below.\n"
        "| Country | Rate | Threshold |\n"
        "| --- | --- | --- |\n"
        "| DE | 19% | 100 EUR |\n"
        "| FR | 20% | 150 EUR |\n"
        "Orders exceeding the threshold must apply reverse charge validation.\n",
        encoding="utf-8",
    )
    parsed = parse_brd_document("demo", 1, "src_brd_1", brd, tmp_path / "raw")
    tables = [u for u in parsed.units if u["unit_type"] == "brd_table"]
    sections = [u for u in parsed.units if u["unit_type"] == "brd_section"]
    assert len(tables) == 1
    assert "| DE | 19% | 100 EUR |" in tables[0]["content"] and "| FR | 20% | 150 EUR |" in tables[0]["content"]
    assert tables[0]["metadata"]["atomic_table"] is True
    assert len(sections) == 1


def test_semantic_deduplication_gate_merges_paraphrased_lessons(tmp_path: Path):
    # Similarity check catches near-duplicate wording deterministically
    sim = text_similarity(
        "Missing idempotency key check on refund table causes duplicate refund charges",
        "Missing idempotency key check on refund table caused duplicate refund charge",
    )
    assert sim >= 0.85
    assert find_semantic_duplicate(
        "Missing idempotency key check on refund table caused duplicate refund charge",
        ["Unrelated CSS layout glitch in header", "Missing idempotency key check on refund table causes duplicate refund charges"],
    ) is not None

    fake_settings = SimpleNamespace(wiki_dir=tmp_path / "wiki")
    l1 = record_lesson(
        project_id="demo", module_slug="payments",
        symptom="Duplicate refund",
        root_cause="Missing idempotency key check on refund table causes duplicate refund charges",
        fix="Add unique constraint on idempotency_key",
        evidence_span="src/pay.py:42@abc1234", test_ref="tests/test_pay.py::test_idem", verified_by_test=True,
        settings=fake_settings,
    )
    # Phase 5A item 5 (deliberate change): one verified run is only a hidden candidate until a 2nd independent run confirms it
    assert l1["status"] == "candidate" and l1["confirmation_count"] == 1
    l2 = record_lesson(
        project_id="demo", module_slug="payments",
        symptom="Double refund on retry",
        root_cause="Missing idempotency key check on refund table caused duplicate refund charge",
        fix="Add unique constraint on idempotency_key",
        evidence_span="src/pay.py:42@def5678", test_ref="tests/test_pay.py::test_idem", verified_by_test=True,
        settings=fake_settings,
    )
    # the paraphrased root cause (cosine >= 0.85) is the SAME lesson, so the 2nd independent run (new run id, new commit) promotes it
    assert l2["status"] == "admitted" and l2["confirmation_count"] == 2 and l2.get("promoted") is True
    l3 = record_lesson(
        project_id="demo", module_slug="payments",
        symptom="Refund charged twice again",
        root_cause="Missing idempotency key check on refund table causes duplicate refund charges",
        fix="Add unique constraint on idempotency_key",
        evidence_span="src/pay.py:42@9990000", test_ref="tests/test_pay.py::test_idem", verified_by_test=True,
        settings=fake_settings,
    )
    assert l3["confirmation_count"] == 3 and l3.get("deduplicated") is True


def test_cross_repo_links_cag_router_and_search_extensions(kb_env, tmp_path: Path):
    # 1. Separate Frontend repo (React) + Backend repo (FastAPI)
    fe_dir = tmp_path / "fe_repo"
    fe_dir.mkdir()
    (fe_dir / "package.json").write_text(json.dumps({"dependencies": {"react": "19.0.0"}}), encoding="utf-8")
    (fe_dir / "checkout.tsx").write_text("export async function submitCart() { return fetch('/api/cart/checkout', { method: 'POST' }); }\n", encoding="utf-8")
    _init_git(fe_dir)

    be_dir = tmp_path / "be_repo"
    be_dir.mkdir()
    (be_dir / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")
    (be_dir / "cart_api.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n@app.post('/api/cart/checkout')\ndef checkout_cart():\n    return {'discount': 10}\n",
        encoding="utf-8",
    )
    _init_git(be_dir)

    fe_proj = f"fe_{uuid.uuid4().hex[:6]}"
    be_proj = f"be_{uuid.uuid4().hex[:6]}"
    ingest_repository(fe_proj, str(fe_dir), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    ingest_repository(be_proj, str(be_dir), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    # Cross-Repo api_contract_link
    linked = link_cross_repo_contracts(fe_proj, be_proj, workspace_id="shop_ws", settings=kb_env)
    assert linked["linked"] >= 1
    assert linked["edges"][0]["api_path"] == "/api/cart/checkout"
    assert len(get_cross_repo_links(fe_proj, api_path="/api/cart/checkout", settings=kb_env)) >= 1

    # CAG (<100K tokens) returns citable tool_result spans and registers into EvidenceLedger
    assert choose_retrieval_mode(12_000, cag_enabled=True) == "cag"
    assert choose_retrieval_mode(150_000, cag_enabled=True) == "rag"
    assert choose_retrieval_mode(12_000, cag_enabled=False) == "rag"
    ledger = start_ledger()
    try:
        cag = build_cag_tool_results(be_proj, scope="code", settings=kb_env)
        assert cag["mode"] == "cag" and cag["results"]
        assert any(r["citable"] and r["citation"].startswith("cart_api.py:") for r in cag["results"])
        assert len(ledger.spans) >= 1
    finally:
        clear_ledger()

    # Search extensions: source_ids filter + expand_graph=True + use_cag=True
    res_graph = hybrid_search(be_proj, "checkout_cart", scope="code", expand_graph=True, settings=kb_env)
    assert res_graph["results"] and "graph_context" in res_graph
    assert isinstance(res_graph["graph_context"]["edges"], list)

    res_empty_src = hybrid_search(be_proj, "checkout_cart", scope="code", source_ids=["src_does_not_exist"], settings=kb_env)
    assert res_empty_src["results"] == []

    res_cag = hybrid_search(be_proj, "anything", scope="code", use_cag=True, settings=kb_env)
    assert res_cag["mode"] == "cag" and res_cag["results"]


# ======================================================================
# Phase 4C — Playbooks, Sandboxed Playwright Runner, Closed-Loop Triage
# ======================================================================
def test_playbooks_and_live_qa_runner_closed_loop(kb_env, tmp_path: Path):
    assert {"storefront_e2e", "admin_api"} <= set(list_playbooks())
    assert routes_for_framework("magento2")["cart"] == "/checkout/cart/"
    assert routes_for_framework("shopify")["cart"] == "/cart"
    spec = render_playbook_playwright_spec("storefront_e2e", framework="shopify", req_tag="REQ-CHK-001")
    assert "@playwright/test" in spec and "network_errors.json" in spec and "dom_snapshot.html" in spec

    # Safety guard: non-allowlisted external host refused
    with pytest.raises(ExecutionSafetyError):
        validate_target_url("https://prod.example.com")
    assert validate_target_url("https://staging.example.com", allow_hosts=["staging.example.com"]) == "https://staging.example.com"

    # Ingest a small FastAPI backend so triage can correlate failing /api/cart/checkout -> cart_api.py
    repo = tmp_path / "qa_app"
    repo.mkdir()
    (repo / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")
    (repo / "cart_api.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n@app.post('/api/cart/checkout')\ndef checkout_cart():\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    _init_git(repo)
    proj = f"qa_{uuid.uuid4().hex[:6]}"
    ingest_repository(proj, str(repo), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    # 1. Failing live QA run (offline fake executor)
    fail_junit = (
        '<testsuite tests="1" failures="1">'
        '<testcase classname="checkout" name="SF-04: Coupon /api/cart/checkout">'
        '<failure message="HTTP 500 on /api/cart/checkout">Internal Server Error</failure>'
        '</testcase></testsuite>'
    )

    def fail_exec(cmd, env, artifacts_dir):
        return RunExecutionOutput(
            exit_code=1,
            junit_xml=fail_junit,
            console_logs=["Uncaught TypeError: Cannot read properties of undefined"],
            network_errors=[{"url": "http://localhost:8000/api/cart/checkout", "status": 500}],
            dom_snapshot="<html><body>500 Error</body></html>",
        )

    failed_run = run_live_qa_suite(
        proj, "http://localhost:8000", playbook_id="storefront_e2e", executor=fail_exec, settings=kb_env
    )
    assert failed_run["status"] == "failed" and failed_run["totals"]["failed"] == 1
    art_dir = Path(failed_run["artifacts_dir"])
    for fname in ("junit.xml", "console_logs.json", "network_errors.json", "dom_snapshot.html", "run_summary.json"):
        assert (art_dir / fname).is_file()

    # Triage correlates failing /api/cart/checkout back to cart_api.py handler (strictly read-only)
    triage = triage_failed_run(proj, failed_run, settings=kb_env)
    assert "/api/cart/checkout" in triage["failing_paths"]
    assert any("cart_api.py" in str(h.get("evidence_span", "")) for h in triage["suspected_handlers"])
    assert not (kb_env.wiki_dir / proj / "lessons" / "checkout.md").exists()  # failure alone never writes lessons/

    # 2. Flaky or unconfirmed runs cannot admit a lesson
    flaky_res = admit_verified_fix(
        proj, module_slug="checkout", symptom="Checkout 500",
        root_cause="Null coupon object dereferenced in checkout_cart", fix="Guard null coupon",
        evidence_span="cart_api.py:4@abc1234", failed_run=failed_run, passed_run=failed_run,
        test_ref="SF-04", flaky=True, settings=kb_env,
    )
    assert flaky_res["status"] == "skipped_flaky"
    unconfirmed = admit_verified_fix(
        proj, module_slug="checkout", symptom="Checkout 500",
        root_cause="Null coupon object dereferenced in checkout_cart", fix="Guard null coupon",
        evidence_span="cart_api.py:4@abc1234", failed_run=failed_run, passed_run=failed_run,
        test_ref="SF-04", settings=kb_env,
    )
    assert unconfirmed["status"] == "rejected_unconfirmed"

    # 3. After fix, passing re-run admits the lesson through lesson_gate.py
    pass_junit = '<testsuite tests="1" failures="0"><testcase classname="checkout" name="SF-04: Coupon /api/cart/checkout"/></testsuite>'
    passed_run = run_live_qa_suite(
        proj, "http://localhost:8000", playbook_id="storefront_e2e",
        executor=lambda cmd, env, d: RunExecutionOutput(exit_code=0, junit_xml=pass_junit),
        settings=kb_env,
    )
    assert passed_run["status"] == "passed"
    admitted = admit_verified_fix(
        proj, module_slug="checkout", symptom="Checkout 500 on empty coupon",
        root_cause="Null coupon object dereferenced inside checkout_cart handler",
        fix="Validate coupon is non-null before computing discount",
        evidence_span="cart_api.py:4@abc1234", failed_run=failed_run, passed_run=passed_run,
        test_ref="playbook_storefront_e2e::SF-04", settings=kb_env,
    )
    # Phase 5A item 5 (deliberate change): the first verified fail-then-pass run is only a hidden candidate
    assert admitted["status"] == "candidate" and admitted["confirmation_count"] == 1
    assert not (kb_env.wiki_dir / proj / "lessons" / "checkout.md").exists()

    # a second independent passing run (new run id, and a different commit) promotes it into lessons/
    passed_run_2 = run_live_qa_suite(
        proj, "http://localhost:8000", playbook_id="storefront_e2e",
        executor=lambda cmd, env, d: RunExecutionOutput(exit_code=0, junit_xml=pass_junit),
        settings=kb_env,
    )
    admitted = admit_verified_fix(
        proj, module_slug="checkout", symptom="Checkout 500 on empty coupon",
        root_cause="Null coupon object dereferenced inside checkout_cart handler",
        fix="Validate coupon is non-null before computing discount",
        evidence_span="cart_api.py:4@def5678", failed_run=failed_run, passed_run=passed_run_2,
        test_ref="playbook_storefront_e2e::SF-04", settings=kb_env,
    )
    assert admitted["status"] == "admitted" and admitted["confirmation_count"] == 2
    assert (kb_env.wiki_dir / proj / "lessons" / "checkout.md").is_file()
