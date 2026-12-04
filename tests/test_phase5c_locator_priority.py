from __future__ import annotations

"""Locator priority in extracted selectors and generated Playwright code (problem 6): role/label -> test id -> name -> CSS, no CSS classes, no fixed waits."""

import re

import pytest

from src.ingestion.ui_selector_extractor import _locators, collect_labels, element_text, normalise_template, parse_attrs
from src.qa_gen.test_generator import render_playwright


def loc(tag: str, html: str, **kw):
    attrs, spreads = parse_attrs(html)
    return _locators(tag, attrs, spreads, **kw)


def test_role_with_accessible_name_beats_test_id_and_name_and_id():
    r = loc("input", 'type="email" name="email" id="e1" data-testid="t-email" aria-label="Email address"')
    kinds = [o["kind"] for o in r["options"]]
    assert kinds[:2] == ["role", "label"] and kinds.index("testid") < kinds.index("name") < kinds.index("id")
    assert r["best_playwright"] == "page.getByRole('textbox', { name: 'Email address' })"
    assert r["best_kind"] == "role"


def test_label_for_text_becomes_the_accessible_name():
    text = '<label for="qty">Quantity *</label><input type="number" id="qty" name="qty">'
    labels = collect_labels(text)
    assert labels == {"qty": "Quantity"}
    r = loc("input", 'type="number" id="qty" name="qty"', label=labels["qty"])
    assert r["best_playwright"] == "page.getByRole('spinbutton', { name: 'Quantity' })"


def test_password_has_no_aria_role_so_getbylabel_is_used():
    r = loc("input", 'type="password" id="pw" name="password"', label="Password")
    assert r["best_playwright"] == "page.getByLabel('Password')"


def test_button_text_gives_role_button_and_nested_markup_falls_back_to_test_id():
    assert loc("button", 'type="submit"', text="Subscribe")["best_playwright"] == "page.getByRole('button', { name: 'Subscribe' })"
    html = '<button type="submit" data-testid="go"><span>Go</span></button>'
    assert element_text(html, html.index(">") + 1, "button") is None  # nested markup: the name is not static
    assert loc("button", 'type="submit" data-testid="go"')["best_playwright"] == "page.getByTestId('go')"


def test_without_user_facing_names_test_id_then_name_then_css_id():
    assert loc("input", 'name="q" id="x" data-testid="t"')["best_playwright"] == "page.getByTestId('t')"
    assert loc("input", 'name="q" id="x"')["best_playwright"] == "page.locator('input[name=\"q\"]')"
    only_id = loc("div", 'id="x"')
    assert only_id["best_playwright"] == "page.locator('#x')" and only_id["best_kind"] == "id"


def test_placeholder_comes_after_test_id_and_before_name():
    r = loc("input", 'type="text" name="q" placeholder="Search"')
    kinds = [o["kind"] for o in r["options"]]
    assert kinds == ["placeholder", "name"]


def test_css_classes_are_never_a_locator_and_dynamic_names_are_ignored():
    r = loc("input", 'class="form-control input-lg" type="text"')
    assert "options" not in r and "best_playwright" not in r
    dyn = loc("input", 'type="text" aria-label="{{dyn}}"')
    assert "options" not in dyn
    for r in (loc("input", 'class="a" name="n" aria-label="L"'), loc("button", 'class="btn"', text="Pay")):
        assert not any("class" in (o.get("css") or "") or "class" in o["playwright"] for o in r["options"])


def test_apostrophes_in_names_are_escaped():
    r = loc("input", 'type="text" aria-label="Customer\'s name"')
    assert r["best_playwright"] == r"page.getByRole('textbox', { name: 'Customer\'s name' })"


def test_explicit_role_without_a_name_is_last_resort():
    r = loc("div", 'role="dialog" id="modal"')
    assert [o["kind"] for o in r["options"]] == ["id", "role-only"]


def test_template_normalisation_keeps_static_label_text():
    text = normalise_template('<label for="e"><?= $block->escapeHtml(__("Email")) ?></label><label for="n">Name</label>', ".phtml")
    assert collect_labels(text) == {"n": "Name"}  # the computed label is skipped, never guessed


FORM = {"name": "subscribe", "path": "t/form.phtml", "line": 3, "module": "Acme_Catalog", "action": "acme/sub", "method": "POST", "submit": "page.getByRole('button', { name: 'Subscribe' })",
        "submit_css": None, "form_locator": None,
        "fields": [{"name": "email", "type": "email", "required": True, "constraints": {"maxlength": 64}, "locator": '[aria-label="Email"]',
                    "playwright": "page.getByRole('textbox', { name: 'Email' })", "line": 4}]}
REQ = {"req_uid": "REQ-1", "source_id": "s", "pdf_page_start": 1, "title": "Subscribe", "statement": "The user shall subscribe with an email."}


def test_generated_spec_uses_the_preferred_locator_and_has_no_fixed_wait():
    spec = render_playwright(REQ, [], [], [FORM])
    assert "page.getByRole('textbox', { name: 'Email' }).fill(" in spec and "page.getByRole('button', { name: 'Subscribe' }).click()" in spec
    assert not re.search(r"waitForTimeout|wait_for_timeout|setTimeout|time\.sleep", spec)


def test_a_fixed_wait_in_generated_code_is_refused():
    bad = {**FORM, "submit": "page.locator('#x').click(); await page.waitForTimeout(3000); await page.locator('#y')"}
    with pytest.raises(ValueError, match="waitForTimeout"):
        render_playwright(REQ, [], [], [bad])
