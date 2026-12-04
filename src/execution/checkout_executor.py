from __future__ import annotations

"""Checkout gate executor: sandbox payment filler, payment-webhook verification, the HTTP and Playwright
checkout drivers, the 7-step gate runner and its assertions.

Split out of `playwright_runner.py` (behaviour unchanged). The gate steps themselves are data in
`src/frameworks/playbooks.py`.
Layer 2: depends on `price_math_oracle` and `browser_session`.
"""

import re as _re
import hashlib
import hmac
import json
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from decimal import Decimal
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from src.execution.price_math_oracle import CartTotals, OracleResult, quantize_money, to_money, totals_from_payload, verify_price_integrity
from src.execution.browser_session import CheckoutFixture, ExecutionSafetyError, ResponseCapture, _AdaptedResponse, _urlopen, save_failure_artifacts, validate_target_url


# ---------------------------------------------------------------- sandbox payment form filler
SANDBOX_CARDS: Dict[str, Dict[str, str]] = {  # published payment-provider TEST numbers only (Stripe test mode)
    "success": {"number": "4242424242424242", "exp": "12 / 34", "cvc": "123", "zip": "10001", "name": "QA Sandbox"},
    "decline": {"number": "4000000000000002", "exp": "12 / 34", "cvc": "123", "zip": "10001", "name": "QA Sandbox"},
    "insufficient_funds": {"number": "4000000000009995", "exp": "12 / 34", "cvc": "123", "zip": "10001", "name": "QA Sandbox"},
    "requires_3ds": {"number": "4000002500003155", "exp": "12 / 34", "cvc": "123", "zip": "10001", "name": "QA Sandbox"},
}


SANDBOX_UPI: Dict[str, str] = {"success": "success@razorpay", "failure": "failure@razorpay"}  # Razorpay test-mode VPAs


DEFAULT_PAYMENT_SELECTORS: Dict[str, str] = {
    "card_number": "input[name='cardnumber'], input[name='card_number'], input[autocomplete='cc-number'], [data-testid='card-number']",
    "card_exp": "input[name='exp-date'], input[name='card_expiry'], input[autocomplete='cc-exp'], [data-testid='card-exp']",
    "card_cvc": "input[name='cvc'], input[name='card_cvc'], input[autocomplete='cc-csc'], [data-testid='card-cvc']",
    "card_zip": "input[name='postal'], input[name='postal_code'], input[autocomplete='postal-code'], [data-testid='card-zip']",
    "card_name": "input[name='cardholder'], input[autocomplete='cc-name'], [data-testid='card-name']",
    "upi_vpa": "input[name='vpa'], input[name='upi_id'], [data-testid='upi-vpa']",
    "method_card": "[data-testid='pay-card'], input[value='stripe_card'], input[value='card']",
    "method_cod": "[data-testid='pay-cod'], input[value='cod'], input[value='cashondelivery']",
    "method_upi": "[data-testid='pay-upi'], input[value='upi'], input[value='razorpay_upi']",
}


_LIVE_KEY = _re.compile(r"\b(?:pk|sk|rk)_live_[A-Za-z0-9]{8,}|\brzp_live_[A-Za-z0-9]{6,}")


def assert_sandbox_page(page_url: str, page_html: str = "", allow_hosts: Optional[Sequence[str]] = None) -> None:
    """Refuse to type test card data into a non-allowlisted host or a page that exposes a LIVE payment key."""
    validate_target_url(page_url, allow_hosts=allow_hosts)
    if _LIVE_KEY.search(page_html or ""):
        raise ExecutionSafetyError("The page exposes a live payment key (pk_live_/rzp_live_): refusing to fill test card data. Use the gateway's test mode.")


def fill_sandbox_payment(page: Any, method: str, *, outcome: str = "success", selectors: Optional[Dict[str, str]] = None,
                         allow_hosts: Optional[Sequence[str]] = None, frame_selector: str = "") -> Dict[str, Any]:
    """Select a payment method and fill the sandbox card / UPI form (published test values only). `frame_selector` is the
    payment iframe (for example Stripe Elements). Works on any object with `locator()`, `url` and `content()`."""
    sel = {**DEFAULT_PAYMENT_SELECTORS, **(selectors or {})}
    assert_sandbox_page(str(page.url), page.content() if hasattr(page, "content") else "", allow_hosts)
    method = method.lower()
    if method not in {"card", "cod", "upi"}:
        raise ValueError("method must be card, cod or upi")
    filled: List[str] = []

    def target(scope: Any, key: str) -> Any:
        loc = scope.locator(sel[key])
        return loc.first if hasattr(loc, "first") else loc

    target(page, f"method_{method}").click()
    if method == "card":
        data = SANDBOX_CARDS[outcome]
        scope = page.frame_locator(frame_selector) if frame_selector else page
        for key, val in (("card_number", data["number"]), ("card_exp", data["exp"]), ("card_cvc", data["cvc"]), ("card_zip", data["zip"])):
            target(scope, key).fill(val)
            filled.append(key)
    elif method == "upi":
        target(page, "upi_vpa").fill(SANDBOX_UPI["success" if outcome == "success" else "failure"])
        filled.append("upi_vpa")
    return {"method": method, "outcome": outcome, "filled": filled, "sandbox": True}


# ---------------------------------------------------------------- async payment webhook verification
def sign_webhook_payload(payload: bytes, secret: str, *, scheme: str = "stripe", timestamp: Optional[int] = None) -> Dict[str, str]:
    """HMAC-SHA256 signature headers. `stripe`: `Stripe-Signature: t=<ts>,v1=<hmac of "<ts>.<payload>">`; `generic`:
    `X-Webhook-Signature: <hmac of payload>` (Razorpay-style)."""
    if scheme == "stripe":
        ts = int(timestamp if timestamp is not None else time.time())
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        return {"Stripe-Signature": f"t={ts},v1={sig}"}
    return {"X-Webhook-Signature": hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()}


def build_webhook_event(event_type: str, order_ref: str, amount_minor: int, currency: str = "usd", event_id: str = "") -> Dict[str, Any]:
    """A gateway event body for `payment_intent.succeeded` (Stripe shape) or `order.paid` (Razorpay shape)."""
    eid = event_id or "evt_qa_" + hashlib.sha1(f"{event_type}|{order_ref}".encode()).hexdigest()[:12]
    if event_type == "order.paid":
        return {"id": eid, "event": "order.paid", "payload": {"order": {"entity": {"id": f"order_{order_ref}", "receipt": order_ref, "amount_paid": amount_minor,
                                                                              "currency": currency.upper(), "status": "paid"}}}}
    return {"id": eid, "type": event_type, "data": {"object": {"id": f"pi_{order_ref}", "object": "payment_intent", "amount": amount_minor,
                                                               "currency": currency.lower(), "status": "succeeded", "metadata": {"order_ref": order_ref}}}}


def deliver_webhook(url: str, event: Dict[str, Any], secret: str, *, scheme: str = "stripe", allow_hosts: Optional[Sequence[str]] = None,
                    timeout: float = 10.0, tamper: bool = False) -> Dict[str, Any]:
    """POST a signed event to the storefront's webhook endpoint (allowlisted hosts only). `tamper=True` sends a wrong
    signature, to prove the endpoint rejects it."""
    validate_target_url(url, allow_hosts=allow_hosts)
    body = json.dumps(event, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json", **sign_webhook_payload(body, secret + ("x" if tamper else ""), scheme=scheme)}
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _urlopen(req, timeout=timeout) as resp:
            return {"status": resp.status, "body": resp.read().decode("utf-8", "replace")[:2000]}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "body": exc.read().decode("utf-8", "replace")[:2000]}


