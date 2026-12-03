from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from src.ingestion import php_analyzer as pa
from src.ingestion.magento_wiring import extract_magento_wiring, module_load_order, plugin_target_method
from src.ingestion.wiring_common import ModuleInfo
from tests.magento_fixture import build_fixture

pytestmark = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")

IFACE = "Acme\\Catalog\\Api\\ProductRepositoryInterface"
REPO = "Acme\\Catalog\\Model\\ProductRepository"
PLUGIN = "Acme\\Catalog\\Plugin\\ProductRepositoryPlugin"


def _model(root: Path):
    files, classes = {}, {}
    for path in sorted(root.rglob("*.php")):
        rel = path.relative_to(root).as_posix()
        parsed = pa.parse_php(path.read_text(encoding="utf-8"), rel)
        if parsed:
            files[rel] = parsed
            for cls in parsed.classes:
                classes[cls.fqcn] = cls
    return classes, files


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    root = build_fixture(tmp_path_factory.mktemp("mg"))
    classes, files = _model(root)
    return extract_magento_wiring(root, "abcdef0123456789", classes, files)


def edges(ctx, kind: str = None, scope: str = None) -> List[dict]:
    return [e for e in ctx.edges.values() if (kind is None or e["kind"] == kind) and (scope is None or e["scope"] == scope)]


def has(ctx, src: str, dst: str, kind: str, scope: str = None) -> dict:
    for e in ctx.edges.values():
        if e["src"] == src and e["dst"] == dst and e["kind"] == kind and (scope is None or e["scope"] == scope):
            return e
    raise AssertionError(f"missing edge {src} -[{kind}/{scope}]-> {dst}")


def lacks(ctx, src: str, dst: str, kind: str) -> bool:
    return not any(e["src"] == src and e["dst"] == dst and e["kind"] == kind for e in ctx.edges.values())


# ----------------------------------------------------------------------
def test_plugin_method_names():
    assert plugin_target_method("beforeGetName") == ("before", "getName")
    assert plugin_target_method("aroundSave") == ("around", "save")
    assert plugin_target_method("before_construct") == ("before", "_construct")
    assert plugin_target_method("afterwards") is None  # lower case after the prefix
    assert plugin_target_method("before") is None
    assert plugin_target_method("helper") is None


def test_module_load_order_puts_magento_first_and_respects_sequence():
    mods = {
        "Zed_Last": ModuleInfo("Zed_Last", "z", "z/etc/module.xml", []),
        "Acme_Catalog": ModuleInfo("Acme_Catalog", "a", "a/etc/module.xml", ["Zed_Last"]),
        "Magento_Catalog": ModuleInfo("Magento_Catalog", "m", "m/etc/module.xml", []),
    }
    assert module_load_order(mods) == ["Magento_Catalog", "Zed_Last", "Acme_Catalog"]


def test_modules_and_sequence(ctx):
    assert set(ctx.modules) == {"Acme_Catalog"}
    e = has(ctx, "mg:module:Acme_Catalog", "mg:module:Magento_Catalog", "depends_on")
    assert e["path"] == "app/code/Acme/Catalog/etc/module.xml"


def test_preference_edge_has_evidence_line(ctx):
    e = has(ctx, f"php:{IFACE}", f"php:{REPO}", "prefers", "global")
    assert e["provenance"] == "EXTRACTED" and e["path"].endswith("etc/di.xml") and e["line"] == 3


def test_plugin_pairing_is_method_level(ctx):
    plug = f"php:{PLUGIN}"
    has(ctx, plug, f"php:{IFACE}", "plugin_of", "global")
    b = has(ctx, f"{plug}::beforeSave", f"php:{IFACE}::save", "plugin_before", "global")
    assert b["props"]["sortOrder"] == "10" and b["props"]["plugin"] == "acme_catalog_repo" and b["provenance"] == "EXTRACTED"
    has(ctx, f"{plug}::aroundSave", f"php:{IFACE}::save", "plugin_around", "global")
    has(ctx, f"{plug}::afterGetById", f"php:{IFACE}::getById", "plugin_after", "global")
    # not interceptor methods: wrong name, lower case after the prefix, or not public
    assert not [e for e in edges(ctx) if e["src"].endswith("::helper") or e["src"].endswith("::afterwards") or e["src"].endswith("::beforeGetById")]


