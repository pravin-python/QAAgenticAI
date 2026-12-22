"""Offline tests of test-generation stage 2 (Explorer): the template scanner, locator matching, the UI-map code checks,
the `ui_scan` tool and the explorer's repair / revision flow. No database, no network, no model, no git commits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.qa_gen.agentic import explorer as ex
from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.explore_checks import issues_for_revision, locator_kind, scope_to, validate_ui_map
from src.qa_gen.agentic.explore_stage import map_from_output, run_explore
from src.qa_gen.agentic.models import ContextBrief, ExplorerOutput, Requirement
from src.qa_gen.agentic.ui_scan import match_locator, parse_locator, scan_text
from src.retrieval.evidence import EvidenceLedger, clear_ledger, start_ledger

C = "abc1234567"
MOD = "app/code/Acme/Brand/view/frontend/templates/search.phtml"
LIVE = "app/design/frontend/V/child/Acme_Brand/templates/search.phtml"
LIST = "app/design/frontend/V/child/Acme_Brand/templates/list.phtml"

SEARCH = """<?php $p = $this->getRequest()->getParams(); ?>
<div class="search">
    <form id="brand_form" action="" method="get">
        <input id="brand_q" type="text" name="keyword" placeholder="<?php echo __('Search brand here...'); ?>"/>
        <button type="submit" title="<?php echo $block->escapeHtml(__('Search')) ?>" class="action search">
            <span><?php echo __('Search'); ?></span>
        </button>
        <?php if (isset($p['keyword']) || isset($p['char'])): ?>
            <button type="button" class="action reset"><span><?php echo __('Reset'); ?></span></button>
        <?php endif; ?>
    </form>
</div>
"""

LIST_T = """<ul class="letters">
    <?php foreach (range('A', 'Z') as $c): ?>
        <li class="<?php if ($c == $cur): ?>active<?php endif; ?>"><a href="<?= $url . $c ?>"><?php echo $c; ?></a></li>
    <?php endforeach; ?>
</ul>
<?php if ($collection->count()): ?>
    <ul class="brand-list">
        <li class="item"><h4 class="brand-title"><a href="<?= $b->getUrl() ?>"><?= $b->getName() ?></a></h4>
            <?php if ($this->getConfig('list/show_count')) { ?>
                <div class="count">n</div>
            <?php } ?>
        </li>
    </ul>
<?php else: ?>
    <div class="message warning"><div><?php echo __('Have no brands.') ?></div></div>
