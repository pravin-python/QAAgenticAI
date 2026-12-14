"""Offline tests of the stage 2 repairs found in live runs: eid vs locator, a wrapper instead of the control, two targets
on one element, script-written validation messages, generated-file citations, templates of other pages, unchanged
revision rounds, and the live probe's code candidates and per-requirement verdict. No network, no model, no git commits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.qa_gen.agentic import explorer as ex
from src.qa_gen.agentic import live_probe
from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.explore_checks import _placed_on_page, issues_for_revision, kind_fits, validate_ui_map
from src.qa_gen.agentic.explore_stage import map_from_output, write_map
from src.qa_gen.agentic.models import ContextBrief, ExplorerOutput, Requirement, UiMap, UiTarget

C = "abc1234567"
MODULE = "app/code/Acme/Account"
REG = f"{MODULE}/view/frontend/templates/register.phtml"
FORGOT = f"{MODULE}/view/frontend/templates/forgot.phtml"
HEADER = f"{MODULE}/view/frontend/templates/login_header.phtml"
LOGIN = f"{MODULE}/view/frontend/templates/login.phtml"
VALIDATION = "lib/web/mage/validation.js"

REG_T = """<form id="form-validate" class="form create account" method="post">
    <div class="field email required">
        <label for="email_address"><span><?php echo __('Email') ?></span></label>
        <div class="control">
            <input type="email" name="email" id="email_address" class="input-text" data-validate="{required:true, 'validate-email':true}"/>
        </div>
    </div>
    <div class="actions-toolbar">
        <div class="primary">
            <button type="submit" class="action submit primary" title="<?php echo __('Create an Account') ?>"><span><?php echo __('Create an Account') ?></span></button>
        </div>
        <div class="secondary">
            <a class="action back" href="<?= $block->getBackUrl() ?>"><span><?php echo __('Back') ?></span></a>
        </div>
    </div>
</form>
"""
FORGOT_T = """<form id="forgot-form" method="post">
    <input type="email" name="email" id="email_address" data-validate="{required:true}"/>
</form>
"""
HEADER_T = """<form id="header-login" method="post">
    <input type="email" name="login[username]" id="email_header" data-validate="{required:true}"/>
</form>
"""
LOGIN_T = """<form id="login-form" method="post">
    <input type="email" name="login[username]" id="email" data-validate="{required:true}"/>
