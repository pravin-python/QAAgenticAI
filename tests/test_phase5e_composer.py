from __future__ import annotations

"""Phase 5E: composer classification, selective vendor plugin indexing, graph() with custom and paid interceptors, wiki pages.
All fixture-tested; no real Magento install or Composer repository was used."""

import json
import uuid
from pathlib import Path
from typing import Dict

import psycopg
import pytest

from src.ingestion import composer_analyzer as ca
from src.ingestion import php_analyzer as pa
from src.ingestion.code_analyzer import analyze_repository
from tests.magento_fixture import build_fixture

needs_php = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")
QUOTE = "Magento\\Quote\\Model\\Quote"


def _plain(obj):
    from src.retrieval.sandbox import unwrap_source_data

    if isinstance(obj, str):
        return unwrap_source_data(obj)
    if isinstance(obj, dict):
        return {_plain(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def _tiers(report) -> Dict[str, str]:
    return {p.name: p.tier for p in report.packages}


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------
def test_four_tier_classification_counts_and_reasons(tmp_path):
    build_fixture(tmp_path / "shop", with_composer=True)
    report = ca.analyze_composer(tmp_path / "shop")
    tiers = _tiers(report)
    assert tiers["magento/framework"] == tiers["magento/module-quote"] == tiers["magento/product-community-edition"] == "core_framework"
    assert tiers["amasty/module-one-step-checkout"] == "paid_plugin" and tiers["mageplaza/module-layered-navigation"] == "paid_plugin"
    assert tiers["msp/recaptcha"] == "free_plugin"
    assert tiers["stripe/stripe-php"] == tiers["monolog/monolog"] == "library"  # a PHP library is not a plugin, even from a payment vendor
    assert tiers["acme/pricing"] == "custom_module"
    assert {m["name"] for m in report.custom_modules} == {"Acme_Catalog", "Acme_Checkout"}
    c = report.counts()
    assert (c["core_framework"], c["custom_module"], c["paid_plugin"], c["free_plugin"], c["library"], c["total"]) == (3, 3, 2, 1, 2, 11)
    by = {p.name: p for p in report.packages}
    assert "composer.amasty.com" in by["amasty/module-one-step-checkout"].basis and by["amasty/module-one-step-checkout"].confidence == "declared"
    assert "proprietary" in by["mageplaza/module-layered-navigation"].basis or "repo.mageplaza.com" in by["mageplaza/module-layered-navigation"].basis
    assert by["msp/recaptcha"].confidence == "declared" and "MIT" in by["msp/recaptcha"].basis
    # modules are named from the psr-4 namespace (or module.xml when vendor/ is present) and matched with config.php
    assert by["amasty/module-one-step-checkout"].module == "Amasty_Checkout" and by["amasty/module-one-step-checkout"].enabled is True
    assert by["mageplaza/module-layered-navigation"].enabled is False
    assert report.private_hosts["composer.amasty.com"] and "repo.magento.com" not in report.private_hosts


def test_vendor_name_list_is_flagged_as_heuristic_and_installed_json_is_merged(tmp_path):
    root = tmp_path / "proj"
    (root / "vendor/composer").mkdir(parents=True)
    (root / "composer.json").write_text(json.dumps({"name": "acme/shop", "require": {"razorpay/magento": "*"}}), encoding="utf-8")
    (root / "vendor/composer/installed.json").write_text(json.dumps({"packages": [
        {"name": "razorpay/magento", "version": "4.0", "type": "magento2-module", "license": ["MIT"], "dist": {"url": "https://api.github.com/x"}},
        {"name": "vendor/free-ext", "version": "1.0", "type": "magento2-module", "license": ["GPL-3.0"], "dist": {"url": "https://codeload.github.com/x"}},
        {"name": "symfony/console", "version": "6.0", "type": "library"},
    ]}), encoding="utf-8")
    report = ca.analyze_composer(root)
    by = {p.name: p for p in report.packages}
    assert by["razorpay/magento"].tier == "paid_plugin" and by["razorpay/magento"].confidence == "heuristic" and "known commercial-vendor list" in by["razorpay/magento"].basis
    assert by["vendor/free-ext"].tier == "free_plugin" and by["symfony/console"].tier == "core_framework"
    assert all(p.in_installed for p in report.packages) and not any(p.vendor_dir for p in report.packages)  # nothing under vendor/<pkg>: manifest-level only


def test_repository_without_composer_has_no_report(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert ca.analyze_composer(tmp_path / "x") is None


# ---------------------------------------------------------------------------
# selective deep indexing
# ---------------------------------------------------------------------------
def test_selected_files_cover_active_plugins_only_and_never_vendor_magento(tmp_path):
    build_fixture(tmp_path / "shop", with_composer=True)
    report = ca.analyze_composer(tmp_path / "shop")
    sel = set(report.selected_files)
    assert "vendor/amasty/module-one-step-checkout/etc/di.xml" in sel and "vendor/amasty/module-one-step-checkout/etc/adminhtml/system.xml" in sel
    assert "vendor/amasty/module-one-step-checkout/Plugin/Quote.php" in sel and "vendor/msp/recaptcha/etc/events.xml" in sel
    assert "vendor/amasty/module-one-step-checkout/Model/Internal/Boilerplate.php" not in sel  # internal boilerplate stays out
    assert not any(p.startswith("vendor/magento/") for p in sel)
    assert not any(p.startswith("vendor/mageplaza/") for p in sel)  # disabled in app/etc/config.php: not an active plugin


@needs_php
def test_analyze_indexes_selected_vendor_files_and_nothing_from_core(tmp_path):
    build_fixture(tmp_path / "shop", with_composer=True)
    res = analyze_repository("p", 1, "src_x", tmp_path / "shop", "abcdef0123456789")
    paths = {n["source_path"] for n in res.nodes if n.get("source_path")}
    assert "vendor/amasty/module-one-step-checkout/etc/di.xml" in paths and "vendor/amasty/module-one-step-checkout/Plugin/Quote.php" in paths
    assert not any(p.startswith("vendor/magento/") for p in paths) and "vendor/amasty/module-one-step-checkout/Model/Internal/Boilerplate.php" not in paths
    assert not any((u.get("symbol_or_path") or "").startswith("vendor/magento") for u in res.units)
    quarantined = dict(res.quarantined_files)
    assert quarantined["vendor/magento/module-quote/etc/di.xml"].startswith("excluded_dir")
    # module nodes carry the package, tier and enablement
    mod = next(n for n in res.nodes if n["node_id"] == "mg:module:Amasty_Checkout")["properties"]
    assert mod["package"] == "amasty/module-one-step-checkout" and mod["tier"] == "paid_plugin" and mod["paid"] is True and mod["enabled_in_config"] is True
    # the custom module's plugin and the paid plugin's plugin sit on the same core class
    plugin_edges = {e["src_node_id"]: e for e in res.edges if e["edge_kind"] == "plugin_of" and e["dst_node_id"] == f"php:{QUOTE}"}
    assert set(plugin_edges) == {"php:Acme\\Checkout\\Plugin\\QuotePlugin", "php:Amasty\\Checkout\\Plugin\\Quote"}  # the core marker from vendor/magento is absent
    assert plugin_edges["php:Amasty\\Checkout\\Plugin\\Quote"]["properties"]["tier"] == "paid_plugin"
    assert plugin_edges["php:Acme\\Checkout\\Plugin\\QuotePlugin"]["properties"]["tier"] == "custom_module"
    around = [e for e in res.edges if e["edge_kind"] == "plugin_around" and e["dst_node_id"] == f"php:{QUOTE}::collectTotals"]
    assert around and around[0]["properties"]["package"] == "amasty/module-one-step-checkout"


@needs_php
def test_system_config_extractor_reads_paths_labels_and_defaults(tmp_path):
    build_fixture(tmp_path / "shop", with_composer=True)
    res = analyze_repository("p", 1, "src_x", tmp_path / "shop", "abcdef0123456789")
    cfg = {n["name"]: n["properties"] for n in res.nodes if n["node_kind"] == "mg_config_path"}
    assert set(cfg) == {"amasty_checkout/general/enabled", "amasty_checkout/general/delivery_date"}
    assert cfg["amasty_checkout/general/enabled"]["default"] == "1" and cfg["amasty_checkout/general/enabled"]["label"] == "Enable One Step Checkout"
    assert cfg["amasty_checkout/general/enabled"]["module"] == "Amasty_Checkout" and cfg["amasty_checkout/general/enabled"]["default_declared_in"].startswith("vendor/amasty/")
    assert any(e["edge_kind"] == "declares_config" and e["src_node_id"] == "mg:module:Amasty_Checkout" for e in res.edges)


# ---------------------------------------------------------------------------
# end to end: graph() and wiki pages
# ---------------------------------------------------------------------------
@needs_php
def test_graph_on_core_class_shows_custom_and_paid_interceptors_and_wiki_pages(kb_env, tmp_path):
    """Acceptance: graph('plugins_for', Magento\\Quote\\Model\\Quote) lists both the custom module's and the paid plugin's interceptors."""
    from src.ingestion.pipeline import ingest_repository
    from src.retrieval.tools import graph

    source = build_fixture(tmp_path / "shop", with_composer=True)
    project = f"cp_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    plugins = _plain(graph(project, "plugins_for", QUOTE))["plugins"]
    by_class = {(p["src_name"].split("::")[0]): p for p in plugins if p["edge_kind"] in {"plugin_around", "plugin_after", "plugin_before"}}
    assert set(by_class) == {"Acme\\Checkout\\Plugin\\QuotePlugin", "Amasty\\Checkout\\Plugin\\Quote"}
    assert by_class["Amasty\\Checkout\\Plugin\\Quote"]["properties"]["tier"] == "paid_plugin"
    assert by_class["Amasty\\Checkout\\Plugin\\Quote"]["evidence_span"].startswith("vendor/amasty/module-one-step-checkout/etc/di.xml:")
    assert by_class["Acme\\Checkout\\Plugin\\QuotePlugin"]["evidence_span"].startswith("app/code/Acme/Checkout/etc/di.xml:")
    assert not any("CoreMarker" in p["src_name"] for p in plugins)  # vendor/magento/* is not indexed

    with psycopg.connect(kb_env.database_url) as conn:
        core_rows = conn.execute(
            "SELECT (SELECT count(*) FROM kg_nodes WHERE project_id = %s AND source_path LIKE 'vendor/magento/%%') + "
            "(SELECT count(*) FROM knowledge_units WHERE project_id = %s AND (symbol_or_path LIKE 'vendor/magento/%%' OR content LIKE '%%core_quote_marker%%'))", (project, project)).fetchone()[0]
        facts = {r[0]: r[1] for r in conn.execute("SELECT subject_key, object_value FROM facts WHERE project_id = %s AND fact_type = 'composer_package'", (project,)).fetchall()}
        manifest = conn.execute("SELECT object_value FROM facts WHERE project_id = %s AND fact_type = 'composer_manifest'", (project,)).fetchone()[0]
    assert core_rows == 0
    assert manifest["counts"]["paid_plugin"] == 2 and manifest["counts"]["core_framework"] == 3 and manifest["vendor_present"] is True
    assert facts["amasty/module-one-step-checkout"]["hooks"]["config_paths"][0]["path"].startswith("amasty_checkout/general/")

    wiki = kb_env.wiki_dir / project
    manifest_md = (wiki / "sources" / "composer_manifest.md").read_text(encoding="utf-8")
    assert "| Paid / commercial plugin | 2 |" in manifest_md and "| Core framework | 3 |" in manifest_md and "| **Total** | **11** |" in manifest_md
    assert "`amasty/module-one-step-checkout`" in manifest_md and "composer.amasty.com" in manifest_md
    inventory = (wiki / "customizations" / "PLUGIN_INVENTORY.md").read_text(encoding="utf-8")
    assert "| `amasty/module-one-step-checkout` | amasty | paid | yes | 3.1.0 |" in inventory
    assert "| `mageplaza/module-layered-navigation` | mageplaza | paid | no | 4.0.2 |" in inventory
    assert "| `Acme_Checkout` |" in inventory and "| `msp/recaptcha` | msp | free | yes |" in inventory
    custom = (wiki / "customizations" / "custom_modules" / "acme_checkout.md").read_text(encoding="utf-8")
    assert "Magento\\Quote\\Model\\Quote" in custom and "afterCollectTotals" in custom
    paid = (wiki / "customizations" / "third_party_plugins" / "amasty_module_one_step_checkout.md").read_text(encoding="utf-8")
    for needle in ("## Hooked Core Classes", "`Magento\\Quote\\Model\\Quote` | `collectTotals` | around", "`checkout_submit_all_after`", "onestepcheckout",
                   "`amasty_checkout/general/enabled`", "default `1`", "## DB Tables", "`amasty_checkout_delivery`", "## QA Test Cases", "Toggle `amasty_checkout/general/enabled`",
                   "vendor/amasty/module-one-step-checkout/etc/di.xml:"):
        assert needle in paid, needle
    disabled = (wiki / "customizations" / "third_party_plugins" / "mageplaza_module_layered_navigation.md").read_text(encoding="utf-8")
    assert "enabled in app/etc/config.php: **no**" in disabled and "No plugin files under `vendor/`" in disabled
    assert "DISABLED in app/etc/config.php" in disabled and "app/etc/config.php:1@" in disabled
    assert (wiki / "modules" / "Amasty_Checkout.md").is_file()  # the paid module also gets an ordinary module article with its QA matrix section

    # "how many custom modules / plugins?" is answered from the composer facts, not from the graph clusters that `modules` lists
    from src.retrieval.tools import query_facts

    custom_q = query_facts(project, "custom_modules")
    # two app/code modules plus the `acme/pricing` composer package that is installed from a path repository
    assert custom_q["count"] == 3 and {i["name"] for i in custom_q["custom_modules"]} == {"Acme_Catalog", "Acme_Checkout", "acme/pricing"}
    assert custom_q["by_vendor"] == {"acme": 3} and custom_q["by_tier"] == {"custom_module": 3} and "definition" in custom_q
    plugins_q = query_facts(project, "plugins")
    assert plugins_q["count"] == 3 and plugins_q["by_tier"] == {"paid_plugin": 2, "free_plugin": 1}
    assert query_facts(project, "packages", "amasty")["count"] >= 1
    summary = query_facts(project, "summary")
    assert summary["composer_packages_by_tier"]["custom_module"] == 3 and "not Magento" in summary["note"]


def test_backup_copies_of_a_module_in_dot_folders_are_counted_once(tmp_path):
    """`app/code/Vendor/.Mod` and `..Mod` backups declare the same module name; the real folder is kept and the copies are listed."""
    xml = '<?xml version="1.0"?><config><module name="Acme_Reclaim" setup_version="1.0.0"/></config>'
    for folder in ("Reclaim", ".Reclaim", "..Reclaim"):
        (tmp_path / "app" / "code" / "Acme" / folder / "etc").mkdir(parents=True)
        (tmp_path / "app" / "code" / "Acme" / folder / "etc" / "module.xml").write_text(xml, encoding="utf-8")
    found = ca._scan_custom_modules(tmp_path, {})
    assert len(found) == 1 and found[0]["name"] == "Acme_Reclaim" and found[0]["path"] == "app/code/Acme/Reclaim"
    assert sorted(found[0]["duplicate_paths"]) == ["app/code/Acme/..Reclaim", "app/code/Acme/.Reclaim"]


def test_composer_json_only_without_lock_still_classifies_paid_vendor_module(tmp_path):
    root = tmp_path / "nolock"
    root.mkdir()
    (root / "composer.json").write_text(json.dumps({
        "name": "acme/store",
        "require": {
            "magento/product-community-edition": "2.4.7",
            "amasty/module-one-step-checkout": "^3.1",
            "monolog/monolog": "^3.0",
        },
    }), encoding="utf-8")
    report = ca.analyze_composer(root)
    by = {p.name: p for p in report.packages}
    assert by["magento/product-community-edition"].tier == "core_framework"
    assert by["amasty/module-one-step-checkout"].tier == "paid_plugin" and by["amasty/module-one-step-checkout"].confidence == "heuristic"
    assert by["monolog/monolog"].tier == "library"


def test_composer_pages_without_vendor_report_manifest_level_facts_only():
    facts = ca.build_composer_facts(None, ca.ComposerReport(root_name="acme/x", packages=[
        ca.Package(name="amasty/module-a", version="1", type="magento2-module", tier="paid_plugin", basis="b", module="Amasty_A", evidence="composer.lock")],
        sources={"composer.json": True, "composer.lock": True}), "abcdef0123456789")
    pages = ca.render_composer_pages("p", 1, "abcdef0123456789", facts)
    assert set(pages) == {"sources/composer_manifest.md", "customizations/PLUGIN_INVENTORY.md", "customizations/third_party_plugins/amasty_module_a.md"}
    assert "No plugin files under `vendor/`" in pages["customizations/third_party_plugins/amasty_module_a.md"]
    assert "vendor/` present in the repository: **no**" in pages["sources/composer_manifest.md"]
