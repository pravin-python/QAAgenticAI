from __future__ import annotations

"""
Phase 5D item 6 (multi-layer failure triage down to file:line@commit) and Phase 5B item 3 (vision screenshot triage).

The planted-bug test starts a real local HTTP server from a COPY of the fake storefront that lives in a throwaway git
repository, plants a coupon validation bug, runs the checkout gate and checks that the triage names the culprit file, the
exact line and the commit that last touched it. No live shop, real framework or live vision model is involved.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.execution.playwright_runner import CheckoutFixture, HttpCheckoutDriver, HttpFixtureAdapter, run_checkout_gate
from src.execution.triage_loop import (
    git_blame_commit,
    parse_stack_frames,
    record_triage_lesson,
    to_repo_relative,
    triage_layers,
)
from src.execution.vision_triage import (
    DISCLAIMER,
    VISION_DIAGNOSES,
    analyze_failure_screenshot,
    build_vision_client,
    load_vision_config,
    parse_vision_answer,
)
from src.ingestion.lesson_gate import CANDIDATE
from src.ingestion.living_memory import record_lesson
from src.qa_gen.test_feedback import parse_junit

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fake_storefront.py"
PLANTED = "PLANTED-BUG: the lookup key"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


def _planted_repo(tmp_path: Path):
    """A git repo holding a copy of the storefront. The planted line is first committed in its FIXED form, then the buggy
    form lands in a second commit, so `git blame` of that line must name the second commit."""
    repo = tmp_path / "shop_repo"
    repo.mkdir()
    src = FIXTURE.read_text(encoding="utf-8")
    bad_line = next(l for l in src.splitlines() if PLANTED in l)
    good_line = '            return code in rules, "ok"'
    (repo / "fake_storefront.py").write_text(src.replace(bad_line, good_line), encoding="utf-8")
    for cmd in (["init"], ["config", "user.email", "t@t"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "fixed validator"]):
        _git(repo, *cmd)
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "fake_storefront.py").write_text(src, encoding="utf-8")
    _git(repo, "commit", "-am", "break the coupon lookup key")
    second = _git(repo, "rev-parse", "HEAD")
    line_no = next(i for i, l in enumerate(src.splitlines(), 1) if PLANTED in l)
    return repo, first, second, line_no


def _load_copy(repo: Path):
    spec = importlib.util.spec_from_file_location("fake_storefront_copy", repo / "fake_storefront.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fake_storefront_copy"] = mod
    spec.loader.exec_module(mod)
    return mod


def _summary(res, **extra):
    return {"run_id": "run_x", "status": "failed", "cases": parse_junit(res["junit_xml"]), "network_errors": res["network_errors"], "api_responses": res["api_responses"],
            "console_errors": res["console_errors"], "price_integrity": res["price_integrity"], **extra}


# ----------------------------------------------------------------------------------------------- planted bug
def test_planted_coupon_bug_pinpoints_culprit_file_line_and_commit(tmp_path: Path):
    repo, first, second, line_no = _planted_repo(tmp_path)
    assert _git(repo, "rev-parse", "HEAD~1") == first and git_blame_commit(repo, "fake_storefront.py", line_no) == second[:12]
    mod = _load_copy(repo)
    with mod.FakeStorefront(["coupon_crash"]) as fs:
        fx = CheckoutFixture(HttpFixtureAdapter(fs.base_url), run_id="p1", scenario={"customer": "guest", "product": "simple"})
        res = run_checkout_gate(fs.base_url, driver=HttpCheckoutDriver(fs.base_url), artifacts_dir=tmp_path / "run", scenario={"customer": "guest", "product": "simple"},
                                fixture=fx, step_ids=["CG-03"])
        assert res["status"] == "failed" and fs.log_lines
        triage = triage_layers(_summary(res), repo_root=repo, server_logs=fs.log_lines)

    assert triage["layer"] == "api_5xx" and triage["read_only"] is True
    c = triage["culprit"]
    assert c["file"] == "fake_storefront.py" and c["line"] == line_no and c["via"] == "stack_frame"
    assert c["commit"] == second[:12] and c["commit_via"] == "git_blame"
    assert c["span"] == f"fake_storefront.py:{line_no}@{second[:12]}" and "rules[code.lower()]" in c["snippet"]
    assert any("/api/cart/coupon" in e for e in triage["failing_endpoints"])
    assert not (tmp_path / "wiki").exists()  # triage wrote no lesson, no wiki page


def test_without_a_stack_trace_the_graph_blame_trace_still_points_at_the_file_and_line(tmp_path: Path):
    repo, _first, second, line_no = _planted_repo(tmp_path)
    seen = []

    def fake_graph(operation, target, depth=2):
        seen.append((operation, target))
        if operation == "route_trace":
            return {"matched_nodes": [{"node_id": "n9", "name": "validate_coupon", "source_path": "fake_storefront.py", "line_start": line_no, "line_end": line_no + 1},
                                      {"node_id": "n1", "name": "unrelated", "source_path": "fake_storefront.py", "line_start": 5}], "edges": []}
        return {"edges": []}

    summary = {"run_id": "r", "status": "failed", "network_errors": [{"url": "http://127.0.0.1:1/api/cart/coupon", "status": 500, "method": "POST"}],
               "cases": [{"name": "CG-03: Promo code and tax calculation", "status": "failed", "message": "coupon FREE100 refused"}]}
    triage = triage_layers(summary, repo_root=repo, graph_fn=fake_graph)
    assert ("route_trace", "/api/cart/coupon") in seen and triage["graph_used"] is True
    c = triage["culprit"]
    assert c["via"] == "graph" and c["file"] == "fake_storefront.py" and c["line"] == line_no and c["commit"] == second[:12]
    assert triage["layer"] == "api_5xx"


def test_graph_plugin_culprit_upgrades_api_5xx_to_framework_plugin(tmp_path: Path):
    repo = tmp_path / "m2"
    plugin = repo / "app/code/Acme/Promo/Plugin/CouponPlugin.php"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("<?php\nclass CouponPlugin {\n  public function beforeApply() { throw new \\Exception('boom'); }\n}\n", encoding="utf-8")
    for cmd in (["init"], ["config", "user.email", "t@t"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "add coupon plugin"]):
        _git(repo, *cmd)
    sha = _git(repo, "rev-parse", "HEAD")[:12]

    def fake_graph(operation, target, depth=2):
        if operation == "plugins_for":
            return {"edges": [{"evidence_span": f"app/code/Acme/Promo/Plugin/CouponPlugin.php:3@{sha}", "edge_kind": "plugins_for"}]}
        return {"edges": []}

    t = triage_layers({"status": "failed", "network_errors": [{"url": "http://shop/rest/V1/carts/mine/coupons/SAVE10", "status": 500}], "cases": []},
                      repo_root=repo, graph_fn=fake_graph)
    assert t["layer"] == "framework_plugin" and t["graph_used"] is True
    assert t["culprit"]["via"] == "graph" and t["culprit"]["span"] == f"app/code/Acme/Promo/Plugin/CouponPlugin.php:3@{sha}"


def test_graph_failure_is_reported_not_raised(tmp_path: Path):
    def boom(*a, **k):
        raise RuntimeError("no active snapshot")

    t = triage_layers({"status": "failed", "network_errors": [{"url": "http://x/api/a", "status": 500}], "cases": []}, graph_fn=boom)
    assert t["layer"] == "api_5xx" and t["culprit"] is None and "no active snapshot" in (t["graph_error"] or "")


# ----------------------------------------------------------------------------------------------- the layers
def test_framework_plugin_layer_from_a_php_trace(tmp_path: Path):
    repo = tmp_path / "magento"
    plugin = repo / "app/code/Acme/Coupon/Plugin/ApplyCouponPlugin.php"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("<?php\n// line 2\nclass ApplyCouponPlugin {\n  function aroundSave() {\n    return $this->rule[$code]; // line 5\n  }\n}\n", encoding="utf-8")
    for cmd in (["init"], ["config", "user.email", "t@t"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "plugin"]):
        _git(repo, *cmd)
    sha = _git(repo, "rev-parse", "HEAD")[:12]
    log = ("[2026-01-01] main.CRITICAL: Undefined index: SAVE10 {\"exception\":\"[object] (ErrorException(code: 0): Undefined index at "
           "/var/www/html/app/code/Acme/Coupon/Plugin/ApplyCouponPlugin.php:5)\n[stacktrace]\n"
           "#0 /var/www/html/app/code/Acme/Coupon/Plugin/ApplyCouponPlugin.php(5): Magento\\Framework\\App\\ErrorHandler->handler()\n"
           "#1 /var/www/html/vendor/magento/framework/Interception/Interceptor.php(135): Acme\\Coupon\\Plugin\\ApplyCouponPlugin->aroundSave()\n"
           "#2 /var/www/html/generated/code/Magento/Quote/Model/CouponManagement/Interceptor.php(23): x()")
    t = triage_layers({"status": "failed", "network_errors": [{"url": "http://shop/rest/V1/carts/mine/coupons/SAVE10", "status": 500, "method": "PUT"}], "cases": []},
                      repo_root=repo, server_logs=log)
    assert t["layer"] == "framework_plugin"
    assert t["culprit"]["span"] == f"app/code/Acme/Coupon/Plugin/ApplyCouponPlugin.php:5@{sha}"
    assert all("vendor" not in f and "generated" not in f for f in t["stack_frames"])  # vendor and generated frames are context, never the culprit


def test_db_error_layer_wins_over_a_plain_500():
    log = "SQLSTATE[23000]: Integrity constraint violation: 1062 Duplicate entry 'ORD-1' for key 'increment_id'"
    t = triage_layers({"status": "failed", "network_errors": [{"url": "http://shop/api/orders", "status": 500}], "cases": []}, server_logs=log)
    assert t["layer"] == "db_error" and {l["layer"] for l in t["layers"]} == {"db_error", "api_5xx"}
    assert "Duplicate entry" in t["layers"][0]["evidence"][0] or "Integrity constraint" in t["layers"][0]["evidence"][0]


def test_ui_selector_visual_only_price_and_4xx_layers():
    selector = triage_layers({"status": "failed", "network_errors": [], "console_errors": [],
                              "cases": [{"name": "CG-06", "status": "failed", "message": "Timeout 30000ms exceeded. waiting for locator('[data-testid=place-order]')"}]})
    assert selector["layer"] == "ui_selector" and selector["culprit"] is None
    blank = triage_layers({"status": "failed", "cases": [{"name": "CG-01", "status": "failed", "message": "expected truthy value"}]},
                          vision_note={"diagnosis": "blank_screen", "summary": "white page"})
    assert blank["layer"] == "visual_only" and "vision_triage" in blank["hint"]
    assert blank["vision_note"] == {"read_only": True, "citable": False, "can_create_lesson": False, "summary": "blank_screen"} and blank["culprit"] is None
    price = triage_layers({"status": "failed", "price_integrity": {"ok": False, "violations": ["grand_total_equation: shown 36.01, expected 36.00"]}, "cases": []})
    assert price["layer"] == "price_integrity" and "36.01" in price["layers"][0]["evidence"][0]
    client_err = triage_layers({"status": "failed", "network_errors": [{"url": "http://x/api/cart/coupon", "status": 422}], "cases": []})
    assert client_err["layer"] == "api_4xx"
    assert triage_layers({"status": "passed", "cases": []})["layer"] == "unknown"


def test_frame_parsers_and_path_mapping(tmp_path: Path):
    py = 'Traceback (most recent call last):\n  File "/srv/app/main.py", line 4, in run\n  File "/srv/app/rules.py", line 9, in check\nKeyError: 1'
    assert [(f["file"], f["line"]) for f in parse_stack_frames(py)] == [("/srv/app/rules.py", 9), ("/srv/app/main.py", 4)]  # innermost first
    php = "#0 /var/www/a/Foo.php(12): bar()\n#1 /var/www/a/Baz.php(3): foo()"
    assert [(f["file"], f["line"]) for f in parse_stack_frames(php)] == [("/var/www/a/Foo.php", 12), ("/var/www/a/Baz.php", 3)]
    node = "Error: x\n    at validate (/app/src/coupon.js:41:13)\n    at /app/src/cart.ts:7:2"
    assert {(f["file"], f["line"]) for f in parse_stack_frames(node)} == {("/app/src/coupon.js", 41), ("/app/src/cart.ts", 7)}
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "coupon.js").write_text("x", encoding="utf-8")
    assert to_repo_relative("/app/src/coupon.js", tmp_path) == "src/coupon.js" and to_repo_relative("/app/src/other.js", tmp_path) is None
    assert to_repo_relative("/app/src/other.js", None) == "/app/src/other.js"
    assert git_blame_commit(tmp_path, "src/coupon.js", 1) is None  # not a repository: no commit, no error


# ----------------------------------------------------------------------------------------------- lessons only through the gate
def test_triage_lesson_goes_through_the_two_confirmation_gate(tmp_path: Path):
    repo, _first, second, line_no = _planted_repo(tmp_path)
    settings = SimpleNamespace(wiki_dir=tmp_path / "wiki")
    triage = triage_layers({"status": "failed", "network_errors": [{"url": "http://x/api/cart/coupon", "status": 500}], "cases": []}, repo_root=repo,
                           server_logs=f'Traceback (most recent call last):\n  File "{repo / "fake_storefront.py"}", line {line_no}, in validate_coupon\nKeyError: \'valid10\'')
    assert triage["culprit"]["span"].endswith(f":{line_no}@{second[:12]}")
    failed = {"run_id": "run_fail", "status": "failed", "totals": {"failed": 1}}
    common = dict(module_slug="checkout", symptom="Valid coupon answered HTTP 500", root_cause="The coupon rules lookup used a lower-cased key so every real code raised KeyError",
                  fix="Look the code up with its original case", test_ref="checkout_e2e_gate::CG-03", settings=settings)
    first = record_triage_lesson("demo", triage, failed_run=failed, passed_run={"run_id": "run_pass_1", "status": "passed", "totals": {"failed": 0}}, **common)
    assert first["status"] == CANDIDATE and first["confirmation_count"] == 1 and not (settings.wiki_dir / "demo" / "lessons" / "checkout.md").exists()
    # the 2nd confirmation comes from a different run on a different commit (the fix was re-verified after another change)
    later = {**triage, "culprit": {**triage["culprit"], "span": triage["culprit"]["span"].rsplit("@", 1)[0] + "@feedbee0001"}}
    second_ok = record_triage_lesson("demo", later, failed_run=failed, passed_run={"run_id": "run_pass_2", "status": "passed", "totals": {"failed": 0}}, **common)
    assert second_ok["status"] == "admitted" and second_ok["confirmation_count"] == 2
    page = (settings.wiki_dir / "demo" / "lessons" / "checkout.md").read_text(encoding="utf-8")
    assert "lower-cased key" in page and f"fake_storefront.py:{line_no}" in page


def test_triage_lesson_needs_a_real_code_culprit_and_never_a_vision_hint(tmp_path: Path):
    settings = SimpleNamespace(wiki_dir=tmp_path / "wiki")
    base = dict(module_slug="checkout", symptom="CTA blocked", root_cause="An overlay covered the place order button after the cookie banner change", fix="z-index fix",
                test_ref="checkout::CG-06", failed_run={"status": "failed", "run_id": "a"}, passed_run={"status": "passed", "run_id": "b", "totals": {"failed": 0}}, settings=settings)
    assert record_triage_lesson("demo", {"culprit": None}, **base)["status"] == "rejected_unconfirmed"
    assert record_triage_lesson("demo", {"culprit": {"span": "failure.png:1@abc1234", "via": "vision"}}, **base)["status"] == "rejected_unconfirmed"
    no_commit = {"culprit": {"span": "src/a.py:3@unknown", "via": "stack_frame"}}
    assert "no commit" in record_triage_lesson("demo", no_commit, **base)["reason"]
    assert not (settings.wiki_dir / "demo" / "lessons").exists()


# ----------------------------------------------------------------------------------------------- vision triage
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class FakeVision:
    model = "fake-vl"

    def __init__(self, answer):
        self.answer, self.seen = answer, []

    def describe(self, image_bytes, mime_type, prompt):
        self.seen.append((len(image_bytes), mime_type, prompt))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _shot(tmp_path: Path) -> Path:
    p = tmp_path / "failure.png"
    p.write_bytes(PNG)
    return p


def test_vision_note_is_read_only_not_citable_and_cannot_create_a_lesson(tmp_path: Path):
    answer = ('Sure! {"diagnosis": "blocked_cta", "confidence": 0.84, "summary": "A cookie banner covers the Place Order button. see app/Cart.php:12@abc1234", '
              '"evidence": ["banner text: Accept all cookies", "button at bottom is under the banner", "src/pay.py:9-12@deadbee"]}')
    client = FakeVision(answer)
    out = analyze_failure_screenshot(_shot(tmp_path), client=client, context={"step": "CG-06", "url": "http://127.0.0.1:3000/checkout"})
    assert out["status"] == "ok" and out["diagnosis"] == "blocked_cta" and out["confidence"] == 0.84 and out["model"] == "fake-vl"
    assert out["read_only"] is True and out["citable"] is False and out["can_create_lesson"] is False and out["source_kind"] == "vision_triage_note"
    assert "@abc1234" not in json.dumps(out) and "@deadbee" not in json.dumps(out) and "[citation-like text removed]" in out["summary"]
    note = Path(out["note_file"])
    text = note.read_text(encoding="utf-8")
    assert note.name == "vision_triage.md" and "READ-ONLY TRIAGE NOTE" in text and DISCLAIMER in text and "blocked_cta" in text
    assert json.loads((tmp_path / "vision_triage.json").read_text(encoding="utf-8"))["can_create_lesson"] is False
    assert client.seen[0][1] == "image/png" and "UNTRUSTED" in client.seen[0][2] and "CG-06" in client.seen[0][2]

    # even if someone tries, the gate refuses a lesson whose evidence is that note or that screenshot
    s = SimpleNamespace(wiki_dir=tmp_path / "wiki")
    for evidence in (str(note), str(tmp_path / "failure.png")):
        r = record_lesson("demo", "checkout", symptom="CTA blocked", root_cause="A cookie banner overlay covers the place order button", fix="move the banner",
                          evidence_span=evidence, test_ref="checkout::CG-06", verified_by_test=True, settings=s, run_id="r1")
        assert r["status"] == CANDIDATE and "not code evidence" in r["reasons"][0]
    assert not (s.wiki_dir / "demo" / "lessons" / "checkout.md").exists()


def test_vision_answer_validation():
    assert parse_vision_answer("no json here") is None and parse_vision_answer("{broken") is None and parse_vision_answer("[1]") is None
    p = parse_vision_answer('{"diagnosis": "TOTALLY_MADE_UP", "confidence": 7, "summary": "x", "evidence": "single string"}')
    assert p["diagnosis"] == "unknown" and p["confidence"] == 1.0 and p["evidence"] == ["single string"]
    assert parse_vision_answer('{"diagnosis": "blank_screen", "confidence": "high"}')["confidence"] == 0.0
    assert set(VISION_DIAGNOSES) >= {"blank_screen", "blocked_cta", "broken_layout"}


def test_vision_degrades_gracefully(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for k in ("NVIDIA_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "VISION_PROVIDER", "VISION_MODEL", "OLLAMA_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    settings = SimpleNamespace(providers_config_path=ROOT / "providers.yaml")
    assert analyze_failure_screenshot(tmp_path / "nope.png", client=FakeVision("{}"))["status"] == "skipped_no_image"
    shot = _shot(tmp_path)
    no_key = analyze_failure_screenshot(shot, settings=settings)  # real providers.yaml, no API key anywhere
    assert no_key["status"] == "skipped_no_key" and "NVIDIA_API_KEY" in no_key["message"] and no_key["can_create_lesson"] is False
    assert build_vision_client(settings) is None
    assert not (tmp_path / "vision_triage.md").exists()  # nothing written when nothing was analysed

    empty = tmp_path / "providers_novision.yaml"
    empty.write_text("providers:\n  p:\n    kind: openai_compatible\n    api_key_env: X\n    llm:\n      default_model: m\n", encoding="utf-8")
    assert analyze_failure_screenshot(shot, settings=SimpleNamespace(providers_config_path=empty))["status"] == "skipped_no_model"
    assert analyze_failure_screenshot(shot, settings=SimpleNamespace(providers_config_path=tmp_path / "missing.yaml"))["status"] == "skipped_no_model"

    assert analyze_failure_screenshot(shot, client=FakeVision(RuntimeError("503 from provider")))["status"] == "error"
    assert analyze_failure_screenshot(shot, client=FakeVision("I cannot help"))["status"] == "invalid_response"
    big = tmp_path / "big.png"
    big.write_bytes(b"0" * 5_000_001)
    assert analyze_failure_screenshot(big, client=FakeVision("{}"))["status"] == "skipped_image_too_large"
    assert analyze_failure_screenshot(shot, client=FakeVision('{"diagnosis":"blank_screen","confidence":0.5}'), write_note=False)["note_file"] is None


def test_providers_yaml_has_the_additive_vision_model_key(monkeypatch: pytest.MonkeyPatch):
    for k in ("NVIDIA_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "VISION_PROVIDER", "VISION_MODEL"):
        monkeypatch.delenv(k, raising=False)  # other tests (or a loaded .env) may have put real keys into the process environment
    cfg = load_vision_config(SimpleNamespace(providers_config_path=ROOT / "providers.yaml"))
    assert cfg["configured"] and cfg["provider"] == "nvidia" and cfg["model"] and cfg["key_present"] is False
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    with_key = load_vision_config(SimpleNamespace(providers_config_path=ROOT / "providers.yaml"))
    assert with_key["key_present"] is True and build_vision_client(SimpleNamespace(providers_config_path=ROOT / "providers.yaml")) is not None
    monkeypatch.setenv("VISION_PROVIDER", "gemini")
    assert load_vision_config(SimpleNamespace(providers_config_path=ROOT / "providers.yaml"))["provider"] == "gemini"
    # the key must not break the normal provider loader
    from src.providers.models import ProvidersFileConfig
    import yaml

    parsed = ProvidersFileConfig.model_validate(yaml.safe_load((ROOT / "providers.yaml").read_text(encoding="utf-8")))
    assert parsed.providers["nvidia"].llm.default_model


# ----------------------------------------------------------------------------------------------- gate on a subset still builds its prerequisites
def test_a_subset_run_builds_the_state_of_the_steps_it_skips(tmp_path: Path):
    from tests.fake_storefront import FakeStorefront

    sc = {"customer": "guest", "product": "simple"}
    for steps in (["CG-03"], ["CG-05"], ["CG-07"], ["CG-06", "CG-07"]):
        with FakeStorefront() as fs:
            fx = CheckoutFixture(HttpFixtureAdapter(fs.base_url), run_id="s", scenario=sc)
            res = run_checkout_gate(fs.base_url, driver=HttpCheckoutDriver(fs.base_url), artifacts_dir=tmp_path / "_".join(steps), scenario=sc, fixture=fx, step_ids=steps,
                                    options={"tax_rates": {"110001": 18, "560001": 12}})
            assert [s["step_id"] for s in res["steps"]] == steps and res["status"] == "passed" and res["prelude_errors"] == [], (steps, res["prelude_errors"])
            if "CG-07" in steps:
                stock = next(a for s in res["steps"] if s["step_id"] == "CG-07" for a in s["assertions"] if a["name"] == "stock_decremented_by_ordered_qty")
                assert stock["ok"] is True
