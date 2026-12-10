"""Offline tests of the Stage 2 evidence pack (`explore_pack`) and the map auto-fixes built on it (`explore_checks.
autofix_map`, `normalize_target_ids`). Tiny Magento-shaped trees in tmp_path; no database, network, model or git."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.qa_gen.agentic import explore_pack as ep
from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.explore_checks import autofix_map, normalize_target_ids, validate_ui_map
from src.qa_gen.agentic.explore_stage import map_from_output
from src.qa_gen.agentic.models import ContextBrief, ExplorerOutput, Requirement
from src.retrieval.evidence import EvidenceLedger

C = "abc1234567"
SEARCH = "app/code/Acme/Search"
POPUP = "app/code/Acme/Popup"
THEME = "app/design/frontend/V/live"
FORM_MOD = f"{SEARCH}/view/frontend/templates/form.phtml"
FORM = f"{THEME}/Acme_Search/templates/form.phtml"
HEADER = f"{THEME}/Acme_Search/templates/header.phtml"
CORE_RESULT = f"{SEARCH}/view/frontend/templates/result.phtml"
POPUP_RESULT = f"{POPUP}/view/frontend/templates/result.phtml"
KO_MOD = f"{POPUP}/view/frontend/web/template/popup.html"
KO_LIVE = f"{THEME}/Acme_Popup/web/template/popup.html"

FORM_T = """<?php $helper = $this->helper('Acme\\Search\\Helper\\Data'); ?>
<?php
if ($helper->getConfigValue('acme_popup/general/own_page') == 1) {
    $action = $block->getBaseUrl() . 'popupsearch/result/';
} else {
    $action = $helper->getResultUrl();
}
?>
<div class="find-form">
<form id="find_form" action="<?= $action ?>" method="get">
    <label for="q">Find a part</label>
    <input id="q" name="q" type="text" maxlength="<?= $helper->getMaxLength() ?>" required
           data-mage-init='{"acmeQuick":{"destinationSelector":"#find_auto","formSelector":"#find_form"}}'
           aria-describedby="q-note" class="input-text validate-length"/>
    <div id="find_auto" class="find-auto" style="display: none"></div>
    <button type="submit" title="Find">Find</button>
</form>
</div>
<script>
    function toggleFind() {
        require(['jquery'], function ($) { $('.find-form').toggleClass('active'); });
    }
</script>
"""

CORE_RESULT_T = """<?php if ($block->getResultCount()): ?>
<div class="search results">
    <ol class="products list"><li class="item">x</li></ol>
</div>
<?php else: ?>
<div class="message notice"><div><?= __('Your search returned no results.') ?></div></div>
<?php endif; ?>
"""

POPUP_RESULT_T = """<?php if ($block->getResultCount()): ?>
<div class="search results popup-results"><span>x</span></div>
<?php else: ?>
<div class="message notice"><div><?= __('Nothing found.') ?></div></div>
<?php endif; ?>
<h1 class="popup-only-title">Results</h1>
"""


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _clear() -> None:
    from src.qa_gen.agentic import explore_checks as ec
    from src.qa_gen.agentic import layout_blocks as lb
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs, route_table

    for f in (th._themes, _module_dirs, route_table, lb._index, ec._config_defaults, ec._template_handles,
              ec._code_added_handles):
        f.cache_clear()
    ep.clear_caches()


def make_repo(root: Path, own_page_default: str = "") -> RepoAtCommit:
    """Two modules and a live theme:
    * Acme_Search: route `find`, page /find/result/ (core results), header form block `top.find` in `default`, a helper
      whose getResultUrl() returns _getUrl('find/result'), a requirejs alias `acmeQuick`, config.xml defaults;
    * Acme_Popup: route `popupsearch`, page /popupsearch/result/, and a layout hook on `top.find` (handle added by an
      observer) with a jsLayout popup component (KO template) and a binder that unbinds the field's events;
    * Acme_Off: disabled, its layout would place a template on the results page;
    * theme V/live: its own copies of the form, of a header with the toggle button, and of the popup KO template."""
    _w(root, "app/etc/config.php", "<?php\nreturn ['modules' => [\n'Acme_Search' => 1,\n'Acme_Popup' => 1,\n'Acme_Off' => 0,\n]];\n")
    for mod, d in (("Acme_Search", SEARCH), ("Acme_Popup", POPUP), ("Acme_Off", "app/code/Acme/Off")):
        _w(root, f"{d}/registration.php", f"<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, '{mod}', __DIR__);\n")
    _w(root, f"{THEME}/theme.xml", "<theme><title>live</title></theme>\n")
    # Acme_Search
    _w(root, f"{SEARCH}/etc/frontend/routes.xml",
       '<config><router id="standard"><route id="find" frontName="find"><module name="Acme_Search"/></route>'
       '<route id="home" frontName="home"><module name="Acme_Search"/></route></router></config>\n')
    _w(root, f"{SEARCH}/Controller/Result/Index.php", "<?php class Index implements HttpGetActionInterface {}\n")
    _w(root, f"{SEARCH}/Controller/Index/Index.php", "<?php class Index implements HttpGetActionInterface {}\n")
    _w(root, f"{SEARCH}/etc/config.xml", """<?xml version="1.0"?>
<config>
    <default>
        <web>
            <default>
                <front>home</front>
            </default>
        </web>
        <acme_search>
            <list>
                <template>grid</template>
            </list>
            <view>
                <template>1column</template>
            </view>
        </acme_search>
    </default>
</config>
""")
    _w(root, f"{SEARCH}/Helper/Data.php", """<?php
namespace Acme\\Search\\Helper;

