"""Offline tests of expected_facts (deterministic expected-result facts for the Stage 3 designer): a tiny Magento-like tree
in tmp_path read with RepoAtCommit(worktree_is_commit=True). No database, no network, no model, no git."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.qa_gen.agentic import expected_facts as ef
from src.qa_gen.agentic.context_checks import RepoAtCommit
from src.qa_gen.agentic.models import Assertion, ContextBrief, UiMap
from src.retrieval.evidence import EvidenceLedger

C = "abc1234567"
MOD = "app/code/Acme/Shop"
BLOG = "app/code/Acme/Blog"
THEME = "app/design/frontend/V/live"
LIVE_T = f"{THEME}/Acme_Shop/templates/items.phtml"
MOD_T = f"{MOD}/view/frontend/templates/items.phtml"
BLOCK = f"{MOD}/Block/Items.php"
SAVE = f"{MOD}/Controller/Item/Save.php"
JS = f"{MOD}/view/frontend/web/js/finder.js"
VALIDATION = "lib/web/mage/validation.js"

FILES: Dict[str, str] = {
    f"{MOD}/registration.php": "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Shop', __DIR__);\n",
    f"{BLOG}/registration.php": "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Blog', __DIR__);\n",
    "app/etc/config.php": "<?php\nreturn ['modules' => [\n'Acme_Shop' => 1,\n'Acme_Blog' => 1,\n]];\n",
    f"{THEME}/theme.xml": "<theme><title>live</title></theme>\n",
    f"{MOD}/etc/config.xml": """<?xml version="1.0"?>
<config>
    <default>
        <shop>
            <list>
                <min_term_length>3</min_term_length>
                <show_count>1</show_count>
                <route>shop-list</route>
            </list>
        </shop>
    </default>
</config>
""",
    f"{BLOG}/etc/config.xml": """<?xml version="1.0"?>
<config>
    <default>
        <blog>
            <list>
                <show_count>0</show_count>
            </list>
        </blog>
    </default>
</config>
""",
    f"{MOD}/etc/frontend/routes.xml": """<?xml version="1.0"?>
<config>
    <router id="standard">
        <route id="shop" frontName="shop">
            <module name="Acme_Shop"/>
        </route>
    </router>
</config>
""",
    f"{MOD}/etc/frontend/di.xml": """<?xml version="1.0"?>
<config>
    <preference for="Acme\\Shop\\Controller\\Index\\Index" type="Acme\\Shop\\Controller\\Index\\Custom"/>
</config>
""",
    f"{MOD}/Model/Config.php": """<?php
namespace Acme\\Shop\\Model;

class Config
{
    const XML_PATH_MIN = 'shop/list/min_term_length';
    const PARAM = 'term';

    public function getMinTermLength()
    {
        return $this->scopeConfig->getValue(
            self::XML_PATH_MIN
        );
    }

    public function getParamName()
    {
        return self::PARAM;
    }
}
""",
    f"{MOD}/Helper/Data.php": """<?php
namespace Acme\\Shop\\Helper;

class Data
{
    public function getListUrl()
    {
        return $this->getBaseUrl() . $this->getConfig('list/route');
    }
}
""",
    BLOCK: """<?php
namespace Acme\\Shop\\Block;

class Items
{
    public function getNoResultText()
    {
        if ($this->isTooShort()) {
            return __('Minimum term length is %1', $this->config->getMinTermLength());
        }
        return '';
    }

    protected function _prepareLayout()
    {
        $title = $this->getHeading();
        $this->pageConfig->getTitle()->set($title);
    }

    public function getHeading()
    {
        return __("Results for: '%1'", $this->getTerm());
    }

    public function _construct()
    {
        $params = $this->getRequest()->getParams();
        if (isset($params['term'])) {
            $collection->addFieldToFilter('name', ['like' => '%' . $params['term'] . '%']);
        }
        if (isset($params['letter'])) {
            $collection->addFieldToFilter('name', ['like' => $params['letter'] . '%']);
        }
        $collection->addFieldToFilter('status', 1);
    }
}
""",
    f"{MOD}/view/frontend/layout/shop_index_index.xml": """<?xml version="1.0"?>
<page>
    <body>
        <referenceContainer name="content">
            <block class="Acme\\Shop\\Block\\Items" name="shop.items" template="Acme_Shop::items.phtml"/>
        </referenceContainer>
    </body>
</page>
""",
    MOD_T: """<div class="message notice"><?php echo __('Old empty text.') ?></div>
""",
    LIVE_T: """<?php $helper = $this->helper('Acme\\Shop\\Helper\\Data'); ?>
<?php $cfg = $this->helper('Acme\\Shop\\Model\\Config'); ?>
<form id="shop_form" action="" method="get">
    <input id="shop_term"
           type="text"
           name="term"
           data-validate="{required:true}"
           maxlength="20"
           placeholder="<?php echo __('Find an item...'); ?>"/>
    <input id="shop_dyn" type="text" name="<?php echo $cfg->getParamName() ?>"/>
    <button type="submit" title="<?php echo __('Find') ?>"><span><?php echo __('Find') ?></span></button>
    <?php if (isset($params['term'])): ?>
    <button type="button" onclick="window.location.href='<?php echo $helper->getListUrl(); ?>'"><span><?php echo __('Reset') ?></span></button>
    <?php endif; ?>
    <button type="button" class="icon-only"><i class="icon"></i></button>
</form>
<a class="letter" href="<?php echo $helper->getListUrl() . '?letter=A'; ?>">A</a>
<script type="text/x-magento-init">{"#shop_term": {"Acme_Shop/js/finder": {}}}</script>
<?php if ($block->getCollection()->count()): ?>
    <ul class="item-list"><li class="item">x</li></ul>
    <?php if ($this->getConfig('list/show_count')): ?><div class="count">n</div><?php endif; ?>
<?php else: ?>
    <div class="message notice"><div><?php echo $block->getNoResultText() ?: __('No items found.') ?></div></div>
<?php endif; ?>
""",
    SAVE: """<?php
namespace Acme\\Shop\\Controller\\Item;

