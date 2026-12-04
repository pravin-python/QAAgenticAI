from __future__ import annotations

"""Phase 5C signals 2-6: schema, validation rules, state machines, ACL guards, bug-fix hotspots and API contracts (fixture-tested)."""

import json
import subprocess
from pathlib import Path
from typing import Dict

import pytest

from src.ingestion import api_contract_extractor as api
from src.ingestion import php_analyzer as pa
from src.ingestion.code_analyzer import analyze_repository
from src.ingestion.git_ingestor import hotspot_facts, mine_bugfix_hotspots
from src.ingestion.schema_extractor import illegal_transitions, render_db_state_machines, rule_boundaries
from tests.magento_fixture import build_fixture

needs_php = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")


def _write(root: Path, files: Dict[str, str]) -> Path:
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return root


def _analyze(root: Path):
    return analyze_repository("p", 1, "src_x", root, "abcdef0123456789")


def _fact(res, ftype, subject=None):
    rows = [f for f in res.facts if f["fact_type"] == ftype and (subject is None or f["subject_key"] == subject)]
    assert rows, f"no {ftype} fact {subject}: {[f['subject_key'] for f in res.facts if f['fact_type'] == ftype]}"
    return rows[0]["object_value"]


def _node(res, node_id):
    return next(n for n in res.nodes if n["node_id"] == node_id)


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------
def test_sql_constraints_and_enum_check_become_a_table_and_state_machine(tmp_path):
    root = _write(tmp_path / "sql", {
        "db/schema.sql": (
            "CREATE TABLE orders (\n  id INT PRIMARY KEY,\n  email VARCHAR(120) NOT NULL UNIQUE,\n  qty INT NOT NULL CHECK (qty > 0),\n"
            "  status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','paid','cancelled')),\n"
            "  user_id INT REFERENCES users(id),\n  CONSTRAINT uq_o UNIQUE (email, qty)\n);\n"
        ),
    })
    res = _analyze(root)
    t = _fact(res, "db_table", "orders")
    assert {"id", "email", "qty", "status"} <= set(t["not_null"]) and "email" in t["unique"]
    assert any("qty > 0" in c for c in t["checks"]) and t["foreign_keys"][0]["references"] == "users.id"
    sm = _fact(res, "state_machine", "orders.status")
    assert sm["states"] == ["pending", "paid", "cancelled"] and sm["transitions"] == []
    node = _node(res, "db:table:orders")
    assert node["properties"]["not_null_columns"] and node["properties"]["foreign_keys"]
    assert any(e["edge_kind"] == "defined_in" and e["src_node_id"] == "db:table:orders" for e in res.edges)  # stays in its file's module


def test_laravel_migration_and_form_request_rules(tmp_path):
    root = _write(tmp_path / "lv", {
        "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
        "composer.lock": json.dumps({"packages": [{"name": "laravel/framework", "version": "v11.2.0"}]}),
        "database/migrations/2024_01_01_create_orders_table.php": (
            "<?php\nSchema::create('orders', function (Blueprint $table) {\n  $table->id();\n  $table->string('email', 100)->unique();\n"
            "  $table->decimal('total', 8, 2)->default(0);\n  $table->enum('status', ['pending', 'paid', 'cancelled'])->default('pending');\n"
            "  $table->foreignId('user_id')->constrained('users')->cascadeOnDelete();\n  $table->text('note')->nullable();\n  $table->timestamps();\n});\n"
        ),
        "app/Http/Requests/StoreOrderRequest.php": (
            "<?php\nnamespace App\\Http\\Requests;\n\nclass StoreOrderRequest extends FormRequest\n{\n    public function authorize() { return true; }\n"
            "    public function rules()\n    {\n        return [\n            'email' => 'required|email|max:100',\n"
            "            'qty' => ['required', 'integer', 'min:1', Rule::unique('orders')],\n        ];\n    }\n}\n"
        ),
    })
    res = _analyze(root)
    t = _fact(res, "db_table", "orders")
    cols = {c["name"]: c for c in t["columns"]}
    assert cols["email"]["length"] == 100 and cols["email"]["unique"] and cols["note"]["nullable"] is True and cols["total"]["type"] == "decimal(8,2)"
    assert cols["user_id"]["references"] == "users.id" and cols["status"]["enum"] == ["pending", "paid", "cancelled"]
    rules = _fact(res, "validation_rules", "StoreOrderRequest")["rules"]
    assert rules["email"] == ["required", "email", "max:100"] and "min:1" in rules["qty"] and any(r.startswith("unique") for r in rules["qty"])
    assert {"input": "value/length 101", "expect": "rejected (beyond the maximum)"} in rule_boundaries(rules["email"])
    assert {"input": "(empty / missing)", "expect": "rejected: required"} in rule_boundaries(rules["email"])