def test_plugin_on_interface_also_reaches_implementations_as_inferred(ctx):
    inherited = has(ctx, f"php:{PLUGIN}::beforeSave", f"php:{REPO}::save", "plugin_before", "global")
    assert inherited["provenance"] == "INFERRED" and inherited["props"]["inherited_from"] == IFACE


def test_area_override_can_disable_a_global_plugin(ctx):
    e = has(ctx, f"php:{PLUGIN}::beforeSave", f"php:{IFACE}::save", "plugin_before", "frontend")
    assert e["props"]["disabled"] is True
    assert has(ctx, f"php:{PLUGIN}::beforeSave", f"php:{IFACE}::save", "plugin_before", "global")["props"]["disabled"] is False


def test_uninterceptable_targets_are_reported_not_linked(ctx):
    bad = "php:Acme\\Catalog\\Plugin\\BadPlugin"
    assert lacks(ctx, f"{bad}::beforeLock", f"php:{REPO}::lock", "plugin_before")
    assert lacks(ctx, f"{bad}::beforeMake", f"php:{REPO}::make", "plugin_before")
    details = " ".join(n["detail"] for n in ctx.notes if n["kind"] == "plugin_on_uninterceptable")
    assert "final method" in details and "static method" in details


def test_virtual_types_and_object_arguments(ctx):
    has(ctx, "mg:vtype:AcmeLogger", "php:Magento\\Framework\\Logger\\Monolog", "virtual_of")
    product = "php:Acme\\Catalog\\Model\\Product"
    e = has(ctx, product, "mg:vtype:AcmeLogger", "injects")  # resolves to the virtual type, not a class
    assert e["props"]["argument"] == "logger"
    item = has(ctx, product, "php:Acme\\Catalog\\Model\\Handler", "injects")
    assert item["props"]["item_path"] == "handlers/main"
    assert ctx.nodes["php:Magento\\Framework\\Logger\\Monolog"]["node_kind"] == "php_external"


def test_events_observers_and_dispatch(ctx):
    obs = "php:Acme\\Catalog\\Observer\\SaveObserver"
    e = has(ctx, obs, "mg:event:acme_catalog_product_saved", "observes", "global")
    assert e["path"].endswith("etc/events.xml")
    # event names are lower-cased the way Magento's event manager does
    assert has(ctx, obs, "mg:event:controller_action_predispatch_acmecatalog_index_index", "observes")["props"]["disabled"] is True
    assert ctx.nodes["mg:event:controller_action_predispatch_acmecatalog_index_index"]["properties"]["dispatched_by_framework"] is True
    # literal dispatch in code
    d = has(ctx, f"php:{REPO}::save", "mg:event:acme_catalog_product_saved", "dispatches")
    assert d["provenance"] == "EXTRACTED" and d["props"]["via"] == "literal"
    # model event built from _eventPrefix, linked only because someone observes it
    p = has(ctx, "php:Acme\\Catalog\\Model\\Product", "mg:event:acme_product_save_after", "dispatches")
    assert p["provenance"] == "INFERRED" and p["props"]["pattern"] == "acme_product_save_after"
    assert not any(e["dst"] == "mg:event:acme_product_load_before" for e in ctx.edges.values())