class Save
{
    public function execute()
    {
        try {
            $message = $this->getSuccessMessage();
            $this->messageManager->addSuccessMessage($message);
        } catch (\\Exception $e) {
            $this->messageManager->addErrorMessage(__('Could not save the item.'));
        }
        return $resultRedirect->setPath('shop/index/index');
    }

    private function getSuccessMessage()
    {
        return __('The item was saved.');
    }
}
""",
    f"{MOD}/Controller/Index/Index.php": """<?php
namespace Acme\\Shop\\Controller\\Index;

class Index implements HttpGetActionInterface
{
    public function execute()
    {
        return $this->resultPageFactory->create();
    }
}
""",
    f"{MOD}/Controller/Index/Custom.php": """<?php
namespace Acme\\Shop\\Controller\\Index;

class Custom
{
    public function execute()
    {
        $this->messageManager->addNoticeMessage(__('Custom notice.'));
        return $this->resultPageFactory->create();
    }
}
""",
    JS: """define(['uiComponent'], function (Component) {
    return Component.extend({
        defaults: {
            minChars: 2,
            delay: 300
        },
        load: function () {
            if (this.text.length < this.minChars) {
                return false;
            }
        }
    });
});
""",
    VALIDATION: """(function ($) {
    var rules = {
        "required": [
            function (value) {
                return !!value;
            },
            $.mage.__('This is a required field.')
        ],
        'validate-url': [
            function () { return true; },
            $.mage.__('Please enter a valid URL.')
        ]
    };
})(jQuery);
""",
}


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _line(rel: str, needle: str) -> int:
    return next(i for i, line in enumerate(FILES[rel].splitlines(), 1) if needle in line)


def _cite(rel: str, a: int, b: int = 0) -> str:
    return f"{rel}:{a}-{b or a}@{C}"


def _clear_caches() -> None:
    from src.qa_gen.agentic import explore_checks as ec
    from src.qa_gen.agentic import layout_blocks as lb
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs, route_table

    for fn in (th._themes, _module_dirs, route_table, ec._config_defaults, ec._template_handles, lb._index,
               ef._config_table, ef._layout_index, ef._preferences, ef._module_order, ef._method_index):
        fn.cache_clear()


@pytest.fixture()
def repo(tmp_path: Path) -> RepoAtCommit:
    for rel, text in FILES.items():
        _w(tmp_path, rel, text)
    _clear_caches()
    return RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def _brief(extra: List[Dict[str, Any]] = ()) -> ContextBrief:
    reqs = [
        {"id": "R1", "text": "A term shorter than the minimum term length shows a message.",
         "code": [_cite(BLOCK, 6, 12)]},
        {"id": "R2", "text": "A term with no match shows the no items message.",
         "code": [_cite(LIVE_T, _line(LIVE_T, "<?php else"), _line(LIVE_T, "No items found") + 1)]},
        {"id": "R3", "text": "The term filters the items by name.", "code": [_cite(BLOCK, 26, 35)]},
        {"id": "R4", "text": "Reset clears the filter.", "code": [_cite(LIVE_T, 12, 14)]},
        {"id": "R5", "text": "Saving an item shows a success message.", "code": [_cite(SAVE, 6, 15)]},
        *extra,
    ]
    return ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C, "theme": "V/live"}, stage={},
                        requirements=reqs)


def _map() -> UiMap:
    term = _line(LIVE_T, 'id="shop_term"')
    targets = [
        {"id": "T1", "requirement_ids": ["R1", "R2", "R3"], "page": "/shop", "kind": "field", "name": "term box",
         "locator": "page.locator('#shop_term')", "navigation": ["click the filter icon (button.icon-only) to open the form"],
         "code": [_cite(LIVE_T, term)]},
        {"id": "T2", "requirement_ids": ["R1", "R2", "R3"], "page": "/shop", "kind": "button", "name": "find button",
         "locator": "page.locator('#shop_form button[type=\"submit\"]')", "code": [_cite(LIVE_T, _line(LIVE_T, 'type="submit"'))]},
        {"id": "T3", "requirement_ids": ["R4"], "page": "/shop", "kind": "button", "name": "Reset button",
         "state": ["URL has ?term="], "shown_when": ["if isset($params['term'])"],
         "code": [_cite(LIVE_T, _line(LIVE_T, "onclick"))]},
        {"id": "T4", "requirement_ids": ["R1", "R2"], "page": "/shop", "kind": "message", "name": "empty message",
         "code": [_cite(LIVE_T, _line(LIVE_T, "No items found"))]},
        {"id": "T5", "requirement_ids": ["R1"], "page": "/shop", "kind": "button", "name": "filter icon",
         "code": [_cite(LIVE_T, _line(LIVE_T, "icon-only"))]},
        {"id": "T6", "requirement_ids": ["R3"], "page": "/shop", "kind": "list", "name": "item list",
         "code": [_cite(LIVE_T, _line(LIVE_T, "item-list"))]},
        {"id": "T7", "requirement_ids": ["R3"], "page": "/shop", "kind": "element", "name": "count",
         "shown_when": ["if $this->getConfig('list/show_count')"], "code": [_cite(LIVE_T, _line(LIVE_T, 'class="count"'))]},
    ]
    pages = [{"path": "/shop", "requirement_ids": ["R1", "R2", "R3", "R4"],
              "code": [_cite(f"{MOD}/view/frontend/layout/shop_index_index.xml", 1, 9)]}]
    return UiMap(run_id="t", project="p", kb={"commit": C}, stage={}, targets=targets, pages=pages)


def _by(facts: List[ef.Fact], **kw: Any) -> List[ef.Fact]:
    return [f for f in facts if all(getattr(f, k) == v for k, v in kw.items())]


# ----------------------------------------------------------------------------------------------------------------------
def test_placeholder_message_is_bound_to_its_setting_default_on_the_exact_lines(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    f = _by(facts, kind="message", text="Minimum term length is %1")[0]
    assert f.cite == _cite(BLOCK, _line(BLOCK, "Minimum term length"))
    assert f.setting_path == "shop/list/min_term_length" and f.default == "3"
    assert f.default_cite == _cite(f"{MOD}/etc/config.xml", _line(f"{MOD}/etc/config.xml", "min_term_length"))
    assert f.placeholders == {"%1": "min_term_length (setting shop/list/min_term_length, default 3)"}
    assert "R1" in f.requirement_ids and f.source_file_role == "block"
    # shown by the live template, inside the message element
    assert f.shown_at == _cite(LIVE_T, _line(LIVE_T, "getNoResultText"))
    assert f.element == "div.message.notice" and "T4" in f.target_ids


def test_facts_come_from_the_live_theme_copy_of_an_overridden_template(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    empty = _by(facts, kind="message", text="No items found.")
    assert empty and empty[0].cite == _cite(LIVE_T, _line(LIVE_T, "No items found"))
    assert empty[0].conditions and empty[0].conditions[0].startswith("not (")
    assert not [f for f in facts if "Old empty text" in f.text or f.cite.startswith(MOD_T)]


def test_config_reads_resolve_in_the_callers_module_with_the_settings_own_line(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    cfg = [f for f in facts if f.setting_path and f.setting_path.endswith("list/show_count")]
    assert cfg and cfg[0].setting_path == "shop/list/show_count" and cfg[0].default == "1"
    assert cfg[0].default_cite == _cite(f"{MOD}/etc/config.xml", _line(f"{MOD}/etc/config.xml", "show_count"))
    assert "T7" in cfg[0].target_ids
    rs = ef._Resolver(repo, ["V/live"])
    # suffix match: two modules have list/show_count; the caller's module wins, an unrelated caller sees the ambiguity
    assert rs.setting("list/show_count", LIVE_T)[:2] == ("shop/list/show_count", "1")
    assert rs.setting("list/show_count", "app/code/Other/Mod/x.php")[3] is True


def test_url_parameters_filters_and_urls_built_from_a_setting(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    form = _by(facts, kind="url_param", param="term", subtype="form_get")[0]
    assert form.text == "term=" and form.cite == _cite(LIVE_T, _line(LIVE_T, 'id="shop_form"'), _line(LIVE_T, 'name="term"'))
    contains = _by(facts, kind="url_param", param="term", subtype="filter")[0]
    assert contains.match == "contains" and contains.cite == _cite(BLOCK, _line(BLOCK, "'%' . $params['term']"))
    starts = _by(facts, kind="url_param", param="letter", subtype="filter")[0]
    assert starts.match == "starts_with"
    assert not _by(facts, kind="url_param", param=None)  # the status filter on a constant is not a fact
    route = _by(facts, kind="setting", subtype="url_from_setting")[0]
    assert route.setting_path == "shop/list/route" and route.default == "shop-list" and "T3" in route.target_ids
    assert "never the default" in (route.note or "")


def test_a_field_name_returned_by_a_method_constant_is_resolved(repo):
    rs = ef._Resolver(repo, ["V/live"])
    c = ef._extract(rs, LIVE_T)
    dyn = [x for x in c if x["kind"] == "url_param" and x.get("param") == "term" and x.get("also")]
    # the name is only written in the constant: the fact cites that line, the form range is the other citation
    assert dyn and (dyn[0]["path"], dyn[0]["line"]) == (f"{MOD}/Model/Config.php", _line(f"{MOD}/Model/Config.php", "const PARAM"))
    form_line = _line(LIVE_T, 'id="shop_form"')
    assert dyn[0]["also"][0].startswith(f"{LIVE_T}:{form_line}-") and dyn[0]["field_path"] == LIVE_T


def test_validation_rules_and_html_constraints(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    req = _by(facts, kind="validation", value="required")[0]
    assert req.text == "This is a required field."
    assert req.cite == _cite(VALIDATION, _line(VALIDATION, "This is a required field"))
    assert any(a.startswith(f"{LIVE_T}:") for a in req.also_at) and "T1" in req.target_ids
    mx = _by(facts, kind="limit", text="maxlength")[0]
    assert mx.value == 20 and mx.cite == _cite(LIVE_T, _line(LIVE_T, 'maxlength="20"'))
    assert not [f for f in facts if "valid URL" in f.text]  # lib/web is only read for the field's declared rules


def test_controller_flash_messages_titles_and_redirects(repo):
    heading = {"id": "R6", "text": "The heading shows the results for the term.", "code": [_cite(BLOCK, 14, 23)]}
    facts = ef.harvest(_brief([heading]), _map(), repo, ["V/live"])
    ok = _by(facts, kind="message", text="The item was saved.")[0]
    assert ok.subtype == "flash_success" and ok.cite == _cite(SAVE, _line(SAVE, "The item was saved"))
    err = _by(facts, kind="message", text="Could not save the item.")[0]
    assert err.subtype == "flash_error" and err.source_file_role == "controller"
    assert _by(facts, kind="redirect", text="shop/index/index")
    title = _by(facts, kind="title")
    assert title and title[0].text == "Results for: '%1'" and "R6" in title[0].requirement_ids


def test_js_component_limits_and_accessible_names(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    js = _by(facts, kind="js_const", text="minChars")[0]
    assert js.value == 2 and js.cite == _cite(JS, _line(JS, "minChars: 2"))
    assert _cite(JS, _line(JS, "< this.minChars")) in js.also_at
    assert not _by(facts, kind="js_const", text="delay")
    t1 = [f for f in facts if f.kind == "label" and f.target_ids == ["T1"]][0]
    assert t1.text == "Find an item..." and t1.value == "placeholder"
    assert t1.cite == _cite(LIVE_T, _line(LIVE_T, "placeholder="))
    icon = [f for f in facts if f.kind == "label" and f.target_ids == ["T5"]][0]
    assert icon.value == "missing" and icon.text == ""


def test_ids_and_order_are_identical_across_runs(repo):
    a = ef.harvest(_brief(), _map(), repo, ["V/live"])
    _clear_caches()
    b = ef.harvest(_brief(), _map(), RepoAtCommit(repo.repo_dir, C, worktree_is_commit=True), ["V/live"])
    assert [f.model_dump() for f in a] == [f.model_dump() for f in b]
    assert all(re.fullmatch(r"F[0-9a-f]{7}", f.id) for f in a)
    assert len({f.id for f in a}) == len(a)
    f = a[0]
    assert f.id == ef.fact_id(f.kind, f.cite, f.text)


def test_caps_per_requirement(repo, monkeypatch):
    monkeypatch.setattr(ef, "MAX_PER_REQUIREMENT", 2)
    monkeypatch.setattr(ef, "MAX_LABELS_PER_REQUIREMENT", 1)
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    for rid in ("R1", "R2", "R3", "R4", "R5"):
        own = [f for f in facts if rid in f.requirement_ids and rid in f.scores]
        assert len([f for f in own if not (f.kind == "label" and f.target_ids)]) <= 2
        assert len([f for f in own if f.kind == "label" and f.target_ids]) <= 1


def test_page_route_reads_the_controller_and_its_di_replacement(repo):
    rs = ef._Resolver(repo, ["V/live"])
    s = ef._Seeds()
    ef._seed_page_route(rs, s, "/shop/index/index")
    assert f"{MOD}/Controller/Index/Index.php" in s.wins
    assert any(w[0] == "preference" for w in s.wins.get(f"{MOD}/Controller/Index/Custom.php", []))
    assert LIVE_T in s.wins  # the route owner's layout handle -> its top-level block's live template


def test_unclear_inputs_and_lib_web_citations_give_no_facts(repo):
    brief = ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C}, stage={},
                         requirements=[{"id": "R9", "text": "x", "code": [_cite(VALIDATION, 1, 12)]}])
    assert ef.harvest(brief, None, repo, ["V/live"]) == []


def test_seed_facts_and_prompt_rendering(repo):
    facts = ef.harvest(_brief(), _map(), repo, ["V/live"])
    ledger = EvidenceLedger()
    n = ef.seed_facts(ledger, facts)
    assert n >= len(facts)
    f = _by(facts, kind="message", text="Minimum term length is %1")[0]
    assert ledger.covers_code(BLOCK, _line(BLOCK, "Minimum term length"), _line(BLOCK, "Minimum term length"), C)
    assert ledger.covers_code(f"{MOD}/etc/config.xml", 6, 6, C)
    assert all(s.origin == "facts" for s in ledger.spans)
    rows = ef.facts_for_prompt(facts, max_items=3)
    assert len(rows) == 3 and all({"id", "kind", "text", "cite", "reqs"} <= set(r) for r in rows)
    assert "scores" not in rows[0] and "subtype" not in [k for r in rows for k, v in r.items() if v == "text"]
    full = {r["id"]: r for r in ef.facts_for_prompt(facts, 100)}
    assert full[f.id]["placeholders"]["%1"].startswith("min_term_length")


def test_fill_from_fact_sets_source_ref_and_the_literal():
    facts = [ef.Fact(id="F0000001", kind="message", text="Minimum term length is %1", cite="a.php:9-9@abc"),
             ef.Fact(id="F0000002", kind="url_param", text="term=", param="term", cite="t.phtml:3-6@abc"),
             ef.Fact(id="F0000003", kind="limit", text="maxlength", value=20, cite="t.phtml:7-7@abc")]
    a = Assertion(kind="text_equals", target="T4", fact="F0000001")
    assert ef.fill_from_fact(a, facts) is None
    assert (a.source, a.ref, a.expected, a.kind) == ("kb", "a.php:9-9@abc", "Minimum term length is", "text_contains")
    b = Assertion(kind="text_contains", target="T4", fact="F0000001")
    assert ef.fill_from_fact(b, facts, {"%1": "3"}) is None and b.expected == "Minimum term length is 3"
    u = Assertion(kind="url_contains", fact="F0000002")
    assert ef.fill_from_fact(u, [f.model_dump() for f in facts]) is None and u.expected == "term="
    v = Assertion(kind="attribute", target="T1", attribute="maxlength", fact="F0000003")
    assert ef.fill_from_fact(v, facts) is None and v.expected == 20 and v.ref == "t.phtml:7-7@abc"
    ok = Assertion(kind="text_contains", fact="F0000001", expected="Minimum term length is 3")
    assert ef.fill_from_fact(ok, facts) is None
    bad = Assertion(kind="text_contains", fact="F0000001", expected="Too short")
    assert ef.fill_from_fact(bad, facts).startswith("fact_mismatch")
    unknown = Assertion(kind="visible", fact="F9999999")
    assert ef.fill_from_fact(unknown, facts).startswith("unknown_fact")
    assert ef.fill_from_fact(Assertion(kind="visible"), facts) is None
    assert ef.cut_at_placeholder("Results for: '%1'") == "Results for: '"


def test_helpers_are_pure_and_generic():
    assert ef.file_role("x/Controller/A/B.php") == "controller" and ef.file_role("x/web/js/a.js") == "js"
    assert ef.file_role("v/m/etc/config.xml") == "config" and ef.file_role("v/m/view/frontend/layout/h.xml") == "layout"
    assert ef._is_limit_name("min_query_length") and ef._is_limit_name("minSearchLength")
    assert not ef._is_limit_name("show_product_count") and not ef._is_limit_name("enable_eav_indexer")
    assert ef._parse_config_xml(FILES[f"{MOD}/etc/config.xml"].splitlines())[0] == ("shop/list/min_term_length", "3", 6)



# ----------------------------------------------------------------------------------------------------------------------
# regressions of the independent review (generic stacks, live-copy mapping, literals that must not be filled)
# ----------------------------------------------------------------------------------------------------------------------
GENERIC: Dict[str, str] = {
    "templates/contact.html": """{% extends "base.html" %}
{% block content %}
<form method="post" action="/contact">
  <label for="email">Email</label>
  <input id="email" name="email" type="email" required maxlength="100">
  {% if error %}
    <p class="text-danger">Please enter a valid email address.</p>
  {% endif %}
  <p>Please enter your email address below to receive news.</p>
  <button type="submit">Send</button>