</form>
"""
VALIDATION_JS = """define(['jquery'], function ($) {
    function showLabel(element, message) {
        label = this.errorsFor(element);
        if (!label.attr('id')) {
            label.attr('id', this.idOrName(element) + '-error');
        }
    }
});
"""
PARENT = f"{MODULE}/view/frontend/templates/parent.phtml"
PARENT_T = """<div class="wrap">
<?php echo $block->getLayout()->createBlock('Acme\\Account\\Block\\Widget\\Name')->setObject($x)->toHtml() ?>
<?php echo $block->getLayout()->createBlock(\\Acme\\Account\\Block\\Map::class)->setTemplate('Acme_Account::map.phtml')->toHtml() ?>
</div>
"""
NAME_PHP = """<?php
class Name extends AbstractWidget {
    public function _construct() { parent::_construct(); $this->setTemplate('Acme_Account::widget/name.phtml'); }
}
"""
REG_LAYOUT = f"""<page><body><referenceContainer name="content">
<block class="X" name="reg" template="Acme_Account::register.phtml"/></referenceContainer></body></page>
"""
FORGOT_LAYOUT = """<page><body><referenceContainer name="content">
<block class="X" name="forgot" template="Acme_Account::forgot.phtml"/></referenceContainer></body></page>
"""


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> RepoAtCommit:
    from src.qa_gen.agentic import explore_checks as ec
    from src.qa_gen.agentic import explore_pack as ep
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs

    _w(tmp_path, f"{MODULE}/registration.php",
       "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Account', __DIR__);\n")
    _w(tmp_path, "app/etc/config.php", "<?php\nreturn ['modules' => [\n'Acme_Account' => 1,\n]];\n")
    for rel, text in ((REG, REG_T), (FORGOT, FORGOT_T), (HEADER, HEADER_T), (LOGIN, LOGIN_T), (VALIDATION, VALIDATION_JS), (PARENT, PARENT_T),
                      (f"{MODULE}/Block/Widget/Name.php", NAME_PHP),
                      (f"{MODULE}/view/frontend/templates/widget/name.phtml", '<input id="firstname" name="firstname"/>\n'),
                      (f"{MODULE}/view/frontend/templates/map.phtml", '<div id="map"></div>\n'),
                      (f"{MODULE}/view/frontend/layout/acme_account_create.xml", REG_LAYOUT),
                      (f"{MODULE}/view/frontend/layout/acme_account_forgot.xml", FORGOT_LAYOUT)):
        _w(tmp_path, rel, text)
    th._themes.cache_clear()
    _module_dirs.cache_clear()
    ec._template_handles.cache_clear()
    ec._validator_message_id.cache_clear()
    ep.clear_caches()
    return RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def _brief(text: str = "Submitting an invalid email shows the invalid email error; Back returns to login") -> ContextBrief:
    return ContextBrief(run_id="r", project="p", mode="task", task="t", url="https://shop.test/account/create",
                        kb={"commit": C}, stage={}, candidate_urls=["/account/create"],
                        requirements=[Requirement(id="R1", text=text, task_quote="t", pages=["/account/create"],
                                                  code=[f"{REG}:5-5@{C}"])])


def _check(repo, *targets, brief=None):
    brief = brief or _brief()
    out = ExplorerOutput.model_validate({"targets": list(targets)})
    m = map_from_output(out, brief, {})
    validate_ui_map(m, brief, repo, None, [], pack=None)
    return m


def _t(tid, kind, line, locator=None, name="", **kw):
    d = {"id": tid, "requirement_ids": ["R1"], "page": "/account/create", "kind": kind, "name": name,
         "eid": f"{REG}:{line}", "code": [f"{REG}:{line}-{line}@{C}"]}
    if locator:
        d["locator"] = locator
    d.update(kw)
    return d


def _fixes(m, fix):
    return [x for x in m.validation["autofixed"] if x["fix"] == fix]


# ----------------------------------------------------------------------------------------------------------------------
# which element a target means
# ----------------------------------------------------------------------------------------------------------------------
def test_the_locator_wins_when_it_names_another_real_element_than_the_eid(repo):
    # seen live: 'Back link' carried the submit button's eid (two lines off); code copied the button's locator over the
    # right one, and the case clicked submit instead of Back
    m = _check(repo, _t("T1", "link", 10, "page.getByRole('link', { name: 'Back' })", name="Back link"))
    t = m.targets[0]
    assert t.eid == f"{REG}:13" and "link" in t.locator and "Back" in t.locator
    assert _fixes(m, "eid_follows_locator") and not m.validation["eid_locator_conflicts"]


def test_a_made_up_locator_on_a_fitting_name_keeps_the_eid_silently_and_a_misfit_name_is_asked(repo):
    ok = _check(repo, _t("T1", "button", 10, "page.locator('#no-such')", name="Create an Account button"))
    assert ok.targets[0].eid == f"{REG}:10" and not ok.validation["eid_locator_conflicts"]
    bad = _check(repo, _t("T1", "button", 10, "page.locator('#no-such')", name="Rating selector"))
    assert bad.validation["eid_locator_conflicts"] and "does not reach its eid" in " ".join(issues_for_revision(bad))


def test_a_wrapper_is_replaced_by_the_one_control_of_the_kind_inside_it(repo):
    # seen live: 'Reset My Password button' -> div.primary, 'Email field' -> div.field.email
    m = _check(repo, _t("T1", "button", 9, "page.locator('div.primary')", name="Create button"),
               _t("T2", "field", 2, "page.locator('div.email.required')", name="Email field"))
    by = {t.name: t for t in m.targets if not t.runtime}
    assert by["Create button"].eid == f"{REG}:10" and by["Email field"].eid == f"{REG}:5"
    assert len(_fixes(m, "kind_fit_inside")) == 2
    assert kind_fits("button", {"tag": "div"}) is False and kind_fits("field", {"tag": "input", "type": "submit"}) is False
    assert kind_fits("message", {"tag": "div"}) is None


def test_two_targets_on_one_element_merge_when_alike_and_block_when_not(repo):
    same = _check(repo, _t("T1", "field", 5, "page.locator('#email_address')", name="Email"),
                  _t("T2", "field", 5, "page.locator('#email_address')", name="Email input", requirement_ids=["R1"]))
    assert len([t for t in same.targets if not t.runtime]) == 1 and same.validation["targets_merged"]
    clash = _check(repo, _t("T1", "button", 10, "page.locator('button.action.submit')", name="Submit"),
                   {**_t("T2", "element", 10, "page.locator('button.action.submit')", name="Toolbar")})
    assert clash.validation["targets_share_locator"] and clash.validation["ok"] is False
    assert any("have the same locator" in i for i in issues_for_revision(clash))


# ----------------------------------------------------------------------------------------------------------------------
# validation messages written by a script
# ----------------------------------------------------------------------------------------------------------------------
def test_a_validated_field_gets_its_runtime_message_target_from_the_sites_validator(repo):
    m = _check(repo, _t("T1", "field", 5, "page.locator('#email_address')", name="Email field"))
    msg = next(t for t in m.targets if t.runtime)
    assert msg.kind == "message" and msg.locator == "page.locator('#email_address-error')"
    assert msg.for_target == "T1" and msg.code[0].startswith(f"{VALIDATION}:5-5@")
    assert m.validation["runtime_messages_added"] and m.validation["ok"]


def test_no_message_target_when_the_requirement_is_not_about_a_message_or_no_validator_exists(repo, tmp_path):
    m = _check(repo, _t("T1", "field", 5, "page.locator('#email_address')", name="Email field"),
               brief=_brief("The email box is on the page"))
    assert not [t for t in m.targets if t.runtime]
    (tmp_path / VALIDATION).unlink()
    from src.qa_gen.agentic import explore_checks as ec

    ec._validator_message_id.cache_clear()
    m2 = _check(repo, _t("T1", "field", 5, "page.locator('#email_address')", name="Email field"))
    assert not [t for t in m2.targets if t.runtime]  # nothing is invented without the validator's code


def test_the_designer_reads_a_field_message_from_its_message_target_not_the_field_value(repo):
    from src.qa_gen.agentic.design_checks import autofix_cases
    from src.qa_gen.agentic.models import DesignerOutput
    from src.qa_gen.agentic.design_checks import set_from_output

    m = _check(repo, _t("T1", "field", 5, "page.locator('#email_address')", name="Email field"),
               _t("T2", "button", 10, None, name="Create an Account button"))
    msg = next(t for t in m.targets if t.runtime)
    case = {"id": "C1", "title": "bad email", "type": "negative", "requirement_ids": ["R1"],
            "steps": [{"action": "goto", "url": "/account/create"}, {"action": "fill", "target": "T1", "data": "x"},
                      {"action": "click", "target": "T2"}],
            "assertions": [{"kind": "text_contains", "target": "T1", "expected": "Please enter a valid email address",
                            "source": "task", "ref": "shows the invalid email error"}]}
    cs = set_from_output(DesignerOutput.model_validate({"cases": [case]}), _brief(), m, {}, None)
    autofix_cases(cs, _brief(), m, repo, None)
    a = cs.cases[0].assertions[0]
    assert a.target == msg.id and a.kind == "text_contains" and a.locator == msg.locator


# ----------------------------------------------------------------------------------------------------------------------
# citations, other pages, revision rounds
# ----------------------------------------------------------------------------------------------------------------------
def test_a_generated_copy_citation_is_moved_to_the_source_file(repo):
    t = _t("T1", "field", 5, "page.locator('#email_address')", name="Email field")
    t["code"] = [f"var/view_preprocessed/pub/static/{REG}:5-5@{C}"]
    t["eid"] = f"var/view_preprocessed/pub/static/{REG}:5"
    m = _check(repo, t)
    field = next(x for x in m.targets if not x.runtime)
    assert field.code[0] == f"{REG}:5-5@{C}" and not m.validation["citations_dropped"]
    assert _fixes(m, "citation_normalized")


def test_a_template_layout_puts_on_another_page_is_no_clash(repo):
    assert _placed_on_page(FORGOT, "acme_account_create", repo) is False
    assert _placed_on_page(FORGOT, "acme_account_forgot", repo) is True
    assert _placed_on_page(FORGOT, None, repo) is True and _placed_on_page(HEADER, "acme_account_create", repo) is True


def test_the_explorer_stops_revising_when_the_issues_do_not_change(monkeypatch):
    prompts = []
    answer = json.dumps({"targets": [{"id": "T1", "requirement_ids": ["R1"], "page": "/x"}]})

    async def fake_run(agent, flow):
        async def turn(p):
            prompts.append(p)
            return answer
        return await flow(turn)

    monkeypatch.setattr(ex, "build_explorer", lambda *a, **k: None)
    monkeypatch.setattr(ex, "_run", fake_run)
    monkeypatch.setenv("QA_EXPLORER_ROUNDS", "5")
    out, info = ex.explore("p", _brief(), lambda o: ["T1: the same unfixable problem"])
    assert out is not None and len(prompts) == 2 and info["stopped_unchanged"] == 2


# ----------------------------------------------------------------------------------------------------------------------
# live probe
# ----------------------------------------------------------------------------------------------------------------------
def _probe_run(tmp_path: Path, targets) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    write_map(UiMap(run_id="r", project="p", kb={}, stage={}, targets=targets), run)
    return run


def test_probe_skips_runtime_targets_and_passes_code_candidates():
    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[
        UiTarget(id="T1", page="/", kind="field", locator="page.locator('#a')", code=["a.phtml:1-1@abc"]),
        UiTarget(id="T2", page="/", kind="message", locator="page.locator('#a-error')", code=["v.js:1-1@abc"], runtime=True)])
    pages = live_probe.probe_inputs(m, {"T1": [{"locator": "page.locator('#b')", "eid": "b.phtml:1", "citation": "c"}]})
    assert [t["id"] for t in pages[0]["targets"]] == ["T1"]
    assert pages[0]["targets"][0]["candidates"] == [{"locator": "page.locator('#b')"}]


def test_probe_moves_a_target_to_the_code_candidate_the_live_page_renders(tmp_path, monkeypatch):
    # seen live: the header mini-login field mapped on the login page (count 0); the login form's own field is there
    run = _probe_run(tmp_path, [UiTarget(id="T1", requirement_ids=["R1"], page="/login", kind="field",
                                         locator="page.locator('#email_header')", eid=f"{HEADER}:2",
                                         code=[f"{HEADER}:2-2@{C}"])])
    cand = {"locator": "page.locator('#email')", "eid": f"{LOGIN}:2", "citation": f"{LOGIN}:2-2@{C}"}
    monkeypatch.setattr(live_probe, "code_candidates", lambda m, d: {"T1": [cand]})

    def fake(cfg, out):
        c = json.loads(Path(cfg).read_text())
        assert c["pages"][0]["targets"][0]["candidates"] == [{"locator": "page.locator('#email')"}]
        Path(out).write_text(json.dumps({"pages": {"/login": {"status": 200}}, "targets": {"T1": {
            "count": 1, "visible": True, "working_locator": "page.locator('#email')", "working_from": "code_candidate",
            "candidate": 0}}}))

    res = live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)
    t = UiMap.model_validate(json.loads((run / "ui_map.json").read_text())).targets[0]
    assert t.locator == "page.locator('#email')" and t.eid == f"{LOGIN}:2" and t.code == [f"{LOGIN}:2-2@{C}"]
    assert t.alternatives[0] == "page.locator('#email_header')" and res["requirements_absent_live"] == []


def test_a_requirement_whose_elements_are_all_missing_live_is_reported(tmp_path, monkeypatch):
    # seen live: a store with reviews off; every review target matched nothing, yet cases were planned for them
    run = _probe_run(tmp_path, [
        UiTarget(id="T1", requirement_ids=["R1"], page="/p", kind="field", locator="page.locator('#qty')", code=["a:1-1@abc"]),
        UiTarget(id="T2", requirement_ids=["R2"], page="/p", kind="form", locator="page.locator('#review-form')", code=["a:1-1@abc"]),
        UiTarget(id="T3", requirement_ids=["R2"], page="/p", kind="field", locator="page.locator('#nick')", code=["a:1-1@abc"])])
    monkeypatch.setattr(live_probe, "code_candidates", lambda m, d: {})

    def fake(cfg, out):
        Path(out).write_text(json.dumps({"pages": {"/p": {"status": 200}}, "targets": {
            "T1": {"count": 1, "visible": True}, "T2": {"count": 0, "visible": False, "matches_nothing": True},
            "T3": {"count": 0, "visible": False, "matches_nothing": True}}}))

    res = live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)
    m = UiMap.model_validate(json.loads((run / "ui_map.json").read_text()))
    assert res["requirements_absent_live"] == ["R2"] and m.validation["live"]["requirements_absent_live"] == ["R2"]
    assert "none of R2's elements" in (m.targets[1].note or "") and "none of" not in (m.targets[0].note or "")


def test_templates_a_template_renders_through_blocks_it_creates_in_php_are_found(repo):
    # seen live: the register form draws first / last name with createBlock(...Widget\\Name); layout XML never names
    # that template, so the name fields were on no page of the evidence pack
    from src.qa_gen.agentic.explore_pack import created_block_templates

    assert created_block_templates(PARENT, repo) == [(("Acme_Account", "widget/name.phtml"), 2),
                                                     (("Acme_Account", "map.phtml"), 3)]
    assert created_block_templates(REG, repo) == []


def test_a_locator_code_cannot_make_unique_is_a_doubt_for_the_probe_not_a_revision_issue():
    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[], validation={
        "locators_shared_with_other_templates": [{"target": "T1", "locator": "page.locator('#form-validate')",
                                                  "also_in": ["x.phtml:3"]}]})
    assert issues_for_revision(m) == []


# ---- evidence pack: the elements a requirement names reach the prompt -------------------------------------------------

def test_requirement_words_leave_out_quoted_site_messages_but_keep_quoted_labels():
    from src.qa_gen.agentic.explore_pack import requirement_words
    assert requirement_words('Entering an invalid email shows "Please enter a valid email address (Ex: a@b.com)."') == {"email"}
    assert requirement_words("The 'Go back' link returns to the login page") == {"back", "login"}
    assert {"add", "cart"} <= requirement_words('Clicking "Add to Cart" with qty 0')
    assert "required" not in requirement_words("shows 'This is a required field.' under Name")


def test_short_words_match_abbreviations_but_not_unrelated_prefixes():
    from src.qa_gen.agentic.explore_pack import _same_word
    assert _same_word("qty", "quantity") and _same_word("pass", "password") and _same_word("confirm", "confirmation")
    assert _same_word("btn", "button") and _same_word("pwd", "password")
    assert not _same_word("com", "company") and not _same_word("add", "address") and not _same_word("nam", "name")


def _pack_req(text, eids):
    from src.qa_gen.agentic.explore_pack import _TAG_WORDS, requirement_words
    return {"id": "R1", "eids": eids, "cited_eids": [], "widgets": [], "forms": [],
            "templates": [{"file": "t.phtml", "rank": 2}], "words": sorted(requirement_words(text)),
            "kind_words": sorted({w for w in _TAG_WORDS if w in text.lower()})}


def test_a_link_the_requirement_names_ranks_before_unrelated_form_controls():
    from src.qa_gen.agentic.explore_pack import _rank
    els = {f"t.phtml:{i}": r for i, r in enumerate([
        {"tag": "form", "id": "form-validate"}, {"tag": "input", "id": "email", "name": "email"},
        {"tag": "input", "id": "telephone", "name": "telephone"}, {"tag": "button", "text": "Create an Account"},
        {"tag": "a", "text": "Back", "classes": ["action", "back"]}], start=1)}
    req = _pack_req("Clicking the Back link navigates to the login page", list(els))
    assert _rank(req, {"elements": els})[0] == "t.phtml:5"


def test_a_control_with_computed_attributes_takes_the_words_of_its_wrapper():
    # `<input id="<?= $block->getFieldId('firstname') ?>">` has no static words; its wrapper div names it
    from src.qa_gen.agentic.explore_pack import _rank, relevance
    els = {"t.phtml:1": {"tag": "input", "id": "telephone", "name": "telephone"},
           "t.phtml:2": {"tag": "div", "classes": ["field", "field-name-firstname"], "depth": 1},
           "t.phtml:3": {"tag": "input", "classes": ["input-text"], "depth": 3,
                         "ancestors": ["div.control", "div.field.field-name-firstname.required", "#form-validate"]}}
    req = _pack_req('Submitting empty shows "This is a required field." for First Name', list(els))
    assert relevance(set(req["words"]), set(), els["t.phtml:3"]) > relevance(set(req["words"]), set(), els["t.phtml:2"])
    assert _rank(req, {"elements": els})[:2] == ["t.phtml:3", "t.phtml:2"]


# ---- a target's name must fit its element ---------------------------------------------------------------------------

NAMEF = f"{MODULE}/view/frontend/templates/widget/fullname.phtml"
NAMEF_T = """<div class="field field-name-firstname required">
    <div class="control"><input type="text" class="input-text" id="<?= $block->getFieldId('firstname') ?>"/></div>