def test_routes_controllers_and_handles(ctx):
    has(ctx, "mg:module:Acme_Catalog", "mg:route:frontend:acmecatalog", "declares_route", "frontend")
    r = has(ctx, "mg:route:frontend:acmecatalog", "php:Acme\\Catalog\\Controller\\Index\\Index", "routes_to", "frontend")
    assert r["props"]["url"] == "/acme/index/index" and r["provenance"] == "INFERRED"
    has(ctx, "php:Acme\\Catalog\\Controller\\Index\\Index", "mg:handle:frontend:acmecatalog_index_index", "uses_handle")
    admin = "php:Acme\\Catalog\\Controller\\Adminhtml\\Product\\Edit"
    has(ctx, "mg:route:adminhtml:acme_catalog", admin, "routes_to", "adminhtml")
    has(ctx, admin, "mg:handle:adminhtml:acme_catalog_product_edit", "uses_handle")
    has(ctx, admin, "mg:acl:Acme_Catalog::product", "requires_acl")


def test_webapi_cron_acl_graphql(ctx):
    route = "mg:webapi:GET /V1/acme/products/:id"
    has(ctx, route, f"php:{IFACE}::getById", "exposes")
    has(ctx, route, "mg:acl:Acme_Catalog::product", "requires_acl")
    has(ctx, "mg:cron:acme_cleanup", "php:Acme\\Catalog\\Cron\\Cleanup::execute", "runs", "crontab")
    assert ctx.nodes["mg:cron:acme_cleanup"]["properties"]["schedule"] == "0 1 * * *"
    has(ctx, "mg:acl:Acme_Catalog::product", "mg:acl:Magento_Backend::admin", "child_of")
    has(ctx, "mg:gql:Query.acmeProduct", "php:Acme\\Catalog\\Model\\Resolver\\Product", "resolves", "graphql")


def test_endpoint_facts_carry_evidence(ctx):
    by_subject = {f["subject_key"]: f for f in ctx.facts}
    api = by_subject["GET /V1/acme/products/:id"]
    assert api["confidence_tag"] == "EXTRACTED" and api["evidence_span"].startswith("app/code/Acme/Catalog/etc/webapi.xml:") and api["evidence_span"].endswith("@abcdef0123")
    page = by_subject["ANY /acme/index/index"]
    assert page["confidence_tag"] == "INFERRED" and page["object_value"]["handler"] == "Acme\\Catalog\\Controller\\Index\\Index::execute"


def test_layout_blocks_templates_view_models_and_js_layout(ctx):
    handle = "mg:handle:frontend:acmecatalog_index_index"
    block = "mg:block:frontend:acme.widget"
    has(ctx, handle, "mg:handle:frontend:empty", "includes_handle")
    has(ctx, handle, block, "declares_block")
    has(ctx, block, "php:Acme\\Catalog\\Block\\Widget", "block_class")
    has(ctx, block, "mg:tpl:Acme_Catalog::widget.phtml", "uses_template")
    has(ctx, block, "php:Acme\\Catalog\\ViewModel\\Helper", "view_model")
    has(ctx, handle, "mg:block:frontend:content", "references_block")
    has(ctx, block, "mg:block:frontend:sidebar.main", "moves_to")
    root = "mg:block:frontend:checkout.root"
    has(ctx, root, "js:Acme_Catalog/js/widget", "initializes_js")
    has(ctx, root, "ko:Acme_Catalog/template/item.html", "renders_template")  # 'Acme_Catalog/item' -> template/item.html


def test_templates_calls_and_js_init(ctx):
    widget = "mg:tpl:Acme_Catalog::widget.phtml"
    has(ctx, widget, "file:app/code/Acme/Catalog/view/frontend/templates/widget.phtml", "defined_in")
    doc = has(ctx, widget, "php:Acme\\Catalog\\Block\\Widget::getTitle", "calls_block_method")
    assert doc["provenance"] == "EXTRACTED"  # typed by the @var docblock
    # no docblock: typed from the layout block's class, so only INFERRED
    other = has(ctx, "mg:tpl:Acme_Catalog::other.phtml", "php:Acme\\Catalog\\Block\\Widget::getItems", "calls_block_method")
    assert other["provenance"] == "INFERRED"
    # escapeHtml is not declared in the repository, so no edge is invented
    assert lacks(ctx, widget, "php:Acme\\Catalog\\Block\\Widget::escapeHtml", "calls_block_method")
    init = has(ctx, widget, "js:Acme_Catalog/js/widget", "initializes_js")
    assert init["provenance"] == "EXTRACTED" and init["props"]["selector"] == "*"
    assert has(ctx, widget, "js:Acme_Catalog/js/other", "initializes_js")["props"]["via"] == "data-mage-init"
    assert has(ctx, widget, "js:Acme_Catalog/js/inline", "amd_requires")["provenance"] == "INFERRED"


