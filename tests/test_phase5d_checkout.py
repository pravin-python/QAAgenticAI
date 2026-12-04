from __future__ import annotations

"""
Phase 5D: checkout permutation matrix, impact-based selection, the math/price-integrity oracle, response capture,
sandbox payment filler, async webhook check, isolated fixture and the 7-step gate, against a LOCAL fake storefront.

Not covered here (nothing to run it against): a live Magento/Shopify/WooCommerce shop, a real payment sandbox and a real
browser. The Playwright driver is only checked to degrade with a clear skip message.
"""

import hashlib
import hmac
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.execution.playwright_runner import (
    CartLine,
    CartTotals,
    CheckoutFixture,
    ExecutionSafetyError,
    HttpCheckoutDriver,
    HttpFixtureAdapter,
    PlaywrightCheckoutDriver,
    ResponseCapture,
    SANDBOX_CARDS,
    _urlopen,
    build_webhook_event,
    deliver_webhook,
    fill_sandbox_payment,
    playwright_available,
    run_checkout_gate,
    run_checkout_gate_in_browser,
    save_failure_artifacts,
    sign_webhook_payload,
    tier_unit_price,
    to_money,
    totals_from_payload,
    verify_multi_currency,
    verify_payment_webhook,
    verify_price_integrity,
    wait_for_order_status,
)
from src.frameworks.playbooks import (
    CHECKOUT_DIMENSIONS,
    CHECKOUT_GATE_STEPS,
    checkout_full_matrix_size,
    checkout_pairwise_matrix,
    get_playbook,
    pairwise_combinations,
    render_playbook_playwright_spec,
)
from src.qa_gen.checkout_impact import classify_change, select_impacted_checkout_tests
from src.qa_gen.test_generator import select_impacted_checkout_tests as generator_hook
from tests.fake_storefront import FakeStorefront

D = Decimal
SCENARIO = {"customer": "guest", "product": "simple"}
OPTS = {"tax_rates": {"110001": 18, "560001": 12}}


# ----------------------------------------------------------------------------------------------- matrix and playbook
def test_pairwise_matrix_covers_every_valid_pair_and_the_special_rows():
    rows = checkout_pairwise_matrix()
    names = list(CHECKOUT_DIMENSIONS)
    seen = set()
    for r in rows:
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                seen.add(((a, r[a]), (b, r[b])))
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            for va in CHECKOUT_DIMENSIONS[a]:
                for vb in CHECKOUT_DIMENSIONS[b]:
                    if (a, va, b, vb) == ("customer", "guest", "cart_state", "saved_out_of_stock"):
                        continue  # a guest has no saved cart: excluded by the constraint
                    assert ((a, va), (b, vb)) in seen, (a, va, b, vb)
    assert not any(r["customer"] == "guest" and r["cart_state"] == "saved_out_of_stock" for r in rows)
    assert any("zero_gateway" in r["risk_tags"] and r["discount"] == "coupon_100pct" and r["shipping"] == "free" and r["payment"] == "stripe_card" for r in rows)
    assert any(r["cart_state"] == "saved_out_of_stock" and r["payment"] == "cod" for r in rows)
    assert [r["scenario_id"] for r in rows] == [f"CHK-P{i:02d}" for i in range(1, len(rows) + 1)]
    assert len(rows) < checkout_full_matrix_size() // 4  # pairwise is a small fraction of the exhaustive matrix (computed, not assumed)
    assert checkout_pairwise_matrix() == rows  # deterministic


def test_pairwise_generator_respects_constraints_on_a_tiny_input():
    rows = pairwise_combinations({"a": ["1", "2"], "b": ["x", "y"], "c": ["p", "q"]}, constraints=[lambda r: not (r.get("a") == "1" and r.get("b") == "y")])
    assert not any(r["a"] == "1" and r["b"] == "y" for r in rows) and len(rows) <= 6


def test_seven_step_gate_is_data_in_the_playbook():
    ids = [s.step_id for s in CHECKOUT_GATE_STEPS]
    assert ids == [f"CG-0{i}" for i in range(1, 8)]
    titles = " | ".join(s.title.lower() for s in CHECKOUT_GATE_STEPS)
    for word in ("product discovery", "cart", "promo", "auth", "shipping and payment", "order placement", "inventory"):
        assert word in titles
    placed = next(s for s in CHECKOUT_GATE_STEPS if s.step_id == "CG-06")
    assert any(a.get("double_click") for a in placed.actions) and "double_click_prevented" in placed.assertions
    pb = get_playbook("checkout_e2e_gate")
    assert [s.step_id for s in pb.steps] == ids
    assert "CG-06" in render_playbook_playwright_spec("checkout_e2e_gate", framework="magento2")