<?php endif; ?>
<div id="popup" style="display: none"><a class="close">Close</a></div>
"""


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> RepoAtCommit:
    """Module Acme_Brand with a search template; the live theme V/child has its own copy (two lines lower) and a list page."""
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs

    _w(tmp_path, "app/code/Acme/Brand/registration.php",
       "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Brand', __DIR__);\n")
    _w(tmp_path, "app/etc/config.php", "<?php\nreturn ['modules' => [\n'Acme_Brand' => 1,\n]];\n")
    _w(tmp_path, MOD, SEARCH)
    _w(tmp_path, "app/design/frontend/V/child/theme.xml", "<theme><title>c</title></theme>\n")
    _w(tmp_path, LIVE, "<?php /* theme copy */ ?>\n\n" + SEARCH)
    _w(tmp_path, LIST, LIST_T)
    th._themes.cache_clear()
    _module_dirs.cache_clear()
    return RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def _brief(reqs=None, theme="V/child") -> ContextBrief:
    reqs = reqs or [
        Requirement(id="R1", text="the brand search box filters brands", task_quote="filters", pages=["/brands"], code=[f"{LIVE}:5-6@{C}"]),
        Requirement(id="R2", text="Reset clears the filter", task_quote="Reset", pages=["/brands"], code=[f"{LIVE}:10-12@{C}"]),
    ]
    return ContextBrief(run_id="r", project="p", mode="task", task="t", url="https://shop.test/", kb={"theme": theme, "commit": C},
                        stage={}, requirements=reqs, candidate_urls=["/brands"])


def _els(text: str, path: str = "x.phtml"):
    return scan_text(text, path)


# ----------------------------------------------------------------------------------------------------------------------
# scanner
# ----------------------------------------------------------------------------------------------------------------------
def test_scanner_reads_translated_text_conditions_forms_and_hidden_parents():
    els = {(e["tag"], e["line"]): e for e in _els(SEARCH)}
    field = els[("input", 4)]
    assert field["id"] == "brand_q" and field["name"] == "keyword" and field["placeholder"] == "Search brand here..."
    assert field["form"] == "#brand_form"
    search = els[("button", 5)]
    assert search["text"] == "Search" and search["title"] == "Search" and "shown_when" not in search
    reset = els[("button", 9)]
    assert reset["text"] == "Reset" and reset["shown_when"] == ["if isset($p['keyword']) || isset($p['char'])"]
    assert "page.getByRole('button', { name: 'Reset' })" in [o["playwright"] for o in reset["locators"]]

    lst = {(e["tag"], e["line"]): e for e in _els(LIST_T)}
    assert not any("active" in e["classes"] for e in lst.values())  # `active` is added only under a condition
    assert lst[("a", 3)].get("text_computed") and "shown_when" not in lst[("a", 3)]  # a loop is not a condition
    assert lst[("div", 10)]["shown_when"] == ["if $collection->count()", "if $this->getConfig('list/show_count')"]
    assert lst[("div", 15)]["shown_when"] == ["not (if $collection->count())"] and lst[("div", 15)]["text"] == "Have no brands."
    assert lst[("div", 17)]["hidden_initially"] and lst[("a", 17)]["inside_hidden"]


def test_locators_are_ranked_test_id_id_name_aria_role_placeholder_text_class():
    el = _els('<form id="f"><input data-testid="q" id="q" name="q" aria-label="Find" placeholder="Find" class="query-box"/></form>')[1]
    assert [o["kind"] for o in el["locators"]] == ["testid", "id", "name", "aria-label", "role", "placeholder", "css"]
    assert el["locators"][0]["playwright"] == "page.getByTestId('q')"


def test_locator_strings_are_parsed_and_matched_with_scopes():
    els = _els(SEARCH)
    assert parse_locator("page.locator('#brand_form').getByRole('button', { name: 'Search' })")[1] == \
        {"call": "getByRole", "arg": "button", "name": "Search", "exact": False}
    assert [e["line"] for e in match_locator("page.getByRole('button', { name: 'Search' })", els)["matches"]] == [5]
    scoped = match_locator("page.locator('#brand_form').getByRole('button', { name: 'Search' })", els)
    assert scoped["scoped"] and [e["line"] for e in scoped["matches"]] == [5]
    assert [e["line"] for e in match_locator("page.locator('#brand_form button[type=\"submit\"]')", els)["matches"]] == [5]
    assert [e["line"] for e in match_locator("page.getByPlaceholder('Search brand here...')", els)["matches"]] == [4]
    assert match_locator("page.locator('#other_form').getByRole('button', { name: 'Search' })", els)["matches"] == []
    assert match_locator("page.locator('#nope')", els)["matches"] == []
    letters = _els(LIST_T)  # a link whose text is computed per letter matches any name
    assert [e["line"] for e in match_locator("page.locator('ul.letters').getByRole('link', { name: 'A', exact: true })", letters)["matches"]] == [3]


def test_locator_kind_and_basis_come_from_the_locator():
    assert locator_kind("page.getByTestId('x')") == ("testid", "kb_selector")
    assert locator_kind("page.locator('#f input[name=\"q\"]')") == ("name", "kb_selector")
    assert locator_kind("page.locator('#search')") == ("id", "kb_selector")
    assert locator_kind("page.getByRole('button', { name: 'Go' })") == ("role", "semantic")
    assert locator_kind("page.locator('div.message.warning')") == ("css", "css")
    assert scope_to("#f", "page.getByRole('button', { name: 'Go' })") == "page.locator('#f').getByRole('button', { name: 'Go' })"


# ----------------------------------------------------------------------------------------------------------------------
# UI-map checks
# ----------------------------------------------------------------------------------------------------------------------
def _check(repo, targets, unmapped=(), brief=None, ledger=None, pages=()):
    brief = brief or _brief()
    out = ExplorerOutput.model_validate({"targets": targets, "unmapped": list(unmapped), "pages": list(pages)})
    m = map_from_output(out, brief, {})
    return validate_ui_map(m, brief, repo, ledger, ["V/child"])


def test_targets_without_a_valid_citation_are_rejected(repo):
    ledger = EvidenceLedger()
    m = _check(repo, [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "field", "locator": "page.locator('#brand_q')", "code": [f"{LIVE}:6-6@{C}"]},
        {"id": "T2", "requirement_ids": ["R2"], "page": "/brands", "kind": "button", "locator": "page.locator('#x')", "code": [f"no/file.phtml:1@{C}"]},
    ], ledger=ledger)
    assert m.targets == [] and {r["target"] for r in m.validation["targets_rejected"]} == {"T1", "T2"}
    assert m.validation["citations_dropped"][0]["problem"] == "not_retrieved"  # not read in this run
    assert not m.validation["ok"] and m.done_when["every_target_cites_code"] is False


def test_module_citation_moves_to_the_live_theme_copy_and_locator_is_promoted(repo):
    m = _check(repo, [{"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "field", "locator_basis": "kb_selector",
                       "locator": "page.getByPlaceholder('Search brand here...')", "code": [f"{MOD}:4-4@{C}"]}],
               unmapped=[{"requirement_id": "R2", "reason": "x"}])
    t = m.targets[0]
    assert t.code == [f"{LIVE}:6-6@{C}"]
    assert t.locator == "page.locator('#brand_q')" and t.alternatives == ["page.getByPlaceholder('Search brand here...')"]
    assert t.locator_basis == "kb_selector" and m.validation["ok"]


def test_a_target_left_with_no_locator_recovers_one_from_its_cited_element(repo):
    """Seen live: a details-accordion target was cited correctly but given no locator and no eid resolved one, so it
    ended up `locator_basis: "unknown"` and was never live-probed -- a requirement the task/expected behaviour named
    silently ended up with no case for it, even though the element (plain clickable text) is really on the page. The
    code must try the cited line itself (same machinery a model-given locator is checked against) before giving up."""
    m = _check(repo, [{"id": "T1", "requirement_ids": ["R2"], "page": "/brands", "kind": "button", "code": [f"{LIVE}:11-11@{C}"]}])
    t = m.targets[0]
    # recovered as a role+name locator, then scoped to its form like a model-given locator would be (step 6)
    assert t.locator == "page.locator('#brand_form').getByRole('button', { name: 'Reset' })" and t.locator_basis == "semantic"
    rec = m.validation["locators_recovered"]
    assert rec and rec[0]["target"] == "T1" and rec[0]["basis"] == "semantic"
    assert rec[0]["locator"] == "page.getByRole('button', { name: 'Reset' })"  # before scoping


def test_buttons_in_a_form_are_scoped_and_conditions_and_settings_are_recorded(repo):
    brief = _brief([Requirement(id="R1", text="list", task_quote="list", pages=["/brands"], code=[f"{LIST}:10@{C}"]),
                    Requirement(id="R2", text="Reset", task_quote="Reset", pages=["/brands"], code=[f"{LIVE}:11@{C}"])])
    m = _check(repo, [
        {"id": "T1", "requirement_ids": ["R2"], "page": "/brands", "kind": "button", "locator": "page.getByRole('button', { name: 'Search' })", "code": [f"{LIVE}:7-9@{C}"]},
        {"id": "T2", "requirement_ids": ["R2"], "page": "/brands", "kind": "button", "locator": "page.getByRole('button', { name: 'Reset' })", "code": [f"{LIVE}:11-11@{C}"], "shown_when": ["a filter is set"]},
        {"id": "T3", "requirement_ids": ["R1"], "page": "/brands", "kind": "element", "locator_basis": "kb_selector", "locator": "page.locator('div.count')", "code": [f"{LIST}:10-10@{C}"]},
    ], brief=brief)
    t1, t2, t3 = m.targets
    assert t1.locator == "page.locator('#brand_form').getByRole('button', { name: 'Search' })"
    assert t2.locator.startswith("page.locator('#brand_form')") and t2.shown_when == ["if isset($p['keyword']) || isset($p['char'])", "a filter is set"]
    assert t3.locator_basis == "css"  # never the model's word
    assert m.validation["config_dependent"][0]["target"] == "T3"
    assert {x["target"] for x in m.validation["locators_scoped"]} == {"T1", "T2"}
    assert m.validation["ok"]


def test_citations_in_both_branches_of_an_if_give_alternatives_not_a_conjunction(repo):
    two = "app/design/frontend/V/child/Acme_Brand/templates/empty.phtml"
    _w(Path(repo.repo_dir), two, """<?php if ($collection->count()): ?>
    <?php if ($char == '0-9' && !$digits): ?>
        <div class="message warning"><div><?php echo __('Have no brands.') ?></div></div>
    <?php endif; ?>
<?php else: ?>
    <div class="message warning"><div><?php echo __('Have no brands.') ?></div></div>
<?php endif; ?>
<?php if ($k): ?>
    <a href="#">0-9</a>
<?php else: ?>
    <a href="#">0-9</a>
