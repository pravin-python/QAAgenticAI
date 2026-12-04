from __future__ import annotations

"""
A tiny local fake storefront for the Phase 5D checkout tests (stdlib `http.server` only, 127.0.0.1).

It speaks the generic checkout JSON contract that `HttpCheckoutDriver` uses (products, cart, coupon, address, shipping,
payment, auth, orders, stock), a signed payment webhook, and QA hooks (`/__qa/reset|seed|cleanup`). Its pricing is
CORRECT by default; `bugs=` plants one or more defects so the tests can prove each is caught:

  wrong_total          grand total is 0.01 too high whenever a coupon is applied
  express_total_stale  switching to express shipping changes the shipping line but not the grand total
  coupon_crash         the coupon validator raises (HTTP 500, traceback in `log_lines`); the culprit line is marked PLANTED-BUG
  double_order         two concurrent place-order clicks create two orders
  webhook_ignored      the payment webhook answers 200 but never moves the order out of Pending Payment
  free_order_charged   a 100% discount order still charges the gateway
  stock_not_decremented  placing an order does not reduce stock

It is test infrastructure, not a model of any real shop: no real payment, no real framework behaviour.
"""

import hashlib
import hmac
import json
import threading
import time
import traceback
from decimal import ROUND_HALF_UP, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

CENT = Decimal("0.01")
WEBHOOK_SECRET = "whsec_qa_test"
TAX_BY_PINCODE = {"110001": Decimal("18"), "560001": Decimal("12")}


