from __future__ import annotations

"""Django, Laravel and Symfony wiring, end to end through the repository analyzer."""

import json
from pathlib import Path
from typing import Dict

import pytest

from src.ingestion import php_analyzer as pa
from src.ingestion.code_analyzer import analyze_repository

pytestmark = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")


def _write(root: Path, files: Dict[str, str]) -> Path:
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return root


def _analyze(root: Path):
    return analyze_repository("p", 1, "src_x", root, "abcdef0123456789")


def _edges(res, kind=None):
    return [e for e in res.edges if kind is None or e["edge_kind"] == kind]


def _edge_names(res, kind):
    return {(e["src_node_id"], e["dst_node_id"]) for e in _edges(res, kind)}


# ---------------------------------------------------------------------------
# Django
# ---------------------------------------------------------------------------
DJANGO = {
    "requirements.txt": "Django==5.0.2\n",
    "manage.py": "import os\n",
    "shop/settings.py": "INSTALLED_APPS = ['django.contrib.admin', 'orders', 'catalog']\nMIDDLEWARE = ['django.middleware.security.SecurityMiddleware']\nROOT_URLCONF = 'shop.urls'\n",
    "shop/urls.py": "from django.urls import path, include\n\nurlpatterns = [\n    path('api/', include('orders.urls')),\n    path('catalog/', include('catalog.urls')),\n]\n",
    "orders/__init__.py": "",
    "orders/urls.py": (
        "from django.urls import path\nfrom . import views\nfrom .views import OrderDetail\n\n"
        "urlpatterns = [\n    path('orders/', views.order_list, name='order-list'),\n    path('orders/<int:pk>/', OrderDetail.as_view(), name='order-detail'),\n"
        "    path('missing/', views.does_not_exist),\n]\n"
    ),
    "orders/views.py": "from django.views import View\n\ndef order_list(request):\n    return None\n\nclass OrderDetail(View):\n    def get(self, request, pk):\n        return None\n",
    "orders/models.py": (
        "from django.db import models\nfrom catalog.models import Product\n\nclass Customer(models.Model):\n    name = models.CharField(max_length=10)\n\n"
        "class Order(models.Model):\n    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='orders')\n"
        "    items = models.ManyToManyField('catalog.Product')\n    parent = models.ForeignKey('self', null=True, on_delete=models.SET_NULL)\n"
    ),
    "orders/signals.py": "from django.db.models.signals import post_save\nfrom django.dispatch import receiver\nfrom .models import Order\n\n@receiver(post_save, sender=Order)\ndef notify(sender, instance, **kwargs):\n    pass\n",
    "orders/admin.py": "from django.contrib import admin\nfrom .models import Order\n\nclass OrderAdmin(admin.ModelAdmin):\n    pass\n\nadmin.site.register(Order, OrderAdmin)\n",
    "orders/management/commands/cleanup.py": "from django.core.management.base import BaseCommand\n\nclass Command(BaseCommand):\n    pass\n",
    "catalog/__init__.py": "",
    "catalog/urls.py": "from django.urls import path\nfrom . import views\n\nurlpatterns = [path('', views.index)]\n",
    "catalog/views.py": "def index(request):\n    return None\n",
    "catalog/models.py": "from django.db import models\n\nclass Product(models.Model):\n    title = models.CharField(max_length=10)\n",
}