def test_django_models_serializers_and_fsm_transitions(tmp_path):
    root = _write(tmp_path / "dj", {
        "requirements.txt": "Django==5.0.2\n", "manage.py": "import os\n",
        "shop/settings.py": "INSTALLED_APPS = ['orders']\n",
        "orders/__init__.py": "",
        "orders/models.py": (
            "from django.db import models\nfrom django_fsm import FSMField, transition\n\nclass Order(models.Model):\n"
            "    STATUS_CHOICES = [('pending', 'Pending'), ('paid', 'Paid'), ('cancelled', 'Cancelled')]\n"
            "    email = models.EmailField(unique=True)\n    title = models.CharField(max_length=40, null=True)\n"
            "    status = FSMField(default='pending')\n\n    @transition(field=status, source='pending', target='paid')\n    def pay(self): pass\n\n"
            "    @transition(field=status, source=['pending', 'paid'], target='cancelled')\n    def cancel(self): pass\n\n"
            "    class Meta:\n        unique_together = (('email', 'title'),)\n"
        ),
        "orders/serializers.py": (
            "from rest_framework import serializers\n\nclass OrderSerializer(serializers.ModelSerializer):\n"
            "    title = serializers.CharField(max_length=40, min_length=3)\n    qty = serializers.IntegerField(min_value=1, max_value=10, required=False)\n\n"
            "    def validate_title(self, v):\n        return v\n\n    class Meta:\n        model = Order\n"
        ),
    })
    res = _analyze(root)
    t = _fact(res, "db_table", "orders_order")
    cols = {c["name"]: c for c in t["columns"]}
    assert cols["email"]["unique"] and cols["title"]["nullable"] is True and cols["title"]["length"] == 40
    rules = _fact(res, "validation_rules", "OrderSerializer")["rules"]
    assert "max_length=40" in rules["title"] and "min_length=3" in rules["title"] and "custom validator validate_title" in rules["title"]
    assert "min_value=1" in rules["qty"] and "required=False" in rules["qty"]
    sm = _fact(res, "state_machine", "Order.status")
    assert ["pending", "paid"] in sm["transitions"] and ["paid", "cancelled"] in sm["transitions"]
    assert ["cancelled", "paid"] in sm["illegal"] and ["cancelled", "pending"] in sm["illegal"]  # undeclared pairs of a declared table


def test_transition_table_alembic_prisma_zod_yup_and_xstate(tmp_path):
    root = _write(tmp_path / "mix", {
        "package.json": json.dumps({"dependencies": {"react": "18.0.0", "zod": "3"}}),
        "svc/order_flow.py": "ALLOWED_TRANSITIONS = {'new': ['paid', 'cancelled'], 'paid': ['refunded'], 'cancelled': [], 'refunded': []}\n",
        "alembic/versions/001_orders.py": (
            "from alembic import op\nimport sqlalchemy as sa\n\ndef upgrade():\n    op.create_table('invoices',\n"
            "        sa.Column('id', sa.Integer(), nullable=False),\n        sa.Column('code', sa.String(12), nullable=False),\n"
            "        sa.PrimaryKeyConstraint('id'),\n        sa.UniqueConstraint('code'),\n        sa.CheckConstraint('id > 0'))\n"
        ),
        "prisma/schema.prisma": (
            "enum Status {\n  OPEN\n  CLOSED\n}\nmodel Ticket {\n  id Int @id @default(autoincrement())\n  title String @db.VarChar(80) @unique\n"
            "  status Status @default(OPEN)\n  note String?\n}\n"
        ),
        "src/schemas.ts": (
            "export const orderSchema = z.object({\n  email: z.string().email().max(120),\n  qty: z.number().int().min(1).max(10),\n  note: z.string().optional(),\n});\n"
            "const loginSchema = yup.object({ name: yup.string().required().max(30) });\n"
        ),
        "src/machine.ts": "export const m = createMachine({ id: 'door', initial: 'closed', states: { closed: { on: { OPEN: 'open' } }, open: { on: { CLOSE: 'closed' } } } });\n",
    })
    res = _analyze(root)
    sm = _fact(res, "state_machine", "order_flow.status")
    assert ["paid", "refunded"] in sm["transitions"] and ["cancelled", "refunded"] in sm["illegal"] and ["refunded", "paid"] in sm["illegal"]
    inv = {c["name"]: c for c in _fact(res, "db_table", "invoices")["columns"]}
    assert inv["code"]["length"] == 12 and inv["id"]["primary"] and _fact(res, "db_table", "invoices")["checks"] == ["id > 0"]
    ticket = _fact(res, "db_table", "Ticket")
    assert "title" in ticket["unique"] and "id" in ticket["not_null"]
    assert _fact(res, "state_machine", "Ticket.status")["states"] == ["OPEN", "CLOSED"]
    zod = _fact(res, "validation_rules", "orderSchema")["rules"]
    assert "email" in zod["email"] and any(t.startswith("max(120)") for t in zod["email"]) and any(t.startswith("min(1)") for t in zod["qty"])
    assert "required" in _fact(res, "validation_rules", "loginSchema")["rules"]["name"]
    door = _fact(res, "state_machine", "door.state")
    assert ["closed", "open"] in door["transitions"]