class Data extends \\Magento\\Framework\\App\\Helper\\AbstractHelper
{
    public function getResultUrl($query = null)
    {
        return $this->_getUrl('find/result', ['_query' => ['q' => $query]]);
    }
}
""")
    _w(root, f"{SEARCH}/view/frontend/layout/default.xml",
       '<page><body><referenceContainer name="header"><block class="Acme\\Search\\Block\\Form" name="top.find" '
       'template="Acme_Search::form.phtml"/></referenceContainer></body></page>\n')
    _w(root, f"{SEARCH}/view/frontend/layout/find_result_index.xml",
       '<page><update handle="find_common"/><body><block name="search.result" template="Acme_Search::result.phtml"/>'
       '</body></page>\n')
    _w(root, f"{SEARCH}/view/frontend/layout/find_common.xml",
       '<page><body><block name="find.common" template="Acme_Search::common.phtml"/>'
       '<block name="find.gone" template="Acme_Search::gone.phtml"/></body></page>\n')
    _w(root, f"{SEARCH}/view/frontend/layout/home_index_index.xml",
       '<page><body><block name="home.banner" template="Acme_Search::banner.phtml"/></body></page>\n')
    _w(root, f"{SEARCH}/view/frontend/requirejs-config.js",
       "var config = { map: { '*': { acmeQuick: 'Acme_Search/js/quick' } } };\n")
    _w(root, f"{SEARCH}/view/frontend/web/js/quick.js", "define(['jquery'], function ($) { return {}; });\n")
    _w(root, FORM_MOD, FORM_T.replace("Find a part", "Find"))
    _w(root, CORE_RESULT, CORE_RESULT_T)
    _w(root, f"{SEARCH}/view/frontend/templates/common.phtml", '<div class="find-common">c</div>\n')
    _w(root, f"{SEARCH}/view/frontend/templates/gone.phtml", '<div class="find-gone">g</div>\n')
    _w(root, f"{SEARCH}/view/frontend/templates/banner.phtml", '<div class="home-banner">b</div>\n')
    _w(root, f"{SEARCH}/view/frontend/templates/header.phtml", '<div class="header">h</div>\n')
    # Acme_Popup
    _w(root, f"{POPUP}/etc/frontend/routes.xml",
       '<config><router id="standard"><route id="popupsearch" frontName="popupsearch"><module name="Acme_Popup"/></route>'
       '</router></config>\n')
    _w(root, f"{POPUP}/Controller/Result/Index.php", "<?php class Index implements HttpGetActionInterface {}\n")
    if own_page_default:
        _w(root, f"{POPUP}/etc/config.xml", f"<config><default><acme_popup><general><own_page>{own_page_default}</own_page>"
                                            "</general></acme_popup></default></config>\n")
    _w(root, f"{POPUP}/Observer/AddHandle.php", """<?php
class AddHandle
{
    protected $handle = 'acme_popup_hook';

    public function execute($observer)
    {
        $observer->getLayout()->getUpdate()->addHandle($this->handle);
    }
}
""")
    _w(root, f"{POPUP}/view/frontend/layout/popupsearch_result_index.xml",
       '<page><body><block name="popup.result" template="Acme_Popup::result.phtml"/></body></page>\n')
    _w(root, f"{POPUP}/view/frontend/layout/acme_popup_hook.xml", """<page xmlns:xsi="x">
    <body>
        <referenceBlock name="top.find">
            <block class="Acme\\Popup\\Block\\Popup" name="acme.popup" template="Acme_Popup::popup.phtml">
                <arguments>
                    <argument name="jsLayout" xsi:type="array">
                        <item name="components" xsi:type="array">
                            <item name="acme_popup" xsi:type="array">
                                <item name="component" xsi:type="string">Acme_Popup/js/popup</item>
                            </item>
                            <item name="acmeBinder" xsi:type="array">
                                <item name="component" xsi:type="string">Acme_Popup/js/binder</item>
                                <item name="config" xsi:type="array">
                                    <item name="inputSelector" xsi:type="string">#q</item>
                                </item>
                            </item>
                        </item>
                    </argument>
                </arguments>
            </block>
        </referenceBlock>
        <referenceBlock name="find.gone" remove="true"/>
    </body>
</page>
""")
    _w(root, f"{POPUP}/view/frontend/templates/popup.phtml", '<div id="acme-popup-host" data-bind="scope: \'acme_popup\'"></div>\n')
    _w(root, f"{POPUP}/view/frontend/web/js/popup.js",
       "define(['uiComponent'], function (C) {\n    return C.extend({\n        defaults: {\n"
       "            template: 'Acme_Popup/popup'\n        }\n    });\n});\n")
    _w(root, f"{POPUP}/view/frontend/web/js/binder.js",
       "define(['jquery', 'uiComponent'], function ($, C) {\n    return C.extend({\n        initialize: function () {\n"
       "            $(this.inputSelector)\n                .unbind('input')\n                .on('input', this.load);\n"
       "        }\n    });\n});\n")
    _w(root, KO_MOD, '<div id="acme-popup-module" data-bind="visible: show"></div>\n')
    _w(root, POPUP_RESULT, POPUP_RESULT_T)
    # Acme_Off (disabled)
    _w(root, "app/code/Acme/Off/view/frontend/layout/find_result_index.xml",
       '<page><body><block name="off" template="Acme_Off::off.phtml"/></body></page>\n')
    _w(root, "app/code/Acme/Off/view/frontend/templates/off.phtml", '<div class="off">o</div>\n')
    # theme
    _w(root, FORM, FORM_T)
    _w(root, HEADER, '<header class="page-header">\n    <button class="find-toggle" onclick="toggleFind()">\n'
                     '        <i class="icon"></i>\n    </button>\n</header>\n')
    _w(root, KO_LIVE, """<!-- theme copy -->
<div id="acme-popup" class="acme-popup" data-bind="visible: show">
    <div class="no-result" data-bind="visible: !count()">No match</div>
