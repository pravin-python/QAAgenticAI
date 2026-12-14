"""Stage 6 (spec_gen): deterministic Playwright spec generation. Unit tests need neither network nor browser; the
real-browser tests serve a tiny page from 127.0.0.1 and run the pinned runner (skipped when `runner_ready()` is false)."""
from __future__ import annotations

import base64
import html
import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import pytest

from src.qa_gen.agentic import spec_gen
from src.qa_gen.agentic.models import ASSERTION_KINDS, STEP_ACTIONS, CaseSet, TestCase
from src.qa_gen.agentic.spec_gen import (SpecContext, SpecUnsupported, render_config, render_fixtures, render_spec,
                                         runner_dir, runner_ready, ts_str, validate_locator, write_specs)

SECRET = "s3cr3t-Pa55!"


# ----------------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------------
def mk_case(cid: str = "C1", steps: Optional[List[Dict[str, Any]]] = None, assertions: Optional[List[Dict[str, Any]]] = None,
            **kw: Any) -> TestCase:
    return TestCase.model_validate({"id": cid, "title": kw.pop("title", f"title of {cid}"), "steps": steps or [],
                                    "assertions": assertions or [{"id": "A1", "kind": "visible", "locator": "page.locator('#a')"}],
                                    **kw})


def ctx_for(**kw: Any) -> SpecContext:
    base = dict(base_url="http://127.0.0.1:9999/shop", allowed_hosts=["127.0.0.1"], data={"term": "Audi", "n": "3"},
                secret_names=["pw"])
    base.update(kw)
    return SpecContext(**base)


def A(kind: str, locator: Optional[str] = "page.locator('#a')", **kw: Any) -> Dict[str, Any]:
    return {"id": kw.pop("id", "A1"), "kind": kind, "locator": locator, **kw}


def one(case_dict_assertion: Dict[str, Any], ctx: Optional[SpecContext] = None) -> str:
    return render_spec(mk_case(assertions=[case_dict_assertion]), ctx or ctx_for())


# ----------------------------------------------------------------------------------------------------------------------
# locator validation (untrusted text)
# ----------------------------------------------------------------------------------------------------------------------
GOOD_LOCATORS = [
    "page.locator('#search')",
    "page.locator('div.all-brands.mgs-brand').locator('ul.brand-list')",
    "page.locator('#search_brand_form').getByRole('button', { name: 'Search' })",
    "page.locator('ul.characters-filter').getByRole('link', { name: 'A', exact: true })",
    "page.getByText('Have no brands.')",
    "page.getByRole('button', { name: /search/i })",
    "page.getByRole('heading', { level: 1 })",
    "page.locator('li').nth(0)",
    "page.locator('li').nth(-1)",
    "page.locator('li').first().locator('a').last()",
    "page.locator('li').filter({ hasText: 'x' })",
    "page.locator('li').filter({ has: page.locator('b') })",
    'page.locator("a[href=\\";\\"]")',  # a ';' inside a string literal is data
    "page.locator('a[title=\"x`y\"]')",  # so is a backtick inside a string literal
    "page.getByText(/a;b\\/\\/c/)",  # and a ';' or '//' inside a regex literal
    "page.frameLocator('iframe').locator('#x')",
    "page.getByLabel('Name').and(page.locator('input'))",
]
BAD_LOCATORS = [
    ("page.locator('a'); page.goto('x')", ";"),
    ("page.locator('a');", ";"),
    ("page.locator('a')\npage.locator('b')", "line"),
    ("page.locator('a') // comment", "comment"),
    ("page.locator('a') /* c */", "comment"),
    ("page.locator(`a`)", "backtick"),
    ("page.locator(`${process.env.X}`)", "backtick"),
    ("await page.locator('a')", "await"),
    ("page.locator('a').click()", "click"),
    ("page.locator(require('fs'))", "require"),
    ("page.locator(process.env.X)", "process"),
    ("page.locator(eval('1'))", "eval"),
    ("page.locator(Function('x')())", "Function"),
    ("page.locator(fetch('x'))", "fetch"),
    ("page.locator('a').constructor.constructor('x')()", "constructor"),
    ("page.locator(import('x'))", "import"),
    ("page.locator('a').evaluate(() => 1)", "not allowed"),
    ("page.locator('a') + 1", "'+'"),
    ("page.locator('a'", "unbalanced"),
    ("page.locator('a'))", "unbalanced"),
    ("page.locator('a", "unterminated"),
    ("document.querySelector('a')", "page."),
    ("pageX.locator('a')", "page."),
    ("page.url()", "url"),
    ("page.locator('a').first", "must be called"),
    ("page.locator({ evil: 1 })", "evil"),
    ("page.locator('{{data.x}}')", "placeholder"),
    ("", "no locator"),
    (None, "no locator"),
    ("x" * 2000, "longer"),
]


@pytest.mark.parametrize("code", GOOD_LOCATORS)
def test_good_locators_are_pasted_unchanged(code: str) -> None:
    assert validate_locator(code) == code
    text = render_spec(mk_case(steps=[{"action": "click", "locator": code}], assertions=[A("visible", code)]), ctx_for())
    assert code in text


@pytest.mark.parametrize("code,why", BAD_LOCATORS)
def test_bad_locators_are_rejected(code: Any, why: str) -> None:
    with pytest.raises(SpecUnsupported) as e:
        validate_locator(code)
    assert why.lower() in str(e.value).lower()
    with pytest.raises(SpecUnsupported):
        render_spec(mk_case(steps=[{"action": "click", "locator": code}]), ctx_for())
    with pytest.raises(SpecUnsupported):
        render_spec(mk_case(assertions=[A("visible", code)]), ctx_for())


def test_locator_in_target_field_is_used_when_it_is_code_only() -> None:
    text = render_spec(mk_case(steps=[{"action": "click", "target": "page.locator('#go')"}]), ctx_for())
    assert "page.locator('#go')" in text
    with pytest.raises(SpecUnsupported, match="T3"):
        render_spec(mk_case(steps=[{"action": "click", "target": "T3"}]), ctx_for())
    with pytest.raises(SpecUnsupported, match="T3"):  # a press on an unresolved target is not a press on the page
        render_spec(mk_case(steps=[{"action": "press", "target": "T3", "data": "Enter"}]), ctx_for())


# ----------------------------------------------------------------------------------------------------------------------
# value escaping / injection
# ----------------------------------------------------------------------------------------------------------------------
EVIL = ['x"); process.exit(1); //', "x'; throw new Error('pwn'); //", "`${process.env.HOME}`", "</script><script>alert(1)</script>",
        "back\\slash \\", "line\nbreak\r\t", "uni     é中\U0001f600", "${1+1}", "\ud800 lone"]


