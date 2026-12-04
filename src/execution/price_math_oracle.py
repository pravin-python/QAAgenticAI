from __future__ import annotations

"""Deterministic math and price-integrity oracle for checkout QA (zero LLM, no network, no browser).

Split out of `playwright_runner.py` (behaviour unchanged). Cart / tax / coupon / shipping / multi-currency
assertions: `Subtotal - Discount + Tax + Shipping == Grand Total` in integer minor units.
Layer 0: imports nothing from the other `src/execution` runner modules.
"""

import re as _re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP
from dataclasses import dataclass, field


# ---------------------------------------------------------------- math and price-integrity oracle
CURRENCY_EXPONENT: Dict[str, int] = {"JPY": 0, "KRW": 0, "VND": 0, "CLP": 0, "ISK": 0, "KWD": 3, "BHD": 3, "OMR": 3, "JOD": 3, "TND": 3}


ROUNDING = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN}


def currency_exponent(currency: str) -> int:
    return CURRENCY_EXPONENT.get((currency or "USD").upper(), 2)


def minor_unit(currency: str) -> Decimal:
    return Decimal(1).scaleb(-currency_exponent(currency))


def to_money(value: Any) -> Decimal:
    """Parse a number or a displayed price ('$1,234.50', '1.234,50 EUR', 'Rs. 1,299', '-5.00') into a Decimal."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError(f"not a money value: {value!r}")
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = str(value).strip()
    neg = text.startswith("-") or (text.startswith("(") and text.endswith(")")) or "−" in text
    s = _re.sub(r"[^0-9,.]", "", text).strip(".,")  # strips the stray dot of "Rs." or a trailing comma
    if not s:
        raise ValueError(f"not a money value: {value!r}")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s:
        head, _, tail = s.rpartition(",")
        s = s.replace(",", "") if (len(tail) == 3 and "," not in head and head) or s.count(",") > 1 else head + "." + tail
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"not a money value: {value!r}") from exc
    return -d if neg else d


def quantize_money(amount: Decimal, currency: str = "USD", rounding: str = "half_up") -> Decimal:
    return Decimal(amount).quantize(minor_unit(currency), rounding=ROUNDING[rounding])


@dataclass
class CartLine:
    unit_price: Decimal
    qty: int
    line_total: Optional[Decimal] = None
    sku: str = ""


@dataclass
class CartTotals:
    subtotal: Decimal
    discount: Decimal  # always a positive magnitude
    tax: Decimal
    shipping: Decimal
    grand_total: Decimal
    currency: str = "USD"
    lines: List[CartLine] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"subtotal": str(self.subtotal), "discount": str(self.discount), "tax": str(self.tax), "shipping": str(self.shipping),
                "grand_total": str(self.grand_total), "currency": self.currency,
                "lines": [{"sku": l.sku, "unit_price": str(l.unit_price), "qty": l.qty, "line_total": str(l.line_total) if l.line_total is not None else None} for l in self.lines]}


@dataclass
class OracleResult:
    ok: bool
    expected_grand_total: Decimal
    actual_grand_total: Decimal
    delta: Decimal
    violations: List[str] = field(default_factory=list)
    checks: List[Dict[str, Any]] = field(default_factory=list)
    currency: str = "USD"
    zero_gateway: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "expected_grand_total": str(self.expected_grand_total), "actual_grand_total": str(self.actual_grand_total), "delta": str(self.delta),
                "violations": list(self.violations), "checks": list(self.checks), "currency": self.currency, "zero_gateway": self.zero_gateway}


def verify_price_integrity(
    totals: CartTotals,
    *,
    tolerance_minor: int = 0,
    rounding: str = "half_up",
    expected_discount_percent: Optional[Any] = None,
    expected_tax_rate: Optional[Any] = None,
    tax_includes_shipping: bool = False,
) -> OracleResult:
    """Zero-LLM oracle: `Subtotal - Discount + Tax + Shipping == Grand Total` in the currency's minor unit, plus line math,
    discount cap, and optional rule checks (percent discount, tax rate). `tolerance_minor` allows N minor units of
    rounding drift (default 0 = exact). A failed check never raises: it is reported in `violations`."""
    cur = totals.currency
    mu = minor_unit(cur)
    q = lambda v: quantize_money(v, cur, rounding)  # noqa: E731
    checks: List[Dict[str, Any]] = []
    violations: List[str] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})
        if not ok:
            violations.append(f"{name}: {detail}")

    for amount_name in ("subtotal", "discount", "tax", "shipping", "grand_total"):
        v = getattr(totals, amount_name)
        check(f"non_negative_{amount_name}", v >= 0, f"{amount_name}={v}")
    if totals.lines:
        for l in totals.lines:
            expect_line = q(l.unit_price * l.qty)
            if l.line_total is not None:
                check("line_total", abs(l.line_total - expect_line) <= tolerance_minor * mu, f"{l.sku or 'line'}: {l.unit_price} x {l.qty} = {expect_line}, shown {l.line_total}")
        expected_sub = sum((l.line_total if l.line_total is not None else q(l.unit_price * l.qty) for l in totals.lines), Decimal(0))
        check("subtotal_is_sum_of_lines", abs(totals.subtotal - expected_sub) <= tolerance_minor * mu, f"sum of lines {expected_sub}, subtotal shown {totals.subtotal}")
    check("discount_not_above_subtotal", totals.discount <= totals.subtotal + tolerance_minor * mu, f"discount {totals.discount} vs subtotal {totals.subtotal}")
    if expected_discount_percent is not None:
        exp_disc = q(totals.subtotal * Decimal(str(expected_discount_percent)) / 100)
        check("discount_matches_percent_rule", abs(totals.discount - exp_disc) <= tolerance_minor * mu, f"{expected_discount_percent}% of {totals.subtotal} = {exp_disc}, shown {totals.discount}")
    if expected_tax_rate is not None:
        base = totals.subtotal - totals.discount + (totals.shipping if tax_includes_shipping else Decimal(0))
        exp_tax = q(base * Decimal(str(expected_tax_rate)) / 100)
        check("tax_matches_rate", abs(totals.tax - exp_tax) <= tolerance_minor * mu, f"{expected_tax_rate}% of {base} = {exp_tax}, shown {totals.tax}")
    expected = q(totals.subtotal - totals.discount + totals.tax + totals.shipping)
    delta = totals.grand_total - expected
    check("grand_total_equation", abs(delta) <= tolerance_minor * mu,
          f"subtotal {totals.subtotal} - discount {totals.discount} + tax {totals.tax} + shipping {totals.shipping} = {expected}, shown {totals.grand_total} (delta {delta})")
    return OracleResult(ok=not violations, expected_grand_total=expected, actual_grand_total=totals.grand_total, delta=delta, violations=violations,
                        checks=checks, currency=cur, zero_gateway=totals.grand_total == 0)


def verify_multi_currency(base: CartTotals, rate: Any, converted: CartTotals, *, tolerance_minor: int = 1, rounding: str = "half_up") -> OracleResult:
    """Each converted amount must equal `round(base amount * rate)` within `tolerance_minor` minor units of the target
    currency, and the converted totals must still satisfy the grand-total equation (same tolerance)."""
    r = Decimal(str(rate))
    mu = minor_unit(converted.currency)
    violations: List[str] = []
    checks: List[Dict[str, Any]] = []
    for name in ("subtotal", "discount", "tax", "shipping", "grand_total"):
        exp = quantize_money(getattr(base, name) * r, converted.currency, rounding)
        got = getattr(converted, name)
        ok = abs(got - exp) <= tolerance_minor * mu
        checks.append({"check": f"converted_{name}", "ok": ok, "detail": f"{getattr(base, name)} {base.currency} x {r} = {exp} {converted.currency}, shown {got}"})
        if not ok:
            violations.append(f"converted_{name}: {getattr(base, name)} {base.currency} x {r} = {exp} {converted.currency}, shown {got}")
    inner = verify_price_integrity(converted, tolerance_minor=tolerance_minor, rounding=rounding)
    checks += inner.checks
    violations += inner.violations
    return OracleResult(ok=not violations, expected_grand_total=inner.expected_grand_total, actual_grand_total=converted.grand_total, delta=inner.delta,
                        violations=violations, checks=checks, currency=converted.currency, zero_gateway=converted.grand_total == 0)


def tier_unit_price(qty: int, tiers: Sequence[Tuple[int, Any]], base_price: Any) -> Decimal:
    """Unit price for a quantity under tier pricing `[(min_qty, unit_price), ...]` (highest matching tier wins)."""
    best = to_money(base_price)
    best_min = 0
    for min_qty, price in tiers:
        if qty >= int(min_qty) >= best_min:
            best, best_min = to_money(price), int(min_qty)
    return best


def totals_from_payload(payload: Any, currency: str = "") -> Optional[CartTotals]:
    """Read cart totals out of a REST/GraphQL response body of common shapes: a flat `totals` object (Magento REST, this
    runner's generic contract), Magento `total_segments`, Magento GraphQL `cart.prices`, WooCommerce Store API
    (minor units) and Shopify `cart.js` (minor units). Returns None when no totals can be recognised."""
    try:
        return _totals_from_payload(payload, currency)
    except (ValueError, InvalidOperation, TypeError, KeyError):
        return None


def _num(d: Dict[str, Any], *names: str, default: Optional[Decimal] = None) -> Optional[Decimal]:
    for n in names:
        if n in d and d[n] is not None and d[n] != "":
            return to_money(d[n])
    return default


def _totals_from_payload(p: Any, currency: str) -> Optional[CartTotals]:
    if not isinstance(p, dict):
        return None
    if isinstance(p.get("data"), dict):  # GraphQL envelope
        cart = p["data"].get("cart") or p["data"].get("order") or {}
        prices = cart.get("prices") if isinstance(cart, dict) else None
        if isinstance(prices, dict):
            val = lambda k: to_money((prices.get(k) or {}).get("value")) if isinstance(prices.get(k), dict) else Decimal(0)  # noqa: E731
            disc = sum((to_money((d.get("amount") or {}).get("value", 0)) for d in prices.get("discounts") or []), Decimal(0))
            gt = prices.get("grand_total") or {}
            ship = Decimal(0)
            for a in cart.get("shipping_addresses") or []:
                ship += to_money(((a.get("selected_shipping_method") or {}).get("amount") or {}).get("value", 0))
            sub = val("subtotal_excluding_tax")
            tax = sum((to_money((t.get("amount") or {}).get("value", 0)) for t in prices.get("applied_taxes") or []), Decimal(0))
            return CartTotals(sub, abs(disc), tax, ship, to_money(gt.get("value")), currency or gt.get("currency") or "USD")
        return None
    t = p.get("totals") if isinstance(p.get("totals"), dict) else p
    if "total_price" in t and "total_items" in t:  # WooCommerce Store API: minor units
        exp = int(t.get("currency_minor_unit", 2))
        f = lambda k: to_money(t.get(k, 0)) / (Decimal(10) ** exp)  # noqa: E731
        return CartTotals(f("total_items"), abs(f("total_discount")), f("total_tax"), f("total_shipping"), f("total_price"), currency or t.get("currency_code") or "USD")
    if "items_subtotal_price" in p and "total_price" in p:  # Shopify cart.js: minor units
        f = lambda k: to_money(p.get(k, 0)) / Decimal(100)  # noqa: E731
        return CartTotals(f("items_subtotal_price"), abs(f("total_discount")), Decimal(0), Decimal(0), f("total_price"), currency or p.get("currency") or "USD")
    if isinstance(p.get("total_segments"), list):  # Magento REST totals
        seg = {s.get("code"): s.get("value") for s in p["total_segments"] if isinstance(s, dict)}
        return CartTotals(to_money(seg.get("subtotal", 0)), abs(to_money(seg.get("discount", 0))), to_money(seg.get("tax", 0)), to_money(seg.get("shipping", 0)),
                          to_money(seg.get("grand_total", 0)), currency or p.get("quote_currency_code") or "USD")
    if "grand_total" in t or "total" in t:
        gt = _num(t, "grand_total", "total")
        sub = _num(t, "subtotal", "sub_total", default=Decimal(0))
        disc = abs(_num(t, "discount", "discount_amount", "total_discount", default=Decimal(0)))
        tax = _num(t, "tax", "tax_amount", "total_tax", default=Decimal(0))
        ship = _num(t, "shipping", "shipping_amount", "shipping_total", default=Decimal(0))
        lines: List[CartLine] = []
        for it in (p.get("items") or t.get("items") or []):
            if isinstance(it, dict) and ("price" in it or "unit_price" in it):
                lt = _num(it, "line_total", "row_total")
                lines.append(CartLine(_num(it, "unit_price", "price"), int(it.get("qty", it.get("quantity", 1))), lt, str(it.get("sku", ""))))
        return CartTotals(sub, disc, tax, ship, gt, currency or str(t.get("currency") or p.get("currency") or "USD"), lines)
    return None