# ----------------------------------------------------------------------------------------------- impact selection
def test_dummy_shipping_change_selects_only_the_shipping_scenarios():
    r = select_impacted_checkout_tests(["app/code/Acme/Shipping/Model/Carrier/FlatRate.php", "README.md"])
    assert list(r["surfaces"]) == ["shipping"] and r["affected_dimensions"] == ["shipping"]
    assert r["scenario_ids"] and len(r["scenario_ids"]) < r["pairwise_matrix_size"] / 2
    assert all(s["shipping"] == "flat_rate" for s in r["scenarios"])
    assert r["gate_steps"] == ["CG-03", "CG-05"]
    assert r["graph_used"] is False and "README.md" in r["ignored_files"]


def test_discount_change_includes_the_zero_gateway_row_and_a_payment_change_includes_every_method():
    d = select_impacted_checkout_tests(["app/code/Acme/Promo/Model/CouponValidator.php"])
    assert list(d["surfaces"]) == ["discount"] and any("zero_gateway" in s["risk_tags"] for s in d["scenarios"])
    p = select_impacted_checkout_tests(["src/Payment/StripeWebhookController.php"])
    assert {s["payment"] for s in p["scenarios"]} >= {"stripe_card", "upi"} and "CG-06" in p["gate_steps"]


def test_non_checkout_change_selects_nothing_and_unknown_wiring_falls_back_flagged():
    none = select_impacted_checkout_tests(["docs/guide.md", "tests/test_x.py", "assets/logo.png"])
    assert none["selected_count"] == 0 and none["gate_steps"] == [] and "no checkout surface" in none["summary"]
    wiring = select_impacted_checkout_tests(["app/code/Acme/Misc/etc/di.xml"])
    assert wiring["baseline_fallback"] is True and wiring["selected_count"] == 1 and wiring["unresolved_wiring_files"] == ["app/code/Acme/Misc/etc/di.xml"]


def test_di_xml_is_resolved_through_the_graph_blast_radius():
    calls = []

    def fake_graph(operation, target, depth=2):
        calls.append((operation, target))
        return {"operation": operation, "affected": [
            {"node_id": "n1", "node_kind": "class", "name": "ShippingInformationManagement", "source_path": "app/code/Acme/Quote/Model/ShippingInformationManagement.php", "min_hop": 1},
            {"node_id": "n2", "node_kind": "class", "name": "Helper", "source_path": "app/code/Acme/Base/Helper/Data.php", "min_hop": 2}]}

    r = select_impacted_checkout_tests(["app/code/Acme/Misc/etc/di.xml"], graph_fn=fake_graph)
    assert calls == [("affected", "app/code/Acme/Misc/etc/di.xml")]
    assert r["graph_used"] is True and "shipping" in r["surfaces"] and r["baseline_fallback"] is False and r["unresolved_wiring_files"] == []
    assert any("graph(affected)" in why and "hop 1" in why for why in r["surfaces"]["shipping"])
    assert "shipping" in r["affected_dimensions"] and any(s["shipping"] == "flat_rate" for s in r["scenarios"])  # the Quote class is also a cart surface

    def boom(*a, **k):
        raise RuntimeError("db down")

    degraded = select_impacted_checkout_tests(["app/code/Acme/Shipping/Model/X.php"], graph_fn=boom)
    assert degraded["graph_used"] is False and "db down" in degraded["graph_error"] and "shipping" in degraded["surfaces"]


def test_diff_keywords_and_the_generator_hook():
    assert classify_change("lib/Helpers.php", "function applyCoupon($code) {}").get("discount")
    assert classify_change("docs/coupon.md", "coupon") == {}
    hook = generator_hook([{"path": "src/util.py", "diff": "def estimate-shipping(): pass"}])
    assert "shipping" in hook["surfaces"]


# ----------------------------------------------------------------------------------------------- math oracle
def _t(sub, disc, tax, ship, grand, cur="USD", lines=None):
    return CartTotals(D(sub), D(disc), D(tax), D(ship), D(grand), cur, lines or [])


def test_money_parsing_across_formats():
    cases = {"$1,234.50": "1234.50", "1.234,50 €": "1234.50", "Rs. 1,299": "1299", "12,5": "12.5", "-5.00": "-5.00", "1,234,567": "1234567", "(3.20)": "-3.20", 7: "7", 0.1: "0.1"}
    for raw, exp in cases.items():
        assert to_money(raw) == D(exp), raw
    for bad in ("", "abc", None, True):
        with pytest.raises(ValueError):
            to_money(bad)


def test_oracle_passes_the_equation_and_fails_a_wrong_total():
    ok = verify_price_integrity(_t("40.00", "4.00", "4.32", "5.00", "45.32"))
    assert ok.ok and ok.expected_grand_total == D("45.32") and ok.delta == 0
    bad = verify_price_integrity(_t("40.00", "4.00", "4.32", "5.00", "45.33"))
    assert not bad.ok and bad.delta == D("0.01") and "grand_total_equation" in bad.violations[0]
    assert verify_price_integrity(_t("40.00", "4.00", "4.32", "5.00", "45.33"), tolerance_minor=1).ok  # explicit 1-cent tolerance