</form>
<ul>{% for item in items %}<li>{{ item }}</li>{% empty %}<li>No items yet.</li>{% endfor %}</ul>
<!-- <p class="error">Old error text here.</p> -->
{% endblock %}
""",
    "app/views.py": """def contact(request):
    if not valid(request.POST.get("email")):
        messages.error(request, "Please enter a valid email address.")
        return render(request, "contact.html", {"error": True})
    messages.success(request, "Thanks, we will be in touch.")
    logger.error("contact form failed validation")
""",
    "frontend/Signup.jsx": """export function Signup({ error, items }) {
  return (<form>
    {error && <span className="hint">That username is taken.</span>}
    {items.length === 0 ? <p>Nothing to show here.</p> : <List items={items} />}
    <button>{t('Create account')}</button>
  </form>);
}
""",
    "frontend/api.ts": """export async function save(res) {
  toast.error('Could not reach the server.');
  console.error('debug detail here');
  throw new Error('Internal state broken');
  return res.status(400).json({ error: 'Email is required.' });
}
""",
}


def _generic_inputs(tmp_path: Path):
    for rel, text in GENERIC.items():
        _w(tmp_path, rel, text)
    _clear_caches()
    brief = ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C}, stage={}, requirements=[
        {"id": "R1", "text": "Submitting an invalid email shows an error.",
         "code": [f"templates/contact.html:3-11@{C}", f"app/views.py:1-5@{C}"]},
        {"id": "R2", "text": "The list shows a hint when it has no items.", "code": [f"templates/contact.html:12-12@{C}"]},
        {"id": "R3", "text": "Signing up with a taken username shows an error.",
         "code": [f"frontend/Signup.jsx:1-7@{C}", f"frontend/api.ts:1-6@{C}"]}])
    m = UiMap(run_id="t", project="p", kb={"commit": C}, stage={}, targets=[
        {"id": "T1", "requirement_ids": ["R1"], "page": "/contact", "kind": "field", "name": "email",
         "locator": "page.locator('#email')", "code": [f"templates/contact.html:5-5@{C}"]}])
    return brief, m, RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def test_messages_come_from_generic_stacks_not_only_magento_translation_calls(tmp_path):
    from src.qa_gen.agentic import obligations as ob

    brief, m, repo = _generic_inputs(tmp_path)
    facts = ef.harvest(brief, m, repo, [])
    msg = {f.text: f for f in facts if f.kind == "message"}
    # a literal passed to an error function (Python view) and the same text under `{% if error %}` in the template
    email = msg["Please enter a valid email address."]
    assert email.subtype == "error_call" and email.cite == f"app/views.py:3-3@{C}"
    assert f"templates/contact.html:7-7@{C}" in email.also_at and "T1" in email.target_ids
    assert msg["No items yet."].conditions == ["empty item in items"]  # the empty branch of a loop
    assert msg["That username is taken."].conditions == ["if error"]  # JSX `error && <span>`
    assert msg["Nothing to show here."].conditions == ["if items.length === 0"]  # JSX ternary
    assert msg["Could not reach the server."].subtype == "error_call"  # toast.error('...')
    assert msg["Email is required."].subtype == "error_call"  # {error: '...'}
    assert msg["Thanks, we will be in touch."].subtype == "flash_success"
    # never: log lines, internal throws, commented-out markup, static instruction text
    for text in ("debug detail here", "Internal state broken", "Old error text here.", "contact form failed validation",
                 "Please enter your email address below to receive news."):
        assert text not in msg, text
    obls = ob.plan(brief, m, facts)
    kinds = {(o.requirement_id, o.kind) for o in obls}
    assert ("R1", "message_on_invalid") in kinds and ("R2", "message_on_no_match") in kinds
    assert {("R3", "message_on_error"), ("R3", "message_on_no_match")} <= kinds
    # R1 is about the error: its message case is its main flow
    assert ("R1", "positive_flow") not in kinds
    ids = [f.id for f in facts]
    _clear_caches()
    assert ids == [f.id for f in ef.harvest(brief, m, RepoAtCommit(tmp_path, C, worktree_is_commit=True), [])]


def test_generic_i18n_forms_and_template_conditions():
    rows = ef._generic_literals("""{{ _('Your cart is empty.') }} {{ 'Nothing matched your search.'|trans }}""", "template")
    assert [r[2] for r in rows] == ["Your cart is empty.", "Nothing matched your search."]
    assert [r[2] for r in ef._generic_literals("""flash('Wrong password.', 'error')""", "other")] == ["Wrong password."]
    assert ef._generic_literals("""flash('Wrong password.', 'error')""", "other")[0][4] == "error_call"
    assert ef._generic_literals("""t('errors.email_invalid')""", "js") == []  # a translation key is not a literal
    assert ef._generic_literals("""logger.warning('Disk almost full now')""", "other") == []
    raw = ("{{#if errors}}<p>Fix the errors below.</p>{{else}}<p>All good here.</p>{{/if}}\n"
           "@error('email')<span>Bad email given.</span>@enderror\n<!-- ko ifnot: items().length -->none<!-- /ko -->\n"
           "<div v-if=\"failed\"><p>Saving failed now.</p></div>\n")
    ev = ef.generic_condition_events(raw, "x.vue")

    def at(needle: str) -> List[str]:
        import bisect
        pos = raw.index(needle)
        return list(ev[bisect.bisect_right([e[0] for e in ev], pos) - 1][1])
    assert at("Fix the errors") == ["if errors"] and at("All good") == ["not (if errors)"]
    assert at("Bad email") == ["error 'email'"] and at("none<") == ["not (if items().length)"]
    assert at("Saving failed") == ["if failed"]


def test_live_copy_mapping_survives_reformatting_and_never_falls_back_to_the_whole_file(repo):
    mod = f"{MOD}/view/frontend/templates/form/account.phtml"
    live = f"{THEME}/Acme_Shop/templates/form/account.phtml"
    _w(repo.repo_dir, mod, "\n".join([
        "<form class=\"form\" method=\"post\">",
        "    <div class=\"field\">",
        "        <label for=\"acct_mail\" class=\"label\"><span><?= __('Mail') ?></span></label>",
        "        <input type=\"email\"",
        "               name=\"mail\"",
        "               id=\"acct_mail\"",
        "               title=\"<?= __('Mail') ?>\"",
        "               class=\"input-text\"",
        "               data-validate=\"{required:true}\">",
        "    </div>",
        "    <div class=\"field\">",
        "        <input type=\"password\" name=\"secret\" id=\"acct_secret\"",
        "               title=\"<?= __('Secret') ?>\"",
        "               class=\"input-text\"",
        "               data-validate=\"{required:true}\">",
        "    </div>",
        "</form>"]) + "\n")
    _w(repo.repo_dir, live, "\n".join([  # the theme copy: reformatted, with hidden inputs first
        "<form class=\"form\" method=\"post\">",
        "<input type=\"hidden\" name=\"success_url\" value=\"<?= $block->getSuccessUrl() ?>\">",
        "<input type=\"hidden\" name=\"error_url\" value=\"<?= $block->getErrorUrl() ?>\">",
        "<div class=\"form-group\">",
        "<input type=\"email\" placeholder=\"Mail\" name=\"mail\" id=\"acct_mail\" title=\"<?= __('Mail') ?>\" "
        "class=\"input-text\" data-validate=\"{required:true}\">",
        "</div>",
        "<div class=\"form-group\">",
        "<input type=\"password\" placeholder=\"Secret\" name=\"secret\" id=\"acct_secret\"",
        "       title=\"<?= __('Secret') ?>\" class=\"input-text\" data-validate=\"{required:true}\">",
        "</div>",
        "</form>"]) + "\n")
    _w(repo.repo_dir, f"{MOD}/view/frontend/templates/form/other.phtml", "<p>one</p>\n<p>two</p>\n")
    _w(repo.repo_dir, f"{THEME}/Acme_Shop/templates/form/other.phtml", "<div>entirely different</div>\n")
    _clear_caches()
    repo = RepoAtCommit(repo.repo_dir, C, worktree_is_commit=True)
    rs = ef._Resolver(repo, ["V/live"])
    assert ef._map_live(rs, mod, 4, 9) == (live, 5, 5)  # the collapsed email input, not lines 1-N
    assert ef._map_live(rs, mod, 12, 15) == (live, 8, 9)
    assert ef._map_live(rs, f"{MOD}/view/frontend/templates/form/other.phtml", 1, 2) is None
    brief = ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C, "theme": "V/live"}, stage={},
                         requirements=[{"id": "R1", "text": "An empty secret is rejected.", "code": [_cite(mod, 12, 15)]}])
    m = UiMap(run_id="t", project="p", kb={"commit": C}, stage={}, targets=[
        {"id": "T1", "requirement_ids": ["R1"], "page": "/a", "kind": "field", "name": "mail field",
         "locator": "page.locator('#acct_mail')", "code": [_cite(mod, 4, 9)]},
        {"id": "T2", "requirement_ids": ["R1"], "page": "/a", "kind": "field", "name": "secret field",
         "locator": "page.locator('#acct_secret')", "code": [_cite(mod, 12, 15)]}])
    facts = ef.harvest(brief, m, repo, ["V/live"])
    labels = {f.target_ids[0]: f for f in facts if f.kind == "label"}
    # read from the right live element (not the hidden input on the live copy's first lines): no false accessible-name defect
    assert labels["T1"].text == "Mail" and labels["T1"].cite == _cite(live, 5)
    assert labels["T2"].value != "missing" and labels["T2"].cite.startswith(f"{live}:")
    # facts read in the live copy still belong to the targets / requirement that cite the module copy
    req = [f for f in facts if f.kind == "validation" and f.value == "required"][0]
    assert req.target_ids == ["T1", "T2"] and req.cited_by == ["R1"]


def test_fill_from_fact_never_fills_route_patterns_or_admin_defaults_as_literals():
    facts = [ef.Fact(id="F0000011", kind="redirect", text="*/*/", cite="c/LoginPost.php:9-9@abc"),
             ef.Fact(id="F0000012", kind="setting", text="getListUrl", subtype="url_from_setting",
                     setting_path="shop/list/route", default="shop-list", cite="t.phtml:5-5@abc"),
             ef.Fact(id="F0000013", kind="limit", text="min_term_length", value=3, setting_path="shop/list/min_term_length",
                     default="3", subtype="config_xml", cite="etc/config.xml:6-6@abc"),
             ef.Fact(id="F0000014", kind="js_const", text="minChars", value=2, cite="a.js:3-3@abc")]
    r = Assertion(kind="url_contains", fact="F0000011")
    assert ef.fill_from_fact(r, facts).startswith("fact_without_literal") and r.expected in (None, "")
    ok = Assertion(kind="url_contains", fact="F0000011", expected="customer/account")
    assert ef.fill_from_fact(ok, facts) is None  # `*` parts stand for the current route
    u = Assertion(kind="attribute", target="T3", attribute="href", fact="F0000012")
    assert ef.fill_from_fact(u, facts).startswith("fact_admin_default") and u.expected in (None, "")
    lim = Assertion(kind="attribute", target="T1", attribute="minlength", fact="F0000013")
    assert ef.fill_from_fact(lim, facts).startswith("fact_admin_default") and lim.expected in (None, "")
    js = Assertion(kind="attribute", target="T1", attribute="data-min", fact="F0000014")
    assert ef.fill_from_fact(js, facts) is None and js.expected == 2  # a code literal is filled


def test_cut_literals_with_a_leading_placeholder_or_markup():
    assert ef.cut_at_placeholder("%1 has been added to your Wish List.") == "has been added to your Wish List."
    assert ef.cut_at_placeholder("%1 is available to buy in increments of %2") == "is available to buy in increments of"
    review = 'Only registered users can write reviews. Please <a href="%1">Sign in</a> or <a href="%2">create an account</a>'
    assert ef.cut_at_placeholder(review) == "Only registered users can write reviews. Please Sign in or create an account"
    facts = [ef.Fact(id="F0000021", kind="message", text="%1 has been added to your Wish List.", cite="a:1-1@abc"),
             ef.Fact(id="F0000022", kind="message", text=review, cite="b:1-1@abc")]
    a = Assertion(kind="text_contains", target="T1", fact="F0000021")
    assert ef.fill_from_fact(a, facts) is None and a.expected == "has been added to your Wish List."
    b = Assertion(kind="text_contains", target="T1", fact="F0000022", expected="Please Sign in or create an account")
    assert ef.fill_from_fact(b, facts) is None  # rendered text matches the markup literal


def test_config_defaults_follow_module_load_order_and_skip_disabled_modules(tmp_path):
    files = {
        "app/code/Acme/Base/registration.php": "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Base', __DIR__);\n",
        "app/code/Acme/Base/etc/config.xml": "<config><default><a><b><mode>base</mode><only>1</only></b></a></default></config>\n",
        "app/code/Acme/Base/etc/frontend/di.xml": '<config><preference for="I\\X" type="Acme\\Base\\X"/></config>\n',
        "app/code/Acme/Zed/registration.php": "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Zed', __DIR__);\n",
        "app/code/Acme/Zed/etc/config.xml": "<config><default><a><b><mode>zed</mode></b></a></default></config>\n",
        "app/code/Acme/Aaa/registration.php": "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Aaa', __DIR__);\n",
        "app/code/Acme/Aaa/etc/config.xml": "<config><default><a><b><mode>aaa</mode><gone>9</gone></b></a></default></config>\n",
        "app/code/Acme/Aaa/etc/frontend/di.xml": '<config><preference for="I\\X" type="Acme\\Aaa\\X"/></config>\n',
        # load order (resolved by the platform): Zed, Base, Aaa; Off is disabled
        "app/etc/config.php": "<?php\nreturn ['modules' => [\n'Acme_Zed' => 1,\n'Acme_Base' => 1,\n'Acme_Aaa' => 1,\n'Acme_Off' => 0,\n]];\n",
        "app/code/Acme/Off/registration.php": "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Acme_Off', __DIR__);\n",
        "app/code/Acme/Off/etc/config.xml": "<config><default><a><b><off_only>7</off_only></b></a></default></config>\n",
    }
    for rel, text in files.items():
        _w(tmp_path, rel, text)
    _clear_caches()
    rs = ef._Resolver(RepoAtCommit(tmp_path, C, worktree_is_commit=True), [])
    assert rs.setting("a/b/mode", "app/code/Acme/Base/x.php")[1] == "aaa"  # the last loaded module wins
    assert rs.setting("a/b/off_only", "x.php")[1] is None  # a disabled module's setting does not exist
    assert ef._preferences(rs.key)["I\\X"] == "Acme\\Aaa\\X"
    (tmp_path / "app/etc/config.php").unlink()  # no config.php: module.xml <sequence> decides
    _w(tmp_path, "app/code/Acme/Aaa/etc/module.xml", '<config><module name="Acme_Aaa"><sequence><module name="Acme_Zed"/>'
                                                     '</sequence></module></config>\n')
    _clear_caches()
    rs = ef._Resolver(RepoAtCommit(tmp_path, C, worktree_is_commit=True), [])
    assert [m for m, _ in ef._module_order(rs.key)] == ["Acme_Base", "Acme_Off", "Acme_Zed", "Acme_Aaa"]
    assert rs.setting("a/b/mode", "x.php")[1] == "aaa"


def test_placeholders_bind_to_their_own_arguments(repo):
    rs = ef._Resolver(repo, ["V/live"])
    tv = {"cfg": "Acme\\Shop\\Model\\Config"}
    c = {"text": "Between %1 and %2", "kind": "message"}
    ef._bind_placeholder(rs, c, ", $cfg->getMinTermLength(), $cfg->getUnknownMax()) ?>", tv)
    assert list(c["placeholders"]) == ["%1"] and c["setting_path"] == "shop/list/min_term_length"
    assert c["note"] == "%2 is getUnknownMax() (not resolved to a setting)"
    d = {"text": "%1 can buy in steps of %2", "kind": "message"}
    ef._bind_placeholder(rs, d, ", $block->getProductName(), $cfg->getMinTermLength()) ?>", tv)
    assert list(d["placeholders"]) == ["%2"]  # %1 is its own argument, not the last getter of the line
    assert d["note"] == "%1 is getProductName() (not resolved to a setting)"
    e = {"text": "Only %1", "kind": "message"}
    ef._bind_placeholder(rs, e, ", strlen($cfg->getMinTermLength()) + 1) ?>", tv)
    assert "placeholders" not in e and "setting_path" not in e  # not a plain getter: not bound


def test_short_empty_state_and_error_texts_stay_messages(repo):
    t = f"{THEME}/Acme_Shop/templates/files.phtml"
    ko = f"{MOD}/view/frontend/web/template/pay.html"
    _w(repo.repo_dir, t, "<?php if (!$block->getFiles()->count()): ?>\n<p><?= __('No files') ?></p>\n<?php endif; ?>\n"
                         "<span><?= __('Upload now') ?></span>\n<?php if (!empty($block->getFiles())): ?>\n"
                         "<h2><?= __('Recent Files') ?></h2>\n<?php endif; ?>\n")
    _w(repo.repo_dir, ko, "<!-- ko ifnot: methods().length -->\n<div translate=\"'Choose one later'\"></div>\n"
                          "<!-- /ko -->\n<div translate=\"'No Payment Methods'\"></div>\n")
    repo = RepoAtCommit(repo.repo_dir, C, worktree_is_commit=True)
    rs = ef._Resolver(repo, ["V/live"])
    kinds = {c["text"]: c["kind"] for c in ef._extract(rs, t) + ef._extract(rs, ko)}
    assert kinds["No files"] == "message" and kinds["Upload now"] == "label" and kinds["Recent Files"] == "label"
    assert kinds["Choose one later"] == "message" and kinds["No Payment Methods"] == "message"


def test_method_definitions_come_from_one_index_per_tree(repo):
    rs = ef._Resolver(repo, ["V/live"])
    ef._method_index.cache_clear()
    assert rs.defs("getMinTermLength") == [(f"{MOD}/Model/Config.php", _line(f"{MOD}/Model/Config.php", "getMinTermLength"))]
    assert rs.defs("getListUrl") and rs.defs("noSuchMethod") == []
    assert ef._method_index.cache_info().misses == 1  # one walk / grep for every name


ELSE_FILES: Dict[str, str] = {
    "templates/signin.html": """<form method="post">
  <input id="mail" name="mail" type="email">
  {% if error %}
    <p class="note">Something went wrong with that.</p>
  {% else %}
    <p>Fill in all fields please.</p>
  {% endif %}
  {% unless form.errors %}
    <p>Details are kept private.</p>
  {% endunless %}