</div>
""")
    _clear()
    return RepoAtCommit(root, C, worktree_is_commit=True)


@pytest.fixture()
def repo(tmp_path: Path) -> RepoAtCommit:
    return make_repo(tmp_path)


def _brief(reqs=None) -> ContextBrief:
    reqs = reqs or [
        Requirement(id="R1", text="results list", task_quote="results", pages=["/"], code=[f"{POPUP_RESULT}:2@{C}"]),
        Requirement(id="R2", text="suggestions while typing", task_quote="suggest", pages=["/"], code=[f"{FORM_MOD}:12-14@{C}"]),
    ]
    return ContextBrief(run_id="r", project="p", mode="task", task="t", url="https://shop.test/",
                        kb={"theme": "V/live", "commit": C}, stage={}, requirements=reqs, candidate_urls=["/"])


TH = ["V/live"]


# ----------------------------------------------------------------------------------------------------------------------
# form actions
# ----------------------------------------------------------------------------------------------------------------------
def test_form_action_branches_follow_assignments_helpers_and_config_defaults(repo):
    els = ep._scan(repo, FORM)
    rows = ep.form_actions(repo, FORM, els, TH)
    assert [(r["page"], r["page_handle"], r["default_taken"]) for r in rows] == [
        ("/find/result/", "find_result_index", True), ("/popupsearch/result/", "popupsearch_result_index", False)]
    default, other = rows
    assert default["form_eid"] == f"{FORM}:10" and default["setting"] == "acme_popup/general/own_page"
    assert default["setting_default"] is None  # no config.xml default: off
    assert default["condition"].startswith("not (if $helper->getConfigValue")
    assert f"{FORM}:6-6@{C}" in default["via"] and any(v.startswith(f"{SEARCH}/Helper/Data.php:6-9@") for v in default["via"])
    assert other["via"] == [f"{FORM}:4-4@{C}"]


def test_a_config_default_that_turns_the_setting_on_takes_the_other_branch(tmp_path):
    repo = make_repo(tmp_path, own_page_default="1")
    rows = ep.form_actions(repo, FORM, ep._scan(repo, FORM), TH)
    taken = {r["page"]: r["default_taken"] for r in rows}
    assert taken == {"/find/result/": False, "/popupsearch/result/": True}
    assert rows[0]["setting_default"] == "1" and f"{POPUP}/etc/config.xml:1@{C}" in rows[0]["cite"]


def test_a_form_without_action_submits_to_its_own_page(repo):
    _w(Path(repo.repo_dir), f"{THEME}/Acme_Search/templates/plain.phtml", '<form id="p" method="get"><input name="k"/></form>\n')
    (row,) = ep.form_actions(repo, f"{THEME}/Acme_Search/templates/plain.phtml",
                             ep.scan_text('<form id="p" method="get"><input name="k"/></form>\n', "x.phtml"), TH)
    assert row["page"] is None and row["default_taken"] and "own page" in row["note"].replace("page it is on", "own page")


# ----------------------------------------------------------------------------------------------------------------------
# pages, layout, live theme
# ----------------------------------------------------------------------------------------------------------------------
def test_page_templates_follow_updates_default_code_added_handles_removals_and_live_copies(repo):
    entries = ep.page_template_entries("/find/result/", repo, TH)
    files = [e["file"] for e in entries]
    own = [e["file"] for e in entries if not e["page_wide"]]
    gone = f"{SEARCH}/view/frontend/templates/gone.phtml"
    # page handle, then its <update>; a block that only a code-added handle removes stays (that handle may not be added)
    assert own == [CORE_RESULT, f"{SEARCH}/view/frontend/templates/common.phtml", gone]
    assert next(e for e in entries if e["file"] == gone)["maybe_removed_by"] == "acme_popup_hook"
    assert FORM in files and FORM_MOD not in files  # `default`, through the live theme copy
    assert f"{POPUP}/view/frontend/templates/popup.phtml" in files  # a handle an observer adds
    assert KO_LIVE in files and KO_MOD not in files  # a jsLayout component's KO template, theme override
    assert not any("off.phtml" in f for f in files)  # disabled module
    assert ep.page_templates("find_result_index", repo, TH) == files


def test_handles_for_home_page_routes_and_inference(repo):
    handle, basis = ep.resolve_handle("/", repo)
    assert handle == "home_index_index" and "web/default/front = 'home'" in basis
    assert ep.resolve_handle("/find/result/?q=x", repo)[0] == "find_result_index"
    assert ep.resolve_handle("/shop-by-x", repo) == (None, "")
    b = ep._PackBuilder(_brief(), repo, TH)
    info = b.page("/rewritten-url", [CORE_RESULT])
    assert info["handle"] == "find_result_index" and info["handle_basis"].startswith("inferred")


# ----------------------------------------------------------------------------------------------------------------------
# widgets and toggles
# ----------------------------------------------------------------------------------------------------------------------
def test_widget_bindings_alias_hook_ko_root_and_unbinding(repo):
    field = next(e for e in ep._scan(repo, FORM) if e.get("id") == "q")
    rows = ep.widget_bindings(repo, FORM, field, TH)
    alias = next(r for r in rows if r["via"] == "data-mage-init")
    assert alias["alias"] == "acmeQuick" and alias["js"] == f"{SEARCH}/view/frontend/web/js/quick.js"
    assert any(c.startswith(f"{SEARCH}/view/frontend/requirejs-config.js:1-1@") for c in alias["cite"])
    hook = {r["alias"]: r for r in rows if r["via"] == "layout hook"}
    assert set(hook) == {"acme_popup", "acmeBinder"}
    popup = hook["acme_popup"]
    assert popup["ko_template_live"] == KO_LIVE and popup["root_elements"] == [f"{KO_LIVE}:2"]
    assert popup["hooked_by"] == f"{POPUP}/view/frontend/layout/acme_popup_hook.xml:3"
    assert popup["unbinds_core"] and hook["acmeBinder"]["bound_by_selector"]
    assert popup["replaces_eids"] == [f"{FORM}:15"]  # the field's own widget container, not its form
    assert any(c.startswith(f"{POPUP}/view/frontend/web/js/binder.js:5-5@") for c in hook["acmeBinder"]["cite"])


def test_toggles_for_finds_the_function_and_its_trigger_in_another_template(repo):
    form = next(e for e in ep._scan(repo, FORM) if e["tag"] == "form")
    (t,) = ep.toggles_for(repo, FORM, form, TH)
    assert t["function"] == "toggleFind" and t["effect"] == "toggleClass on .find-form"
    assert t["applies_to"] == "div.find-form" and t["trigger_eid"] == f"{HEADER}:2"
    assert t["trigger_locator"] == "page.locator('button.find-toggle')"
    assert t["defined_at"] == f"{FORM}:20-20@{C}"


# ----------------------------------------------------------------------------------------------------------------------
# the pack
# ----------------------------------------------------------------------------------------------------------------------
def test_build_pack_links_the_default_page_and_flags_the_off_default_citation(repo):
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    r1, r2 = pack["requirements"]
    assert r1["pages"][0]["handle"] == "home_index_index"
    assert r1["forms"] == [f"{FORM}:10"]  # the header form reaches the page R1 cites
    (note,) = [n for n in r1["notes"] if n["kind"] == "cited_template_off_default_page"]
    assert note["template"] == POPUP_RESULT and note["default_page"] == "/find/result/"
    assert note["setting"] == "acme_popup/general/own_page"
    assert f"{CORE_RESULT}:2" in r1["eids"] and f"{CORE_RESULT}:6" in r1["eids"]  # core results and message
    assert {"kind": "cited_not_live", "cited": FORM_MOD, "live": FORM} in r2["notes"]
    assert any(w["root_elements"] == [f"{KO_LIVE}:2"] for w in r2["widgets"])
    assert r2["toggles"][0]["trigger_eid"] == f"{HEADER}:2"
    el = pack["elements"][f"{FORM}:12"]
    assert el["label"] == "Find a part" and el["constraints"]["required"] is True
    assert el["constraints"]["maxlength"] == {"computed": "$helper->getMaxLength()"}
    assert el["citation"] == f"{FORM}:12-12@{C}" and el["locators"][0] == "page.locator('#q')"
    assert KO_LIVE in pack["files"] and pack["files"][FORM] == len(FORM_T.splitlines())


def test_pack_and_prompt_view_are_identical_across_runs_and_capped(repo, tmp_path):
    a = ep.build_pack(_brief(), repo, TH, "V/live")
    ep.clear_caches()
    b = ep.build_pack(_brief(), RepoAtCommit(repo.repo_dir, C, worktree_is_commit=True), TH, "V/live")
    assert json.dumps(a, sort_keys=False) == json.dumps(b, sort_keys=False)
    full = ep.pack_for_prompt(a, max_chars=10 ** 6)
    small = ep.pack_for_prompt(a, max_chars=3000)
    assert full["dropped"] == 0 and small["dropped"] > 0
    assert small == ep.pack_for_prompt(b, max_chars=3000)
    r1 = next(r for r in full["requirements"] if r["id"] == "R1")
    assert r1["elements"][0] == f"{POPUP_RESULT}:2"  # the cited line first
    assert r1["elements"].index(f"{CORE_RESULT}:2") < r1["elements"].index(f"{SEARCH}/view/frontend/templates/common.phtml:1")
    assert full["forms"][f"{FORM}:10"][0]["default_taken"] is True
    assert full["widgets"][-1]["components"]


def test_seed_pack_covers_every_file(repo):
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    ledger = EvidenceLedger()
    assert ep.seed_pack(ledger, pack) == len(pack["files"])
    assert ledger.covers_code(KO_LIVE, 1, 4, C) and ledger.covers_code(FORM, 20, 20, C)
    assert ep.pack_citations(pack)[0].endswith(f"@{C}")


# ----------------------------------------------------------------------------------------------------------------------
# auto-fixes and ids
# ----------------------------------------------------------------------------------------------------------------------
def _map(targets, pages=()):
    out = ExplorerOutput.model_validate({"targets": targets, "pages": list(pages)})
    return map_from_output(out, _brief(), {})


def test_autofix_moves_off_default_targets_replaces_the_core_widget_and_fills_from_eids(repo):
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    m = _map([
        {"id": "T9", "requirement_ids": ["R1"], "page": "/popupsearch/result/?q={term}", "kind": "list",
         "locator": "page.locator('div.search.results.popup-results')", "code": [f"{POPUP_RESULT}:2-2@{C}"]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "message",
         "locator": "page.locator('div.message.notice')", "code": [f"{POPUP_RESULT}:4-4@{C}"]},
        {"id": "T3", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "element",
         "locator": "page.locator('h1.popup-only-title')", "code": [f"{POPUP_RESULT}:6-6@{C}"]},
        {"id": "T4", "requirement_ids": ["R2"], "page": "/", "kind": "element", "locator": "page.locator('#find_auto')",
         "code": [f"{FORM}:15-15@{C}"]},
        {"id": "T5", "requirement_ids": ["R2"], "page": "/", "kind": "field", "eid": f"{FORM}:12", "code": []},
    ])
    changes = autofix_map(m, _brief(), pack, repo, TH)
    t9, t2, t3, t4, t5 = m.targets
    assert t9.page == "/find/result/?q={term}" and t9.code == [f"{CORE_RESULT}:2-2@{C}"]
    assert t9.locator == "page.locator('div.search.results')" and t9.eid == f"{CORE_RESULT}:2"
    assert "acme_popup/general/own_page" in t9.note
    assert t2.code == [f"{CORE_RESULT}:6-6@{C}"] and t2.page == "/find/result/"
    assert t3.page == "/popupsearch/result/"  # nothing like it on the default page: left for the revision
    assert t4.kind == "widget" and t4.locator == "page.locator('#acme-popup')" and t4.code == [f"{KO_LIVE}:2-2@{C}"]
    assert t5.locator == "page.locator('#q')" and t5.code == [f"{FORM}:12-12@{C}"] and t5.constraints["required"]
    page = next(p for p in m.pages if p.path == "/find/result/")
    assert page.how_to_reach == ["/popupsearch/result/ instead when acme_popup/general/own_page is on (default None)"]
    fixes = [(c["target"], c["fix"]) for c in changes]
    assert ("T3", "page_move_skipped") in fixes and ("T4", "widget_replaced") in fixes
    assert ("T9", "page_moved_to_default_branch") in fixes


def test_validate_with_a_pack_runs_the_autofix_and_accepts_seeded_citations(repo):
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    ledger = EvidenceLedger()
    ep.seed_pack(ledger, pack)
    m = _map([{"id": "T1", "requirement_ids": ["R2"], "page": "/", "kind": "field", "eid": f"{FORM}:12"},
              {"id": "T2", "requirement_ids": ["R1"], "page": "/find/result/", "kind": "list", "eid": f"{CORE_RESULT}:2"}])
    validate_ui_map(m, _brief(), repo, ledger, TH, pack=pack)
    assert [t.code for t in m.targets] == [[f"{FORM}:12-12@{C}"], [f"{CORE_RESULT}:2-2@{C}"]]
    assert m.validation["autofixed"] and not m.validation["targets_rejected"] and m.validation["ok"]


def test_normalize_target_ids_orders_by_requirement_page_file_line(repo):
    m = _map([
        {"id": "X7", "requirement_ids": ["R10"], "page": "/", "code": [f"{FORM}:12-12@{C}"]},
        {"id": "T1", "requirement_ids": ["R2"], "page": "/b", "code": [f"{FORM}:15-15@{C}"]},
        {"id": "T2", "requirement_ids": ["R2"], "page": "/b", "code": [f"{FORM}:12-12@{C}"]},
        {"id": "Z", "requirement_ids": ["R2", "R1"], "page": "/z", "code": [f"{CORE_RESULT}:2-2@{C}"]},
    ])
    m.coverage = {"R2": ["T1", "T2"], "R10": ["X7"]}
    m.validation = {"locators_scoped": [{"target": "T2"}]}
    mapping = normalize_target_ids(m)
    assert mapping == {"Z": "T1", "T2": "T2", "T1": "T3", "X7": "T4"}
    assert [t.id for t in m.targets] == ["T1", "T2", "T3", "T4"]
    assert m.coverage == {"R2": ["T3", "T2"], "R10": ["T4"]} and m.validation["locators_scoped"] == [{"target": "T2"}]
    again = [t.model_dump() for t in m.targets]
    normalize_target_ids(m)
    assert [t.model_dump() for t in m.targets] == again  # idempotent


# ----------------------------------------------------------------------------------------------------------------------
# review regressions: several candidate themes, code-added handles, page moves, eids outside the pack, widgets, trimming
# ----------------------------------------------------------------------------------------------------------------------
def _add_themes(root: Path) -> None:
    """Two more stores' themes: W/other (no copy of the form: it renders the module's) and X/kid, a child of P/base,
    which has its own copy of the module's header template; W/other is a child of P/base too."""
    _w(root, "app/design/frontend/P/base/theme.xml", "<theme><title>base</title></theme>\n")
    _w(root, "app/design/frontend/W/other/theme.xml", "<theme><title>o</title><parent>P/base</parent></theme>\n")
    _w(root, "app/design/frontend/X/kid/theme.xml", "<theme><title>k</title><parent>P/base</parent></theme>\n")
    _w(root, "app/design/frontend/P/base/Acme_Search/templates/header.phtml", '<div class="header base">h</div>\n')
    _clear()


