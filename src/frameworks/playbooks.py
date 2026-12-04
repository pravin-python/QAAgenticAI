from __future__ import annotations

"""
Pre-built E-Commerce & Web QA Playbooks (`storefront_e2e` and `admin_api`).

Works across Magento 2, Shopify, Shopware 6, Laravel/WooCommerce, Django, and React/Next/MERN/MEAN
by pairing standardized domain journeys with framework-specific default routes and selectors.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


@dataclass(frozen=True)
class PlaybookStep:
    step_id: str
    title: str
    kind: str  # ui | api | webhook
    route_key: str
    assertions: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class QaPlaybook:
    playbook_id: str
    title: str
    domain: str
    steps: List[PlaybookStep]


FRAMEWORK_ROUTES: Dict[str, Dict[str, str]] = {
    "magento2": {
        "search": "/catalogsearch/result/?q=shirt",
        "pdp": "/catalog/product/view",
        "cart": "/checkout/cart/",
        "checkout": "/checkout/",
        "order_confirm": "/checkout/onepage/success/",
        "catalog_api": "/rest/V1/products",
        "inventory_api": "/rest/V1/inventory/source-items",
        "refund_api": "/rest/V1/creditmemo",
        "graphql": "/graphql",
    },
    "shopify": {
        "search": "/search?q=shirt",
        "pdp": "/products/sample",
        "cart": "/cart",
        "checkout": "/checkout",
        "order_confirm": "/thank_you",
        "catalog_api": "/admin/api/2025-01/products.json",
        "inventory_api": "/admin/api/2025-01/inventory_levels.json",
        "refund_api": "/admin/api/2025-01/orders/1/refunds.json",
        "graphql": "/api/2025-01/graphql.json",
    },
    "shopware6": {
        "search": "/search?search=shirt",
        "pdp": "/detail/sample",
        "cart": "/checkout/cart",
        "checkout": "/checkout/confirm",
        "order_confirm": "/checkout/finish",
        "catalog_api": "/store-api/product",
        "inventory_api": "/api/product",
        "refund_api": "/api/_action/order-transaction/refund",
        "graphql": "/store-api/context",
    },
    "wordpress": {
        "search": "/?s=shirt&post_type=product",
        "pdp": "/product/sample/",
        "cart": "/cart/",
        "checkout": "/checkout/",
        "order_confirm": "/checkout/order-received/",
        "catalog_api": "/wp-json/wc/v3/products",
        "inventory_api": "/wp-json/wc/v3/products/batch",
        "refund_api": "/wp-json/wc/v3/orders/1/refunds",
        "graphql": "/graphql",
    },
    "default": {
        "search": "/search?q=sample",
        "pdp": "/products/1",
        "cart": "/cart",
        "checkout": "/checkout",
        "order_confirm": "/orders/confirmation",
        "catalog_api": "/api/products",
        "inventory_api": "/api/inventory",
        "refund_api": "/api/refunds",
        "graphql": "/graphql",
    },
}


PLAYBOOKS: Dict[str, QaPlaybook] = {
    "storefront_e2e": QaPlaybook(
        playbook_id="storefront_e2e",
        title="Storefront E2E Checkout Journey",
        domain="storefront",
        steps=[
            PlaybookStep("SF-01", "Product Search", "ui", "search", ["HTTP < 400", "No uncaught console errors", "Search results rendered"]),
            PlaybookStep("SF-02", "PDP Variants & Price", "ui", "pdp", ["HTTP < 400", "Product title & price visible"]),
            PlaybookStep("SF-03", "Add to Cart & Cart Totals", "ui", "cart", ["HTTP < 400", "Cart container present"]),
            PlaybookStep("SF-04", "Coupon / Tax & Checkout Entry", "ui", "checkout", ["HTTP < 400", "No 5xx network responses"]),
            PlaybookStep("SF-05", "Order Confirmation Route Guard", "ui", "order_confirm", ["HTTP < 500", "No unhandled JS exceptions"]),
        ],
    ),
    "admin_api": QaPlaybook(
        playbook_id="admin_api",
        title="Admin, Inventory, Refund & API Schema Pack",
        domain="api",
        steps=[
            PlaybookStep("API-01", "Catalog API Read", "api", "catalog_api", ["HTTP < 500", "Valid JSON response"]),
            PlaybookStep("API-02", "Inventory Endpoint Check", "api", "inventory_api", ["HTTP < 500"]),
            PlaybookStep("API-03", "Refund / RMA Endpoint Guard", "api", "refund_api", ["HTTP < 500"]),
            PlaybookStep("API-04", "GraphQL / Context Health", "api", "graphql", ["HTTP < 500"]),
        ],
    ),
}


def list_playbooks() -> List[str]:
    return sorted(PLAYBOOKS)


def get_playbook(playbook_id: str) -> QaPlaybook:
    if playbook_id not in PLAYBOOKS:
        raise KeyError(f"Unknown playbook '{playbook_id}'. Available: {', '.join(list_playbooks())}")
    return PLAYBOOKS[playbook_id]


def routes_for_framework(framework: Optional[str]) -> Dict[str, str]:
    key = (framework or "default").lower().strip()
    return dict(FRAMEWORK_ROUTES.get(key, FRAMEWORK_ROUTES["default"]))


def render_playbook_playwright_spec(
    playbook_id: str,
    framework: Optional[str] = None,
    *,
    req_tag: str = "",
) -> str:
    """Render an executable Playwright spec with console, 4xx/5xx network, DOM, and screenshot capture on failure."""
    pb = get_playbook(playbook_id)
    routes = routes_for_framework(framework)
    tag = f" [{req_tag}]" if req_tag else ""
    lines = [
        f"// QAAgenticAI Playbook: {pb.title} ({framework or 'default'}){tag}",
        "import fs from 'fs';",
        "import path from 'path';",
        "import { test, expect } from '@playwright/test';",
        "",
        "const BASE_URL = process.env.QA_BASE_URL || 'http://localhost:3000';",
        "const ARTIFACTS_DIR = process.env.QA_ARTIFACTS_DIR || '';",
        "",
        "function writeArtifact(name: string, payload: string) {",
        "  if (!ARTIFACTS_DIR) return;",
        "  fs.mkdirSync(ARTIFACTS_DIR, { recursive: true });",
        "  fs.writeFileSync(path.join(ARTIFACTS_DIR, name), payload, 'utf-8');",
        "}",
        "",
    ]
    for step in pb.steps:
        route = routes.get(step.route_key, "/")
        if step.kind == "api":
            lines += [
                f"test('{step.step_id}: {step.title}{tag}', async ({{ request }}) => {{",
                f"  const resp = await request.get(BASE_URL + '{route}');",
                "  if (resp.status() >= 400) {",
                f"    writeArtifact('network_errors.json', JSON.stringify([{{ url: '{route}', status: resp.status(), step: '{step.step_id}' }}], null, 2));",
                "  }",
                "  expect(resp.status()).toBeLessThan(500);",
                "});",
                "",
            ]
        else:
            lines += [
                f"test('{step.step_id}: {step.title}{tag}', async ({{ page }}) => {{",
                "  const consoleErrors: string[] = [];",
                "  const networkErrors: Array<{ url: string; status: number }> = [];",
                "  page.on('console', (msg) => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });",
                "  page.on('response', (res) => { if (res.status() >= 400) networkErrors.push({ url: res.url(), status: res.status() }); });",
                f"  const resp = await page.goto(BASE_URL + '{route}', {{ waitUntil: 'domcontentloaded' }});",
                "  try {",
                "    expect(resp?.status() ?? 200).toBeLessThan(500);",
                "    expect(networkErrors.filter((e) => e.status >= 500)).toEqual([]);",
                "  } catch (err) {",
                "    writeArtifact('console_logs.json', JSON.stringify(consoleErrors, null, 2));",
                "    writeArtifact('network_errors.json', JSON.stringify(networkErrors, null, 2));",
                "    writeArtifact('dom_snapshot.html', await page.content());",
                "    if (ARTIFACTS_DIR) await page.screenshot({ path: path.join(ARTIFACTS_DIR, 'failure.png'), fullPage: true });",
                "    throw err;",
                "  }",
                "});",
                "",
            ]
    return "\n".join(lines)


def write_playbook_spec(output_dir: Path, playbook_id: str, framework: Optional[str] = None, req_tag: str = "") -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    spec_path = output_dir / f"playbook_{playbook_id}.spec.ts"
    spec_path.write_text(render_playbook_playwright_spec(playbook_id, framework, req_tag=req_tag), encoding="utf-8")
    return spec_path


# ======================================================================
# Phase 5D: E-Commerce Checkout Decision Matrix (pairwise) and the standard 7-step checkout E2E gate
# ======================================================================
# Pure data plus a small deterministic pairwise generator (no external tool). `src/qa_gen/checkout_impact.py` selects
# the scenarios a change can affect from this matrix; `src/execution/playwright_runner.py` executes the gate steps.
from itertools import combinations, product
from typing import Any, Callable, Iterable, Sequence, Tuple

CHECKOUT_DIMENSIONS: Dict[str, List[str]] = {
    "customer": ["guest", "logged_in"],
    "product": ["simple", "configurable"],
    "discount": ["none", "coupon_percent", "coupon_100pct"],
    "shipping": ["free", "flat_rate"],
    "payment": ["cod", "stripe_card", "upi"],
    "cart_state": ["fresh", "saved_out_of_stock"],
}

# a saved cart only exists for a logged-in customer
CHECKOUT_CONSTRAINTS: List[Callable[[Dict[str, str]], bool]] = [
    lambda r: not (r.get("cart_state") == "saved_out_of_stock" and r.get("customer") == "guest"),
]

# rows that must always be in the matrix: the zero-gateway order (100% discount, free shipping, card selected) and the
# out-of-stock saved cart of a returning customer paying cash on delivery
CHECKOUT_FORCED_ROWS: List[Dict[str, str]] = [
    {"customer": "guest", "product": "simple", "discount": "coupon_100pct", "shipping": "free", "payment": "stripe_card", "cart_state": "fresh"},
    {"customer": "logged_in", "product": "configurable", "discount": "none", "shipping": "flat_rate", "payment": "cod", "cart_state": "saved_out_of_stock"},
]


def _row_ok(row: Dict[str, str], constraints: Sequence[Callable[[Dict[str, str]], bool]]) -> bool:
    return all(c(row) for c in constraints)


def pairwise_combinations(
    dimensions: Dict[str, List[str]],
    *,
    forced: Sequence[Dict[str, str]] = (),
    constraints: Sequence[Callable[[Dict[str, str]], bool]] = (),
) -> List[Dict[str, str]]:
    """Deterministic greedy all-pairs generator: every valid pair of values of two different dimensions appears in at
    least one row. `forced` rows come first; `constraints` receive partial rows and must return True when not violated.
    The result is stable for the same input (no randomness), so generated scenario ids stay the same between runs."""
    names = list(dimensions)
    valid_pairs = {
        ((a, va), (b, vb))
        for a, b in combinations(names, 2)
        for va in dimensions[a]
        for vb in dimensions[b]
        if _row_ok({a: va, b: vb}, constraints)
    }
    rows: List[Dict[str, str]] = []
    covered: set = set()

    def pairs_of(row: Dict[str, str]) -> set:
        items = [(n, row[n]) for n in names if n in row]
        return {(x, y) for x, y in combinations(items, 2)} & valid_pairs

    for f in forced:
        if set(f) == set(names) and _row_ok(f, constraints):
            rows.append(dict(f))
            covered |= pairs_of(f)
    while covered != valid_pairs:
        pending = sorted(valid_pairs - covered)
        (a, va), (b, vb) = pending[0]
        row: Dict[str, str] = {a: va, b: vb}
        for n in names:
            if n in row:
                continue
            best_val, best_gain = None, -1
            for v in dimensions[n]:
                trial = {**row, n: v}
                if not _row_ok(trial, constraints):
                    continue
                gain = len(pairs_of(trial) - covered)
                if gain > best_gain:
                    best_val, best_gain = v, gain
            row[n] = best_val if best_val is not None else dimensions[n][0]
        covered |= pairs_of(row)
        rows.append({n: row[n] for n in names})
    return rows


def checkout_expected_outcome(row: Dict[str, str]) -> str:
    """The behaviour the oracle and the gate expect for a matrix row (plain text, for the test plan and the report)."""
    if row.get("cart_state") == "saved_out_of_stock":
        return "the out-of-stock line is flagged and cannot be ordered; totals never include it; no order is created for it"
    if row.get("discount") == "coupon_100pct":
        return "grand total equals shipping + tax only (0.00 when shipping is free): the payment gateway must not be called and the order must still be placed"
    if row.get("payment") == "cod":
        return "order is placed without a gateway call and stays Pending until fulfilment"
    return "order is placed, the gateway call succeeds and the order leaves Pending Payment"


def _risk_tags(row: Dict[str, str]) -> List[str]:
    tags: List[str] = []
    if row.get("discount") == "coupon_100pct":
        tags.append("zero_gateway")
    if row.get("cart_state") == "saved_out_of_stock":
        tags.append("oos_saved_cart")
    if row.get("customer") == "guest":
        tags.append("guest_checkout")
    if row.get("product") == "configurable":
        tags.append("configurable_variant")
    if row.get("payment") in {"stripe_card", "upi"}:
        tags.append("async_webhook")
    if row.get("discount") != "none":
        tags.append("promo_math")
    if row.get("shipping") == "flat_rate":
        tags.append("shipping_math")
    return tags


def checkout_pairwise_matrix() -> List[Dict[str, Any]]:
    """The E-Commerce Checkout Decision Matrix: pairwise scenarios `CHK-P01...` over `CHECKOUT_DIMENSIONS`."""
    rows = pairwise_combinations(CHECKOUT_DIMENSIONS, forced=CHECKOUT_FORCED_ROWS, constraints=CHECKOUT_CONSTRAINTS)
    return [{"scenario_id": f"CHK-P{i:02d}", **r, "risk_tags": _risk_tags(r), "expected": checkout_expected_outcome(r)} for i, r in enumerate(rows, 1)]


def checkout_full_matrix_size() -> int:
    """How many rows an exhaustive (full Cartesian) matrix would need, for the 'pairwise vs full' report line."""
    return sum(1 for combo in product(*CHECKOUT_DIMENSIONS.values()) if _row_ok(dict(zip(CHECKOUT_DIMENSIONS, combo)), CHECKOUT_CONSTRAINTS))


# Which parts of the code touch which checkout surface. `path` patterns match a changed file path, `keywords` match the
# path or a diff. `dimensions` are the matrix dimensions a change there can break; `gate_steps` the E2E steps to run.
CHECKOUT_SURFACES: Dict[str, Dict[str, Any]] = {
    "shipping": {"path": r"(shipping|carrier|delivery|freight|rate[_-]?table|tablerate|flatrate|pincode|zone)",
                 "keywords": ["shippinginformationmanagement", "shipping_method", "shippingmethod", "estimate-shipping", "carriers/", "shipping_rate"],
                 "dimensions": ["shipping"], "gate_steps": ["CG-03", "CG-05"]},
    "payment": {"path": r"(payment|gateway|stripe|razorpay|paypal|braintree|(?<![a-z])upi(?![a-z])|wallet|webhook|(?<![a-z])cod(?![a-z])|cashondelivery|paymentintent)",
                "keywords": ["payment_intent", "paymentintent", "payment_method", "paymentmethod", "order.paid", "capture", "authorize"],
                "dimensions": ["payment"], "gate_steps": ["CG-05", "CG-06", "CG-07"]},
    "discount": {"path": r"(coupon|promo|discount|voucher|salesrule|cartrule|catalogrule|giftcard|offer)",
                 "keywords": ["coupon", "salesrule", "applycoupon", "discount_amount", "promo_code", "cart_rule"],
                 "dimensions": ["discount"], "gate_steps": ["CG-03", "CG-02"]},
    "tax": {"path": r"(/tax|tax[_-]|(?<![a-z])vat(?![a-z])|(?<![a-z])gst(?![a-z])|taxrate|taxclass)",
            "keywords": ["tax_amount", "taxcalculation", "tax_class", "gst", "vat"],
            "dimensions": ["shipping", "discount"], "gate_steps": ["CG-03"]},
    "cart": {"path": r"(/cart|cart[_-]|quote|basket|minicart|mini-cart|addtocart|add-to-cart|checkout/sidebar)",
             "keywords": ["addtocart", "quote_item", "cart_item", "minicart", "checkout/cart", "grand_total", "subtotal"],
             "dimensions": ["product", "cart_state", "discount"], "gate_steps": ["CG-02", "CG-03", "CG-07"]},
    "auth": {"path": r"(customer|login|signin|sign-in|account|guest|session|address)",
             "keywords": ["customer_session", "isloggedin", "guest_email", "saved_address", "addressmanagement"],
             "dimensions": ["customer", "cart_state"], "gate_steps": ["CG-04"]},
    "inventory": {"path": r"(inventory|stock|(?<![a-z])msi(?![a-z])|salable|reservation|sku[_-]?availability)",
                  "keywords": ["stock_item", "salable_qty", "is_in_stock", "reservation", "out_of_stock"],
                  "dimensions": ["cart_state", "product"], "gate_steps": ["CG-01", "CG-07"]},
    "catalog": {"path": r"(catalog|product|variant|configurable|swatch|(?<![a-z])pdp(?![a-z])|category|search)",
                "keywords": ["configurable", "swatch", "super_attribute", "product_view", "variant"],
                "dimensions": ["product"], "gate_steps": ["CG-01", "CG-02"]},
    "order": {"path": r"(order|checkout|place[_-]?order|onepage|success|thank[_-]?you|confirm)",
              "keywords": ["placeorder", "place_order", "order_increment", "checkout/onepage", "order_success"],
              "dimensions": ["payment", "customer"], "gate_steps": ["CG-06", "CG-07"]},
}


@dataclass(frozen=True)
class CheckoutGateStep:
    step_id: str
    title: str
    actions: List[Dict[str, Any]]
    assertions: List[str]
    route_key: str = "checkout"
    surfaces: List[str] = field(default_factory=list)


# The standard 7-step checkout E2E deployment gate (Phase 5D). Pure data: `playwright_runner.run_checkout_gate`
# interprets `actions` with a driver (real browser or HTTP) and evaluates `assertions`; `math_oracle:*` assertions use the
# deterministic price-integrity oracle (zero LLM).
CHECKOUT_GATE_STEPS: List[CheckoutGateStep] = [
    CheckoutGateStep("CG-01", "Product discovery and variant selection", [
        {"do": "search", "query": "shirt"}, {"do": "open_pdp"}, {"do": "select_variant"}, {"do": "check_stock"},
    ], ["http_ok", "product_visible", "in_stock", "no_console_errors"], "pdp", ["catalog", "inventory"]),
    CheckoutGateStep("CG-02", "Cart mutations and math check", [
        {"do": "add_to_cart", "qty": 1}, {"do": "set_qty", "qty": 3}, {"do": "set_qty", "qty": 2}, {"do": "read_minicart"}, {"do": "read_cart"},
    ], ["math_oracle:cart", "minicart_matches_cart", "line_total_is_price_times_qty"], "cart", ["cart"]),
    CheckoutGateStep("CG-03", "Promo code and tax calculation", [
        {"do": "apply_coupon", "code": "VALID10", "expect": "accepted"}, {"do": "apply_coupon", "code": "NOPE", "expect": "rejected"},
        {"do": "apply_coupon", "code": "EXPIRED", "expect": "rejected"}, {"do": "set_address", "pincode": "110001"},
        {"do": "set_address", "pincode": "560001"}, {"do": "read_totals"},
    ], ["valid_coupon_discount_matches_rule", "invalid_coupon_rejected", "math_oracle:totals", "tax_recalculated_on_address_change",
        "shipping_recalculated_on_address_change"], "checkout", ["discount", "tax", "shipping"]),
    CheckoutGateStep("CG-04", "Customer auth state", [
        {"do": "guest_email", "email": "guest@example.test"}, {"do": "login", "email": "qa.customer@example.test"}, {"do": "check_saved_addresses"},
    ], ["guest_can_continue", "saved_addresses_loaded"], "checkout", ["auth"]),
    CheckoutGateStep("CG-05", "Shipping and payment method switching", [
        {"do": "select_shipping", "method": "standard"}, {"do": "read_totals"}, {"do": "select_shipping", "method": "express"}, {"do": "read_totals"},
        {"do": "select_payment", "method": "card"}, {"do": "select_payment", "method": "cod"}, {"do": "select_payment", "method": "upi"},
    ], ["grand_total_updates_on_shipping_switch", "math_oracle:totals", "payment_method_selectable"], "checkout", ["shipping", "payment"]),
    CheckoutGateStep("CG-06", "Order placement and network verification", [
        {"do": "select_shipping", "method": "scenario"}, {"do": "select_payment", "method": "scenario"},
        {"do": "place_order", "double_click": True}, {"do": "verify_webhook", "event": "payment_intent.succeeded"},
    ], ["exactly_one_order_created", "double_click_prevented", "payment_api_200", "zero_total_not_charged", "success_page_has_order_id", "webhook_leaves_pending_payment"],
        "order_confirm", ["order", "payment"]),
    CheckoutGateStep("CG-07", "Post-order state and inventory check", [
        {"do": "open_my_orders"}, {"do": "read_order_status"}, {"do": "read_stock"},
    ], ["order_status_processing_or_pending", "order_total_equals_checkout_total", "stock_decremented_by_ordered_qty"], "order_confirm", ["order", "inventory"]),
]

# Scenario rows with `cart_state == "saved_out_of_stock"` run this step instead of the normal flow: the fixture seeds stock 0,
# and the out-of-stock line must be refused at the cart and can never become an order.
CHECKOUT_OOS_STEP = CheckoutGateStep("CG-OOS", "Out-of-stock saved cart cannot be ordered", [
    {"do": "search", "query": "shirt"}, {"do": "open_pdp"}, {"do": "select_variant"}, {"do": "check_stock"},
    {"do": "add_to_cart", "qty": 1}, {"do": "place_order", "double_click": False},
], ["oos_line_blocked", "no_order_for_out_of_stock_item"], "cart", ["cart", "inventory"])

PLAYBOOKS["checkout_e2e_gate"] = QaPlaybook(
    playbook_id="checkout_e2e_gate",
    title="Standard 7-Step Checkout E2E Deployment Gate",
    domain="checkout",
    steps=[PlaybookStep(s.step_id, s.title, "ui", s.route_key, list(s.assertions)) for s in CHECKOUT_GATE_STEPS],
)