@pytest.mark.parametrize("evil", EVIL)
def test_values_are_escaped_not_pasted(evil: str) -> None:
    case = mk_case(title=evil, steps=[{"action": "fill", "locator": "page.locator('#q')", "data": evil},
                                      {"action": "goto", "url": "/x?q=" + evil}],
                   assertions=[A("text_contains", expected=evil, says=evil, ref=evil, source="kb"),
                               A("value", id="A2", expected=evil), A("url_contains", None, id="A3", expected=evil),
                               A("attribute", id="A4", attribute="data-x", expected=evil)],
                   requirement_ids=[evil], preconditions=[evil], trace={"kb_citations": [evil]})
    text = render_spec(case, ctx_for())
    code = "\n".join(l for l in text.splitlines() if not l.strip().startswith("//"))  # comments are one line each: harmless
    assert ts_str(evil) in code  # the fill value and the expected values: the JSON-escaped literal
    if any(c in evil for c in '"\\\n\r'):  # what could end a double-quoted string
        assert evil not in code  # never pasted raw
    assert "\n" not in ts_str(evil) and "\u2028" not in ts_str(evil)
    text.encode("utf-8")  # always writable


def test_comment_lines_never_break_out_of_the_comment() -> None:
    text = render_spec(mk_case(title="a\nawait page.goto('http://evil')\n", preconditions=["x\rawait y"],
                               assertions=[A("visible", says="ok\n  await tg.finish(); //", ref="r bad()")]), ctx_for())
    for line in text.splitlines():
        assert not line.strip().startswith(("await page.goto('http://evil", "await y", "bad()"))


def test_ts_str_roundtrips_through_json() -> None:
    for s in EVIL + ["", "plain", "it's", 'say "hi"']:
        out = ts_str(s)
        if "\ud800" in s:
            continue
        assert json.loads(out.replace(" ", "\\u2028")) == s


# ----------------------------------------------------------------------------------------------------------------------
# steps: every action
# ----------------------------------------------------------------------------------------------------------------------
LOC = "page.locator('#q')"


def render_step(action: str, **kw: Any) -> str:
    return render_spec(mk_case(steps=[{"action": action, **kw}]), ctx_for())


def test_every_action_is_rendered() -> None:
    assert set(STEP_ACTIONS) == {"goto", "click", "fill", "select", "check", "uncheck", "press", "hover", "wait_for", "go_back",
                                 "reload"}
    t = render_step("goto", url="/brands?x=1")
    assert 'tg.goto("http://127.0.0.1:9999/brands?x=1")' in t
    assert "tg.click(el)" in render_step("click", locator=LOC)
    assert 'el.fill("Audi")' in render_step("fill", locator=LOC, data="Audi")
    assert 'el.selectOption("b")' in render_step("select", locator=LOC, data="b")
    assert "el.check()" in render_step("check", locator=LOC)
    assert "el.uncheck()" in render_step("uncheck", locator=LOC)
    assert 'el.press("Enter")' in render_step("press", locator=LOC, data="Enter")
    assert 'page.keyboard.press("Escape")' in render_step("press", data="Escape")
    assert "el.hover()" in render_step("hover", locator=LOC)
    assert "tg.goBack()" in render_step("go_back")
    assert "tg.reload()" in render_step("reload")
    w = render_step("wait_for", locator=LOC)
    assert 'el.waitFor({ state: "visible" })' in w
    assert 'el.waitFor({ state: "hidden" })' in render_step("wait_for", locator=LOC, data="hidden")
    wu = render_step("wait_for", url="/catalogsearch/result/")
    assert 'page.waitForURL((u) => tg.urlHas(u, "/catalogsearch/result/"))' in wu
    with pytest.raises(SpecUnsupported, match="state"):
        render_step("wait_for", locator=LOC, data="1000")  # a duration is a fixed wait: refused


def test_goto_resolves_like_a_browser_and_keeps_placeholders() -> None:
    c = ctx_for(base_url="https://shop.example/brands")
    assert 'tg.goto("https://shop.example/brand/index/index/")' in render_spec(
        mk_case(steps=[{"action": "goto", "url": "/brand/index/index/"}]), c)
    assert 'tg.goto("https://shop.example/brands?char=0-9")' in render_spec(
        mk_case(steps=[{"action": "goto", "url": "?char=0-9"}]), c)
    assert 'tg.goto("https://other.example/x")' in render_spec(mk_case(steps=[{"action": "goto", "url": "https://other.example/x"}]), c)
    t = render_spec(mk_case(steps=[{"action": "goto", "url": "/s?q={{data.term}}&u={{unique}}"}]), ctx_for(data={"term": "a b&c"}))
    assert '"http://127.0.0.1:9999/s?q=a%20b%26c&u=" + (process.env.TESTGEN_UNIQUE ?? "")' in t
    with pytest.raises(SpecUnsupported, match="secret"):
        render_spec(mk_case(steps=[{"action": "goto", "url": "/s?k={{secret.pw}}"}]), ctx_for())
    with pytest.raises(SpecUnsupported, match="base URL"):
        render_spec(mk_case(steps=[{"action": "goto", "url": "/x"}]), ctx_for(base_url=""))


def test_unknown_action_and_missing_parts_are_unsupported() -> None:
    for step, why in [({"action": "drag", "locator": LOC}, "unknown step action"), ({"action": "click"}, "no locator"),
                      ({"action": "fill", "locator": LOC}, "no data"), ({"action": "goto"}, "no url"),
                      ({"action": "press"}, "no key"), ({"action": "wait_for"}, "no locator")]:
        with pytest.raises(SpecUnsupported, match=why):
            render_spec(mk_case(steps=[step]), ctx_for())
    with pytest.raises(SpecUnsupported, match="step 2"):
        render_spec(mk_case(steps=[{"action": "reload"}, {"action": "drag"}]), ctx_for())


# ----------------------------------------------------------------------------------------------------------------------
# placeholders and secrets
# ----------------------------------------------------------------------------------------------------------------------
def test_placeholders_in_values() -> None:
    t = render_spec(mk_case(steps=[
        {"action": "fill", "locator": LOC, "data": "{{data.term}}"},
        {"action": "fill", "locator": LOC, "data": "Hello {{data.term}} #{{unique}} / {{run_id}}!"},
        {"action": "fill", "locator": LOC, "data": "{{secret.pw}}"},
        {"action": "fill", "locator": LOC, "data": "pre-{{secret.pw}}-post"}]), ctx_for())
    assert 'el.fill("Audi")' in t
    assert 'el.fill("Hello Audi #" + (process.env.TESTGEN_UNIQUE ?? "") + " / " + (process.env.TESTGEN_RUN_ID ?? "") + "!")' in t
    assert "el.fill(process.env.TESTGEN_SECRET_PW!)" in t
    assert 'el.fill("pre-" + process.env.TESTGEN_SECRET_PW! + "-post")' in t
    assert "`" not in t.split("import {")[1]  # no template literals in the generated body


