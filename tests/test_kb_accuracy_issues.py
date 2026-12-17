"""Offline tests for the 18-issue accuracy fixes: leftover / disabled code, wiring lists and lint, reranker refusals, answer checks,
answer footer, retired-model fallback and the refusal message. No database, no network, no model."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src.ingestion import magento_lint as ml
from src.retrieval import path_state as ps
from src.retrieval.answer_checks import check_reason, listed_count_mismatches, search_only_list_footer
from src.retrieval.evidence import EvidenceLedger
from src.retrieval.grounding import ABSTAIN_TEXT, WITHHELD_TEXT, abstention_answer, is_abstention
from src.retrieval.citation_verifier import CitationCheckReport


# ----------------------------------------------------------------------------------------------------------------------
# path state (issues 3, 4)
# ----------------------------------------------------------------------------------------------------------------------
def test_inactive_paths_cover_dot_old_backup_and_renamed_vendor_copies():
    assert ps.is_inactive_path("app/code/Dolphin/.ProductInquiry/Controller/Save.php")
    assert ps.is_inactive_path("app/code/Bss/CustomOptionAbsolutePriceQuantity/old/Model/X.php")
    assert ps.is_inactive_path("app/design/frontend/V/t/view---/x.phtml")
    assert ps.is_inactive_path("vendor/tric---/module-economic/etc/di.xml")
    assert not ps.is_inactive_path("vendor/magento/module-x/.github/workflow.yml")  # vendor dot dirs are tooling
    assert not ps.is_inactive_path("app/code/Dolphin/ProductInquiry/Controller/Save.php")
    assert not ps.is_inactive_path("lib/web/old/x.js")  # only application code / vendor copies
    assert ps.is_inactive_path("var/view_preprocessed/pub/static/frontend/Mgs/mgsblank/en_GB/MGS_Brand/css/mgs_brand.less")
    assert ps.is_inactive_path("pub/static/frontend/Magento/luma/en_US/styles.css")
    assert ps.is_inactive_path("generated/code/Magento/Catalog/Model/ProductFactory.php")


def test_generic_demote_reason_pushes_tests_admin_and_inactive_themes_down_unless_asked():
    hs = importlib.import_module("src.retrieval.hybrid_search")
    roots = {"app/code/Acme/Off": {"module": "Acme_Off", "enabled": False}}
    active = {"vendor/child", "vendor/parent", "magento/blank"}
    assert hs._demote_reason("dev/tests/integration/SearchTest.php", "homepage search", roots, active) == "test_code"
    assert hs._demote_reason("app/code/Acme/Mod/view/adminhtml/templates/x.phtml", "homepage search", roots, active) == "admin_code"
    assert hs._demote_reason("app/design/frontend/Other/theme/templates/x.phtml", "homepage search", roots, active) == "inactive_theme:Other/theme"
    assert hs._demote_reason("app/code/Acme/Off/Model/X.php", "homepage search", roots, active) == "disabled_module:Acme_Off"
    assert hs._demote_reason("app/design/frontend/Vendor/parent/templates/x.phtml", "homepage search", roots, active) is None
    assert hs._demote_reason("app/code/Acme/Mod/view/frontend/templates/x.phtml", "homepage search", roots, active) is None
    # Explicit query intent keeps matching test / admin / disabled code un-demoted.
    assert hs._demote_reason("dev/tests/integration/SearchTest.php", "integration test for search", roots, active) is None
    assert hs._demote_reason("app/code/Acme/Mod/view/adminhtml/templates/x.phtml", "admin system config", roots, active) is None


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *_a, **_k):
        pass

    def fetchall(self):
        return self.rows


def test_module_roots_use_the_live_module_xml_when_the_stored_root_is_a_leftover_copy():
    ps.clear_cache()
    rows = [{"name": "Bss_Opt", "source_path": "app/code/Bss/Opt/etc/module.xml",
             "properties": {"root": "app/code/Bss/Opt/old", "enabled": False}}]
    roots = ps.module_roots(_Cur(rows), "p", 1)
    assert ps.disabled_module_for("app/code/Bss/Opt/Model/A.php", roots) == "Bss_Opt"
    assert ps.unit_state("app/code/Bss/Opt/Model/A.php", roots) == {"module_enabled": False, "disabled_module": "Bss_Opt"}
    assert ps.unit_state("app/code/Bss/Opt/old/Model/A.php", roots)["inactive_path"] is True
    assert ps.path_of("app/code/A/B/etc/di.xml:12@abc1234567") == "app/code/A/B/etc/di.xml"
    ps.clear_cache()


def test_graph_results_drop_leftover_rows_unless_the_target_names_them():
    tools = importlib.import_module("src.retrieval.tools")
    res = {"callers": [{"source_path": "app/code/D/.P/a.php"}, {"source_path": "app/code/D/P/a.php"}],
           "events": [{"evidence_span": "app/code/D/old/etc/events.xml:3@abc1234567"}]}
    out = tools._drop_inactive_rows(dict(res))
    assert len(out["callers"]) == 1 and out["events"] == [] and out["excluded_inactive"]["rows"] == 2
    assert tools._drop_inactive_rows(dict(res), keep=True)["callers"] == res["callers"]
    assert set(tools.LIST_OPERATIONS) >= {"list_events", "list_cron", "list_plugins"}


# ----------------------------------------------------------------------------------------------------------------------
# wiring lists (issues 1, 9)
# ----------------------------------------------------------------------------------------------------------------------
def test_wiring_list_prefix_filter_and_computed_scope_line():
    wl = importlib.import_module("src.retrieval.wiring_lists")
    keyed, words = wl.parse_filter("prefix:checkout_ scope:frontend")
    assert wl._matches({"event": "checkout_cart_add", "scope": "frontend"}, keyed, words)
    assert not wl._matches({"event": "sales_order_save", "scope": "frontend"}, keyed, words)
    keyed, words = wl.parse_filter("prefix:Dolphin_")
    assert wl._matches({"plugin": "x", "module": "Dolphin_Checkout"}, keyed, words)
    line = wl.scope_label(["custom_module"], leftovers=2, disabled_rows=0, disabled_modules=30)
    assert line.startswith("scope: app/code + app/design") and "vendor/magento core NOT indexed" in line and "30 disabled modules" in line
    assert "third-party" in wl.scope_label(["custom_module", "paid_plugin"])


# ----------------------------------------------------------------------------------------------------------------------
# lint (issue 6)
# ----------------------------------------------------------------------------------------------------------------------
def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _module(root: Path, base: str, name: str) -> None:
    _w(root, f"{base}/etc/module.xml", f'<config><module name="{name}"/></config>')


@pytest.fixture()
def lint_repo(tmp_path: Path) -> Path:
    r = tmp_path
    _w(r, "app/etc/config.php", "<?php return ['modules' => ['V_A' => 1, 'V_B' => 1, 'V_Off' => 0, 'Magento_Pay' => 1]];")
    _module(r, "app/code/V/A", "V_A")
    _module(r, "app/code/V/B", "V_B")
    _module(r, "app/code/V/Off", "V_Off")
    _module(r, "vendor/magento/module-pay", "Magento_Pay")
    _module(r, "app/code/V/.Copy", "V_Copy")  # leftover copy: never linted
    _w(r, "app/code/V/A/etc/crontab.xml", '<config><group id="default">'
       '<job name="dup_job" instance="V\\A\\Cron\\Run" method="run"><schedule>* * * * *</schedule></job>'
       '<job name="no_sched" instance="V\\A\\Cron\\X" method="run"/>'
       '<job name="admin_sched" instance="V\\A\\Cron\\Y" method="run"/></group></config>')
    _w(r, "app/code/V/A/Model/Backend/Cron.php", "<?php const P = 'crontab/default/jobs/admin_sched/schedule/cron_expr';")
    _w(r, "app/code/V/B/etc/crontab.xml", '<config><group id="default"><job name="dup_job" instance="V\\B\\Cron\\Run" method="go">'
       '<schedule>0 * * * *</schedule></job></group></config>')
    _w(r, "app/code/V/Off/etc/crontab.xml", '<config><group id="default"><job name="dup_job" instance="V\\Off\\C" method="r"/></group></config>')
    _w(r, "app/code/V/.Copy/etc/crontab.xml", '<config><group id="default"><job name="dup_job" instance="V\\C\\C" method="r"/></group></config>')
    _w(r, "app/code/V/B/etc/adminhtml/routes.xml", '<config><router id="admin"><route id="b" frontName="b"><module name="V_a"/></route></router></config>')
    _w(r, "vendor/magento/module-pay/etc/di.xml", '<config><type name="Magento\\Quote\\Model\\QuoteManagement">'
       '<plugin name="validate_po" type="Magento\\Pay\\Plugin\\ValidatePo"/></type></config>')
    _w(r, "app/code/V/A/etc/di.xml", '<config><type name="\\Magento\\Quote\\Model\\QuoteManagement">'
       '<plugin name="validate_po" type="V\\A\\Plugin\\ValidatePo"/></type>'
       '<type name="Magento\\Checkout\\Block\\Lp"><plugin name="lp" type="V\\A\\Plugin\\Lp"/></type></config>')
    _w(r, "app/code/V/A/Plugin/ValidatePo.php", """<?php