def test_with_several_candidate_themes_a_template_is_redirected_only_when_every_theme_agrees(repo):
    from src.qa_gen.agentic.explore_checks import _live_copy

    _add_themes(Path(repo.repo_dir))
    stores = ["V/live", "W/other"]
    # cited in one store's theme: live for that store, never moved to the other store's copy or to the core copy
    assert _live_copy(FORM, repo, stores) is None and ep.live_file(FORM, repo, stores) == FORM
    # the module copy is what W/other renders: live too
    assert ep.live_file(FORM_MOD, repo, stores) == FORM_MOD
    # every candidate renders the parent theme's copy: the module copy is not live anywhere
    core_header = f"{SEARCH}/view/frontend/templates/header.phtml"
    base_header = "app/design/frontend/P/base/Acme_Search/templates/header.phtml"
    assert ep.live_file(core_header, repo, ["W/other", "X/kid"]) == base_header
    assert ep.live_file(core_header, repo, ["V/live", "W/other"]) == core_header  # V/live renders the module copy
    # a configured theme still redirects
    assert ep.live_file(FORM_MOD, repo, ["V/live"]) == FORM
    # layout: each store's copy is listed, none is picked
    files = ep.page_templates("/find/result/", repo, stores)
    assert FORM in files and FORM_MOD in files