def money(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


class FakeStorefront:
    def __init__(self, bugs: Set[str] | List[str] | Tuple[str, ...] = ()) -> None:
        self.bugs = set(bugs)
        self.products: Dict[str, Dict[str, Any]] = {}
        self.carts: Dict[str, Dict[str, Any]] = {}
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.processed_events: Set[str] = set()
        self.log_lines: List[str] = []
        self.cleanup_log: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self._seq = 0
        self._reset_catalog()
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    # ----------------------------------------------------------- lifecycle
    def _reset_catalog(self) -> None:
        self.products = {
            "SHIRT-1": {"sku": "SHIRT-1", "name": "Test Shirt", "price": "20.00", "stock": 25, "type": "simple"},
            "TEE-CFG": {"sku": "TEE-CFG", "name": "Config Shirt", "price": "25.00", "stock": 40, "type": "configurable",
                        "variants": [{"sku": "TEE-CFG-M", "stock": 10, "price": "25.00"}, {"sku": "TEE-CFG-L", "stock": 0, "price": "25.00"}]},
            "TEE-CFG-M": {"sku": "TEE-CFG-M", "name": "Config Shirt M", "price": "25.00", "stock": 10, "type": "simple"},
        }

    def start(self) -> "FakeStorefront":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:  # silence
                return

            def _send(self, status: int, payload: Any, ctype: str = "application/json") -> None:
                body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
                raw = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _dispatch(self, method: str) -> None:
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    status, payload, ctype = outer.handle(method, parsed.path, parse_qs(parsed.query), raw, dict(self.headers.items()))
                except Exception:
                    outer.log_lines.append(traceback.format_exc())
                    status, payload, ctype = 500, {"error": "Internal Server Error"}, "application/json"
                self._send(status, payload, ctype)

            def do_GET(self) -> None:
                self._dispatch("GET")

            def do_POST(self) -> None:
                self._dispatch("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self.httpd is not None
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    def __enter__(self) -> "FakeStorefront":
        return self.start()

    def __exit__(self, *a: Any) -> None:
        self.stop()

    # ----------------------------------------------------------- state helpers
    def _cart(self, sid: str) -> Dict[str, Any]:
        return self.carts.setdefault(sid, {"items": {}, "coupon": None, "pincode": None, "shipping": None, "payment": None, "customer": "guest",
                                           "email": None, "orders": [], "placed": None})

    def totals(self, cart: Dict[str, Any]) -> Dict[str, Any]:
        lines, sub = [], Decimal(0)
        for sku, qty in cart["items"].items():
            p = Decimal(self.products[sku]["price"])
            lt = money(p * qty)
            sub += lt
            lines.append({"sku": sku, "price": str(p), "qty": qty, "line_total": str(lt)})
        sub = money(sub)
        discount = Decimal(0)
        if cart["coupon"] == "VALID10":
            discount = money(sub * Decimal(10) / 100)
        elif cart["coupon"] == "FREE100":
            discount = sub
        rate = TAX_BY_PINCODE.get(cart["pincode"] or "", Decimal(0))
        tax = money((sub - discount) * rate / 100)
        method = cart["shipping"]
        if method == "express":
            shipping = Decimal("12.50")
        elif method == "standard":
            shipping = Decimal("5.00")
        else:
            shipping = Decimal(0)
        grand = money(sub - discount + tax + shipping)
        if "wrong_total" in self.bugs and cart["coupon"]:
            grand += CENT
        if "express_total_stale" in self.bugs and method == "express":
            grand = money(sub - discount + tax)
        return {"items": lines, "totals": {"subtotal": str(sub), "discount": str(discount), "tax": str(tax), "shipping": str(shipping), "grand_total": str(grand),
                                           "currency": "USD"}, "coupon": cart["coupon"]}

    def validate_coupon(self, code: str) -> Tuple[bool, str]:
        rules = {"VALID10": None, "FREE100": None}
        if "coupon_crash" in self.bugs:
            return rules[code.lower()] is None, "ok"  # PLANTED-BUG: the lookup key is lower-cased, so every real code raises KeyError
        if code == "EXPIRED":
            return False, "Coupon has expired"
        return (code in rules), ("ok" if code in rules else "Coupon code is not valid")

    def _next(self, prefix: str) -> str:
        with self.lock:
            self._seq += 1
            return f"{prefix}-{self._seq:05d}"

    # ----------------------------------------------------------- routing
    def handle(self, method: str, path: str, query: Dict[str, List[str]], raw: bytes, headers: Dict[str, str]) -> Tuple[int, Any, str]:
        headers = {k.lower(): v for k, v in headers.items()}  # urllib capitalises header names differently from browsers
        sid = headers.get("x-qa-session") or "anon"
        body: Dict[str, Any] = json.loads(raw.decode("utf-8")) if raw.strip() and path != "/webhooks/payment" else {}
        J = "application/json"
        if path == "/" or path == "/cart":
            cart = self.totals(self._cart(sid))
            t = cart["totals"]
            html = ("<html><body><h1 data-testid='title'>Fake Storefront</h1>" + "".join(
                f"<div data-testid='cart-{k.replace('_', '-')}'>{v}</div>" for k, v in t.items() if k != "currency") + "</body></html>")
            return 200, html, "text/html"
        if path == "/__qa/reset":
            self.carts[body.get("session", sid)] = {"items": {}, "coupon": None, "pincode": None, "shipping": None, "payment": None,
                                                     "customer": body.get("customer", "guest"), "email": None, "orders": [], "placed": None}
            return 200, {"session": body.get("session", sid)}, J
        if path == "/__qa/seed":
            ptype = body.get("type", "simple")
            sku = "TEE-CFG" if ptype == "configurable" else "SHIRT-1"
            self.products[sku]["stock"] = int(body.get("stock", 25))
            if ptype == "configurable":
                self.products["TEE-CFG-M"]["stock"] = int(body.get("stock", 25))
            return 200, {"sku": sku, "stock": self.products[sku]["stock"]}, J
        if path == "/__qa/cleanup":
            token = body.get("session", sid)
            removed = [oid for oid, o in list(self.orders.items()) if o["session"] == token]
            for oid in removed:
                del self.orders[oid]
            self.carts.pop(token, None)
            self.cleanup_log.append({"session": token, "removed_orders": removed, "created": body.get("created")})
            return 200, {"removed_orders": removed}, J
        if path == "/api/products" and method == "GET":
            q = (query.get("q") or [""])[0].lower()
            return 200, [{k: v for k, v in p.items()} for p in self.products.values() if p["sku"] != "TEE-CFG-M" and (not q or q in p["name"].lower())], J
        if path.startswith("/api/products/"):
            p = self.products.get(path.rsplit("/", 1)[1])
            return (200, p, J) if p else (404, {"error": "not found"}, J)
        if path.startswith("/api/stock/"):
            p = self.products.get(path.rsplit("/", 1)[1])
            return (200, {"sku": p["sku"], "stock": p["stock"]}, J) if p else (404, {"error": "not found"}, J)
        cart = self._cart(sid)
        if path == "/api/cart" and method == "GET":
            return 200, self.totals(cart), J
        if path == "/api/cart/mini":
            t = self.totals(cart)["totals"]
            return 200, {"count": sum(cart["items"].values()), "subtotal": t["subtotal"]}, J
        if path == "/api/cart/items" and method == "POST":
            sku = body.get("sku")
            if sku not in self.products or self.products[sku]["stock"] <= 0:
                return 422, {"error": "out of stock or unknown sku"}, J
            cart["items"][sku] = cart["items"].get(sku, 0) + int(body.get("qty", 1))
            return 200, self.totals(cart), J
        if path.startswith("/api/cart/items/") and method == "POST":
            sku = path.rsplit("/", 1)[1]
            cart["items"][sku] = int(body.get("qty", 1))
            return 200, self.totals(cart), J
        if path == "/api/cart/coupon":
            ok, why = self.validate_coupon(str(body.get("code", "")))
            if not ok:
                return 422, {"error": why}, J
            cart["coupon"] = body["code"]
            return 200, self.totals(cart), J
        if path == "/api/cart/address":
            cart["pincode"] = str(body.get("pincode", ""))
            return 200, self.totals(cart), J
        if path == "/api/cart/shipping":
            cart["shipping"] = body.get("method")
            return 200, self.totals(cart), J
        if path == "/api/cart/payment":
            cart["payment"] = body.get("method")
            return 200, {"payment_method": cart["payment"]}, J
        if path == "/api/auth/guest":
            cart["email"] = body.get("email")
            return 200, {"guest": True}, J
        if path == "/api/auth/login":
            cart["customer"] = "logged_in"
            return 200, {"customer": body.get("email")}, J
        if path == "/api/account/addresses":
            return 200, ([{"id": 1, "line1": "1 Test Street", "pincode": "110001"}] if cart["customer"] == "logged_in" else []), J
        if path == "/api/orders" and method == "GET":
            return 200, [self.orders[o] for o in cart["orders"] if o in self.orders], J
        if path == "/api/orders" and method == "POST":
            return self.place_order(sid, cart)
        if path.startswith("/api/orders/") and method == "GET":
            o = self.orders.get(path.rsplit("/", 1)[1])
            return (200, o, J) if o else (404, {"error": "no such order"}, J)
        if path == "/webhooks/payment" and method == "POST":
            return self.webhook(raw, headers)
        return 404, {"error": "not found", "path": path}, J

    def place_order(self, sid: str, cart: Dict[str, Any]) -> Tuple[int, Any, str]:
        J = "application/json"
        if not cart["items"]:
            return 422, {"error": "cart is empty"}, J
        if "double_order" in self.bugs:
            already = cart["placed"] is not None
            time.sleep(0.15)  # PLANTED-BUG: check and create are not atomic, so two fast clicks both pass the check
        else:
            with self.lock:
                already = cart["placed"] is not None
                if not already:
                    cart["placed"] = "pending"
        if already and "double_order" not in self.bugs:
            return 200, self.orders[cart["placed"]] if cart["placed"] in self.orders else {"order_id": cart["placed"]}, J
        t = self.totals(cart)
        grand = Decimal(t["totals"]["grand_total"])
        method = cart["payment"] or "cod"
        oid = self._next("ORD")
        if grand == 0:
            status = "processing"
        elif method == "cod":
            status = "pending"
        else:
            status = "pending_payment"
        charged = grand if (method != "cod" and (grand > 0 or "free_order_charged" in self.bugs)) else Decimal(0)
        if "free_order_charged" in self.bugs and cart["coupon"] == "FREE100" and method != "cod":
            charged = money(Decimal(t["totals"]["subtotal"]))
        order = {"order_id": oid, "status": status, "grand_total": t["totals"]["grand_total"], "items": t["items"], "session": sid, "payment_method": method,
                 "payment": {"charged_amount": str(charged)}, "redirect": f"/checkout/success/{oid}"}
        with self.lock:
            self.orders[oid] = order
            cart["orders"].append(oid)
            cart["placed"] = oid
            if "stock_not_decremented" not in self.bugs:
                for sku, qty in cart["items"].items():
                    self.products[sku]["stock"] -= qty
        return 201, order, J

    def webhook(self, raw: bytes, headers: Dict[str, str]) -> Tuple[int, Any, str]:
        J = "application/json"
        sig = headers.get("stripe-signature") or ""
        parts = dict(p.split("=", 1) for p in sig.split(",") if "=" in p)
        expect = hmac.new(WEBHOOK_SECRET.encode(), f"{parts.get('t', '')}.".encode() + raw, hashlib.sha256).hexdigest()
        if not parts.get("v1") or not hmac.compare_digest(parts["v1"], expect):
            return 400, {"error": "bad signature"}, J
        event = json.loads(raw.decode("utf-8"))
        eid = event.get("id", "")
        if eid in self.processed_events:
            return 200, {"duplicate": True}, J
        self.processed_events.add(eid)
        if "webhook_ignored" in self.bugs:
            return 200, {"received": True}, J
        ref = ((event.get("data") or {}).get("object") or {}).get("metadata", {}).get("order_ref") or (((event.get("payload") or {}).get("order") or {}).get("entity") or {}).get("receipt")
        with self.lock:
            if ref in self.orders and self.orders[ref]["status"] == "pending_payment":
                self.orders[ref]["status"] = "processing"
        return 200, {"received": True}, J
