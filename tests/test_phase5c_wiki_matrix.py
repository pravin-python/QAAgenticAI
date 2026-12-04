from __future__ import annotations

"""Phase 5C wiki upgrades: module frontmatter, the QA scenario matrix, the test-environment page (secrets stay out), test_generator consumption."""

import re
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest

from src.ingestion import php_analyzer as pa
from src.ingestion.code_analyzer import analyze_repository
from src.ingestion.test_environment import classify_env, extract_test_environment, render_test_environment
from src.qa_gen.test_generator import match_forms, module_profiles, render_plan, render_playwright
from tests.magento_fixture import build_fixture

needs_php = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")

FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"  # assembled so this file itself holds no key-shaped literal
FAKE_LIVE = "sk_live_" + "x" * 24
ENV_EXAMPLE = (
    "APP_ENV=testing\nPAYMENT_SANDBOX=true\nSTRIPE_MODE=test\nDEFAULT_CURRENCY=EUR\nDB_HOST=db\nDB_PORT=5432\nDB_PASSWORD=hunter2-real-password\n"
    f"AWS_ACCESS_KEY_ID={FAKE_AWS}\nSTRIPE_SECRET={FAKE_LIVE}\nSTRIPE_PUBLISHABLE=pk_test_" + "a" * 20 + "\nSESSION_LABEL=" + "Ab1" * 10 + "\n"
    "API_BASE_URL=http://svc_user:svc_pass@api.local:8080/v1\nMAIL_FROM=qa@example.com\n"
)
COMPOSE = (
    "services:\n  web:\n    image: php:8.2-apache\n    ports: ['8080:80']\n    depends_on: [db]\n    environment:\n      APP_ENV: testing\n"
    "      DB_PASSWORD: compose-secret-value\n  db:\n    image: postgres:16\n    healthcheck: {test: ['CMD', 'pg_isready']}\n"
)
SEEDER = (
    "<?php\nclass ProductSeeder\n{\n    public function run()\n    {\n        Product::create(['sku' => 'TSHIRT-RED-M', 'name' => 'x']);\n"
    "        Coupon::create(['code' => 'SAVE10', 'type' => 'percent']);\n        User::create(['email' => 'buyer@example.com', 'password' => 'plain-text-pw']);\n    }\n}\n"
)


def _write_env(root: Path) -> None:
    for rel, text in {".env.example": ENV_EXAMPLE, "docker-compose.yml": COMPOSE, "database/seeders/ProductSeeder.php": SEEDER}.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")


def test_env_values_are_redacted_by_name_pattern_and_shape():
    assert classify_env("DB_PASSWORD", "hunter2")["value"] == "[redacted]"
    assert classify_env("X_TOKEN", "")["value"] == "(empty or placeholder)"
    assert classify_env("AWS_ID", FAKE_AWS)["category"] == "secret"
    assert classify_env("STRIPE_KEY", FAKE_LIVE)["category"] == "warning" and FAKE_LIVE not in classify_env("STRIPE_KEY", FAKE_LIVE)["value"]
    assert classify_env("STRIPE_PUBLISHABLE", "pk_test_" + "a" * 20)["category"] == "sandbox_flag"
    assert "svc_pass" not in classify_env("API_URL", "http://svc_user:svc_pass@h/x")["value"]
    assert classify_env("PAYMENT_SANDBOX", "true") == {"name": "PAYMENT_SANDBOX", "category": "sandbox_flag", "value": "true"}
    assert classify_env("SESSION_LABEL", "Ab1" * 10)["category"] == "secret"  # random-looking value under an innocent name