def test_django_routes_models_signals_and_admin(tmp_path):
    res = _analyze(_write(tmp_path / "dj", DJANGO))
    assert res.frameworks[0].framework == "django"
    routes = _edge_names(res, "routes_to")
    assert ("dj:route:/api/orders/", "sym:orders/views.py::order_list") in routes  # include() prefix + `views.fn`
    assert ("dj:route:/api/orders/<int:pk>/", "sym:orders/views.py::OrderDetail") in routes  # class based view
    assert ("dj:route:/catalog/", "sym:catalog/views.py::index") in routes
    assert any(n["kind"] == "django_view_unresolved" and "does_not_exist" in n["detail"] for n in res.wiring_notes)
    endpoints = {f["subject_key"] for f in res.facts if f["fact_type"] == "endpoint" and f["predicate"] == "handled_by"}
    assert {"ROUTE /api/orders/", "ROUTE /catalog/"} <= endpoints

    rel = {(e["src_node_id"], e["dst_node_id"]): e for e in _edges(res, "relates_to")}
    assert ("dj:model:orders.Order", "dj:model:orders.Customer") in rel and rel[("dj:model:orders.Order", "dj:model:orders.Customer")]["properties"]["related_name"] == "orders"
    assert ("dj:model:orders.Order", "dj:model:catalog.Product") in rel and next(n for n in res.nodes if n["node_id"] == "dj:model:orders.Order")["properties"]["self_relations"] == ["parent"]  # 'self'
    assert ("sym:orders/signals.py::notify", "dj:signal:post_save") in _edge_names(res, "observes")
    assert ("sym:orders/signals.py::notify", "dj:model:orders.Order") in _edge_names(res, "observes")
    assert ("dj:model:orders.Order", "sym:orders/admin.py::OrderAdmin") in _edge_names(res, "registered_in")
    kinds = {n["node_kind"] for n in res.nodes}
    assert {"dj_app", "dj_middleware", "dj_command", "dj_route", "dj_model"} <= kinds
    assert all(e["evidence_span"].endswith("@abcdef0123") for e in res.edges)


# ---------------------------------------------------------------------------
# Laravel
# ---------------------------------------------------------------------------
LARAVEL = {
    "composer.json": json.dumps({"require": {"laravel/framework": "^11.0"}}),
    "composer.lock": json.dumps({"packages": [{"name": "laravel/framework", "version": "v11.2.0"}]}),
    "artisan": "<?php\n",
    "routes/web.php": (
        "<?php\nuse App\\Http\\Controllers\\UserController;\nuse App\\Http\\Controllers\\PhotoController;\nuse Illuminate\\Support\\Facades\\Route;\n\n"
        "Route::get('/users', [UserController::class, 'index'])->name('users.index');\n"
        "Route::post('/users', 'UserController@store');\n"
        "Route::resource('photos', PhotoController::class);\n"
        "Route::prefix('admin')->middleware('auth')->group(function () {\n    Route::get('/stats', [UserController::class, 'stats']);\n"
        "    Route::prefix('v2')->group(function () {\n        Route::delete('/users/{id}', [UserController::class, 'destroy']);\n    });\n});\n"
        "Route::get('/closure', function () { return 1; });\n"
    ),
    "routes/api.php": "<?php\nuse App\\Http\\Controllers\\UserController;\nRoute::apiResource('users', UserController::class);\n",
    "app/Http/Controllers/UserController.php": "<?php\nnamespace App\\Http\\Controllers;\n\nclass UserController\n{\n    public function index() {}\n    public function store() {}\n    public function stats() {}\n    public function destroy($id) {}\n    public function show($id) {}\n    public function update($id) {}\n}\n",
    "app/Http/Controllers/PhotoController.php": "<?php\nnamespace App\\Http\\Controllers;\n\nclass PhotoController\n{\n    public function index() {}\n}\n",
    "app/Providers/AppServiceProvider.php": (
        "<?php\nnamespace App\\Providers;\n\nuse App\\Contracts\\Mailer;\nuse App\\Services\\SmtpMailer;\nuse Illuminate\\Support\\ServiceProvider;\n\n"
        "class AppServiceProvider extends ServiceProvider\n{\n    public function register()\n    {\n        $this->app->bind(Mailer::class, SmtpMailer::class);\n    }\n}\n"
    ),
    "app/Providers/EventServiceProvider.php": (
        "<?php\nnamespace App\\Providers;\n\nuse App\\Events\\OrderShipped;\nuse App\\Listeners\\SendShipmentNotification;\nuse Illuminate\\Foundation\\Support\\Providers\\EventServiceProvider as ServiceProvider;\n\n"
        "class EventServiceProvider extends ServiceProvider\n{\n    protected $listen = [\n        OrderShipped::class => [\n            SendShipmentNotification::class,\n        ],\n    ];\n}\n"
    ),
    "app/Contracts/Mailer.php": "<?php\nnamespace App\\Contracts;\n\ninterface Mailer {}\n",
    "app/Services/SmtpMailer.php": "<?php\nnamespace App\\Services;\n\nclass SmtpMailer implements \\App\\Contracts\\Mailer {}\n",
    "app/Listeners/SendShipmentNotification.php": "<?php\nnamespace App\\Listeners;\n\nclass SendShipmentNotification\n{\n    public function handle($event) {}\n}\n",
    "app/Events/OrderShipped.php": "<?php\nnamespace App\\Events;\n\nclass OrderShipped {}\n",
    "app/Models/Post.php": "<?php\nnamespace App\\Models;\n\nuse Illuminate\\Database\\Eloquent\\Model;\n\nclass Post extends Model\n{\n    public function comments()\n    {\n        return $this->hasMany(Comment::class);\n    }\n\n    public function author()\n    {\n        return $this->belongsTo(\\App\\Models\\User::class);\n    }\n}\n",
    "app/Models/Comment.php": "<?php\nnamespace App\\Models;\n\nuse Illuminate\\Database\\Eloquent\\Model;\n\nclass Comment extends Model {}\n",
    "app/Models/User.php": "<?php\nnamespace App\\Models;\n\nuse Illuminate\\Database\\Eloquent\\Model;\n\nclass User extends Model {}\n",
}


