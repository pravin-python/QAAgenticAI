from __future__ import annotations

"""Magento resolution (config.php order and disabled modules, preference chains) and MFTF traceability."""

import uuid
from pathlib import Path

import pytest

from src.ingestion import php_analyzer as pa
from src.ingestion.magento_wiring import extract_magento_wiring, parse_config_php
from tests.magento_fixture import XML_HEAD, build_fixture
from tests.test_magento_wiring import IFACE, REPO, _model, edges
from tests.test_lifecycle_and_conformance import rows

pytestmark = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")

CONFIG_PHP = "<?php\nreturn [\n    'modules' => [\n        'Acme_Catalog' => 1,\n        'Acme_Chain' => 1,\n        'Acme_Off' => 0,\n    ],\n    'scopes' => ['websites' => []],\n];\n"


def _module(root: Path, vendor: str, name: str, files: dict) -> None:
    base = root / "app/code" / vendor / name
    (base / "etc").mkdir(parents=True, exist_ok=True)
    (base / "registration.php").write_text(f"<?php\n\\Magento\\Framework\\Component\\ComponentRegistrar::register('module', '{vendor}_{name}', __DIR__);\n", encoding="utf-8")
    (base / "etc/module.xml").write_text(f'<?xml version="1.0"?>\n<config><module name="{vendor}_{name}"/></config>\n', encoding="utf-8")
    for rel, text in files.items():
        f = base / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")