@needs_php
def test_php_state_constants_and_magento_db_schema_constraints(tmp_path):
    build_fixture(tmp_path / "shop", with_qa=True)
    root = _write(tmp_path / "shop", {
        "app/code/Acme/Catalog/Model/Order.php": (
            "<?php\nnamespace Acme\\Catalog\\Model;\n\nclass Order\n{\n    const STATE_NEW = 'new';\n    const STATE_CANCELED = 'canceled';\n"
            "    const ALLOWED_TRANSITIONS = [self::STATE_NEW => [self::STATE_CANCELED], self::STATE_CANCELED => []];\n"
            "    public function cancel() { $this->setState(self::STATE_CANCELED); }\n}\n"
        ),
    })
    res = _analyze(root)
    item = _fact(res, "db_table", "acme_item")
    assert "item_id" in item["not_null"] and "sku" in item["unique"] and item["foreign_keys"][0]["references"].startswith("catalog_product_entity")
    sm = _fact(res, "state_machine", "Order.status")
    assert ["new", "canceled"] in sm["transitions"] and ["canceled", "new"] in sm["illegal"]
    page = render_db_state_machines("p", 1, "abcdef0123456789", [f for f in res.facts])
    assert "## Tables" in page and "`acme_item`" in page and "Illegal transition candidates [INFERRED]" in page


def test_illegal_transitions_are_only_undeclared_pairs():
    m = {"states": ["a", "b", "c"], "transitions": [("a", "b"), ("b", "c")]}
    assert set(illegal_transitions(m)) == {("a", "c"), ("b", "a"), ("c", "a"), ("c", "b")}


# ---------------------------------------------------------------------------
# authorisation guards -> required_roles
# ---------------------------------------------------------------------------
@needs_php
def test_magento_acl_becomes_required_roles_on_controllers_routes_and_webapi(tmp_path):
    build_fixture(tmp_path / "shop", with_qa=True)
    res = _analyze(tmp_path / "shop")
    props = {n["node_id"]: n["properties"] for n in res.nodes}
    assert props["php:Acme\\Catalog\\Controller\\Adminhtml\\Product\\Delete"]["required_roles"] == ["acl:Acme_Catalog::product_delete"]
    assert props["mg:webapi:GET /V1/acme/products/:id"]["required_roles"] == ["acl:Acme_Catalog::product"]
    assert "acl:Acme_Catalog::product" in props["mg:route:adminhtml:acme_catalog"]["required_roles"]
    ep = _fact(res, "endpoint", "GET /V1/acme/products/:id")
    assert ep["required_roles"] == ["acl:Acme_Catalog::product"]