def test_laravel_routes_groups_bindings_events_and_relations(tmp_path):
    res = _analyze(_write(tmp_path / "lv", LARAVEL))
    assert res.frameworks[0].framework == "laravel"
    C = "App\\Http\\Controllers\\UserController"
    routes = _edge_names(res, "routes_to")
    assert ("lv:route:GET /users", f"php:{C}::index") in routes and ("lv:route:POST /users", f"php:{C}::store") in routes  # `Class@method`
    assert ("lv:route:GET /admin/stats", f"php:{C}::stats") in routes  # prefix group
    assert ("lv:route:DELETE /admin/v2/users/{id}", f"php:{C}::destroy") in routes  # nested group
    assert ("lv:route:GET /photos", "php:App\\Http\\Controllers\\PhotoController::index") in routes  # resource
    assert ("lv:route:PUT /api/users/{user}", f"php:{C}::update") in routes and not any(r[0] == "lv:route:GET /api/users/create" for r in routes)  # apiResource, no create
    admin = next(n for n in res.nodes if n["node_id"] == "lv:route:GET /admin/stats")
    assert admin["properties"]["middleware"] and "closure" in {n["properties"].get("handler") for n in res.nodes if n["node_id"] == "lv:route:GET /closure"}
    assert ("php:App\\Contracts\\Mailer", "php:App\\Services\\SmtpMailer") in _edge_names(res, "prefers")
    assert ("php:App\\Listeners\\SendShipmentNotification::handle", "php:App\\Events\\OrderShipped") in _edge_names(res, "observes")
    rel = {(e["src_node_id"], e["dst_node_id"]): e["properties"]["relation"] for e in _edges(res, "relates_to")}
    assert rel[("php:App\\Models\\Post", "php:App\\Models\\Comment")] == "has_many" and rel[("php:App\\Models\\Post", "php:App\\Models\\User")] == "belongs_to"
    assert {"GET /users", "POST /users", "GET /admin/stats"} <= {f["subject_key"] for f in res.facts if f["fact_type"] == "endpoint"}