MFTF_TEST = (
    XML_HEAD.format(root="tests")
    + '    <test name="AcmeStorefrontCheckoutTest">\n        <annotations>\n            <features value="Checkout"/>\n            <stories value="Place order"/>\n'
    '            <testCaseId value="MC-1234"/>\n            <severity value="CRITICAL"/>\n            <group value="acme"/>\n        </annotations>\n'
    '        <amOnPage url="{{AcmeCatalogPage.url}}" stepKey="open"/>\n        <amOnPage url="/checkout/cart" stepKey="cart"/>\n'
    '        <actionGroup ref="AcmeAddToCartActionGroup" stepKey="add"/>\n        <click selector="{{AcmeCatalogSection.addButton}}" stepKey="click"/>\n'
    '        <createData entity="AcmeProduct" stepKey="p"/>\n        <fillField userInput="{{AcmeProduct.name}}" selector="{{AcmeCatalogSection.search}}" stepKey="f"/>\n    </test>\n'
    '    <test name="NoIdTest">\n        <annotations>\n            <title value="No id"/>\n        </annotations>\n    </test>\n</tests>\n'
)
MFTF_PAGE = XML_HEAD.format(root="pages") + '    <page name="AcmeCatalogPage" url="/acme" area="storefront" module="Acme_Catalog">\n        <section name="AcmeCatalogSection"/>\n    </page>\n</pages>\n'
MFTF_SECTION = XML_HEAD.format(root="sections") + '    <section name="AcmeCatalogSection">\n        <element name="addButton" type="button" selector=".action.tocart"/>\n        <element name="search" type="input" selector="#search"/>\n    </section>\n</sections>\n'
MFTF_GROUP = XML_HEAD.format(root="actionGroups") + '    <actionGroup name="AcmeAddToCartActionGroup">\n        <click selector="{{AcmeCatalogSection.addButton}}" stepKey="c"/>\n    </actionGroup>\n</actionGroups>\n'
MFTF_DATA = XML_HEAD.format(root="entities") + '    <entity name="AcmeProduct" type="product">\n        <data key="name">Widget</data>\n    </entity>\n</entities>\n'


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> Path:
    root = build_fixture(tmp_path_factory.mktemp("mg2"))
    (root / "app/etc").mkdir(parents=True, exist_ok=True)
    (root / "app/etc/config.php").write_text(CONFIG_PHP, encoding="utf-8")
    _module(root, "Acme", "Off", {"etc/di.xml": XML_HEAD.format(root="config") + f'    <preference for="{IFACE}" type="Acme\\Off\\Model\\Hijack"/>\n</config>\n'})
    _module(root, "Acme", "Chain", {"etc/di.xml": XML_HEAD.format(root="config") + f'    <preference for="{REPO}" type="Acme\\Chain\\Model\\FastRepository"/>\n</config>\n'})
    mftf = root / "app/code/Acme/Catalog/Test/Mftf"
    for sub, text, name in (("Test", MFTF_TEST, "AcmeStorefrontCheckoutTest.xml"), ("Page", MFTF_PAGE, "AcmeCatalogPage.xml"), ("Section", MFTF_SECTION, "AcmeCatalogSection.xml"),
                            ("ActionGroup", MFTF_GROUP, "AcmeAddToCartActionGroup.xml"), ("Data", MFTF_DATA, "AcmeProductData.xml")):
        (mftf / sub).mkdir(parents=True, exist_ok=True)
        (mftf / sub / name).write_text(text, encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def ctx(shop):
    classes, files = _model(shop)
    return extract_magento_wiring(shop, "abcdef0123456789", classes, files)


def test_config_php_is_parsed_in_order_with_disabled_modules():
    assert parse_config_php(CONFIG_PHP) == {"Acme_Catalog": True, "Acme_Chain": True, "Acme_Off": False}
    assert parse_config_php("<?php return ['system' => []];") == {}


def test_config_php_sets_load_order_and_a_disabled_module_takes_no_part(ctx):
    assert ctx.module_order[:2] == ["Acme_Catalog", "Acme_Chain"] and "Acme_Off" in ctx.disabled_modules
    assert ctx.nodes["mg:module:Acme_Off"]["properties"]["enabled"] is False and ctx.nodes["mg:module:Acme_Catalog"]["properties"]["load_index"] == 0
    assert not any(e["dst"].endswith("Hijack") for e in edges(ctx, "prefers"))
    assert any(n["kind"] == "module_disabled" and "Acme_Off" in n["detail"] for n in ctx.notes)


def test_preference_chain_resolves_to_the_end_of_the_chain(ctx):
    resolved = [e for e in edges(ctx, "resolves_to") if e["src"] == f"php:{IFACE}"]
    assert resolved and resolved[0]["dst"] == "php:Acme\\Chain\\Model\\FastRepository"
    assert resolved[0]["props"]["chain"] == [IFACE, REPO, "Acme\\Chain\\Model\\FastRepository"] and resolved[0]["provenance"] == "INFERRED"
    assert any(e["dst"] == f"php:{REPO}" for e in edges(ctx, "prefers") if e["src"] == f"php:{IFACE}")  # the declared hop is still there


def test_mftf_graph_and_test_case_facts(ctx):
    test = ctx.nodes["mg:mftf:test:AcmeStorefrontCheckoutTest"]
    props = test["properties"]
    assert props["testCaseId"] == "MC-1234" and props["stories"] == ["Place order"] and props["severity"] == "CRITICAL" and props["groups"] == ["acme"]
    assert props["literal_urls"] == ["/checkout/cart"] and props["module"] == "Acme_Catalog"
    out = {(e["kind"], e["dst"]) for e in ctx.edges.values() if e["src"] == "mg:mftf:test:AcmeStorefrontCheckoutTest"}
    assert {("opens_page", "mg:mftf:page:AcmeCatalogPage"), ("uses_action_group", "mg:mftf:action_group:AcmeAddToCartActionGroup"),
            ("uses_section", "mg:mftf:section:AcmeCatalogSection"), ("uses_data", "mg:mftf:data:AcmeProduct"), ("tests_module", "mg:module:Acme_Catalog")} <= out
    assert ctx.nodes["mg:mftf:section:AcmeCatalogSection"]["properties"]["elements"]["addButton"] == ".action.tocart"
    assert ctx.nodes["mg:mftf:page:AcmeCatalogPage"]["properties"]["url"] == "/acme"
    facts = [f for f in ctx.facts if f["fact_type"] == "test_case"]
    assert [f["subject_key"] for f in facts] == ["MC-1234"] and facts[0]["evidence_span"].startswith("app/code/Acme/Catalog/Test/Mftf/Test/AcmeStorefrontCheckoutTest.xml:")
    assert any(n["kind"] == "mftf_test_without_testcaseid" and "NoIdTest" in n["detail"] for n in ctx.notes)


def test_requirement_naming_a_testcaseid_is_linked_to_the_mftf_test(kb_env, shop, tmp_path):
    from src.ingestion.pipeline import ingest_brd, ingest_repository
    from src.retrieval.tools import query_facts

    project = f"mftf_{uuid.uuid4().hex[:6]}"
    ingest_repository(project, str(shop), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    brd = tmp_path / "brd.md"
    brd.write_text("# 1 Checkout\nREQ-CHK-001 The storefront shall let a customer place an order from the cart (acceptance test MC-1234).\nREQ-CHK-002 The storefront shall show a banner.\n", encoding="utf-8")
    ingest_brd(project, brd, "v1", skip_embeddings=True, settings=kb_env)
    url = kb_env.database_url
    link = rows(url, "SELECT * FROM trace_links WHERE project_id = %s AND origin = 'marker' AND link_type = 'verified_by'", project)
    assert len(link) == 1 and link[0]["src_key"] == "REQ-CHK-001" and link[0]["dst_key"].endswith("Test/Mftf/Test/AcmeStorefrontCheckoutTest.xml")
    assert "testCaseId=MC-1234" in link[0]["evidence_span"]
    status = {r["req_uid"]: r["status"] for r in rows(url, "SELECT req_uid, status FROM requirements WHERE project_id = %s", project)}
    assert status["REQ-CHK-001"] == "tested" and status["REQ-CHK-002"] != "tested"
    assert query_facts(project, "summary")["counts"] is not None