<?php endif; ?>
""")
    brief = _brief([Requirement(id="R1", text="empty", task_quote="empty", pages=["/brands"], code=[f"{two}:3@{C}"])])
    m = _check(repo, [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "message", "locator": "page.getByText('Have no brands.')",
         "code": [f"{two}:3-3@{C}", f"{two}:6-6@{C}"], "shown_when": ["if ($collection->count())", "no brand matches"]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/brands", "kind": "link", "locator": "page.getByRole('link', { name: '0-9' })",
         "code": [f"{two}:9-9@{C}", f"{two}:11-11@{C}"]},
    ], brief=brief)
    t1, t2 = m.targets
    assert t1.shown_when == ["one of: (if $collection->count() and if $char == '0-9' && !$digits) | (not (if $collection->count()))",
                             "no brand matches"]  # the model's copied raw condition is replaced, its own words stay
    assert t2.shown_when == []  # (X) or (not X): always there


def test_a_locator_shared_with_another_block_of_the_module_is_scoped_to_its_own_list(repo):
    _w(Path(repo.repo_dir), "app/design/frontend/V/child/Acme_Brand/templates/featured.phtml",
       '<div class="featured-brands"><div class="item margin-bottom50"><h4 class="brand-title"><a href="#">x</a></h4></div></div>\n')
    brief = _brief([Requirement(id="R1", text="list", task_quote="list", pages=["/brands"], code=[f"{LIST}:8@{C}"])])
    m = _check(repo, [{"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "link",
                       "locator": "page.locator('h4.brand-title a')", "code": [f"{LIST}:8-8@{C}"]}], brief=brief)
    t = m.targets[0]
    assert t.locator == "page.locator('ul.brand-list').locator('h4.brand-title a')"
    assert m.validation["locators_scoped"][0]["because_also_in"] == ["app/design/frontend/V/child/Acme_Brand/templates/featured.phtml:1"]


def test_layout_settings_and_widget_templates_are_checked_against_the_page(repo):
    root = Path(repo.repo_dir)
    _w(root, "app/code/Acme/Brand/etc/frontend/routes.xml",
       '<config><router id="standard"><route id="acmebrand" frontName="brand"><module name="Acme_Brand"/></route></router></config>\n')
    _w(root, "app/code/Acme/Brand/Controller/Index/Index.php", "<?php class Index {}\n")
    _w(root, "app/code/Acme/Brand/Controller/Result/Index.php", "<?php class Index {}\n")
    _w(root, "app/code/Acme/Brand/view/frontend/layout/acmebrand_index_index.xml",
       '<page><body><block name="s" template="Acme_Brand::search.phtml"/></body></page>\n')
    _w(root, "app/code/Acme/Brand/view/frontend/layout/acmebrand_result_index.xml",
       '<page><body><block name="l" template="Acme_Brand::list.phtml"/></body></page>\n')
    _w(root, "app/code/Acme/Brand/etc/config.xml", "<config><default><acme><general><other>1</other></general></acme></default></config>\n")
    _w(root, "app/code/Acme/Brand/view/frontend/web/js/popup.js", "define([], function () {});\n")
    _w(root, "app/code/Acme/Brand/view/frontend/web/template/popup.html", '<div class="acme-popup"></div>\n')
    action = "app/design/frontend/V/child/Acme_Brand/templates/action.phtml"
    _w(root, action, """<?php
if ($h->getStoreConfig('acme/general/result') == 1) {
    $action = '/brand/result/';
} else {
    $action = $u;
}
?>
<form id="f" action="<?= $action ?>"><button type="submit">Go</button></form>
""")
    brief = _brief([Requirement(id="R1", text="list", task_quote="list", pages=["/brand/index/index/"], code=[f"{LIST}:8@{C}"]),
                    Requirement(id="R2", text="popup", task_quote="popup", pages=["/brand/index/index/"],
                                code=[f"app/code/Acme/Brand/view/frontend/web/js/popup.js:1@{C}"])])
    m = _check(repo, [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brand/index/index/", "kind": "link",
         "locator": "page.locator('ul.brand-list').locator('h4.brand-title a')", "code": [f"{LIST}:8-8@{C}"]},
        {"id": "T2", "requirement_ids": ["R2"], "page": "/brand/index/index/", "kind": "button",
         "locator": "page.locator('#f').getByRole('button', { name: 'Go' })", "code": [f"{action}:8-8@{C}"]},
    ], brief=brief, pages=[{"path": "/brand/result/", "how_to_reach": ["submit #f"], "requirement_ids": ["R1"]}])
    v = m.validation
    # list.phtml is placed only by acmebrand_result_index, not on /brand/index/index/
    assert v["templates_not_on_page"] == [{"target": "T1", "template": LIST, "page": "/brand/index/index/",
                                           "page_handle": "acmebrand_index_index", "placed_by": ["acmebrand_result_index"]}]
    assert not v["ok"]
    # /brand/result/ is the form action only when a setting with no default is on
    (x,) = v["pages_behind_a_setting"]
    assert x["page"] == "/brand/result/" and x["default_takes_this_branch"] is False
    assert x["defaults"] == [{"setting": "acme/general/result", "default": None,
                              "note": "no default in any config.xml: off unless set in the admin"}]
    # R2 cites the module's script; no target cites the module's own markup
    assert v["widget_templates_not_used"][0]["templates"][0] == "app/code/Acme/Brand/view/frontend/web/template/popup.html"
    issues = " ".join(issues_for_revision(m))
    assert "acmebrand_index_index" in issues and "/brand/result/" in issues and "popup.html" in issues


def test_invented_locators_unmapped_requirements_and_unknown_ids_are_sent_back(repo):
    m = _check(repo, [
        {"id": "T1", "requirement_ids": ["R1", "R9"], "page": "/brands", "kind": "button", "locator": "page.locator('#reset_brand')", "code": [f"{LIVE}:10-12@{C}"]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/brands", "kind": "button", "locator": "page.getByRole('button', { name: 'Reset' })", "code": [f"{LIVE}:1-3@{C}"]},
    ])
    v = m.validation
    assert [x["target"] for x in v["locators_not_in_code"]] == ["T1"]
    assert v["citations_moved_to_element"][0]["to"] == f"{LIVE}:11-11@{C}"  # found elsewhere in the cited file
    assert v["requirements_not_mapped"] == ["R2"] and v["unknown_requirement_ids"][0]["ids"] == ["R9"]
    issues = issues_for_revision(m)
    assert any("#reset_brand" in i and "matches no element" in i for i in issues)
    assert any(i.startswith("R2: no target") for i in issues) and not v["ok"]


# ----------------------------------------------------------------------------------------------------------------------
# ui_scan tool
# ----------------------------------------------------------------------------------------------------------------------
def test_ui_scan_switches_to_the_live_theme_copy_and_records_the_read(repo):
    ledger = start_ledger()
    try:
        res = ex.scan_for_agent(repo, f"{MOD}:1-5@{C}", ["V/child"], "V/child")
        assert res["file"] == LIVE and "renders its own copy" in res["note"]
        reset = next(e for e in res["elements"] if e.get("text") == "Reset")
        assert reset["citation"] == f"{LIVE}:11-11@{C}" and reset["shown_when"]
        assert ledger.covers_code(LIVE, 11, 11, C)
        assert ex.scan_for_agent(repo, "nope.phtml", [], None)["error"].startswith("file not found")
    finally:
        clear_ledger()


# ----------------------------------------------------------------------------------------------------------------------
# explorer flow (scripted model) and the stage runner
# ----------------------------------------------------------------------------------------------------------------------
def test_explorer_repairs_json_and_revises_once_when_the_checks_find_problems(monkeypatch):
    replies = iter([
        "not json",
        json.dumps({"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/", "locator": "page.locator('#x')", "code": []}]}),
        json.dumps({"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/", "locator": "page.locator('#y')", "code": ["a:1@abc1234567"]}]}),
    ])
    prompts = []

    async def turn(text):
        prompts.append(text)
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(ex, "build_explorer", lambda *a, **k: object())
    monkeypatch.setattr(ex, "_run", fake_run)
    seen = []

    def validate(out):
        seen.append(out.targets[0].locator)
        return ["T1: fix it"] if len(seen) == 1 else []

    out, info = ex.explore("p", _brief(), validate)
    assert out.targets[0].locator == "page.locator('#y')" and seen == ["page.locator('#x')", "page.locator('#y')"]
    assert "STAGE 1 OUTPUT" in prompts[0] and "T1: fix it" in prompts[2]
    assert [r["round"] for r in info["rounds"]] == [1, 2] and info["rounds"][1]["issues"] == []


def test_a_non_schema_kind_word_is_coerced_not_rejected():
    # Seen live, any site/task: the explorer wrote kind:"fieldset" (a real HTML concept, just not in the schema's
    # enum) and a bare "retry" repair turn got the identical reply back twice. Code must fix the common synonyms
    # itself instead of gambling on a second model call repeating the same word.
    out = ex.parse_output(json.dumps({"targets": [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/", "kind": "fieldset", "locator": "page.locator('#f')", "code": ["a:1@abc1234567"]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/", "kind": "dropdown", "locator_basis": "xpath", "locator": "page.locator('#d')", "code": ["a:1@abc1234567"]},
    ]}))
    assert out.targets[0].kind == "form" and out.targets[1].kind == "field" and out.targets[1].locator_basis == "css"


def test_an_unrecognized_kind_becomes_the_generic_element_not_a_failed_run():
    out = ex.parse_output(json.dumps({"targets": [
            {"id": "T1", "requirement_ids": ["R1"], "page": "/", "kind": "frobnicator", "locator": "page.locator('#f')", "code": ["a:1@abc1234567"]},
    ]}))
    assert out.targets[0].kind == "element"


def test_explorer_repair_turn_tells_the_model_the_actual_schema_error(monkeypatch):
    # The generic "that wasn't valid JSON, retry" prompt is exactly what let a weak model repeat its own bad answer
    # verbatim (kind:"fieldset" twice in a row, seen live). The repair turn must carry the parser's real error.
    bad = json.dumps({"targets": [{"id": "T1", "requirement_ids": ["R1"], "frobnicator": "page-missing",
                                  "locator": "page.locator('#x')", "code": ["a:1@abc1234567"]}]})
    good = json.dumps({"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/", "locator": "page.locator('#x')",
                                   "code": ["a:1@abc1234567"]}]})
    replies = iter([bad, good])
    prompts = []

    async def turn(text):
        prompts.append(text)
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(ex, "build_explorer", lambda *a, **k: object())
    monkeypatch.setattr(ex, "_run", fake_run)
    out, info = ex.explore("p", _brief(), lambda o: [])
    assert out.targets[0].locator == "page.locator('#x')"
    assert "page" in prompts[1] and "Reply with ONLY" in prompts[1]


def test_stage_runner_writes_ui_map_next_to_requirements(repo, tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    brief = _brief()
    brief.kb["commit"] = C
    (run / "requirements.json").write_text(json.dumps(brief.model_dump(mode="json")), encoding="utf-8")

    def fake_explore(project, b, validate, *a, **k):
        out = ExplorerOutput.model_validate({"targets": [
            {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "field", "locator": "page.locator('#brand_q')", "code": [f"{LIVE}:6@{C}"]},
        ], "unmapped": [{"requirement_id": "R2", "reason": "checked by hand"}]})
        from src.retrieval.evidence import get_ledger
        get_ledger().add_citation_string(f"{LIVE}:1-14@{C}", origin="read_source")
        return out, {"rounds": [{"round": 1, "issues": validate(out)}], "kb_calls": [{"tool": "ui_scan"}], "seconds": 1.0}

    monkeypatch.setattr(ex, "explore", fake_explore)
    monkeypatch.setattr("src.qa_gen.agentic.explore_stage.RepoAtCommit", lambda d, c: repo)
    res = run_explore(run, repo_dir=repo.repo_dir)
    data = json.loads((run / "ui_map.json").read_text(encoding="utf-8"))
    assert res["path"].endswith("ui_map.json") and data["stage"]["n"] == 2 and data["validation"]["ok"]
    assert data["coverage"] == {"R1": ["T1"], "R2": []} and data["targets"][0]["locator_basis"] == "kb_selector"
    assert data["stage"]["rounds"][0]["issues"] == []


# ----------------------------------------------------------------------------------------------------------------------
# scanner: attributes for negative / boundary / accessibility cases, and the translated-text regex
# ----------------------------------------------------------------------------------------------------------------------
def test_translated_text_never_swallows_markup_across_php_chunks():
    raw = """<form id="news" action="<?php /* @escapeNotVerified */ echo $block->getFormActionUrl() ?>" method="post">
    <label for="email"><?php /* @escapeNotVerified */ echo __('Sign Up for Our Newsletter:') ?></label>
    <input name="email" type="email" id="email" placeholder="<?php echo __('Enter your email address') ?>"
           data-validate="{required:true, 'validate-email':true}"/>
    <button type="submit" title="<?php /* @escapeNotVerified */ echo __('Subscribe') ?>"><span>Go</span></button>
