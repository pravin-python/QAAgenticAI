from __future__ import annotations

"""Phase 5C signal 1: UI selectors, form actions and input constraints, per framework, plus the JS/TS AST pass. Everything is fixture-tested."""

import json
import uuid
from pathlib import Path
from typing import Dict

import pytest

from src.ingestion import js_ts_treesitter
from src.ingestion import php_analyzer as pa
from src.ingestion.code_analyzer import analyze_repository
from src.ingestion.ui_selector_extractor import (
    boundary_values, normalise_template, parse_attrs, sample_valid_value,
)
from tests.magento_fixture import build_fixture

needs_php = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")


def _plain(obj):
    """graph() fences text in <source_data> delimiters (sandbox); strip them so the test reads the values."""
    try:
        from src.retrieval.sandbox import unwrap_source_data
    except Exception:  # pragma: no cover
        return obj
    if isinstance(obj, str):
        return unwrap_source_data(obj)
    if isinstance(obj, dict):
        return {_plain(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def _write(root: Path, files: Dict[str, str]) -> Path:
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return root


def _analyze(root: Path):
    return analyze_repository("p", 1, "src_x", root, "abcdef0123456789")


def _nodes(res, kind):
    return [n for n in res.nodes if n["node_kind"] == kind]


def _form(res):
    forms = _nodes(res, "ui_form")
    assert forms, "no form was extracted"
    return forms[0]


# ---------------------------------------------------------------------------
# low level helpers
# ---------------------------------------------------------------------------
def test_attribute_parser_handles_jsx_braces_quotes_and_spreads():
    attrs, spreads = parse_attrs(' name="email" onChange={(e) => set(e.target.value > 3)} maxLength={20} {...register(\'email\', { required: true })} disabled')
    assert attrs["name"] == "email" and attrs["maxlength"] == "{20}" and "disabled" in attrs
    assert spreads and "register" in spreads[0]


def test_template_code_becomes_tokens_and_keeps_line_numbers():
    text = '<form\n action="<?= $block->getUrl(\'a/b/c\') ?>"\n>\n<?php if (1): ?>\n<input name="x">\n<?php endif; ?>'
    out = normalise_template(text, ".phtml")
    assert "{{url:a/b/c}}" in out
    assert out.count("\n") == text.count("\n")


def test_boundary_values_come_only_from_declared_constraints():
    field = {"constraints": {"type": "text", "required": True, "maxlength": 10, "min": 1, "pattern": "[A-Z]+"}}
    inputs = [(c["input"], c["expect"]) for c in boundary_values(field)]
    assert ("(empty)", "rejected: field is required") in inputs
    assert ("11 characters", "rejected (beyond maxlength)") in inputs
    assert ("0", "rejected (below min)") in inputs
    assert sample_valid_value({"constraints": {"type": "email"}}) == "qa.user@example.com"
    assert boundary_values({"constraints": {"type": "text"}}) == []


# ---------------------------------------------------------------------------
# Magento
# ---------------------------------------------------------------------------
@needs_php
def test_magento_form_selectors_constraints_and_submit_endpoint(tmp_path):
    build_fixture(tmp_path / "shop", with_qa=True)
    res = _analyze(tmp_path / "shop")
    form = _form(res)
    p = form["properties"]
    assert p["action_path"] == "acme/index/index" and p["method"] == "POST" and p["csrf_token"] is True
    assert p["form_locators"]["testid"] == "acme-subscribe" and p["form_locators"]["id"] == "acme-subscribe-form"
    assert p["submit_locator"] == '[data-testid="acme-subscribe-submit"]'
    fields = {f["name"]: f for f in p["fields"]}
    # the email input has a testid AND an aria-label: the user-facing role+name locator wins, the testid stays available
    assert fields["email"]["playwright"] == "page.getByRole('textbox', { name: 'Email address' })"
    assert fields["email"]["locator"] == '[aria-label="Email address"]'
    assert fields["email"]["constraints"]["maxlength"] == 64 and fields["email"]["constraints"]["validators"]["validate-email"] is True
    assert fields["qty"]["constraints"]["min"] == 1 and fields["qty"]["constraints"]["max"] == 99 and fields["qty"]["required"] is True
    assert fields["plan"]["constraints"]["options"] == ["basic", "pro"]
    assert "form_key" not in fields  # the hidden CSRF input is not a user field
    # graph shape: template -> form -> fields (+ constraints on the edge) and form -> endpoint -> controller
    edges = [e for e in res.edges if e["src_node_id"] == form["node_id"]]
    has_field = [e for e in edges if e["edge_kind"] == "has_field"]
    assert {e["properties"]["field"] for e in has_field} == {"email", "qty", "plan"}
    email_edge = next(e for e in has_field if e["properties"]["field"] == "email")
    assert email_edge["properties"]["constraints"]["maxlength"] == 64 and email_edge["properties"]["locator"].startswith("[aria-label=")
    submits = {(e["dst_node_id"], e["provenance_tag"]) for e in edges if e["edge_kind"] == "submits_to"}
    assert ("ui:endpoint:POST /acme/index/index", "EXTRACTED") in submits
    assert ("php:Acme\\Catalog\\Controller\\Index\\Index", "INFERRED") in submits  # the URL matches a route extracted from routes.xml
    assert any(e["edge_kind"] == "renders_form" and e["src_node_id"] == "mg:tpl:Acme_Catalog::form/subscribe.phtml" for e in res.edges)


@needs_php
def test_graph_on_form_component_returns_inputs_rules_and_endpoint_together(kb_env, tmp_path):
    """Acceptance: graph() on a form returns its input fields, validation rules and submit endpoint in one answer."""
    from src.ingestion.pipeline import ingest_repository
    from src.retrieval.tools import graph

    source = build_fixture(tmp_path / "shop", with_qa=True)
    project = f"ui_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    forms = _plain(graph(project, "wiring", "acme-subscribe"))
    form_nodes = [n for n in forms["matched_nodes"] if n["node_kind"] == "ui_form"]
    assert form_nodes, forms
    by_kind: Dict[str, list] = {}
    for e in forms["edges"]:
        by_kind.setdefault(e["edge_kind"], []).append(e)
    fields = {e["properties"]["field"]: e["properties"] for e in by_kind["has_field"]}
    assert fields["email"]["constraints"]["maxlength"] == 64 and fields["qty"]["constraints"]["max"] == 99
    assert any(e["properties"].get("url") == "acme/index/index" and e["properties"]["method"] == "POST" for e in by_kind["submits_to"])
    assert any(e["dst_name"].endswith("Controller\\Index\\Index") for e in by_kind["submits_to"])


# ---------------------------------------------------------------------------
# Shopify, WordPress, Blade, Django
# ---------------------------------------------------------------------------
def test_shopify_liquid_form_resolves_known_form_types_and_static_action(tmp_path):
    root = _write(tmp_path / "theme", {
        "config/settings_schema.json": "[]",
        "layout/theme.liquid": "<html>{{ content_for_layout }}</html>",
        "sections/login.liquid": (
            "{% form 'customer_login', id: 'login' %}\n"
            '  <input type="email" name="customer[email]" id="CustomerEmail" required aria-label="Email" data-testid="login-email">\n'
            '  <input type="password" name="customer[password]" minlength="5" required>\n'
            '  <button type="submit" data-testid="login-submit">Sign in</button>\n'
            "{% endform %}\n"
            '<form action="/cart/add" method="post"><input name="id" value="1"><input name="quantity" type="number" min="1" max="10"></form>\n'
        ),
    })
    res = _analyze(root)
    forms = sorted(_nodes(res, "ui_form"), key=lambda n: n["line_start"])
    login, cart = forms[0]["properties"], forms[1]["properties"]
    assert login["liquid_form"] == "customer_login" and login["action_path"] == "/account/login" and login["method"] == "POST"
    assert login["submit_locator"] == '[data-testid="login-submit"]'
    pw = next(f for f in login["fields"] if f["name"] == "customer[password]")
    assert pw["constraints"]["minlength"] == 5 and pw["required"] is True
    assert cart["action_path"] == "/cart/add" and any(f["name"] == "quantity" and f["constraints"]["max"] == 10 for f in cart["fields"])
    edge = next(e for e in res.edges if e["edge_kind"] == "submits_to" and e["src_node_id"] == forms[0]["node_id"])
    assert edge["provenance_tag"] == "INFERRED"  # Shopify's form-tag convention, not an action attribute
    assert next(e for e in res.edges if e["edge_kind"] == "submits_to" and e["src_node_id"] == forms[1]["node_id"])["provenance_tag"] == "EXTRACTED"


@needs_php
def test_wordpress_theme_form_admin_post_and_nonce(tmp_path):
    root = _write(tmp_path / "wp", {
        "wp-config.php": "<?php\n",
        "wp-content/themes/shop/contact.php": (
            '<form method="post" action="<?php echo esc_url(admin_url(\'admin-post.php\')); ?>" id="contact-form">\n'
            '  <?php wp_nonce_field(\'contact_form\'); ?>\n'
            '  <input type="hidden" name="action" value="shop_contact">\n'
            '  <input type="text" name="your-name" maxlength="40" required>\n'
            '  <button type="submit" aria-label="Send message">Send</button>\n</form>\n'
        ),
    })
    form = _form(_analyze(root))["properties"]
    assert form["action_path"] == "/wp-admin/admin-post.php" and form["csrf_token"] is True
    assert [f["name"] for f in form["fields"]] == ["your-name"] and form["fields"][0]["constraints"]["maxlength"] == 40


@needs_php
def test_laravel_blade_form_resolves_named_route_and_method_override(tmp_path):
    root = _write(tmp_path / "lv", {
        "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
        "composer.lock": json.dumps({"packages": [{"name": "laravel/framework", "version": "v11.2.0"}]}),
        "routes/web.php": "<?php\nuse App\\Http\\Controllers\\OrderController;\nRoute::put('/orders/{id}', [OrderController::class, 'update'])->name('orders.update');\n",
        "app/Http/Controllers/OrderController.php": "<?php\nnamespace App\\Http\\Controllers;\n\nclass OrderController\n{\n    public function update($id) {}\n}\n",
        "resources/views/orders/edit.blade.php": (
            "<form action=\"{{ route('orders.update', $order) }}\" method=\"POST\" data-testid=\"order-edit\">\n  @csrf\n  @method('PUT')\n"
            '  <input name="note" maxlength="120" value="{{ old(\'note\') }}">\n  <x-input name="qty" required />\n  <button type="submit">Save</button>\n</form>\n'
        ),
    })
    res = _analyze(root)
    form = _form(res)["properties"]
    assert form["action_route_name"] == "orders.update" and form["method"] == "PUT" and form["csrf_token"] is True
    assert {f["name"] for f in form["fields"]} == {"note", "qty"}
    handler = [e for e in res.edges if e["edge_kind"] == "submits_to" and e["props" if False else "properties"].get("resolved")]
    assert handler, "the named route should resolve to the extracted Laravel route"


def test_django_template_form_with_csrf_token_and_url_name(tmp_path):
    root = _write(tmp_path / "dj", {
        "requirements.txt": "Django==5.0.2\n", "manage.py": "import os\n",
        "shop/settings.py": "INSTALLED_APPS = ['orders']\nROOT_URLCONF = 'shop.urls'\n",
        "shop/urls.py": "from django.urls import path\nfrom orders import views\nurlpatterns = [path('orders/new/', views.create, name='order-create')]\n",
        "orders/__init__.py": "", "orders/views.py": "def create(request):\n    return None\n",
        "orders/templates/orders/form.html": (
            '<form method="post" action="{% url \'order-create\' %}" id="order-form">{% csrf_token %}\n'
            '<input type="text" name="title" maxlength="80" required><textarea name="notes" id="notes"></textarea><button type="submit">Go</button></form>\n'
        ),
    })
    res = _analyze(root)
    form = _form(res)["properties"]
    assert form["action_route_name"] == "order-create" and form["csrf_token"] is True
    assert next(f for f in form["fields"] if f["name"] == "title")["constraints"]["maxlength"] == 80
    assert any(e["edge_kind"] == "submits_to" and e["properties"].get("resolved") for e in res.edges)


# ---------------------------------------------------------------------------
# React and Vue
# ---------------------------------------------------------------------------
REACT = {
    "package.json": json.dumps({"dependencies": {"react": "18.2.0", "react-dom": "18.2.0"}}),
    "src/Login.tsx": (
        "import React from 'react';\nexport function Login() {\n  const { register } = useForm();\n"
        "  const submit = async (d) => { await fetch('/api/login', { method: 'POST', body: JSON.stringify(d) }); };\n"
        "  return (\n    <form onSubmit={handleSubmit(submit)} data-testid=\"login-form\">\n"
        "      <input data-testid=\"login-email\" type=\"email\" {...register('email', { required: 'Email is required', maxLength: 50 })} aria-label=\"Email\" />\n"
        "      <input id=\"pw\" name=\"password\" type=\"password\" minLength={8} required onChange={(e) => setPw(e.target.value > 3)} />\n"
        "      <TextField name=\"nickname\" inputProps={{ maxLength: 12 }} />\n"
        "      <button type=\"submit\" role=\"button\" aria-label=\"Log in\">Log in</button>\n    </form>\n  );\n}\n"
    ),
}


def test_react_form_register_rules_jsx_constraints_and_api_call(tmp_path):
    res = _analyze(_write(tmp_path / "react", REACT))
    form = _form(res)["properties"]
    fields = {f["name"]: f for f in form["fields"]}
    assert fields["email"]["constraints"]["required"] is True and fields["email"]["constraints"]["maxlength"] == 50
    assert fields["email"]["playwright"] == "page.getByRole('textbox', { name: 'Email' })"  # aria-label beats the test id
    assert fields["password"]["constraints"]["minlength"] == 8 and fields["password"]["locator"] == 'input[name="password"]'  # name attribute now ranks above a CSS id
    assert fields["nickname"]["constraints"]["maxlength"] == 12
    assert form["action_path"] == "/api/login" and form["method"] == "POST" and "only write call" in form["submit_basis"]
    edge = next(e for e in res.edges if e["edge_kind"] == "submits_to" and "api/login" in e["dst_node_id"])
    assert edge["provenance_tag"] == "INFERRED"


def test_vue_sfc_model_binding_and_vee_validate_pipes(tmp_path):
    root = _write(tmp_path / "vue", {
        "package.json": json.dumps({"dependencies": {"vue": "3.4.0"}}),
        "src/Signup.vue": (
            "<template>\n  <form @submit.prevent=\"save\" data-test=\"signup\">\n"
            "    <input v-model=\"form.email\" name=\"email\" type=\"email\" v-validate=\"'required|email|max:60'\" data-test=\"signup-email\">\n"
            "    <input v-model=\"form.age\" name=\"age\" type=\"number\" :min=\"18\" :max=\"99\">\n"
            "    <button type=\"submit\">Go</button>\n  </form>\n</template>\n"
            "<script>export default { methods: { save() { return axios.post('/api/signup', this.form); } } }</script>\n"
        ),
    })
    res = _analyze(root)
    form = _form(res)["properties"]
    fields = {f["name"]: f for f in form["fields"]}
    assert fields["email"]["constraints"]["validators"]["max"] == "60" and fields["email"]["constraints"]["required"] is True
    assert fields["email"]["constraints"]["maxlength"] == 60
    assert any(c["expect"] == "rejected (beyond maxlength)" for c in boundary_values({"constraints": fields["email"]["constraints"]}))
    assert fields["age"]["constraints"]["min"] == 18 and fields["age"]["constraints"]["max"] == 99
    assert form["form_locators"]["testid"] == "signup" and form["fields"][0]["locator"] == '[data-test="signup-email"]'
    assert form["action_path"] == "/api/signup"


def test_dynamic_values_are_never_used_as_locators(tmp_path):
    root = _write(tmp_path / "react2", {
        "package.json": json.dumps({"dependencies": {"react": "18.2.0"}}),
        "src/List.tsx": "export const L = () => <form><input id={`row-${i}`} name={fieldName} data-testid={tid} required /></form>;\n",
    })
    form = _form(_analyze(root))["properties"]
    assert form["fields"][0]["locator"] is None and form["selectors"] == []


# ---------------------------------------------------------------------------
# JS / TS AST pass (tree-sitter when installed, text scanner otherwise)
# ---------------------------------------------------------------------------
NEST = (
    "@Controller({ path: 'orders', version: '1' })\nexport class OrdersController {\n"
    "  @Get(\n    ':id',\n  )\n  find() {}\n\n  @Post()\n  @HttpCode(201)\n  create() {}\n}\n"
)


def test_ast_pass_reads_multiline_decorators_barrels_and_wrapper_clients():
    res = js_ts_treesitter.analyze(NEST, "src/orders.controller.ts")
    assert {(r["method"], r["path"]) for r in res["routes"]} == {("GET", "/orders/:id"), ("POST", "/orders")}
    barrel = js_ts_treesitter.analyze("export * from './a';\nexport { x as y, z } from './b';\nexport * as ns from './c';\n", "src/index.ts")
    assert {(r["source"], tuple(r["names"])) for r in barrel["reexports"]} == {("./a", ("*",)), ("./b", ("x as y", "z")), ("./c", ("* as ns",))}
    client = js_ts_treesitter.analyze(
        "const api = axios.create({ baseURL: '/api/v2' });\nexport const getOrder = (id) => api.get(`/orders/${id}`);\nexport const save = (o) => api.post('/orders', o);\n", "src/api.ts")
    assert {(c["method"], c["path"]) for c in client["calls"]} == {("GET", "/api/v2/orders/${id}"), ("POST", "/api/v2/orders")}


def test_ast_pass_feeds_the_framework_extractor(tmp_path):
    root = _write(tmp_path / "nest", {
        "package.json": json.dumps({"dependencies": {"@nestjs/core": "10.0.0", "react": "18.0.0"}}),
        "src/orders.controller.ts": NEST,
        "src/index.ts": "export * from './orders.controller';\n",
        "src/api.ts": "const api = axios.create({ baseURL: '/orders-api' });\nexport const list = () => api.get('/orders');\n",
    })
    res = _analyze(root)
    assert any(n["node_id"] == "nest:route:GET /orders/:id" for n in res.nodes)
    assert any(e["edge_kind"] == "re_exports" and e["dst_node_id"] == "file:src/orders.controller.ts" for e in res.edges)
    assert any(e["edge_kind"] == "calls_api" and e["properties"].get("api_path") == "/orders-api/orders" for e in res.edges)


@pytest.mark.skipif(not js_ts_treesitter.available(), reason="tree-sitter-javascript / tree-sitter-typescript are not installed")
def test_tree_sitter_branch_matches_the_text_scanner():
    ts = js_ts_treesitter.analyze(NEST, "src/orders.controller.ts")
    assert ts["engine"] == "tree-sitter"
    assert {(r["method"], r["path"]) for r in ts["routes"]} == {("GET", "/orders/:id"), ("POST", "/orders")}