def test_secret_value_never_rendered_and_not_allowed_in_assertions() -> None:
    ctx = ctx_for(data={"term": SECRET}, secret_names=["pw", "api-key"])  # a data value that looks like a secret is still data
    t = render_spec(mk_case(steps=[{"action": "fill", "locator": LOC, "data": "{{secret.api-key}}"}]), ctx)
    assert "process.env.TESTGEN_SECRET_API_KEY!" in t
    assert SECRET not in t
    for kind in ("text_contains", "text_equals", "value", "attribute", "accessible_name", "url_contains", "role"):
        with pytest.raises(SpecUnsupported, match="secret"):
            one(A("url_contains" if kind == "url_contains" else kind, None if kind == "url_contains" else "page.locator('#a')",
                  attribute="x", expected="{{secret.pw}}"))
    for action in ("select", "press"):
        with pytest.raises(SpecUnsupported, match="secret"):
            render_step(action, locator=LOC, data="{{secret.pw}}")
    # the title / says text may only ever hold the placeholder, which stays a placeholder
    t = render_spec(mk_case(title="types {{secret.pw}}", assertions=[A("visible", says="{{secret.pw}} shown")]), ctx_for())
    assert "{{secret.pw}}" in t and "process.env" not in t


def test_unresolvable_names_are_unsupported() -> None:
    with pytest.raises(SpecUnsupported, match="needs test data missing"):
        render_step("fill", locator=LOC, data="{{data.missing}}")
    with pytest.raises(SpecUnsupported, match="needs test data other"):
        render_step("fill", locator=LOC, data="{{secret.other}}")
    with pytest.raises(SpecUnsupported, match="malformed"):
        render_step("fill", locator=LOC, data="{{ data.x")


# ----------------------------------------------------------------------------------------------------------------------
# assertions: every kind
# ----------------------------------------------------------------------------------------------------------------------
def test_every_kind_is_rendered_web_first() -> None:
    assert set(ASSERTION_KINDS) == {"visible", "hidden", "text_contains", "text_equals", "url_contains", "count", "enabled",
                                    "disabled", "attribute", "value", "response_status", "each_text_matches", "accessible_name",
                                    "focused", "role"}
    assert "expect(el.first()).toBeVisible()" in one(A("visible"))
    assert "expect(el.filter({ visible: true })).toHaveCount(0)" in one(A("visible", negate=True))
    assert "expect(el.filter({ visible: true })).toHaveCount(0)" in one(A("hidden"))
    assert "expect(el.first()).toBeVisible()" in one(A("hidden", negate=True))
    assert 'expect(el).toContainText("Hi")' in one(A("text_contains", expected="Hi"))
    assert 'tg.whenPresent(el, () => expect(el).not.toContainText("Hi"))' in one(A("text_contains", expected="Hi", negate=True))
    assert 'expect(el).toHaveText("Hi")' in one(A("text_equals", expected="Hi"))
    assert 'expect(el).not.toHaveText("Hi")' in one(A("text_equals", expected="Hi", negate=True))
    assert 'expect(page).toHaveURL((u) => tg.urlHas(u, "q="))' in one(A("url_contains", None, expected="q="))
    assert 'expect(page).not.toHaveURL((u) => tg.urlHas(u, "q="))' in one(A("url_contains", None, expected="q=", negate=True))
    assert "expect(el).toBeEnabled()" in one(A("enabled"))
    assert "expect(el).not.toBeEnabled()" in one(A("enabled", negate=True))
    assert "expect(el).toBeDisabled()" in one(A("disabled"))
    assert 'expect(el).toHaveAttribute("maxlength", "128")' in one(A("attribute", attribute="maxlength", expected=128))
    assert 'expect(el).not.toHaveAttribute("maxlength", "128")' in one(A("attribute", attribute="maxlength", expected="128", negate=True))
    assert 'expect(el).toHaveAttribute("disabled")' in one(A("attribute", attribute="disabled"))
    assert 'expect(el).toHaveValue("x")' in one(A("value", expected="x"))
    assert 'expect(el).toHaveRole("button")' in one(A("role", expected="button"))
    assert "expect(el).toBeFocused()" in one(A("focused"))
    assert "expect(el).not.toBeFocused()" in one(A("focused", negate=True))
    assert 'expect(el).toHaveAccessibleName("Search")' in one(A("accessible_name", expected="Search"))
    assert "expect(el).toHaveAccessibleName(/\\S/)" in one(A("accessible_name"))  # no expected: has a non-empty name
    assert "expect(el).not.toHaveAccessibleName(/\\S/)" in one(A("accessible_name", negate=True))
    # a failed name / role / focus check records what the browser met, so a report never says "actual (nothing)"
    assert "el.first().ariaSnapshot(" in one(A("accessible_name", expected="Search"))
    assert "el.first().ariaSnapshot(" in one(A("role", expected="button"))
    assert "document.activeElement" in one(A("focused"))
    t = one(A("response_status", None, expected=200))
    assert "expect.poll(() => tg.status(), { timeout: tg.expectTimeout }).toBe(200)" in t
    assert ".not.toBe(404)" in one(A("response_status", None, expected="404", negate=True))
    for mode in ("contains", "starts_with", "ends_with", "equals"):
        t = one(A("each_text_matches", expected="A", match=mode))
        assert f'tg.eachProblem(await el.allTextContents(), "{mode}", "A", false)' in t
    assert 'tg.eachProblem(await el.allTextContents(), "contains", "A", true)' in one(A("each_text_matches", expected="A", negate=True))
    assert 'tg.eachProblem(await el.allTextContents(), "contains", "A", false)' in one(A("each_text_matches", expected="A"))  # default mode


@pytest.mark.parametrize("op,matcher", [("gte", "toBeGreaterThanOrEqual(2)"), ("lte", "toBeLessThanOrEqual(2)"),
                                        ("gt", "toBeGreaterThan(2)"), ("lt", "toBeLessThan(2)")])
def test_count_ops(op: str, matcher: str) -> None:
    assert f"expect.poll(() => el.count(), {{ timeout: tg.expectTimeout }}).{matcher}" in one(A("count", expected=2, count_op=op))
    inverse = {"gte": "toBeLessThan(2)", "lte": "toBeGreaterThan(2)", "gt": "toBeLessThanOrEqual(2)", "lt": "toBeGreaterThanOrEqual(2)"}
    assert inverse[op] in one(A("count", expected=2, count_op=op, negate=True))


def test_count_eq_and_errors() -> None:
    assert "expect(el).toHaveCount(3)" in one(A("count", expected=3))
    assert "expect(el).toHaveCount(3)" in one(A("count", expected="{{data.n}}", count_op="eq"))
    assert "expect(el).not.toHaveCount(0)" in one(A("count", expected=0, negate=True))
    for bad in (A("count", expected="many"), A("count", expected=2, count_op="approx"), A("count", expected=None)):
        with pytest.raises(SpecUnsupported):
            one(bad)


def test_unknown_kind_and_incomplete_assertions_are_unsupported() -> None:
    for a, why in [(A("telepathy"), "unknown assertion kind"), (A("visible", None), "no locator"),
                   (A("text_contains"), "needs an expected"), (A("each_text_matches", expected="x", match="regex"), "match"),
                   (A("attribute", attribute="a b", expected="x"), "attribute name"),
                   (A("attribute", attribute=None, expected="x"), "attribute name"),
                   (A("response_status", None, expected="OK"), "whole number"), (A("role"), "needs an expected")]:
        with pytest.raises(SpecUnsupported, match=why):
            one(a)
    with pytest.raises(SpecUnsupported, match="no assertions"):
        render_spec(mk_case(assertions=[]).model_copy(update={"assertions": []}), ctx_for())


