"""Stage 5, the AI executor on Playwright MCP (src/qa_gen/agentic/mcp_exec.py, mcp_evidence.py).

Unit tests need no browser. The end-to-end tests start the real Playwright MCP server (npx + a Chromium) against the local fixture
site of tests/fixtures/testgen_site and play the executor with a scripted driver (no model), so what they prove is the harness:
the session, the request guard, the recording, the evidence checks and the verdicts. They are skipped when npx or the browser are
missing."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.qa_gen.agentic import execute_stage as ex
from src.qa_gen.agentic import mcp_evidence as me
from src.qa_gen.agentic import mcp_exec as mx
from src.qa_gen.agentic.models import Assertion, Step, TestCase

FIXTURE = Path(__file__).parent / "fixtures" / "testgen_site"
SECRET = "Sup3r-Secret-pw!"


# ----------------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------------
def snap(*lines: str) -> str:
    return "\n".join(lines)


def call(n=1, tool="browser_navigate", *, url="https://shop.test/p", snapshot=None, ok=True, text="", error=None, network=None):
    return me.CallRecord(n=n, tool=tool, args={}, ok=ok, text=text, url=url, snapshot=snapshot, error=error, network=network)


def A(id="A1", kind="text_contains", expected="Have no brands.", **kw):
    return Assertion(id=id, kind=kind, expected=expected, source="kb", ref="x", **kw)


def claim(status="verified", call_no=1, quote="", observed=""):
    return {"status": status, "call": call_no, "quote": quote, "observed": observed}


def mk_case(cid="C1", steps=None, assertions=None, **kw):
    return TestCase(id=cid, title="t", steps=steps if steps is not None else [Step(action="goto", url="/brands")],
                    assertions=assertions if assertions is not None else [A()], review={"status": "approved"}, **kw)


PAGE = snap('- heading "Brands" [level=1] [ref=e2]', "- generic [ref=e5]: Have no brands.", '- link "Home" [ref=e3]')


# ----------------------------------------------------------------------------------------------------------------------
# reading Playwright MCP output
# ----------------------------------------------------------------------------------------------------------------------
def test_parse_page_reads_url_title_inline_snapshot_link_and_error():
    text = ("### Page\n- Page URL: https://a.test/x?q=1\n- Page Title: A\n### Snapshot r1\n```yaml\n- heading \"H\" [ref=e1]\n```\n")
    p = me.parse_page(text)
    assert p["url"] == "https://a.test/x?q=1" and p["title"] == "A" and "heading" in p["inline"] and p["link"] is None
    p = me.parse_page("### Page\n- Page URL: u\n### Snapshot r1\n- [Snapshot](out/page-1.yml)")
    assert p["link"] == "out/page-1.yml" and p["inline"] is None
    assert me.parse_page("### Error\nError: net::ERR_X at u\nCall log:\n  - x")["error"].startswith("Error: net::ERR_X")


def test_result_text_and_error_flag_for_adk_dicts():
    r = {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "isError": True}
    assert me.result_text(r) == "a\nb" and me.result_is_error(r) and not me.result_is_error({"content": [], "isError": False})


def test_snapshot_texts_lists_names_and_inline_texts():
    s = snap('- link "Brand \\"X\\"" [ref=e1]', "- paragraph [ref=e2]: Have   no brands.", "- /url: /brands")
    assert me.snapshot_texts(s) == ['Brand "X"', "Have no brands."]


# ----------------------------------------------------------------------------------------------------------------------
# claims against evidence
# ----------------------------------------------------------------------------------------------------------------------
def test_text_check_is_decided_by_code_from_the_cited_snapshot():
    calls = [call(1, snapshot=PAGE)]
    ok = me.evaluate_check(A(), claim("verified"), calls)
    assert (ok["status"], ok["ok"], ok["basis"]) == ("verified", True, "code")
    # the model says verified, the page does not show the text: not a pass, not a bug, a claim nobody can back
    lie = me.evaluate_check(A(expected="Welcome back"), claim("verified"), calls)
    assert lie["status"] == "unverified" and lie["ok"] is None and lie["code_says"] == "mismatch"
    # the model says mismatch but the text is there
    wrong = me.evaluate_check(A(), claim("mismatch", observed="nothing"), calls)
    assert wrong["status"] == "unverified" and wrong["code_says"] == "verified"
    # an honest mismatch
    real = me.evaluate_check(A(expected="Welcome back"), claim("mismatch", observed="Have no brands."), calls)
    assert (real["status"], real["ok"], real["basis"]) == ("mismatch", False, "code") and real["found"] == 0


def test_negated_text_check_and_text_equals_and_url_check():
    calls = [call(1, snapshot=PAGE, url="https://shop.test/brands?char=A")]
    assert me.evaluate_check(A(negate=True, expected="Welcome back"), claim("verified"), calls)["status"] == "verified"
    assert me.evaluate_check(A(negate=True), claim("verified"), calls)["status"] == "unverified"
    eq = me.evaluate_check(A(kind="text_equals", expected="Have no brands."), claim("verified"), calls)
    assert eq["status"] == "verified"
    part = me.evaluate_check(A(kind="text_equals", expected="Have no"), claim("verified"), calls)
    assert part["status"] == "unverified"  # equals is not contains
    assert me.evaluate_check(A(kind="url_contains", expected="char=A"), claim("verified"), calls)["basis"] == "code"
    assert me.evaluate_check(A(kind="url_contains", expected="char=B"), claim("mismatch"), calls)["status"] == "mismatch"


def test_a_claim_without_a_real_call_or_without_a_quote_is_unverified():
    calls = [call(1, snapshot=PAGE)]
    assert me.evaluate_check(A(), claim("verified", 9), calls)["status"] == "unverified"
    assert me.evaluate_check(A(), {}, calls)["status"] == "missing"
    vis = A(kind="visible", expected=None, target="T1")
    assert me.evaluate_check(vis, claim("verified", 1), calls)["error"].startswith("no quote")
    assert me.evaluate_check(vis, claim("verified", 1, quote='heading "Nope"'), calls)["status"] == "unverified"
    good = me.evaluate_check(vis, claim("verified", 1, quote='heading "Brands" [level=1]'), calls)
    assert (good["status"], good["basis"]) == ("verified", "quote")
    assert me.evaluate_check(vis, claim("not_observable", 1, observed="cannot tell"), calls)["status"] == "not_observable"


def test_a_call_without_a_snapshot_borrows_the_last_earlier_page_state():
    calls = [call(1, snapshot=PAGE), call(2, "browser_take_screenshot", snapshot=None, url=None)]
    assert me.resolve_call(calls, 2).n == 1
    assert me.evaluate_check(A(), claim("verified", 2), calls)["status"] == "verified"


def test_response_status_needs_the_status_in_the_cited_network_output():
    net = call(2, "browser_network_requests", text="### Result\n1. [GET] https://shop.test/p => [404] Not Found", snapshot=None)
    a = Assertion(id="A1", kind="response_status", expected=404, source="kb", ref="x")
    assert me.evaluate_check(a, claim("verified", 2), [call(1, snapshot=PAGE), net])["basis"] == "code"
    assert me.evaluate_check(a, claim("verified", 1), [call(1, snapshot=PAGE), net])["status"] == "unverified"


def test_step_claims_are_checked_against_the_call_they_cite():
    calls = [call(1, snapshot=PAGE), call(2, "browser_click", ok=False, error="timeout")]
    st = Step(action="click", locator="page.locator('#x')")
    assert me.evaluate_step(1, st, {"status": "done", "call": 1}, calls)["ok"] is True
    failed = me.evaluate_step(2, st, {"status": "done", "call": 2}, calls)
    assert failed["ok"] is False and failed["status"] == "failed"
    assert me.evaluate_step(3, st, None, calls)["status"] == "missing"
    assert me.evaluate_step(4, st, {"status": "not_found", "note": "no such button"}, calls)["ok"] is False


# ----------------------------------------------------------------------------------------------------------------------
# the verdict
# ----------------------------------------------------------------------------------------------------------------------
def verdict(case, step_claims, check_claims, calls, *, finished=True, guard=(), stop=None):
    steps = [me.evaluate_step(i, s, step_claims.get(i), calls) for i, s in enumerate(case.steps, 1)]
    checks = [me.evaluate_check(a, check_claims.get(a.id), calls) for a in case.assertions]
    return me.classify(case, steps, checks, calls, finished=finished, guard_blocks=guard, stop_reason=stop)


DONE = {1: {"status": "done", "call": 1}}


def test_verdicts_pass_and_code_confirmed_failure():
    case, calls = mk_case(), [call(1, snapshot=PAGE)]
    assert verdict(case, DONE, {"A1": claim("verified")}, calls)["verdict"] == "pass"
    bad = mk_case(assertions=[A(expected="Welcome back")])
    v = verdict(bad, DONE, {"A1": claim("mismatch", observed="x")}, calls)
    assert v["verdict"] == "fail_app_bug" and v["confidence"] == "high" and v["failed_asserts"][0]["id"] == "A1"


def test_a_mismatch_the_code_cannot_decide_is_never_a_bug_without_other_evidence():
    vis = mk_case(assertions=[A(kind="visible", expected=None, target="T1")])
    calls = [call(1, snapshot=PAGE)]
    v = verdict(vis, DONE, {"A1": claim("mismatch", 1, quote='heading "Brands" [level=1]', observed="hidden")}, calls)
    assert v["verdict"] == "fail_needs_review"
    # the page itself answered 500: the evidence puts it on the site
    err = [call(1, snapshot=PAGE, url="https://shop.test/p", network="1. [GET] https://shop.test/p => [500] Internal Server Error")]
    v = verdict(vis, DONE, {"A1": claim("mismatch", 1, quote='heading "Brands" [level=1]', observed="error page")}, err)
    assert v["verdict"] == "fail_app_bug" and "500" in v["reason"]
    # a failing background request is not the page
    bg = [call(1, snapshot=PAGE, network="1. [GET] https://shop.test/api/x => [500] Internal Server Error")]
    assert verdict(vis, DONE, {"A1": claim("mismatch", 1, quote='heading "Brands" [level=1]')}, bg)["verdict"] == "fail_needs_review"


def test_unbacked_claims_and_missing_elements_go_to_a_person():
    case, calls = mk_case(), [call(1, snapshot=PAGE)]
    v = verdict(mk_case(assertions=[A(expected="Welcome back")]), DONE, {"A1": claim("verified")}, calls)
    assert v["verdict"] == "fail_needs_review" and "not backed" in v["reason"]
    v = verdict(case, {1: {"status": "not_found", "call": 1, "note": "no brands link"}}, {}, calls)
    assert v["verdict"] == "fail_needs_review" and "no element" in v["reason"] and v["failed_step"]["i"] == 1
    v = verdict(case, DONE, {"A1": claim("not_observable", observed="cannot tell")}, calls)
    assert v["verdict"] == "fail_needs_review"


def test_blocked_verdicts_environment_host_writes_executor_and_steps():
    case = mk_case()
    unreachable = [call(1, ok=False, snapshot=None, url=None, error="Error: net::ERR_CONNECTION_REFUSED at http://x/")]
    assert verdict(case, {1: {"status": "failed", "call": 1}}, {}, unreachable)["blocked_kind"] == "environment"
    host = [{"reason": "host_not_allowed", "url": "https://evil.test/", "navigation": True, "method": "GET"}]
    v = verdict(case, {1: {"status": "failed", "call": 1}}, {}, [call(1, ok=False, snapshot=None, error="blocked")], guard=host)
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "host" and "--allow-host" in v["reason"]
    write = [{"reason": "write_blocked", "url": "https://shop.test/cart/add", "method": "POST", "navigation": True}]
    v = verdict(case, {1: {"status": "failed", "call": 1, "note": "the form did not submit"}}, {}, [call(1, snapshot="- generic: Welcome")], guard=write)
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "writes" and "--allow-writes" in v["reason"]
    v = verdict(case, {}, {}, [call(1, snapshot=PAGE)], finished=False, stop="the case reached its time limit")
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "executor" and "time limit" in v["reason"]
    assert verdict(case, {}, {}, [], finished=False)["blocked_kind"] == "executor"
    v = verdict(case, {1: {"status": "blocked", "call": 1, "note": "refused"}}, {}, [call(1, snapshot=PAGE)])
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "step"


def test_a_page_s_own_bot_check_or_analytics_post_does_not_make_a_read_only_case_blocked_writes():
    # seen live: Cloudflare's challenge script POSTs to /cdn-cgi/ on every page load, a read-only accessible-name case came back
    # "blocked: writes" and its real result was hidden
    case = mk_case(assertions=[A(kind="visible", expected=None, target="T1")])
    infra = [{"reason": "write_blocked", "method": "POST", "navigation": False,
              "url": "https://shop.test/cdn-cgi/challenge-platform/h/b/jsd/oneshot/abc/0.5:17:x/y"},
             {"reason": "write_blocked", "method": "POST", "navigation": False, "url": "https://shop.test/g/collect?v=2&tid=G-1"}]
    v = verdict(case, DONE, {"A1": claim("mismatch", 1, quote='heading "Brands" [level=1]')}, [call(1, snapshot=PAGE)], guard=infra)
    assert v["verdict"] == "fail_needs_review" and v["blocked_kind"] is None
    # a write of the case itself still blocks it
    own = infra + [{"reason": "write_blocked", "method": "POST", "navigation": False, "url": "https://shop.test/contact/index/post/"}]
    v = verdict(case, DONE, {"A1": claim("mismatch", 1, quote='heading "Brands" [level=1]')}, [call(1, snapshot=PAGE)], guard=own)
    assert v["verdict"] == "blocked" and v["blocked_kind"] == "writes" and "/contact/index/post/" in v["reason"]
    assert me.infra_request("https://x.test/cdn-cgi/rum?") and not me.infra_request("https://x.test/checkout/collect-payment")


def test_an_accessible_name_with_a_required_marker_is_the_expected_name_decided_by_code():
    form = snap('- textbox "Name*" [ref=e133]', '- textbox "Email *" [ref=e134]', '- button "Send" [ref=e140]')
    calls = [call(1, snapshot=form)]
    name = mk_case(assertions=[A(kind="accessible_name", expected="Name", target="T1")])
    # the executor compared literally and said mismatch: code reads the quoted name and sees the required marker
    v = verdict(name, DONE, {"A1": claim("mismatch", 1, quote='textbox "Name*" [ref=e133]', observed='"Name*", not "Name"')}, calls)
    assert v["verdict"] == "pass"
    email = mk_case(assertions=[A(kind="accessible_name", expected="Email", target="T2")])
    assert verdict(email, DONE, {"A1": claim("verified", 1, quote='textbox "Email *"')}, calls)["verdict"] == "pass"
    # a real difference stays a mismatch for a person; a "verified" whose own quote names another element is not backed
    other = mk_case(assertions=[A(kind="accessible_name", expected="Full name", target="T1")])
    assert verdict(other, DONE, {"A1": claim("mismatch", 1, quote='textbox "Name*"')}, calls)["verdict"] == "fail_needs_review"
    v = verdict(other, DONE, {"A1": claim("verified", 1, quote='textbox "Name*"')}, calls)
    assert v["verdict"] == "fail_needs_review" and "not backed" in v["reason"]
    assert me.bare_name("Name (required)") == me.bare_name("* name") == "name" and me.bare_name("Star*ter") == "star*ter"


def test_a_case_with_no_checks_is_not_a_pass():
    case = mk_case(assertions=[])
    assert verdict(case, DONE, {}, [call(1, snapshot=PAGE)])["verdict"] == "fail_needs_review"


# ----------------------------------------------------------------------------------------------------------------------
# harness pieces
# ----------------------------------------------------------------------------------------------------------------------
def test_guard_file_carries_hosts_writes_and_the_always_blocked_providers():
    ts = mx.render_guard(hosts=["shop.test", "*.cdn.test"], allow_writes=False, write_paths=["/login", ""], log_file="/tmp/g.jsonl")
    cfg = json.loads(re.search(r"const CFG = (\{.*?\});\n", ts, re.S).group(1))
    assert cfg["hosts"] == ["shop.test", "*.cdn.test"] and cfg["allow_writes"] is False and cfg["write_paths"] == ["/login"]
    assert "stripe.com" in cfg["blocked_hosts"] and "paypal.com" in cfg["blocked_hosts"] and cfg["log"] == "/tmp/g.jsonl"
    assert "context.route('**/*'" in ts and "routeWebSocket" in ts


def test_host_rules_adds_the_site_and_strips_schemes():
    assert mx.host_rules("https://Shop.test/x", ["localhost", "https://cdn.test"]) == ["cdn.test", "localhost", "shop.test"]


def test_launch_args_and_env_carry_no_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-xyz")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/browsers")
    sec = tmp_path / "s.env"
    mx.write_secrets_file(sec, {"pw": 'a"b\\c\nd'})
    assert oct(sec.stat().st_mode & 0o777) == "0o600" and sec.read_text() == 'pw="a\\"b\\\\c\\nd"\n'
    la = mx.Launch(workspace=tmp_path, guard_file=tmp_path / "g.ts", secrets_file=sec, storage_state=tmp_path / "st.json")
    args = la.args()
    assert args[:2] == ["-y", f"@playwright/mcp@{mx.PLAYWRIGHT_MCP_VERSION}"] and "--isolated" in args and "--headless" in args
    assert args[args.index("--secrets") + 1] == str(sec) and args[args.index("--storage-state") + 1] == str(tmp_path / "st.json")
    assert args[args.index("--image-responses") + 1] == "omit" and "--init-page" in args
    env = la.env()
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == "/browsers" and "NVIDIA_API_KEY" not in env  # the API key never reaches the server
    assert not any("KEY" in k or "TOKEN" in k or "SECRET" in k for k in env)
    assert "--headless" not in mx.Launch(workspace=tmp_path, guard_file=tmp_path / "g.ts", headed=True).args()


def test_the_executor_tool_allowlist_has_no_code_execution_or_file_tools():
    # browser_drag (element onto element, inside the page) is allowed on purpose: see the drag test below
    for forbidden in ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload", "browser_drop",
                      "browser_tabs", "browser_close", "browser_network_request"):
        assert forbidden not in mx.ALLOWED_TOOLS
    assert "browser_navigate" in mx.ALLOWED_TOOLS and "browser_snapshot" in mx.ALLOWED_TOOLS


def test_deny_words_match_whole_words_in_the_label_the_element_and_the_selector():
    deny = ["delete", "place order", "pay"]
    assert mx.deny_hit(['button "Delete account" [ref=e4]'], deny) == "delete"
    assert mx.deny_hit(["#delete-account"], deny) == "delete"
    assert mx.deny_hit(['button "Place order"'], deny) == "place order"
    assert mx.deny_hit(['link "Payment methods"', "Paypal"], deny) is None  # `pay` is not a whole word there
    s = snap('- button "Delete account" [ref=e4]', '- link "Home" [ref=e1]')
    assert mx.ref_label(s, "e4") == 'button "Delete account" [ref=e4]' and mx.ref_label(s, "e9") == ""


def test_prompt_resolves_data_unique_and_secret_names_and_never_a_secret_value():
    case = mk_case(steps=[Step(action="goto", url="/search?q={{data.term}}-{{unique}}"),
                          Step(action="fill", locator="page.getByLabel('Password')", data="{{secret.shop_pw}}")],
                   assertions=[A(expected="Results for wheel")])
    text, uses = mx.case_prompt(case, base_url="https://shop.test", data={"term": "wheel"}, unique="u123", run_id="r1", targets={},
                                writes_allowed=False)
    assert uses and "https://shop.test/search?q=wheel-u123" in text
    assert 'with the value "shop_pw"' in text and "SECRET NAME" in text and "NOT allowed" in text
    assert 'expected "Results for wheel"' in text and SECRET not in text


def test_recorder_local_tools_validate_and_finish_in_two_steps(tmp_path):
    case = mk_case(steps=[Step(action="goto", url="/a"), Step(action="click", locator="x")], assertions=[A(), A(id="A2")])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t.replace(SECRET, "<secret>"))
    r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/a"}]})
    assert not r.record_step(5, "done")["ok"] and not r.record_step(1, "maybe")["ok"]
    assert r.record_step(1, "done", 0)["steps_left"] == [2] and r.step_claims[1]["call"] == 1  # call 0 = the latest call
    assert not r.record_check("A9", "verified")["ok"] and not r.record_check("A1", "sure")["ok"]
    assert r.record_check("a1", "verified")["checks_left"] == ["A2"]
    first = r.finish_case("early")
    assert first["ok"] is False and first["missing_steps"] == [2] and first["missing_checks"] == ["A2"] and not r.finished
    r.record_observation("console", f"error with {SECRET}")
    assert SECRET not in json.dumps(r.observations) and r.finish_case("stop")["finished"] and r.finished
    names = [f.__name__ for f in r.local_tools()]
    assert names == list(mx.LOCAL_TOOLS)


def test_model_view_inlines_the_snapshot_cuts_it_and_numbers_the_call(tmp_path):
    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "p.yml").write_text("- heading \"Big\" [ref=e1]\n" + "- generic: x\n" * 400, encoding="utf-8")
    res = {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/\n### Snapshot r1\n- [Snapshot](out/p.yml)"}]}
    rec = r.add_call("browser_click", {"target": "e1"}, res)
    assert rec.snapshot and rec.url == "https://x.test/" and rec.n == 1
    view = mx.model_view(res, rec, 300)
    text = view["content"][0]["text"]
    assert "[call #1]" in text and "heading \"Big\"" in text and "snapshot cut" in text and "out/p.yml" not in text
    assert (tmp_path / "c" / "calls" / "001-browser_click.json").is_file()
    # a path outside the workspace is never read
    outside = {"content": [{"type": "text", "text": "### Snapshot r1\n- [Snapshot](../../etc/passwd)"}]}
    assert r.add_call("browser_click", {}, outside).snapshot is None


def test_a_failed_check_without_an_expected_text_says_what_kind_of_check_did_not_hold():
    vis = mk_case(assertions=[A(kind="visible", expected=None, target="T1")])
    err = [call(1, snapshot=PAGE, network="1. [GET] https://shop.test/p => [500] Internal Server Error")]
    v = verdict(vis, DONE, {"A1": claim("mismatch", 1, quote='heading "Brands" [level=1]', observed="error page")}, err)
    assert v["verdict"] == "fail_app_bug" and "expected None" not in v["reason"] and "visible check did not hold" in v["reason"]


class _Err(Exception):
    def __init__(self, msg, body=None):
        super().__init__(msg)
        self.body = body


def test_a_degraded_or_retired_model_is_unavailable_but_a_rate_limit_is_not():
    wrapped = RuntimeError("Dynamic node failed")
    wrapped.__cause__ = _Err("litellm.BadRequestError: OpenAIException - Error code: 400",
                             {"status": 400, "detail": "Function id 'x': DEGRADED function cannot be invoked"})
    assert mx.model_unavailable(wrapped) and "DEGRADED" in mx.error_text(wrapped)
    assert mx.model_unavailable(_Err("model foo does not exist"))
    assert not mx.model_unavailable(_Err("429 Too Many Requests: rate limit"))
    assert not mx.model_unavailable(_Err("litellm.BadRequestError: invalid tool schema"))


def test_models_to_try_ends_with_the_provider_default_unless_a_model_was_asked_for():
    got = mx.models_to_try(None, None)
    assert len(got) in (1, 2) and (len(got) == 1 or got[-1][1] is None)
    assert mx.models_to_try("nvidia", "some/model") == [("nvidia", "some/model")]


# ----------------------------------------------------------------------------------------------------------------------
# the stage without a browser: fake MCP tools
# ----------------------------------------------------------------------------------------------------------------------
class FakeTool:
    def __init__(self, name, handler):
        self.name, self._h = name, handler

    async def run_async(self, *, args, tool_context=None):
        return self._h(args)


def fake_factory(page_text="Have no brands."):
    async def factory(launch, recorder):
        def nav(args):
            return {"content": [{"type": "text", "text": f"### Page\n- Page URL: {args.get('url')}\n### Snapshot r1\n```yaml\n- generic [ref=e1]: {page_text}\n```"}],
                    "isError": False}

        raw = {"browser_navigate": nav, "browser_snapshot": nav, "browser_network_requests": lambda a: {"content": [{"type": "text", "text": "### Result\n"}]},
               "browser_console_messages": lambda a: {"content": [{"type": "text", "text": "### Result\nTotal messages: 0"}]},
               "browser_take_screenshot": lambda a: {"content": [{"type": "text", "text": "### Result"}]}}
        tools = {n: mx.wrap_tool(FakeTool(n, h), recorder) for n, h in raw.items()}

        async def close():
            return None

        return tools, close

    return factory


def _write_run(folder: Path, cases) -> Path:
    from src.qa_gen.agentic.models import CaseSet

    folder.mkdir(parents=True, exist_ok=True)
    cs = CaseSet(run_id="r1", project="unit", kb={}, stage={}, task="t", base_url="http://127.0.0.1", cases=list(cases))
    (folder / "cases.json").write_text(cs.model_dump_json(indent=1), encoding="utf-8")
    return folder


def test_stage_without_a_browser_writes_rows_evidence_execution_and_report(tmp_path):
    run = _write_run(tmp_path / "run", [mk_case("C1"), mk_case("C2", assertions=[A(expected="Welcome back")]),
                                         mk_case("C3")])

    async def driver(h):
        h_ = h.recorder
        await h.call("browser_navigate", {"url": "http://127.0.0.1:9/brands"})
        h_.record_step(1, "done")
        for a in h.case.assertions:
            h_.record_check(a.id, "verified" if a.expected == "Have no brands." else "mismatch", observed="Have no brands.")
        h_.finish_case("done")

    res = ex.run_execute(run, base_url="http://127.0.0.1:9", only=["C1", "C2"],
                         mcp_options={"driver": driver, "tool_factory": fake_factory(), "progress": False})
    rows = {r["id"]: r for r in res["cases"]}
    assert rows["C1"]["verdict"] == "pass" and rows["C2"]["verdict"] == "fail_app_bug" and rows["C3"]["verdict"] == "skipped"
    execution = json.loads((run / "execution.json").read_text())
    assert execution["engine"] == "mcp" and execution["runner"]["engine"] == "mcp" and execution["runner"]["tool_calls"] >= 6
    row = next(c for c in execution["cases"] if c["id"] == "C2")
    assert row["engine"] == "mcp" and "spec" not in row and row["failed_asserts"][0]["id"] == "A1"
    for name in ("steps", "asserts", "console", "network", "page", "executor"):
        assert (run / row["evidence"][name]).is_file()
    assert (run / "artifacts" / "C2" / "calls" / "001-browser_navigate.json").is_file()
    assert not (run / "artifacts" / "_mcp").exists()  # the session folder (guard, secrets) is removed
    report = (run / "report.md").read_text()
    assert "AI executor on Playwright MCP" in report and "executor claims and calls" in report
    assert not (run / "specs").exists() and not (run / "playwright.config.ts").exists()  # no spec is ever written


def test_a_server_that_does_not_start_blocks_the_case_with_the_reason(tmp_path):
    run = _write_run(tmp_path / "run", [mk_case("C1")])

    async def broken(launch, recorder):
        raise RuntimeError("npx: command not found")

    res = ex.run_execute(run, base_url="http://127.0.0.1:9", mcp_options={"tool_factory": broken, "progress": False})
    row = res["cases"][0]
    assert row["verdict"] == "blocked" and "did not start" in row["reason"] and "npx" in row["reason"]


def test_a_driver_that_crashes_leaves_what_it_recorded_and_blocks_the_case(tmp_path):
    run = _write_run(tmp_path / "run", [mk_case("C1")])

    async def driver(h):
        await h.call("browser_navigate", {"url": "http://127.0.0.1:9/brands"})
        raise ValueError("model exploded")

    res = ex.run_execute(run, base_url="http://127.0.0.1:9",
                         mcp_options={"driver": driver, "tool_factory": fake_factory(), "progress": False})
    row = res["cases"][0]
    assert row["verdict"] == "blocked" and "model exploded" in row["reason"]


def test_decisions_still_apply_before_any_session_starts(tmp_path):
    cases = [mk_case("C1", writes_data=True), mk_case("C2", steps=[Step(action="fill", locator="x", data="{{data.nope}}")])]
    run = _write_run(tmp_path / "run", cases)

    async def never(launch, recorder):
        pytest.fail("no browser must start")

    res = ex.run_execute(run, base_url="http://127.0.0.1:9", mcp_options={"tool_factory": never, "progress": False})
    rows = {c["id"]: c for c in res["cases"]}
    assert rows["C1"]["verdict"] == rows["C2"]["verdict"] == "blocked"
    assert "allow-writes" in rows["C1"]["reason"] and "nope" in rows["C2"]["reason"]


async def _pass_driver(h):
    await h.call("browser_navigate", {"url": "http://127.0.0.1:9/brands"})
    h.recorder.record_step(1, "done")
    for a in h.case.assertions:
        h.recorder.record_check(a.id, "verified", observed="Have no brands.")
    h.recorder.finish_case("done")


def _opts(**kw):
    return {"driver": _pass_driver, "tool_factory": fake_factory(), "progress": False, **kw}


def test_only_keeps_the_last_verdict_of_unchanged_cases_and_inputs_record_what_ran(tmp_path):
    run = _write_run(tmp_path / "r", [mk_case("C1"), mk_case("C2")])
    ex.run_execute(run, base_url="http://127.0.0.1:9", mcp_options=_opts())
    doc = json.loads((run / "execution.json").read_text(encoding="utf-8"))
    assert doc["inputs"]["case_hashes"]["C1"] and doc["cases"][0]["case_hash"] == doc["inputs"]["case_hashes"]["C1"]
    assert doc["inputs"]["ui_map_probed"] is False
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", only=["C2"], mcp_options=_opts())
    rows = {c["id"]: c for c in res["cases"]}
    assert rows["C2"]["verdict"] == "pass" and rows["C1"]["verdict"] == "pass" and "not run again" in rows["C1"]["reason"]
    # a case that changed since is not carried: its old verdict describes another case
    cs = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    cs["cases"][0]["title"] = "changed"
    (run / "cases.json").write_text(json.dumps(cs), encoding="utf-8")
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", only=["C2"], mcp_options=_opts())
    assert {c["id"]: c["verdict"] for c in res["cases"]}["C1"] == "skipped"


def test_base_url_of_cases_json_is_cut_to_its_origin_and_non_local_hosts_are_refused(tmp_path):
    from src.execution.browser_session import ExecutionSafetyError

    async def never(launch, recorder):
        pytest.fail("a browser must not start")

    run = _write_run(tmp_path / "r", [mk_case("C1")])
    cs = json.loads((run / "cases.json").read_text(encoding="utf-8"))
    cs["base_url"] = "https://shop.example.com/some/page"
    (run / "cases.json").write_text(json.dumps(cs), encoding="utf-8")
    with pytest.raises(ExecutionSafetyError):
        ex.run_execute(run, mcp_options={"tool_factory": never, "progress": False})
    res = ex.run_execute(run, allow_hosts=["shop.example.com"], mcp_options=_opts())
    assert res["base_url"] == "https://shop.example.com"
    with pytest.raises(ex.ExecuteError):
        ex.run_execute(tmp_path / "empty", base_url="http://localhost")


def test_missing_data_blocks_and_is_listed_for_the_report(tmp_path):
    run = _write_run(tmp_path / "r", [mk_case("C1", steps=[Step(action="goto", url="/"), Step(action="fill", locator="page.locator('#q')", data="{{data.term}}")]),
                                      mk_case("C2")])
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", mcp_options=_opts())
    assert {c["id"]: c["verdict"] for c in res["cases"]} == {"C1": "blocked", "C2": "pass"}
    assert res["missing_data"] == {"data.term": ["C1"]}
    assert "| `data.term` | C1 |" in (run / "report.md").read_text(encoding="utf-8")


SECRET = "s3cr3t-Pa55!"


def _login_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("UNIT_SECRET", SECRET)
    td = tmp_path / "td.yaml"
    td.write_text("data:\n  user: bob\nsecrets:\n  pw: ${UNIT_SECRET}\nauth_profiles:\n  shop:\n    login_url: /login\n"
                  "    user: \"{{data.user}}\"\n    password: \"{{secret.pw}}\"\n    success_url_contains: /account\n", encoding="utf-8")
    return td, _write_run(tmp_path / "r", [mk_case("C1")])


def _fake_login(seen, *, ok=True, write_state=True, reason="the site rejected the login"):
    def runner(cmd, *, cwd, env, timeout):
        cfg_path, out_path = Path(cmd[2]), Path(cmd[3])
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        seen.update(cmd=cmd, cwd=cwd, env=env, cfg=cfg, cfg_text=cfg_path.read_text(encoding="utf-8"))
        if ok and write_state:
            Path(cfg["storage_state"]).write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
        out_path.write_text(json.dumps({"ok": ok, **({} if ok else {"reason": f"{reason} ({SECRET})"})}), encoding="utf-8")
        return ex.RunnerResult(0, f"log {SECRET}", "", False, 0.1)

    return runner


def test_the_login_is_a_fixed_script_that_gets_the_secret_by_environment_only(tmp_path, monkeypatch):
    td, run = _login_setup(tmp_path, monkeypatch)
    seen: dict = {}
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", test_data=td, auth="shop", runner=_fake_login(seen), mcp_options=_opts())
    assert res["login"]["status"] == "ok" and res["cases"][0]["verdict"] == "pass"
    assert seen["cmd"][:2] == ["node", "login.mjs"]
    assert seen["env"]["TESTGEN_SECRET_PW"] == SECRET  # the child gets it ...
    assert SECRET not in seen["cfg_text"] and seen["cfg"]["password"] == {"env": "TESTGEN_SECRET_PW"}  # ... the config only the name
    assert not list(run.rglob("*.ts")) and not (run / "specs").exists()  # nothing generated: no setup test either
    assert [str(p) for p in run.rglob("*") if p.is_file() and SECRET in p.read_text(encoding="utf-8", errors="replace")] == []


def test_a_failed_login_blocks_every_case_with_a_redacted_reason_and_leaves_no_session(tmp_path, monkeypatch):
    td, run = _login_setup(tmp_path, monkeypatch)

    async def never(launch, recorder):
        pytest.fail("a case must not start when the login failed")

    res = ex.run_execute(run, base_url="http://127.0.0.1:9", test_data=td, auth="shop", runner=_fake_login({}, ok=False),
                         mcp_options={"tool_factory": never, "progress": False})
    row = json.loads((run / "execution.json").read_text(encoding="utf-8"))["cases"][0]
    assert res["login"]["status"] == "failed" and row["verdict"] == "blocked" and row["blocked_kind"] == "login"
    assert SECRET not in row["reason"] and "rejected" in row["reason"]
    assert not (run / "artifacts" / "_auth" / "storage_state.json").exists()
    # a script that says ok but saved nothing, a script that crashed, and one that never started are failures too
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", test_data=td, auth="shop", fresh_login=True,
                         runner=_fake_login({}, write_state=False), mcp_options={"tool_factory": never, "progress": False})
    assert res["login"]["status"] == "failed" and "did not save a session" in res["login"]["reason"]
    res = ex.run_execute(run, base_url="http://127.0.0.1:9", test_data=td, auth="shop", fresh_login=True,
                         runner=lambda *a, **k: ex.RunnerResult(1, "", f"boom {SECRET}", False, 0.1), mcp_options={"tool_factory": never, "progress": False})
    assert res["login"]["status"] == "failed" and "boom" in res["login"]["reason"] and SECRET not in res["login"]["reason"]

    def raising(*a, **k):
        raise OSError("node missing")

    res = ex.run_execute(run, base_url="http://127.0.0.1:9", test_data=td, auth="shop", fresh_login=True, runner=raising,
                         mcp_options={"tool_factory": never, "progress": False})
    assert "node missing" in res["login"]["reason"]


def test_there_is_no_spec_generator_no_spec_engine_and_no_spec_files(tmp_path):
    import importlib.util
    import inspect

    assert importlib.util.find_spec("src.qa_gen.agentic.spec_gen") is None
    assert not hasattr(ex, "pick_engine") and not hasattr(ex, "parse_playwright_report") and not hasattr(ex, "classify")
    assert {"engine", "specs_only"}.isdisjoint(inspect.signature(ex.run_execute).parameters)
    run = _write_run(tmp_path / "r", [mk_case("C1")])
    ex.run_execute(run, base_url="http://127.0.0.1:9", mcp_options=_opts())
    assert not (run / "specs").exists() and not (run / "playwright.config.ts").exists() and not list(run.rglob("*.spec.ts"))


# ----------------------------------------------------------------------------------------------------------------------
# end to end: the real Playwright MCP server and a real browser, a scripted driver instead of the model
# ----------------------------------------------------------------------------------------------------------------------
def _mcp_ready():
    if not shutil.which("npx"):
        return False, "npx is not installed"
    cache = Path.home() / ".cache" / "ms-playwright"
    if not any(cache.glob("chromium*")):
        return False, "no Chromium in ~/.cache/ms-playwright"
    try:
        out = subprocess.run(["npx", "-y", f"@playwright/mcp@{mx.PLAYWRIGHT_MCP_VERSION}", "--version"], capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"@playwright/mcp cannot run: {exc}"
    return (out.returncode == 0, out.stderr[-200:])


def _site():
    spec = importlib.util.spec_from_file_location("testgen_fixture_site_mcp", FIXTURE / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ref_of(snapshot, role, name):
    m = re.search(rf'- {role} "{re.escape(name)}"[^\n]*\[ref=(\w+)\]', snapshot or "")
    assert m, f"no {role} {name!r} in the snapshot"
    return m.group(1)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    ok, why = _mcp_ready()
    if not ok:
        pytest.skip(f"Playwright MCP not available: {why}")
    mod = _site()
    site, _t = mod.serve(SECRET)
    base = tmp_path_factory.mktemp("mcp-e2e")
    mp = pytest.MonkeyPatch()
    mp.setenv("FAKE_ENV", SECRET)
    from src.qa_gen.agentic import exec_data as ed

    mp.setattr(ed, "load_exec_settings", lambda project_id, path=None: ed.ExecSettings(
        timeouts={"action_ms": 4000, "expect_ms": 3000, "test_ms": 30000, "login_ms": 8000}))
    td = base / "td.yaml"
    td.write_text("data:\n  shop_user: tester\nsecrets:\n  shop_password: ${FAKE_ENV}\nauth_profiles:\n  shop:\n    login_url: /login\n"
                  "    user: \"{{data.shop_user}}\"\n    password: \"{{secret.shop_password}}\"\n    success_url_contains: /account\n"
                  "    failure_visible: \"page.locator('#login-error')\"\n", encoding="utf-8")
    try:
        yield SimpleNamespace(site=site, base=base, td=td)
    finally:
        site.shutdown()
        mp.undo()


def run_live(live, tmp_path, drivers, only, **kw):
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    shutil.copy(FIXTURE / "cases.json", run / "cases.json")

    async def driver(h):
        await drivers[h.case.id](h, live.site.url)

    res = ex.run_execute(run, base_url=live.site.url, only=only, mcp_options={"driver": driver, "progress": False}, **kw)
    return run, {c["id"]: c for c in json.loads((run / "execution.json").read_text())["cases"]}, res


async def open_search_and_type(h, base, term):
    r = h.recorder
    await h.call("browser_navigate", {"url": base + "/"})
    r.record_step(1, "done")
    await h.call("browser_click", {"element": "Open search", "target": ref_of(r.last_snapshot, "button", "Open search")})
    r.record_step(2, "done")
    await h.call("browser_type", {"element": "Search", "target": ref_of(r.last_snapshot, "textbox", "Search"), "text": term})
    r.record_step(3, "done")
    await h.call("browser_click", {"element": "Search button", "target": ref_of(r.last_snapshot, "button", "Search")})
    r.record_step(4, "done")


def test_live_a_correct_case_passes_with_full_evidence(live, tmp_path):
    async def c2(h, base):
        await open_search_and_type(h, base, "ab")
        h.recorder.record_check("A1", "verified")
        h.recorder.finish_case("ok")

    run, rows, _ = run_live(live, tmp_path, {"C2": c2}, ["C2"])
    row = rows["C2"]
    assert row["verdict"] == "pass", row["reason"]
    assert row["tool_calls"] >= 7 and row["asserts"][0]["basis"] == "code"
    assert (run / row["evidence"]["screenshot"]).stat().st_size > 1000
    calls = sorted((run / "artifacts" / "C2" / "calls").glob("*.json"))
    first = json.loads(calls[0].read_text())
    assert first["tool"] == "browser_navigate" and "heading" in first["snapshot"] and first["network"]
    assert any("Minimum length is 3" in (json.loads(c.read_text()).get("snapshot") or "") for c in calls)


def test_live_the_planted_bug_is_a_code_confirmed_app_bug_and_a_false_pass_claim_is_not_a_pass(live, tmp_path):
    async def honest(h, base):
        await h.call("browser_navigate", {"url": base + "/search?q=alp"})
        h.recorder.record_step(1, "done")
        h.recorder.record_check("A1", "mismatch", observed="4 results")
        h.recorder.finish_case("count label is 4")

    run, rows, _ = run_live(live, tmp_path, {"C5": honest}, ["C5"])
    assert rows["C5"]["verdict"] == "fail_app_bug" and rows["C5"]["confidence"] == "high"
    assert rows["C5"]["failed_asserts"][0]["expected"] == "3 results" and rows["C5"]["failed_asserts"][0]["basis"] == "code"

    async def liar(h, base):
        await h.call("browser_navigate", {"url": base + "/search?q=alp"})
        h.recorder.record_step(1, "done")
        h.recorder.record_check("A1", "verified")
        h.recorder.finish_case("all good")

    _run, rows, _ = run_live(live, tmp_path, {"C5": liar}, ["C5"])
    assert rows["C5"]["verdict"] == "fail_needs_review" and "not backed" in rows["C5"]["reason"]


def test_live_a_500_page_is_an_app_bug_from_the_network_evidence(live, tmp_path):
    async def boom(h, base):
        await h.call("browser_navigate", {"url": base + "/boom"})
        h.recorder.record_step(1, "done")
        snap = h.recorder.last_snapshot
        assert "Server error" in snap
        h.recorder.record_check("A1", "mismatch", quote='heading "Server error"', observed="the 500 error page")
        h.recorder.finish_case("500")

    _run, rows, _ = run_live(live, tmp_path, {"C6": boom}, ["C6"])
    assert rows["C6"]["verdict"] == "fail_app_bug" and "500" in rows["C6"]["reason"]


def test_live_the_guard_blocks_other_hosts_and_writes_and_a_destructive_click_is_refused(live, tmp_path):
    async def other_host(h, base):
        await h.call("browser_navigate", {"url": base + "/"})
        h.recorder.record_step(1, "done")
        res = await h.call("browser_navigate", {"url": "https://example.org/"})
        assert "BLOCKED_BY_CLIENT" in json.dumps(res)
        h.recorder.record_step(2, "failed", note="blocked")
        h.recorder.finish_case("x")

    async def delete(h, base):
        await h.call("browser_navigate", {"url": base + "/"})
        h.recorder.record_step(1, "done")
        res = await h.call("browser_click", {"element": "Delete account", "target": ref_of(h.recorder.last_snapshot, "button", "Delete account")})
        assert "REFUSED" in json.dumps(res)
        h.recorder.record_step(2, "blocked", note="refused")
        h.recorder.record_check("A1", "not_observable")
        h.recorder.finish_case("refused")

    _run, rows, _ = run_live(live, tmp_path, {"C7": other_host, "C11": delete}, ["C7", "C11"])
    assert rows["C11"]["verdict"] == "blocked" and rows["C11"]["blocked_kind"] == "destructive" and "Delete" in rows["C11"]["reason"].title()
    assert rows["C7"]["verdict"] in ("blocked", "fail_needs_review")  # the step was a click on a missing element in the fixture
    net = json.loads((_run / "artifacts" / "C11" / "network.json").read_text())
    assert isinstance(net, list)


def test_live_a_secret_is_typed_by_name_and_never_written_anywhere(live, tmp_path):
    async def sign_in(h, base):
        r = h.recorder
        await h.call("browser_navigate", {"url": base + "/login"})
        r.record_step(1, "done")
        await h.call("browser_type", {"element": "User", "target": ref_of(r.last_snapshot, "textbox", "User"), "text": "tester"})
        r.record_step(2, "done")
        res = await h.call("browser_type", {"element": "Password", "target": ref_of(r.last_snapshot, "textbox", "Password"), "text": "shop_password"})
        assert SECRET not in json.dumps(res)
        r.record_step(3, "done")
        await h.call("browser_click", {"element": "Sign in", "target": ref_of(r.last_snapshot, "button", "Sign in")})
        r.record_step(4, "done")
        r.record_check("A1", "verified")
        r.record_check("A2", "verified")
        r.finish_case("signed in")

    run, rows, _ = run_live(live, tmp_path, {"C16": sign_in}, ["C16"], test_data=live.td)
    assert rows["C16"]["verdict"] == "pass", rows["C16"]["reason"]
    leaks = []
    for p in run.rglob("*"):
        if p.is_file() and not p.is_symlink() and "node_modules" not in p.parts and SECRET.encode() in p.read_bytes():
            leaks.append(str(p.relative_to(run)))
    assert leaks == []
    assert not list(run.rglob("secrets.env"))


def test_live_login_profile_signs_in_once_and_each_case_starts_signed_in(live, tmp_path):
    async def account(h, base):
        r = h.recorder
        await h.call("browser_navigate", {"url": base + "/account"})
        r.record_step(1, "done")
        r.record_check("A1", "verified")
        r.finish_case("greeted")

    run, rows, res = run_live(live, tmp_path, {"C15": account}, ["C15"], test_data=live.td, auth="shop")
    assert res["login"]["status"] == "ok" and rows["C15"]["verdict"] == "pass", rows["C15"]["reason"]
    assert (run / "artifacts" / "_auth" / "storage_state.json").is_file()
    # a case that needs the login but the login is wrong: blocked, no browser started for it
    live.site.password = "something-else"
    run2 = tmp_path / "run2"
    run2.mkdir()
    shutil.copy(FIXTURE / "cases.json", run2 / "cases.json")

    async def never(launch, recorder):
        pytest.fail("a case must not start when the login failed")

    res2 = ex.run_execute(run2, base_url=live.site.url, only=["C15"], test_data=live.td, auth="shop",
                          mcp_options={"tool_factory": never, "progress": False})
    live.site.password = SECRET
    assert res2["login"]["status"] == "failed" and res2["cases"][14]["verdict"] == "blocked"
    assert res2["cases"][14]["reason"].startswith("login failed (")


def test_live_each_case_gets_a_fresh_browser_session(live, tmp_path):
    seen = {}

    async def first(h, base):
        r = h.recorder
        await h.call("browser_navigate", {"url": base + "/login"})
        r.record_step(1, "done")
        await h.call("browser_type", {"element": "User", "target": ref_of(r.last_snapshot, "textbox", "User"), "text": "tester"})
        seen["C1"] = r.last_snapshot
        r.finish_case("x")

    async def second(h, base):
        r = h.recorder
        await h.call("browser_navigate", {"url": base + "/login"})
        seen["C2"] = r.last_snapshot
        r.finish_case("x")

    run_live(live, tmp_path, {"C1": first, "C2": second}, ["C1", "C2"])
    assert 'textbox "User"' in seen["C2"] and "tester" not in seen["C2"]


def test_the_harness_refuses_calls_that_can_never_help_a_user_facing_case(tmp_path):
    rec = SimpleNamespace(calls=[])
    assert mx.unproductive_call("browser_navigate", {"url": "view-source:https://shop.test/"}, rec)[1] == "non_page_navigation"
    assert mx.unproductive_call("browser_navigate", {"url": "https://shop.test/"}, rec) is None
    assert mx.unproductive_call("browser_find", {"text": "close-nav-button"}, rec)[1] == "class_name_search"
    assert mx.unproductive_call("browser_find", {"text": "sidebar-menu"}, rec)[1] == "class_name_search"
    assert mx.unproductive_call("browser_find", {"text": "Contact Us"}, rec) is None
    assert mx.unproductive_call("browser_find", {"text": "sidebar"}, rec) is None
    rec.calls = [SimpleNamespace(tool="browser_find") for _ in range(mx.FIND_LIMIT)]
    assert mx.unproductive_call("browser_find", {"text": "menu"}, rec)[1] == "find_limit"
    assert mx.unproductive_call("browser_click", {"target": "e5"}, rec) is None


def test_the_case_prompt_tells_the_agent_to_find_elements_by_role_and_visible_name():
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="click", target="the Menu button in the header")])
    text, _ = mx.case_prompt(case, base_url="https://shop.test", data={}, unique="u", run_id="r", targets={}, writes_allowed=False)
    assert "role and its visible name" in text and "mobile and a desktop copy" in text


# ----------------------------------------------------------------------------------------------------------------------
# the preamble: site context and rules stated once, in front of every case, not repeated inside each one
# ----------------------------------------------------------------------------------------------------------------------
def test_global_preamble_is_empty_with_no_site_context_configured():
    settings = SimpleNamespace(site_description=None, scope_rules=[], known_issues=[])
    assert mx.global_preamble(settings) == ""


def test_task_preamble_is_the_text_before_the_first_numbered_section():
    task = ("Kinsey's homepage checklist.\n\nScope rules:\n- Desktop only.\n\n"
           "1. Homepage Rendering and Layout\nPage loads without errors.\n\n2. Header\nSearch works.")
    assert mx.task_preamble(task) == "Kinsey's homepage checklist.\n\nScope rules:\n- Desktop only."


def test_task_preamble_is_empty_with_no_numbered_section_or_no_task():
    assert mx.task_preamble("just check the homepage loads") == ""
    assert mx.task_preamble(None) == ""
    assert mx.task_preamble("") == ""
    assert mx.task_preamble("1. Homepage Rendering\nPage loads.") == ""  # nothing before the first section


def test_task_preamble_is_cut_past_its_character_limit():
    long_intro = "x" * (mx.TASK_PREAMBLE_CHARS + 500)
    task = long_intro + "\n\n1. Section One\ndetail"
    out = mx.task_preamble(task)
    assert out.startswith("x" * 100) and "cut here" in out and len(out) < len(long_intro)


def test_global_preamble_puts_the_task_intro_first_then_the_configured_sections():
    task = "About this site: a dealer storefront.\n\n1. Homepage\ndetail"
    settings = SimpleNamespace(site_description="A dealer storefront (configured).", scope_rules=["Desktop only."],
                               known_issues=["No JSON-LD."])
    text = mx.global_preamble(settings, task=task)
    assert text.index("About this site and its rules (from the task)") < text.index("## About this site\n")
    assert text.index("## About this site\n") < text.index("## Scope rules")
    assert "a dealer storefront." in text and "A dealer storefront (configured)." in text


def test_global_preamble_uses_only_the_task_intro_when_settings_give_nothing():
    task = "Scope: desktop only.\n\n1. Homepage\ndetail"
    settings = SimpleNamespace(site_description=None, scope_rules=[], known_issues=[])
    text = mx.global_preamble(settings, task=task)
    assert "Scope: desktop only." in text and "## Severity, when you note a defect" in text
    assert "## About this site\n" not in text and "## Scope rules for every case" not in text


def test_global_preamble_renders_the_configured_sections_and_the_fixed_severity_rubric():
    settings = SimpleNamespace(site_description="A dealer storefront. Guests see no prices.",
                               scope_rules=["Desktop only.", "Do not log in."],
                               known_issues=["No Product JSON-LD structured data."])
    text = mx.global_preamble(settings)
    assert "## About this site" in text and "A dealer storefront. Guests see no prices." in text
    assert "## Scope rules for every case" in text and "- Desktop only." in text and "- Do not log in." in text
    assert ('## Known issues (report these as "known issue", not as a new finding, unless they got worse)' in text
           and "- No Product JSON-LD structured data." in text)
    assert "## Severity, when you note a defect" in text and "critical: blocks a core action" in text


def test_global_preamble_omits_a_section_whose_setting_is_not_given():
    settings = SimpleNamespace(site_description=None, scope_rules=["Desktop only."], known_issues=[])
    text = mx.global_preamble(settings)
    assert "## About this site" not in text and "## Known issues" not in text
    assert "## Scope rules for every case" in text and "## Severity, when you note a defect" in text


def test_the_case_prompt_puts_the_preamble_in_front_once():
    case = mk_case(steps=[Step(action="goto", url="/")])
    text, _ = mx.case_prompt(case, base_url="https://shop.test", data={}, unique="u", run_id="r", targets={}, writes_allowed=False,
                             preamble="## About this site\nA dealer storefront.")
    assert text.startswith("## About this site\nA dealer storefront.\n\n# Case")
    assert text.count("## About this site") == 1
    no_preamble, _ = mx.case_prompt(case, base_url="https://shop.test", data={}, unique="u", run_id="r", targets={}, writes_allowed=False)
    assert no_preamble.startswith("# Case")


# ----------------------------------------------------------------------------------------------------------------------
# visible / hidden: code reads the element's real state (the snapshot lists an off-screen panel like an open one)
# ----------------------------------------------------------------------------------------------------------------------
def _state_result(shown, why):
    return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps({"shown": shown, "why": why})).replace('\\"', '"')[1:-1]
                         .replace('"{', "{").replace('}"', "}")}], "isError": False}


def _recorder_with_state(tmp_path, kind, shown, why="on screen"):
    case = mk_case(steps=[Step(action="goto", url="/")], assertions=[A(kind=kind, expected=None)])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})

    async def evaluate(*, args, tool_context=None):
        assert args["target"] == "e62" and "getBoundingClientRect" in args["function"]
        return _state_result(shown, why)

    async def wait_for(*, args, tool_context=None):
        return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    r.raw["browser_evaluate"], r.raw["browser_wait_for"] = evaluate, wait_for
    return r


def test_the_harness_reads_the_state_of_the_element_a_visible_claim_points_at(tmp_path):
    r = _recorder_with_state(tmp_path, "visible", True)
    out = r.record_check("A1", "verified", 1, quote='generic [ref=e62]', ref="e62")
    assert out["ok"] and "warning" not in out
    state = asyncio.run(r.read_state("A1"))
    assert state == {"shown": True, "why": "on screen", "ref": "e62"}
    row = me.evaluate_check(r.case.assertions[0], r.check_claims["A1"], r.calls)
    assert (row["status"], row["basis"]) == ("verified", "dom")


def test_a_ref_in_the_quote_is_enough_and_a_claim_without_a_ref_is_told_to_give_one(tmp_path):
    r = _recorder_with_state(tmp_path, "visible", True)
    assert "warning" in r.record_check("A1", "verified", 1, quote="the panel")
    assert asyncio.run(r.read_state("A1")) is None  # no ref: nothing to read
    r.record_check("A1", "verified", 1, quote="generic [ref=e62]")
    assert asyncio.run(r.read_state("A1"))["shown"] is True


def test_an_off_screen_panel_is_not_visible_whatever_the_snapshot_lists(tmp_path):
    # the executor says "verified: visible", the panel is parked at right:-475px: code says no, a person checks
    r = _recorder_with_state(tmp_path, "visible", False, "off-screen (x 1280..1755 in a 1280px window)")
    r.record_check("A1", "verified", 1, ref="e62")
    asyncio.run(r.read_state("A1"))
    row = me.evaluate_check(r.case.assertions[0], r.check_claims["A1"], r.calls)
    assert row["status"] == "unverified" and row["code_says"] == "mismatch" and "off-screen" in row["error"]
    # an honest mismatch is confirmed by the page itself (a bug the person reproduces), a hidden check on it holds
    r.record_check("A1", "mismatch", 1, ref="e62", observed="still off-screen")
    asyncio.run(r.read_state("A1"))
    row = me.evaluate_check(r.case.assertions[0], r.check_claims["A1"], r.calls)
    assert (row["status"], row["basis"], row["ok"]) == ("mismatch", "dom", False)
    v = verdict(r.case, {1: {"status": "done", "call": 1}}, {"A1": r.check_claims["A1"]}, r.calls)
    assert v["verdict"] == "fail_app_bug" and v["confidence"] == "medium"


def test_a_hidden_check_is_decided_by_the_state_and_a_negated_visible_check_too(tmp_path):
    r = _recorder_with_state(tmp_path, "hidden", False, "off-screen (x 1280..1755 in a 1280px window)")
    r.record_check("A1", "verified", 1, ref="e62")
    asyncio.run(r.read_state("A1"))
    assert me.evaluate_check(r.case.assertions[0], r.check_claims["A1"], r.calls)["status"] == "verified"
    r2 = _recorder_with_state(tmp_path / "b", "hidden", True)
    r2.record_check("A1", "verified", 1, ref="e62")
    asyncio.run(r2.read_state("A1"))
    assert me.evaluate_check(r2.case.assertions[0], r2.check_claims["A1"], r2.calls)["status"] == "unverified"


def test_the_state_script_is_a_harness_tool_the_agent_never_gets():
    assert "browser_evaluate" in mx.HARNESS_TOOLS and "browser_evaluate" not in mx.ALLOWED_TOOLS
    assert "getComputedStyle" in mx.STATE_JS and "innerWidth" in mx.STATE_JS
    # a fixed button parked below the window (`bottom:-100px`) is hidden; checked in a real browser, see the run of 2026-12-15
    assert "innerHeight" in mx.STATE_JS and "'fixed'" in mx.STATE_JS


# ---- found on the real Playwright MCP (sidebar run): the state comes back twice-encoded, quotes get flattened ----
REAL_RESULT = '### Result\n"{\\"shown\\":false,\\"why\\":\\"off-screen (x 1280..1755 in a 1280px window)\\"}"\n### Ran Playwright code\n```js\nawait page.locator(\'div\').evaluate(\'(el) => {}\');\n```'
NESTED = ('- button [active] [ref=e60] [cursor=pointer]:\n  - img "Menu" [ref=e61]\n- generic [ref=e62]:\n'
          '  - button [ref=e63] [cursor=pointer]:\n    - generic [aria-hidden] [ref=e64]: \n  - heading "Contact Us" [level=4] [ref=e66]')


def test_the_state_the_mcp_returns_is_read_through_its_json_string_layers():
    assert mx.parse_state(REAL_RESULT) == {"shown": False, "why": "off-screen (x 1280..1755 in a 1280px window)"}
    assert mx.parse_state('### Result\n{"shown":true,"why":"on screen"}\n')["shown"] is True
    assert mx.parse_state("### Error\nboom") is None and mx.parse_state("### Result\n\"nope\"") is None


def test_a_snapshot_excerpt_copied_onto_one_line_still_counts_as_quoted():
    assert me.quote_in(NESTED, 'button [active] [ref=e60] [cursor=pointer]: img "Menu" [ref=e61]')
    assert me.quote_in(NESTED, 'button [ref=e63] [cursor=pointer]: generic [aria-hidden] [ref=e64]: ')
    assert not me.quote_in(NESTED, 'button "Menu" [ref=e60]')  # words that are not on the page still fail


def test_code_reads_whether_an_element_has_a_name_from_its_block_of_the_snapshot():
    assert me.named_in_snapshot(NESTED, "e60") is True  # the img inside names the button
    assert me.named_in_snapshot(NESTED, "e63") is False  # only an aria-hidden icon
    assert me.named_in_snapshot(NESTED, "e999") is None


def test_has_a_name_and_has_none_checks_are_decided_by_code(tmp_path):
    for ref, negate, said, want in (("e60", False, "verified", "verified"), ("e63", True, "verified", "verified"),
                                    ("e63", False, "verified", "unverified"), ("e60", True, "mismatch", "mismatch")):
        a = Assertion(id="A1", kind="accessible_name", target="T1", negate=negate, says="x")
        call = me.CallRecord(n=1, tool="browser_snapshot", snapshot=NESTED, text="x")
        row = me.evaluate_check(a, {"assertion": "A1", "status": said, "call": 1, "quote": "not on the page", "ref": ref}, [call])
        assert row["status"] == want, (ref, negate, said, row)


def test_the_executor_is_told_the_element_in_the_probes_words_not_a_class_name():
    t = {"name": "nav-toggle button", "kind": "button", "live": {"described": 'button named "Menu"'}}
    assert mx.target_words(t) == 'button named "Menu"'
    assert mx.target_words({"name": "Add to cart button"}) == "Add to cart button"
    step = SimpleNamespace(target="T2")
    assert mx._target_hint(step, {"T2": t}) == 'the button named "Menu"'


def test_a_plain_css_locator_becomes_a_selector_and_anything_else_does_not():
    assert mx.css_of("page.locator('div.header').locator('div.sidebar-menu')") == "div.header div.sidebar-menu"
    assert mx.css_of("page.getByRole('button', { name: 'Menu' })") is None
    assert mx.css_of("page.locator('a:has-text(\"x\")')") is None


def test_checks_recorded_after_all_the_steps_are_judged_by_the_page_as_it_was_at_the_call_they_cite(tmp_path):
    # seen live: open the sidebar (call 2), close it (call 4), then record "visible after the open" -> the page now says hidden.
    # The reading taken right after each action says what the agent looked at.
    loc = "page.locator('div.h').locator('div.sidebar-menu')"
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="click", target="the Menu button")],
                   assertions=[A(kind="visible", locator=loc, expected=None, after_step=2),
                               A(id="A2", kind="hidden", locator=loc, expected=None, after_step=3)])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    shown_now = {"v": False}

    async def evaluate(*, args, tool_context=None):
        assert "target" not in args and "div.h div.sidebar-menu" in args["function"]
        st = {"shown": shown_now["v"], "why": "on screen" if shown_now["v"] else "off-screen"}
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps({"div.h div.sidebar-menu": st}))}]}

    r.raw["browser_evaluate"] = evaluate

    async def act(tool, shown):
        shown_now["v"] = shown
        rec = r.add_call(tool, {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
        await r.sample_states(rec)

    async def scenario():
        await act("browser_navigate", False)  # call 1
        await act("browser_click", True)  # call 2: the sidebar slides in
        await act("browser_click", False)  # call 3: closed again
        r.record_check("A1", "verified", 2)  # cites the click that opened it, recorded last, no ref
        r.record_check("A2", "verified", 3)
        return await r.read_state("A1"), await r.read_state("A2")

    a1, a2 = asyncio.run(scenario())
    assert a1["shown"] is True and a2["shown"] is False and "call #2" in a1["taken"]
    rows = [me.evaluate_check(a, r.check_claims[a.id], r.calls) for a in case.assertions]
    assert [(x["status"], x["basis"]) for x in rows] == [("verified", "dom"), ("verified", "dom")]


def test_the_prompt_lists_the_elements_in_the_probes_words_including_the_icon_only_control():
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="click", target="the close (X) button in the sidebar panel")],
                   assertions=[A(kind="visible", target="T1", expected=None)])
    case.trace.ui_target_ids = ["T1", "T3"]
    targets = {"T1": {"name": "sidebar-menu element", "live": {"described": 'container that contains the text "Contact Us"', "hidden_by": "off-screen"}},
               "T3": {"name": "close-nav-button", "live": {"described": 'button with no visible name or text (probably an icon only), inside the part headed "Contact Us"'}}}
    text, _ = mx.case_prompt(case, base_url="https://x.test", data={}, unique="u", run_id="r", targets=targets, writes_allowed=False)
    assert "icon only" in text and 'contains the text "Contact Us"' in text and "off-screen until something opens it" in text
    assert "close-nav-button" not in text and "sidebar-menu" not in text


def test_a_wait_step_that_timed_out_does_not_fail_a_case_whose_checks_were_all_read_and_held():
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="wait_for", target="the panel")], assertions=[A(kind="hidden", expected=None)])
    steps = [{"i": 1, "action": "goto", "status": "done", "ok": True},
             {"i": 2, "action": "wait_for", "status": "failed", "ok": False, "error": "TimeoutError: getByText('Contact Us') to be hidden"}]
    held = [{"id": "A1", "kind": "hidden", "status": "verified", "ok": True, "basis": "dom"}]
    v = me.classify(case, steps, held, [me.CallRecord(n=1, tool="browser_navigate", snapshot="- x")], finished=True)
    assert v["verdict"] == "pass" and any("wait_for" in h for h in v["hints"])
    # a failed click is still a failure, and so is a wait whose checks did not hold
    click = [dict(steps[0]), {"i": 2, "action": "click", "status": "failed", "ok": False, "error": "no such element"}]
    assert me.classify(case, click, held, [me.CallRecord(n=1, tool="browser_navigate", snapshot="- x")], finished=True)["verdict"] == "fail_needs_review"
    bad = [{"id": "A1", "kind": "hidden", "status": "unverified", "ok": None}]
    assert me.classify(case, steps, bad, [me.CallRecord(n=1, tool="browser_navigate", snapshot="- x")], finished=True)["verdict"] == "fail_needs_review"


def _setting_case(tmp_path, live_t1, dep=True, when=None):
    import json
    from types import SimpleNamespace as NS
    ui = {"targets": [{"id": "T1", "name": "cookie notice banner", "live": live_t1, "shown_when": when or []}, {"id": "T2", "name": "allow button", "live": live_t1, "shown_when": when or []}],
          "validation": {"config_dependent": ([{"target": t, "defaults": [{"setting": "web/cookie/cookie_restriction", "default": "1"}]}
                                                for t in ("T1", "T2")] if dep else [])}}
    (tmp_path / "ui_map.json").write_text(json.dumps(ui))
    return NS(steps=[NS(target=None), NS(target="T1")], assertions=[NS(target="T1"), NS(target="T2")])


def test_a_case_whose_elements_a_setting_decides_is_blocked_when_the_probe_found_none_of_them(tmp_path):
    absent = {"count": 0, "visible": False, "matches_nothing": True}
    why = mx.setting_off_reason(_setting_case(tmp_path, absent), tmp_path)
    assert "web/cookie/cookie_restriction" in why and "appears not to hold" in why and "cookie notice banner" in why
    # the probe saw the element, or no setting decides it: the case runs
    assert mx.setting_off_reason(_setting_case(tmp_path, {"count": 1, "visible": True}), tmp_path) is None
    assert mx.setting_off_reason(_setting_case(tmp_path, absent, dep=False), tmp_path) is None  # nothing decides it: a wrong locator
    # the code's own condition counts too, when no admin setting was found for it
    why = mx.setting_off_reason(_setting_case(tmp_path, absent, dep=False, when=["if $this->helper(Cookie::class)->isCookieRestrictionModeEnabled()"]), tmp_path)
    assert "isCookieRestrictionModeEnabled" in why and "cookie notice banner" in why
    assert mx.setting_off_reason(_setting_case(tmp_path, {}), tmp_path) is None  # not probed: no evidence


# ----------------------------------------------------------------------------------------------------------------------
# what the model is given, and a text wait that stops at a hidden copy
# ----------------------------------------------------------------------------------------------------------------------
def test_the_model_gets_no_screenshot_console_or_network_tool_but_the_harness_keeps_them(tmp_path, monkeypatch):
    from google.adk.tools.mcp_tool import McpToolset

    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    names = ["browser_navigate", "browser_snapshot", "browser_take_screenshot", "browser_console_messages", "browser_network_requests",
             "browser_evaluate"]

    async def fake_get_tools(self, readonly_context=None):
        return [FakeTool(n, lambda a: {"content": [{"type": "text", "text": "ok"}]}) for n in names]

    monkeypatch.setattr(McpToolset, "get_tools", fake_get_tools)
    ts = object.__new__(mx.recording_toolset_class())
    ts._recorder = r
    given = [t.name for t in asyncio.run(ts.get_tools())]
    assert given == ["browser_navigate", "browser_snapshot"]
    assert set(r.hidden_tools) == set(mx.EVIDENCE_TOOLS)  # the harness still collects them after the case


def _wait_recorder(tmp_path, wait_error, visible):
    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    seen = {"js": []}

    def wait_for(a):
        return {"content": [{"type": "text", "text": "### Error\nTimeoutError: waiting for getByText('Close').first() to be visible\n"
                                                      "23 x locator resolved to hidden <a class=\"closed-login\">Close</a>"}], "isError": True}

    def evaluate(a):
        seen["js"].append(a["function"])
        return {"content": [{"type": "text", "text": "### Result\n\"%s\"\n" % ("yes" if visible else "no")}], "isError": False}

    def snapshot(a):
        return {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/\n### Snapshot r2\n```yaml\n- link \"Close\" [ref=e9]\n```"}],
                "isError": False}

    tools = {n: mx.wrap_tool(FakeTool(n, h), r) for n, h in (("browser_wait_for", wait_for), ("browser_evaluate", evaluate),
                                                              ("browser_snapshot", snapshot))}
    return r, tools, seen


def test_a_text_wait_that_stopped_at_a_hidden_copy_succeeds_when_another_copy_is_visible(tmp_path):
    r, tools, seen = _wait_recorder(tmp_path, True, visible=True)
    out = asyncio.run(tools["browser_wait_for"].run_async(args={"text": "Close"}, tool_context=None))
    text = out["content"][0]["text"]
    assert not out["isError"] and "visible copy" in text and "ref=e9" in text
    assert r.calls[-1].tool == "browser_wait_for" and r.calls[-1].ok  # recorded as the call the agent made, now answered
    assert "'close'" in seen["js"][0] or '"close"' in seen["js"][0]  # the text is matched without case, as the plain wait does


def test_a_text_wait_stays_a_failure_when_no_copy_of_the_text_is_visible(tmp_path, monkeypatch):
    monkeypatch.setattr(mx, "WAIT_VISIBLE_SECONDS", 0.0)
    r, tools, _ = _wait_recorder(tmp_path, True, visible=False)
    out = asyncio.run(tools["browser_wait_for"].run_async(args={"text": "Close"}, tool_context=None))
    assert out["isError"] and not r.calls[-1].ok


def _act_recorder(tmp_path, click):
    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    r.ui_targets = {
        "T3": {"id": "T3", "kind": "button", "name": "header account button", "locator": "page.locator('div.header-placeholder').locator('button.toogle-login')",
               "live": {"count": 2}},
        "T4": {"id": "T4", "kind": "link", "name": "Close link", "locator": "page.locator('a.closed-login')", "live": {"count": 2}},
    }
    return r, {"browser_click": mx.wrap_tool(FakeTool("browser_click", click), r)}


HIDDEN_COPY = {"content": [{"type": "text", "text": "### Error\nTimeoutError: waiting for locator('aria-ref=e62')\n- locator resolved to <button class=\"close-nav-button\">\n"
                                                    "2 x element is outside of the viewport"}], "isError": True}
OK_CLICK = {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/\n### Snapshot r2\n```yaml\n- generic [ref=e1]\n```"}], "isError": False}


def test_a_click_on_a_hidden_copy_is_redone_on_the_copy_the_page_shows_when_the_step_names_one_known_control(tmp_path):
    seen = []

    def click(a):
        seen.append(a["target"])
        return OK_CLICK if a["target"].endswith(":visible") else HIDDEN_COPY

    r, tools = _act_recorder(tmp_path, click)
    out = asyncio.run(tools["browser_click"].run_async(
        args={"element": "icon-only account button in the top-right of the header", "target": "e62"}, tool_context=None))
    assert not out["isError"]
    assert seen == ["e62", "div.header-placeholder button.toogle-login:visible"]
    assert r.calls[-1].ok and r.calls[-1].args["recovered_from"] == "e62"  # the evidence says what was really clicked


def test_a_failed_click_is_not_redone_when_the_words_do_not_single_out_one_control(tmp_path):
    seen = []

    def click(a):
        seen.append(a["target"])
        return HIDDEN_COPY

    r, tools = _act_recorder(tmp_path, click)
    out = asyncio.run(tools["browser_click"].run_async(args={"element": "the thing", "target": "e62"}, tool_context=None))
    assert out["isError"] and seen == ["e62"]


def test_the_same_failing_action_is_refused_after_two_tries(tmp_path):
    n = {"calls": 0}

    def click(a):
        n["calls"] += 1
        return HIDDEN_COPY

    r, tools = _act_recorder(tmp_path, click)
    args = {"element": "the thing", "target": "e62"}
    for _ in range(2):
        asyncio.run(tools["browser_click"].run_async(args=args, tool_context=None))
    third = asyncio.run(tools["browser_click"].run_async(args=args, tool_context=None))
    assert third["isError"] and "already failed 2 times" in third["content"][0]["text"] and n["calls"] == 2
    assert r.refused[-1]["reason"] == "repeated_failing_action"
    other = asyncio.run(tools["browser_click"].run_async(args={"element": "x", "target": "e70"}, tool_context=None))
    assert n["calls"] == 3  # another target is still tried


def _pick_recorder(tmp_path, click, pick_answer):
    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    seen_js = []

    def evaluate(a):
        seen_js.append(a)
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps(pick_answer))}], "isError": False}

    tools = {"browser_click": mx.wrap_tool(FakeTool("browser_click", click), r), "browser_evaluate": mx.wrap_tool(FakeTool("browser_evaluate", evaluate), r)}
    return r, tools, seen_js


def test_a_click_on_a_hidden_link_that_the_page_shows_a_twin_of_goes_to_the_twin(tmp_path):
    clicked = []

    def click(a):
        clicked.append(a["target"])
        return OK_CLICK

    r, tools, js = _pick_recorder(tmp_path, click, {"shown": False, "pick": True, "why": "opacity:0 on <div>"})
    out = asyncio.run(tools["browser_click"].run_async(args={"element": "Close link in the open panel", "target": "e24"}, tool_context=None))
    assert clicked == [mx.PICK_SELECTOR]  # the model's e24 is the hidden Register copy; the shown one is clicked
    assert js and js[0]["target"] == "e24"
    assert "not shown on the page" in out["content"][0]["text"]
    assert r.calls[-1].args["recovered_from"] == "e24" and "recovered_from" not in str(clicked)


def test_a_click_on_a_shown_element_is_left_alone(tmp_path):
    clicked = []

    def click(a):
        clicked.append(a)
        return OK_CLICK

    r, tools, _ = _pick_recorder(tmp_path, click, {"shown": True, "pick": False})
    asyncio.run(tools["browser_click"].run_async(args={"element": "Close", "target": "e24"}, tool_context=None))
    assert clicked == [{"element": "Close", "target": "e24"}]


def test_a_click_on_a_selector_target_is_not_checked(tmp_path):
    clicked = []
    r, tools, js = _pick_recorder(tmp_path, lambda a: clicked.append(a) or OK_CLICK, {"shown": False, "pick": True})
    asyncio.run(tools["browser_click"].run_async(args={"element": "x", "target": "div.a button"}, tool_context=None))
    assert not js and clicked[0]["target"] == "div.a button"


def test_a_hidden_check_holds_when_nothing_on_the_page_matches_it_whatever_ref_the_agent_cites(tmp_path):
    # seen live (forgot-password, valid email): "no validation error is shown" named #email_address-error, which a valid email never
    # creates. The agent cited the email FIELD as its evidence; code read the field (shown) and failed a correct case.
    loc = "page.locator('#email_address-error')"
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="click", target="the button")],
                   assertions=[A(kind="hidden", locator=loc, expected=None, after_step=2)])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)

    async def evaluate(*, args, tool_context=None):
        assert "target" not in args
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps({"#email_address-error": None}))}]}

    r.raw["browser_evaluate"] = evaluate

    async def scenario():
        rec = r.add_call("browser_click", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
        await r.sample_states(rec)
        r.record_check("A1", "verified", 1, ref="e74")
        return await r.read_state("A1")

    st = asyncio.run(scenario())
    assert st["shown"] is False and "no element" in st["why"]
    row = me.evaluate_check(case.assertions[0], r.check_claims["A1"], r.calls)
    assert row["status"] == "verified"


def test_a_visible_check_is_not_helped_by_a_selector_that_matches_nothing(tmp_path):
    loc = "page.locator('#nope')"
    case = mk_case(steps=[Step(action="goto", url="/")], assertions=[A(kind="visible", locator=loc, expected=None, after_step=1)])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)

    async def evaluate(*, args, tool_context=None):
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps({"#nope": None}))}]}

    r.raw["browser_evaluate"] = evaluate
    rec = r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
    asyncio.run(r.sample_states(rec))
    assert not rec.states


NAV_PENDING = {"content": [{"type": "text", "text": "### Error\nTimeoutError: browserBackend.callTool: Timeout 10000ms exceeded.\nCall log:\n"
                            "  - waiting for locator('aria-ref=e374')\n  - attempting click action\n    - performing click action\n    - click action done\n"
                            "    - waiting for scheduled navigations to finish"}], "isError": True}
SNAP_OK = {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/search?q=a\n### Snapshot\n```yaml\n- heading \"Results\" [ref=e1]\n```"}], "isError": False}
SNAP_TIMEOUT = {"content": [{"type": "text", "text": "### Error\nTimeoutError: browserBackend.callTool: Timeout 30000ms exceeded."}], "isError": True}


def _slow_site_recorder(tmp_path, monkeypatch, click, snapshot):
    async def no_sleep(_s):
        return None

    monkeypatch.setattr(mx.asyncio, "sleep", no_sleep)
    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    return r, {"browser_click": mx.wrap_tool(FakeTool("browser_click", click), r), "browser_snapshot": mx.wrap_tool(FakeTool("browser_snapshot", snapshot), r)}


def test_a_click_whose_page_was_still_loading_is_answered_with_the_loaded_page_not_as_a_failed_click(tmp_path, monkeypatch):
    snaps = iter([SNAP_TIMEOUT, SNAP_OK])  # the page is still busy at the first try
    r, tools = _slow_site_recorder(tmp_path, monkeypatch, lambda a: NAV_PENDING, lambda a: next(snaps))
    out = asyncio.run(tools["browser_click"].run_async(args={"element": "search", "target": "e374"}, tool_context=None))
    assert not out["isError"] and "took longer than 10 s" in out["content"][0]["text"] and 'heading "Results"' in out["content"][0]["text"]
    assert r.calls[-1].tool == "browser_click" and r.calls[-1].ok
    assert r.failed_acts[("browser_click", "e374")] == 0


def test_a_click_whose_page_never_loads_stays_an_error_but_says_the_click_was_done(tmp_path, monkeypatch):
    monkeypatch.setattr(mx, "NAV_SETTLE_SECONDS", 0.0)
    r, tools = _slow_site_recorder(tmp_path, monkeypatch, lambda a: NAV_PENDING, lambda a: SNAP_TIMEOUT)
    out = asyncio.run(tools["browser_click"].run_async(args={"element": "search", "target": "e374"}, tool_context=None))
    assert out["isError"] and "click itself was done" in out["content"][0]["text"] and "Do not click again" in out["content"][0]["text"]


def test_a_snapshot_that_timed_out_is_tried_once_more(tmp_path, monkeypatch):
    seen = []

    def snap(a):
        seen.append(1)
        return SNAP_TIMEOUT if len(seen) == 1 else SNAP_OK

    r, tools = _slow_site_recorder(tmp_path, monkeypatch, lambda a: OK_CLICK, snap)
    out = asyncio.run(tools["browser_snapshot"].run_async(args={}, tool_context=None))
    assert not out["isError"] and len(seen) == 2 and r.calls[-1].ok


def test_a_click_covered_by_an_open_panel_says_which_element_covers_it(tmp_path, monkeypatch):
    covered = {"content": [{"type": "text", "text": "### Error\nTimeoutError: Timeout 10000ms exceeded.\nCall log:\n  - attempting click action\n"
                            "      - <div class=\"hidden-md sidebar-menu megamenu-content mgs-menu\">…</div> intercepts pointer events\n"}], "isError": True}
    r, tools = _slow_site_recorder(tmp_path, monkeypatch, lambda a: covered, lambda a: SNAP_OK)
    out = asyncio.run(tools["browser_click"].run_async(args={"element": "search icon", "target": "e49"}, tool_context=None))
    text = out["content"][0]["text"]
    assert out["isError"] and "sidebar-menu megamenu-content" in text.split("### Hint")[1] and "Close that panel first" in text


NAV_TIMEOUT = {"content": [{"type": "text", "text": "### Error\nTimeoutError: browserBackend.callTool: Timeout 90000ms exceeded.\nCall log:\n  - navigating to \"https://x.test/s?q=a\""}],
               "isError": True}


def test_opening_an_address_that_timed_out_twice_is_refused_the_third_time(tmp_path):
    n = {"calls": 0}

    def nav(a):
        n["calls"] += 1
        return NAV_TIMEOUT

    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    tools = {"browser_navigate": mx.wrap_tool(FakeTool("browser_navigate", nav), r)}
    args = {"url": "https://x.test/s?q=a"}
    for _ in range(2):
        asyncio.run(tools["browser_navigate"].run_async(args=args, tool_context=None))
    third = asyncio.run(tools["browser_navigate"].run_async(args=args, tool_context=None))
    assert third["isError"] and "not answering for this address" in third["content"][0]["text"] and n["calls"] == 2
    assert r.refused[-1]["reason"] == "repeated_failing_navigation"
    asyncio.run(tools["browser_navigate"].run_async(args={"url": "https://x.test/other"}, tool_context=None))
    assert n["calls"] == 3  # another address is still tried


def test_the_harness_stops_taking_screenshots_after_two_that_timed_out(tmp_path, monkeypatch):
    monkeypatch.setitem(mx._SHOT_FAILS, "n", 0)
    shots = []

    def shot(a):
        shots.append(1)
        return {"content": [{"type": "text", "text": "### Error\nTimeoutError: waiting for fonts"}], "isError": True}

    for _ in range(4):
        r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
        r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
        asyncio.run(mx._harness_evidence(r, {"browser_take_screenshot": mx.wrap_tool(FakeTool("browser_take_screenshot", shot), r)}))
    assert len(shots) == 2
    monkeypatch.setitem(mx._SHOT_FAILS, "n", 0)


# ----------------------------------------------------------------------------------------------------------------------
# count / per_row: code measures the items in the real page (a snapshot has no positions)
# ----------------------------------------------------------------------------------------------------------------------
def _layout_result(sel, shown, rows, total=None, width=1280):
    return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps(
        {sel: {"total": total or shown, "shown": shown, "rows": rows, "width": width}}))}], "isError": False}


def _per_row_case(expected="4", op="eq"):
    return mk_case(steps=[Step(action="goto", url="/")],
                   assertions=[A(kind="per_row", locator="page.locator('li.product-item')", expected=expected, count_op=op, after_step=1)])


def test_per_row_is_measured_by_code_and_a_two_row_grid_of_four_holds(tmp_path):
    # seen live: the executor counted the 8 items of a 2-row grid and reported a mismatch for "4 items per row"
    case = _per_row_case()
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)

    async def evaluate(*, args, tool_context=None):
        assert "target" not in args and "li.product-item" in args["function"]
        return _layout_result("li.product-item", 8, [4, 4])

    r.raw["browser_evaluate"] = evaluate
    rec = r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
    asyncio.run(r.sample_layouts(rec))
    assert rec.layouts == {"A1": {"total": 8, "shown": 8, "rows": [4, 4], "width": 1280}}
    r.record_check("A1", "mismatch", 1, quote="8 products")  # the model's wrong reading
    assert asyncio.run(r.read_layout("A1"))["rows"] == [4, 4]
    row = me.evaluate_check(case.assertions[0], r.check_claims["A1"], r.calls)
    assert row["status"] == "unverified" and "code measured the page" in row["error"] and "4 per row" in row["actual"]
    r.record_check("A1", "verified", 1)
    asyncio.run(r.read_layout("A1"))
    row = me.evaluate_check(case.assertions[0], r.check_claims["A1"], r.calls)
    assert row["status"] == "verified" and row["basis"] == "dom"


def test_per_row_that_the_page_does_not_have_is_a_mismatch_with_the_measurement_in_the_reason():
    case = _per_row_case("4")
    claim = {"assertion": "A1", "status": "mismatch", "call": 1, "layout": {"total": 9, "shown": 9, "rows": [3, 3, 3], "width": 1280}}
    call = me.CallRecord(n=1, tool="browser_navigate", url="https://x.test/", snapshot="- heading \"x\"")
    row = me.evaluate_check(case.assertions[0], claim, [call])
    assert row["status"] == "mismatch" and row["basis"] == "dom"
    assert "3 per row" in row["error"] and "exactly 4" in row["error"] and "1280px" in row["error"]


def test_a_last_partly_filled_row_does_not_lower_the_per_row_number():
    assert me.layout_value("per_row", {"rows": [4, 4, 1]}) == 4
    assert me.layout_value("per_row", {"rows": []}) is None and me.layout_value("count", {"shown": 7, "rows": []}) == 7


def test_per_row_with_no_measurement_is_never_decided_from_the_snapshot():
    case = _per_row_case()
    claim = {"assertion": "A1", "status": "verified", "call": 1, "quote": 'listitem "x"'}
    call = me.CallRecord(n=1, tool="browser_navigate", url="https://x.test/", snapshot='- listitem "x" [ref=e1]')
    row = me.evaluate_check(case.assertions[0], claim, [call])
    assert row["status"] == "unverified" and "measure" in row["error"]


def test_count_is_decided_by_the_items_code_sees_and_honours_count_op():
    case = mk_case(steps=[Step(action="goto", url="/")],
                   assertions=[A(kind="count", locator="page.locator('li.p')", expected="1", count_op="gte", after_step=1)])
    call = me.CallRecord(n=1, tool="browser_navigate", url="https://x.test/", snapshot='- list [ref=e1]')
    ok = me.evaluate_check(case.assertions[0], {"assertion": "A1", "status": "verified", "call": 1,
                                                "layout": {"total": 3, "shown": 3, "rows": [3], "width": 1280}}, [call])
    assert ok["status"] == "verified" and ok["basis"] == "dom"
    none = me.evaluate_check(case.assertions[0], {"assertion": "A1", "status": "verified", "call": 1,
                                                  "layout": {"total": 3, "shown": 0, "rows": [], "width": 1280}}, [call])
    assert none["status"] == "unverified"  # the executor said "at least 1", code sees none shown


def test_the_layout_of_one_item_is_read_through_its_ref_when_no_selector_is_known(tmp_path):
    case = mk_case(steps=[Step(action="goto", url="/")], assertions=[A(kind="per_row", target="the product card", expected="4", after_step=1)])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    seen = []

    async def evaluate(*, args, tool_context=None):
        seen.append(args)
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps({"total": 8, "shown": 8, "rows": [4, 4], "width": 1280}))}]}

    r.raw["browser_evaluate"] = evaluate
    r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
    r.record_check("A1", "verified", 1, ref="e62")
    lay = asyncio.run(r.read_layout("A1"))
    assert seen[0]["target"] == "e62" and lay["rows"] == [4, 4] and lay["ref"] == "e62"
    assert me.evaluate_check(case.assertions[0], r.check_claims["A1"], r.calls)["status"] == "verified"


def test_the_case_prompt_tells_the_agent_to_give_a_ref_for_a_per_row_check():
    case = mk_case(steps=[Step(action="goto", url="/")], assertions=[A(kind="per_row", target="T1", expected="4", count_op="eq")])
    text, _ = mx.case_prompt(case, base_url="https://shop.test", data={}, unique="u", run_id="r", targets={}, writes_allowed=False)
    assert "side by side in ONE row" in text and "ONE repeated item" in text and "code measures the real page" in text


def test_per_row_is_not_decided_from_one_item_or_from_too_few_items_in_one_row():
    # seen live: the check's target matched ONE wrapper; code measured "1 per row" and reported an app bug for "4 per row"
    case = _per_row_case("4")
    call = me.CallRecord(n=1, tool="browser_navigate", url="https://x.test/", snapshot="- list [ref=e1]")
    one = me.evaluate_check(case.assertions[0], {"assertion": "A1", "status": "mismatch", "call": 1,
                                                 "layout": {"total": 1, "shown": 1, "rows": [1], "width": 1280}}, [call])
    assert one["status"] == "unverified"
    few = me.evaluate_check(case.assertions[0], {"assertion": "A1", "status": "mismatch", "call": 1,
                                                 "layout": {"total": 3, "shown": 3, "rows": [3], "width": 1280}}, [call])
    assert few["status"] == "unverified" and "too few" in few["error"]
    # more per row than expected is conclusive even in one row
    more = me.evaluate_check(case.assertions[0], {"assertion": "A1", "status": "mismatch", "call": 1,
                                                  "layout": {"total": 5, "shown": 5, "rows": [5], "width": 1280}}, [call])
    assert more["status"] == "mismatch" and more["basis"] == "dom"


def test_a_count_is_never_measured_through_the_siblings_of_one_ref(tmp_path):
    # seen live: five "Shop Now" slides, the agent cited one button's ref, and its siblings numbered one
    case = mk_case(steps=[Step(action="goto", url="/")], assertions=[A(kind="count", target="the Shop Now button", expected="5", after_step=1)])
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    called = []

    async def evaluate(*, args, tool_context=None):
        called.append(args)
        return {"content": [{"type": "text", "text": "### Result\n{}"}]}

    r.raw["browser_evaluate"] = evaluate
    r.add_call("browser_navigate", {}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
    r.record_check("A1", "verified", 1, ref="e9", quote='button "Shop Now"')
    assert asyncio.run(r.read_layout("A1")) is None and not called


def test_a_drag_step_reaches_the_executor_as_browser_drag_between_two_elements():
    """The executor may drag one page element onto another; dropping files or running code stays out of reach."""
    assert "browser_drag" in mx.ALLOWED_TOOLS and "browser_drag" in mx.ACT_TOOLS and "browser_drag" in mx.SAMPLE_AFTER
    assert not {"browser_drop", "browser_file_upload", "browser_evaluate", "browser_run_code_unsafe"} & set(mx.ALLOWED_TOOLS)
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="drag", target="T7", to="T5")])
    targets = {"T7": {"name": "Polygard brand logo"}, "T5": {"name": "Blue Spot brand logo"}}
    text, _ = mx.case_prompt(case, base_url="https://shop.test", data={}, unique="u", run_id="r", targets=targets, writes_allowed=False)
    line = next(x for x in text.splitlines() if x.startswith("2. drag"))
    assert "the Polygard brand logo" in line and "drop it on the Blue Spot brand logo" in line and "browser_drag" in line


def test_the_harness_drags_in_small_mouse_moves_and_answers_with_the_page_after(tmp_path, monkeypatch):
    """Playwright MCP's browser_drag moves the mouse once; a carousel needs several moves, so the harness does the drag itself."""
    monkeypatch.setattr(mx, "DRAG_SETTLE_SECONDS", 0)
    r = mx.CaseRecorder(mk_case(), workspace=tmp_path, case_dir=tmp_path / "c", redact=lambda t: t)
    log = []

    async def evaluate(*, args, tool_context=None):
        box = {"e7": (900, 400), "e5": (300, 400)}[args["target"]]
        log.append(("box", args["target"], "scrollIntoView" in args["function"]))
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps(
            {"x": box[0], "y": box[1], "w": 120, "h": 80, "vw": 1280, "vh": 800}))}]}

    def tool(name):
        async def call(*, args, tool_context=None):
            log.append((name, args.get("x"), args.get("y")))
            return {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/\n- button \"Next\" [ref=e9]"}]}
        return call

    r.raw.update({"browser_evaluate": evaluate, "browser_mouse_move_xy": tool("move"), "browser_mouse_down": tool("down"),
                  "browser_mouse_up": tool("up"), "browser_snapshot": tool("snapshot")})
    out = asyncio.run(r.stepped_drag({"startTarget": "e7", "endTarget": "e5", "startElement": "Polygard logo"}))
    assert log[:2] == [("box", "e7", True), ("box", "e5", False)]  # the start is scrolled into view, then the end is measured
    names = [x[0] for x in log[2:]]
    assert names == ["move", "down", *["move"] * mx.DRAG_STEPS, "up", "snapshot"]
    assert log[2][1:] == (900.0, 400.0) and log[-3][1:] == (300.0, 400.0)  # from the start's centre to the end's centre
    text = out["content"][0]["text"]
    assert text.startswith("### Note\nDragged from (900, 400) to (300, 400)") and "[ref=e9]" in text
    assert r.in_harness is False

    # an element with no box on screen: no drag by the harness (the caller runs Playwright MCP's own browser_drag)
    async def offscreen(*, args, tool_context=None):
        return {"content": [{"type": "text", "text": "### Result\n" + json.dumps(json.dumps(
            {"x": 2000, "y": 400, "w": 120, "h": 80, "vw": 1280, "vh": 800}))}]}
    r.raw["browser_evaluate"] = offscreen
    log.clear()
    assert asyncio.run(r.stepped_drag({"startTarget": "e7", "endTarget": "e5"})) is None and not log


