"""Opt-in guest checks. Run with MAGENTO_DEMO_LIVE=1 and Playwright plus Chrome installed."""
import os

import pytest

pytestmark = pytest.mark.skipif(os.getenv("MAGENTO_DEMO_LIVE") != "1", reason="live demo opt-in")
ROOT = "https://magento249-agent.demoproject.info"
PRODUCT = "Joust Duffle Bag"
MENU = [
    ("", "What's New", "what-is-new"), ("", "Women", "women"), ("", "Men", "men"),
    ("", "Gear", "gear"), ("", "Training", "training"), ("", "Sale", "sale"),
    ("Women", "Tops", "women/tops-women"), ("Women", "Bottoms", "women/bottoms-women"),
    ("Men", "Tops", "men/tops-men"), ("Men", "Bottoms", "men/bottoms-men"),
    ("Gear", "Bags", "gear/bags"), ("Gear", "Fitness Equipment", "gear/fitness-equipment"),
    ("Gear", "Watches", "gear/watches"), ("Training", "Video Download", "training/training-video"),
]


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome")
        yield chrome
        chrome.close()


@pytest.fixture
def page(browser):
    tab = browser.new_page(viewport={"width": 1440, "height": 900})
    tab.set_default_timeout(15000)
    yield tab
    tab.close()


def visit(page, path):
    response = page.goto(ROOT + path, wait_until="domcontentloaded", timeout=45000)
    assert response.status == 200
    assert page.url == ROOT + path


@pytest.mark.parametrize("parent,label,slug", MENU)
def test_home_menu(page, parent, label, slug):
    visit(page, "/")
    nav = page.locator("nav:visible").first
    if parent:
        nav.get_by_role("link", name=parent, exact=True).hover()
    link = nav.get_by_role("link", name=label, exact=True)
    url = ROOT + "/" + slug + ".html"
    assert link.get_attribute("href") == url
    with page.expect_response(lambda r: r.request.is_navigation_request()) as response:
        link.click()
    assert response.value.status == 200
    assert page.url == url
    assert page.locator("h1").inner_text().strip() == label


def test_bags_listing(page):
    visit(page, "/gear/bags.html")
    card = page.locator("main form").filter(has=page.locator("a.product-item-link", has_text=PRODUCT))
    assert card.count() == 1
    assert "$34.00" in card.inner_text()
    assert card.locator("a.product-item-link").get_attribute("href") == ROOT + "/joust-duffle-bag.html"


def test_product_details(page):
    visit(page, "/gear/bags.html")
    page.locator("main a.product-item-link", has_text=PRODUCT).click()
    assert page.url == ROOT + "/joust-duffle-bag.html"
    assert page.locator("h1").inner_text().strip() == PRODUCT
    details = page.locator("main").inner_text()
    for value in ("24-MB01", "$34.00", "In stock"):
        assert value in details
    assert page.locator("main").get_by_role("button", name="Add to Cart", exact=True).first.is_enabled()


def submit_search(page, query, button=False):
    from urllib.parse import parse_qs, urlsplit

    visit(page, "/")
    field = page.locator("#search")
    from playwright.sync_api import expect

    expect(field).to_be_hidden()
    page.get_by_role("button", name="Toggle search form").click()
    expect(field).to_be_visible()
    expect(field).to_have_accessible_name("Search")
    expect(field).to_have_attribute("placeholder", "Search entire store here...")
    field.fill(query)
    with page.expect_response(lambda r: r.request.is_navigation_request()) as response:
        if button:
            page.locator("#search_mini_form button[type=submit]").click()
        else:
            field.press("Enter")
    assert response.value.status == 200
    url = urlsplit(page.url)
    assert url.path == "/catalogsearch/result/" and parse_qs(url.query)["q"] == [query]
    assert query in page.locator("h1").inner_text()