</form>
"""
    els = {(e["tag"], e["line"]): e for e in scan_text(raw, "subscribe.phtml")}
    assert ("form", 1) in els and ("input", 3) in els and ("button", 5) in els
    field = els[("input", 3)]
    assert field["placeholder"] == "Enter your email address" and field["label"] == "Sign Up for Our Newsletter:"
    assert field["constraints"] == {"type": "email", "validators": ["required", "validate-email"], "required": True}
    assert els[("form", 1)]["action"] == "<?php /* @escapeNotVerified */ echo $block->getFormActionUrl() ?>"
    assert "page.getByLabel('Sign Up for Our Newsletter:')" in [o["playwright"] for o in field["locators"]]
    assert match_locator("page.getByLabel('Sign Up for Our Newsletter:')", list(els.values()))["matches"] == [field]


def test_scanner_keeps_constraints_widgets_click_handlers_aria_and_disabled():
    raw = """<label>Qty <input name="qty" type="number" min="1" max="<?= $block->getMax() ?>" step="1" maxlength="12"
       pattern="[0-9]+" autocomplete="off" class="input-text qty validate-greater-than-zero required-entry"
       data-validate="<?= $block->escapeHtmlAttr(json_encode($block->getQuantityValidators())) ?>"/></label>
<input id="q" type="text" aria-required="true" aria-describedby="q-hint" aria-expanded="false" disabled
       data-mage-init='{"quickSearch":{"url":"<?= $block->getUrl('x/y') ?>","destinationSelector":"#auto"}}'/>