def test_with_no_configured_theme_the_pack_keeps_a_citation_in_a_candidate_theme(repo):
    _add_themes(Path(repo.repo_dir))
    stores = ["V/live", "W/other"]
    brief = _brief()
    brief.kb["theme"] = None
    pack = ep.build_pack(brief, repo, stores, None)
    r2 = pack["requirements"][1]
    assert not [n for n in r2["notes"] if n["kind"] == "cited_not_live"]  # FORM_MOD is what W/other renders
    m = _map([{"id": "T1", "requirement_ids": ["R2"], "page": "/", "kind": "field", "locator": "page.locator('#q')",
               "code": [f"{FORM}:12-12@{C}"]}])
    autofix_map(m, brief, pack, repo, stores)
    assert m.targets[0].code == [f"{FORM}:12-12@{C}"] and m.targets[0].eid == f"{FORM}:12"


def test_code_added_handles_skip_comments_and_respect_a_full_action_gate(repo):
    root = Path(repo.repo_dir)
    _w(root, f"{POPUP}/Observer/Gated.php", """<?php
class Gated
{
    public function execute($observer)
    {
        $fullActionName = $observer->getData('full_action_name');
        if ($fullActionName != 'popupsearch_result_index') {
            return $this;
        }
        $observer->getLayout()->getUpdate()->addHandle('acme_gated');
        // $observer->getLayout()->getUpdate()->addHandle('acme_commented');
        /* $observer->getLayout()->getUpdate()->addHandle('acme_block_comment'); */
        $url = 'http://example.test/#not-a-comment'; $observer->getLayout()->getUpdate()->addHandle('acme_after_url');
    }
}
""")
    for h in ("acme_gated", "acme_commented", "acme_block_comment", "acme_after_url"):
        _w(root, f"{POPUP}/view/frontend/layout/{h}.xml",
           f'<page><body><block name="{h}" template="Acme_Popup::{h}.phtml"/></body></page>\n')
        _w(root, f"{POPUP}/view/frontend/templates/{h}.phtml", f'<div class="{h}">x</div>\n')
    _clear()
    from src.qa_gen.agentic.context_checks import repo_key
    from src.qa_gen.agentic.explore_checks import code_added_handles

    added = code_added_handles(repo_key(repo))
    assert "acme_commented" not in added and "acme_block_comment" not in added
    assert added["acme_gated"]["only_for"] == ("popupsearch_result_index",) and added["acme_after_url"]["only_for"]
    assert added["acme_gated"]["cite"] == f"{POPUP}/Observer/Gated.php:10-10@{C}"
    on_find = [e["file"].rsplit("/", 1)[-1] for e in ep.page_template_entries("/find/result/", repo, TH)]
    on_popup = [e["file"].rsplit("/", 1)[-1] for e in ep.page_template_entries("/popupsearch/result/", repo, TH)]
    assert "acme_gated.phtml" not in on_find and "acme_gated.phtml" in on_popup
    assert not any("comment" in f for f in on_find + on_popup)


def test_page_move_keeps_an_element_the_default_page_renders_too_and_needs_a_strong_match(repo):
    root = Path(repo.repo_dir)
    # the setting page's own button shares only the generic class `action` with a button of the default page
    _w(root, POPUP_RESULT, POPUP_RESULT_T + '<button class="action popup-go">Go</button>\n')
    _w(root, CORE_RESULT, CORE_RESULT_T + '<button class="action tocart">Add to Cart</button>\n')
    _clear()
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    m = _map([
        # the header form's button, listed on the setting page: the default page renders the header too
        {"id": "T1", "requirement_ids": ["R1"], "page": "/popupsearch/result/?q=x", "kind": "button", "eid": f"{FORM}:16"},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "button", "eid": f"{POPUP_RESULT}:7"},
    ], pages=[{"path": "/popupsearch/result/", "requirement_ids": ["R1"]}])
    changes = autofix_map(m, _brief(), pack, repo, TH)
    t1, t2 = m.targets
    assert t1.page == "/find/result/?q=x" and t1.eid == f"{FORM}:16" and t1.code == [f"{FORM}:16-16@{C}"]
    assert t1.locator == "page.locator('#find_form').getByRole('button', { name: 'Find' })"
    assert t2.page == "/popupsearch/result/" and t2.eid == f"{POPUP_RESULT}:7"  # never swapped for 'Add to Cart'
    assert t2.code == [f"{POPUP_RESULT}:7-7@{C}"]
    fixes = [(c["target"], c["fix"]) for c in changes]
    assert ("T1", "page_moved_to_default_branch") in fixes and ("T2", "page_move_skipped") in fixes
    # the setting page stays while a target uses it, with only the requirements its targets serve
    assert [p.path for p in m.pages] == ["/popupsearch/result/", "/find/result/"]