def test_oracle_line_discount_tax_and_cap_rules():
    lines = [CartLine(D("20.00"), 2, D("40.00"), "A"), CartLine(D("9.99"), 3, D("29.97"), "B")]
    assert verify_price_integrity(_t("69.97", "0", "0", "0", "69.97", lines=lines)).ok
    wrong_line = [CartLine(D("20.00"), 2, D("39.00"), "A")]
    r = verify_price_integrity(_t("39.00", "0", "0", "0", "39.00", lines=wrong_line))
    assert not r.ok and any("line_total" in v for v in r.violations)
    assert not verify_price_integrity(_t("50.00", "0", "0", "0", "50.00", lines=[CartLine(D("20.00"), 2, D("40.00"))])).ok  # subtotal != sum of lines
    assert verify_price_integrity(_t("100.00", "10.00", "0", "0", "90.00"), expected_discount_percent=10).ok
    assert not verify_price_integrity(_t("100.00", "9.00", "0", "0", "91.00"), expected_discount_percent=10).ok
    assert verify_price_integrity(_t("100.00", "0", "18.00", "0", "118.00"), expected_tax_rate=18).ok
    assert not verify_price_integrity(_t("100.00", "0", "17.00", "0", "117.00"), expected_tax_rate=18).ok
    capped = verify_price_integrity(_t("10.00", "15.00", "0", "0", "0.00"))
    assert not capped.ok and any("discount_not_above_subtotal" in v for v in capped.violations)
    assert not verify_price_integrity(_t("10.00", "0", "0", "0", "-1.00")).ok


def test_hundred_percent_discount_is_a_zero_gateway_case():
    free = verify_price_integrity(_t("40.00", "40.00", "0", "0", "0.00"), expected_discount_percent=100)
    assert free.ok and free.zero_gateway is True
    with_ship = verify_price_integrity(_t("40.00", "40.00", "0", "5.00", "5.00"))
    assert with_ship.ok and with_ship.zero_gateway is False


def test_rounding_modes_and_zero_and_three_decimal_currencies():
    # 10% of 0.25 = 0.025: half-up -> 0.03, half-even -> 0.02
    t = _t("0.25", "0", "0.03", "0", "0.28")
    assert verify_price_integrity(t, expected_tax_rate=10, rounding="half_up").ok
    assert not verify_price_integrity(t, expected_tax_rate=10, rounding="half_even").ok
    jpy = verify_price_integrity(_t("1000", "100", "90", "500", "1490", cur="JPY"))
    assert jpy.ok
    assert verify_price_integrity(_t("1000", "100", "90", "500", "1491", cur="JPY")).ok is False
    kwd = verify_price_integrity(_t("10.500", "0.500", "0.100", "1.000", "11.100", cur="KWD"))
    assert kwd.ok and kwd.expected_grand_total == D("11.100")


def test_multi_currency_conversion_and_tier_pricing():
    base = _t("100.00", "10.00", "9.00", "5.00", "104.00", cur="USD")
    eur = _t("92.00", "9.20", "8.28", "4.60", "95.68", cur="EUR")
    assert verify_multi_currency(base, "0.92", eur).ok
    off = _t("92.00", "9.20", "8.28", "4.60", "95.90", cur="EUR")
    r = verify_multi_currency(base, "0.92", off)
    assert not r.ok and any("converted_grand_total" in v for v in r.violations)
    drift = _t("92.00", "9.20", "8.28", "4.61", "95.69", cur="EUR")  # one cent of rounding drift is tolerated, two are not
    assert verify_multi_currency(base, "0.92", drift, tolerance_minor=1).ok
    assert not verify_multi_currency(base, "0.92", _t("92.00", "9.20", "8.28", "4.63", "95.71", cur="EUR"), tolerance_minor=1).ok
    tiers = [(1, "10.00"), (10, "9.00"), (50, "8.00")]
    assert tier_unit_price(1, tiers, "10.00") == D("10.00") and tier_unit_price(10, tiers, "10.00") == D("9.00") and tier_unit_price(75, tiers, "10.00") == D("8.00")


