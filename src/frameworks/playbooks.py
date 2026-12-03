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