@needs_php
def test_laravel_middleware_gates_and_authorize_calls(tmp_path):
    root = _write(tmp_path / "lv", {
        "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
        "composer.lock": json.dumps({"packages": [{"name": "laravel/framework", "version": "v11.2.0"}]}),
        "routes/web.php": (
            "<?php\nuse App\\Http\\Controllers\\OrderController;\nRoute::middleware(['auth'])->group(function () {\n"
            "    Route::get('/orders', [OrderController::class, 'index']);\n"
            "    Route::delete('/orders/{id}', [OrderController::class, 'destroy'])->middleware('role:admin|manager');\n});\n"
            "Route::get('/health', [OrderController::class, 'health']);\n"
        ),
        "app/Http/Controllers/OrderController.php": (
            "<?php\nnamespace App\\Http\\Controllers;\n\nclass OrderController\n{\n    public function index() {}\n"
            "    public function destroy($id) { $this->authorize('delete', $id); }\n    public function health() {}\n}\n"
        ),
        "app/Providers/AuthServiceProvider.php": "<?php\nnamespace App\\Providers;\n\nclass AuthServiceProvider\n{\n    public function boot() { Gate::define('manage-orders', fn () => true); }\n}\n",
    })
    res = _analyze(root)
    props = {n["name"]: n["properties"] for n in res.nodes}
    assert props["GET /orders"]["required_roles"] == ["auth"]
    assert {"auth", "role:admin", "role:manager", "perm:delete"} <= set(props["DELETE /orders/{id}"]["required_roles"])
    assert "required_roles" not in props["GET /health"] and props["GET /health"].get("public_route_candidate") is True
    assert any(n["node_kind"] == "lv_gate" and n["name"] == "manage-orders" for n in res.nodes)
    assert _fact(res, "endpoint", "DELETE /orders/{id}")["required_roles"]


def test_django_decorators_mixins_and_drf_permission_classes(tmp_path):
    root = _write(tmp_path / "dj", {
        "requirements.txt": "Django==5.0.2\n", "manage.py": "import os\n",
        "shop/settings.py": "INSTALLED_APPS = ['orders']\nROOT_URLCONF = 'shop.urls'\n",
        "shop/urls.py": "from django.urls import path\nfrom orders import views\nurlpatterns = [path('refund/', views.refund), path('list/', views.OrderList.as_view()), path('open/', views.open_view)]\n",
        "orders/__init__.py": "",
        "orders/views.py": (
            "from django.contrib.auth.decorators import permission_required, login_required\nfrom django.views import View\n"
            "from django.contrib.auth.mixins import LoginRequiredMixin\nfrom rest_framework.permissions import IsAdminUser\n\n"
            "@permission_required('orders.refund_order')\ndef refund(request):\n    return None\n\n"
            "class OrderList(LoginRequiredMixin, View):\n    permission_classes = [IsAdminUser]\n    def get(self, request): return None\n\n"
            "def open_view(request):\n    return None\n"
        ),
    })
    res = _analyze(root)
    props = {n["node_id"]: n["properties"] for n in res.nodes}
    assert props["sym:orders/views.py::refund"]["required_roles"] == ["perm:orders.refund_order"]
    assert {"auth", "role:admin"} <= set(props["sym:orders/views.py::OrderList"]["required_roles"])
    assert props["dj:route:/refund/"]["required_roles"] == ["perm:orders.refund_order"]
    assert "required_roles" not in props["dj:route:/open/"]


def test_express_middleware_and_nest_guards(tmp_path):
    root = _write(tmp_path / "js", {
        "package.json": json.dumps({"dependencies": {"express": "4.0.0", "@nestjs/core": "10.0.0"}}),
        "src/routes.js": (
            "const router = require('express').Router();\nrouter.get('/public', listPublic);\n"
            "router.post('/orders', authenticate, requireRole('admin', 'editor'), createOrder);\n"
            "router.delete('/orders/:id', checkPermission('orders.delete'), removeOrder);\n"
        ),
        "src/orders.controller.ts": (
            "@Controller('orders')\n@UseGuards(AuthGuard('jwt'), RolesGuard)\nexport class OrdersController {\n"
            "  @Get()\n  list() {}\n\n  @Roles('admin')\n  @Delete(':id')\n  remove() {}\n\n  @Public()\n  @Get('open')\n  open() {}\n}\n"
        ),
    })
    res = _analyze(root)
    props = {n["node_id"]: n["properties"] for n in res.nodes}
    assert {"auth", "role:admin", "role:editor"} <= set(props["express:route:POST /orders"]["required_roles"])
    assert props["express:route:DELETE /orders/:id"]["required_roles"] == ["perm:orders.delete"]
    assert "required_roles" not in props["express:route:GET /public"]
    assert "auth" in props["nest:route:GET /orders"]["required_roles"] and "guard:RolesGuard" in props["nest:route:GET /orders"]["required_roles"]
    assert "role:admin" in props["nest:route:DELETE /orders/:id"]["required_roles"]
    assert props["nest:route:GET /orders/open"]["required_roles"] == ["public"]