def test_totals_are_read_from_common_payload_shapes():
    generic = totals_from_payload({"items": [{"sku": "A", "price": "20.00", "qty": 2, "line_total": "40.00"}],
                                   "totals": {"subtotal": "40.00", "discount": "4.00", "tax": "0", "shipping": "5.00", "grand_total": "41.00", "currency": "USD"}})
    assert generic.grand_total == D("41.00") and generic.lines[0].line_total == D("40.00") and verify_price_integrity(generic).ok
    magento = totals_from_payload({"total_segments": [{"code": "subtotal", "value": 100}, {"code": "discount", "value": -10}, {"code": "shipping", "value": 5},
                                                      {"code": "tax", "value": 8.1}, {"code": "grand_total", "value": 103.1}], "quote_currency_code": "USD"})
    assert magento.discount == D("10") and verify_price_integrity(magento).ok
    woo = totals_from_payload({"totals": {"total_items": "10000", "total_discount": "1000", "total_tax": "810", "total_shipping": "500", "total_price": "10310",
                                           "currency_minor_unit": 2, "currency_code": "USD"}})
    assert woo.grand_total == D("103.10") and verify_price_integrity(woo).ok
    shopify = totals_from_payload({"items_subtotal_price": 10000, "total_discount": 1000, "total_price": 9000, "currency": "USD"})
    assert shopify.grand_total == D("90") and verify_price_integrity(shopify).ok
    gql = totals_from_payload({"data": {"cart": {"prices": {"subtotal_excluding_tax": {"value": 100}, "grand_total": {"value": 108.1, "currency": "USD"},
                                                            "discounts": [{"amount": {"value": 10}}], "applied_taxes": [{"amount": {"value": 8.1}}]},
                                                 "shipping_addresses": [{"selected_shipping_method": {"amount": {"value": 10}}}]}}})
    assert gql.shipping == D("10") and gql.tax == D("8.1") and gql.discount == D("10") and verify_price_integrity(gql).ok
    assert totals_from_payload({"hello": "world"}) is None and totals_from_payload([1, 2]) is None and totals_from_payload({"grand_total": "abc"}) is None


# ----------------------------------------------------------------------------------------------- response capture
class FakeResponse:
    def __init__(self, url, status=200, body="", ctype="application/json", method="GET", rtype="fetch", post=None, text_error=False):
        self.url, self.status, self._body, self.text_error = url, status, body, text_error
        self.headers = {"Content-Type": ctype}
        self.request = SimpleNamespace(method=method, resource_type=rtype, post_data=post)

    def text(self):
        if self.text_error:
            raise RuntimeError("no body")
        return self._body


class FakePage:
    def __init__(self, url="http://127.0.0.1:3000/checkout", html="<html></html>"):
        self.url, self._html, self.handlers, self.screenshots = url, html, {}, []
        self.calls = []

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def content(self):
        return self._html

    def screenshot(self, path, full_page=False):
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
        self.screenshots.append(path)

    def locator(self, sel):
        page = self

        class Loc:
            first = None

            def __init__(self, scope):
                self.scope = scope

            def click(self):
                page.calls.append(("click", self.scope, sel))

            def fill(self, value):
                page.calls.append(("fill", self.scope, sel, value))

        loc = Loc("page")
        loc.first = loc
        return loc

    def frame_locator(self, frame_sel):
        outer = self

        class Frame:
            def locator(self, sel):
                loc = outer.locator(sel)
                loc.scope = f"frame:{frame_sel}"
                return loc

        return Frame()


def test_capture_records_rest_graphql_and_errors_and_ignores_assets():
    page = FakePage()
    cap = ResponseCapture().attach(page)
    assert page.handlers["response"] == [cap.on_response]
    cap.on_response(FakeResponse("http://x/rest/V1/carts/mine/totals", body=json.dumps({"grand_total": "10.00", "subtotal": "10.00"})))
    cap.on_response(FakeResponse("http://x/graphql", method="POST", post=json.dumps({"operationName": "ApplyCoupon", "query": "mutation ApplyCoupon { x }"}),
                                 body=json.dumps({"errors": [{"message": "coupon invalid"}], "data": None})))
    cap.on_response(FakeResponse("http://x/graphql", method="POST", post=json.dumps({"query": "query GetCart { cart { id } }"}), body=json.dumps({"data": {"cart": {"id": 1}}})))
    cap.on_response(FakeResponse("http://x/checkout/place", status=500, body="<h1>boom</h1>", ctype="text/html", method="POST", rtype="document"))
    cap.on_response(FakeResponse("http://x/logo.png", ctype="image/png", rtype="image", body="..."))
    cap.on_response(FakeResponse("http://x/redirect", status=302, ctype="text/html", rtype="document", text_error=True))
    urls = [r["url"] for r in cap.records]
    assert "http://x/logo.png" not in urls and "http://x/redirect" not in urls and len(cap.records) == 4
    gql = [r for r in cap.records if r["kind"] == "graphql"]
    assert [r["graphql_operation"] for r in gql] == ["ApplyCoupon", "GetCart"] and gql[0]["graphql_errors"] is True
    errs = cap.network_errors()
    assert {e["status"] for e in errs} == {200, 500} and any(e["graphql_operation"] == "ApplyCoupon" for e in errs)  # GraphQL errors arrive as HTTP 200
    totals, evidence = cap.latest_totals()
    assert totals.grand_total == D("10.00") and evidence["url"].endswith("/totals")
    assert cap.find("/graphql", kind="graphql") == gql


def test_capture_never_raises_on_a_broken_response():
    cap = ResponseCapture()
    cap.on_response(object())
    cap.on_response(FakeResponse("http://x/api/c", body="not json {", ctype="application/json"))
    assert len(cap.records) == 1 and cap.records[0]["json"] is None