namespace V\\A\\Plugin;
class ValidatePo {
    public function beforeSubmit($subject, $quote, array $orderData = []): void {
        $payment = $quote->getPayment();
        if ($payment->getMethod() === 'po' && empty($payment->getPoNumber())) {
            return;
            //throw new \\Exception('PO number required');
        }
    }
}
""")
    _w(r, "app/code/V/A/Plugin/Lp.php", """<?php
namespace V\\A\\Plugin;
class Lp {
    public function afterProcess($subject, array $jsLayout) {
        $jsLayout['components']
            ['checkout']['x'] = true;
        return $jsLayout;
    }
}
""")
    return r


def test_lint_finds_the_known_defect_kinds_and_skips_leftovers_and_disabled_modules(lint_repo: Path):
    res = ml.lint_repo(lint_repo)
    by_rule = res["by_rule"]
    assert by_rule.get("lint.cron_duplicate_name") == 2  # V_A + V_B; the disabled module and the dot copy are not loaded
    dup = [f for f in res["findings"] if f.rule_id == "lint.cron_duplicate_name"]
    assert {f.path for f in dup} == {"app/code/V/A/etc/crontab.xml", "app/code/V/B/etc/crontab.xml"}
    nosched = [f for f in res["findings"] if f.rule_id == "lint.cron_no_schedule"]
    assert [f.detail["job"] for f in nosched] == ["no_sched"]
    admin = [f for f in res["findings"] if f.rule_id == "lint.cron_admin_scheduled"]
    assert admin and admin[0].severity == "info" and "Model/Backend/Cron.php:1" in admin[0].message
    case = [f for f in res["findings"] if f.rule_id == "lint.module_name_case"]
    assert case and case[0].detail == {"written": "V_a", "declared": "V_A"}
    coll = [f for f in res["findings"] if f.rule_id == "lint.plugin_name_collision"]
    assert len(coll) == 1 and coll[0].severity == "error" and "REPLACES" in coll[0].message  # raised to error: the replacement is a no-op
    noop = [f for f in res["findings"] if f.rule_id == "lint.plugin_noop"]
    assert [f.detail["method"] for f in noop] == ["beforeSubmit"]  # afterProcess writes $jsLayout[...]: not a no-op
    assert noop[0].line == 4 and noop[0].severity == "error"


def test_lint_reports_a_module_declared_twice(lint_repo: Path):
    _module(lint_repo, "vendor/v/module-a", "V_A")
    res = ml.lint_repo(lint_repo)
    dups = [f for f in res["findings"] if f.rule_id == "lint.module_duplicate"]
    assert {f.path for f in dups} == {"app/code/V/A/etc/module.xml", "vendor/v/module-a/etc/module.xml"}


@pytest.mark.parametrize(
    "php,expected",
    [
        ("function afterGet($s, $result) { return $result; }", ["afterGet"]),
        ("function afterGet($s, $result) { $result['x'] = 1; return $result; }", []),
        ("function aroundRun($s, callable $proceed, $a, $b) { return $proceed($a, $b); }", ["aroundRun"]),
        ("function aroundRun($s, callable $proceed, $a) { $this->log->info('x'); return $proceed($a); }", []),
        ("function beforeSave($s, $x) { return [$x . 'y']; }", []),
        ("function beforeSave($s, $x) { if (!$x) { throw new \\Exception('no'); } }", []),
        ("function beforeSave($s, $x) { $s->setFlag(true); }", []),
    ],
)
def test_interceptor_noop_detection_is_conservative(php, expected):
    assert [n["method"] for n in ml.interceptor_noops("<?php class P { public " + php + " }")] == expected


def test_lint_fact_rows_cite_the_line():
    f = ml.LintFinding("lint.cron_no_schedule", "warning", "m", "app/code/V/A/etc/crontab.xml", 7, {"job": "x"})
    row = ml.fact_rows("p", 3, "abcdef1234567890", [f])[0]
    assert row["fact_type"] == "lint_finding" and row["evidence_span"] == "app/code/V/A/etc/crontab.xml:7-7@abcdef1234"


# ----------------------------------------------------------------------------------------------------------------------
# reranker (issue 12)
# ----------------------------------------------------------------------------------------------------------------------
def test_reranker_remembers_refused_passages_and_skips_only_them(monkeypatch):
    from src.providers import reranker as R

    R._REFUSED.clear()
    R._HEADERLESS.clear()
    calls = []

    class Resp:
        def __init__(self, code, js=None):
            self.status_code, self._js, self.text = code, js or {}, "refused"

        def json(self):
            return self._js

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("x", request=None, response=None)

    def post(self, url, headers=None, json=None):
        texts = [p["text"] for p in json["passages"]]
        calls.append(len(texts))
        if any("BAD" in t for t in texts):
            return Resp(422)
        return Resp(200, {"rankings": [{"index": i, "logit": float(len(t))} for i, t in enumerate(texts)]})

    monkeypatch.setattr(httpx.Client, "post", post)
    rr = R.NvidiaNimReranker("nvidia", "m", "http://x", "k")
    passages = ["h\nok one", "h\nBAD body", "h\nok three long"]
    first = rr.rerank("q", passages, top_k=5)
    first_calls = len(calls)
    calls.clear()
    second = rr.rerank("q", passages, top_k=5)
    assert sorted(i.index for i in first) == sorted(i.index for i in second) == [0, 2]
    assert first_calls > 1 and calls == [2]  # the refused passage is not re-sent, the others are still reranked
    assert rr.last_stats["skipped_cached"] == 1
    R._REFUSED.clear()


# ----------------------------------------------------------------------------------------------------------------------
# answer checks and finishing (issues 8, 14, 16, 17)
# ----------------------------------------------------------------------------------------------------------------------
def test_stated_total_must_match_the_listed_rows():
    bad = "There are 5 observers:\n- a\n- b\n- c\n"
    table = "The module has 4 cron jobs:\n\n| Job | When |\n|---|---|\n| a | x |\n| b | y |\n| c | z |\n"
    assert listed_count_mismatches(bad) == [(5, 3, "5 observers")]
    assert listed_count_mismatches(table) == [(4, 3, "4 cron jobs")]
    assert listed_count_mismatches("Top 10 of 27 observers:\n- a\n- b\n") == []
    assert listed_count_mismatches("There are 3 observers:\n- a\n- b\n- c\n") == []
    assert check_reason("what does it do", bad, ["search"], set()) == "count_mismatch"


def test_search_only_list_is_labelled_partial():
    note = search_only_list_footer("list all observers of checkout", ["search", "read_source"], 6)
    assert note and "partial: built from 6 search passages" in note
    assert search_only_list_footer("list all observers", ["query_facts"], 6) is None


def test_finish_answer_dedupes_citations_labels_budget_cuts_and_prints_the_footer(monkeypatch):
    from qa_agent import answer_finish as af

    ledger = EvidenceLedger()
    ledger.note_budget_exhausted("tech_lead_specialist_agent")
    monkeypatch.setenv("ANSWER_FOOTER", "1")
    text, info = af.finish_answer(
        "It runs [a.php:1-5@abc1234567] [a.php:1-5@abc1234567], see [b.php:2-3@abc1234567].",
        ledger=ledger, provider="nvidia", model="m1", mode="single", project_id=None, settings=SimpleNamespace(database_url=""),
    )
    assert text.count("[a.php:1-5@abc1234567]") == 1 and "[b.php:2-3@abc1234567]" in text
    assert "partial:" in text and "tech_lead_specialist_agent" in text and info["budget_exhausted"]
    assert "provider: nvidia · model: m1 · mode: single" in text and "scope:" in text
    monkeypatch.setenv("ANSWER_FOOTER", "0")
    text2, _ = af.finish_answer("x", ledger=EvidenceLedger(), provider="p", model="m", mode="team", project_id=None,
                                settings=SimpleNamespace(database_url=""))
    assert text2 == "x"


def test_budget_cut_is_recorded_on_the_ledger():
    from qa_agent.team.budget import ToolBudget
    from src.retrieval.evidence import clear_ledger, start_ledger

    ledger = start_ledger()
    try:
        b = ToolBudget(1)
        ctx = SimpleNamespace(invocation_id="i1", agent_name="qa_knowledge_agent")
        tool = SimpleNamespace(name="search")
        assert b.before_tool(tool, {}, ctx) is None
        assert b.before_tool(tool, {}, ctx)["error"].startswith("TOOL BUDGET EXHAUSTED")
        assert ledger.budget_exhausted == ["qa_knowledge_agent"]
    finally:
        clear_ledger()


def test_retired_model_falls_back_to_the_next_listed_one_and_other_errors_still_raise(monkeypatch):
    from google.adk.models.lite_llm import LiteLlm
    from src.providers import model_fallback as mf

    mf.reset()
    seen = []

    class Gone(Exception):
        status_code = 410

    class Busy(Exception):
        status_code = 429

    async def fake(self, req, stream=False):
        seen.append(req.model)
        if req.model.endswith("old"):
            raise Gone("410 Gone: this model reached end of life")
        if req.model.endswith("busy"):
            raise Busy("rate limited")
        yield f"ok:{req.model}"

    monkeypatch.setattr(LiteLlm, "generate_content_async", fake)

    async def collect(llm):
        return [r async for r in llm.generate_content_async(SimpleNamespace(model=None))]

    llm = mf.fallback_lite_llm(["openai/new"], model="openai/old", api_key="k")
    assert asyncio.run(collect(llm)) == ["ok:openai/new"] and asyncio.run(collect(llm)) == ["ok:openai/new"]
    assert seen == ["openai/old", "openai/new", "openai/new"] and mf.model_used("old") == "openai/new"
    with pytest.raises(Busy):
        asyncio.run(collect(mf.fallback_lite_llm(["openai/new"], model="openai/busy", api_key="k")))
    assert mf.is_gone_error(Exception("HTTP 404: Function 'abc' not found for account")) is True
    assert mf.is_gone_error(Exception("HTTP 404 page")) is False
    mf.reset()


# ----------------------------------------------------------------------------------------------------------------------
# refusal message (issue 10)
# ----------------------------------------------------------------------------------------------------------------------
def test_refusal_says_what_happened():
    rep = CitationCheckReport(found_citations=["src/x.php:1-9@abc1234567"], invalid_citations=["src/x.php:1-9@abc1234567"], passed=False)
    empty = abstention_answer("invalid_citations", rep, EvidenceLedger(), "how many observers are there")
    assert empty.startswith(ABSTAIN_TEXT)  # nothing was retrieved: "no evidence found" is true
    ledger = EvidenceLedger()
    ledger.add_code("src/y.php", 1, 20, "abc1234567")
    ledger.note_search("observers")
    text = abstention_answer("invalid_citations", rep, ledger, "how many observers are there")
    assert text.startswith(WITHHELD_TEXT) and "not retrieved" in text and "structured query" in text and is_abstention(text)


def test_enumeration_questions_get_a_wider_search_pool():
    hs = importlib.import_module("src.retrieval.hybrid_search")
    assert hs.ENUM_CANDIDATE_POOL > hs.CANDIDATE_POOL >= 50
    assert hs._query_names_inactive("what is in the old folder") and not hs._query_names_inactive("checkout observers")


# ----------------------------------------------------------------------------------------------------------------------
# found by the live base-vs-new comparison (2026-12-09)
# ----------------------------------------------------------------------------------------------------------------------
def test_module_state_follows_config_php_and_reports_graph_only_names_apart():
    wl = importlib.import_module("src.retrieval.wiring_lists")
    nodes = [
        {"name": "Dolphin_ProductInquiry", "source_path": "app/code/Dolphin/.ProductInquiry/etc/module.xml", "line_start": 3,
         "properties": {"root": "app/code/Dolphin/ProductInquiry", "enabled": True}},
        {"name": "Magefan_FacebookPixel", "source_path": "app/code/Magefan/.FacebookPixel/etc/module.xml", "line_start": 3,
         "properties": {"root": "app/code/Magefan/.FacebookPixel"}},
        {"name": "MSP_ReCaptcha", "source_path": None, "line_start": None, "properties": {}},
        {"name": "Wyomind_Custom", "source_path": "app/code/Wyomind/Mass/Sample/Custom/etc/module.xml", "line_start": 3,
         "properties": {"root": "app/code/Wyomind/Mass/Sample/Custom"}},
        {"name": "Bss_Core", "source_path": "app/code/Bss/Core/etc/module.xml", "line_start": 3, "properties": {}},
    ]
    cfg = {"commit": "abc1234567", "modules": {"Dolphin_ProductInquiry": {"enabled": True, "line": 10},
                                               "Bss_Core": {"enabled": False, "line": 11},
                                               "TRIC_Info": {"enabled": True, "line": 12}}}
    out = wl._modules_list(_Cur(nodes), "p", 1, cfg, {}, [], [])
    rows = {r["module"]: r for r in out["items"]}
    assert set(rows) == {"Dolphin_ProductInquiry", "Bss_Core", "TRIC_Info"} and out["count"] == 3
    assert rows["Dolphin_ProductInquiry"]["path"] == "app/code/Dolphin/ProductInquiry/etc/module.xml"
    assert rows["Bss_Core"]["state"] == "disabled" and rows["Bss_Core"]["citation"] == "app/etc/config.php:11-11@abc1234567"
    assert rows["TRIC_Info"] == {**rows["TRIC_Info"], "state": "enabled", "tier": "not_indexed", "code_indexed": False}
    why = {x["module"]: x["reason"] for x in out["not_installed"]["items"]}
    assert why["Magefan_FacebookPixel"].startswith("hidden") and why["MSP_ReCaptcha"].startswith("no code")
    assert "does not register" in why["Wyomind_Custom"]


@pytest.mark.parametrize("line, expected", [
    ("**MageWorx** (33): " + ", ".join(f"MageWorx_M{i}" for i in range(35)), [(33, 35, "MageWorx")]),
    ("- **Bss** (4): Bss_A, Bss_B, Bss_C", [(4, 3, "Bss")]),
    ("**Amasty** (3): Amasty_A, Amasty_B, Amasty_C", []),
    ("Payment methods (3): Stripe, PayPal and Check / Money order", []),
    ("**Fixes** (2): one fix that changes a, b and c in checkout", []),
    ("Top vendors (5): A, B, C, and more", []),
])
def test_inline_group_counts_must_match_their_members(line, expected):
    assert listed_count_mismatches(line) == expected


def test_cli_answer_panel_keeps_citation_brackets():
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.panel import Panel

    src = Path("src/cli_qa.py").read_text(encoding="utf-8")
    assert 'Panel(Markdown(result["answer"]), title=escape(title))' in src
    con = Console(width=200, record=True)
    con.print(Panel(Markdown("Stripe is on [vendor/x/etc/config.xml:1-9@abc1234567]."), title="t"))
    assert "[vendor/x/etc/config.xml:1-9@abc1234567]" in con.export_text()