</form>
""",
    "templates/payment.html": """<div class="methods">
  <div ifnot="hasMethods()" translate="'No Payment Methods'"></div>
  <div if="hasMethods()" translate="'Choose a method.'"></div>
</div>
""",
}


def _else_inputs(tmp_path: Path):
    for rel, text in ELSE_FILES.items():
        _w(tmp_path, rel, text)
    _clear_caches()
    brief = ContextBrief(run_id="t", project="p", mode="task", kb={"commit": C}, stage={}, requirements=[
        {"id": "R1", "text": "Signing in with a bad mail shows an error.", "code": [f"templates/signin.html:1-10@{C}"]},
        {"id": "R2", "text": "When no payment method is available the checkout says so.",
         "code": [f"templates/payment.html:1-4@{C}"]}])
    m = UiMap(run_id="t", project="p", kb={"commit": C}, stage={}, targets=[
        {"id": "T1", "requirement_ids": ["R1"], "page": "/signin", "kind": "field", "name": "mail",
         "locator": "page.locator('#mail')", "code": [f"templates/signin.html:2-2@{C}"]}])
    return brief, m, RepoAtCommit(tmp_path, C, worktree_is_commit=True)


def test_else_branch_of_an_error_condition_is_not_harvested_and_knockout_attribute_bindings_are_conditions(tmp_path):
    from src.qa_gen.agentic import obligations as ob

    brief, m, repo = _else_inputs(tmp_path)
    facts = ef.harvest(brief, m, repo, [])
    msg = {f.text: f for f in facts if f.kind == "message"}
    assert msg["Something went wrong with that."].conditions == ["if error"]
    assert "Fill in all fields please." not in msg and "Details are kept private." not in msg
    # `ifnot="..."` / `if="..."` attribute bindings are conditions: the text under ifnot is an empty-state message
    assert msg["No Payment Methods"].conditions == ["not (if hasMethods())"]
    assert ob.negative_kind(msg["No Payment Methods"]) == "message_on_no_match"
    obls = ob.plan(brief, m, facts)
    assert ("R2", "message_on_no_match") in {(o.requirement_id, o.kind) for o in obls}
    assert not [o for o in obls if o.fact_ids and any(f.text in ("Fill in all fields please.",) for f in facts
                                                         if f.id in o.fact_ids)]


def test_attribute_bindings_of_knockout_vue_and_angular_are_template_conditions():
    raw = ("<div ifnot=\"isAvailable()\">A</div>\n<div if=\"a > 0 && b\">B</div>\n<p visible=\"shown\">C</p>\n"
           "<li *ngIf=\"ok\">D</li>\n<li ng-if=\"fine\">E</li>\n<li v-show=\"open\">F</li>\n<li ng-hide=\"gone\">G</li>\n"
           "<input if disabled>\n<div data-bind=\"ifnot: items().length\">H</div>\n")
    ev = ef.generic_condition_events(raw, "x.html")

    def at(needle: str) -> List[str]:
        import bisect
        pos = raw.index(needle)
        return list(ev[bisect.bisect_right([e[0] for e in ev], pos) - 1][1])
    assert at(">A<") == ["not (if isAvailable())"] and at(">B<") == ["if a > 0 && b"]
    assert at(">C<") == ["if shown"] and at(">D<") == ["if ok"] and at(">E<") == ["if fine"]
    assert at(">F<") == ["if open"] and at(">G<") == ["not (if gone)"] and at(">H<") == ["not (if items().length)"]


def test_condition_error_polarity_across_template_syntaxes():
    pol = ef.condition_error_polarity
    for c in ("if error", "if errors.length", "if $block->hasError()", "if !empty($errors)", "if errors.length > 0",
              "not (if !$block->hasError())", "error 'email'", "if status == 'error'", "elseif hasError (after if ok)"):
        assert pol(c) == 1, c
    for c in ("not (if error)", "unless form.errors", "if !$block->hasError()", "not (if errors.length)", "ifnot errors",
              "if not form.errors", "if empty($errors)", "if errors.length === 0", "empty errors", "if $e->isEmpty() && !$error",
              "if count($errors) == 0", "elseif $x (after if $this->hasError())", "if errors|length == 0",
              "if (!$block->hasError())", "if errors.empty?", "if $block->getErrorCount() < 1"):
        assert pol(c) == -1, c
    for c in ("if $x", "if !$ok", "not (if items.length)", "empty items", "if items.length === 0", ""):
        assert pol(c) == 0, c


def test_a_fixed_part_that_is_too_short_to_identify_a_message_is_not_asserted():
    assert ef.cut_at_placeholder("%1 of %2") == "" and ef.cut_at_placeholder("<b>%1</b> items") == ""
    assert ef.cut_at_placeholder("Page %1") == "" and ef.cut_at_placeholder("Hi %1") == ""
    # a prefix of 8+ characters or two words, or a longer fixed part, is still cut
    assert ef.cut_at_placeholder("Showing %1 results") == ""  # one short word either side
    assert ef.cut_at_placeholder("Minimum length is %1") == "Minimum length is"
    assert ef.cut_at_placeholder("Found %1 items in your cart") == "items in your cart"
    assert ef.cut_at_placeholder("Welcome back, %1") == "Welcome back,"
    assert ef.cut_at_placeholder("No placeholders here") == "No placeholders here"
    assert ef.cut_at_placeholder("OK") == "OK"  # no placeholder: the text itself
    facts = [ef.Fact(id="F0000031", kind="message", text="%1 of %2", cite="a:1-1@abc"),
             ef.Fact(id="F0000032", kind="message", text="<b>%1</b> items", cite="a:2-2@abc")]
    for fid in ("F0000031", "F0000032"):
        a = Assertion(kind="text_contains", target="T1", fact=fid)
        problem = ef.fill_from_fact(a, facts)
        assert problem and problem.startswith("fact_without_literal") and "bind" in problem and a.expected in (None, "")
    # with the values bound the whole text is fixed
    b = Assertion(kind="text_contains", target="T1", fact="F0000031")
    assert ef.fill_from_fact(b, facts, {"%1": "3", "%2": "20"}) is None and b.expected == "3 of 20"