def test_failure_artifacts_keep_screenshot_response_and_oracle_verdict(tmp_path: Path):
    cap = ResponseCapture()
    cap.on_response(FakeResponse("http://x/api/cart", body=json.dumps({"totals": {"subtotal": "40.00", "discount": "4.00", "tax": "0", "shipping": "0", "grand_total": "36.01"}})))
    totals, evidence = cap.latest_totals()
    oracle = verify_price_integrity(totals)
    assert not oracle.ok
    saved = save_failure_artifacts(tmp_path / "f", page=FakePage(), capture=cap, oracle=oracle, evidence=evidence, step_id="CG-03", note="wrong total")
    assert Path(saved["screenshot"]).read_bytes().startswith(b"\x89PNG")
    body = json.loads(Path(saved["api_response"]).read_text(encoding="utf-8"))
    assert body["url"].endswith("/api/cart") and body["json"]["totals"]["grand_total"] == "36.01" and body["step"] == "CG-03"
    assert json.loads(Path(saved["oracle"]).read_text(encoding="utf-8"))["ok"] is False
    assert Path(saved["recent_responses"]).is_file()
    no_page = save_failure_artifacts(tmp_path / "g", page=None, evidence=evidence)
    assert no_page["screenshot"] is None and "no screenshot" in no_page["screenshot_error"]


# ----------------------------------------------------------------------------------------------- sandbox payment form
def test_sandbox_card_upi_and_cod_filling():
    page = FakePage()
    out = fill_sandbox_payment(page, "card", frame_selector="iframe[name^='__privateStripeFrame']")
    assert out["filled"] == ["card_number", "card_exp", "card_cvc", "card_zip"] and out["sandbox"] is True
    fills = [c for c in page.calls if c[0] == "fill"]
    assert fills[0][3] == SANDBOX_CARDS["success"]["number"] == "4242424242424242" and fills[0][1].startswith("frame:iframe")
    page2 = FakePage()
    assert fill_sandbox_payment(page2, "card", outcome="decline")["outcome"] == "decline"
    assert [c for c in page2.calls if c[0] == "fill"][0][3] == "4000000000000002"
    upi = FakePage()
    fill_sandbox_payment(upi, "upi")
    assert [c for c in upi.calls if c[0] == "fill"][0][3] == "success@razorpay"
    cod = FakePage()
    assert fill_sandbox_payment(cod, "cod")["filled"] == [] and not [c for c in cod.calls if c[0] == "fill"]
    with pytest.raises(ValueError):
        fill_sandbox_payment(FakePage(), "bitcoin")


def test_sandbox_filler_refuses_live_keys_and_foreign_hosts():
    with pytest.raises(ExecutionSafetyError):
        fill_sandbox_payment(FakePage(html="<script>Stripe('pk_live_51H8abcdefghijkl')</script>"), "card")
    with pytest.raises(ExecutionSafetyError):
        fill_sandbox_payment(FakePage(url="https://shop.example.com/checkout"), "card")
    ok = FakePage(url="https://staging.example.com/checkout", html="pk_test_abc")
    assert fill_sandbox_payment(ok, "card", allow_hosts=["staging.example.com"])["sandbox"] is True


# ----------------------------------------------------------------------------------------------- async webhook
def test_webhook_signature_and_event_shapes():
    body = b'{"id":"evt_1"}'
    h = sign_webhook_payload(body, "whsec", timestamp=1700000000)["Stripe-Signature"]
    t, v1 = (p.split("=", 1)[1] for p in h.split(","))
    assert t == "1700000000" and v1 == hmac.new(b"whsec", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert sign_webhook_payload(body, "whsec", scheme="generic")["X-Webhook-Signature"] == hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    pi = build_webhook_event("payment_intent.succeeded", "ORD-1", 4500, "USD")
    assert pi["type"] == "payment_intent.succeeded" and pi["data"]["object"]["amount"] == 4500 and pi["data"]["object"]["metadata"]["order_ref"] == "ORD-1" and pi["data"]["object"]["currency"] == "usd"
    paid = build_webhook_event("order.paid", "ORD-1", 4500, "inr")
    assert paid["event"] == "order.paid" and paid["payload"]["order"]["entity"]["receipt"] == "ORD-1"


def test_wait_for_order_status_with_a_fake_clock():
    clock = {"t": 0.0}
    seq = iter(["pending_payment", "pending_payment", "processing"])
    ok = wait_for_order_status(lambda: next(seq), timeout_s=10, interval_s=1, sleep=lambda s: clock.__setitem__("t", clock["t"] + s), clock=lambda: clock["t"])
    assert ok.ok and ok.final_status == "processing" and ok.attempts == 3 and ok.history == ["pending_payment", "processing"]
    clock["t"] = 0.0
    stuck = wait_for_order_status(lambda: "Pending Payment", timeout_s=3, interval_s=1, sleep=lambda s: clock.__setitem__("t", clock["t"] + s), clock=lambda: clock["t"])
    assert not stuck.ok and "Pending Payment" in stuck.reason
    clock["t"] = 0.0
    weird = wait_for_order_status(lambda: "canceled", timeout_s=1, interval_s=1, sleep=lambda s: clock.__setitem__("t", clock["t"] + s), clock=lambda: clock["t"])
    assert not weird.ok and "not an accepted paid status" in weird.reason


def _place_order(base, sid="w1", method="card"):
    import urllib.request

    def call(path, body):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "X-QA-Session": sid}, method="POST")
        return json.loads(_urlopen(req, timeout=10.0).read())

    call("/api/cart/items", {"sku": "SHIRT-1", "qty": 1})
    call("/api/cart/payment", {"method": method})
    return call("/api/orders", {})