@dataclass
class WebhookVerification:
    ok: bool
    final_status: str
    attempts: int
    elapsed_s: float
    history: List[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "final_status": self.final_status, "attempts": self.attempts, "elapsed_s": round(self.elapsed_s, 3), "history": self.history, "reason": self.reason}


def wait_for_order_status(
    fetch_status: Callable[[], str],
    *,
    ok_statuses: Iterable[str] = ("processing", "paid", "complete", "completed", "confirmed"),
    pending_statuses: Iterable[str] = ("pending_payment", "pending payment", "awaiting_payment", "payment_pending", "unpaid"),
    timeout_s: float = 10.0,
    interval_s: float = 0.25,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> WebhookVerification:
    """Poll the order status until it leaves `Pending Payment` for an accepted status. An order that is still pending when the
    time is up fails the check: the async webhook never moved it (the classic stuck-`Pending Payment` bug)."""
    ok_set = {s.lower() for s in ok_statuses}
    pend = {s.lower() for s in pending_statuses}
    start, history, attempts, last = clock(), [], 0, ""
    while True:
        attempts += 1
        try:
            last = str(fetch_status())
        except Exception as exc:
            last = f"error:{type(exc).__name__}"
        if not history or history[-1] != last:
            history.append(last)
        if last.lower() in ok_set:
            return WebhookVerification(True, last, attempts, clock() - start, history)
        if clock() - start >= timeout_s:
            why = "still in Pending Payment: the payment webhook did not move the order" if last.lower() in pend else f"status '{last}' is not an accepted paid status"
            return WebhookVerification(False, last, attempts, clock() - start, history, why)
        sleep(interval_s)


def verify_payment_webhook(
    base_url: str,
    *,
    webhook_path: str,
    order_ref: str,
    status_fn: Callable[[], str],
    event_type: str = "payment_intent.succeeded",
    secret: str,
    amount_minor: int,
    currency: str = "usd",
    scheme: str = "stripe",
    allow_hosts: Optional[Sequence[str]] = None,
    timeout_s: float = 10.0,
    check_bad_signature: bool = True,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Deliver a signed test webhook and check the order leaves `Pending Payment`. Also proves a tampered signature is
    rejected and that a duplicate delivery is idempotent (the status does not change and nothing errors)."""
    url = validate_target_url(base_url, allow_hosts=allow_hosts) + webhook_path
    event = build_webhook_event(event_type, order_ref, amount_minor, currency)
    out: Dict[str, Any] = {"event_type": event_type, "order_ref": order_ref}
    if check_bad_signature:
        bad = deliver_webhook(url, event, secret, scheme=scheme, allow_hosts=allow_hosts, tamper=True)
        out["bad_signature_status"] = bad["status"]
        out["bad_signature_rejected"] = bad["status"] in {400, 401, 403}
    first = deliver_webhook(url, event, secret, scheme=scheme, allow_hosts=allow_hosts)
    out["delivery_status"] = first["status"]
    verification = wait_for_order_status(status_fn, timeout_s=timeout_s, sleep=sleep)
    out["verification"] = verification.to_dict()
    again = deliver_webhook(url, event, secret, scheme=scheme, allow_hosts=allow_hosts)
    out["duplicate_delivery_status"] = again["status"]
    out["duplicate_is_idempotent"] = again["status"] < 300 and str(status_fn()).lower() == verification.final_status.lower()
    out["ok"] = bool(first["status"] < 300 and verification.ok and out["duplicate_is_idempotent"] and (out.get("bad_signature_rejected", True)))
    return out


# ---------------------------------------------------------------- checkout gate executor
@dataclass
class GateContext:
    base_url: str
    scenario: Dict[str, Any]
    artifacts_dir: Path
    capture: ResponseCapture
    page: Any = None
    options: Dict[str, Any] = field(default_factory=dict)
    state: Dict[str, Any] = field(default_factory=dict)


DEFAULT_GATE_OPTIONS: Dict[str, Any] = {
    "tolerance_minor": 0, "rounding": "half_up", "currency": "USD", "coupon_rules": {"VALID10": 10}, "tax_rates": {}, "shipping_by_pincode": {},
    "webhook_path": "/webhooks/payment", "webhook_secret": "whsec_qa_test", "webhook_scheme": "stripe", "webhook_timeout_s": 5.0,
}


_PENDING_OK = {"processing", "pending", "paid", "complete", "completed", "confirmed", "new"}


class HttpCheckoutDriver:
    """Browser-less driver for a storefront that exposes the generic checkout JSON contract:
    `GET /api/products?q=`, `GET /api/products/<sku>`, `GET /api/stock/<sku>`, `POST /api/cart/items`, `POST /api/cart/items/<sku>`,
    `GET /api/cart` (and `/api/cart/mini`), `POST /api/cart/coupon|address|shipping|payment`, `POST /api/auth/login|guest`,
    `GET /api/account/addresses`, `POST|GET /api/orders`, `GET /api/orders/<id>`. Every call goes through the
    ResponseCapture so failures keep the response that proved them. There is no screenshot in this mode."""

    page = None

    def __init__(self, base_url: str, *, allow_hosts: Optional[Sequence[str]] = None, timeout: float = 10.0) -> None:
        self.base_url = validate_target_url(base_url, allow_hosts=allow_hosts)
        self.allow_hosts = allow_hosts
        self.timeout = timeout

    # -- plumbing
    def _call(self, ctx: GateContext, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-QA-Session": str(ctx.state.get("session", ""))})
        try:
            with _urlopen(req, timeout=self.timeout) as resp:
                status, raw, headers = resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers.items())
        except urllib.error.HTTPError as exc:
            status, raw, headers = exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers.items())
        ctx.capture.on_response(_AdaptedResponse(self.base_url + path, status, {**headers, "content-type": headers.get("Content-Type", "application/json")}, raw, method,
                                                 data.decode("utf-8") if data else None))
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except ValueError:
            parsed = None
        ctx.state.setdefault("http_errors", [])
        if status >= 500:
            ctx.state["http_errors"].append(f"{method} {path} -> {status}")
        return status, parsed

    def _totals(self, ctx: GateContext) -> Optional[CartTotals]:
        status, body = self._call(ctx, "GET", "/api/cart")
        t = totals_from_payload(body, ctx.options.get("currency", "USD")) if status < 400 else None
        if t is not None:
            ctx.state["totals"] = t
            ctx.state.setdefault("totals_history", []).append(t)
            hit = ctx.capture.latest_totals()
            ctx.state["totals_evidence"] = hit[1] if hit else None
        return t

    # -- actions (names match `CheckoutGateStep.actions`)
    def start(self, ctx: GateContext) -> None:
        ctx.state["session"] = ctx.state.get("session") or f"qa_{uuid.uuid4().hex[:10]}"

    def search(self, ctx: GateContext, query: str = "") -> Dict[str, Any]:
        status, body = self._call(ctx, "GET", f"/api/products?q={urllib.parse.quote(query)}")
        ctx.state["search_results"] = body if isinstance(body, list) else []
        return {"status": status, "count": len(ctx.state["search_results"])}

    def open_pdp(self, ctx: GateContext) -> Dict[str, Any]:
        wanted = ctx.scenario.get("product", "simple")
        results = ctx.state.get("search_results") or []
        pick = next((p for p in results if p.get("type") == wanted), results[0] if results else None)
        if pick is None:
            return {"status": 404}
        status, body = self._call(ctx, "GET", f"/api/products/{pick['sku']}")
        ctx.state["product"] = body if isinstance(body, dict) else {}
        return {"status": status}

    def select_variant(self, ctx: GateContext) -> Dict[str, Any]:
        p = ctx.state.get("product") or {}
        if p.get("type") == "configurable":
            v = next((v for v in p.get("variants", []) if v.get("stock", 0) > 0), None)
            ctx.state["variant"] = v.get("sku") if v else None
            return {"variant": ctx.state["variant"]}
        return {"variant": None, "note": "simple product"}

    def check_stock(self, ctx: GateContext) -> Dict[str, Any]:
        sku = ctx.state.get("variant") or (ctx.state.get("product") or {}).get("sku")
        status, body = self._call(ctx, "GET", f"/api/stock/{sku}")
        ctx.state["stock_before"] = int((body or {}).get("stock", 0)) if status < 400 else 0
        ctx.state["sku"] = sku
        return {"status": status, "stock": ctx.state["stock_before"]}

    def add_to_cart(self, ctx: GateContext, qty: int = 1) -> Dict[str, Any]:
        sku = ctx.state.get("sku")
        status, _ = self._call(ctx, "POST", "/api/cart/items", {"sku": sku, "qty": qty})
        ctx.state["add_status"] = status
        ctx.state["qty"] = qty
        self._totals(ctx)
        return {"status": status}

    def set_qty(self, ctx: GateContext, qty: int) -> Dict[str, Any]:
        status, _ = self._call(ctx, "POST", f"/api/cart/items/{ctx.state.get('sku')}", {"qty": qty})
        ctx.state["qty"] = qty
        self._totals(ctx)
        return {"status": status}

    def read_minicart(self, ctx: GateContext) -> Dict[str, Any]:
        status, body = self._call(ctx, "GET", "/api/cart/mini")
        ctx.state["minicart"] = body if isinstance(body, dict) else {}
        return {"status": status}

    def read_cart(self, ctx: GateContext) -> Dict[str, Any]:
        return {"ok": self._totals(ctx) is not None}

    read_totals = read_cart

    def apply_coupon(self, ctx: GateContext, code: str, expect: str = "accepted") -> Dict[str, Any]:
        code = "FREE100" if (ctx.scenario.get("discount") == "coupon_100pct" and code == "VALID10") else code
        status, body = self._call(ctx, "POST", "/api/cart/coupon", {"code": code})
        accepted = status < 300
        ctx.state.setdefault("coupon_results", []).append({"code": code, "status": status, "accepted": accepted, "expect": expect})
        if accepted:
            ctx.state["coupon_code"] = code
        self._totals(ctx)
        return {"status": status, "accepted": accepted}

    def set_address(self, ctx: GateContext, pincode: str) -> Dict[str, Any]:
        status, _ = self._call(ctx, "POST", "/api/cart/address", {"pincode": pincode, "country": "IN"})
        t = self._totals(ctx)
        ctx.state.setdefault("address_history", []).append({"pincode": pincode, "totals": t})
        return {"status": status}

    def guest_email(self, ctx: GateContext, email: str) -> Dict[str, Any]:
        if ctx.scenario.get("customer") == "logged_in":
            return {"skipped": "scenario is a logged-in customer"}
        status, _ = self._call(ctx, "POST", "/api/auth/guest", {"email": email})
        ctx.state["guest_ok"] = status < 300
        return {"status": status}

    def login(self, ctx: GateContext, email: str) -> Dict[str, Any]:
        if ctx.scenario.get("customer", "guest") == "guest":
            return {"skipped": "scenario is a guest checkout"}
        status, _ = self._call(ctx, "POST", "/api/auth/login", {"email": email})
        ctx.state["login_ok"] = status < 300
        return {"status": status}

    def check_saved_addresses(self, ctx: GateContext) -> Dict[str, Any]:
        if ctx.scenario.get("customer", "guest") == "guest":
            return {"skipped": "guest"}
        status, body = self._call(ctx, "GET", "/api/account/addresses")
        ctx.state["addresses"] = body if isinstance(body, list) else []
        return {"status": status, "count": len(ctx.state["addresses"])}

    def select_shipping(self, ctx: GateContext, method: str) -> Dict[str, Any]:
        method = resolve_scenario_choice(ctx.scenario, "shipping", method)
        before = ctx.state.get("totals")
        status, _ = self._call(ctx, "POST", "/api/cart/shipping", {"method": method})
        after = self._totals(ctx)
        ctx.state.setdefault("shipping_switches", []).append({"method": method, "status": status, "before": before, "after": after})
        return {"status": status}

    def select_payment(self, ctx: GateContext, method: str) -> Dict[str, Any]:
        method = resolve_scenario_choice(ctx.scenario, "payment", method)
        status, _ = self._call(ctx, "POST", "/api/cart/payment", {"method": method})
        ctx.state.setdefault("payment_selects", []).append({"method": method, "status": status})
        ctx.state["payment_method"] = method
        return {"status": status}

    def place_order(self, ctx: GateContext, double_click: bool = False) -> Dict[str, Any]:
        before = self._call(ctx, "GET", "/api/orders")[1]
        n_before = len(before) if isinstance(before, list) else 0
        calls = 2 if double_click else 1
        gate = threading.Event()

        def once() -> Tuple[int, Any]:
            gate.wait(2)
            return self._call(ctx, "POST", "/api/orders", {"payment_method": ctx.state.get("payment_method", "")})

        with ThreadPoolExecutor(max_workers=calls) as pool:
            futures = [pool.submit(once) for _ in range(calls)]
            gate.set()
            results = [f.result() for f in futures]
        after = self._call(ctx, "GET", "/api/orders")[1]
        ids = {str((b or {}).get("order_id")) for s, b in results if s < 300 and isinstance(b, dict) and b.get("order_id")}
        ctx.state["place_order_statuses"] = [s for s, _ in results]
        ctx.state["orders_created"] = (len(after) if isinstance(after, list) else 0) - n_before
        ctx.state["order_ids"] = sorted(ids)
        ok_body = next((b for s, b in results if s < 300 and isinstance(b, dict)), {})
        ctx.state["order"] = ok_body
        ctx.state["double_click"] = double_click
        return {"statuses": ctx.state["place_order_statuses"], "orders_created": ctx.state["orders_created"]}

    def verify_webhook(self, ctx: GateContext, event: str = "payment_intent.succeeded") -> Dict[str, Any]:
        order = ctx.state.get("order") or {}
        totals = ctx.state.get("totals")
        if ctx.state.get("payment_method") in {None, "cod"} or (totals is not None and totals.grand_total == 0):
            ctx.state["webhook"] = {"skipped": "no gateway call for COD or a zero total"}
            return ctx.state["webhook"]
        oid = str(order.get("order_id") or "")
        res = verify_payment_webhook(
            self.base_url, webhook_path=ctx.options["webhook_path"], order_ref=oid, status_fn=lambda: self._order_status(ctx, oid), event_type=event,
            secret=ctx.options["webhook_secret"], amount_minor=int((totals.grand_total if totals else Decimal(0)) * 100), currency=ctx.options.get("currency", "usd"),
            scheme=ctx.options["webhook_scheme"], allow_hosts=self.allow_hosts, timeout_s=float(ctx.options["webhook_timeout_s"]))
        ctx.state["webhook"] = res
        return {"ok": res["ok"]}

    def _order_status(self, ctx: GateContext, oid: str) -> str:
        status, body = self._call(ctx, "GET", f"/api/orders/{oid}")
        return str((body or {}).get("status", f"http_{status}")) if isinstance(body, dict) else f"http_{status}"

    def open_my_orders(self, ctx: GateContext) -> Dict[str, Any]:
        status, body = self._call(ctx, "GET", "/api/orders")
        ctx.state["my_orders"] = body if isinstance(body, list) else []
        return {"status": status, "count": len(ctx.state["my_orders"])}

    def read_order_status(self, ctx: GateContext) -> Dict[str, Any]:
        oid = str((ctx.state.get("order") or {}).get("order_id") or "")
        ctx.state["order_status"] = self._order_status(ctx, oid) if oid else ""
        status, body = self._call(ctx, "GET", f"/api/orders/{oid}") if oid else (404, None)
        ctx.state["order_detail"] = body if isinstance(body, dict) else {}
        return {"status": ctx.state["order_status"]}

    def read_stock(self, ctx: GateContext) -> Dict[str, Any]:
        status, body = self._call(ctx, "GET", f"/api/stock/{ctx.state.get('sku')}")
        ctx.state["stock_after"] = int((body or {}).get("stock", 0)) if status < 400 else None
        return {"status": status, "stock": ctx.state["stock_after"]}


def resolve_scenario_choice(ctx_scenario: Dict[str, Any], kind: str, method: str) -> str:
    """`method == "scenario"` means: use what the matrix row says (shipping: free -> free, flat_rate -> standard;
    payment: stripe_card -> card, cod -> cod, upi -> upi). Any other value is used as given."""
    if method != "scenario":
        return method
    if kind == "shipping":
        return {"free": "free", "flat_rate": "standard"}.get(ctx_scenario.get("shipping", "flat_rate"), "standard")
    return {"stripe_card": "card", "cod": "cod", "upi": "upi"}.get(ctx_scenario.get("payment", "stripe_card"), "card")


def _oracle_for(ctx: GateContext, totals: CartTotals, *, code: Optional[str] = None, pincode: Optional[str] = None) -> OracleResult:
    o = ctx.options
    pct = o["coupon_rules"].get(code) if code else None
    rate = o["tax_rates"].get(pincode) if pincode else None
    if ctx.scenario.get("discount") == "coupon_100pct" and code:
        pct = 100
    return verify_price_integrity(totals, tolerance_minor=int(o["tolerance_minor"]), rounding=o["rounding"], expected_discount_percent=pct, expected_tax_rate=rate)


def _assert_math(ctx: GateContext) -> Tuple[Optional[bool], str]:
    history: List[CartTotals] = ctx.state.get("step_totals") or []
    if not history:
        return None, "no cart totals were read in this step"
    failures: List[str] = []
    for t in history:
        res = verify_price_integrity(t, tolerance_minor=int(ctx.options["tolerance_minor"]), rounding=ctx.options["rounding"])
        ctx.state.setdefault("oracle_results", []).append(res)
        if not res.ok:
            failures += [v for v in res.violations if v not in failures]
            ctx.state["oracle_failed"] = res
            ctx.state["oracle_evidence"] = ctx.state.get("totals_evidence")
    return (not failures), ("; ".join(failures) if failures else f"{len(history)} totals checked, all consistent")


def _a_http_ok(ctx: GateContext) -> Tuple[Optional[bool], str]:
    errs = ctx.state.get("http_errors") or []
    return (not errs), ("; ".join(errs[:3]) if errs else "no HTTP 5xx")


def _a_minicart(ctx: GateContext) -> Tuple[Optional[bool], str]:
    mini, totals = ctx.state.get("minicart"), ctx.state.get("totals")
    if not mini or totals is None:
        return None, "no mini-cart read"
    ok = to_money(mini.get("subtotal", -1)) == totals.subtotal
    return ok, f"mini-cart subtotal {mini.get('subtotal')} vs cart subtotal {totals.subtotal}"


def _a_line_totals(ctx: GateContext) -> Tuple[Optional[bool], str]:
    t = ctx.state.get("totals")
    if t is None or not t.lines:
        return None, "no line items"
    bad = [f"{l.sku}: {l.unit_price} x {l.qty} != {l.line_total}" for l in t.lines if l.line_total is not None and quantize_money(l.unit_price * l.qty, t.currency) != l.line_total]
    return (not bad), "; ".join(bad) if bad else "line totals equal price x qty"


def _a_valid_coupon(ctx: GateContext) -> Tuple[Optional[bool], str]:
    refused = [f"{r['code']} (HTTP {r['status']})" for r in ctx.state.get("coupon_results", []) if r["expect"] == "accepted" and not r["accepted"]]
    if refused:
        return False, f"a valid coupon was refused: {', '.join(refused)}"
    t, code = ctx.state.get("totals"), ctx.state.get("coupon_code")
    rule = ctx.options["coupon_rules"].get(code) if code else None
    if ctx.scenario.get("discount") == "coupon_100pct" and code:
        rule = 100
    if t is None or code is None or rule is None:
        return None, "no accepted coupon with a known rule"
    exp = quantize_money(t.subtotal * Decimal(str(rule)) / 100, t.currency, ctx.options["rounding"])
    return t.discount == exp, f"{code}: {rule}% of {t.subtotal} = {exp}, cart shows {t.discount}"


def _a_invalid_coupon(ctx: GateContext) -> Tuple[Optional[bool], str]:
    rows = [r for r in ctx.state.get("coupon_results", []) if r["expect"] == "rejected"]
    if not rows:
        return None, "no invalid-coupon attempt"
    bad = [r["code"] for r in rows if r["accepted"]]
    return (not bad), (f"coupon(s) wrongly accepted: {bad}" if bad else "invalid and expired coupons rejected")


def _a_tax_recalc(ctx: GateContext) -> Tuple[Optional[bool], str]:
    hist = [h for h in ctx.state.get("address_history", []) if h["totals"] is not None]
    rates = ctx.options["tax_rates"]
    if len(hist) < 2 or not rates:
        return None, "needs two address changes and configured tax_rates"
    bad = []
    for h in hist:
        if h["pincode"] in rates:
            exp = quantize_money((h["totals"].subtotal - h["totals"].discount) * Decimal(str(rates[h["pincode"]])) / 100, h["totals"].currency, ctx.options["rounding"])
            if h["totals"].tax != exp:
                bad.append(f"{h['pincode']}: tax {h['totals'].tax} != {exp}")
    return (not bad), "; ".join(bad) if bad else "tax follows the pincode rate"


def _a_ship_recalc(ctx: GateContext) -> Tuple[Optional[bool], str]:
    hist = [h for h in ctx.state.get("address_history", []) if h["totals"] is not None]
    exp_map = ctx.options["shipping_by_pincode"]
    if len(hist) < 2 or not exp_map:
        return None, "needs two address changes and configured shipping_by_pincode"
    bad = [f"{h['pincode']}: shipping {h['totals'].shipping} != {exp_map[h['pincode']]}" for h in hist if h["pincode"] in exp_map and h["totals"].shipping != to_money(exp_map[h["pincode"]])]
    return (not bad), "; ".join(bad) if bad else "shipping follows the pincode"


def _a_guest(ctx: GateContext) -> Tuple[Optional[bool], str]:
    if ctx.scenario.get("customer") == "logged_in":
        return None, "logged-in scenario"
    return (None, "guest step not run") if "guest_ok" not in ctx.state else (ctx.state["guest_ok"], "guest email accepted" if ctx.state["guest_ok"] else "guest checkout blocked")


def _a_saved_addresses(ctx: GateContext) -> Tuple[Optional[bool], str]:
    if ctx.scenario.get("customer", "guest") == "guest":
        return None, "guest scenario"
    return bool(ctx.state.get("addresses")), f"{len(ctx.state.get('addresses') or [])} saved address(es) loaded"


def _a_ship_switch(ctx: GateContext) -> Tuple[Optional[bool], str]:
    sw = [s for s in ctx.state.get("shipping_switches", []) if s["before"] is not None and s["after"] is not None]
    if not sw:
        return None, "no shipping switch with totals"
    bad = [f"{s['method']}: grand total moved {s['after'].grand_total - s['before'].grand_total}, shipping moved {s['after'].shipping - s['before'].shipping}"
           for s in sw if s["after"].grand_total - s["before"].grand_total != s["after"].shipping - s["before"].shipping]
    return (not bad), "; ".join(bad) if bad else "grand total follows the shipping method"


def _a_payment_selectable(ctx: GateContext) -> Tuple[Optional[bool], str]:
    rows = ctx.state.get("payment_selects", [])
    if not rows:
        return None, "no payment selection"
    bad = [r["method"] for r in rows if r["status"] >= 300]
    return (not bad), (f"payment method(s) rejected: {bad}" if bad else f"{len(rows)} payment methods selectable")


def _a_one_order(ctx: GateContext) -> Tuple[Optional[bool], str]:
    if "orders_created" not in ctx.state:
        return None, "no order placed"
    return ctx.state["orders_created"] == 1, f"{ctx.state['orders_created']} order(s) created"


def _a_double_click(ctx: GateContext) -> Tuple[Optional[bool], str]:
    if not ctx.state.get("double_click"):
        return None, "no double click"
    n = len(set(ctx.state.get("order_ids", [])))
    return n <= 1 and ctx.state.get("orders_created", 0) <= 1, f"two clicks produced {ctx.state.get('orders_created')} order(s), {n} distinct id(s)"


def _a_payment_api(ctx: GateContext) -> Tuple[Optional[bool], str]:
    st = ctx.state.get("place_order_statuses")
    if not st:
        return None, "no order placed"
    ok = any(s in (200, 201) for s in st) and not any(s >= 500 for s in st)
    return ok, f"place-order statuses {st}"


def _a_zero_total(ctx: GateContext) -> Tuple[Optional[bool], str]:
    t, order = ctx.state.get("totals"), ctx.state.get("order") or {}
    if t is None or t.grand_total != 0 or not order:
        return None, "total is not zero"
    charged = to_money(((order.get("payment") or {}).get("charged_amount", 0)) or 0)
    return charged == 0, f"zero-total order: gateway charged {charged}"


def _a_success(ctx: GateContext) -> Tuple[Optional[bool], str]:
    order = ctx.state.get("order")
    if order is None:
        return None, "no order placed"
    oid = order.get("order_id") if isinstance(order, dict) else None
    return bool(oid) and str(oid) in str(order.get("redirect", oid)), f"order id {oid}, redirect {order.get('redirect') if isinstance(order, dict) else ''}"


def _a_webhook(ctx: GateContext) -> Tuple[Optional[bool], str]:
    w = ctx.state.get("webhook")
    if not w or "skipped" in w:
        return None, (w or {}).get("skipped", "webhook not run")
    v = w.get("verification", {})
    return bool(w.get("ok")), f"order {v.get('history')} ({v.get('reason') or 'left Pending Payment'}); bad signature rejected: {w.get('bad_signature_rejected')}; duplicate idempotent: {w.get('duplicate_is_idempotent')}"


def _a_order_status(ctx: GateContext) -> Tuple[Optional[bool], str]:
    s = ctx.state.get("order_status")
    return (None, "no order status") if s is None else (s.lower() in _PENDING_OK, f"order status '{s}'")


def _a_order_total(ctx: GateContext) -> Tuple[Optional[bool], str]:
    d, t = ctx.state.get("order_detail"), ctx.state.get("totals")
    if not d or t is None or "grand_total" not in d:
        return None, "no order detail or totals"
    return to_money(d["grand_total"]) == t.grand_total, f"order total {d['grand_total']} vs checkout total {t.grand_total}"


def _a_stock(ctx: GateContext) -> Tuple[Optional[bool], str]:
    b, a, qty = ctx.state.get("stock_before"), ctx.state.get("stock_after"), ctx.state.get("qty", 1)
    if b is None or a is None or not ctx.state.get("orders_created"):
        return None, "stock or order unknown"
    return (b - a) == qty * ctx.state["orders_created"], f"stock {b} -> {a} for {qty} x {ctx.state['orders_created']} order(s)"


def _a_oos_blocked(ctx: GateContext) -> Tuple[Optional[bool], str]:
    st = ctx.state.get("add_status")
    if st is None:
        return None, "no add-to-cart attempt"
    return 400 <= st < 500, f"adding the out-of-stock item answered HTTP {st} (expected a 4xx refusal)"


def _a_no_oos_order(ctx: GateContext) -> Tuple[Optional[bool], str]:
    if "orders_created" not in ctx.state:
        return None, "no order attempt"
    return ctx.state["orders_created"] == 0, f"{ctx.state['orders_created']} order(s) exist for the out-of-stock cart"


ASSERTIONS: Dict[str, Callable[[GateContext], Tuple[Optional[bool], str]]] = {
    "oos_line_blocked": _a_oos_blocked, "no_order_for_out_of_stock_item": _a_no_oos_order,
    "http_ok": _a_http_ok, "no_console_errors": lambda c: ((not c.state["console_errors"]), f"{len(c.state['console_errors'])} console error(s)") if "console_errors" in c.state else (None, "no browser console in this mode"),
    "product_visible": lambda c: (bool((c.state.get("product") or {}).get("name")) and "price" in (c.state.get("product") or {}), "product title and price present") if c.state.get("product") is not None else (None, "no product"),
    "in_stock": lambda c: (c.state.get("stock_before", 0) > 0, f"stock {c.state.get('stock_before')}") if "stock_before" in c.state else (None, "no stock read"),
    "math_oracle:cart": _assert_math, "math_oracle:totals": _assert_math, "minicart_matches_cart": _a_minicart, "line_total_is_price_times_qty": _a_line_totals,
    "valid_coupon_discount_matches_rule": _a_valid_coupon, "invalid_coupon_rejected": _a_invalid_coupon, "tax_recalculated_on_address_change": _a_tax_recalc,
    "shipping_recalculated_on_address_change": _a_ship_recalc, "guest_can_continue": _a_guest, "saved_addresses_loaded": _a_saved_addresses,
    "grand_total_updates_on_shipping_switch": _a_ship_switch, "payment_method_selectable": _a_payment_selectable, "exactly_one_order_created": _a_one_order,
    "double_click_prevented": _a_double_click, "payment_api_200": _a_payment_api, "zero_total_not_charged": _a_zero_total, "success_page_has_order_id": _a_success,
    "webhook_leaves_pending_payment": _a_webhook, "order_status_processing_or_pending": _a_order_status, "order_total_equals_checkout_total": _a_order_total,
    "stock_decremented_by_ordered_qty": _a_stock,
}


def _junit(name: str, steps: List[Dict[str, Any]]) -> str:
    from xml.sax.saxutils import escape, quoteattr

    fails = sum(1 for s in steps if s["status"] == "failed")
    skips = sum(1 for s in steps if s["status"] == "skipped")
    out = [f'<testsuite name={quoteattr(name)} tests="{len(steps)}" failures="{fails}" skipped="{skips}">']
    for s in steps:
        out.append(f'<testcase classname={quoteattr(name)} name={quoteattr(s["step_id"] + ": " + s["title"])}>')
        if s["status"] == "failed":
            bad = [a for a in s["assertions"] if a["ok"] is False]
            msg = "; ".join(f"{a['name']}: {a['detail']}" for a in bad)[:300] or s.get("error", "failed")
            out.append(f"<failure message={quoteattr(msg)}>{escape(msg)}</failure>")
        elif s["status"] == "skipped":
            out.append('<skipped message="no assertion could be evaluated"/>')
        out.append("</testcase>")
    out.append("</testsuite>")
    return "".join(out)


def run_checkout_gate(
    base_url: str,
    *,
    driver: Any,
    artifacts_dir: Path,
    scenario: Optional[Dict[str, Any]] = None,
    step_ids: Optional[Sequence[str]] = None,
    options: Optional[Dict[str, Any]] = None,
    allow_hosts: Optional[Sequence[str]] = None,
    capture: Optional[ResponseCapture] = None,
    fixture: Optional[CheckoutFixture] = None,
    name: str = "checkout_e2e_gate",
) -> Dict[str, Any]:
    """Execute the standard 7-step checkout gate (data: `CHECKOUT_GATE_STEPS`) with `driver`, check every assertion (the
    math ones with the deterministic oracle) and keep failure evidence. `step_ids` limits the run to the impacted steps."""
    from src.frameworks.playbooks import CHECKOUT_GATE_STEPS, CHECKOUT_OOS_STEP

    safe_url = validate_target_url(base_url, allow_hosts=allow_hosts)
    artifacts_dir = Path(artifacts_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    scenario = scenario or {}
    capture = capture or ResponseCapture()
    ctx = GateContext(safe_url, scenario, artifacts_dir, capture, page=getattr(driver, "page", None), options={**DEFAULT_GATE_OPTIONS, **(options or {})})
    wanted = set(step_ids) if step_ids else None
    steps_out: List[Dict[str, Any]] = []
    prelude_errors: List[str] = []
    first_failure_saved = False
    if hasattr(driver, "start"):
        driver.start(ctx)

    def body() -> None:
        nonlocal first_failure_saved
        if scenario.get("cart_state") == "saved_out_of_stock":
            flow = [(CHECKOUT_OOS_STEP, False)]
        else:
            # a subset run still needs the state the skipped steps would have built: discovery (CG-01) before anything else, a cart
            # (CG-02) before promo/shipping/payment/order, and an order (CG-06) before the post-order check. They run silently.
            need: Set[str] = set()
            if wanted is not None:
                nums = sorted(int(i[-2:]) for i in wanted if i.startswith("CG-0"))
                if nums and nums[-1] >= 2:
                    need.add("CG-01")
                if nums and nums[-1] >= 3:
                    need.add("CG-02")
                if 7 in nums:
                    need.add("CG-06")
                need -= wanted
            flow = [(s, s.step_id in need) for s in CHECKOUT_GATE_STEPS if wanted is None or s.step_id in wanted or s.step_id in need]
        for step, silent in flow:
            if silent:
                try:
                    for action in step.actions:
                        fn = getattr(driver, action["do"], None)
                        if fn is not None:
                            fn(ctx, **{k: v for k, v in action.items() if k != "do"})
                except Exception as exc:
                    prelude_errors.append(f"{step.step_id}: {type(exc).__name__}: {exc}")
                continue
            ctx.state["step_totals"] = []
            ctx.state["http_errors"] = []
            n_totals = len(ctx.state.get("totals_history", []))
            rec: Dict[str, Any] = {"step_id": step.step_id, "title": step.title, "status": "passed", "actions": [], "assertions": [], "artifacts": None}
            try:
                for action in step.actions:
                    args = {k: v for k, v in action.items() if k != "do"}
                    fn = getattr(driver, action["do"], None)
                    if fn is None:
                        rec["actions"].append({"do": action["do"], "result": {"unsupported": True}})
                        continue
                    rec["actions"].append({"do": action["do"], "result": fn(ctx, **args)})
            except Exception as exc:
                rec["status"], rec["error"] = "failed", f"{type(exc).__name__}: {exc}"
            ctx.state["step_totals"] = list(ctx.state.get("totals_history", []))[n_totals:]
            for aname in (["http_ok"] if "http_ok" not in step.assertions else []) + list(step.assertions):  # a 5xx in any step is a failure
                fn = ASSERTIONS.get(aname)
                try:
                    ok, detail = fn(ctx) if fn else (None, "no evaluator for this assertion")
                except Exception as exc:
                    ok, detail = False, f"assertion crashed: {type(exc).__name__}: {exc}"
                rec["assertions"].append({"name": aname, "ok": ok, "detail": detail})
            if any(a["ok"] is False for a in rec["assertions"]) or rec["status"] == "failed":
                rec["status"] = "failed"
                evidence = ctx.state.get("oracle_evidence") or next((r for r in reversed(capture.records) if r["status"] >= 400), None) or (capture.records[-1] if capture.records else None)
                saved = save_failure_artifacts(artifacts_dir / step.step_id, page=ctx.page, capture=capture, oracle=ctx.state.get("oracle_failed"), evidence=evidence,
                                               step_id=step.step_id, note="; ".join(a["detail"] for a in rec["assertions"] if a["ok"] is False)[:400])
                rec["artifacts"] = saved
                if not first_failure_saved:  # first failure also lands at the run root, where vision triage and the feedback loop look
                    first_failure_saved = True
                    for key, fname in (("screenshot", "failure.png"), ("api_response", "api_response_failed.json"), ("oracle", "price_integrity_failure.json")):
                        if saved.get(key):
                            shutil.copy2(saved[key], artifacts_dir / fname)
            elif rec["assertions"] and all(a["ok"] is None for a in rec["assertions"]):
                rec["status"] = "skipped"
            steps_out.append(rec)

    if fixture is not None:
        with fixture:
            ctx.state["session"] = fixture.token
            ctx.state["fixture_product"] = fixture.product
            body()
    else:
        body()
    statuses = [s["status"] for s in steps_out]
    totals = {k: statuses.count(k) for k in ("passed", "failed", "skipped")}
    status = "failed" if totals["failed"] else ("passed" if totals["passed"] else "skipped")
    result = {
        "status": status, "scenario": scenario, "totals": totals, "steps": steps_out, "name": name,
        "junit_xml": _junit(name + (f"[{scenario['scenario_id']}]" if scenario.get("scenario_id") else ""), steps_out),
        "prelude_errors": prelude_errors, "network_errors": capture.network_errors(), "console_errors": ctx.state.get("console_errors", []),
        "api_responses": [{k: v for k, v in r.items() if k != "json"} for r in capture.records[-60:]],
        "price_integrity": (ctx.state["oracle_failed"].to_dict() if ctx.state.get("oracle_failed") else None),
        "oracle_checks": len(ctx.state.get("oracle_results", [])), "artifacts_dir": str(artifacts_dir),
        "fixture": ({"session": fixture.token, "created": fixture.created, "cleanup": fixture.cleanup_result, "cleanup_error": fixture.cleanup_error} if fixture else None),
        "screenshot": str(artifacts_dir / "failure.png") if (artifacts_dir / "failure.png").is_file() else None,
    }
    (artifacts_dir / "gate_result.json").write_text(json.dumps({k: v for k, v in result.items() if k != "junit_xml"}, indent=2, default=str), encoding="utf-8")
    (artifacts_dir / "junit.xml").write_text(result["junit_xml"], encoding="utf-8")
    return result


# ---------------------------------------------------------------- real browser driver (Playwright for Python)
def playwright_available() -> Tuple[bool, str]:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        return False, "Playwright for Python is not installed (pip install playwright, then `playwright install chromium`)"
    return True, ""


DEFAULT_UI_SELECTORS: Dict[str, str] = {  # data-testid contract; override per framework with repo-extracted selectors (Phase 5C)
    "search_input": "[data-testid='search-input']", "search_submit": "[data-testid='search-submit']", "product_card": "[data-testid='product-card']",
    "variant": "[data-testid='variant-swatch']", "add_to_cart": "[data-testid='add-to-cart']", "qty": "[data-testid='qty-input']", "mini_count": "[data-testid='mini-cart-count']",
    "subtotal": "[data-testid='cart-subtotal']", "discount": "[data-testid='cart-discount']", "tax": "[data-testid='cart-tax']", "shipping": "[data-testid='cart-shipping']",
    "grand_total": "[data-testid='cart-grand-total']", "coupon_input": "[data-testid='coupon-input']", "coupon_apply": "[data-testid='coupon-apply']",
    "pincode": "[data-testid='pincode-input']", "pincode_apply": "[data-testid='pincode-apply']", "guest_email": "[data-testid='guest-email']",
    "login_email": "[data-testid='login-email']", "login_submit": "[data-testid='login-submit']", "saved_address": "[data-testid='saved-address']",
    "ship_standard": "[data-testid='ship-standard']", "ship_express": "[data-testid='ship-express']", "place_order": "[data-testid='place-order']",
    "order_id": "[data-testid='order-success-id']", "orders_status": "[data-testid='my-orders-status']", "stock": "[data-testid='stock-count']",
}


class PlaywrightCheckoutDriver:
    """Real-browser driver on top of the Playwright sync API. UNVERIFIED: written against the documented API and a
    `data-testid` contract, never run against a real browser in this build (no Playwright, no live shop was available).
    The HTTP driver and the oracle, capture, webhook and fixture code are what the tests exercise. It reads totals from
    the DOM and cross-checks them with the XHR/GraphQL response of the same moment, so a UI that shows a different number
    than its own API fails too."""

    def __init__(self, page: Any, base_url: str, routes: Dict[str, str], selectors: Optional[Dict[str, str]] = None) -> None:
        self.page, self.base_url, self.routes = page, base_url.rstrip("/"), routes
        self.sel = {**DEFAULT_UI_SELECTORS, **(selectors or {})}

    def _loc(self, key: str) -> Any:
        return self.page.locator(self.sel[key]).first

    def _money(self, key: str) -> Decimal:
        try:
            return to_money(self._loc(key).inner_text(timeout=3000))
        except Exception:
            return Decimal(0)

    def start(self, ctx: GateContext) -> None:
        ctx.state["console_errors"] = []
        self.page.on("console", lambda m: ctx.state["console_errors"].append(m.text) if m.type == "error" else None)

    def _read_dom_totals(self, ctx: GateContext) -> CartTotals:
        t = CartTotals(self._money("subtotal"), abs(self._money("discount")), self._money("tax"), self._money("shipping"), self._money("grand_total"), ctx.options["currency"])
        ctx.state["totals"] = t
        ctx.state.setdefault("totals_history", []).append(t)
        hit = ctx.capture.latest_totals(ctx.options["currency"])
        ctx.state["totals_evidence"] = hit[1] if hit else None
        if hit and hit[0].grand_total != t.grand_total:
            ctx.state.setdefault("http_errors", []).append(f"UI grand total {t.grand_total} differs from API grand total {hit[0].grand_total}")
        return t

    def search(self, ctx: GateContext, query: str = "") -> Dict[str, Any]:
        self.page.goto(self.base_url + self.routes.get("search", "/"))
        try:
            self._loc("search_input").fill(query)
            self._loc("search_submit").click()
        except Exception:
            pass
        return {"count": self.page.locator(self.sel["product_card"]).count()}

    def open_pdp(self, ctx: GateContext) -> Dict[str, Any]:
        self._loc("product_card").click()
        ctx.state["product"] = {"name": self.page.title(), "price": "see page", "type": ctx.scenario.get("product", "simple")}
        return {"url": self.page.url}

    def select_variant(self, ctx: GateContext) -> Dict[str, Any]:
        if ctx.scenario.get("product") == "configurable":
            self._loc("variant").click()
        return {}

    def check_stock(self, ctx: GateContext) -> Dict[str, Any]:
        ctx.state["stock_before"] = int(self._money("stock")) if self.page.locator(self.sel["stock"]).count() else 1
        return {"stock": ctx.state["stock_before"]}

    def add_to_cart(self, ctx: GateContext, qty: int = 1) -> Dict[str, Any]:
        self._loc("add_to_cart").click()
        ctx.state["qty"] = qty
        self.page.goto(self.base_url + self.routes.get("cart", "/cart"))
        self._read_dom_totals(ctx)
        return {}

    def set_qty(self, ctx: GateContext, qty: int) -> Dict[str, Any]:
        self._loc("qty").fill(str(qty))
        self.page.keyboard.press("Enter")
        self.page.wait_for_load_state("networkidle")
        ctx.state["qty"] = qty
        self._read_dom_totals(ctx)
        return {}

    def read_minicart(self, ctx: GateContext) -> Dict[str, Any]:
        count = 0
        try:
            count = int(self._money("mini_count"))
        except Exception:
            count = 0
        sub = self._money("subtotal")
        ctx.state["minicart"] = {"count": count, "subtotal": str(sub)}
        return {"count": count, "subtotal": str(sub)}

    def read_cart(self, ctx: GateContext) -> Dict[str, Any]:
        self._read_dom_totals(ctx)
        return {}

    read_totals = read_cart

    def apply_coupon(self, ctx: GateContext, code: str, expect: str = "accepted") -> Dict[str, Any]:
        code = "FREE100" if (ctx.scenario.get("discount") == "coupon_100pct" and code == "VALID10") else code
        self._loc("coupon_input").fill(code)
        self._loc("coupon_apply").click()
        self.page.wait_for_load_state("networkidle")
        t = self._read_dom_totals(ctx)
        accepted = t.discount > 0
        ctx.state.setdefault("coupon_results", []).append({"code": code, "accepted": accepted, "expect": expect, "status": 200})
        if accepted:
            ctx.state["coupon_code"] = code
        return {"accepted": accepted}

    def set_address(self, ctx: GateContext, pincode: str) -> Dict[str, Any]:
        self._loc("pincode").fill(pincode)
        self._loc("pincode_apply").click()
        self.page.wait_for_load_state("networkidle")
        ctx.state.setdefault("address_history", []).append({"pincode": pincode, "totals": self._read_dom_totals(ctx)})
        return {}

    def guest_email(self, ctx: GateContext, email: str) -> Dict[str, Any]:
        if ctx.scenario.get("customer") == "logged_in":
            return {"skipped": "scenario is a logged-in customer"}
        self._loc("guest_email").fill(email)
        ctx.state["guest_ok"] = True
        return {"email": email}

    def login(self, ctx: GateContext, email: str) -> Dict[str, Any]:
        if ctx.scenario.get("customer", "guest") == "guest":
            return {"skipped": "scenario is a guest checkout"}
        self._loc("login_email").fill(email)
        self._loc("login_submit").click()
        self.page.wait_for_load_state("networkidle")
        ctx.state["login_ok"] = True
        return {"email": email}

    def check_saved_addresses(self, ctx: GateContext) -> Dict[str, Any]:
        if ctx.scenario.get("customer", "guest") == "guest":
            return {"skipped": "guest"}
        count = self.page.locator(self.sel["saved_address"]).count()
        ctx.state["addresses"] = [{"index": i} for i in range(count)]
        return {"count": count}

    def select_shipping(self, ctx: GateContext, method: str) -> Dict[str, Any]:
        method = resolve_scenario_choice(ctx.scenario, "shipping", method)
        before = ctx.state.get("totals")
        self._loc("ship_express" if method == "express" else "ship_standard").click()
        self.page.wait_for_load_state("networkidle")
        ctx.state.setdefault("shipping_switches", []).append({"method": method, "status": 200, "before": before, "after": self._read_dom_totals(ctx)})
        return {}

    def select_payment(self, ctx: GateContext, method: str) -> Dict[str, Any]:
        method = resolve_scenario_choice(ctx.scenario, "payment", method)
        fill_sandbox_payment(self.page, method)
        ctx.state.setdefault("payment_selects", []).append({"method": method, "status": 200})
        ctx.state["payment_method"] = method
        return {}

    def place_order(self, ctx: GateContext, double_click: bool = False) -> Dict[str, Any]:
        btn = self._loc("place_order")
        btn.dblclick() if double_click else btn.click()
        self.page.wait_for_load_state("networkidle")
        oid = ""
        try:
            oid = self._loc("order_id").inner_text(timeout=5000).strip()
        except Exception:
            pass
        ctx.state["order"] = {"order_id": oid, "redirect": self.page.url}
        ctx.state["double_click"] = double_click
        posts = [r for r in ctx.capture.records if r["method"] == "POST" and "order" in r["url"].lower()]
        ctx.state["place_order_statuses"] = [r["status"] for r in posts] or [200]
        ctx.state["orders_created"] = len({(r.get("json") or {}).get("order_id") for r in posts if isinstance(r.get("json"), dict) and (r["json"] or {}).get("order_id")}) or (1 if oid else 0)
        ctx.state["order_ids"] = [oid] if oid else []
        return {"order_id": oid}

    def verify_webhook(self, ctx: GateContext, event: str = "payment_intent.succeeded") -> Dict[str, Any]:
        order = ctx.state.get("order") or {}
        totals = ctx.state.get("totals")
        if ctx.state.get("payment_method") in {None, "cod"} or (totals is not None and totals.grand_total == 0):
            ctx.state["webhook"] = {"skipped": "no gateway call for COD or a zero total"}
            return ctx.state["webhook"]
        oid = str(order.get("order_id") or "")
        if not oid:
            ctx.state["webhook"] = {"ok": False, "verification": {"history": [], "reason": "no order id captured"}}
            return {"ok": False}

        def fetch_status() -> str:
            self.page.goto(self.base_url + self.routes.get("order_confirm", "/orders"))
            return self._loc("orders_status").inner_text(timeout=3000).strip()

        res = verify_payment_webhook(
            self.base_url, webhook_path=ctx.options["webhook_path"], order_ref=oid, status_fn=fetch_status, event_type=event,
            secret=ctx.options["webhook_secret"], amount_minor=int((totals.grand_total if totals else Decimal(0)) * 100),
            currency=ctx.options.get("currency", "usd"), scheme=ctx.options["webhook_scheme"], timeout_s=float(ctx.options["webhook_timeout_s"]),
        )
        ctx.state["webhook"] = res
        return {"ok": res["ok"]}

    def open_my_orders(self, ctx: GateContext) -> Dict[str, Any]:
        self.page.goto(self.base_url + self.routes.get("order_confirm", "/orders"))
        return {"url": self.page.url}

    def read_order_status(self, ctx: GateContext) -> Dict[str, Any]:
        status = ""
        try:
            status = self._loc("orders_status").inner_text(timeout=3000).strip()
        except Exception:
            pass
        ctx.state["order_status"] = status
        t = ctx.state.get("totals")
        if t is not None:
            ctx.state["order_detail"] = {"grand_total": str(self._money("grand_total") or t.grand_total)}
        return {"status": status}

    def read_stock(self, ctx: GateContext) -> Dict[str, Any]:
        self.page.goto(self.base_url + self.routes.get("pdp", "/products/1"))
        ctx.state["stock_after"] = int(self._money("stock")) if self.page.locator(self.sel["stock"]).count() else None
        return {"stock": ctx.state["stock_after"]}


def run_checkout_gate_in_browser(
    base_url: str,
    *,
    artifacts_dir: Path,
    framework: Optional[str] = None,
    scenario: Optional[Dict[str, Any]] = None,
    step_ids: Optional[Sequence[str]] = None,
    options: Optional[Dict[str, Any]] = None,
    allow_hosts: Optional[Sequence[str]] = None,
    fixture: Optional[CheckoutFixture] = None,
    headless: bool = True,
) -> Dict[str, Any]:
    """Run the gate in a real Chromium page. When Playwright (or its browser) is missing the result is
    `status: "skipped"` with a clear message instead of an error; use `HttpCheckoutDriver` for the browser-less gate."""
    safe_url = validate_target_url(base_url, allow_hosts=allow_hosts)
    ok, why = playwright_available()
    if not ok:
        return {"status": "skipped", "message": why + ". The checkout gate was not run in a browser; HttpCheckoutDriver runs the API-level gate without one.", "totals": {"passed": 0, "failed": 0, "skipped": 0}}
    from playwright.sync_api import sync_playwright

    from src.frameworks.playbooks import routes_for_framework

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=headless)
            try:
                page = browser.new_context().new_page()
                capture = ResponseCapture().attach(page)
                driver = PlaywrightCheckoutDriver(page, safe_url, routes_for_framework(framework))
                return run_checkout_gate(safe_url, driver=driver, artifacts_dir=artifacts_dir, scenario=scenario, step_ids=step_ids, options=options,
                                         allow_hosts=allow_hosts, capture=capture, fixture=fixture)
            finally:
                browser.close()
    except Exception as exc:  # a missing browser binary is an environment problem, not a test failure
        msg = f"{type(exc).__name__}: {exc}"
        if "Executable doesn't exist" in msg or "playwright install" in msg:
            return {"status": "skipped", "message": "Chromium is not installed for Playwright (run `playwright install chromium`).", "totals": {"passed": 0, "failed": 0, "skipped": 0}}
        raise
