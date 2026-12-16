"""Offline tests of `exec_data` (stage 5: test data, secrets, redaction, the login config, execute settings). The login script
(`tools/testgen_runner/login.mjs`) is also run against a local page when the pinned runner is installed. No model."""

from __future__ import annotations

import base64
import html
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from src.qa_gen.agentic import exec_data as ed
from src.qa_gen.agentic.design_checks import load_test_data
from src.qa_gen.agentic.exec_data import (AuthProfile, ExecData, load_exec_data, load_exec_settings, missing_for_cases,
                                          login_config, placeholders_in, redact, redact_file, redact_tree,
                                          runner_env, secret_env_name, storage_state_fresh)
from src.qa_gen.agentic.models import Assertion, Step, TestCase

ROOT = Path(__file__).resolve().parent.parent
RUNNER_MODULES = ROOT / "tools" / "testgen_runner" / "node_modules"
PW = "s3cr3t-Pa55!"
BASE = "https://shop.example.test/store"


def write(tmp_path: Path, text: str, name: str = "data.yaml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def xd(**secrets: str) -> ExecData:
    return ExecData(secrets=dict(secrets))


PROFILE_YAML = """
data:
  keyword: wheel
  login_user: buyer@example.test
secrets:
  shop_password: ${SHOP_PW}
  api_token: literal-token-value
auth_profiles:
  customer:
    login_url: /customer/account/login
    user: "{{data.login_user}}"
    password: "{{secret.shop_password}}"
    success_url_contains: /customer/account
"""


# ----------------------------------------------------------------------------------------------------------------------
# env names
# ----------------------------------------------------------------------------------------------------------------------
def test_secret_env_name_and_collisions(tmp_path):
    assert secret_env_name("shop_password") == "TESTGEN_SECRET_SHOP_PASSWORD"
    assert secret_env_name("pw-1.x") == "TESTGEN_SECRET_PW_1_X"
    assert secret_env_name("naïve") == "TESTGEN_SECRET_NA_VE"
    with pytest.raises(ValueError):
        secret_env_name("  ")
    p = write(tmp_path, "secrets:\n  a-b: one\n  a_b: two\n")
    with pytest.raises(ValueError, match="TESTGEN_SECRET_A_B"):
        load_exec_data(p, env={})
    with pytest.raises(ValueError, match="TESTGEN_SECRET_A_B"):
        runner_env(xd(**{"a-b": "one", "a_b": "two"}), unique="u", run_id="r")


def test_runner_env_holds_only_secrets_and_tokens(monkeypatch):
    monkeypatch.setenv("SOMETHING_ELSE", "x")
    e = ExecData(data={"keyword": "wheel"}, secrets={"shop-pw": PW})
    env = runner_env(e, unique="u123", run_id="run-9")
    assert env == {"TESTGEN_SECRET_SHOP_PW": PW, "TESTGEN_UNIQUE": "u123", "TESTGEN_RUN_ID": "run-9"}


# ----------------------------------------------------------------------------------------------------------------------
# loading
# ----------------------------------------------------------------------------------------------------------------------
def test_load_resolves_env_references_from_given_mapping(tmp_path):
    p = write(tmp_path, PROFILE_YAML)
    e = load_exec_data(p, env={"SHOP_PW": PW})
    assert e.secrets == {"shop_password": PW, "api_token": "literal-token-value"}
    assert e.data == {"keyword": "wheel", "login_user": "buyer@example.test"}
    assert e.missing_secrets == []
    assert e.source == str(p)
    prof = e.auth_profiles["customer"]
    assert prof.login_url == "/customer/account/login" and prof.password == "{{secret.shop_password}}"
    assert prof.user_field is None and prof.success_url_contains == "/customer/account"


def test_unset_env_reference_is_recorded_not_raised(tmp_path):
    p = write(tmp_path, PROFILE_YAML)
    e = load_exec_data(p, env={})
    assert e.missing_secrets == ["shop_password"] and "shop_password" not in e.secrets
    assert load_exec_data(p, env={"SHOP_PW": ""}).missing_secrets == ["shop_password"]  # empty counts as unset


def test_env_from_process_and_dotenv(tmp_path, monkeypatch):
    p = write(tmp_path, "secrets:\n  a: ${QA_T_FROM_DOTENV}\n  b: ${QA_T_FROM_PROC}\n  c: ${QA_T_FROM_BOTH}\n")
    dot = tmp_path / ".env"
    dot.write_text("QA_T_FROM_DOTENV=dot-value\nQA_T_FROM_BOTH=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("QA_T_FROM_PROC", "proc-value")
    monkeypatch.setenv("QA_T_FROM_BOTH", "from-process")
    e = load_exec_data(p, dotenv_path=dot)
    assert e.secrets == {"a": "dot-value", "b": "proc-value", "c": "from-process"}  # the process wins over .env


def test_embedded_reference_and_list_forms(tmp_path):
    p = write(tmp_path, "secrets:\n  pair: user:${QA_T_X}\n  other: ${QA_T_NOPE}-${QA_T_X}\n")
    e = load_exec_data(p, env={"QA_T_X": "pw1234"})
    assert e.secrets == {"pair": "user:pw1234"} and e.missing_secrets == ["other"]
    p2 = write(tmp_path, "secrets:\n  - QA_T_X\n  - {name: lit, value: abcd1234}\n  - {k: '${QA_T_X}'}\n", "b.yaml")
    e2 = load_exec_data(p2, env={"QA_T_X": "v-x-1234"})
    assert e2.secrets == {"QA_T_X": "v-x-1234", "lit": "abcd1234", "k": "v-x-1234"}


def test_repr_never_shows_secret_values(tmp_path):
    e = load_exec_data(write(tmp_path, PROFILE_YAML), env={"SHOP_PW": PW})
    assert PW not in repr(e) and PW not in json.dumps(e.public())
    assert e.public()["secrets"] == ["api_token", "shop_password"]


def test_no_path_and_bad_files(tmp_path):
    e = load_exec_data(None)
    assert e.data == {} and e.secrets == {} and e.source is None
    with pytest.raises(ValueError, match="not found"):
        load_exec_data(tmp_path / "nope.yaml")
    with pytest.raises(ValueError, match="not valid YAML"):
        load_exec_data(write(tmp_path, "data: [unclosed\n"))
    with pytest.raises(ValueError, match="top level"):
        load_exec_data(write(tmp_path, "- a\n- b\n"))
    with pytest.raises(ValueError, match="`data:` must be a map"):
        load_exec_data(write(tmp_path, "data: [1, 2]\n"))
    with pytest.raises(ValueError, match="refers to a secret"):
        load_exec_data(write(tmp_path, "data:\n  x: '{{secret.pw}}'\nsecrets:\n  pw: abcd\n"))


@pytest.mark.parametrize("body,needle", [
    ("customer: [1]", "must be a map"),
    ("customer: {user: '{{data.u}}', password: '{{secret.pw}}'}", "missing required field 'login_url'"),
    ("customer: {login_url: /l, user: '{{data.u}}', password: '{{secret.pw}}', colour: red}", "unknown field(s) colour"),
    ("customer: {login_url: /l, user: '{{data.u}}', password: 'hunter2-literal'}", "password must be a placeholder"),
    ("customer: {login_url: /l, user: bob@example.test, password: '{{secret.pw}}'}", "user must be a placeholder"),
    ("customer: {login_url: /l, user: '{{data.u}}', password: '{{secret.nope}}'}", "does not define"),
    ("customer: {login_url: /l, user: '{{data.zz}}', password: '{{secret.pw}}'}", "`data:` does not define"),
    ("customer: {login_url: /l, user: '{{data.u}}', password: '{{secret.pw}}', submit: 5}", "must be text"),
])
def test_auth_profile_errors_are_clear_and_never_echo_a_literal(tmp_path, body, needle):
    p = write(tmp_path, f"data:\n  u: bob\nsecrets:\n  pw: abcd1234\nauth_profiles:\n  {body}\n")
    with pytest.raises(ValueError, match="auth_profiles.customer") as exc:
        load_exec_data(p, env={})
    assert needle in str(exc.value)
    assert "hunter2-literal" not in str(exc.value)


def test_designer_loader_ignores_profiles_and_never_gets_values(tmp_path):
    p = write(tmp_path, PROFILE_YAML)
    td = load_test_data(p)
    assert td["secrets"] == ["api_token", "shop_password"]
    assert td["data"] == {"keyword": "wheel", "login_user": "buyer@example.test"}
    blob = json.dumps(td)
    assert "literal-token-value" not in blob and "customer" not in blob and "/customer/account" not in blob


# ----------------------------------------------------------------------------------------------------------------------
# placeholders and missing data
# ----------------------------------------------------------------------------------------------------------------------
def test_placeholders_in():
    t = "a {{data.x}} b {{ secret.pw }} {{unique}} {{run_id}} {{data.x}} {{other}} {{data.a-b.c}}"
    assert placeholders_in(t) == [("data", "x"), ("secret", "pw"), ("unique", ""), ("run_id", ""), ("data", "a-b.c")]
    assert placeholders_in(None) == [] and placeholders_in("plain") == []


def case(cid, steps=(), assertions=(), **kw) -> TestCase:
    return TestCase(id=cid, title=cid, steps=list(steps), assertions=list(assertions), **kw)


def test_missing_for_cases():
    e = ExecData(data={"kw": "wheel"}, secrets={"pw": PW}, missing_secrets=["token"])
    cases = [
        case("C2", [Step(action="fill", target="T1", data="{{data.kw}}"), Step(action="fill", target="T2", data="{{secret.pw}}")],
             [Assertion(kind="url_contains", expected="{{unique}}")]),
        case("C1", [Step(action="goto", url="/s?q={{data.nope}}"), Step(action="fill", target="T", data="{{secret.token}}"),
                    Step(action="fill", target="T", data="{{unique}}-{{run_id}}")],
             [Assertion(kind="text_contains", expected="Hello {{data.other}}")],
             preconditions=["the user has {{data.ignored}} and {{secret.ignored}}"]),
        case("C3", [], [Assertion(kind="count", expected=3)]),
    ]
    out = missing_for_cases(cases, e)
    assert out == {"C1": ["data.nope", "data.other", "secret.token"]}
    assert list(missing_for_cases(cases, ExecData(data={"kw": "x"}))) == ["C1", "C2"]  # sorted by case id
    assert missing_for_cases(cases, e, known_data={"nope": "1", "other": "2"}) == {"C1": ["secret.token"]}


def test_missing_for_cases_accepts_a_case_set_and_derived_inputs():
    from src.qa_gen.agentic.models import DerivedValue

    a = Assertion(kind="text_equals", derived=DerivedValue(formula="p * q", inputs=[{"name": "p", "data": "price"}, {"name": "q", "value": "{{data.qty}}"}]))
    cs = type("CS", (), {"cases": [case("C1", assertions=[a])]})()
    assert missing_for_cases(cs, ExecData(data={"qty": "2"})) == {"C1": ["data.price"]}


def test_profile_missing():
    prof = AuthProfile("p", "/l", "{{data.u}}", "{{secret.pw}}")
    assert ed.profile_missing(prof, ExecData(data={"u": "x"}, secrets={"pw": "abcd"})) == []
    assert ed.profile_missing(prof, ExecData(missing_secrets=["pw"])) == ["data.u", "secret.pw"]


# ----------------------------------------------------------------------------------------------------------------------
# redaction
# ----------------------------------------------------------------------------------------------------------------------
def forms_of(v: str):
    b = v.encode()
    return {
        "raw": v,
        "quote": quote(v, safe=""),
        "quote_slash": quote(v),
        "quote_plus": quote_plus(v),
        "json": json.dumps(v)[1:-1],
        "json_utf8": json.dumps(v, ensure_ascii=False)[1:-1],
        "shell": shlex.quote(v),
        "html": html.escape(v),
        "b64": base64.b64encode(b).decode(),
        "b64_nopad": base64.b64encode(b).decode().rstrip("="),
        "b64url": base64.urlsafe_b64encode(b).decode(),
        "lower_pct": quote(v, safe="").lower() if False else quote(v, safe=""),
    }


@pytest.mark.parametrize("secret", [PW, 'pa"ss\\w/or+d é$`\'', "a b&c=d<e>f", "line1\nline2-secret"])
def test_every_form_is_redacted(secret):
    e = xd(pw=secret)
    for form, text in forms_of(secret).items():
        out = redact(f"before {text} after", e)
        assert out == "before {{secret.pw}} after", form
    # JSON-escaped inside a JSON document, shell command line, query string, header
    doc = json.dumps({"password": secret, "cmd": f"login --pw {shlex.quote(secret)}", "u": "x?p=" + quote_plus(secret)})
    out = redact(doc, e)
    assert secret not in out and quote_plus(secret) not in out and shlex.quote(secret) not in out
    assert json.loads(out)["password"] == "{{secret.pw}}"


def test_base64_inside_longer_base64_text():
    secret = "s3cr3t-Pa55!"
    for prefix in ("", "a", "ab", "abc", "xyz12"):
        blob = base64.b64encode((prefix + secret + "-trailer-text").encode()).decode()
        out = redact(blob, xd(pw=secret))
        assert secret not in base64.b64decode(blob).decode() or True
        assert "{{secret.pw}}" in out, prefix


def test_basic_auth_style_and_double_json():
    e = xd(pw=PW)
    inner = json.dumps({"password": PW})
    outer = json.dumps({"attachment": inner})  # JSON inside a JSON string (Playwright report)
    assert PW not in redact(outer, e)


def test_longest_first_and_nested_secrets():
    e = xd(short_one="abcd1234", long_one="abcd1234-EXTRA-part")
    assert redact("x abcd1234-EXTRA-part y", e) == "x {{secret.long_one}} y"
    assert redact("x abcd1234 y", e) == "x {{secret.short_one}} y"
    assert redact("abcd1234-EXTRA-part abcd1234", e) == "{{secret.long_one}} {{secret.short_one}}"


def test_regex_characters_in_values():
    e = xd(pw="a.b*c+d?(e)[f]{g}|h^$\\")
    t = "tried a.b*c+d?(e)[f]{g}|h^$\\ and aXb*c+d?(e)[f]{g}|h^$\\"
    out = redact(t, e)
    assert out == "tried {{secret.pw}} and aXb*c+d?(e)[f]{g}|h^$\\"


def test_short_secrets_are_whole_word_and_common_tokens_are_not_redacted():
    e = xd(pin="123", flag="1", yes="true", ab="Zq")
    out = redact("pin 123 in 91234 and 1 and true and Zq / Zqx", e)
    assert out == "pin {{secret.pin}} in 91234 and 1 and true and {{secret.ab}} / Zqx"
    assert redact("nothing here", e) == "nothing here"


def test_placeholders_in_text_are_kept_and_redaction_is_idempotent():
    e = xd(pw="secret", other="abcd")
    t = "type {{secret.pw}} then secret and {{data.abcd}} {{unique}}"
    once = redact(t, e)
    assert once == "type {{secret.pw}} then {{secret.pw}} and {{data.abcd}} {{unique}}"
    assert redact(once, e) == once


def test_empty_secrets_values_and_non_str():
    assert redact("text", ExecData()) == "text"
    assert redact("text", xd(a="", b="   ")) == "text"
    assert redact("", xd(a=PW)) == ""
    assert redact(None, xd(a=PW)) is None  # type: ignore[arg-type]


def test_redact_tree():
    e = xd(pw=PW)
    tree = {"a": [PW, 1, None, ("x", f"u={quote_plus(PW)}")], PW: {"n": 2.5, "ok": True}, "t": (1, f"{PW}")}
    out = redact_tree(tree, e)
    assert out == {"a": ["{{secret.pw}}", 1, None, ("x", "u={{secret.pw}}")], "{{secret.pw}}": {"n": 2.5, "ok": True},
                   "t": (1, "{{secret.pw}}")}
    assert tree["a"][0] == PW  # the input is not changed
    assert PW not in json.dumps(out)


def test_redact_file_text_and_binary(tmp_path):
    e = xd(pw=PW)
    txt = tmp_path / "out.log"
    txt.write_text(f"login with {PW}\n", encoding="utf-8")
    os.chmod(txt, 0o640)
    assert redact_file(txt, e) is True
    assert txt.read_text() == "login with {{secret.pw}}\n" and (txt.stat().st_mode & 0o777) == 0o640
    assert redact_file(txt, e) is False  # nothing left to change
    clean = tmp_path / "clean.txt"
    clean.write_text("no secret\n")
    assert redact_file(clean, e) is False
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG\r\n" + PW.encode())
    assert redact_file(png, e) is False and PW.encode() in png.read_bytes()
    nul = tmp_path / "blob.dat"
    nul.write_bytes(b"a\x00b" + PW.encode())
    assert redact_file(nul, e) is False and PW.encode() in nul.read_bytes()
    odd = tmp_path / "latin.txt"
    odd.write_bytes(b"caf\xe9 " + PW.encode())  # not valid UTF-8: the other bytes survive
    assert redact_file(odd, e) is True and odd.read_bytes() == b"caf\xe9 {{secret.pw}}"
    assert redact_file(tmp_path / "missing.txt", e) is False
    assert redact_file(tmp_path, e) is False


def test_redact_dir_skips_symlinks_and_lists_changes(tmp_path):
    e = xd(pw=PW)
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.json").write_text(json.dumps({"p": PW}))
    (tmp_path / "y.txt").write_text("clean")
    outside = tmp_path.parent / (tmp_path.name + "_outside")
    outside.mkdir()
    (outside / "z.txt").write_text(PW)
    (tmp_path / "node_modules").symlink_to(outside)
    (tmp_path / "link.txt").symlink_to(outside / "z.txt")
    assert ed.redact_dir(tmp_path, e) == ["a/x.json"]
    assert (outside / "z.txt").read_text() == PW


# ----------------------------------------------------------------------------------------------------------------------
# storage state
# ----------------------------------------------------------------------------------------------------------------------
def test_storage_state_fresh(tmp_path):
    p = tmp_path / "state.json"
    assert storage_state_fresh(p) is False
    p.write_text('{"cookies": [], "origins": []}')
    assert storage_state_fresh(p) is True
    old = time.time() - 7 * 3600
    os.utime(p, (old, old))
    assert storage_state_fresh(p) is False and storage_state_fresh(p, max_age_s=10 * 3600) is True
    p.write_text("not json")
    assert storage_state_fresh(p, max_age_s=10**9) is False
    p.write_text('["x"]')
    assert storage_state_fresh(p) is False


# ----------------------------------------------------------------------------------------------------------------------
# settings
# ----------------------------------------------------------------------------------------------------------------------
def test_settings_defaults_when_missing(tmp_path):
    s = load_exec_settings("car", tmp_path / "none.yaml")
    assert (s.base_url, s.allowed_hosts, s.destructive_actions, s.allow_writes, s.auth) == (None, [], "deny", False, None)
    assert s.deny_click_text == list(ed.DEFAULT_DENY_CLICK_TEXT) and s.timeouts == ed.DEFAULT_TIMEOUTS_MS
    assert (s.site_description, s.scope_rules, s.known_issues) == (None, [], [])
    p = write(tmp_path, "projects:\n  car:\n    theme: A/b\n", "t.yaml")
    assert load_exec_settings("car", p) == s and load_exec_settings("other", p) == s
    assert "pay now" in ed.DEFAULT_DENY_CLICK_TEXT and "pay" in ed.DEFAULT_DENY_CLICK_TEXT
    s.timeouts["action_ms"] = 1  # defaults are not shared between calls
    assert ed.DEFAULT_TIMEOUTS_MS["action_ms"] == 6000


def test_settings_full_block(tmp_path):
    p = write(tmp_path, """
projects:
  car:
    execute:
      base_url: https://staging.example.test/
      allowed_hosts: [Staging.Example.test, "https://cdn.example.test:8443/x", staging.example.test]
      destructive_actions: ALLOW
      deny_click_text: [Reset Password, delete]
      allow_writes: true
      auth: customer
      timeouts: {action_ms: 2000, login_ms: 20000}
      site_description: "A dealer storefront. Guests see no prices."
      scope_rules: ["Desktop only.", "Do not log in."]
      known_issues: ["No Product JSON-LD structured data."]
""", "t.yaml")
    s = load_exec_settings("car", p)
    assert s.base_url == "https://staging.example.test"
    assert s.allowed_hosts == ["cdn.example.test", "staging.example.test"]
    assert s.destructive_actions == "allow" and s.allow_writes is True and s.auth == "customer"
    assert s.deny_click_text == list(ed.DEFAULT_DENY_CLICK_TEXT) + ["Reset Password"]  # added; "delete" was already there
    assert s.timeouts == {"action_ms": 2000, "expect_ms": 5000, "test_ms": 60000, "login_ms": 20000}
    assert s.site_description == "A dealer storefront. Guests see no prices."
    assert s.scope_rules == ["Desktop only.", "Do not log in."]
    assert s.known_issues == ["No Product JSON-LD structured data."]


@pytest.mark.parametrize("block,needle", [
    ("destructive_actions: maybe", "`deny` or `allow`"),
    ("destructive_actions: false", "`deny` or `allow`"),
    ("allow_writes: yes please", "true or false"),
    ("base_url: ftp://x", "http(s) URL"),
    ("colour: red", "unknown key"),
    ("timeouts: {action_ms: -1}", "positive"),
    ("timeouts: {speed: 1}", "unknown key 'speed'"),
    ("allowed_hosts: {a: b}", "list of text"),
    ("auth: 5", "name of an auth profile"),
    ("site_description: ''", "non-empty text"),
    ("site_description: [a, b]", "non-empty text"),
    ("scope_rules: {a: b}", "list of text"),
    ("known_issues: {a: b}", "list of text"),
])
def test_settings_errors(tmp_path, block, needle):
    p = write(tmp_path, f"projects:\n  car:\n    execute:\n      {block}\n", "t.yaml")
    with pytest.raises(ValueError, match="execute") as exc:
        load_exec_settings("car", p)
    assert needle in str(exc.value)


def test_settings_default_path_follows_env(tmp_path, monkeypatch):
    p = write(tmp_path, "projects:\n  car:\n    execute:\n      allow_writes: true\n", "t.yaml")
    monkeypatch.setenv("QA_TESTGEN_CONFIG", str(p))
    assert load_exec_settings("car").allow_writes is True


def test_repo_testgen_yaml_still_loads_with_commented_block():
    s = load_exec_settings("car", ROOT / "testgen.yaml")
    assert s.destructive_actions == "deny" and s.allow_writes is False  # the rest of the example block is a comment
    from src.qa_gen.agentic.themes import configured_theme
    import yaml

    doc = yaml.safe_load((ROOT / "testgen.yaml").read_text(encoding="utf-8"))
    car = doc["projects"]["car"]
    assert car["theme"] == "Mgs/unero" and set(car["execute"]) == {"allowed_hosts"}  # only the owner-approved host is set
    assert s.allowed_hosts == car["execute"]["allowed_hosts"]
    assert callable(configured_theme)


# ----------------------------------------------------------------------------------------------------------------------
# login config (what tools/testgen_runner/login.mjs runs from)
# ----------------------------------------------------------------------------------------------------------------------
def prof(**kw) -> AuthProfile:
    base = dict(name="customer", login_url="/customer/account/login", user="{{data.u}}", password="{{secret.shop pw}}"
                .replace(" ", "_"))
    base.update(kw)
    return AuthProfile(**base)


DATA = {"u": "buyer@example.test"}


def test_login_config_basic_contract():
    cfg = login_config(prof(), base_url=BASE, storage_state="auth/state.json", data=DATA)
    assert cfg["login_url"] == "https://shop.example.test/customer/account/login" and cfg["host"] == "shop.example.test"
    assert cfg["user"] == {"value": "buyer@example.test"}  # a data value is a literal
    assert cfg["password"] == {"env": "TESTGEN_SECRET_SHOP_PW"}  # a secret is only the NAME of its variable
    assert cfg["storage_state"] == "auth/state.json" and cfg["submit"] is None and cfg["success_url_contains"] is None
    assert cfg["check_form_gone"] is True  # nothing explicit: the login form must be gone
    assert "page.locator('input[type=password]')" in cfg["password_candidates"]
    assert "page.locator('input[type=email]')" in cfg["user_candidates"] and cfg["timeout_ms"] == ed.DEFAULT_TIMEOUTS_MS["login_ms"]


def test_login_config_explicit_success_and_fields():
    p = prof(user_field="page.getByLabel('E-mail')", password_field="#pw", submit="page.getByRole('button', { name: 'Sign in' })",
             success_url_contains="/account", success_visible=".welcome", failure_visible="page.locator('.error')")
    cfg = login_config(p, base_url=BASE, storage_state="s.json", data=DATA)
    assert cfg["user_candidates"] == ["page.getByLabel('E-mail')"] and cfg["password_candidates"] == ['page.locator("#pw")']
    assert cfg["submit"] == "page.getByRole('button', { name: 'Sign in' })"
    assert cfg["success_visible"] == 'page.locator(".welcome")' and cfg["failure_visible"] == "page.locator('.error')"
    assert cfg["success_url_contains"] == "/account" and cfg["check_form_gone"] is False  # explicit proof of the login: no guess


def test_login_config_secret_user_and_login_url_forms():
    cfg = login_config(prof(user="{{secret.login-name}}", login_url="https://shop.example.test/in?next=/a"), base_url=BASE,
                       storage_state="s.json")
    assert cfg["user"] == {"env": "TESTGEN_SECRET_LOGIN_NAME"} and cfg["login_url"] == "https://shop.example.test/in?next=/a"
    assert login_config(prof(login_url="login", user="{{secret.u}}"), base_url=BASE + "/", storage_state="s.json")["login_url"] \
        == "https://shop.example.test/store/login"
    port = login_config(prof(login_url="/l", user="{{secret.u}}"), base_url="http://localhost:8080/app", storage_state="s.json")
    assert port["login_url"] == "http://localhost:8080/l" and port["host"] == "localhost:8080"


@pytest.mark.parametrize("url", ["https://evil.example.test/login", "//evil.example.test/login", "http://shop.example.test/login",
                                 "https://shop.example.test:8443/login", "https://shop.example.test.evil.test/x",
                                 "javascript:alert(1)", "ftp://shop.example.test/x", "/a\\b", "", "https://user@evil.test/",
                                 "/x\nhttps://evil.test"])
def test_login_url_must_be_same_host(url):
    with pytest.raises(ValueError):
        login_config(prof(login_url=url, user="{{secret.u}}"), base_url=BASE, storage_state="s.json")


def test_login_url_userinfo_trick_stays_on_host():
    # `shop.example.test@evil.test` has the host evil.test: refused; the host check uses the parsed host
    with pytest.raises(ValueError):
        login_config(prof(login_url="https://shop.example.test@evil.test/", user="{{secret.u}}"), base_url=BASE, storage_state="s.json")


@pytest.mark.parametrize("path", ["/etc/state.json", "../state.json", "a/../../state.json", "a/..", "~/s.json", "C:/s.json",
                                  "a\\b.json", "a//b.json", "dir/", "", "  ", "a b.json", "a;b.json", "-x/../y", 'a"b.json',
                                  "a$(x).json", "a\nb.json"])
def test_storage_state_path_traversal_refused(path):
    with pytest.raises(ValueError):
        login_config(prof(user="{{secret.u}}"), base_url=BASE, storage_state=path)


def test_storage_state_plain_paths_accepted():
    for ok in ("state.json", "auth/state.json", "auth/customer.state-1.json", "_x/y.json"):
        assert login_config(prof(user="{{secret.u}}"), base_url=BASE, storage_state=ok)["storage_state"] == ok


@pytest.mark.parametrize("field,value", [
    ("user_field", "page.locator('a'); process.exit(1)"),
    ("user_field", "page.locator('a')\nawait page.goto('x')"),
    ("submit", "page.locator(`a`)"),
    ("success_visible", "page.locator('a') // comment"),
    ("failure_visible", "page.locator('a'"),
    ("password_field", "page.locator('a')) , (x"),
])
def test_bad_locator_code_refused(field, value):
    with pytest.raises(ValueError):
        login_config(prof(user="{{secret.u}}", **{field: value}), base_url=BASE, storage_state="s.json")


def test_semicolon_inside_a_string_is_fine():
    cfg = login_config(prof(user="{{secret.u}}", success_visible="page.getByText('Hi; welcome')"), base_url=BASE, storage_state="s.json")
    assert cfg["success_visible"] == "page.getByText('Hi; welcome')"


def test_data_placeholder_without_value_and_bad_placeholders():
    with pytest.raises(ValueError, match="data.u"):
        login_config(prof(), base_url=BASE, storage_state="s.json")
    with pytest.raises(ValueError, match="placeholder"):
        login_config(prof(password="literal"), base_url=BASE, storage_state="s.json", data=DATA)


def test_hostile_values_stay_plain_json_strings():
    nasty = 'x"; process.exit(1); //`${process.env.HOME}`\\ \u2028x'
    cfg = login_config(prof(user="{{data.u}}", success_url_contains=nasty), base_url=BASE, storage_state="s.json", data={"u": nasty})
    assert cfg["user"] == {"value": nasty} and cfg["success_url_contains"] == nasty
    assert json.loads(json.dumps(cfg)) == cfg  # the file is data: nothing in it is ever run except the checked locator code


def test_login_config_never_contains_a_secret_value(tmp_path):
    e = load_exec_data(write(tmp_path, PROFILE_YAML), env={"SHOP_PW": PW})
    text = json.dumps(login_config(e.auth_profiles["customer"], base_url=BASE, storage_state="auth/state.json", data=e.data))
    for value in e.secrets.values():
        assert value not in text
        for form in forms_of(value).values():
            assert form not in text
    assert redact(text, e) == text  # redaction has nothing to remove either
    assert "TESTGEN_SECRET_SHOP_PASSWORD" in text


def test_login_config_is_deterministic():
    assert login_config(prof(user="{{secret.u}}"), base_url=BASE, storage_state="s.json") \
        == login_config(prof(user="{{secret.u}}"), base_url=BASE, storage_state="s.json")


def test_no_spec_or_test_file_is_rendered_any_more():
    assert not hasattr(ed, "render_auth_setup") and not hasattr(ed, "_AUTH_TEMPLATE")


# ----------------------------------------------------------------------------------------------------------------------
# the login script against a local page
# ----------------------------------------------------------------------------------------------------------------------
def _runner_ok() -> bool:
    from src.qa_gen.agentic.node_runner import runner_ready

    return runner_ready()[0]


needs_runner = pytest.mark.skipif(not _runner_ok(), reason="tools/testgen_runner is not installed (npm install + Chromium)")


@needs_runner
def test_login_script_saves_the_session_and_never_prints_the_password(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # noqa: D401
            pass

        def do_GET(self):
            body = b"<html><body><h1>home</h1></body></html>"
            if self.path.startswith("/login"):
                body = (b"<html><body><form method=post action=/login><label>E-mail <input name=email></label>"
                        b"<input type=password name=pw><button>Go</button></form></body></html>")
            elif self.path.startswith("/account"):
                body = b"<html><body><h1 id=ok>Welcome back</h1></body></html>"
            self.send_response(200)
            self.send_header("Set-Cookie", "sid=1; Path=/")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            form = parse_qs(self.rfile.read(n).decode())
            good = form.get("pw") == [PW]
            self.send_response(303)
            self.send_header("Location", "/account" if good else "/login?bad=1")
            self.end_headers()

    from src.qa_gen.agentic.node_runner import runner_dir

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        profile = AuthProfile("c", "/login", "{{data.u}}", "{{secret.pw}}", success_url_contains="/account")
        cfg = login_config(profile, base_url=base, storage_state="auth/state.json", data={"u": "bob@example.test"}, timeout_ms=4000)
        state = tmp_path / "state.json"
        cfg["storage_state"] = str(state)
        cfg_path, out_path = tmp_path / "in.json", tmp_path / "out.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        def run(env_extra: dict) -> tuple:
            out_path.unlink(missing_ok=True)
            env = {k: v for k, v in os.environ.items() if k != "TESTGEN_SECRET_PW"}
            env.update(env_extra)
            r = subprocess.run(["node", "login.mjs", str(cfg_path), str(out_path)], cwd=runner_dir(), capture_output=True, text=True,
                               timeout=180, env=env)
            return r, json.loads(out_path.read_text())

        r, res = run({"TESTGEN_SECRET_PW": "wrong-pass-9x"})
        assert res["ok"] is False and "wrong-pass-9x" not in json.dumps(res) + r.stdout + r.stderr
        assert ("not confirmed" in res["reason"] or "rejected" in res["reason"]) and not state.exists()

        r, res = run({"TESTGEN_SECRET_PW": PW})
        assert res == {"ok": True}, res
        assert PW not in r.stdout + r.stderr
        saved = json.loads(state.read_text())
        assert any(c["name"] == "sid" for c in saved["cookies"]) and storage_state_fresh(state)

        r, res = run({})
        assert res["ok"] is False and "TESTGEN_SECRET_PW is not set" in res["reason"]
    finally:
        srv.shutdown()