def test_after_every_target_moved_the_setting_page_is_dropped_and_its_issue_clears(repo):
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    m = _map([{"id": "T1", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "list",
               "locator": "page.locator('div.search.results.popup-results')", "code": [f"{POPUP_RESULT}:2-2@{C}"]},
              {"id": "T2", "requirement_ids": ["R2"], "page": "/popupsearch/result/", "kind": "element",
               "locator": "page.locator('h1.popup-only-title')", "code": [f"{POPUP_RESULT}:6-6@{C}"]}],
             pages=[{"path": "/popupsearch/result/", "requirement_ids": ["R1", "R2"]}])
    autofix_map(m, _brief(), pack, repo, TH)
    assert [p.path for p in m.pages] == ["/popupsearch/result/", "/find/result/"]
    assert m.pages[0].requirement_ids == ["R2"]  # T2 (nothing like it on the default page) is still there
    m = _map([m.targets[0].model_dump()], pages=[{"path": "/popupsearch/result/", "requirement_ids": ["R1"]}])
    m.targets[0].page, m.targets[0].code, m.targets[0].eid = "/popupsearch/result/", [f"{POPUP_RESULT}:2-2@{C}"], None
    m.targets[0].locator = "page.locator('div.search.results.popup-results')"
    changes = autofix_map(m, _brief(), pack, repo, TH)
    assert [p.path for p in m.pages] == ["/find/result/"]
    assert ("pages", "page_dropped_after_move") in [(c["target"], c["fix"]) for c in changes]


def test_a_requirement_that_names_the_setting_page_keeps_its_targets_there(repo):
    reqs = [Requirement(id="R1", text="results on the popup search page", task_quote="results",
                        pages=["/popupsearch/result/"], code=[f"{POPUP_RESULT}:2@{C}"])]
    brief = ContextBrief(run_id="r", project="p", mode="task", task="t", url="https://shop.test/",
                         kb={"theme": "V/live", "commit": C}, stage={}, requirements=reqs, candidate_urls=["/"])
    pack = ep.build_pack(brief, repo, TH, "V/live")
    out = ExplorerOutput.model_validate({"targets": [
        {"id": "T1", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "list",
         "locator": "page.locator('div.search.results.popup-results')", "code": [f"{POPUP_RESULT}:2-2@{C}"]}]})
    m = map_from_output(out, brief, {})
    changes = autofix_map(m, brief, pack, repo, TH)
    assert m.targets[0].page == "/popupsearch/result/" and m.targets[0].code == [f"{POPUP_RESULT}:2-2@{C}"]
    (skip,) = [c for c in changes if c["fix"] == "page_move_skipped"]
    assert "R1 names /popupsearch/result/" in skip["note"]


def test_an_eid_ui_scan_gave_for_a_file_outside_the_pack_fills_the_target(repo):
    from src.qa_gen.agentic import explorer as ex
    from src.retrieval.evidence import clear_ledger, start_ledger

    extra = f"{THEME}/Acme_Search/templates/extra.phtml"
    _w(Path(repo.repo_dir), extra, '<div class="extra">\n    <a class="more-link" href="#">More</a>\n</div>\n')
    _clear()
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    assert extra not in pack["files"]
    ledger = start_ledger()
    try:
        ep.seed_pack(ledger, pack)
        row = next(e for e in ex.scan_for_agent(repo, extra, TH, "V/live")["elements"] if e["tag"] == "a")
        for with_pack in (pack, None):
            m = _map([{"id": "T1", "requirement_ids": ["R2"], "page": "/", "kind": "link", "eid": row["eid"]},
                      {"id": "T2", "requirement_ids": ["R2"], "page": "/", "kind": "link", "eid": f"{extra}:9"}])
            validate_ui_map(m, _brief(), repo, ledger, TH, pack=with_pack)
            (t,) = m.targets
            assert t.eid == f"{extra}:2" and t.code == [f"{extra}:2-2@{C}"] and t.locator == row["locators"][0]
            fixes = [(x["target"], x["fix"]) for x in m.validation["autofixed"]]
            assert ("T1", "eid_from_scan") in fixes and ("T2", "eid_unknown") in fixes
            assert [x["target"] for x in m.validation["targets_rejected"]] == ["T2"]  # an eid that names nothing
    finally:
        clear_ledger()


def test_widget_replacement_is_skipped_when_two_components_of_the_hook_draw_templates(repo):
    root = Path(repo.repo_dir)
    hook = f"{POPUP}/view/frontend/layout/acme_popup_hook.xml"
    text = (root / hook).read_text(encoding="utf-8").replace(
        '<item name="acmeBinder" xsi:type="array">',
        '<item name="a_recent" xsi:type="array">\n'
        '                                <item name="component" xsi:type="string">Acme_Popup/js/recent</item>\n'
        '                                <item name="template" xsi:type="string">Acme_Popup/recent</item>\n'
        '                            </item>\n'
        '                            <item name="acmeBinder" xsi:type="array">')
    _w(root, hook, text)
    _w(root, f"{POPUP}/view/frontend/web/template/recent.html", '<ul class="recent-queries"><li>q</li></ul>\n')
    _w(root, f"{POPUP}/view/frontend/web/js/recent.js", "define(['uiComponent'], function (C) { return C.extend({}); });\n")
    _clear()
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    m = _map([{"id": "T4", "requirement_ids": ["R2"], "page": "/", "kind": "element", "locator": "page.locator('#find_auto')",
               "code": [f"{FORM}:15-15@{C}"]}])
    changes = autofix_map(m, _brief(), pack, repo, TH)
    assert m.targets[0].kind == "element" and m.targets[0].eid == f"{FORM}:15"
    (amb,) = [c for c in changes if c["fix"] == "widget_replace_ambiguous"]
    assert "a_recent" in amb["note"] and "acme_popup" in amb["note"]


def test_pack_trimming_never_drops_cited_elements_or_widget_roots(repo):
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    tiny = ep.pack_for_prompt(pack, max_chars=10)
    for q, r in zip(tiny["requirements"], pack["requirements"]):
        roots = {e for w in r["widgets"] if not w.get("nested") for e in w["root_elements"]}
        assert set(r["cited_eids"]) | roots <= set(q["elements"])
        assert set(q["elements"]) == set(r["cited_eids"]) | roots  # everything else trimmed
    assert tiny["over_budget"] and set(tiny["elements"]) >= set(pack["requirements"][0]["cited_eids"])
    assert "over_budget" not in ep.pack_for_prompt(pack, max_chars=10 ** 6)


