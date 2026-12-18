Kinsey's product details page checklist (desktop, guest user), for any product on the site.

Rules for every section:
- Desktop only, at the fixed viewport, in a single Chromium browser, as a guest user. Accept the cookie banner first.
- Do not log in, register, add to cart, subscribe, or submit any form. Searching is allowed.
- The product under test: if the run's URL is a product page (its path ends with "/<item number>", e.g. ".../1102701"), test that product. Otherwise, from the top navigation, open a category page and click the first product in its listing. Report the product's URL, name and item number at the start of every section.
- This checklist has no stored expected values. Read each value from the page and check it against the other places the same value appears on the site (H1, tab title, URL, Specification tab, print page, listings). A mismatch is a finding: say what each place shows.
- "→ /path" is where a link must go. It passes when the page it lands on is at that path (case and a trailing slash do not matter). For every failure, report the link's actual href and the URL it landed on.
- Never build a URL from a link's text. Read hrefs from the page and use those.
- An error page is always a failure, even if you reached it yourself: HTTP 4xx/5xx, "Page not found", or a framework error or debug page (a stack trace, "Symfony Exception"). Report its URL.
- Mark an item tested only if you did the check it describes: clicked it, opened it, compared it. If you only saw the element, say "present, not verified" and do not mark it tested.
- When a check compares two lists (fields, products), write both lists in your finding and say whether they match.
- If you cannot find an element after 3 tries, mark it "missing" and move on.

# 1. Page basics and product information

- Page loads without an error page.
- There is exactly one H1, it is the product name, and it is the visible product name on the page (not a hidden copy). The browser tab title is "<product name> | <item number>"; report it if it differs.
- Next to the product name: "Item No", "UPC" and "Case Pack" (if the product has a case pack), each with a non-empty value. The Item No equals the number at the end of the URL.
- A short description is shown, is real text (not placeholder or lorem ipsum, no raw HTML tags or entities like "&amp;"), and is not cut off mid-word unless a "Read full description" button is shown.
- Any product label (e.g. a promotion badge) has loaded, is not broken, and does not cover the product name or image.
- Read with browser_evaluate and report each value: the canonical link equals the page URL; the meta description is not empty; og:title contains the product name; og:image points to the product's main image (or report that it is missing for a product without an image).
- Take screenshots of the whole page from top to bottom: no broken images, overlapping or clipped elements, text outside its container, empty blocks or large unexpected gaps, or horizontal scrolling. Report any gap left by an empty block (e.g. an empty related-products area).
- Console errors (browser_console_messages) and failed requests (browser_network_requests): list every error and every request with status 4xx/5xx.

# 2. Breadcrumb and brand link

- A breadcrumb is shown, starting with "Home". On this store the breadcrumb ends with the product's category (shown as the current item), not with the product name; that is expected, not a finding. Write the full breadcrumb in your report.
- Click each breadcrumb link, check the page, then come back to the product:
  - "Home" → /
  - Every category link opens a working category page whose heading or breadcrumb names that category (not some other page).