def test_the_mouse_tools_are_harness_only_and_the_browser_starts_with_them():
    assert {"browser_mouse_move_xy", "browser_mouse_down", "browser_mouse_up"} <= set(mx.HARNESS_TOOLS)
    assert not {"browser_mouse_move_xy", "browser_mouse_down", "browser_mouse_up", "browser_mouse_click_xy"} & set(mx.ALLOWED_TOOLS)
    args = mx.Launch(workspace=Path("/tmp"), guard_file=Path("/tmp/g.ts")).args()
    assert args[args.index("--caps") + 1] == "vision"


def test_local_record_step_captures_per_step_screenshots_and_writes_evidence(tmp_path):
    case = mk_case(steps=[Step(action="goto", url="/"), Step(action="click", target="T1")])
    case_dir = tmp_path / "artifacts" / "C1"
    r = mx.CaseRecorder(case, workspace=tmp_path, case_dir=case_dir, redact=lambda t: t)
    r.add_call("browser_navigate", {"url": "https://x.test/"}, {"content": [{"type": "text", "text": "### Page\n- Page URL: https://x.test/"}]})
    shot_n = {"n": 0}

    async def take_shot(*, args, tool_context=None):
        shot_n["n"] += 1
        rel = f"shot-{shot_n['n']}.png"
        (tmp_path / rel).write_bytes(b"PNGDATA" + str(shot_n["n"]).encode())
        return {"content": [{"type": "text", "text": f"### Result\n- [Screenshot]({rel})"}]}

    r.raw["browser_take_screenshot"] = take_shot
    rec_step = next(fn for fn in r.local_tools() if fn.__name__ == "record_step")
    out1 = asyncio.run(rec_step(1, "done", 1))
    out2 = asyncio.run(rec_step(2, "done", 1))
    assert out1["ok"] and out2["ok"]
    assert r.step_screenshots == {1: "step_01.png", 2: "step_02.png"}
    judged = {"verdict": "pass", "reason": "ok", "confidence": "high", "failed_step": None, "failed_asserts": [],
              "steps": [{"i": 1, "action": "goto", "ok": True}, {"i": 2, "action": "click", "ok": True}], "asserts": []}
    ev = mx._write_case_files(case_dir, case, r, judged, {}, [], lambda t: t)
    assert ev["step_screenshots"] == {"1": "artifacts/C1/step_01.png", "2": "artifacts/C1/step_02.png"}
    assert ev["screenshot"] == "artifacts/C1/screenshot.png"
    assert (case_dir / "step_01.png").is_file() and (case_dir / "step_02.png").is_file()