def test_payment_webhook_moves_the_order_out_of_pending_payment_and_is_idempotent():
    import urllib.request

    with FakeStorefront() as fs:
        order = _place_order(fs.base_url)
        assert order["status"] == "pending_payment"
        res = verify_payment_webhook(fs.base_url, webhook_path="/webhooks/payment", order_ref=order["order_id"], secret="whsec_qa_test", amount_minor=2000,
                                     status_fn=lambda: fs.orders[order["order_id"]]["status"], timeout_s=2, sleep=lambda s: None)
        assert res["ok"] and res["verification"]["final_status"] == "processing"
        assert res["bad_signature_rejected"] is True and res["duplicate_is_idempotent"] is True
        wrong_secret = deliver_webhook(fs.base_url + "/webhooks/payment", build_webhook_event("order.paid", "x", 1), "nope")
        assert wrong_secret["status"] == 400
    with pytest.raises(ExecutionSafetyError):
        deliver_webhook("https://prod.example.com/webhooks/payment", {}, "s")


def test_stuck_pending_payment_is_caught():
    with FakeStorefront(["webhook_ignored"]) as fs:
        order = _place_order(fs.base_url)
        res = verify_payment_webhook(fs.base_url, webhook_path="/webhooks/payment", order_ref=order["order_id"], secret="whsec_qa_test", amount_minor=2000,
                                     status_fn=lambda: fs.orders[order["order_id"]]["status"], timeout_s=0.2, sleep=lambda s: None)
        assert res["ok"] is False and "Pending Payment" in res["verification"]["reason"]


# ----------------------------------------------------------------------------------------------- fixture
def test_fixture_resets_before_and_cleans_only_what_it_created_even_on_failure():
    with FakeStorefront() as fs:
        other = _place_order(fs.base_url, sid="someone_else")  # an order that belongs to another session must survive
        fx = CheckoutFixture(HttpFixtureAdapter(fs.base_url), run_id="abc", scenario={"customer": "logged_in", "product": "configurable"}, stock=7)
        with pytest.raises(RuntimeError):
            with fx:
                assert fx.token == "qa_abc" and fx.product["sku"] == "TEE-CFG" and fs.carts["qa_abc"]["customer"] == "logged_in"
                assert fs.products["TEE-CFG"]["stock"] == 7
                order = _place_order(fs.base_url, sid=fx.token)
                fx.track("order", order["order_id"])
                raise RuntimeError("the test failed half-way")
        assert fx.cleanup_error is None and fx.cleanup_result["removed_orders"] == [order["order_id"]]
        assert "qa_abc" not in fs.carts and order["order_id"] not in fs.orders
        assert other["order_id"] in fs.orders  # not ours: untouched
        assert fs.cleanup_log[-1]["created"]["order"] == [order["order_id"]]


def test_fixture_cleanup_problem_is_reported_not_raised():
    class Broken:
        def reset_session(self, token, **k):
            return {}

        def seed_product(self, token, **k):
            return {}

        def cleanup(self, token, created):
            raise OSError("storefront unreachable")

    fx = CheckoutFixture(Broken(), run_id="z")
    with fx:
        pass
    assert "unreachable" in fx.cleanup_error


# ----------------------------------------------------------------------------------------------- the gate itself
def _run(bugs, scenario=None, tmp_path=None, step_ids=None, driver_cls=HttpCheckoutDriver):
    scenario = scenario or SCENARIO
    with FakeStorefront(bugs) as fs:
        fx = CheckoutFixture(HttpFixtureAdapter(fs.base_url), run_id="g1", scenario=scenario, stock=0 if scenario.get("cart_state") == "saved_out_of_stock" else 25)
        res = run_checkout_gate(fs.base_url, driver=driver_cls(fs.base_url), artifacts_dir=tmp_path, scenario=scenario, options=OPTS, fixture=fx, step_ids=step_ids)
        return res, fs


def _failed(res):
    return {(s["step_id"], a["name"]) for s in res["steps"] for a in s["assertions"] if a["ok"] is False}


def test_correct_storefront_passes_all_seven_steps_and_the_whole_pairwise_matrix(tmp_path: Path):
    res, fs = _run([], tmp_path=tmp_path / "ok")
    assert res["status"] == "passed" and [s["step_id"] for s in res["steps"]] == [f"CG-0{i}" for i in range(1, 8)]
    assert res["oracle_checks"] >= 5 and res["fixture"]["cleanup_error"] is None
    assert not fs.orders  # the fixture removed what the run created
    for sc in checkout_pairwise_matrix():
        r, _ = _run([], scenario=sc, tmp_path=tmp_path / sc["scenario_id"])
        assert r["status"] == "passed", (sc["scenario_id"], _failed(r))