<button class="close" onclick="closeIt(); return false;">x</button>
<div id="auto"></div>
<script type="text/x-magento-init">{"#auto": {"autoWidget": {"a": 1}}, "*": {"other": {}}}</script>
"""
    els = {(e["tag"], e["line"]): e for e in scan_text(raw, "x.phtml")}
    qty = els[("input", 1)]
    assert qty["label"] == "Qty"
    assert qty["constraints"] == {
        "type": "number", "validators_computed": "$block->escapeHtmlAttr(json_encode($block->getQuantityValidators()))",
        "validators": ["required-entry", "validate-greater-than-zero"], "required": True, "min": 1,
        "max": {"computed": "$block->getMax()"}, "step": 1, "maxlength": 12, "pattern": "[0-9]+", "autocomplete": "off"}
    q = els[("input", 4)]
    assert q["constraints"]["required"] is True and q["disabled"] is True
    assert q["aria"] == {"describedby": "q-hint", "expanded": "false", "required": "true"}
    assert q["mage_init"] == ["quickSearch"] and q["mage_init_selectors"] == ["#auto"]
    assert els[("button", 6)]["onclick"] == "closeIt(); return false;"
    assert els[("div", 7)]["mage_init"] == ["autoWidget"]  # x-magento-init on its selector


def test_knockout_templates_have_ids_live_copies_and_layout_placement(repo):
    from src.qa_gen.agentic import explore_checks as ec
    from src.qa_gen.agentic import themes as th

    root = Path(repo.repo_dir)
    ko = "app/code/Acme/Brand/view/frontend/web/template/popup.html"
    live = "app/design/frontend/V/child/Acme_Brand/web/template/popup.html"
    _w(root, ko, '<div class="acme-popup"></div>\n')
    _w(root, live, '<div class="acme-popup live"></div>\n')
    _w(root, "app/code/Acme/Brand/view/frontend/layout/checkout_index_index.xml",
       '<page><body><referenceBlock name="c"><arguments><argument name="jsLayout" xsi:type="array">'
       '<item name="popup" xsi:type="array"><item name="config" xsi:type="array">'
       '<item name="template" xsi:type="string">Acme_Brand/popup</item></item></item></argument></arguments>'
       '</referenceBlock></body></page>\n')
    th._themes.cache_clear()
    ec._template_handles.cache_clear()
    assert th.template_id(ko, repo) == ("Acme_Brand", "web/template/popup.html")
    assert th.template_id(live, repo) == ("Acme_Brand", "web/template/popup.html")
    assert th.ko_template_id("Acme_Brand/popup") == ("Acme_Brand", "web/template/popup.html")
    assert th.ko_template_id("Acme_Brand/js/popup") is None
    assert th.rendered_file(th.template_id(ko, repo), "V/child", repo) == live
    assert ec._template_handles(ec.repo_key(repo) if hasattr(ec, "repo_key") else __import__(
        "src.qa_gen.agentic.context_checks", fromlist=["repo_key"]).repo_key(repo))[("Acme_Brand", "web/template/popup.html")] == {"checkout_index_index"}


# ----------------------------------------------------------------------------------------------------------------------
# admin-setting defaults
# ----------------------------------------------------------------------------------------------------------------------
def test_config_defaults_cite_the_setting_line_and_prefer_the_calling_module(repo):
    from src.qa_gen.agentic import explore_checks as ec
    from src.qa_gen.agentic.context_checks import _module_dirs

    root = Path(repo.repo_dir)
    _w(root, "app/code/Acme/Blog/registration.php",
       "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Blog', __DIR__);\n")
    _w(root, "app/etc/config.php", "<?php\nreturn ['modules' => [\n'Acme_Brand' => 1,\n'Acme_Blog' => 1,\n]];\n")
    _w(root, "app/code/Acme/Brand/etc/config.xml", """<config>
    <default>
        <brand>
            <general_settings>
                <enabled>1</enabled>
            </general_settings>
            <list_page_settings>
                <template>grid</template>
            </list_page_settings>
            <view_page_settings>
                <template>1column</template>
            </view_page_settings>
        </brand>
    </default>
