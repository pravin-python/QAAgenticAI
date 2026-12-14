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
    # seen live: Cloudflare's challenge script POSTs to /cdn-cgi/ on every page load, a read-only a11y case came back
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
    for forbidden in ("browser_evaluate", "browser_run_code_unsafe", "browser_file_upload", "browser_drop", "browser_drag",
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