</div>
<div class="field field-name-lastname required">
    <div class="control"><input type="text" class="input-text" id="<?= $block->getFieldId('lastname') ?>"/></div>
</div>
<input type="hidden" name="success_url" value="<?= $block->getSuccessUrl() ?>"/>
"""


def _check_with_pack(repo, *targets):
    from src.qa_gen.agentic.explore_pack import _records
    _w(repo.repo_dir, NAMEF, NAMEF_T)
    recs = {r["eid"]: r for f in (REG, NAMEF) for r in _records(repo, f)}
    pack = {"elements": recs, "requirements": [{"id": "R1", "eids": list(recs), "cited_eids": []}]}
    brief = _brief("Submitting the empty form shows 'This is a required field.' under First Name and Last Name")
    m = map_from_output(ExplorerOutput.model_validate({"targets": list(targets)}), brief, {})
    validate_ui_map(m, brief, repo, None, [], pack=pack)
    return m


def test_a_target_whose_name_means_another_element_moves_to_the_one_that_fits_it(repo):
    # seen live: 'First Name field' on the email input and 'Last Name field' on a hidden input of the parent template
    # (the right line number, the wrong file); the inputs' ids are computed, only their wrappers name them
    m = _check_with_pack(repo, _t("T1", "field", 5, "page.locator('input.input-text')", name="First Name field"),
                         _t("T2", "field", 7, "page.locator('input[name=\"success_url\"]')", name="Last Name field",
                            eid=f"{NAMEF}:7"),
                         _t("T3", "field", 5, "page.locator('#email_address')", name="Email field"))
    by = {t.name: t for t in m.targets if not t.runtime}
    assert by["First Name field"].eid == f"{NAMEF}:2#2" and "firstname" in by["First Name field"].locator  # the input
    assert by["Last Name field"].eid == f"{NAMEF}:5#2" and "lastname" in by["Last Name field"].locator
    assert by["Email field"].eid == f"{REG}:5"  # a name that fits its element stays
    assert len(_fixes(m, "eid_follows_name")) == 2 and not m.validation["targets_name_mismatch"]
    # the element it moved off is no longer cited (seen live: 'First Name' kept the email line and got the email rule)
    assert not any(c.startswith(f"{REG}:5-") for c in by["First Name field"].code)
    assert not any(c.startswith(f"{NAMEF}:7-") for c in by["Last Name field"].code)


def test_a_name_no_element_fits_is_asked_and_a_hidden_input_is_never_a_field(repo):
    m = _check_with_pack(repo, _t("T1", "field", 5, "page.locator('#email_address')", name="Telephone field"))
    assert m.validation["targets_name_mismatch"] and "Check the file as well as the line" in " ".join(issues_for_revision(m))
    h = _check_with_pack(repo, _t("T1", "field", 7, "page.locator('input[name=\"success_url\"]')", name="Success url",
                                  eid=f"{NAMEF}:7", code=[f"{NAMEF}:7-7@{C}"]))
    assert kind_fits("field", {"tag": "input", "type": "hidden"}) is False
    assert any("hidden input" in i for i in issues_for_revision(h)) and not h.validation["targets_name_mismatch"]


def test_a_right_locator_with_the_eid_and_citation_of_the_wrong_file_follows_the_locator(repo):
    # seen live: `div.field-name-firstname input.input-text` (right) with register.phtml:<line> as eid and citation
    m = _check_with_pack(repo, _t("T1", "field", 5, "page.locator('div.field-name-lastname input.input-text')",
                                  name="Surname"))
    t = m.targets[0]
    assert t.eid == f"{NAMEF}:5#2" and _fixes(m, "eid_follows_locator") and not m.validation["eid_locator_conflicts"]


def test_a_target_that_names_its_hidden_input_is_not_moved_and_a_list_item_is_not_judged_by_name(repo):
    m = _check_with_pack(repo, _t("T1", "field", 7, "page.locator('input[name=\"success_url\"]')",
                                  name="success url hidden field", eid=f"{NAMEF}:7", code=[f"{NAMEF}:7-7@{C}"]),
                         _t("T2", "element", 2, "page.locator('div.actions-toolbar')", name="Brand list item",
                            eid=f"{REG}:8", code=[f"{REG}:8-8@{C}"]))
    assert m.targets[0].eid == f"{NAMEF}:7" and not _fixes(m, "eid_follows_name")
    assert not m.validation["targets_name_mismatch"]


def test_a_field_whose_template_computes_its_id_gets_its_message_target_from_the_live_page(repo):
    from src.qa_gen.agentic.explore_checks import live_message_targets
    brief = _brief("Submitting the empty form shows 'This is a required field.' under First Name")
    m = UiMap(run_id="r", project="p", kb={}, stage={}, targets=[
        UiTarget(id="T1", requirement_ids=["R1"], page="/account/create", kind="field", name="First Name field",
                 locator="page.locator('div.field-name-firstname input.input-text')", eid=f"{NAMEF}:2#2",
                 code=[f"{NAMEF}:2-2@{C}"]),
        UiTarget(id="T2", requirement_ids=["R1"], page="/account/create", kind="field", name="Note",
                 locator="page.locator('#note')", code=[f"{REG}:5-5@{C}"])], coverage={"R1": ["T1", "T2"]})
    _w(repo.repo_dir, NAMEF, NAMEF_T)
    recs = live_message_targets(m, brief, repo, {"T1": {"id": "firstname", "name": "firstname", "type": "text"}})
    msg = {t.id: t for t in m.targets}.get("T1-msg")
    assert recs and msg is not None and msg.locator == "page.locator('#firstname-error')" and msg.runtime
    assert msg.for_target == "T1" and "T1-msg" in m.coverage["R1"] and "T2-msg" not in {t.id for t in m.targets}
    assert not live_message_targets(m, brief, repo, {"T1": {"id": "firstname"}})  # one message target per field
    assert live_probe._LIVE_VALIDATED.search("input-text required-entry") and not live_probe._LIVE_VALIDATED.search("input-text")


# ---- a label whose text comes from data never becomes a literal expected name --------------------------------------
class _Lines:
    def __init__(self, text: str):
        self._l = text.split("\n")

    def lines(self, path: str):
        return self._l


def test_a_label_filled_from_data_is_a_computed_name_not_the_word_label():
    from src.qa_gen.agentic.expected_facts import _accessible_name

    el = {"id": "accept_gdpr", "tag": "input", "type": "checkbox"}

    def name(label_html: str):
        return _accessible_name(_Lines(f'<input id="accept_gdpr"/><label for="accept_gdpr" class="label">{label_html}</label>'),
                                "x.phtml", el)
    # the label text is an admin setting / a variable / a binding: no literal to expect, only that a name exists
    assert name("<span><?php echo $label ?></span>") == (None, "computed")
    assert name("<span>{{ consent_text }}</span>") == (None, "computed")
    assert name("<span data-bind=\"text: consentLabel\"></span>") == (None, "computed")
    assert name("<span></span>") == (None, "computed")  # empty in code: may be filled at run time
    # translated or plain literals are still read, in any template language
    assert name("<span><?= __('I agree') ?></span>") == ("I agree", "label")
    assert name("<span>{{ 'I agree'|trans }}</span>") == ("I agree", "label")
    assert name("<span data-bind=\"i18n: 'I agree'\"></span>") == ("I agree", "label")
    assert name("<span>I   agree</span>") == ("I agree", "label")


CHARS = f"{MODULE}/view/frontend/templates/character.phtml"
CHARS_T = """<?php $params = $this->getRequest()->getParams(); ?>
<ul class="characters-filter">
<?php if (isset($params['keyword'])): ?>
    <li><a title="<?php echo __('0-9'); ?>" href="<?php echo $url . '?char=0-9&keyword=' . $params['keyword']; ?>"><?php echo __('0-9'); ?></a></li>
    <?php foreach (range('A', 'Z') as $char): ?>
        <li><a href="<?php echo $url . '?char=' . $char . '&keyword=' . $params['keyword']; ?>"><?php echo $char; ?></a></li>
    <?php endforeach; ?>