@pytest.mark.parametrize("bug,expected", [
    ("wrong_total", {("CG-03", "math_oracle:totals"), ("CG-05", "math_oracle:totals")}),
    ("express_total_stale", {("CG-05", "grand_total_updates_on_shipping_switch"), ("CG-05", "math_oracle:totals")}),
    ("coupon_crash", {("CG-03", "http_ok"), ("CG-03", "valid_coupon_discount_matches_rule")}),
    ("double_order", {("CG-06", "exactly_one_order_created"), ("CG-06", "double_click_prevented")}),
    ("webhook_ignored", {("CG-06", "webhook_leaves_pending_payment"), ("CG-07", "order_status_processing_or_pending")}),
    ("stock_not_decremented", {("CG-07", "stock_decremented_by_ordered_qty")}),
])
def test_each_planted_checkout_bug_fails_the_gate_at_the_right_assertion(bug, expected, tmp_path: Path):
    res, _ = _run([bug], tmp_path=tmp_path)
    assert res["status"] == "failed"
    assert expected <= _failed(res), (_failed(res), expected)
    assert (tmp_path / "gate_result.json").is_file() and "<failure" in res["junit_xml"]


def test_zero_gateway_bug_is_caught_only_by_the_hundred_percent_scenario(tmp_path: Path):
    zero = next(s for s in checkout_pairwise_matrix() if "zero_gateway" in s["risk_tags"] and s["shipping"] == "free" and s["payment"] != "cod")
    res, _ = _run(["free_order_charged"], scenario=zero, tmp_path=tmp_path / "z")
    assert ("CG-06", "zero_total_not_charged") in _failed(res)
    plain, _ = _run(["free_order_charged"], scenario=SCENARIO, tmp_path=tmp_path / "p")
    assert plain["status"] == "passed"  # a normal order is not affected by that bug


def test_out_of_stock_saved_cart_scenario_blocks_the_order(tmp_path: Path):
    oos = next(s for s in checkout_pairwise_matrix() if s["cart_state"] == "saved_out_of_stock")
    res, fs = _run([], scenario=oos, tmp_path=tmp_path)
    assert res["status"] == "passed" and [s["step_id"] for s in res["steps"]] == ["CG-OOS"] and not fs.orders


def test_wrong_total_saves_screenshot_and_api_response(tmp_path: Path):
    class ShotDriver(HttpCheckoutDriver):
        page = FakePage()

    res, _ = _run(["wrong_total"], tmp_path=tmp_path, driver_cls=ShotDriver)
    assert res["status"] == "failed"
    assert (tmp_path / "failure.png").read_bytes().startswith(b"\x89PNG") and res["screenshot"].endswith("failure.png")
    api = json.loads((tmp_path / "api_response_failed.json").read_text(encoding="utf-8"))
    assert "/api/cart" in api["url"] and api["status"] == 200 and api["json"]["totals"]["grand_total"]
    oracle = json.loads((tmp_path / "price_integrity_failure.json").read_text(encoding="utf-8"))
    assert oracle["ok"] is False and "grand_total_equation" in oracle["violations"][0] and oracle["delta"] == "0.01"
    assert res["price_integrity"]["ok"] is False
    assert (tmp_path / "CG-03" / "failure.png").is_file()  # also kept per step


def test_http_only_run_says_why_there_is_no_screenshot(tmp_path: Path):
    res, _ = _run(["wrong_total"], tmp_path=tmp_path)
    assert res["screenshot"] is None
    step = next(s for s in res["steps"] if s["status"] == "failed")
    assert "no screenshot" in step["artifacts"]["screenshot_error"] and step["artifacts"]["api_response"]


def test_gate_refuses_a_non_allowlisted_target(tmp_path: Path):
    with pytest.raises(ExecutionSafetyError):
        run_checkout_gate("https://shop.example.com", driver=object(), artifacts_dir=tmp_path)


def test_browser_gate_degrades_with_a_clear_skip_message(tmp_path: Path):
    if playwright_available()[0]:
        pytest.skip("Playwright is installed here: the skip path is not reachable")
    res = run_checkout_gate_in_browser("http://127.0.0.1:9", artifacts_dir=tmp_path)
    assert res["status"] == "skipped" and "Playwright" in res["message"] and "HttpCheckoutDriver" in res["message"]


