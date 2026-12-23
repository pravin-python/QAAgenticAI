"""Offline tests of test-generation stage 1 (Context): models, code checks, URL resolution, diff parsing, the change-mode graph
walk, form_rules and the researcher's repair / revision flow. No database, no network, no model, no git commits."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.qa_gen.agentic import change_context as cc
from src.qa_gen.agentic import researcher as rs
from src.qa_gen.agentic.context_checks import (
    RepoAtCommit,
    catalogue_row_self_specified,
    check_citation,
    classify_url,
    issues_for_revision,
    quote_in_task,
    validate_brief,
    values_missing_from_code,
)
from src.qa_gen.agentic.form_rules import lookup_rules
from src.qa_gen.agentic.models import ContextBrief, Requirement, ResearcherOutput
from src.retrieval.evidence import EvidenceLedger

C = "abc1234567"


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> RepoAtCommit:
    """A tiny Magento tree: a Contact module with a route and a controller, a theme template, and the validation library."""
    _w(tmp_path, "vendor/magento/module-contact/registration.php",
       "<?php\n\\Magento\\Framework\\Component\\ComponentRegistrar::register(\\Magento\\Framework\\Component\\ComponentRegistrar::MODULE, 'Magento_Contact', __DIR__);\n")
    _w(tmp_path, "vendor/magento/module-contact/etc/frontend/routes.xml",
       '<config><router id="standard"><route id="contact" frontName="contact"><module name="Magento_Contact"/></route></router></config>\n')
    _w(tmp_path, "vendor/magento/module-contact/Controller/Index/Post.php", "<?php\nclass Post {}\n")
    _w(tmp_path, "vendor/magento/module-contact/Controller/Index/Index.php", "<?php\nclass Index {}\n")
    _w(tmp_path, "app/code/Old/Copy/.Hidden/registration.php",
       "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Old_Copy', __DIR__);\n")
    _w(tmp_path, "app/design/frontend/V/t/Magento_Contact/templates/form.phtml",
       "<form>\n<input name=\"name\" data-validate=\"{required:true}\"/>\n<input name=\"email\" data-validate=\"{required:true, 'validate-email':true}\"/>\n"
       "<label>Minimum 8 characters</label>\n</form>\n")
    _w(tmp_path, "lib/web/mage/validation.js",
       "(function () {\n    var rules = {\n        'validate-email': [\n            function (v) {\n                return true;\n            },\n"
       "            $.mage.__('Please enter a valid email address (Ex: johndoe@domain.com).')\n        ],\n"
       "        'validate-customer-password': [\n            function (v) {\n                if (a) {\n"
       "                    this.msg = $.mage.__('Minimum length of this field must be equal or greater than %1 symbols.');\n"
       "                }\n                this.msg = $.mage.__('Minimum of different classes of characters in password is %1.');\n"
       "            },\n            function () { return this.msg; }\n        ]\n    };\n"
       "    var messages = {\n        required: $.mage.__('This is a required field.'),\n    };\n})();\n")
    _w(tmp_path, "lib/web/jquery/jquery.validate.js",
       "messages: {\n    required: \"This field is required.\",\n    minlength: $.validator.format( \"Please enter at least {0} characters.\" ),\n}\n")
    return RepoAtCommit(tmp_path, C, worktree_is_commit=True)


# ----------------------------------------------------------------------------------------------------------------------
# models and JSON
# ----------------------------------------------------------------------------------------------------------------------
def test_researcher_json_is_found_in_a_fence_or_in_prose_and_validated():
    text = 'Here you go:\n```json\n{"requirements": [{"id": "R1", "text": "x", "task_quote": "q", "code": "a.php:1@abc1234567", '\
           '"page_should": {"do": "show it"}}], "candidate_urls": ["/a/"]}\n```'
    out = rs.parse_output(text)
    assert out.requirements[0].code == ["a.php:1@abc1234567"] and out.requirements[0].page_should.do == ["show it"]
    assert rs.parse_output('blah {"requirements": []} blah').requirements == []
    with pytest.raises(ValueError):
        rs.parse_output("no json here")


# ----------------------------------------------------------------------------------------------------------------------
# code checks
# ----------------------------------------------------------------------------------------------------------------------
def test_quotes_must_be_words_of_the_task():
    task = "The contact form needs a name, an email and a comment; an invalid email address is rejected."
    assert quote_in_task("an invalid email address is rejected", task)
    assert quote_in_task("Needs a NAME", task)
    assert not quote_in_task("the phone number is required", task)
    assert not quote_in_task("", task)


def test_citations_are_checked_for_commit_bounds_wiki_and_retrieval(repo: RepoAtCommit):
    good = f"app/design/frontend/V/t/Magento_Contact/templates/form.phtml:2-3@{C}"
    assert check_citation(good, repo, None)[0] is None
    assert "data-validate" in check_citation(good, repo, None)[1]
    assert check_citation(f"app/design/frontend/V/t/Magento_Contact/templates/form.phtml:2-99@{C}", repo, None)[0] == "bad_range"
    assert check_citation("app/design/frontend/V/t/Magento_Contact/templates/form.phtml:2@0000000000", repo, None)[0] == "wrong_commit"
    assert check_citation(f"nope/file.php:1@{C}", repo, None)[0] == "file_not_found"
    assert check_citation("wiki:modules/Magento_Contact.md", repo, None)[0] == "wiki_not_evidence"
    ledger = EvidenceLedger()
    assert check_citation(good, repo, ledger)[0] == "not_retrieved"
    ledger.add_citation_string(f"app/design/frontend/V/t/Magento_Contact/templates/form.phtml:1-5@{C}", origin="read_source")
    assert check_citation(good, repo, ledger)[0] is None


def test_values_in_page_should_must_be_in_the_cited_code():
    req = Requirement(id="R1", text="t", page_should={"do": ['show "This is a required field."', "minimum 8 characters"]})
    assert values_missing_from_code(req, "msg: 'This is a required field.' min 8") == []
    assert values_missing_from_code(req, "nothing here") == ['"This is a required field."', "8"]


def test_a_label_the_task_names_is_checked_even_when_contain_lists_it_unquoted():
    # seen live: the task said "clicking View All returns to the unfiltered brand page"; contain held `View All` (no
    # quotes), so it was never compared with the cited template, whose live-theme copy had dropped the link
    def req(quote, contain):
        return Requirement(id="R1", text=quote, source="task", task_quote=quote, page_should={"contain": contain})

    r = req("Clicking View All returns to the unfiltered brand page", ["View All", "brand list", "?char=A"])
    assert values_missing_from_code(r, '<ul class="characters-filter"></ul>') == ['"View All"']
    assert values_missing_from_code(r, "<a><?php echo __('View All'); ?></a>") == []
    # descriptions, dynamic values and words that merely start a sentence are not labels
    assert values_missing_from_code(req("Brand list shows every brand", ["Brand list"]), "") == []
    assert values_missing_from_code(req("then add to cart is enabled", ["add to cart"]), "") == []
    assert values_missing_from_code(req('Press the "Add to Cart" button', ["Add to Cart"]), "") == ['"Add to Cart"']
    # change mode (no task quote): unchanged
    assert values_missing_from_code(Requirement(id="R1", text="t", page_should={"contain": ["View All"]}), "") == []


def _brief(reqs, task="The contact form needs a name; an invalid email address is rejected.", urls=()):
    return ContextBrief(run_id="r", project="p", mode="task", task=task, url="https://shop.test/",
                        kb={"snapshot": 1, "commit": C}, stage={}, requirements=reqs, candidate_urls=list(urls))


def test_validate_brief_drops_bad_citations_marks_unclear_and_flags_invented_and_test_only(repo: RepoAtCommit):
    tpl = f"app/design/frontend/V/t/Magento_Contact/templates/form.phtml:2-2@{C}"
    ledger = EvidenceLedger()
    ledger.add_citation_string(f"app/design/frontend/V/t/Magento_Contact/templates/form.phtml:1-6@{C}", origin="read_source")
    ledger.add_citation_string(f"vendor/magento/module-contact/Controller/Index/Post.php:1-2@{C}", origin="read_source")
    reqs = [
        Requirement(id="R1", text="name required", task_quote="needs a name", code=[tpl], pages=["/contact/"]),
        Requirement(id="R2", text="email invalid", task_quote="an invalid email address is rejected",
                    code=[f"lib/web/mage/validation.js:7@{C}"], pages=["/contact/"]),  # never retrieved
        Requirement(id="R3", text="phone", task_quote="phone is required", code=[tpl], pages=["/contact/"]),
        Requirement(id="R4", text="x", task_quote="needs a name", code=[f"vendor/magento/module-contact/Controller/Index/Post.php:1-2@{C}"],
                    pages=["/contact/"]),
    ]
    b = validate_brief(_brief(reqs, urls=["/contact/", "/nope/x/y"]), repo, ledger)
    v = b.validation
    assert [d["problem"] for d in v["citations_dropped"]] == ["not_retrieved"]
    assert b.requirements[1].status == "unclear" and b.requirements[1].code == []
    assert v["quotes_not_in_task"] == ["R3"]
    assert v["urls_needing_attention"] == ["/nope/x/y"] and not v["ok"]
    issues = issues_for_revision(b)
    assert any("R2" in i and "read_source" in i for i in issues) and any("R3" in i for i in issues)
    # a requirement backed only by test code is flagged
    _w(repo.repo_dir, "dev/tests/integration/ContactTest.php", "<?php\n// test\n")
    ledger.add_citation_string(f"dev/tests/integration/ContactTest.php:1-2@{C}", origin="read_source")
    b2 = validate_brief(_brief([Requirement(id="R1", text="n", task_quote="needs a name",
                                            code=[f"dev/tests/integration/ContactTest.php:1-2@{C}"], pages=["/contact/"])]), repo, ledger)
    assert b2.validation["only_test_code_cited"] == ["R1"] and any("only test code" in i for i in issues_for_revision(b2))


def test_a_catalogue_rows_own_pass_wording_stays_cited_without_code(repo: RepoAtCommit):
    """Run 20261216-112335: 19 of 43 cases were pointless "Clarification needed" questions - [TC001]/[TC009]/[MAG-CMS-001]
    etc, whose own text already says what passes, were downgraded to `unclear` for want of a code citation they never
    needed. They must stay `cited` with no code, while an ordinary task-mode requirement without one still goes `unclear`."""
    assert catalogue_row_self_specified(
        Requirement(id="[TC001]", text="[TC001] Open the page URL. Pass: The page loads successfully.",
                    task_quote="[TC001] Open the page URL. Pass: The page loads successfully.", source="task"))
    assert catalogue_row_self_specified(
        Requirement(id="R16", text="Favicon loads correctly",
                    task_quote="[TC009] Check the favicon. Pass: The favicon loads correctly.", source="task"))
    assert not catalogue_row_self_specified(  # not bracketed as a catalogue id: an ordinary task sentence
        Requirement(id="R2", text="email invalid", task_quote="an invalid email address is rejected", source="task"))
    assert not catalogue_row_self_specified(  # bracketed but not from the task (code mode / a live finding)
        Requirement(id="[TC001]", text="[TC001] Open the page URL. Pass: The page loads successfully.",
                    task_quote="[TC001] Open the page URL. Pass: The page loads successfully.", source="code"))

    reqs = [
        Requirement(id="[TC001]", text="[TC001] Open the page URL. Pass: The page loads successfully.",
                    task_quote="[TC001] Open the page URL. Pass: The page loads successfully.", pages=["/"]),
        Requirement(id="R2", text="email invalid", task_quote="an invalid email address is rejected", pages=["/contact/"]),
    ]
    b = validate_brief(_brief(reqs, task="[TC001] Open the page URL. Pass: The page loads successfully. "
                                         "an invalid email address is rejected", urls=["/", "/contact/"]), repo, EvidenceLedger())
    assert b.requirements[0].status == "cited" and b.requirements[0].code == [] and b.requirements[0].unclear_reason is None
    assert b.requirements[1].status == "unclear"  # unchanged: still needs code or a person's answer
    assert b.done_when["every_requirement_cited_or_unclear"] is True  # self-specified without code, or unclear: both ok


def test_candidate_urls_are_resolved_with_routes_and_controllers(repo: RepoAtCommit):
    st = lambda u: classify_url(u, "https://shop.test/", repo)["status"]  # noqa: E731
    assert classify_url("/contact/index/post", None, repo)["controller_file"].endswith("Controller/Index/Post.php")
    assert st("https://shop.test/contact") == "controller"  # default controller / action = index
    assert st("/contact/nope/x") == "front_name"
    assert st("/brakes.html") == "rewrite_or_cms"
    assert st("/about-us") == "rewrite_or_cms"
    assert st("/nosuch/a/b") == "unknown"
    assert st("https://other.test/x") == "external"
    assert st("/") == "home"
    assert st("{product_url}") == "placeholder"


# ----------------------------------------------------------------------------------------------------------------------
# form_rules
# ----------------------------------------------------------------------------------------------------------------------
def test_form_rules_returns_each_rule_message_with_its_line(repo: RepoAtCommit):
    found = {e["rule"]: e for e in lookup_rules(repo, ["required", "validate-email", "validate-customer-password", "minlength", "nosuch"], C)}
    assert found["required"]["message"] == "This is a required field."  # Magento's override, not jQuery's default
    assert found["required"]["message_citation"].startswith("lib/web/mage/validation.js:")
    assert found["validate-email"]["message"].startswith("Please enter a valid email address")
    assert len(found["validate-customer-password"]["all_messages"]) == 2
    assert found["minlength"]["message"] == "Please enter at least {0} characters."
    assert "not found" in found["nosuch"]["note"]
    line = int(found["validate-email"]["message_citation"].split(":")[1].split("-")[0])
    assert "valid email" in repo.lines("lib/web/mage/validation.js")[line - 1]


# ----------------------------------------------------------------------------------------------------------------------
# change mode
# ----------------------------------------------------------------------------------------------------------------------
DIFF = """--- a/app/code/D/Order/Plugin/Check.php\t2026-01-01
+++ b/app/code/D/Order/Plugin/Check.php\t2026-01-01
@@ -36,8 +36,7 @@
 		$payment = $quote->getPayment();
 		if ($bad) {
-			return;
-			//throw new LocalizedException(__('Old message.'));
+			throw new LocalizedException(__('Please enter your purchase order number.'));
 		}
 	}
 }