def test_derived_values_computed_at_run_time_only_when_resolvable() -> None:
    d = {"formula": "subtotal * (1 - discount / 100)", "inputs": [{"name": "subtotal", "value": 100}, {"name": "discount", "data": "n"}]}
    t = one(A("text_contains", expected=None, derived=d))
    assert "tg.hasNumber(await el.textContent(), (100 * (1 - (3 / 100))), false)" in t
    assert "(100 * (1 - (3 / 100)))" in one(A("count", expected=None, derived=d, count_op="gte"))
    assert "tg.fmt((100" in one(A("url_contains", None, expected=None, derived=d))
    assert "tg.hasNumber((await el.getAttribute(\"x\")) ?? ''" in one(A("attribute", attribute="x", expected=None, derived=d))
    fn = {"formula": "round(max(a, 2) ** 2 // 3 + abs(-b), 1)", "inputs": [{"name": "a", "value": "1,5"}, {"name": "b", "value": "4"}]}
    t = one(A("text_equals", expected=None, derived=fn))
    assert "tg.round(" in t and "Math.max(" in t and "Math.floor(" in t and "Math.abs(" in t
    for bad, why in [({"formula": "x + 1", "inputs": [{"name": "x", "data": "nope"}]}, "needs test data nope"),
                     ({"formula": "x + 1", "inputs": [{"name": "x", "value": "abc"}]}, "not a number"),
                     ({"formula": "x + y", "inputs": [{"name": "x", "value": 1}]}, "not a resolvable input"),
                     ({"formula": "x +", "inputs": [{"name": "x", "value": 1}]}, "does not parse"),
                     ({"formula": "__import__('os')", "inputs": []}, "cannot compute"),
                     ({"formula": "x", "inputs": [{"name": "x"}]}, "no value")]:
        with pytest.raises(SpecUnsupported, match=why):
            one(A("text_contains", expected=None, derived=bad))
    with pytest.raises(SpecUnsupported, match="accessible_name"):
        one(A("accessible_name", expected=None, derived=d))


def test_header_and_annotation_traceability() -> None:
    case = mk_case("R2-C3", title='The "title"', requirement_ids=["R1", "R2"], preconditions=["Store has brands"],
                   trace={"kb_citations": ["app/a.phtml:1-2@abc", "app/a.phtml:1-2@abc"]},
                   steps=[{"action": "goto", "url": "/", "note": "open the page"}],
                   assertions=[A("visible", says="the box is shown", ref="app/a.phtml:1-2@abc", source="kb")])
    t = render_spec(case, ctx_for())
    assert t.startswith("// Generated by testgen")
    assert "// Case R2-C3: The \"title\"" in t and "// Requirements: R1, R2" in t
    assert t.count("//   - app/a.phtml:1-2@abc") == 1 and "//   - Store has brands" in t
    assert "// A1 [kb]: the box is shown (app/a.phtml:1-2@abc)" in t
    assert 'test("R2-C3: The \\"title\\"", { annotation: { type: \'case\', description: "R2-C3" } }, async ({ page, tg }) => {' in t
    assert t.rstrip().endswith("await tg.finish();\n});")
    # steps first, then every assertion, then finish
    assert t.index("tg.step(1") < t.index("tg.check(") < t.index("tg.finish()")


def test_no_fixed_waits_anywhere() -> None:
    kinds = [A(k, expected="x", attribute="a", count_op="gte", id=f"A{i}") for i, k in enumerate(ASSERTION_KINDS)]
    kinds = [dict(a, expected=3) if a["kind"] in ("count", "response_status") else a for a in kinds]
    steps = [{"action": a, "locator": LOC, "data": "d" if a in ("fill", "select", "press") else None, "url": "/"} for a in STEP_ACTIONS]
    text = render_spec(mk_case(steps=steps, assertions=kinds), ctx_for()) + render_fixtures(ctx_for())
    for bad in ("waitForTimeout", "setTimeout", "sleep(", "wait_for_timeout", "page.pause"):
        assert bad not in text


# ----------------------------------------------------------------------------------------------------------------------
# fixtures and config
# ----------------------------------------------------------------------------------------------------------------------
def test_fixtures_content() -> None:
    f = render_fixtures(ctx_for(allowed_hosts=["Shop.Example", "https://api.example:8443/x", "*.cdn.example"],
                                deny_click_text=["Pay", "place order", "pay"], expect_timeout_ms=7000))
    assert 'const ALLOWED_HOSTS: string[] = ["*.cdn.example", "127.0.0.1", "api.example", "shop.example"];' in f
    assert 'const DENY_CLICK_TEXT: string[] = ["pay", "place order"];' in f
    assert "const EXPECT_TIMEOUT_MS = 7000;" in f
    for needle in ("context.route('**/*'", "abort('blockedbyclient')", "routeWebSocket", "[testgen:step i=${i} action=${action} found=${found}]",
                   "[testgen:assert id=${a.id} kind=${a.kind} found=${a.found}]", "[testgen:blocked destructive]",
                   "'steps.json'", "'asserts.json'", "'console.json'", "'network.json'", "'page.json'", "first_goto_status",
                   "async finish()", "export const test", "export { expect }", "TESTGEN_SECRET_"):
        assert needle in f, needle
    assert "__" not in re.sub(r"__proto__", "", f).replace("__ALLOWED", "!")  # every placeholder was replaced
    assert render_fixtures(ctx_for()) == render_fixtures(ctx_for())
    # generic: no project names, no fixed wait
    for forbidden in ("mycarspares", "magento", "Magento"):
        assert forbidden not in f
    assert 'const DENY_CLICK_TEXT: string[] = [];' in render_fixtures(ctx_for())


def test_config_content() -> None:
    c = render_config(ctx_for(base_url="https://x.example/p", retries=2, workers=3, action_timeout_ms=1234, expect_timeout_ms=2345,
                              test_timeout_ms=34567, capture_trace=True, headed=True))
    for needle in ["testDir: './specs'", "outputDir: 'artifacts/_pw'", "timeout: 34567", "expect: { timeout: 2345 }", "retries: 2",
                   "workers: 3", "fullyParallel: false", "forbidOnly: true",
                   "reporter: [['json', { outputFile: \"report/results.json\" }], ['list']]", 'baseURL: "https://x.example/p"',
                   "screenshot: 'only-on-failure'", "trace: 'retain-on-failure'", "video: 'off'", "actionTimeout: 1234",
                   "headless: false", "name: 'chromium'"]:
        assert needle in c, needle
    assert "setup" not in c and "storageState" not in c
    d = render_config(ctx_for())
    assert "trace: 'off'" in d and "headless: true" in d
    s = render_config(ctx_for(storage_state=".auth/state.json", auth_setup_file="specs/auth.setup.ts"), json_report="r/x.json")
    assert 'storageState: ".auth/state.json"' in s and "dependencies: ['setup']" in s
    assert "{ name: 'setup', testDir: '.', testMatch: /specs\\/auth\\.setup\\.ts$/ }" in s
    assert 'outputFile: "r/x.json"' in s


