Magento 2 product details page (PDP) end-to-end checklist. Validate both functional behavior and visual correctness.

Scope rules for every section:
- Desktop only, at the fixed viewport, in a single Chromium browser, as a guest user.
- Selecting options, changing quantity, and adding products to the cart and removing them are allowed. Do not check out, place orders, log in, create accounts, submit reviews, questions or quote requests, or submit any other form.
- If the task says not to do something, don't, even if this checklist lists it.
- If you cannot find an element or feature after 3 tries (e.g. no reviews section), mark it "missing" and move on instead of searching again.
- Only mark an item tested if you saw it in a screenshot or snapshot, or actually used it.
- Leave the page in a clean state at the end of a section: empty the cart if you added anything.

Out of scope (report these as not tested, do not attempt them):
- Mobile, tablet and other viewport sizes; responsive layouts; touch controls.
- Browsers other than Chromium.
- Logged-in customer behavior: customer-specific prices, wishlist for logged-in users, reorder.
- Submitting reviews, product questions, quote requests or stock alerts.
- Magento backend checks: catalog configuration, inventory sources, price rules setup.

# 1. Page Rendering and Product Information

- Page loads without HTTP 4xx/5xx errors; correct page title.
- Breadcrumb shows the full category path, each link works, and the last item is the product name.
- Product name, SKU, short description and stock status display correctly.
- Price displays correctly: regular price, special price and original price with discount, and "as low as" or tier prices where applicable.
- No broken images, overlapping or clipped elements, or unexpected whitespace (take screenshots of the whole page).
- No JavaScript errors in the console (browser_console_messages) and no failed requests (browser_network_requests).

# 2. Product Image Gallery

- Main image loads at full quality and is not stretched or distorted.
- Every thumbnail loads; clicking each one changes the main image to the matching image.
- Gallery previous/next arrows work, if present.
- Zoom on hover or click works, if present.
- Fullscreen or lightbox opens, navigates between images, and closes with its close button and with Escape.
- Product videos play, if present.

# 3. Product Options

For configurable, custom and add-on options (e.g. color, size, add-ons):
- Every option dropdown or swatch lists the expected values with readable labels.
- Selecting each value of the first option updates the available values of dependent options correctly.
- Selecting options updates the price, main image, SKU and stock status where the store is set up to do so; record what changes.
- Out-of-stock or unavailable combinations are disabled or clearly marked.
- Swatches show a selected state; tooltips appear on hover, if present.
- Add-on products and custom options (checkboxes, text fields, file uploads) display correctly and update the price when selected, if applicable.
- Clearing or changing a selection resets dependent options correctly.

# 4. Quantity and Add to Cart

- Quantity field accepts valid numbers; check behavior for 0, negative numbers, letters and a very large number.
- Quantity increment/decrement buttons work, if present.
- Clicking Add to Cart without required options shows clear validation messages next to the missing options and adds nothing.
- With valid options, Add to Cart shows a success message, and the mini-cart count, product, chosen options, quantity and subtotal are correct.
- Open the cart page and confirm the product, options, quantity and price, then remove the product and confirm the cart is empty.
- Add to Cart button shows a loading or disabled state while processing and does not add duplicates on double-click.

# 5. Product Content Sections

- Description, more information/specifications, size chart and shipping/returns tabs or sections open and show correct, formatted content.
- Tabs or accordions switch correctly and only one panel is active where expected.
- Reviews section shows the rating summary, review count and reviews; the review count in the product header matches; "write a review" opens the form (do not submit).
- Product questions or Q&A, if present, display correctly (do not submit).
- Downloadable documents or size guide links open, if present.

# 6. Related Products and Cross-Sells

- Related products, upsells ("you may also like") and recently viewed blocks render, if present.
- Each product card shows image, name and price correctly and links to the correct product page.
- Carousel navigation in these blocks works.
- Add to cart from these blocks works, if offered.

# 7. Wishlist, Compare and Sharing (guest)

- Add to wishlist as a guest behaves as configured (e.g. redirects to login or shows a message); do not log in.
- Add to compare adds the product and the compare link/count updates, if enabled; clear the compare list afterwards.
- Social sharing and "email to a friend" links open correctly, if present (do not send).

# 8. Accessibility and Technical Checks

Use browser_evaluate where useful.

- Product images have meaningful alt text; option controls and buttons have accessible names and labels.
- Option dropdowns/swatches, quantity and Add to Cart can be used with the keyboard alone, with visible focus.
- Validation and success messages are announced (role="alert" or aria-live).
- Structured data is present: run `() => [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.textContent.slice(0, 500))` and check the Product name, SKU, price and availability match the page.
- Measure load time with `performance.getEntriesByType('navigation')` and slow resources with `performance.getEntriesByType('resource')`; report the numbers and anything over 1 second.
- No mixed-content warnings, 404/500 responses, or failed image/JS/CSS requests.