# ---------------------------------------------------------------------------
# Symfony
# ---------------------------------------------------------------------------
SYMFONY = {
    "composer.json": json.dumps({"require": {"symfony/framework-bundle": "^7.0"}}),
    "composer.lock": json.dumps({"packages": [{"name": "symfony/framework-bundle", "version": "v7.0.3"}]}),
    "bin/console": "#!/usr/bin/env php\n",
    "symfony.lock": "{}",
    "src/Controller/BlogController.php": (
        "<?php\nnamespace App\\Controller;\n\nuse Symfony\\Component\\Routing\\Attribute\\Route;\n\n#[Route('/blog', name: 'blog_')]\nclass BlogController\n{\n"
        "    #[Route('/', name: 'index', methods: ['GET'])]\n    public function index() {}\n\n    #[Route('/{id}', name: 'show', methods: ['GET', 'HEAD'])]\n    public function show($id) {}\n\n"
        "    #[Route('/new', name: 'new', methods: ['POST'])]\n    public function new() {}\n}\n"
    ),
    "config/routes.yaml": "home:\n    path: /\n    controller: App\\Controller\\HomeController::index\n    methods: [GET]\n",
    "src/Controller/HomeController.php": "<?php\nnamespace App\\Controller;\n\nclass HomeController\n{\n    public function index() {}\n}\n",
    "config/services.yaml": (
        "services:\n    _defaults:\n        autowire: true\n    App\\Service\\Mailer:\n        arguments:\n            - '@App\\Service\\Transport'\n"
        "    App\\Contract\\Notifier: '@App\\Service\\SmsNotifier'\n    App\\Service\\Transport: ~\n    App\\Service\\SmsNotifier: ~\n"
    ),
    "src/EventSubscriber/KernelSubscriber.php": (
        "<?php\nnamespace App\\EventSubscriber;\n\nuse Symfony\\Component\\EventDispatcher\\EventSubscriberInterface;\nuse Symfony\\Component\\HttpKernel\\Event\\RequestEvent;\n\n"
        "class KernelSubscriber implements EventSubscriberInterface\n{\n    public static function getSubscribedEvents(): array\n    {\n        return [\n            RequestEvent::class => 'onRequest',\n            'kernel.response' => ['onResponse', 10],\n        ];\n    }\n\n    public function onRequest() {}\n    public function onResponse() {}\n}\n"
    ),
    "src/Entity/Post.php": (
        "<?php\nnamespace App\\Entity;\n\nuse Doctrine\\ORM\\Mapping as ORM;\n\n#[ORM\\Entity]\nclass Post\n{\n    #[ORM\\OneToMany(targetEntity: Comment::class, mappedBy: 'post')]\n    private $comments;\n\n"
        "    #[ORM\\ManyToOne(targetEntity: User::class)]\n    private $author;\n}\n"
    ),
    "src/Entity/Comment.php": "<?php\nnamespace App\\Entity;\n\nclass Comment {}\n",
    "src/Entity/User.php": "<?php\nnamespace App\\Entity;\n\nclass User {}\n",
}


def test_symfony_routes_services_subscribers_and_doctrine(tmp_path):
    res = _analyze(_write(tmp_path / "sf", SYMFONY))
    assert res.frameworks[0].framework == "symfony"
    B = "App\\Controller\\BlogController"
    routes = _edge_names(res, "routes_to")
    assert ("sf:route:GET /blog/", f"php:{B}::index") in routes and ("sf:route:HEAD /blog/{id}", f"php:{B}::show") in routes and ("sf:route:POST /blog/new", f"php:{B}::new") in routes
    assert ("sf:route:GET /", "php:App\\Controller\\HomeController::index") in routes  # config/routes.yaml
    names = {n["node_id"]: n["properties"].get("route_name") for n in res.nodes if n["node_kind"] == "sf_route"}
    assert names["sf:route:GET /blog/"] == "blog_index"  # class-level name prefix
    assert ("php:App\\Service\\Mailer", "php:App\\Service\\Transport") in _edge_names(res, "injects")
    assert ("php:App\\Contract\\Notifier", "php:App\\Service\\SmsNotifier") in _edge_names(res, "prefers")
    observes = _edge_names(res, "observes")
    S = "php:App\\EventSubscriber\\KernelSubscriber"
    assert (f"{S}::onRequest", "sf:event:Symfony\\Component\\HttpKernel\\Event\\RequestEvent") in observes and (f"{S}::onResponse", "sf:event:kernel.response") in observes
    rel = {(e["src_node_id"], e["dst_node_id"]): e["properties"]["relation"] for e in _edges(res, "relates_to")}
    assert rel[("php:App\\Entity\\Post", "php:App\\Entity\\Comment")] == "OneToMany" and rel[("php:App\\Entity\\Post", "php:App\\Entity\\User")] == "ManyToOne"


def test_a_broken_file_never_stops_the_analysis(tmp_path):
    files = dict(DJANGO)
    files["orders/broken_urls.py"] = "def (:\n"
    files["orders/urls.py"] = files["orders/urls.py"] + "\nthis is not python"
    res = _analyze(_write(tmp_path / "dj2", files))
    assert any(n["node_id"] == "dj:route:/catalog/" for n in res.nodes)  # the healthy parts still produce wiring