# ----------------------------------------------------------------------------------------------------------------------
# write_specs
# ----------------------------------------------------------------------------------------------------------------------
def case_set(*cases: TestCase) -> CaseSet:
    return CaseSet.model_validate({"run_id": "r", "project": "p", "kb": {}, "stage": {}, "base_url": "http://127.0.0.1:9999/shop",
                                   "cases": [c.model_dump() for c in cases]})


def test_write_specs_layout_unsupported_and_determinism(tmp_path: Path) -> None:
    cs = case_set(mk_case("C2"), mk_case("R2-C3/x y"), mk_case("C1"), mk_case("BAD", steps=[{"action": "click", "locator": "page.locator('a');x"}]),
                  mk_case("NOAUTO", automatable=False), mk_case("ASK", needs_clarification="which?"),
                  mk_case("_odd"), mk_case("c1"))
    run = tmp_path / "run"
    plan = write_specs(run, cs, ctx_for())
    assert sorted(plan.specs) == ["C1", "C2", "R2-C3/x y", "_odd", "c1"]
    assert plan.specs["R2-C3/x y"] == "specs/R2-C3_x_y.spec.ts"
    assert plan.specs["_odd"] == "specs/case_odd.spec.ts"
    assert plan.specs["c1"] != plan.specs["C1"] and plan.specs["c1"].lower() != plan.specs["C1"].lower()  # case-insensitive disk
    assert list(plan.unsupported) == ["BAD"] and "';'" in plan.unsupported["BAD"]
    assert not (run / "specs" / "BAD.spec.ts").exists()
    assert plan.files == sorted(plan.files) and "playwright.config.ts" in plan.files and "specs/_fixtures.ts" in plan.files
    assert all((run / f).is_file() for f in plan.files)
    snap = {f: (run / f).read_bytes() for f in plan.files}
    mt = {f: (run / f).stat().st_mtime_ns for f in plan.files}
    plan2 = write_specs(run, cs, ctx_for())
    assert plan2 == plan
    assert {f: (run / f).read_bytes() for f in plan.files} == snap  # byte-identical
    assert {f: (run / f).stat().st_mtime_ns for f in plan.files} == mt  # and untouched
    fresh = write_specs(tmp_path / "other", cs, ctx_for())
    assert {f: (tmp_path / "other" / f).read_bytes() for f in fresh.files} == snap


def test_write_specs_only_and_stale_cleanup(tmp_path: Path) -> None:
    cs = case_set(mk_case("C1"), mk_case("C2"), mk_case("C3", automatable=False))
    run = tmp_path / "run"
    write_specs(run, cs, ctx_for())
    (run / "specs" / "auth.setup.ts").write_text("// keep")
    plan = write_specs(run, cs, ctx_for(), only=["C2", "C3", "nope"])
    assert sorted(plan.specs) == ["C2", "C3"]  # an explicit `only` renders exactly those
    assert not (run / "specs" / "C1.spec.ts").exists()  # stale spec of an earlier run is removed
    assert (run / "specs" / "auth.setup.ts").read_text() == "// keep"
    assert write_specs(run, cs, ctx_for(), only=[]).specs == {}
    assert sorted(p.name for p in (run / "specs").glob("*.spec.ts")) == []


def test_node_modules_symlink(tmp_path: Path) -> None:
    if not (runner_dir() / "node_modules").is_dir():
        pytest.skip("runner not installed")
    cs = case_set(mk_case("C1"))
    run = tmp_path / "run"
    write_specs(run, cs, ctx_for())
    link = run / "node_modules"
    assert link.is_symlink() and Path(os.readlink(link)) == runner_dir() / "node_modules"
    link.unlink()
    link.symlink_to(tmp_path / "elsewhere")  # a stale link is replaced
    write_specs(run, cs, ctx_for())
    assert Path(os.readlink(link)) == runner_dir() / "node_modules"
    link.unlink()
    link.mkdir()
    (link / "mine.txt").write_text("x")  # a real directory is never overwritten
    write_specs(run, cs, ctx_for())
    assert not link.is_symlink() and (link / "mine.txt").read_text() == "x"


def test_write_specs_accepts_dicts_and_lists(tmp_path: Path) -> None:
    c = mk_case("C1").model_dump()
    plan = write_specs(tmp_path / "a", {"cases": [c]}, ctx_for())
    assert list(plan.specs) == ["C1"]
    plan = write_specs(tmp_path / "b", [c], ctx_for())
    assert list(plan.specs) == ["C1"]