def test_findings_about_rejected_targets_do_not_take_the_new_ids(repo):
    m = _map([{"id": "T2", "requirement_ids": ["R1"], "page": "/", "code": [f"{FORM}:12-12@{C}"]}])
    m.validation = {"targets_rejected": [{"target": "T1", "reason": "no valid KB citation"}],
                    "citations_dropped": [{"target": "T1", "citation": "x", "problem": "not_retrieved"}],
                    "locators_scoped": [{"target": "T2"}]}
    m.coverage = {"R1": ["T2"]}
    normalize_target_ids(m)
    assert m.targets[0].id == "T1" and m.validation["locators_scoped"] == [{"target": "T1"}]
    assert m.validation["targets_rejected"][0]["target"] == "rejected:T1"
    assert m.validation["citations_dropped"][0]["target"] == "rejected:T1"
    normalize_target_ids(m)
    assert m.validation["targets_rejected"][0]["target"] == "rejected:T1"  # idempotent


@pytest.mark.parametrize("code, only, skip", [
    ("if ($n == 'a_b_c') { $l->addHandle('h'); }", ("a_b_c",), ()),
    ("if ($n === 'a_b_c') { $l->addHandle('h'); }", ("a_b_c",), ()),
    ("if ($n != 'a_b_c') { $l->addHandle('h'); }", (), ("a_b_c",)),
    ("if ($n !== 'a_b_c') { $l->addHandle('h'); }", (), ("a_b_c",)),
    ("if ($n <> 'a_b_c') { $l->addHandle('h'); }", (), ("a_b_c",)),
    ("if ('a_b_c' != $n) { $l->addHandle('h'); }", (), ("a_b_c",)),
    # guards that leave: the handle is added when the comparison is false
    ("if ($n == 'a_b_c') { return; }\n$l->addHandle('h');", (), ("a_b_c",)),
    ("if ($n === 'a_b_c') return $this;\n$l->addHandle('h');", (), ("a_b_c",)),
    ("foreach ($xs as $x) { if ($n == 'a_b_c') { continue; } $l->addHandle('h'); }", (), ("a_b_c",)),
    ("if ($n != 'a_b_c') { return; }\n$l->addHandle('h');", ("a_b_c",), ()),
    ("if ($n !== 'a_b_c') { return $this; }\n$l->addHandle('h');", ("a_b_c",), ()),
    ("if (!in_array($n, ['p_q_r', 's_t_u'])) { return; }\n$l->addHandle('h');", ("p_q_r", "s_t_u"), ()),
    ("if (in_array($n, ['p_q_r', 's_t_u'], true)) { return; }\n$l->addHandle('h');", (), ("p_q_r", "s_t_u")),
    ("if (in_array($n, ['p_q_r'])) { $l->addHandle('h'); }", ("p_q_r",), ()),
    ("if (!in_array($n, ['p_q_r'])) { $l->addHandle('h'); }", (), ("p_q_r",)),
    ("if ($n == 'a_b_c' || $n == 'd_e_f') { return; }\n$l->addHandle('h');", (), ("a_b_c", "d_e_f")),
    ("$l->addHandle('h');", (), ()),
])
def test_full_action_gate_reads_the_direction_of_the_comparison(code, only, skip):
    from src.qa_gen.agentic.explore_checks import _full_action_gate

    assert _full_action_gate("$n = $observer->getData('full_action_name');\n" + code) == (only, skip)
    assert _full_action_gate(code.replace("$n", "$request->getFullActionName()")) == (only, skip)


def test_a_handle_added_everywhere_but_one_page_applies_to_the_other_pages(repo):
    from src.qa_gen.agentic.context_checks import repo_key
    from src.qa_gen.agentic.explore_checks import code_added_handles, code_handle_applies

    root = Path(repo.repo_dir)
    _w(root, f"{POPUP}/Observer/Skip.php", """<?php
class Skip
{
    public function execute($observer)
    {
        $name = $observer->getFullActionName();
        if ($name == 'popupsearch_result_index') {
            return;
        }
        $observer->getLayout()->getUpdate()->addHandle('acme_skip');
    }
}
""")
    _w(root, f"{POPUP}/view/frontend/layout/acme_skip.xml",
       '<page><body><block name="acme.skip" template="Acme_Popup::skip.phtml"/></body></page>\n')
    _w(root, f"{POPUP}/view/frontend/templates/skip.phtml", '<div class="acme-skip">x</div>\n')
    _clear()
    info = code_added_handles(repo_key(repo))["acme_skip"]
    assert info["only_for"] == () and info["except_for"] == ("popupsearch_result_index",)
    assert not code_handle_applies(info, "popupsearch_result_index") and code_handle_applies(info, "find_result_index")
    on_find = [e["file"].rsplit("/", 1)[-1] for e in ep.page_template_entries("/find/result/", repo, TH)]
    on_popup = [e["file"].rsplit("/", 1)[-1] for e in ep.page_template_entries("/popupsearch/result/", repo, TH)]
    assert "skip.phtml" in on_find and "skip.phtml" not in on_popup


def test_strong_locator_ignores_generic_attributes_and_keeps_identity_ones():
    from src.qa_gen.agentic.explore_checks import _strong_locator

    for weak in ("button[type=\"submit\"]", "input[type='text']", "input[type=text]", "button", "input[name]", ".action",
                 "a[role=button]", "input[value=Go]", "div[class]", "button.primary[type=submit]",
                 "input[data-x]", "a[data-role=true]"):
        assert not _strong_locator(f"page.locator('{weak}')" if "'" not in weak else f"page.locator({weak!r})"), weak
    for strong in ("#q", "input[name=q]", "a[href=\"/brands\"]", "div[data-role=popup]", "button[aria-label=Search]",
                   "li[data-test-id=row]", "div.find-auto", "input[placeholder='Find']"):
        assert _strong_locator(f"page.locator('{strong}')" if "'" not in strong else f"page.locator({strong!r})"), strong
    assert _strong_locator("page.getByRole('button', { name: 'Find' })") and not _strong_locator("page.getByRole('button')")
    assert _strong_locator("page.getByLabel('Find')") and _strong_locator("page.getByText('Find')")


