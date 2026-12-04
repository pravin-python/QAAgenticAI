from __future__ import annotations

"""
Two fixes for "the answer is incomplete / thrown away":
  * `customizations` lists EVERYTHING that touches an area (the agent used to describe eight files out of hundreds);
  * `salvage_answer` keeps the verified lines of a draft that had one unverifiable citation (the whole answer used to be replaced
    by "No evidence found" because of a single wrong path).
"""

import uuid

import pytest

from src.retrieval.citation_verifier import CitationCheckReport
from src.retrieval.customizations import customizations, expand_topic
from src.retrieval.grounding import PARTIAL, salvage_answer, salvage_enabled
from tests.magento_fixture import build_fixture


# ----------------------------------------------------------------------------------------------------------------------
# salvage
# ----------------------------------------------------------------------------------------------------------------------
GOOD_A = "app/design/frontend/Wpro/wpro_child/Magento_Checkout/layout/checkout_index_index.xml:1-452@aad271a415"
GOOD_B = "app/code/Dolphin/Checkout/etc/di.xml:1-6@aad271a415"
BAD = "app/code/Scommerce/BreezeTrackingBase/view/frontend/layout/checkout_index_index.xml:1-27@aad271a415"

DRAFT = f"""Checkout par ye customizations hain:

- Theme layout override [{GOOD_A}] checkout steps ko reorder karta hai.
- Dolphin plugin LayoutProcessor ko extend karta hai [{GOOD_B}].
- Scommerce tracking script checkout par load hoti hai [{BAD}].
- Teen aur modules observers lagate hain."""


def _report(valid, invalid):
    return CitationCheckReport(found_citations=valid + invalid, valid_citations=valid, invalid_citations=[f"{b} (not_retrieved)" for b in invalid], passed=not invalid)


def test_one_bad_citation_removes_its_line_not_the_whole_answer():
    out = salvage_answer(DRAFT, _report([GOOD_A, GOOD_B], [BAD]))
    assert out and out.startswith("> **Partial answer.**") and "1 line(s) were removed" in out
    body = out.split("\n\n", 1)[1]
    assert GOOD_A in body and GOOD_B in body and BAD not in body and "Scommerce tracking script" not in body
    assert "Teen aur modules" in body  # lines without any citation were never the problem


def test_nothing_is_salvaged_when_no_valid_citation_would_remain():
    assert salvage_answer(f"- only claim [{BAD}]", _report([], [BAD])) is None
    assert salvage_answer(f"- one [{GOOD_A}]\n- two [{BAD}]\n- three [{BAD}]\n- four [{BAD}]", _report([GOOD_A], [BAD])) is None  # less than half survives
    assert salvage_answer(DRAFT, _report([GOOD_A], [])) is None  # nothing to remove


def test_the_salvaged_text_passes_the_same_verifier(tmp_path):
    from src.retrieval.citation_verifier import verify_answer_citations
    from src.retrieval.evidence import EvidenceLedger

    ledger = EvidenceLedger()
    ledger.add_citation_string(GOOD_A)
    ledger.add_citation_string(GOOD_B)
    first = verify_answer_citations(DRAFT, ledger=ledger)
    assert not first.passed and any("Scommerce" in c for c in first.invalid_citations)
    out = salvage_answer(DRAFT, first)
    assert out and verify_answer_citations(out, ledger=ledger).passed


def test_salvage_is_off_under_the_production_profile_and_by_its_switch():
    class S:
        answer_profile = "default"
        salvage_partial_answers = True

    assert salvage_enabled(S())
    S.salvage_partial_answers = False
    assert not salvage_enabled(S())
    S.salvage_partial_answers, S.answer_profile = True, "production"
    assert not salvage_enabled(S())
    assert PARTIAL == "partial"


# ----------------------------------------------------------------------------------------------------------------------
# customizations
# ----------------------------------------------------------------------------------------------------------------------
def test_topic_expansion_knows_areas_and_keeps_literal_fragments():
    kws, areas = expand_topic("product page")
    assert areas == ["product page"] and "catalog_product_view" in kws
    kws, areas = expand_topic("checkout, Magento_Catalog;  catalog_product_view")
    assert areas == ["checkout"] and kws[:3] == ["checkout", "Magento_Catalog", "catalog_product_view"]
    assert expand_topic("  ,; ") == ([], [])


@pytest.fixture
def shop(kb_env, tmp_path):
    from src.ingestion.pipeline import ingest_repository

    source = build_fixture(tmp_path / "shop", with_composer=True)
    backup = source / "app" / "code" / "Acme" / ".Checkout" / "view" / "frontend" / "layout"
    backup.mkdir(parents=True)
    (backup / "checkout_index_index.xml").write_text('<page><body><block class="Acme\\Checkout\\Block\\Old" name="old"/></body></page>', encoding="utf-8")
    project = f"cz_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    return project


def test_customizations_lists_files_and_wiring_for_an_area(shop):
    res = customizations.__wrapped__(shop, "checkout")
    assert "error" not in res and res["totals"]["files"] >= 1 and res["matched_areas"] == ["checkout"]
    places = {g["where"] for g in res["file_groups"]}
    assert "app/code/Acme/Checkout" in places
    plugins = [w for w in res["wiring"] if w["kind"].startswith("plugin_")]
    assert any(w["evidence_span"].startswith("app/code/Acme/Checkout/etc/di.xml:") and w["origin"] == "app/code module" for w in plugins)
    assert res["totals"]["wiring_by_kind"] and res["next_step"]


def test_backup_copies_are_counted_but_not_listed(shop):
    res = customizations.__wrapped__(shop, "checkout")
    listed = [f for g in res["file_groups"] for f in g["files"]]
    assert not any("/.Checkout/" in f for f in listed) and not any("/.Checkout" in g["where"] for g in res["file_groups"])
    assert res["totals"]["backup_copy_files_ignored"] >= 1


def test_wiring_spans_reach_the_ledger_so_the_agent_may_cite_them(shop):
    from src.retrieval.evidence import clear_ledger, start_ledger

    ledger = start_ledger()
    try:
        res = customizations.__wrapped__(shop, "checkout")
        cited = [w["evidence_span"] for w in res["wiring"] if w["evidence_span"]]
        assert cited and all(ledger.covers_code(s.split(":")[0], int(s.split(":")[1].split("@")[0].split("-")[0]), int(s.split(":")[1].split("@")[0].split("-")[-1])) for s in cited[:5])
    finally:
        clear_ledger()


def test_unknown_topic_and_project_are_reported_plainly(shop):
    assert "error" in customizations.__wrapped__(shop, "  ")
    assert "No active snapshot" in customizations.__wrapped__("no_such_project", "checkout")["error"]
    assert customizations.__wrapped__(shop, "zzz_nothing_matches_this")["totals"]["files"] == 0