# ----------------------------------------------------------------------------------------------------------------------
# runner_ready
# ----------------------------------------------------------------------------------------------------------------------
def test_runner_ready_reasons(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ok, reason = runner_ready()
    assert isinstance(ok, bool) and isinstance(reason, str)
    monkeypatch.setattr(spec_gen.shutil, "which", lambda name: None if name == "npx" else "/bin/" + name)
    assert runner_ready() == (False, "`npx` is not on PATH (install Node.js)")
    monkeypatch.setattr(spec_gen.shutil, "which", lambda name: None if name == "node" else "/bin/" + name)
    assert "node" in runner_ready()[1]
    monkeypatch.undo()
    if (runner_dir() / "node_modules" / "@playwright" / "test").is_dir():
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty"))
        ok, reason = runner_ready()
        assert not ok and "chromium" in reason and "empty" in reason
    monkeypatch.setattr(spec_gen, "runner_dir", lambda: tmp_path / "no-runner")
    ok, reason = runner_ready()
    assert not ok and "@playwright/test" in reason
    monkeypatch.setattr(spec_gen, "runner_dir", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    ok, reason = runner_ready()  # never raises
    assert not ok and "boom" in reason


# ======================================================================================================================
# real browser: a static page served from 127.0.0.1
# ======================================================================================================================
PAGE_MAIN = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Fixture home</title></head><body>
<h1 id="title">Fixture</h1>
<form id="f" action="/result" method="get">
  <input id="q" name="q" placeholder="Search here" maxlength="128">
  <button type="submit" id="go">Search</button>
</form>
<input id="pw" type="password" aria-label="Password">
<select id="sel" aria-label="Choice"><option value="a">Alpha</option><option value="b">Beta</option></select>
<label><input type="checkbox" id="chk"> Agree</label>
<ul id="brands"><li>Audi A3</li><li>Audi A4</li><li>Audi Q5</li></ul>
<div id="gone" style="display:none">not shown</div>
<button id="dis" disabled>Disabled</button>
<a id="lnk" href="/page2">Go page two</a>
<a id="away" href="http://127.0.0.2:__PORT__/offhost">Off host</a>
<button id="pay">Pay now</button>
<div id="hov" onmouseover="document.getElementById('tip').style.display='block'">hover me</div>
<div id="tip" style="display:none">tip shown</div>
<input id="foc" aria-label="Focus me" autofocus>
<div id="total">Total: $90.00 incl. tax</div>
<div id="late-host"></div>
<img alt="blocked image" src="http://127.0.0.2:__PORT__/img.png">
<script>setTimeout(function(){var d=document.createElement('div');d.id='late';d.textContent='arrived';document.getElementById('late-host').appendChild(d);}, 300);
console.error('fixture console error');</script>
</body></html>"""
PAGE_2 = '<!doctype html><title>Page two</title><h1>Page 2</h1><a href="/">back home</a>'


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a: Any) -> None:  # silence
        pass

    def do_GET(self) -> None:  # noqa: N802
        u = urlsplit(self.path)
        status, body = 200, ""
        if u.path == "/":
            body = PAGE_MAIN.replace("__PORT__", str(self.server.server_address[1]))
        elif u.path == "/page2":
            body = PAGE_2
        elif u.path == "/result":
            q = html.escape(parse_qs(u.query).get("q", [""])[0])
            body = f"<!doctype html><title>Results</title><h1>Results for: {q}</h1><ul><li>Audi A3</li><li>Audi Q5</li></ul>"
        else:
            status, body = 404, "<!doctype html><title>Nope</title><h1>Not found</h1>"
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", srv.server_address[1]
    srv.shutdown()


def L(sel: str) -> str:
    return f"page.locator('{sel}')"


def S(action: str, locator: Optional[str] = None, **kw: Any) -> Dict[str, Any]:
    return {"action": action, "locator": locator, **kw}


def browser_cases(port: int) -> List[TestCase]:
    goto = S("goto", url="/")
    cases = [
        # every kind, passing
        mk_case("KINDS_OK", steps=[goto, S("wait_for", L("#late")), S("fill", L("#q"), data="Audi")],
                assertions=[
                    A("visible", L("#title"), id="V1"), A("visible", L("#nope"), id="V2", negate=True),
                    A("hidden", L("#gone"), id="H1"), A("hidden", L("#nope"), id="H2"), A("hidden", L("#title"), id="H3", negate=True),
                    A("text_contains", L("#title"), id="T1", expected="Fix"), A("text_contains", L("#title"), id="T2", expected="zzz", negate=True),
                    A("text_equals", L("#title"), id="T3", expected="Fixture"), A("text_equals", L("#title"), id="T4", expected="Fix", negate=True),
                    A("text_contains", L("#late"), id="T5", expected="arrived"),
                    A("url_contains", None, id="U1", expected="127.0.0.1"), A("url_contains", None, id="U2", expected="/result", negate=True),
                    A("count", L("#brands li"), id="N1", expected=3), A("count", L("#brands li"), id="N2", expected=3, count_op="gte"),
                    A("count", L("#brands li"), id="N3", expected=3, count_op="lte"), A("count", L("#brands li"), id="N4", expected=2, count_op="gt"),
                    A("count", L("#brands li"), id="N5", expected=4, count_op="lt"), A("count", L("#nope"), id="N6", expected=0),
                    A("count", L("#brands li"), id="N7", expected=0, negate=True), A("count", L("#brands li"), id="N8", expected=3, count_op="lt", negate=True),
                    A("enabled", L("#go"), id="E1"), A("disabled", L("#dis"), id="E2"), A("enabled", L("#dis"), id="E3", negate=True),
                    A("attribute", L("#q"), id="R1", attribute="maxlength", expected="128"),
                    A("attribute", L("#q"), id="R2", attribute="maxlength", expected="99", negate=True),
                    A("attribute", L("#lnk"), id="R3", attribute="href"),
                    A("value", L("#q"), id="L1", expected="Audi"), A("value", L("#q"), id="L2", expected="BMW", negate=True),
                    A("response_status", None, id="S1", expected=200),
                    A("each_text_matches", L("#brands li"), id="X1", expected="Audi", match="contains"),
                    A("each_text_matches", L("#brands li"), id="X2", expected="Audi", match="starts_with"),
                    A("each_text_matches", L("#brands li"), id="X3", expected="7", match="ends_with", negate=True),
                    A("each_text_matches", L("#brands li"), id="X4", expected="Audi", match="equals", negate=True),
                    A("accessible_name", L("#q"), id="M1", expected="Search here"), A("accessible_name", L("#go"), id="M2"),
                    A("accessible_name", L("#sel"), id="M3", expected="Choice"),
                    A("role", L("#go"), id="O1", expected="button"), A("role", L("#lnk"), id="O2", expected="link"),
                    A("text_contains", L("#total"), id="D1", expected=None,
                      derived={"formula": "subtotal * (1 - discount / 100)", "inputs": [{"name": "subtotal", "value": 100}, {"name": "discount", "data": "disc"}]}),
                    A("count", L("#brands li"), id="D2", expected=None, count_op="eq",
                      derived={"formula": "round(a / 2)", "inputs": [{"name": "a", "value": 6}]}),
                ]),
        # flow: every action
        mk_case("FLOW_OK", steps=[goto, S("fill", L("#q"), data="{{data.term}} {{data.odd}}"), S("select", L("#sel"), data="b"),
                                  S("check", L("#chk")), S("uncheck", L("#chk")), S("check", L("#chk")), S("hover", L("#hov")),
                                  S("fill", L("#pw"), data="{{secret.pw}}"), S("press", L("#q"), data="Enter"),
                                  S("wait_for", url="/result"), S("go_back"), S("click", L("#lnk")),
                                  S("wait_for", L("h1")), S("reload"), S("press", data="Tab")],
                assertions=[A("url_contains", None, id="A1", expected="/page2"), A("text_equals", L("h1"), id="A2", expected="Page 2"),
                            A("response_status", None, id="A3", expected=200)]),
        mk_case("FLOW_RESULT", steps=[goto, S("fill", L("#q"), data="Audi {{unique}}"), S("press", L("#q"), data="Enter"), S("wait_for", url="/result")],
                assertions=[A("url_contains", None, id="A1", expected="q=Audi u123"),  # '+' decoded
                            A("text_contains", L("h1"), id="A2", expected="Audi u123"),
                            A("each_text_matches", L("ul li"), id="A3", expected="Audi"), A("count", L("ul li"), id="A4", expected=2)]),
        mk_case("FOCUS_OK", steps=[goto], assertions=[A("focused", L("#foc"), id="F1"), A("focused", L("#q"), id="F2", negate=True)]),
        mk_case("NEG_ABSENT", steps=[goto], assertions=[A("text_contains", L("#nope"), id="A1", expected="x", negate=True),
                                                        A("text_equals", L("#nope"), id="A2", expected="x", negate=True),
                                                        A("value", L("#nope"), id="A3", expected="x", negate=True),
                                                        A("attribute", L("#nope"), id="A4", attribute="a", expected="x", negate=True),
                                                        A("focused", L("#nope"), id="A5", negate=True),
                                                        A("text_contains", L("#title"), id="A6", expected="Fix", negate=True),
                                                        A("enabled", L("#nope"), id="A7", negate=True)]),
        mk_case("HOVER_OK", steps=[goto, S("hover", L("#hov"))], assertions=[A("visible", L("#tip"), id="A1")]),
        mk_case("SELECT_CHECK_OK", steps=[goto, S("select", L("#sel"), data="b"), S("check", L("#chk"))],
                assertions=[A("value", L("#sel"), id="A1", expected="b"), A("attribute", L("#chk"), id="A2", attribute="type", expected="checkbox")]),
        mk_case("INJECT_OK", steps=[goto, S("fill", L("#q"), data=EVIL[0] + EVIL[3] + EVIL[6])],
                assertions=[A("value", L("#q"), id="A1", expected=EVIL[0] + EVIL[3] + EVIL[6])]),
        mk_case("STATUS_404", steps=[S("goto", url="/missing")],
                assertions=[A("response_status", None, id="A1", expected=404), A("text_contains", L("h1"), id="A2", expected="Not found"),
                            A("response_status", None, id="A3", expected=200)]),
        # failing assertions: all of them are reported, found= counts
        mk_case("ASSERT_FAIL", steps=[goto],
                assertions=[A("visible", L("#title"), id="A1"), A("count", L("#brands li"), id="A2", expected=5),
                            A("visible", L("#nope"), id="A3"), A("text_contains", L("#title"), id="A4", expected="Wrong"),
                            A("attribute", L("#q"), id="A5", attribute="maxlength", expected="64"),
                            A("each_text_matches", L("#brands li"), id="A6", expected="BMW"),
                            A("each_text_matches", L("#nope"), id="A7", expected="x"),
                            A("url_contains", None, id="A8", expected="/elsewhere"), A("response_status", None, id="A9", expected=500),
                            A("disabled", L("#go"), id="A10"), A("focused", L("#q"), id="A11"), A("role", L("#go"), id="A12", expected="link"),
                            A("hidden", L("#title"), id="A13"), A("accessible_name", L("#go"), id="A14", expected="Nope"),
                            A("text_equals", L("#late-host"), id="A15", expected="zzz"), A("value", L("#q"), id="A16", expected="Audi"),
                            A("hidden", L("#brands li"), id="A17")]),
        # step failures
        mk_case("STEP_MISSING", steps=[goto, S("click", L("#nope")), S("click", L("#title"))], assertions=[A("visible", L("#title"))]),
        mk_case("STEP_AMBIGUOUS", steps=[goto, S("click", L("#brands li"))], assertions=[A("visible", L("#title"))]),
        mk_case("STEP_SECRET_MISSING", steps=[goto, S("fill", L("#nope"), data="{{secret.pw}}")], assertions=[A("visible", L("#title"))]),
        # guards
        mk_case("OFFHOST_GOTO", steps=[S("goto", url=f"http://127.0.0.2:{port}/offhost")], assertions=[A("visible", L("#title"))]),
        mk_case("DESTRUCTIVE", steps=[goto, S("click", L("#pay"))], assertions=[A("visible", L("#title"))]),
        mk_case("DESTRUCTIVE_WORD", steps=[goto, S("click", L("#lnk"))], assertions=[A("url_contains", None, id="A1", expected="/page2")]),
        mk_case("BLOCKED_SUBRESOURCE", steps=[goto], assertions=[A("visible", L("#title"))]),
    ]
    return cases


class Result:
    def __init__(self, test: Dict[str, Any]) -> None:
        self.runs = test["results"]
        last = self.runs[-1]
        self.status: str = last["status"]
        self.outcome: str = test.get("status", "")
        self.error: str = re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(e.get("message", "") for e in last.get("errors", [])))
        self.attachments: Dict[str, Any] = {}
        self.files: List[str] = []
        for att in last.get("attachments", []):
            if att["name"].endswith(".json") and att.get("body"):
                self.attachments[att["name"]] = json.loads(base64.b64decode(att["body"]))
            elif att.get("path"):
                self.files.append(att["path"])
        self.raw = json.dumps(test)

    def asserts(self) -> Dict[str, Dict[str, Any]]:
        return {a["id"]: a for a in self.attachments.get("asserts.json", [])}


def collect(report: Dict[str, Any]) -> Dict[str, Result]:
    out: Dict[str, Result] = {}

    def walk(suite: Dict[str, Any]) -> None:
        for spec in suite.get("specs", []):
            cid = spec["title"].split(":", 1)[0]
            out[cid] = Result(spec["tests"][0])
        for s in suite.get("suites", []):
            walk(s)

    for s in report["suites"]:
        walk(s)
    return out


@pytest.fixture(scope="module")
def browser_run(site, tmp_path_factory):
    ok, why = runner_ready()
    if not ok:
        pytest.skip(f"runner not ready: {why}")
    url, port = site
    run = tmp_path_factory.mktemp("run")
    ctx = SpecContext(base_url=url + "/", allowed_hosts=["127.0.0.1"], data={"term": "Audi", "odd": "x", "disc": "10"}, secret_names=["pw"],
                      action_timeout_ms=3000, expect_timeout_ms=1500, test_timeout_ms=40000, retries=0, workers=4,
                      deny_click_text=["pay now", "delete"])
    plan = write_specs(run, case_set(*browser_cases(port)), ctx)
    assert plan.unsupported == {}, plan.unsupported
    env = {**os.environ, "TESTGEN_UNIQUE": "u123", "TESTGEN_RUN_ID": "run-1", "TESTGEN_SECRET_PW": SECRET, "CI": "1"}
    env.pop("PLAYWRIGHT_JSON_OUTPUT_NAME", None)
    proc = subprocess.run(["npx", "--no-install", "playwright", "test", "--config", "playwright.config.ts"], cwd=run, env=env,
                          capture_output=True, text=True, timeout=420)
    report_file = run / "report" / "results.json"
    assert report_file.is_file(), proc.stdout[-3000:] + proc.stderr[-3000:]
    results = collect(json.loads(report_file.read_text()))
    return {"run": run, "results": results, "stdout": proc.stdout + proc.stderr, "plan": plan}


def R(browser_run: Dict[str, Any], cid: str) -> Result:
    return browser_run["results"][cid]


@pytest.mark.parametrize("cid", ["KINDS_OK", "FLOW_OK", "FLOW_RESULT", "FOCUS_OK", "HOVER_OK", "SELECT_CHECK_OK", "INJECT_OK", "DESTRUCTIVE_WORD",
                                 "BLOCKED_SUBRESOURCE"])
def test_browser_passing_cases_pass(browser_run, cid: str) -> None:
    r = R(browser_run, cid)
    assert r.status == "passed", r.error
    if cid in ("KINDS_OK", "FLOW_RESULT"):
        assert all(a["ok"] for a in r.attachments["asserts.json"]), r.attachments["asserts.json"]
    assert all(s["ok"] for s in r.attachments["steps.json"])


def test_browser_all_kinds_ran_and_evidence_shapes(browser_run) -> None:
    r = R(browser_run, "KINDS_OK")
    asserts = r.asserts()
    kinds = {a["kind"] for a in asserts.values()} | {a["kind"] for a in R(browser_run, "FOCUS_OK").asserts().values()}
    assert kinds == set(ASSERTION_KINDS)
    for a in asserts.values():
        assert set(a) >= {"id", "kind", "ok", "found", "expected"} and isinstance(a["found"], int)
    assert asserts["N1"]["found"] == 3 and asserts["V2"]["found"] == 0 and asserts["S1"]["found"] == 1  # 1 = page level
    steps = r.attachments["steps.json"]
    assert [s["i"] for s in steps] == [1, 2, 3] and steps[0]["action"] == "goto" and steps[0]["target"].endswith("/")
    assert steps[1]["target"] and "late" in steps[1]["target"] and all(isinstance(s["ms"], int) for s in steps)
    page = r.attachments["page.json"]
    assert page["first_goto_status"] == 200 and page["title"] == "Fixture home" and page["final_url"].startswith("http://127.0.0.1:")
    assert any(c["type"] == "error" and "fixture console error" in c["text"] for c in r.attachments["console.json"])
    assert set(r.attachments) == {"steps.json", "asserts.json", "console.json", "network.json", "page.json"}


def test_browser_failing_assertions_all_listed_with_markers(browser_run) -> None:
    r = R(browser_run, "ASSERT_FAIL")
    assert r.status == "failed"
    marked = re.findall(r"\[testgen:assert id=(\w+) kind=(\w+) found=(\d+)\] ", r.error)
    failed_ids = [m[0] for m in marked]
    assert failed_ids == [f"A{i}" for i in range(2, 18)] and "A16" in failed_ids  # every failure, in order; A1 passed
    found = {m[0]: int(m[2]) for m in marked}
    kinds = {m[0]: m[1] for m in marked}
    assert found["A2"] == 3 and kinds["A2"] == "count"
    assert found["A3"] == 0 and found["A7"] == 0 and kinds["A7"] == "each_text_matches"
    assert found["A4"] == 1 and found["A8"] == 1 and found["A9"] == 1  # page-level: 1
    assert found["A17"] == 3
    asserts = r.asserts()
    assert asserts["A1"]["ok"] and not asserts["A2"]["ok"]
    assert asserts["A2"]["actual"] == "3" and asserts["A4"]["actual"] == "Fixture"
    assert asserts["A5"]["actual"] == "128" and asserts["A8"]["actual"].startswith("http://127.0.0.1")
    assert asserts["A9"]["actual"] == "200"
    assert "BMW" in asserts["A6"]["error"] and "no element matched" in asserts["A7"]["error"]
    assert "actual" not in asserts["A3"] and "error" in asserts["A3"] and "error" not in asserts["A1"]
    assert asserts["A2"]["expected"]
    assert len(r.attachments["asserts.json"]) == 17  # none was skipped after the first failure
    assert any(f.endswith(".png") for f in r.files)  # screenshot on failure


def test_browser_negated_content_checks_hold_for_an_absent_element(browser_run) -> None:
    a = R(browser_run, "NEG_ABSENT").asserts()
    assert [a[f"A{i}"]["ok"] for i in range(1, 8)] == [True] * 5 + [False, False]  # A6: present and contains; A7: state needs it
    assert a["A7"]["found"] == 0 and a["A6"]["found"] == 1


def test_browser_value_assertion_after_no_fill_fails(browser_run) -> None:
    a = R(browser_run, "ASSERT_FAIL").asserts()["A16"]
    assert a["ok"] is False and a["found"] == 1  # the input is empty (nothing was typed in this case)


def test_browser_step_failures_have_marker_and_found(browser_run) -> None:
    r = R(browser_run, "STEP_MISSING")
    assert r.status == "failed" and "[testgen:step i=2 action=click found=0] " in r.error
    steps = r.attachments["steps.json"]
    assert [s["ok"] for s in steps] == [True, False]  # the third step never ran
    assert steps[1]["error"] and "asserts.json" in r.attachments and r.attachments["asserts.json"] == []  # no assertion ran
    r = R(browser_run, "STEP_AMBIGUOUS")
    assert "[testgen:step i=2 action=click found=3]" in r.error and "strict mode" in r.error
    r = R(browser_run, "STEP_SECRET_MISSING")
    assert "[testgen:step i=2 action=fill found=0]" in r.error


def test_browser_response_status(browser_run) -> None:
    r = R(browser_run, "STATUS_404")
    a = r.asserts()
    assert a["A1"]["ok"] and a["A2"]["ok"] and not a["A3"]["ok"]
    assert r.attachments["page.json"]["first_goto_status"] == 404
    assert any(n.get("status") == 404 for n in r.attachments["network.json"])


def test_browser_off_host_navigation_is_aborted(browser_run) -> None:
    r = R(browser_run, "OFFHOST_GOTO")
    assert r.status == "failed" and "[testgen:step i=1 action=goto found=0]" in r.error and "ERR_BLOCKED_BY_CLIENT" in r.error
    net = r.attachments["network.json"]
    assert any("127.0.0.2" in n["url"] and n["failure"].startswith("blocked") for n in net)
    assert r.attachments["page.json"]["first_goto_status"] is None
    # a subresource of an allowed page on another host is aborted too, and recorded once
    net = R(browser_run, "BLOCKED_SUBRESOURCE").attachments["network.json"]
    blocked = [n for n in net if "img.png" in n["url"]]
    assert len(blocked) == 1 and blocked[0]["failure"].startswith("blocked")


def test_browser_destructive_click_is_refused(browser_run) -> None:
    r = R(browser_run, "DESTRUCTIVE")
    assert r.status == "failed" and "[testgen:blocked destructive] Pay now" in r.error
    assert not re.search(r"\[testgen:step i=\d", r.error)
    steps = r.attachments["steps.json"]
    assert steps[1]["ok"] is False and steps[1]["error"].startswith("[testgen:blocked destructive]")


def test_browser_secret_never_in_any_output(browser_run) -> None:
    run: Path = browser_run["run"]
    assert SECRET not in browser_run["stdout"]
    for r in browser_run["results"].values():
        assert SECRET not in r.raw
    for f in list(run.rglob("*.ts")) + list(run.rglob("*.json")):
        if "node_modules" in f.parts:
            continue
        assert SECRET not in f.read_text(errors="ignore"), f
    assert "process.env.TESTGEN_SECRET_PW" in (run / browser_run["plan"].specs["FLOW_OK"]).read_text()


def test_browser_report_and_artifacts_in_run_folder(browser_run) -> None:
    run: Path = browser_run["run"]
    assert (run / "report" / "results.json").is_file()
    assert (run / "artifacts" / "_pw").is_dir()
    assert len(browser_run["results"]) == len(browser_run["plan"].specs)


def test_browser_trace_flag_and_retries_use_config(tmp_path: Path, site) -> None:
    """Config-level flags reach the runner: with retries=1 a failing case runs twice; a passing one once."""
    ok, why = runner_ready()
    if not ok:
        pytest.skip(f"runner not ready: {why}")
    url, _ = site
    ctx = SpecContext(base_url=url + "/", allowed_hosts=["127.0.0.1"], action_timeout_ms=2000, expect_timeout_ms=1000, retries=1,
                      capture_trace=True)
    cs = case_set(mk_case("P", steps=[S("goto", url="/")], assertions=[A("visible", L("#title"))]),
                  mk_case("F", steps=[S("goto", url="/")], assertions=[A("visible", L("#nope"))]))
    write_specs(tmp_path, cs, ctx)
    env = {**os.environ, "CI": "1"}
    subprocess.run(["npx", "--no-install", "playwright", "test"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=240)
    res = collect(json.loads((tmp_path / "report" / "results.json").read_text()))
    assert len(res["P"].runs) == 1 and len(res["F"].runs) == 2 and res["F"].outcome == "unexpected"
    assert any(p.endswith("trace.zip") for p in res["F"].files)