def test_matching_results(page):
    submit_search(page, PRODUCT)
    result = page.locator("main a.product-item-link", has_text=PRODUCT)
    assert result.count() == 1
    assert result.is_visible()
    assert result.get_attribute("href") == ROOT + "/joust-duffle-bag.html"


def test_no_results(page):
    query = "zzqanonexistent8732"
    submit_search(page, query)
    assert query in page.locator("h1").inner_text()
    assert "Your search returned no results." in page.locator("main").inner_text()
    assert page.locator("main a.product-item-link").count() == 0


@pytest.mark.parametrize("query", [PRODUCT, "zzqanonexistent8732"])
def test_search_button(page, query):
    submit_search(page, query, button=True)
    products = page.locator("main a.product-item-link")
    if query == PRODUCT:
        assert products.filter(has_text=PRODUCT).count() == 1
    else:
        assert products.count() == 0
        assert "Your search returned no results." in page.locator("main").inner_text()


@pytest.mark.parametrize("query", ["", "   ", "ab"])
def test_short_search(page, query):
    visit(page, "/")
    page.locator("#menu-search-icon").click()
    field = page.locator("#search")
    field.fill(query)
    field.press("Enter")
    assert page.url == ROOT + "/"
    assert field.input_value() == query.strip()
    if query.strip() or not query:
        assert "Minimum Search query length is 3" in field.evaluate("el => el.validationMessage")


def test_search_limit(page):
    visit(page, "/")
    page.locator("#menu-search-icon").click()
    field = page.locator("#search")
    assert field.get_attribute("maxlength") == "128"
    for length in (127, 128, 129):
        field.fill("a" * (length - 1))
        field.press("a")
        assert len(field.input_value()) == min(length, 128)


@pytest.mark.parametrize("label,route,heading", [
    ("Sign In", "login", "Customer Login"), ("Create an Account", "create", "Create New Customer Account"),
])
def test_guest_forms(page, label, route, heading):
    visit(page, "/")
    page.locator("#customer-menu").click()
    page.locator("header").get_by_role("link", name=label, exact=True).first.click()
    assert page.url.startswith(ROOT + "/customer/account/" + route + "/")
    assert page.locator("main h1").inner_text().strip() == heading
    form = page.locator("main form:visible")
    form.locator('input[type="email"]').wait_for(state="visible")
    form.locator('input[type="password"]').first.wait_for(state="visible")
    if route == "create":
        form.locator("#firstname").wait_for(state="visible")
        form.locator("#password-confirmation").wait_for(state="visible")


def test_empty_cart(page):
    from playwright.sync_api import expect

    visit(page, "/")
    close = page.get_by_role("button", name="Close minicart", exact=True)
    for button in (close, page.get_by_role("button", name="Continue Shopping", exact=True)):
        page.locator("#menu-cart-icon").click()
        expect(close).to_be_visible()
        expect(page.get_by_text("cart is empty", exact=False).first).to_be_visible()
        button.click()
        expect(close).to_be_hidden()
        assert page.url == ROOT + "/"


def test_newsletter_validity_without_subscription(page):
    visit(page, "/")
    field = page.locator("footer input[type=email]")
    for email, valid in [("", False), ("invalid@", False), ("guest@example.test", True)]:
        field.fill(email)
        assert field.evaluate("el => el.validity.valid") == valid


@pytest.mark.parametrize("width", [390, 768, 1440])
def test_no_horizontal_overflow(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    visit(page, "/")
    page.wait_for_load_state("load")
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def test_homepage_product_links(page):
    visit(page, "/")
    cards = page.locator("main form").filter(has=page.locator("a.product-item-link"))
    assert cards.count() == 16
    for card in cards.all():
        name = card.locator("a.product-item-link")
        assert name.inner_text().strip()
        assert card.locator(".price").first.inner_text().strip()
        path = name.get_attribute("href")
        assert path.startswith(ROOT + "/") and path.endswith(".html")
        assert card.locator("a.product-item-photo").get_attribute("href") == path