def test_a_target_whose_locator_reaches_nothing_on_its_cited_lines_is_not_moved_to_another_page(repo):
    root = Path(repo.repo_dir)
    _w(root, CORE_RESULT, CORE_RESULT_T + '<button type="submit" class="go">Search</button>\n<input type="text" name="zz"/>\n')
    _clear()
    pack = ep.build_pack(_brief(), repo, TH, "V/live")
    m = _map([
        {"id": "T1", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "button",
         "locator": "page.locator('button[type=\"submit\"]')", "code": [f"{POPUP_RESULT}:2-2@{C}"]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/popupsearch/result/", "kind": "field",
         "locator": "page.locator('input[type=\"text\"]')", "code": [f"{POPUP_RESULT}:2-2@{C}"]},
    ], pages=[{"path": "/popupsearch/result/", "requirement_ids": ["R1"]}])
    changes = autofix_map(m, _brief(), pack, repo, TH)
    assert [t.page for t in m.targets] == ["/popupsearch/result/"] * 2
    assert all(t.code == [f"{POPUP_RESULT}:2-2@{C}"] for t in m.targets)
    skipped = [c for c in changes if c["fix"] == "page_move_skipped"]
    assert [c["target"] for c in skipped] == ["T1", "T2"] and "does not reach" in skipped[0]["note"]
    assert not [c for c in changes if c["fix"] == "page_moved_to_default_branch"]


def test_widget_replacement_with_no_configured_theme_counts_every_theme_copy_before_it_picks(repo):
    root = Path(repo.repo_dir)
    _add_themes(root)
    brief = _brief()
    brief.kb["theme"] = None
    target = [{"id": "T4", "requirement_ids": ["R2"], "page": "/", "kind": "element", "locator": "page.locator('#find_auto')",
               "code": [f"{FORM}:15-15@{C}"]}]
    # 1. one component, but each store renders its own copy of its template: the popup root depends on the store
    other_copy = "app/design/frontend/W/other/Acme_Popup/web/template/popup.html"
    _w(root, other_copy, '<div id="other-popup" data-bind="visible: show"></div>\n')
    _clear()
    stores = ["V/live", "W/other"]
    pack = ep.build_pack(brief, repo, stores, None)
    m = _map(target)
    changes = autofix_map(m, brief, pack, repo, stores)
    assert m.targets[0].kind == "element" and m.targets[0].eid == f"{FORM}:15"
    (amb,) = [c for c in changes if c["fix"] == "widget_replace_ambiguous"]
    assert "popup.html" in amb["note"] and not [c for c in changes if c["fix"] == "widget_replaced"]
    # with a configured theme the same hook still resolves to that theme's copy
    pack = ep.build_pack(_brief(), repo, ["V/live"], "V/live")
    m = _map(target)
    assert [c["fix"] for c in autofix_map(m, _brief(), pack, repo, ["V/live"]) if c["fix"].startswith("widget")] == ["widget_replaced"]
    # 2. a second component of the hook draws a template that exists in two themes: it must count as a rival even though
    #    it has no single live copy (it used to be dropped before the uniqueness count, so the first one was picked)
    (root / other_copy).unlink()
    hook = f"{POPUP}/view/frontend/layout/acme_popup_hook.xml"
    text = (root / hook).read_text(encoding="utf-8").replace(
        '<item name="acmeBinder" xsi:type="array">',
        '<item name="a_recent" xsi:type="array">\n'
        '                                <item name="component" xsi:type="string">Acme_Popup/js/recent</item>\n'
        '                                <item name="template" xsi:type="string">Acme_Popup/recent</item>\n'
        '                            </item>\n'
        '                            <item name="acmeBinder" xsi:type="array">')
    _w(root, hook, text)
    _w(root, f"{POPUP}/view/frontend/web/js/recent.js", "define(['uiComponent'], function (C) { return C.extend({}); });\n")
    _w(root, f"{POPUP}/view/frontend/web/template/recent.html", '<ul class="recent-queries"><li>q</li></ul>\n')
    for theme in ("W/other", "X/kid"):
        _w(root, f"app/design/frontend/{theme}/Acme_Popup/web/template/recent.html", f'<ul class="recent-{theme[0].lower()}"></ul>\n')
    _clear()
    stores = ["W/other", "X/kid"]
    pack = ep.build_pack(brief, repo, stores, None)
    m = _map([{"id": "T4", "requirement_ids": ["R2"], "page": "/", "kind": "element",
               "locator": "page.locator('#find_auto')", "code": [f"{FORM_MOD}:15-15@{C}"]}])
    changes = autofix_map(m, brief, pack, repo, stores)
    assert m.targets[0].kind == "element"
    (amb,) = [c for c in changes if c["fix"] == "widget_replace_ambiguous"]
    assert "a_recent" in amb["note"] and "acme_popup" in amb["note"]


def test_js_and_requirejs_aliases_do_not_follow_only_the_first_or_last_candidate_theme(repo):
    root = Path(repo.repo_dir)
    _add_themes(root)
    mod_js = f"{POPUP}/view/frontend/web/js/popup.js"
    live_js = f"{THEME}/Acme_Popup/web/js/popup.js"
    _w(root, live_js, "define(['uiComponent'], function (C) { return C.extend({}); });\n")
    _w(root, "app/design/frontend/X/kid/requirejs-config.js", "var config = { map: { '*': { acmeQuick: 'Acme_Search/js/other' } } };\n")
    _clear()
    # a file every candidate loads is certain; different files per store are not picked between
    assert ep.js_files("Acme_Popup/js/popup", repo, ["V/live"]) == [live_js]
    assert ep.js_files("Acme_Popup/js/popup", repo, ["W/other", "X/kid"]) == [mod_js]
    assert ep.js_file("Acme_Popup/js/popup", repo, ["W/other", "X/kid"]) == mod_js
    assert ep.js_files("Acme_Popup/js/popup", repo, ["V/live", "W/other"]) == [live_js, mod_js]
    assert ep.js_file("Acme_Popup/js/popup", repo, ["V/live", "W/other"]) is None
    assert ep.js_file("Acme_Popup/js/none", repo, ["V/live"]) is None
    # a requirejs alias that only one candidate maps differently stays unresolved; one theme alone keeps its mapping
    assert ep.resolve_alias("acmeQuick", repo, ["X/kid"])[0] == "Acme_Search/js/other"
    assert ep.resolve_alias("acmeQuick", repo, ["V/live"])[0] == "Acme_Search/js/quick"
    assert ep.resolve_alias("acmeQuick", repo, ["V/live", "W/other"])[0] == "Acme_Search/js/quick"  # nobody overrides it
    assert ep.resolve_alias("acmeQuick", repo, ["V/live", "X/kid"]) == ("acmeQuick", None)
    assert ep.resolve_alias("acmeQuick", repo, ["X/kid", "V/live"]) == ("acmeQuick", None)  # not the order's last theme
    # the validation scans share the pack's cache
    from src.qa_gen.agentic.explore_checks import _Scans

    scans = _Scans(repo)
    assert scans.get(FORM) == ep._scan(repo, FORM) and scans.get(FORM) is not None and scans.get("nope/x.phtml") is None
    assert scans.get(FORM)[0] is ep._scan(repo, FORM)[0]