def test_missing_template_is_reported(ctx):
    assert any(n["kind"] == "template_not_found" and "missing.phtml" in n["detail"] for n in ctx.notes)


def test_requirejs_mixins_aliases_and_amd(ctx):
    mix = has(ctx, "js:Acme_Catalog/js/mixin/widget-mixin", "js:Acme_Catalog/js/widget", "mixin_of", "frontend")
    assert mix["props"]["enabled"] is True and mix["path"].endswith("requirejs-config.js")
    has(ctx, "js:acmeWidget", "js:Acme_Catalog/js/widget", "alias_of")
    has(ctx, "js:Acme_Catalog/js/widget", "js:Acme_Catalog/js/helper", "amd_requires")
    has(ctx, "js:Acme_Catalog/js/widget", "ko:Acme_Catalog/template/item.html", "renders_template")
    has(ctx, "js:Acme_Catalog/js/widget", "file:app/code/Acme/Catalog/view/frontend/web/js/widget.js", "defined_in")
    has(ctx, "ko:Acme_Catalog/template/item.html", "file:app/code/Acme/Catalog/view/frontend/web/template/item.html", "defined_in")
    assert lacks(ctx, "js:Acme_Catalog/js/widget", "js:jquery", "amd_requires")  # library ids are not wiring


def test_every_edge_has_evidence_and_known_provenance(ctx):
    for e in ctx.edges.values():
        assert e["provenance"] in {"EXTRACTED", "INFERRED"}
        if e["provenance"] == "EXTRACTED" and e["kind"] not in {"defined_in"}:
            assert e["path"] and e["line"], e


def test_hyva_theme_files_are_not_read_for_requirejs(tmp_path: Path):
    root = build_fixture(tmp_path, with_hyva=True)
    classes, files = _model(root)
    result = extract_magento_wiring(root, "abcdef0123456789", classes, files)
    assert not [e for e in result.edges.values() if "hyva" in (e["path"] or "")]
    # the module's own RequireJS config is still read
    assert any(e["kind"] == "mixin_of" and e["path"].endswith("Catalog/view/frontend/requirejs-config.js") for e in result.edges.values())


def test_db_schema_mview_indexer_and_widget_wiring(ctx):
    refs = edges(ctx, "references")
    assert any(e["src"] == "mg:table:acme_item" and e["dst"] == "mg:table:catalog_product_entity" and e["props"].get("onDelete") == "CASCADE" for e in refs)
    assert ctx.nodes["mg:table:acme_item"]["properties"]["columns"] == ["item_id", "product_id"]
    assert any(e["src"] == "mg:mview:acme_item" and e["dst"] == "mg:table:acme_item" for e in edges(ctx, "subscribes_to"))
    impl = {(e["src"], e["dst"]) for e in edges(ctx, "implemented_by")}
    assert ("mg:mview:acme_item", "php:Acme\Catalog\Model\Indexer\ItemIndexer") in impl
    assert ("mg:indexer:acme_item", "php:Acme\Catalog\Model\Indexer\ItemIndexer") in impl
    assert any(e["src"] == "mg:indexer:acme_item" and e["dst"] == "mg:mview:acme_item" for e in edges(ctx, "uses_view"))
    assert any(e["src"] == "mg:indexer:acme_item" and e["dst"] == "mg:indexer:catalog_product_price" for e in edges(ctx, "depends_on"))
    assert any(e["src"] == "mg:widget:acme_featured" and e["dst"].endswith("Widget\Featured") for e in edges(ctx, "rendered_by"))