# ---------------------------------------------------------------------------
# git bug-fix hotspots
# ---------------------------------------------------------------------------
def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _history_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "app").mkdir()
    pay, util = root / "app" / "payment.py", root / "app" / "util.py"
    pay.write_text("v = 0\n")
    util.write_text("v = 0\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "feat: initial")
    for i in range(1, 4):
        pay.write_text(f"v = {i}\n")
        _git(root, "commit", "-am", f"fix: payment rounding case {i}")
    util.write_text("v = 9\n")
    _git(root, "commit", "-am", "chore: tidy `util` | <b>x</b>")
    return root


def test_bugfix_hotspots_rank_files_and_seeds_stay_hidden_candidates(tmp_path):
    repo = _history_repo(tmp_path / "hist")
    result = mine_bugfix_hotspots(repo)
    by_path = {h["path"]: h for h in result["hotspots"]}
    assert by_path["app/payment.py"]["fix_commits"] == 3 and by_path["app/payment.py"]["risk_score"] >= 90 and by_path["app/payment.py"]["exposure"] is True
    assert "app/util.py" not in by_path or by_path["app/util.py"]["risk_score"] < by_path["app/payment.py"]["risk_score"]
    assert result["meta"]["fix_commits"] == 3 and result["meta"]["commits_read"] == 5
    seed = result["lesson_seeds"][0]
    assert seed["status"] == "candidate" and seed["visible"] is False and seed["file"] == "app/payment.py"
    facts = hotspot_facts(result, "abcdef0123456789")
    assert {f["scope"] for f in facts if f["fact_type"] == "lesson_candidate"} == {"candidate"}
    assert not any(ch in " ".join(seed["subjects"]) for ch in "`|<>")  # commit subjects are sanitised
    # analyze_repository puts the score on the file node
    res = _analyze(repo)
    assert _node(res, "file:app/payment.py")["properties"]["risk_score"] == by_path["app/payment.py"]["risk_score"]
    assert any(f["fact_type"] == "lesson_candidate" and f["scope"] == "candidate" for f in res.facts)


def test_no_history_is_reported_not_invented(tmp_path):
    root = _write(tmp_path / "plain", {"a.py": "x = 1\n"})
    r = mine_bugfix_hotspots(root)
    assert r["hotspots"] == [] and "no .git" in r["meta"]["reason"]


# ---------------------------------------------------------------------------
# API contracts
# ---------------------------------------------------------------------------
OPENAPI_YAML = """openapi: 3.0.3
info: {title: Shop, version: '1'}
paths:
  /orders:
    post:
      operationId: createOrder
      summary: Create an order
      security:
        - bearerAuth: []
      requestBody:
        required: true
        content:
          application/json:
            schema:
              $ref: '#/components/schemas/NewOrder'
      responses:
        '201': {description: created}
        '400': {description: bad request}
        '422': {description: validation failed}
  /orders/{id}:
    get:
      parameters:
        - {name: id, in: path, required: true, schema: {type: integer, minimum: 1}}
      responses:
        '200': {description: ok}
        '404': {description: not found}
components:
  schemas:
    NewOrder:
      type: object
      required: [email, qty]
      properties:
        email: {type: string, format: email, maxLength: 120}
        qty: {type: integer, minimum: 1, maximum: 10}
"""
POSTMAN = json.dumps({
    "info": {"name": "c", "_postman_id": "x", "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
    "item": [{"name": "Create cart", "event": [{"listen": "test", "script": {"exec": ["pm.response.to.have.status(201);"]}}],
              "request": {"method": "POST", "header": [{"key": "Authorization", "value": "Bearer SECRET-TOKEN-VALUE"}],
                          "url": {"raw": "{{base}}/api/cart", "path": ["api", "cart"]}, "body": {"mode": "raw", "raw": "{\"sku\": \"A1\", \"qty\": 2}"}}}],
}, indent=2)
GRAPHQL = "type Query {\n  order(id: ID!, withItems: Boolean = false): Order\n}\ntype Mutation {\n  placeOrder(input: OrderInput!): Order\n}\ninput OrderInput {\n  email: String!\n  note: String\n}\n"


def test_openapi_postman_graphql_contracts_facts_units_and_catalog(tmp_path):
    root = _write(tmp_path / "api", {
        "docs/openapi.yaml": OPENAPI_YAML, "docs/cart.postman_collection.json": POSTMAN, "schema/shop.graphqls": GRAPHQL,
        "src/handler.js": "app.post('/x', (req, res) => { if (!req.body) return res.status(422).json({}); res.status(201).send(); });\n",
    })
    out = api.extract_contracts(root, "abcdef0123456789", "p", 1, "src_x")
    ops = {f["subject_key"]: f["object_value"] for f in out["facts"] if f["fact_type"] == "api_contract"}
    create = ops["POST /orders"]
    assert create["status_codes"] == ["201", "400", "422"] and create["security"] == [["bearerAuth"]]
    body = create["request_body"]["fields"]
    assert body["email"]["required"] is True and body["email"]["maxLength"] == 120 and body["qty"]["maximum"] == 10
    assert ops["GET /orders/{id}"]["parameters"][0] == {"name": "id", "in": "path", "required": True, "type": "integer", "minimum": 1}
    assert ops["POST /orders"]["line_start"] == 3 + 1 or ops["POST /orders"]["line_start"] > 3  # located in the YAML, not line 1
    cart = ops["POST /api/cart"]
    assert cart["status_codes"] == ["201"] and cart["headers"] == ["Authorization"] and "sku" in cart["request_body"]["fields"]
    assert "SECRET-TOKEN-VALUE" not in json.dumps(out["facts"])  # header values are never stored
    assert ops["QUERY /order" if "QUERY /order" in ops else "QUERY order"]["parameters"][0]["required"] is True
    assert ops["MUTATION placeOrder"]["parameters"][0]["required"] is True
    status = [f["object_value"]["codes"] for f in out["facts"] if f["fact_type"] == "api_status_codes"]
    assert status and set(status[0]) == {"201", "422"}
    # a verbatim, citable unit per operation
    unit = next(u for u in out["units"] if u["symbol_or_path"] == "docs/openapi.yaml::POST /orders")
    assert unit["unit_type"] == "code_symbol" and unit["trust_tier"] == "raw_authoritative" and "createOrder" in unit["content"]
    lines = OPENAPI_YAML.splitlines()
    assert unit["content"] == "\n".join(lines[unit["line_start"] - 1: unit["line_end"]])
    # the catalog page gets a contracts section
    res = _analyze(root)
    from src.ingestion.wiki_compiler import WikiCompiler

    class _W(WikiCompiler):
        def __init__(self, d):
            self.wiki_dir, self.llm = d, None
    w = _W(tmp_path / "wiki")
    (tmp_path / "wiki").mkdir()
    chunks = w.compile_architecture_and_workflows("p", 1, "abcdef0123456789", res.nodes, res.edges, res.facts)
    catalog = (tmp_path / "wiki" / "architecture" / "API_CATALOG.md").read_text(encoding="utf-8")
    assert "## API contracts [EXTRACTED]" in catalog and "`POST /orders`" in catalog and "201, 400, 422" in catalog
    assert "Status codes returned by source code" in catalog
    assert any(c["symbol_or_path"] == "architecture/API_CATALOG.md" for c in chunks)
    assert any(u["symbol_or_path"] == "docs/openapi.yaml::POST /orders" for u in res.units)  # reaches the stored units


@needs_php
def test_magento_validation_js_custom_rules_extracted(tmp_path):
    build_fixture(tmp_path / "shop", with_qa=True)
    root = _write(tmp_path / "shop", {
        "app/code/Acme/Catalog/view/frontend/web/js/validation-mixin.js": (
            "define(['jquery', 'jquery/validate'], function ($) {\n"
            "  $.validator.addMethod('validate-acme-sku', function (v) {\n"
            "    return /^[A-Z0-9-]+$/.test(v) && v.length <= 32 && v.length >= 3;\n"
            "  }, 'Invalid SKU');\n"
            "});\n"
        ),
    })
    res = _analyze(root)
    rules = _fact(res, "validation_rules", "validation-mixin.js")["rules"]
    assert "validate-acme-sku" in rules
    assert any(t.startswith("pattern(") for t in rules["validate-acme-sku"])
    assert "maxlength=32" in rules["validate-acme-sku"] and "minlength=3" in rules["validate-acme-sku"]


@needs_php
def test_laravel_policy_can_and_fastapi_and_nest_object_controller_guards(tmp_path):
    lv = _write(tmp_path / "lv", {
        "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
        "composer.lock": json.dumps({"packages": [{"name": "laravel/framework", "version": "v11.2.0"}]}),
        "routes/web.php": "<?php\nuse App\\Http\\Controllers\\InvoiceController;\nRoute::post('/invoices/{id}/approve', [InvoiceController::class, 'approve'])->can('approve', 'invoice');\n",
        "app/Http/Controllers/InvoiceController.php": (
            "<?php\nnamespace App\\Http\\Controllers;\n\nclass InvoiceController\n{\n"
            "    public function __construct() { $this->authorizeResource(Invoice::class); }\n"
            "    public function approve($id) {}\n}\n"
        ),
        "app/Policies/InvoicePolicy.php": "<?php\nnamespace App\\Policies;\n\nclass InvoicePolicy\n{\n    public function approve($user, $invoice) { return true; }\n}\n",
        "app/Providers/AuthServiceProvider.php": "<?php\nnamespace App\\Providers;\n\nclass AuthServiceProvider\n{\n    public function boot() { Gate::policy(Invoice::class, InvoicePolicy::class); }\n}\n",
    })
    lv_res = _analyze(lv)
    lv_props = {n["name"]: n["properties"] for n in lv_res.nodes}
    assert {"perm:approve invoice", "perm:policy(resource)"} <= set(lv_props["POST /invoices/{id}/approve"]["required_roles"])
    assert any(n["node_kind"] == "lv_policy" and "approve" in n["properties"]["abilities"] for n in lv_res.nodes)

    fa = _write(tmp_path / "fa", {
        "requirements.txt": "fastapi==0.110.0\n",
        "app/main.py": (
            "from fastapi import FastAPI, Depends\napp = FastAPI()\n"
            "def require_admin(): pass\n\n"
            "@app.delete('/admin/users/{uid}')\ndef delete_user(uid: int, _=Depends(require_admin)):\n    return {}\n"
        ),
    })
    fa_res = _analyze(fa)
    fa_props = {n["node_id"]: n["properties"] for n in fa_res.nodes}
    assert "role:admin" in fa_props["sym:app/main.py::delete_user"]["required_roles"]

    nest = _write(tmp_path / "nest", {
        "package.json": json.dumps({"dependencies": {"@nestjs/core": "10.0.0"}}),
        "src/items.controller.ts": (
            "@Controller({ version: '1', path: 'items' })\n@UseGuards(JwtAuthGuard)\nexport class ItemsController {\n"
            "  @Roles('ops')\n  @All('sync')\n  sync() {}\n}\n"
        ),
    })
    nest_res = _analyze(nest)
    nest_props = {n["node_id"]: n["properties"] for n in nest_res.nodes}
    assert {"auth", "role:ops"} <= set(nest_props["nest:route:ANY /items/sync"]["required_roles"])


def test_swagger2_json_and_graphql_line1_input_have_valid_spans(tmp_path):
    swagger = json.dumps({
        "swagger": "2.0", "basePath": "/v2",
        "paths": {
            "/coupons": {
                "post": {
                    "parameters": [{"name": "body", "in": "body", "required": True, "schema": {"type": "object", "required": ["code"], "properties": {"code": {"type": "string", "maxLength": 20}}}}],
                    "responses": {"201": {"description": "created"}, "400": {"description": "invalid"}},
                }
            }
        },
    }, indent=2)
    root = _write(tmp_path / "sw", {"api/swagger.json": swagger, "api/input.graphqls": "input CartInput {\n  sku: String!\n}\n"})
    out = api.extract_contracts(root, "abcdef0123456789", "p", 1, "src_x")
    ops = {f["subject_key"]: f["object_value"] for f in out["facts"] if f["fact_type"] == "api_contract"}
    assert ops["POST /v2/coupons"]["request_body"]["fields"]["code"]["maxLength"] == 20
    assert ops["INPUT CartInput"]["line_start"] == 1
    assert all(u["line_start"] >= 1 for u in out["units"])