# ----------------------------------------------------------------------------------------------- end to end through test_runner
def test_impacted_checkout_gate_runs_only_the_selected_scenarios_and_triages_a_failure(tmp_path: Path):
    from src.qa_gen.test_runner import run_impacted_checkout_gate

    settings = SimpleNamespace(raw_dir=tmp_path / "raw", resolved_data_dir=tmp_path / "data", database_url=None)
    with FakeStorefront(["wrong_total"]) as fs:
        out = run_impacted_checkout_gate("demo", fs.base_url, changed_files=["app/code/Acme/Promo/Model/CouponValidator.php"], use_graph=False, record=False, settings=settings)
        assert out["status"] == "failed" and out["playbook_id"] == "checkout_e2e_gate"
        assert out["selection"]["scenario_ids"] and len(out["selection"]["scenario_ids"]) < len(checkout_pairwise_matrix())
        assert out["triage"]["layer"] == "price_integrity" and out["triage"]["read_only"] is True
        assert (Path(out["artifacts_dir"]) / "run_summary.json").is_file() and (Path(out["artifacts_dir"]) / "junit.xml").is_file()
        assert not fs.orders  # every scenario's fixture cleaned up after itself

    with FakeStorefront() as fs:
        none = run_impacted_checkout_gate("demo", fs.base_url, changed_files=["README.md"], use_graph=False, record=False, settings=settings)
        assert none["status"] == "nothing_to_run"
        ok = run_impacted_checkout_gate("demo", fs.base_url, changed_files=["app/code/Acme/Shipping/Model/Carrier/FlatRate.php"], use_graph=False, record=False, settings=settings)
        assert ok["status"] == "passed" and ok["selection"]["gate_steps"] == ["CG-03", "CG-05"]
        assert all(sc["totals"]["failed"] == 0 for sc in ok["scenarios"])
        full = run_impacted_checkout_gate("demo", fs.base_url, changed_files=None, use_graph=False, record=False, settings=settings)
        assert full["status"] == "passed" and len(full["scenarios"]) == len(checkout_pairwise_matrix())


def test_playwright_driver_supports_all_seven_step_actions_and_catches_ui_api_mismatch(tmp_path: Path):
    """Exercise `PlaywrightCheckoutDriver` against a fake Playwright page object (no Chromium required)."""
    from src.execution.playwright_runner import DEFAULT_UI_SELECTORS, GateContext
    from src.frameworks.playbooks import routes_for_framework

    dom = {
        DEFAULT_UI_SELECTORS["subtotal"]: "40.00",
        DEFAULT_UI_SELECTORS["discount"]: "0.00",
        DEFAULT_UI_SELECTORS["tax"]: "0.00",
        DEFAULT_UI_SELECTORS["shipping"]: "5.00",
        DEFAULT_UI_SELECTORS["grand_total"]: "45.00",
        DEFAULT_UI_SELECTORS["mini_count"]: "2",
        DEFAULT_UI_SELECTORS["stock"]: "10",
        DEFAULT_UI_SELECTORS["order_id"]: "ORD-9001",
        DEFAULT_UI_SELECTORS["orders_status"]: "processing",
    }

    class RichFakePage(FakePage):
        def __init__(self):
            super().__init__(url="http://127.0.0.1:3000/checkout")
            self.keyboard = SimpleNamespace(press=lambda key: self.calls.append(("key", key)))

        def goto(self, url):
            self.url = url
            self.calls.append(("goto", url))

        def title(self):
            return "Sample Shirt"

        def wait_for_load_state(self, state):
            self.calls.append(("wait", state))

        def locator(self, sel):
            page = self

            class Loc:
                first = None

                def __init__(self):
                    self.scope = "page"

                def click(self):
                    page.calls.append(("click", self.scope, sel))

                def dblclick(self):
                    page.calls.append(("dblclick", self.scope, sel))

                def fill(self, value):
                    page.calls.append(("fill", self.scope, sel, value))

                def count(self):
                    return 1

                def inner_text(self, timeout=3000):
                    return dom.get(sel, "")

            loc = Loc()
            loc.first = loc
            return loc

    page = RichFakePage()
    cap = ResponseCapture().attach(page)
    driver = PlaywrightCheckoutDriver(page, "http://127.0.0.1:3000", routes_for_framework("default"))
    ctx = GateContext("http://127.0.0.1:3000", {"customer": "logged_in", "product": "simple", "shipping": "flat_rate", "payment": "cod"}, tmp_path, cap, page=page, options={"currency": "USD"})
    driver.start(ctx)
    assert driver.read_minicart(ctx)["count"] == 2
    assert driver.login(ctx, "qa@example.test")["email"] == "qa@example.test"
    assert driver.check_saved_addresses(ctx)["count"] == 1
    assert driver.open_my_orders(ctx)["url"].endswith("/orders/confirmation")
    assert driver.read_order_status(ctx)["status"] == "processing"
    assert driver.read_stock(ctx)["stock"] == 10
    # UI-vs-API mismatch: API reports grand_total 46.00 while DOM shows 45.00
    cap.on_response(FakeResponse("http://127.0.0.1:3000/api/cart", body=json.dumps({"totals": {"subtotal": "40.00", "discount": "0", "tax": "1.00", "shipping": "5.00", "grand_total": "46.00"}})))
    driver.read_cart(ctx)
    assert any("differs from API grand total" in e for e in ctx.state.get("http_errors", []))