<?php else: ?>
    <li><a title="<?php echo __('0-9'); ?>" href="<?php echo $url . '?char=0-9'; ?>"><?php echo __('0-9'); ?></a></li>
    <?php foreach (range('A', 'Z') as $char): ?>
        <li><a href="<?php echo $url . '?char=' . $char; ?>"><?php echo $char; ?></a></li>
    <?php endforeach; ?>
<?php endif; ?>
</ul>
"""


def test_a_locator_reaching_one_element_written_in_both_branches_of_an_if_wins_over_the_eid(repo):
    # seen live: 'character link A' with page.getByRole('link', { name: 'A' }) and the eid of the '0-9' link two lines up;
    # the locator reached the A-Z link of both branches (with and without a search keyword), so code took the eid's
    # element and the case would have clicked '0-9'
    from src.qa_gen.agentic import explore_pack as ep

    _w(repo.repo_dir, CHARS, CHARS_T)
    ep.clear_caches()
    m = _check(repo, _t("T1", "link", 4, "page.getByRole('link', { name: 'A' })", name="character link A",
                        eid=f"{CHARS}:4", code=[f"{CHARS}:4-4@{C}", f"{CHARS}:9-9@{C}"]))
    t = m.targets[0]
    assert "name: 'A'" in t.locator and "0-9" not in t.locator
    assert t.eid == f"{CHARS}:6" and _fixes(m, "eid_follows_locator") and not m.validation["eid_locator_conflicts"]
    # both branch copies stay cited (the conditions read 'one of'), the '0-9' links are no longer cited
    assert {c.split("@")[0] for c in t.code if c.startswith(CHARS)} == {f"{CHARS}:6-6", f"{CHARS}:11-11"}


def test_requirement_absent_live_is_decided_by_its_controls_not_by_a_container_found_around_them(tmp_path, monkeypatch):
    # seen live: 'clicking View All' mapped to the View All link (absent: the live theme dropped it) and to the character
    # list around it (present), so the requirement passed as present and cases were planned for a link that is not there
    run = _probe_run(tmp_path, [
        UiTarget(id="T1", requirement_ids=["R1"], page="/brand", kind="link", locator="page.getByRole('link', { name: 'A' })", code=["a:1-1@abc"]),
        UiTarget(id="T2", requirement_ids=["R2"], page="/brand", kind="link", locator="page.getByRole('link', { name: 'View All' })", code=["a:1-1@abc"]),
        UiTarget(id="T3", requirement_ids=["R2", "R3"], page="/brand", kind="element", locator="page.locator('ul.characters-filter')", code=["a:1-1@abc"]),
        UiTarget(id="T4", requirement_ids=["R3"], page="/brand", kind="element", locator="page.locator('div.brand-list')", code=["a:1-1@abc"])])
    monkeypatch.setattr(live_probe, "code_candidates", lambda m, d: {})

    def fake(cfg, out):
        Path(out).write_text(json.dumps({"pages": {"/brand": {"status": 200}}, "targets": {
            "T1": {"count": 1, "visible": True}, "T2": {"count": 0, "visible": False, "matches_nothing": True},
            "T3": {"count": 1, "visible": True}, "T4": {"count": 0, "visible": False, "matches_nothing": True}}}))

    res = live_probe.run_probe(run, "https://shop.test", ["shop.test"], runner=fake)
    # R2: its one control is missing; R3 has no control and one of its elements is there; R1's link is there
    assert res["requirements_absent_live"] == ["R2"]