- The last category in the breadcrumb lists this product (find it by its Item No, using the listing's pagination if needed); clicking it there opens this same product page. If it is not listed, report it.
- The brand (logo or name near the product) is a link. It opens a working brand page whose heading is the brand name, and that page lists this product. The brand name matches "Brand Name" in the Specification tab.

# 3. Image gallery and zoom

- The gallery shows either a loaded product image or a grey placeholder. A placeholder is a finding: report it as a missing product image (medium severity) with a screenshot.
- With a product image: it is sharp and not stretched, squashed or cut off, and its alt text is the product name. Judge stretching from a screenshot of the gallery. The image uses object-fit "contain", so an image element whose box has a different aspect ratio from the image file is not stretched; report stretching only if the screenshot shows a distorted product.
- Thumbnails, previous/next arrows and dots: if the product has several images, clicking each thumbnail and each arrow changes the main image to the matching image; list the images. If it has one image, there must be no controls that do nothing.
- Hovering over the main image shows a magnified view of the part under the mouse, if the store has a magnifier; moving the mouse away hides it.
- Clicking the main image opens a zoom view (modal or fullscreen) showing the same image larger. Zoom in and out, if buttons are present; move between images if there are several. It closes with its close button and, after reopening, with Escape. The product page is in the same state after closing.
- The preview button on the gallery (eye icon), if present: click it and take a screenshot. Report what opened, from the screenshot (e.g. a preview of the image, or an empty modal), and check it closes again. Do not judge it from hidden template elements in the DOM (e.g. "js-pseudo-modal-template"), which are always hidden.
- With a placeholder: clicking or hovering it does not open an empty zoom view or cause a console error, and it does not push down, overlap or squeeze the product information.
- "Skip image gallery" link: Tab to it from the top of the page and press Enter. Focus moves past the gallery.

# 4. Description and Print Preview

- If a "Read full description" button is visible, click it: the full description is shown and the button changes (e.g. to "Read less"). Click it again and the description collapses. If the button is not visible, the whole description must be readable and not cut off.
- "Print Preview" button: its href is /print/<item number> and it opens in a new tab. Check the new tab, not the product page:
  - It loads without an error page and shows the product name, the same Item No and the same description text as the product page.
  - It has a SPECIFICATIONS list. Compare it with the Specification tab on the product page: list both sets of field names and values, and name every field that is missing from the print page or has a different value.
  - The product image is shown and loaded, if the print page has one.
  - The page is laid out for printing: no site header, menus or cookie banner covering the content.
- Close the print tab and confirm the product page is unchanged.

# 5. Specification tab

- A "Specification" tab is shown. If there are other tabs (e.g. Description, Reviews), click each one: it becomes active and shows its own content, and clicking "Specification" again shows the specifications. List the tabs.
- List every field and its value from the Specification tab. Each is in a readable label/value layout: no labels running into their values, no empty values, no raw HTML or unformatted lists.
- "Item UPC/EAN Number" equals the UPC shown next to the product name, and "Case Pack" (if present) equals the case pack shown there.
- Feature lists (e.g. "BulletFeatures") show each feature on its own line, and their facts (caliber, weight, size, count) do not contradict the product name or the description. Report any contradiction with both texts.
- Report field labels that are raw technical names rather than customer-facing text (e.g. "BulletFeatures", "ProhibitedStates", "Prop65Applies") as low-severity content findings.
- If "Prop65Applies" is "Yes", report whether a Prop 65 warning is shown to the customer anywhere on the page, other than in the Specification fields.

# 6. Guest price and buying

Kinsey's sells to dealers; guests are not expected to see prices or buy.
- As a guest, the page shows no price and no Add to Cart button or quantity field. If either is shown, report it with a screenshot.
- Report whether the page tells a guest how to see prices or order (e.g. a "Log in to see price" message or a dealer link), and where that link goes. Do not log in.
- The "Dealer Resources" and "Quick-Add Cart" links in the top bar and the profile icon → /account/login (open each, then come back).
- No empty price, "$0.00", unexplained "Out of stock", or empty delivery-information box is shown where the buy area would be. Take a screenshot of that area.

# 7. Finding the product

- From the homepage, search for the product's Item No and submit. It must open this product page (same URL) or a results list where this product is first; open it.
- Search for the first three or four words of the product name and submit. This product is in the results; clicking it opens this product page. List the first 5 results.
- Browser back from the product page returns to the search results with the same results shown.
- The browser tab title, H1 and Item No are the same however you reached the page.

# 8. Other products

Check that the product page works the same way for products from different parts of the site.
- From the top navigation, open one category page under each of Archery, Guns & Ammo and Hunting (any category in its dropdown), and click the first product in each listing. That makes three products, none of them the product tested in the other sections.
- For each of the three products, report its URL, name and Item No, and check:
  - The page loads without an error page; one H1 with the product name; Item No equals the number at the end of the URL.
  - The product name and Item No on the listing card match the product page. Take a screenshot of the listing card before clicking it, and say whether the card and the product page each show a real image or a placeholder; a placeholder on both is one missing-image finding, not a mismatch.
  - The breadcrumb ends with the product's category (not the product name; that is expected) and that category link opens a working page.
  - The gallery shows a loaded image or a placeholder. List which products show a placeholder.
  - The Specification tab has fields and values; its UPC matches the one next to the product name.
  - "Print Preview" opens /print/<item number> without an error page.
  - No price or Add to Cart is shown to a guest.
- Report any part of the page that appears on one product but not on the others (e.g. brand link, Case Pack, description, Specification tab).