</config>
""")
    _w(root, "app/code/Acme/Blog/etc/config.xml",
       "<config>\n<default>\n<blog>\n<general_settings>\n<enabled>0</enabled>\n</general_settings>\n</blog>\n</default>\n</config>\n")
    _module_dirs.cache_clear()
    ec._config_defaults.cache_clear()
    (view,) = ec.config_defaults(["if $h->getConfig('brand/view_page_settings/template')"], repo)
    assert view["default"] == "1column" and view["code"] == f"app/code/Acme/Brand/etc/config.xml:11@{C}"
    both = ec.config_defaults(["if $this->getConfig('general_settings/enabled')"], repo)
    assert {d["setting"] for d in both} == {"brand/general_settings/enabled", "blog/general_settings/enabled"}
    assert all(d["ambiguous"] for d in both)  # never a silent pick
    (mine,) = ec.config_defaults(["if $this->getConfig('general_settings/enabled')"], repo, "app/code/Acme/Brand/Block/Brands.php")
    assert mine["setting"] == "brand/general_settings/enabled" and mine["default"] == "1"
    assert ec._config_defaults(__import__("src.qa_gen.agentic.context_checks", fromlist=["repo_key"]).repo_key(repo))[
        "brand/view_page_settings/template"] == ("1column", f"app/code/Acme/Brand/etc/config.xml:11@{C}")


def test_conditions_are_evaluated_with_settings_at_their_defaults():
    from src.qa_gen.agentic.explore_checks import condition_holds_by_default as holds

    d = {"a/b/on": "1", "a/b/off": None, "a/b/mode": "grid"}
    assert holds("if $h->getStoreConfig('a/b/on') == 1", d) is True
    assert holds("if $h->getStoreConfig('a/b/off') == 1", d) is False
    assert holds("not (if $h->getStoreConfig('a/b/off') == 1)", d) is True
    assert holds("if !$h->isSetFlag('a/b/off')", d) is True
    assert holds("if $h->getConfig('a/b/mode') == 'list'", d) is False
    assert holds("if 'grid' == $h->getConfig('a/b/mode')", d) is True
    assert holds("elseif $h->getConfig('a/b/on') (after if $h->getConfig('a/b/off'))", d) is True
    assert holds("if $h->getConfig('a/b/on') && $h->getConfig('a/b/off')", d) is False
    assert holds("if $block->getCount()", d) is None  # not an admin setting


def test_pages_of_a_project_without_routes_are_unverified_not_blocking(tmp_path):
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs, route_table

    _w(tmp_path, "templates/search.html", '<form id="s"><input id="q" name="q"/></form>\n')
    th._themes.cache_clear()
    _module_dirs.cache_clear()
    route_table.cache_clear()
    plain = RepoAtCommit(tmp_path, C, worktree_is_commit=True)
    brief = _brief([Requirement(id="R1", text="search", task_quote="search", pages=["/"], code=[f"templates/search.html:1@{C}"])],
                   theme=None)
    out = ExplorerOutput.model_validate({"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/shop/search/results",
                                                      "kind": "field", "locator": "page.locator('#q')",
                                                      "code": [f"templates/search.html:1-1@{C}"]}]})
    m = validate_ui_map(map_from_output(out, brief, {}), brief, plain, None, [])
    assert m.validation["pages_unverified"][0]["page"] == "/shop/search/results"
    assert not m.validation["pages_not_in_brief"] and m.validation["ok"]


def test_an_id_written_in_two_templates_of_the_module_is_scoped(repo):
    _w(Path(repo.repo_dir), "app/design/frontend/V/child/Acme_Brand/templates/popup_form.phtml",
       '<div class="brand-popup"><input id="brand_q" type="text" name="other"/></div>\n')
    m = _check(repo, [{"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "field",
                       "locator": "page.locator('#brand_q')", "code": [f"{LIVE}:6-6@{C}"]}],
               unmapped=[{"requirement_id": "R2", "reason": "x"}])
    assert m.targets[0].locator == "page.locator('div.search').locator('#brand_q')"
    assert m.validation["locators_scoped"][0]["because_also_in"] == [
        "app/design/frontend/V/child/Acme_Brand/templates/popup_form.phtml:1"]


def test_widget_templates_the_script_declares_are_listed_first(repo):
    root = Path(repo.repo_dir)
    _w(root, "app/code/Acme/Brand/view/frontend/web/js/popup.js",
       "define(['uiComponent'], function (C) { return C.extend({ defaults: { template: 'Acme_Brand/z-popup' } }); });\n")
    _w(root, "app/code/Acme/Brand/view/frontend/web/template/a-other.html", '<div class="other"></div>\n')
    _w(root, "app/code/Acme/Brand/view/frontend/web/template/z-popup.html", '<div class="acme-popup"></div>\n')
    brief = _brief([Requirement(id="R1", text="popup", task_quote="popup", pages=["/brands"],
                                code=[f"app/code/Acme/Brand/view/frontend/web/js/popup.js:1@{C}"])])
    m = _check(repo, [], brief=brief, unmapped=[{"requirement_id": "R1", "reason": "x"}])
    (x,) = m.validation["widget_templates_not_used"]
    assert x["templates"][0] == "app/code/Acme/Brand/view/frontend/web/template/z-popup.html"


# ----------------------------------------------------------------------------------------------------------------------
# explorer wiring: pack eids in ui_scan, pack in the prompt, guarded callbacks, rounds, best round, partial writes
# ----------------------------------------------------------------------------------------------------------------------
def _scripted(monkeypatch, replies, prompts, between=None):
    """explore() with a scripted model: each turn records its prompt and returns the next reply (`between(i)` runs first)."""
    it = iter(replies)

    async def turn(text):
        prompts.append(text)
        if between is not None:
            between(len(prompts))
        reply = next(it)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(ex, "build_explorer", lambda *a, **k: object())
    monkeypatch.setattr(ex, "_run", fake_run)


def _answer(*targets, unmapped=()):
    return json.dumps({"targets": list(targets), "unmapped": list(unmapped)})


def test_ui_scan_rows_carry_the_pack_eids_even_when_the_list_is_cut(repo, monkeypatch):
    from src.qa_gen.agentic.explore_pack import element_ids
    from src.qa_gen.agentic.ui_scan import scan_file

    all_eids = element_ids(LIVE, scan_file(repo, LIVE))
    res = ex.scan_for_agent(repo, LIVE, ["V/child"], "V/child")
    assert [e["eid"] for e in res["elements"]] == all_eids and "elements_omitted" not in res
    monkeypatch.setattr(ex, "MAX_SCAN_ELEMENTS", 2)
    near = ex.scan_for_agent(repo, LIVE, ["V/child"], "V/child", around_line="11")
    assert len(near["elements"]) == 2 and near["elements_omitted"] == len(all_eids) - 2
    assert {e["eid"] for e in near["elements"]} <= set(all_eids) and f"{LIVE}:11" in {e["eid"] for e in near["elements"]}


def test_explore_prompt_carries_the_pack_and_says_how_to_use_it():
    view = {"elements": {f"{LIVE}:6": {"tag": "input", "id": "brand_q"}}, "requirements": [], "dropped": 0}
    with_pack = ex.explore_prompt(_brief(), view)
    assert ex.PACK_HEADING in with_pack and f"{LIVE}:6" in with_pack and "BY EID" in with_pack
    assert "ONE reply" in with_pack and "STAGE 1 OUTPUT" in with_pack
    assert ex.PACK_HEADING not in ex.explore_prompt(_brief())


def test_build_explorer_uses_the_guarded_callbacks(monkeypatch):
    import src.mcp_config as mc
    import src.providers.registry as reg
    from src.qa_gen.agentic.researcher import CallLog, tool_error_callback

    class Registry:
        def get_adk_model(self, **_k):
            return "gemini-2.0-flash"

    monkeypatch.setattr(reg, "get_provider_registry", lambda: Registry())
    monkeypatch.setattr(mc, "with_mcp", lambda name, tools, instruction: (tools, instruction))
    monkeypatch.setenv("QA_EXPLORER_TOOL_BUDGET", "17")
    log = CallLog(progress=False, label="explorer")
    agent = ex.build_explorer("p", log)
    assert len(agent.canonical_before_tool_callbacks) == 4 and len(agent.canonical_after_tool_callbacks) == 4
    assert agent.on_tool_error_callback is tool_error_callback
    assert log.loop_guard is not None and log.normalizer is not None and log.read_once is not None
    assert log.budget.max_calls == 17 and log.read_once.charge is not None
    assert "ui_scan" in [getattr(t, "__name__", getattr(t, "name", "")) for t in agent.tools]


def test_explorer_keeps_the_best_round_not_the_last_and_reports_every_round(monkeypatch):
    good = _answer({"id": "T1", "requirement_ids": ["R1", "R2"], "page": "/brands", "locator": "page.locator('#a')"})
    worse = _answer({"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "locator": "page.locator('#b')"})
    prompts, rounds = [], []
    _scripted(monkeypatch, [good, worse, worse], prompts)

    def validate(out):
        loc = out.targets[0].locator
        if loc.endswith("('#a')"):
            return ex.RoundCheck(["T1: a non-blocking remark"], blocking=1, covered=2, fixed=["T1: filled_from_element"])
        return ex.RoundCheck(["T1: broken", "R2: not mapped"], blocking=2, covered=1)

    def on_round(best, check, info):
        rounds.append((len(info["rounds"]), best.targets[0].locator, info["best_round"]))

    out, info = ex.explore("p", _brief(), validate, on_round=on_round)
    assert out.targets[0].locator == "page.locator('#a')" and info["best_round"] == 1
    assert [r["round"] for r in info["rounds"]] == [1, 2, 3]  # QA_EXPLORER_ROUNDS default 2 revisions
    assert [r["blocking"] for r in info["rounds"]] == [1, 2, 2] and info["rounds"][0]["autofixed"] == 1
    assert rounds == [(1, "page.locator('#a')", 1), (2, "page.locator('#a')", 1), (3, "page.locator('#a')", 1)]
    assert "a non-blocking remark" in prompts[1] and "Code already repaired" in prompts[1] and "filled_from_element" in prompts[1]
    assert "R2: not mapped" in prompts[2] and "a non-blocking remark" not in prompts[2]  # only the latest issues
    assert info["time"]["limit_s"] == float(ex.run_seconds()) and "stats" in info


def test_explorer_rounds_setting_and_round_score(monkeypatch):
    monkeypatch.setenv("QA_EXPLORER_ROUNDS", "0")
    prompts = []
    _scripted(monkeypatch, [_answer({"id": "T1", "requirement_ids": ["R1"], "page": "/brands"})], prompts)
    out, info = ex.explore("p", _brief(), lambda o: ["T1: still wrong"])
    assert out is not None and len(prompts) == 1 and [r["round"] for r in info["rounds"]] == [1]
    # requirements covered by targets without a blocking problem first (giving up on requirements by listing them in
    # `unmapped` does not win); then fewer blocking problems; then coverage; then fewer issues; then the later round
    a, b = ex.RoundCheck(["x"], blocking=0, covered=1), ex.RoundCheck([], blocking=1, covered=5)
    assert ex.round_score(b, 1) > ex.round_score(a, 2) and (a.covered_clean, b.covered_clean) == (1, 4)
    full = ex.RoundCheck(["T3: not on page"], blocking=1, covered=5, covered_clean=5)
    gave_up = ex.RoundCheck([], blocking=0, covered=1, covered_clean=1)
    assert ex.round_score(full, 1) > ex.round_score(gave_up, 2)
    assert ex.round_score(ex.RoundCheck([], 0, 5, covered_clean=5), 1) > ex.round_score(full, 2)
    assert ex.round_score(ex.RoundCheck(["x"], 0, 3), 1) > ex.round_score(ex.RoundCheck([], 0, 2), 2)
    assert ex.round_score(ex.RoundCheck([], 0, 2), 2) > ex.round_score(ex.RoundCheck([], 0, 2), 1)
    assert ex.RoundCheck(["a"]) == ["a"] and ex.RoundCheck(["a"]).blocking == 1  # still a list of issues


def test_explorer_keeps_the_best_answer_when_time_runs_out(monkeypatch):
    import asyncio

    prompts = []
    _scripted(monkeypatch, [_answer({"id": "T1", "requirement_ids": ["R1"], "page": "/brands"}), asyncio.TimeoutError()],
              prompts)
    out, info = ex.explore("p", _brief(), lambda o: ["R2: not mapped"])
    assert out is not None and out.targets[0].id == "T1" and info["best_round"] == 1
    assert "hard time limit" in info["errors"][-1]["error"] and "round 1" in info["errors"][-1]["error"]


def test_stage_runner_puts_the_pack_in_the_prompt_autofixes_before_revising_and_writes_partial_maps(repo, tmp_path,
                                                                                                    monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    (run / "requirements.json").write_text(json.dumps(_brief().model_dump(mode="json")), encoding="utf-8")
    partial = []

    def between(i):
        if i == 2:  # the revision turn: round 1 is already on disk as a partial map
            partial.append(json.loads((run / "ui_map.json").read_text(encoding="utf-8")))

    field = {"id": "T7", "eid": f"{LIVE}:6", "requirement_ids": ["R1"], "page": "/brands", "kind": "field",
             "locator": "page.locator('#wrong')"}
    reset = {"id": "T2", "eid": f"{LIVE}:11", "requirement_ids": ["R2"], "page": "/brands", "kind": "button"}
    prompts = []
    _scripted(monkeypatch, [_answer(field), _answer(reset, field)], prompts, between)
    monkeypatch.setattr("src.qa_gen.agentic.explore_stage.RepoAtCommit", lambda d, c: repo)
    res = run_explore(run, repo_dir=repo.repo_dir)
    data = json.loads((run / "ui_map.json").read_text(encoding="utf-8"))

    # the pack was built, seeded and put in the first prompt
    assert ex.PACK_HEADING in prompts[0] and f"{LIVE}:6" in prompts[0]
    assert data["stage"]["pack"]["built"] and data["stage"]["pack"]["files_seeded"] >= 1
    # round 1: the wrong locator was repaired by code, so only the missing requirement went back to the model
    assert len(prompts) == 2 and "R2: no target" in prompts[1] and "matches no element" not in prompts[1]
    assert "filled_from_element" in prompts[1]
    (p1,) = partial
    assert p1["validation"]["partial"] is True and p1["stage"]["best_round"] == 1 and p1["coverage"]["R1"] == ["T1"]
    # final: best round 2, ids renumbered in a fixed order (R1 target first), locator from the element
    assert data["validation"]["partial"] is False and data["validation"]["ok"] and data["stage"]["best_round"] == 2
    assert [(t["id"], t["requirement_ids"], t["eid"]) for t in data["targets"]] == [
        ("T1", ["R1"], f"{LIVE}:6"), ("T2", ["R2"], f"{LIVE}:11")]
    assert data["targets"][0]["locator"] == "page.locator('#brand_q')"
    assert data["coverage"] == {"R1": ["T1"], "R2": ["T2"]} and res["ui_map"].targets[0].id == "T1"


def test_two_runs_choosing_the_same_elements_write_the_same_map(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("QA_EXPLORER_ROUNDS", "0")
    monkeypatch.setattr("src.qa_gen.agentic.explore_stage.RepoAtCommit", lambda d, c: repo)
    targets = [{"id": "A", "eid": f"{LIVE}:11", "requirement_ids": ["R2"], "page": "/brands", "kind": "button"},
               {"id": "B", "eid": f"{LIVE}:6", "requirement_ids": ["R2", "R1"], "page": "/brands", "kind": "field"},
               {"id": "C", "eid": f"{LIVE}:4", "requirement_ids": ["R1"], "page": "/brands", "kind": "form"}]
    pages = [{"path": "/brands", "requirement_ids": ["R2", "R1"]}]
    maps = []
    for i, order in enumerate((targets, list(reversed(targets)))):
        run = tmp_path / f"run{i}"
        run.mkdir()
        (run / "requirements.json").write_text(json.dumps(_brief().model_dump(mode="json")), encoding="utf-8")
        _scripted(monkeypatch, [json.dumps({"targets": order, "pages": pages})], [])
        data = json.loads(Path(run_explore(run, repo_dir=repo.repo_dir)["path"]).read_text(encoding="utf-8"))
        maps.append({k: data[k] for k in ("targets", "pages", "coverage")})
    assert maps[0] == maps[1]
    assert [t["id"] for t in maps[0]["targets"]] == ["T1", "T2", "T3"] and maps[0]["pages"][0]["requirement_ids"] == ["R1", "R2"]
    assert maps[0]["coverage"] == {"R1": ["T1", "T2"], "R2": ["T2", "T3"]}
    assert [t["eid"] for t in maps[0]["targets"]] == [f"{LIVE}:4", f"{LIVE}:6", f"{LIVE}:11"]


# ----------------------------------------------------------------------------------------------------------------------
# review regressions: eids without a pack, both branches kept with an eid, clean coverage, atomic map writes, scan speed
# ----------------------------------------------------------------------------------------------------------------------
def test_an_eid_keeps_the_other_branch_citation_so_conditions_stay_one_of(repo):
    two = "app/design/frontend/V/child/Acme_Brand/templates/empty.phtml"
    _w(Path(repo.repo_dir), two, """<?php if ($collection->count()): ?>
    <?php if ($char == '0-9' && !$digits): ?>
        <div class="message warning"><div><?php echo __('Have no brands.') ?></div></div>
    <?php endif; ?>