def test_test_environment_page_lists_safe_profile_and_never_a_secret(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _write_env(root)
    facts = extract_test_environment(root, "abcdef0123456789")
    page = render_test_environment("p", 1, "abcdef0123456789", facts)
    assert "`PAYMENT_SANDBOX` | sandbox_flag | true" in page and "`DEFAULT_CURRENCY` | locale | EUR" in page and "`DB_HOST`" in page
    assert "image" in page.lower() and "php:8.2-apache" in page and "`TSHIRT-RED-M`" in page and "`SAVE10`" in page and "`buyer@example.com`" in page
    assert "Sandbox / test-mode flags" in page and "WARNING" in page  # the live key is flagged, not printed
    for secret in ("hunter2", FAKE_AWS, FAKE_LIVE, "svc_pass", "compose-secret-value", "plain-text-pw", "Ab1" * 10):
        assert secret not in page and secret not in str(facts), secret
    assert "pk_test_" + "a" * 20 not in page


def test_example_env_file_stays_quarantined_from_indexing(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _write_env(root)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    res = analyze_repository("p", 1, "src_x", root, "abcdef0123456789")
    assert not any((n.get("source_path") or "").endswith(".env.example") for n in res.nodes)
    assert not any(".env.example" in (u.get("symbol_or_path") or "") for u in res.units)
    assert not any(FAKE_AWS in u["content"] or "hunter2" in u["content"] for u in res.units)
    assert any(f["fact_type"] == "test_environment" for f in res.facts)


@needs_php
def test_module_article_has_frontmatter_and_qa_matrix(kb_env, tmp_path):
    from src.ingestion.pipeline import ingest_repository

    source = build_fixture(tmp_path / "shop", with_qa=True)
    _write_env(source)
    # a history with a repeated payment-path fix gives the module a risk score
    for cmd in (["init"], ["config", "user.email", "t@t"], ["config", "user.name", "T"], ["config", "commit.gpgsign", "false"], ["add", "."], ["commit", "-m", "feat: shop"]):
        subprocess.run(["git", *cmd], cwd=str(source), check=True, capture_output=True)
    target = source / "app/code/Acme/Catalog/Model/ProductRepository.php"
    for i in range(3):
        target.write_text(target.read_text(encoding="utf-8") + f"\n// fix {i}\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-am", f"fix: repository save case {i}"], cwd=str(source), check=True, capture_output=True)
    project = f"qa_{uuid.uuid4().hex[:8]}"
    stats = ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    wiki = kb_env.wiki_dir / project
    article = (wiki / "modules" / "Acme_Catalog.md").read_text(encoding="utf-8")
    front = article.split("---")[1]
    assert re.search(r"^risk_score: (\d+)", front, re.M) and int(re.search(r"^risk_score: (\d+)", front, re.M).group(1)) >= 50
    assert "has_ui_selectors: true" in front and "acl:Acme_Catalog::product" in front
    assert "## QA Test Scenarios & Edge Cases [EXTRACTED]" in article
    section = article.split("## QA Test Scenarios & Edge Cases [EXTRACTED]")[1]
    for needle in ("form-valid", "form-boundary", "db-state", "authorization", "page.getByRole('textbox', { name: 'Email address' })", "email = 65 characters", "rejected (beyond maxlength)",
                   "Duplicate `acme_item` value for unique key sku", "app/code/Acme/Catalog/view/frontend/templates/form/subscribe.phtml:"):
        assert needle in section, needle
    assert re.search(r"\| QA-Acme_Catalog-\d\d \|", section)
    # profile helper reads what the compiler wrote
    profile = module_profiles(wiki)["Acme_Catalog"]
    assert profile["risk_score"] >= 50 and "acl:Acme_Catalog::product" in profile["required_roles"]
    # other pages
    env_page = (wiki / "architecture" / "test_environment.md").read_text(encoding="utf-8")
    assert "PAYMENT_SANDBOX" in env_page and "hunter2" not in env_page and FAKE_AWS not in env_page
    assert "db_state_machines.md" in {p.name for p in (wiki / "architecture").iterdir()}
    assert "risk_hotspots.md" in {p.name for p in (wiki / "architecture").iterdir()}
    # hidden candidates: no wiki lessons were written, the seed is a candidate fact only
    assert not [p for p in (wiki / "lessons").glob("*.md") if p.name != "_README.md"]
    with psycopg.connect(kb_env.database_url) as conn:
        seeds = conn.execute("SELECT scope, object_value->>'status' FROM facts WHERE project_id = %s AND fact_type = 'lesson_candidate'", (project,)).fetchall()
        units = conn.execute("SELECT count(*) FROM knowledge_units WHERE project_id = %s AND content LIKE %s", (project, "%hunter2%")).fetchone()[0]
    assert seeds and {s[0] for s in seeds} == {"candidate"} and {s[1] for s in seeds} == {"candidate"}
    assert units == 0 and stats["snapshot_id"]


@needs_php
def test_playwright_spec_and_plan_use_extracted_selectors(tmp_path):
    build_fixture(tmp_path / "shop", with_qa=True)
    res = analyze_repository("p", 1, "src_x", tmp_path / "shop", "abcdef0123456789")
    form_node = next(n for n in res.nodes if n["node_kind"] == "ui_form")
    p = form_node["properties"]
    forms = [{"name": form_node["name"], "path": form_node["source_path"], "line": form_node["line_start"], "module": form_node["community_id"], "fields": p["fields"],
              "action": p["action_path"], "method": p["method"], "submit": p["submit_playwright"], "submit_css": p["submit_locator"],
              "form_locator": p["form_locators"]["best_playwright"]}]
    req = {"req_uid": "REQ-7", "source_id": "src_brd", "pdf_page_start": 3, "title": "Newsletter subscribe", "statement": "The user shall subscribe with an email within 64 characters."}
    assert match_forms(req["statement"], "subscribe email form", forms) == forms
    spec = render_playwright(req, [], [], forms)
    assert "page.getByRole('textbox', { name: 'Email address' }).fill('qa.user@example.com')" in spec
    assert "page.locator('input[name=\"qty\"]').fill('1')" in spec and "page.locator('select[name=\"plan\"]').selectOption('basic')" in spec
    assert "page.getByTestId('acme-subscribe-submit').click()" in spec and "POST acme/index/index" in spec
    assert "test.skip(!process.env.QA_FORM_PAGE_1" in spec  # the page that renders the form is not known to the extractor: stated, not guessed
    assert "email: 65 characters -> rejected (beyond maxlength)" in spec
    assert "#acme_email" not in spec and "xpath" not in spec.lower()
    plan = render_plan("p", req, [], [], ["a.spec.ts"], forms)
    assert "## UI selectors extracted from the repository" in plan and "page.getByRole('textbox', { name: 'Email address' })" in plan
    assert render_playwright(req, [], [], None) == render_playwright(req, [], [])  # no forms: unchanged behaviour


def test_test_generator_consumes_module_qa_matrix_roles_and_plugin_checklists(tmp_path):
    from src.qa_gen.test_generator import load_module_qa_matrix, match_plugin_checklists, match_qa_matrix, render_pytest

    wiki = tmp_path / "wiki"
    (wiki / "modules").mkdir(parents=True)
    (wiki / "modules" / "Acme_Catalog.md").write_text(
        "---\nrisk_score: 80\nrequired_roles: [\"acl:Acme_Catalog::product\"]\n---\n\n"
        "## QA Test Scenarios & Edge Cases [EXTRACTED]\n\n"
        "| Id | Kind | Scenario | Preconditions | Valid inputs | Invalid / boundary inputs | Expected result | Expected DB state | UI selectors | Evidence |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| QA-Acme_Catalog-01 | form-valid | Submit `acme-subscribe` with valid email | page reachable | email=`qa.user@example.com` | - | accepted | `acme_item` | `[data-testid=\"acme-subscribe-email\"]` | `subscribe.phtml:2@abcdef0123` |\n",
        encoding="utf-8",
    )
    matrix = load_module_qa_matrix(wiki)
    assert "Acme_Catalog" in matrix and matrix["Acme_Catalog"][0]["id"] == "QA-Acme_Catalog-01"
    matched_m = match_qa_matrix("The user shall subscribe with an email.", "Newsletter subscribe", matrix)
    assert matched_m and matched_m[0]["id"] == "QA-Acme_Catalog-01"
    plugins = [{"plugin": "amasty/module-one-step-checkout", "tier": "paid_plugin", "case": "Toggle `amasty_checkout/general/enabled` for checkout subscribe", "evidence": "vendor/amasty/etc/adminhtml/system.xml:5@abcdef0123"}]
    matched_p = match_plugin_checklists("Toggle checkout general enabled", "Checkout subscribe", plugins)
    assert matched_p and matched_p[0]["plugin"] == "amasty/module-one-step-checkout"
    req = {"req_uid": "REQ-8", "source_id": "src_brd", "pdf_page_start": 2, "title": "Newsletter subscribe", "statement": "The user shall subscribe with an email."}
    plan = render_plan("p", req, [], [], ["a.spec.ts"], None, matched_m, matched_p)
    assert "## QA Matrix Scenarios (from modules/*.md)" in plan and "QA-Acme_Catalog-01" in plan
    assert "## Plugin QA Checks (from customizations/)" in plan and "amasty_checkout/general/enabled" in plan
    py = render_pytest(req, [], [{"method": "GET", "path": "/V1/acme/products/:id", "handler": "h", "span": "webapi.xml:3@abcdef0123", "required_roles": ["acl:Acme_Catalog::product"]}])
    assert "_authz()" in py and "401/403" in py and "acl:Acme_Catalog::product" in py