diff --git a/app/code/D/Order/etc/crontab.xml b/app/code/D/Order/etc/crontab.xml
--- a/app/code/D/Order/etc/crontab.xml
+++ b/app/code/D/Order/etc/crontab.xml
@@ -3,1 +3,1 @@
-<schedule>0 * * * *</schedule>
+<schedule>*/5 * * * *</schedule>
"""


def test_unified_diff_is_parsed_into_line_ranges_per_side():
    files = cc.parse_unified_diff(DIFF)
    assert [f.path for f in files] == ["app/code/D/Order/Plugin/Check.php", "app/code/D/Order/etc/crontab.xml"]
    assert files[0].ranges("old") == [(38, 39)] and files[0].ranges("new") == [(38, 38)]
    assert files[0].hunks[0].added[0][1].strip().startswith("throw new LocalizedException")
    assert cc.not_ui_reason(files[1].path).startswith("cron job")


def test_file_nodes_and_framework_pages():
    r = RepoAtCommit(None, C)
    assert cc.file_nodes("app/design/frontend/Mgs/blank/Magento_Customer/templates/form/register.phtml", r) == ["Magento_Customer::form/register.phtml"]
    assert cc.file_nodes("app/code/V/M/view/frontend/layout/customer_account_create.xml", r) == ["frontend:customer_account_create"]
    assert cc.file_nodes("app/code/V/M/view/frontend/web/js/view/thing.js", r) == ["V_M/js/view/thing"]
    assert cc.framework_page("Magento\\Quote\\Model\\QuoteManagement\\Interceptor::submit") == "/checkout/"
    assert cc.framework_page("Magento\\Customer\\Model\\AccountManagement::createAccount") == "/customer/account/create/"
    assert cc.framework_page("Magento\\Framework\\App\\Http") is None


class _FakeCur:
    """Answers the change-mode queries from small in-memory tables."""

    def __init__(self, units, nodes, edges):
        self.units, self.nodes, self.edges = units, nodes, edges
        self._rows = []

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("SELECT unit_type"):
            path, a, b = params[2], params[5], params[4]
            self._rows = [u for u in self.units if u["path"] == path and u["line_start"] <= b and u["line_end"] >= a]
            self._rows = [{"unit_type": u["unit_type"], "symbol_or_path": u["sym"], "line_start": u["line_start"],
                           "line_end": u["line_end"], "metadata": u["meta"]} for u in self._rows]
        elif s.startswith("SELECT src_node_id, dst_node_id, evidence_span"):
            prefix = params[2].replace("\\_", "_")[:-1]
            self._rows = [{"src_node_id": e[0], "dst_node_id": e[2], "evidence_span": e[3]} for e in self.edges if (e[3] or "").startswith(prefix)]
        elif s.startswith("SELECT node_id FROM kg_nodes"):
            self._rows = [{"node_id": n} for n, v in self.nodes.items() if v["name"] in params[2]]
        elif s.startswith("SELECT node_id, node_kind"):
            self._rows = [{"node_id": n, **v} for n, v in self.nodes.items() if n in params[2]]
        elif s.startswith("SELECT src_node_id AS other"):
            nid, back, fwd = params[2], params[3], params[7]
            self._rows = [{"other": e[0], "edge_kind": e[1]} for e in self.edges if e[2] == nid and e[1] in back]
            self._rows += [{"other": e[2], "edge_kind": e[1]} for e in self.edges if e[0] == nid and e[1] in fwd]
        elif s.startswith("SELECT object_value FROM facts"):
            self._rows = []
        else:
            raise AssertionError(f"unexpected SQL: {s[:80]}")

    def fetchall(self):
        return list(self._rows)


def test_change_mode_walks_from_a_changed_plugin_to_the_page_and_lists_cron_as_not_ui(repo: RepoAtCommit):
    _w(repo.repo_dir, "app/code/D/Order/Plugin/Check.php", "\n".join(f"line {i}" for i in range(1, 50)))
    _w(repo.repo_dir, "app/code/D/Order/etc/crontab.xml", "\n".join(f"line {i}" for i in range(1, 6)))
    m = "php:D\\Order\\Plugin\\Check::beforeSubmit"
    units = [{"path": "app/code/D/Order/Plugin/Check.php", "unit_type": "code_symbol", "line_start": 31, "line_end": 42,
              "sym": "app/code/D/Order/Plugin/Check.php::D\\Order\\Plugin\\Check::beforeSubmit",
              "meta": {"graph_node_id": m, "symbol_kind": "php_method"}}]
    nodes = {m: {"node_kind": "php_method", "name": "D\\Order\\Plugin\\Check::beforeSubmit", "source_path": "app/code/D/Order/Plugin/Check.php"},
             "ext": {"node_kind": "php_external_method", "name": "Magento\\Quote\\Model\\QuoteManagement::submit", "source_path": None},
             "cb": {"node_kind": "php_class", "name": "Q\\Gateway\\Controller\\Payment\\Callback", "source_path": "app/code/Q/G/Controller/Payment/Callback.php"}}
    edges = [(m, "plugin_before", "ext", "app/code/D/Order/etc/di.xml:10@" + C), ("cb", "calls", "ext", None)]
    cur = _FakeCur(units, nodes, edges)
    changes = cc.parse_unified_diff(DIFF)
    got = cc.changed_units(cur, "p", 1, changes, "old", repo)
    reqs, not_ui, walk = cc.build_change_requirements(got, C, cur, "p", 1, repo, "old")
    assert len(reqs) == 1 and reqs[0].pages == ["/checkout/"] and "framework_map" in reqs[0].trace[0]
    assert reqs[0].page_should.contain == ['"Please enter your purchase order number."']
    assert any("Old message." in d for d in reqs[0].page_should.do)
    assert reqs[0].code[0] == f"app/code/D/Order/Plugin/Check.php:38-39@{C}"
    assert len(not_ui) == 1 and not_ui[0].reason.startswith("cron job")


# ----------------------------------------------------------------------------------------------------------------------
# researcher flow (scripted model)
# ----------------------------------------------------------------------------------------------------------------------
def test_researcher_repairs_bad_json_once_and_revises_once(monkeypatch):
    replies = iter([
        "I could not finish",  # unparseable -> repair turn
        '{"requirements": [{"id": "R1", "text": "a", "task_quote": "made up", "code": []}]}',
        '{"requirements": [{"id": "R1", "text": "a", "task_quote": "needs a name", "code": ["x.php:1@abc1234567"]}]}',
    ])
    prompts = []

    async def turn(text):
        prompts.append(text)
        return next(replies)

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(rs, "build_researcher", lambda *a, **k: object())
    monkeypatch.setattr(rs, "_run", fake_run)
    seen = []

    def validate(out: ResearcherOutput):
        seen.append(out.requirements[0].task_quote)
        return ["R1: task_quote is not words of the task."] if out.requirements[0].task_quote == "made up" else []

    out, info = rs.research_task("p", "needs a name", None, {"snapshot": 1, "commit": C}, validate)
    assert out.requirements[0].task_quote == "needs a name"
    assert len(prompts) == 3 and "code checker found" in prompts[2]
    # the repair turn passes on what the parser said, not only "reply with the JSON"
    assert "Reply with ONLY the complete corrected JSON" in prompts[1] and "no JSON object in the reply" in prompts[1]
    assert [r["round"] for r in info["rounds"]] == [1, 2] and info["rounds"][1]["issues"] == []
    assert len(info["errors"]) == 1


def test_repeated_reads_get_a_reminder_and_skip_the_budget():
    once = rs.ReadOnce()
    tool = SimpleNamespace(name="read_source")
    assert once.before_tool(tool, {"ref": "a.php", "start_line": 1, "end_line": 50}, None) is None
    once.after_tool(tool, {"ref": "a.php"}, None, {"citation": f"a.php:1-50@{C}"})
    again = once.before_tool(tool, {"ref": "a.php", "start_line": 5, "end_line": 9}, None)
    # the reminder cites exactly the requested lines (inside what was read), so the model need not ask again
    assert again["already_read"] and again["citation"] == f"a.php:5-9@{C}"
    assert once.before_tool(tool, {"ref": "a.php", "start_line": 40, "end_line": 90}, None) is None
    assert once.before_tool(SimpleNamespace(name="search"), {}, None) is None


def test_leftover_copy_nodes_count_only_when_the_live_module_has_the_same_file(repo: RepoAtCommit):
    _w(repo.repo_dir, "app/code/D/Inq/view/frontend/layout/catalog_product_view.xml", "<page/>\n")
    assert cc.live_twin("app/code/D/.Inq/view/frontend/layout/catalog_product_view.xml", repo) == "app/code/D/Inq/view/frontend/layout/catalog_product_view.xml"
    assert cc.live_twin("app/code/D/.Gone/etc/module.xml", repo) is None  # a hidden module with no live copy stays excluded
    assert cc.live_twin("app/code/D/Inq/old/view/frontend/layout/catalog_product_view.xml", repo) == "app/code/D/Inq/view/frontend/layout/catalog_product_view.xml"


def test_inline_source_line_numbers_are_not_page_values():
    # Seen live (wpro product inquiry): the researcher wrote where a message comes from; 1711 / 84 are line numbers.
    req = Requirement(id="R1", text="t", page_should={"do": [
        'shows "This is a required field." when Name is empty (client rule required, lib/web/mage/validation.js:1711-1711)',
        'fallback text at Save.php:84-84@aad271a415, max 8 chars']})
    assert values_missing_from_code(req, "'This is a required field.' maxlength 8") == []
    assert values_missing_from_code(req, "'This is a required field.'") == ["8"]  # a real number in the text still counts


def test_tool_budget_counts_over_the_whole_run_not_per_turn():
    # Seen live: each turn is a new ADK invocation, so a per-invocation budget allowed 84 calls on a budget of 40.
    budget = rs.run_budget(3)
    tool = SimpleNamespace(name="search")
    for inv in ("turn-1", "turn-1", "turn-2"):
        assert budget.before_tool(tool, {}, SimpleNamespace(invocation_id=inv)) is None
    assert budget.before_tool(tool, {}, SimpleNamespace(invocation_id="turn-3"))["budget"] == 3  # 4th call refused
    assert budget.used() == 4
    budget.max_calls = budget.used() + 1  # the revision round's extra calls
    assert budget.before_tool(tool, {}, SimpleNamespace(invocation_id="turn-3")) is None


def _scripted(monkeypatch, replies, slow_after=None):
    calls = {"n": 0}

    async def turn(text):
        calls["n"] += 1
        if slow_after is not None and calls["n"] > slow_after:
            await asyncio.sleep(3600)  # a request that never answers
        r = replies[calls["n"] - 1]
        if isinstance(r, Exception):
            raise r
        return r

    async def fake_run(agent, flow):
        return await flow(turn)

    monkeypatch.setattr(rs, "build_researcher", lambda *a, **k: object())
    monkeypatch.setattr(rs, "_run", fake_run)


GOOD = '{"requirements": [{"id": "R1", "text": "a", "task_quote": "needs a name", "code": ["x.php:1@abc1234567"]}]}'


def test_researcher_time_limit_keeps_the_round_one_answer(monkeypatch):
    # Seen live: one model request hung and the whole run was killed with nothing saved.
    monkeypatch.setenv("QA_RESEARCHER_SECONDS", "60")
    monkeypatch.setattr(rs, "run_seconds", lambda: 0.2)
    _scripted(monkeypatch, [GOOD], slow_after=1)  # round 1 answers, the revision never does
    out, info = rs.research_task("p", "needs a name", None, {"commit": C}, lambda o: ["R1: fix it"])
    assert out is not None and out.requirements[0].id == "R1"
    assert "time limit" in info["errors"][-1]["error"] and "kept the last answer" in info["errors"][-1]["error"]


def test_researcher_api_failure_before_any_answer_is_reported(monkeypatch):
    _scripted(monkeypatch, [RuntimeError("Timeout: request took too long")])
    out, info = rs.research_task("p", "needs a name", None, {"commit": C}, lambda o: [])
    assert out is None and info["errors"][-1]["error"].startswith("researcher failed: RuntimeError")


EMPTY = '{"requirements": []}'


def test_zero_requirements_with_zero_tool_calls_gets_one_revision_round(monkeypatch):
    # Seen live (20261217-105217): a valid, empty answer with zero tool calls passed every check and ended the stage
    # with no requirements. Nothing in `validate` flags "empty" as wrong, so this must be caught before `validate` runs.
    _scripted(monkeypatch, [EMPTY, GOOD])
    out, info = rs.research_task("p", "needs a name", None, {"commit": C}, lambda o: [])
    assert out is not None and len(out.requirements) == 1 and out.requirements[0].id == "R1"
    assert [r["round"] for r in info["rounds"]] == [1, 2]
    assert "no tool calls" in info["rounds"][0]["issues"][0]
    assert "revision_dropped" not in info


def test_revision_turn_parse_failure_keeps_round_one_but_flags_it(monkeypatch):
    # Seen live (20261217-110034): the revision turn's reply failed to parse, and round 1's flagged-wrong output was
    # kept with no visible sign the revision was ever attempted or lost.
    _scripted(monkeypatch, [GOOD, "not json at all"])
    out, info = rs.research_task("p", "needs a name", None, {"commit": C}, lambda o: ["R1: fix it"])
    assert out is not None and out.requirements[0].id == "R1"  # round 1's output, unrevised
    assert [r["round"] for r in info["rounds"]] == [1]  # no round 2: the revision reply never parsed
    assert info["revision_dropped"]["issues"] == ["R1: fix it"]
    assert "could not be parsed" in info["revision_dropped"]["note"]


def test_endless_repeat_reads_are_charged_to_the_budget_after_a_few_free_ones():
    # Seen live (car newsletter): the same read_source call 171 times in a row; free reminders never ended the loop.
    budget = rs.run_budget(3)
    once = rs.ReadOnce(free_repeats=2, charge=budget.before_tool)
    tool, ctx = SimpleNamespace(name="read_source"), SimpleNamespace(invocation_id="t")
    args = {"ref": "a.php", "start_line": 1, "end_line": 50}
    once.after_tool(tool, args, ctx, {"citation": f"a.php:1-50@{C}"})
    replies = [once.before_tool(tool, args, ctx) for _ in range(6)]
    assert all(r["already_read"] for r in replies[:5]) and budget.used() == 4
    assert "STOP" in replies[3]["note"] and "STOP" not in replies[1]["note"]
    assert replies[5].get("budget") == 3  # budget spent: the model now gets no tools and must answer
    assert budget.exhausted(ctx)


def test_nested_quotes_stay_one_value():
    from src.qa_gen.agentic.context_checks import quoted_values

    line = 'input with data-validate="{required:true, \'validate-email\':true}" and \'Subscribe\''
    assert quoted_values(line) == ["{required:true, 'validate-email':true}", "Subscribe"]


def test_reserved_word_action_and_post_only_controller(repo: RepoAtCommit):
    from src.qa_gen.agentic.context_checks import classify_url, route_table, _module_dirs

    _w(repo.repo_dir, "app/code/V/News/registration.php",
       "<?php ComponentRegistrar::register(ComponentRegistrar::MODULE, 'V_News', __DIR__);\n")
    _w(repo.repo_dir, "app/code/V/News/etc/frontend/routes.xml",
       '<config><router id="standard"><route id="newsletter" frontName="newsletter"><module name="V_News"/></route></router></config>\n')
    _w(repo.repo_dir, "app/code/V/News/Controller/Subscriber/NewAction.php",
       "<?php class NewAction extends Base implements HttpPostActionInterface {}\n")
    route_table.cache_clear(); _module_dirs.cache_clear()
    hit = classify_url("/newsletter/subscriber/new/", None, repo)
    assert hit["status"] == "controller" and hit["controller_file"].endswith("Subscriber/NewAction.php") and hit["post_only"]

    brief = ContextBrief(run_id="r", project="p", mode="task", task="an empty email is rejected", kb={}, stage={}, requirements=[
        Requirement(id="R1", text="t", task_quote="an empty email", pages=["/newsletter/subscriber/new/"])])
    validate_brief(brief, repo, None, require_ledger=False)
    assert brief.validation["pages_that_only_accept_post"] == [{"requirement": "R1", "url": "/newsletter/subscriber/new/"}]
    assert not brief.validation["ok"]
    assert any("only accepts POST" in i for i in issues_for_revision(brief))


def test_live_post_form_action_is_retargeted_to_the_page_that_contains_the_form(repo: RepoAtCommit):
    action = "https://shop.test/newsletter/subscriber/new/"
    brief = _brief([Requirement(id="R1", text="Newsletter email is required",
                                task_quote="Newsletter email is required", pages=[action])], urls=[action])
    brief.kb["live_clues"] = {"forms": [{"action": "/newsletter/subscriber/new/", "method": "post"}]}

    validate_brief(brief, repo, None, require_ledger=False)

    assert brief.requirements[0].pages == ["/"]
    assert brief.candidate_urls == ["/"]
    assert brief.validation["post_form_actions_retargeted"] == [{"requirement": "R1", "from": action, "to": "/"}]


def test_a_citation_one_line_off_the_value_is_widened(repo: RepoAtCommit):
    # Seen live (car newsletter): data-validate is on line 23, the researcher cited line 22.
    _w(repo.repo_dir, "app/design/t/subscribe.phtml",
       "<form id=\"newsletter-validate-detail\">\n<input name=\"email\"\n placeholder=\"x\"\n"
       " data-validate=\"{required:true, 'validate-email':true}\"/>\n</form>\n")
    led = EvidenceLedger()
    led.add_citation_string(f"app/design/t/subscribe.phtml:1-5@{C}")  # the whole file was read
    brief = ContextBrief(run_id="r", project="p", mode="task", task="an empty email is rejected", kb={}, stage={}, requirements=[
        Requirement(id="R1", text="t", task_quote="an empty email", pages=["/"],
                    code=[f"app/design/t/subscribe.phtml:3-3@{C}"],
                    page_should={"contain": ["input with data-validate=\"{required:true, 'validate-email':true}\""]})])
    validate_brief(brief, repo, led)
    assert brief.requirements[0].code == [f"app/design/t/subscribe.phtml:3-4@{C}"]
    assert brief.validation["citations_widened"][0]["to"].endswith(":3-4@" + C)
    assert brief.validation["values_not_in_cited_code"] == [] and brief.validation["ok"]


def _theme_repo(repo: RepoAtCommit, child_label: str = "Email") -> None:
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic.context_checks import _module_dirs

    _w(repo.repo_dir, "app/design/frontend/V/blank/theme.xml", "<theme><title>b</title></theme>\n")
    _w(repo.repo_dir, "app/design/frontend/V/child/theme.xml", "<theme><parent>V/blank</parent></theme>\n")
    _w(repo.repo_dir, "app/design/frontend/V/rtl/theme.xml", "<theme><parent>V/child</parent></theme>\n")
    _w(repo.repo_dir, "app/design/frontend/V/blank/Magento_Newsletter/templates/subscribe.phtml",
       "<form>\n<label>Email</label>\n<input data-validate=\"{required:true}\"/>\n</form>\n")
    _w(repo.repo_dir, "app/design/frontend/V/child/Magento_Newsletter/templates/subscribe.phtml",
       f"<div>\n<form>\n<label>{child_label}</label>\n<input data-validate=\"{{required:true}}\"/>\n</form>\n</div>\n")
    th._themes.cache_clear(); _module_dirs.cache_clear()


def _brief_with(code, contain, theme=None, pages=("/",)):
    return ContextBrief(run_id="r", project="p", mode="task", task="an empty email is rejected", kb={"theme": theme},
                        stage={}, requirements=[Requirement(id="R1", text="t", task_quote="an empty email", pages=list(pages),
                                                            code=code, page_should={"contain": contain})])


def test_theme_fallback_finds_the_file_the_live_theme_renders(repo: RepoAtCommit):
    from src.qa_gen.agentic import themes as th

    _theme_repo(repo)
    assert th.chain("V/rtl", repo) == ["V/rtl", "V/child", "V/blank"]
    tid = th.template_id("app/design/frontend/V/blank/Magento_Newsletter/templates/subscribe.phtml", repo)
    assert tid == ("Magento_Newsletter", "subscribe.phtml")
    assert th.rendered_file(tid, "V/rtl", repo).endswith("V/child/Magento_Newsletter/templates/subscribe.phtml")
    assert th.rendered_file(tid, "V/blank", repo).endswith("V/blank/Magento_Newsletter/templates/subscribe.phtml")


def test_citation_of_a_parent_theme_template_moves_to_the_live_theme(repo: RepoAtCommit):
    # Seen live (car): Mgs/mgsblank's subscribe.phtml cited; the live theme Mgs/unero renders its own copy.
    _theme_repo(repo)
    brief = _brief_with([f"app/design/frontend/V/blank/Magento_Newsletter/templates/subscribe.phtml:1-4@{C}"],
                        ['input with data-validate="{required:true}"', 'label "Email"'], theme="V/child")
    validate_brief(brief, repo, None, require_ledger=False)
    assert brief.requirements[0].code == [f"app/design/frontend/V/child/Magento_Newsletter/templates/subscribe.phtml:3-4@{C}"]
    assert brief.validation["citations_moved_to_live_theme"][0]["theme"] == "V/child"
    assert brief.validation["ok"]


def test_a_value_that_differs_in_a_theme_is_flagged(repo: RepoAtCommit):
    _theme_repo(repo, child_label="Your e-mail")  # the child theme changed the label
    brief = _brief_with([f"app/design/frontend/V/blank/Magento_Newsletter/templates/subscribe.phtml:1-4@{C}"],
                        ['label "Email"'])  # no theme configured: all three are checked
    validate_brief(brief, repo, None, require_ledger=False)
    differs = brief.validation["values_not_in_theme_template"]
    assert {d["theme"] for d in differs} == {"V/child", "V/rtl"} and differs[0]["values_not_there"] == ['"Email"']
    assert not brief.validation["ok"] and any("renders" in i for i in issues_for_revision(brief))


def test_wide_citations_are_cut_to_the_value_lines_or_flagged(repo: RepoAtCommit):
    body = "".join(f"line {i}\n" for i in range(1, 121))
    body = body.replace("line 30\n", "__('Thank you for your subscription.')\n").replace("line 33\n", "__('The confirmation request has been sent.')\n")
    body = body.replace("line 100\n", "__('This email address is already subscribed.')\n")
    _w(repo.repo_dir, "app/code/V/N/Controller/NewAction.php", body)
    brief = _brief_with([f"app/code/V/N/Controller/NewAction.php:1-120@{C}"],
                        ['"Thank you for your subscription."', '"The confirmation request has been sent."',
                         '"This email address is already subscribed."'])
    validate_brief(brief, repo, None, require_ledger=False)
    assert brief.requirements[0].code == [f"app/code/V/N/Controller/NewAction.php:30-33@{C}",
                                          f"app/code/V/N/Controller/NewAction.php:100-100@{C}"]
    assert brief.validation["ok"]

    brief = _brief_with([f"app/code/V/N/Controller/NewAction.php:1-120@{C}"], [])  # nothing to anchor the lines
    validate_brief(brief, repo, None, require_ledger=False)
    assert brief.validation["citations_too_wide"][0]["lines"] == 120 and not brief.validation["ok"]


def test_older_controller_that_reads_post_and_only_redirects_is_a_form_target(repo: RepoAtCommit):
    from src.qa_gen.agentic.context_checks import post_only_basis

    _w(repo.repo_dir, "app/code/D/Inq/Controller/Inquiry/Save.php",
       "<?php class Save extends Action { function __construct(PageFactory $pageFactory) {}\n"
       " function execute() { $d = $this->getRequest()->getPostValue();\n"
       " $r = $this->resultFactory->create(ResultFactory::TYPE_REDIRECT); return $r->setUrl($this->_redirect->getRefererUrl()); } }\n")
    _w(repo.repo_dir, "app/code/D/Inq/Controller/Inquiry/View.php",
       "<?php class View extends Action { function execute() { $this->getRequest()->getPost('x');\n"
       " return $this->resultPageFactory->create(); } }\n")
    assert "only redirects" in post_only_basis(repo, "app/code/D/Inq/Controller/Inquiry/Save.php")
    assert post_only_basis(repo, "app/code/D/Inq/Controller/Inquiry/View.php") is None


def _search_repo(repo: RepoAtCommit, swap_enabled: int = 0) -> None:
    """Header search block top.search (Magento_Search), overridden by theme V/child; module Acme_Suggest adds a JS
    suggestion widget to the block, Off_Swap replaces its template (only when enabled), Magento_CatalogSearch adds a link."""
    from src.qa_gen.agentic import themes as th
    from src.qa_gen.agentic import layout_blocks as lb
    from src.qa_gen.agentic.context_checks import _module_dirs

    root = repo.repo_dir
    reg = "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, '{}', __DIR__);\n"
    for d, name in [("vendor/magento/module-search", "Magento_Search"), ("vendor/magento/module-catalog-search", "Magento_CatalogSearch"),
                    ("app/code/Acme/Suggest", "Acme_Suggest"), ("app/code/Off/Swap", "Off_Swap")]:
        _w(root, f"{d}/registration.php", reg.format(name))
    _w(root, "app/etc/config.php", "<?php\nreturn ['modules' => [\n'Magento_Search' => 1,\n'Magento_CatalogSearch' => 1,\n"
       f"'Acme_Suggest' => 1,\n'Off_Swap' => {swap_enabled},\n'Magento_Contact' => 1,\n]];\n")
    _w(root, "vendor/magento/module-search/view/frontend/layout/default.xml",
       '<page>\n<body>\n<referenceContainer name="header-wrapper">\n'
       '<block class="T" name="top.search" template="Magento_Search::form.mini.phtml"/>\n</referenceContainer>\n</body>\n</page>\n')
    _w(root, "vendor/magento/module-search/view/frontend/templates/form.mini.phtml",
       '<form id="search_mini_form">\n<input id="search" data-mage-init=\'{"quickSearch":{}}\' placeholder="Search entire store here..."/>\n</form>\n')
    _w(root, "app/design/frontend/V/child/theme.xml", "<theme><title>c</title></theme>\n")
    _w(root, "app/design/frontend/V/child/Magento_Search/templates/form.mini.phtml",
       '<form id="search_mini_form">\n<input id="search" placeholder="Search"/>\n<div id="search_autocomplete"></div>\n</form>\n')
    _w(root, "vendor/magento/module-catalog-search/view/frontend/layout/default.xml",
       '<page>\n<body>\n<referenceBlock name="top.search">\n<block class="Link" name="advanced_search_link"/>\n'
       '</referenceBlock>\n</body>\n</page>\n')
    _w(root, "app/code/Acme/Suggest/view/frontend/layout/default.xml",
       '<page>\n<body>\n<referenceBlock name="top.search">\n'
       '<block class="Acme\\Suggest\\Block\\Box" name="acme.box" template="Acme_Suggest::box.phtml">\n'
       '<arguments><argument name="jsLayout" xsi:type="array" xmlns:xsi="x"><item name="components" xsi:type="array">\n'
       '<item name="box" xsi:type="array"><item name="component" xsi:type="string">Acme_Suggest/js/box</item></item>\n'
       '</item></argument></arguments>\n</block>\n</referenceBlock>\n</body>\n</page>\n')
    _w(root, "app/code/Acme/Suggest/view/frontend/templates/box.phtml", '<div data-bind="scope: \'box\'"></div>\n')
    _w(root, "app/code/Acme/Suggest/view/frontend/web/js/box.js", "define([], function () {\n    return { minSearchLength: 2 };\n});\n")
    _w(root, "app/code/Off/Swap/view/frontend/layout/default.xml",
       '<page>\n<body>\n<referenceBlock name="top.search">\n<action ifconfig="off/swap/on" method="setTemplate">\n'
       '<argument name="template" xsi:type="string" xmlns:xsi="x">Off_Swap::form.mini.phtml</argument>\n</action>\n'
       '</referenceBlock>\n</body>\n</page>\n')
    th._themes.cache_clear(); _module_dirs.cache_clear(); lb._index.cache_clear()


def test_layout_hooks_on_the_block_of_a_cited_template_are_found(repo: RepoAtCommit):
    # Seen live (car): S4 described core quickSearch suggestions; MGS_InstantSearch adds its own dropdown to top.search.
    from src.qa_gen.agentic.layout_blocks import block_hooks

    _search_repo(repo)
    hooks = block_hooks(repo, "app/design/frontend/V/child/Magento_Search/templates/form.mini.phtml", ["V/child"])
    by_module = {h["module"]: h for h in hooks}
    assert set(by_module) == {"Acme_Suggest", "Magento_CatalogSearch"}  # Off_Swap is disabled in app/etc/config.php
    assert by_module["Acme_Suggest"]["changes_behaviour"] and "Acme_Suggest/js/box" in by_module["Acme_Suggest"]["what"]
    assert by_module["Acme_Suggest"]["hook"] == "app/code/Acme/Suggest/view/frontend/layout/default.xml:3"
    assert not by_module["Magento_CatalogSearch"]["changes_behaviour"]  # a plain link is information only

    _search_repo(repo, swap_enabled=1)
    swap = [h for h in block_hooks(repo, "vendor/magento/module-search/view/frontend/templates/form.mini.phtml", [])
            if h["module"] == "Off_Swap"][0]
    assert swap["changes_behaviour"] and "Off_Swap::form.mini.phtml" in swap["what"] and swap["ifconfig"] == ["off/swap/on"]


def test_requirement_must_cite_or_name_the_module_that_changes_its_block(repo: RepoAtCommit):
    _search_repo(repo)
    form = f"app/design/frontend/V/child/Magento_Search/templates/form.mini.phtml:3-3@{C}"

    def brief(code, text="Suggestions appear in #search_autocomplete"):
        b = ContextBrief(run_id="r", project="p", mode="task", task="suggestions appear while typing", kb={"theme": "V/child"},
                         stage={}, requirements=[Requirement(id="R1", text=text, task_quote="suggestions appear while typing",
                                                             pages=["/"], code=code, page_should={"contain": ["#search_autocomplete"]})])
        return validate_brief(b, repo, None, require_ledger=False)

    flagged = brief([form])
    assert [h["module"] for h in flagged.validation["other_code_on_cited_block"]] == ["Acme_Suggest"]
    assert not flagged.validation["ok"]
    assert any("Acme_Suggest also changes that block" in i and "default.xml:3" in i for i in issues_for_revision(flagged))

    cites_it = brief([form, f"app/code/Acme/Suggest/view/frontend/web/js/box.js:2-2@{C}"])
    assert cites_it.validation["other_code_on_cited_block"] == [] and cites_it.validation["ok"]
    names_it = brief([form], text="Core suggestions in #search_autocomplete; Acme_Suggest only adds a promo box")
    assert names_it.validation["other_code_on_cited_block"] == []


def test_ifconfig_off_layout_hook_is_not_forced_onto_core_requirements(repo: RepoAtCommit):
    _search_repo(repo, swap_enabled=1)
    form = f"app/design/frontend/V/child/Magento_Search/templates/form.mini.phtml:3-3@{C}"
    b = ContextBrief(run_id="r", project="p", mode="task", task="check search", kb={"theme": "V/child"},
                     stage={}, requirements=[Requirement(id="R1", text="Core search works", task_quote="check search",
                                                         pages=["/"], code=[form], page_should={"contain": ["#search_autocomplete"]})])
    res = validate_brief(b, repo, None, require_ledger=False)
    mods = {h["module"] for h in res.validation["other_code_on_cited_block"]}
    assert "Off_Swap" not in mods and "Acme_Suggest" in mods


def test_prescan_deduplicates_repeating_forms_and_resolves_routes(repo: RepoAtCommit):
    from src.qa_gen.agentic.context_checks import _module_dirs, route_table
    from src.qa_gen.agentic.context_stage import _attach_resolved_routes
    from src.qa_gen.agentic.live_probe import _parse_live_html

    cards = "".join(
        f'<form action="https://shop.test/checkout/cart/add/uenc/abc{i}/product/{100 + i}/" method="post">'
        f'<input type="hidden" name="product" value="{100 + i}"><button type="submit">Add</button></form>'
        for i in range(15)
    )
    html = cards + '<form id="search_mini_form" action="https://shop.test/catalogsearch/result/" method="get"><input id="search" name="q"></form>'
    clues = _parse_live_html(html, "https://shop.test/")
    ids = [f.get("id") for f in clues["forms"]]
    assert "search_mini_form" in ids and len(clues["forms"]) == 2  # 15 repeating cart forms collapsed to 1

    _w(repo.repo_dir, "vendor/magento/module-catalog-search/registration.php",
       "<?php\nComponentRegistrar::register(ComponentRegistrar::MODULE, 'Magento_CatalogSearch', __DIR__);\n")
    _w(repo.repo_dir, "vendor/magento/module-catalog-search/etc/frontend/routes.xml",
       '<config><router id="standard"><route id="catalogsearch" frontName="catalogsearch"><module name="Magento_CatalogSearch"/></route></router></config>\n')
    _w(repo.repo_dir, "vendor/magento/module-catalog-search/Controller/Result/Index.php", "<?php\nclass Index {}\n")
    _module_dirs.cache_clear()
    route_table.cache_clear()
    kb = {"live_clues": clues}
    _attach_resolved_routes(kb, "https://shop.test/", repo)
    assert any(r["controller"] == "vendor/magento/module-catalog-search/Controller/Result/Index.php"
               for r in clues.get("resolved_form_routes") or [])