<?php else: ?>
    <div class="message warning"><div><?php echo __('Have no brands.') ?></div></div>
<?php endif; ?>
""")
    from src.qa_gen.agentic import explore_pack as ep

    ep.clear_caches()
    brief = _brief([Requirement(id="R1", text="empty", task_quote="empty", pages=["/brands"], code=[f"{two}:3@{C}"])])
    pack = ep.build_pack(brief, repo, ["V/child"], "V/child")
    assert f"{two}:3" in pack["elements"]
    out = ExplorerOutput.model_validate({"targets": [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "message", "eid": f"{two}:3",
         "locator": "page.locator('div.message.warning')", "code": [f"{two}:3-3@{C}", f"{two}:6-6@{C}"]}]})
    m = validate_ui_map(map_from_output(out, brief, {}), brief, repo, None, ["V/child"], pack=pack)
    (t,) = m.targets
    assert t.eid == f"{two}:3" and t.code == [f"{two}:3-3@{C}", f"{two}:6-6@{C}"]
    assert t.shown_when == ["one of: (if $collection->count() and if $char == '0-9' && !$digits) | (not (if $collection->count()))"]


def test_an_eid_from_ui_scan_is_used_without_an_evidence_pack(repo):
    ledger = start_ledger()
    try:
        row = next(e for e in ex.scan_for_agent(repo, LIST, ["V/child"], "V/child")["elements"] if e.get("classes") == ["count"])
        m = _check(repo, [{"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "element", "eid": row["eid"]}],
                   unmapped=[{"requirement_id": "R2", "reason": "x"}], ledger=ledger)
    finally:
        clear_ledger()
    (t,) = m.targets
    assert t.code == [f"{LIST}:10-10@{C}"] and t.locator.endswith("locator('div.count')")
    assert "if $this->getConfig('list/show_count')" in t.shown_when and not m.validation["targets_rejected"]


def test_rounds_are_ranked_by_requirements_covered_without_a_blocking_problem(repo):
    from src.qa_gen.agentic.explore_stage import covered_clean_count, covered_count

    m = _check(repo, [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "field", "locator": "page.locator('#brand_q')",
         "code": [f"{LIVE}:6-6@{C}"]},
        {"id": "T2", "requirement_ids": ["R2"], "page": "/brands", "kind": "button", "locator": "page.locator('#nothing')",
         "code": [f"{LIVE}:11-11@{C}"]},
    ])
    assert m.validation["locators_not_in_code"][0]["target"] == "T2"
    assert covered_count(m) == 2 and covered_clean_count(m) == 1


def test_ui_map_is_written_atomically(tmp_path, monkeypatch):
    import os

    from src.qa_gen.agentic import explore_stage as es

    m = map_from_output(ExplorerOutput.model_validate({"targets": []}), _brief(), {"n": 2})
    path = es.write_map(m, tmp_path)
    before = path.read_text(encoding="utf-8")
    assert json.loads(before)["stage"]["n"] == 2

    def boom(src, dst):
        raise OSError("killed while writing")

    monkeypatch.setattr(es.os, "replace", boom)
    m.stage = {"n": 3}
    with pytest.raises(OSError):
        es.write_map(m, tmp_path)
    assert path.read_text(encoding="utf-8") == before  # the previous map is whole
    assert sorted(os.listdir(tmp_path)) == ["ui_map.json"]  # no temporary file left


def test_scan_lines_are_exact_on_a_large_template():
    block = '<div class="row">\n    <a class="go" href="#">Go</a>\n</div>\n'
    els = scan_text(block * 3000, "big.phtml")
    links = [e["line"] for e in els if e["tag"] == "a"]
    assert links[:3] == [2, 5, 8] and all(b - a == 3 for a, b in zip(links, links[1:]))


def test_explorer_round_is_bounded_by_active_time_not_by_wall_time(monkeypatch):
    # asyncio.wait_for(timeout=hard_remaining()) was a wall-time cap per round: provider waits used it up
    import asyncio
    from src.providers import model_fallback as mf
    from src.qa_gen.agentic.researcher import Deadline

    log = ex.CallLog(progress=False)
    deadline = Deadline(0.3, hard_factor=1.0)

    async def fake_run(agent, flow):
        for _ in range(4):
            t0 = asyncio.get_running_loop().time()
            await asyncio.sleep(0.1)
            mf.record_wait(asyncio.get_running_loop().time() - t0)  # rate-limit back-off, reported by the wrapper
        return "done"

    monkeypatch.setattr(ex, "_run", fake_run)
    assert asyncio.run(ex._bounded(object(), None, deadline, log)) == "done" and log.deadline is deadline

    async def stuck(agent, flow):
        await asyncio.sleep(3600)

    monkeypatch.setattr(ex, "_run", stuck)
    import pytest
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(ex._bounded(object(), None, Deadline(0.05, hard_factor=1.0), log))


# ----------------------------------------------------------------------------------------------------------------------
# CMS content files (a theme's demo pages): the templates their {{block}} directives draw, and invented folders
# ----------------------------------------------------------------------------------------------------------------------
CMS = "app/code/Acme/Brand/data/themes/x/homes/home.xml"
CMS_TEXT = """<blocks>
<block><setting><![CDATA[{"loadmore":0}]]></setting>
<block_content><![CDATA[{{block class="Acme\\Brand\\Block\\Products\\Grid" limit="4" template="products/grid.phtml" perrow="4"}}]]></block_content>
</block>
<block><block_content><![CDATA[<div class="item-content"><a href="#">Furnitures</a></div>]]></block_content></block>
</blocks>
"""
GRID = "app/code/Acme/Brand/view/frontend/templates/products/grid.phtml"


def _cms_repo(repo):
    _w(Path(repo.repo_dir), CMS, CMS_TEXT)
    _w(Path(repo.repo_dir), GRID, '<div class="products"><a class="more" href="#">View More</a></div>\n')
    from src.qa_gen.agentic import explore_pack as ep

    ep.clear_caches()
    return repo


def test_a_cms_content_file_names_the_template_its_block_directive_draws(repo):
    from src.qa_gen.agentic import explore_pack as ep

    _cms_repo(repo)
    assert ep.cms_block_templates(CMS, 2, 3, repo) == [("Acme_Brand", "products/grid.phtml")]
    assert ep.cms_block_templates(CMS, 4, 5, repo) == []  # static HTML only: nothing to resolve


def test_the_pack_holds_the_elements_of_a_template_a_cited_cms_block_draws(repo):
    from src.qa_gen.agentic import explore_pack as ep

    _cms_repo(repo)
    brief = _brief([Requirement(id="R1", text="a more link under the products", task_quote="more", pages=["/brands"],
                                code=[f"{CMS}:2-3@{C}"])])
    pack = ep.build_pack(brief, repo, ["V/child"], "V/child")
    assert any(e.startswith(f"{GRID}:") for e in pack["elements"]), sorted(pack["elements"])
    assert GRID in pack["files"] and CMS in pack["files"]


def test_a_citation_with_an_invented_folder_goes_back_to_the_file_the_requirement_cites(repo):
    _cms_repo(repo)
    brief = _brief([Requirement(id="R1", text="slider", task_quote="slider", pages=["/brands"], code=[f"{CMS}:4-5@{C}"])])
    out = ExplorerOutput.model_validate({"targets": [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "element",
         "code": [f"app/design/frontend/V/child/Magento_Theme/templates/home.xml:4-5@{C}"]}]})
    m = validate_ui_map(map_from_output(out, brief, {}), brief, repo, None, ["V/child"])
    (t,) = m.targets
    assert t.code == [f"{CMS}:4-5@{C}"]
    assert not m.validation["citations_dropped"] and not m.validation["targets_rejected"]
    assert any(x["fix"] == "citation_file_repaired" for x in m.validation["autofixed"])


def test_a_missing_file_whose_name_fits_no_cited_file_stays_a_dropped_citation(repo):
    _cms_repo(repo)
    brief = _brief([Requirement(id="R1", text="slider", task_quote="slider", pages=["/brands"], code=[f"{CMS}:4-5@{C}"])])
    out = ExplorerOutput.model_validate({"targets": [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/brands", "kind": "element",
         "code": [f"app/design/frontend/V/child/Magento_Theme/templates/other.xml:4-5@{C}"]}]})
    m = validate_ui_map(map_from_output(out, brief, {}), brief, repo, None, ["V/child"])
    assert m.validation["targets_rejected"] and not m.targets


def test_an_unknown_target_kind_never_fails_the_whole_map():
    from src.qa_gen.agentic.explorer import parse_output

    out = parse_output('{"targets": [{"id": "T1", "page": "/", "kind": "h1", "name": "heading"}, '
                       '{"id": "T2", "page": "/", "kind": "btn-primary", "locator_basis": "magic"}]}')
    assert [t.kind for t in out.targets] == ["element", "button"] and out.targets[1].locator_basis == "unknown"


def test_a_failed_explorer_does_not_stop_the_run_when_the_entry_page_is_known():
    from types import SimpleNamespace

    from src.qa_gen.agentic.pipeline import stage_stop_reason

    page = SimpleNamespace(stage={"failed": "no JSON"}, targets=[], pages=[object()])
    assert stage_stop_reason("explore", {"ui_map": page}) is None
    nopage = SimpleNamespace(stage={"failed": "no JSON"}, targets=[], pages=[])
    assert "failed" in stage_stop_reason("explore", {"ui_map": nopage})
