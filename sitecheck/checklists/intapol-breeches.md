Intapol product page checklist for "Police Motorcycle Breeches Year Round 5 Way Stretch"
(live: https://www.intapol.com/police-motorcycle-breeches-year-round-5-way-stretch.html; the same path on staging).

The expected values below were recorded from the live site on 2026-11-24. Any difference from them is a finding:
say what you saw and what was expected.

Scope rules for every section:
- Desktop only, at the fixed viewport, in a single Chromium browser, as a guest user.
- Selecting options, choosing striping, changing quantity, and adding to the cart and removing from it are allowed. Do not check out, place orders, log in, create accounts, subscribe to the newsletter, request a quote, or submit any other form.
- If the task says not to do something, don't, even if this checklist lists it.
- If you cannot find an element or feature after 3 tries, mark it "missing" and move on instead of searching again.
- Only mark an item tested if you saw it in a screenshot or snapshot, or actually used it.
- At the end of a section, empty the cart if you added anything.
- Missing-option validation on this page is the browser's native validation, whose message bubble does not show in snapshots or screenshots. Check it with browser_evaluate, e.g. `() => [...document.querySelectorAll('#product_addtocart_form :invalid')].map(e => e.name + ': ' + e.validationMessage)`.
- In performance data, transferSize 0 means a cached or cross-origin resource, not a failed request; use browser_network_requests for status codes.
- Severity: critical = blocks buying or breaks the page; high = a feature customers use is broken; medium = visible defect or wrong content; low = cosmetic or minor accessibility issue.

Known issues on the live site (report as "known issue", not as a new finding, unless they got worse):
- Console error: TypeError "Cannot set properties of null (setting 'textContent')".
- No Product JSON-LD structured data.
- The main product image and the striping option images have empty alt text.
- Typos in striping labels: "1.25 inch Gold Brad", "1.25 inch Pennsaukn Stripe", "1.5 inch ROYAL w/Silver Relfect."; typo "Washing Instrucions" in the description.
- The description says striping comes "in 50 different color options", but the picker lists 56 options.

# 1. Page Basics and Product Information

- Page loads without HTTP 4xx/5xx errors. Page title: "Police Motorcycle Breeches, 5 way stretch | Intapol".
- Red banner at the top: "Please note that orders for in-stock items have processing time up to 2 - 3 business days before shipment."
- Breadcrumb: Home / Motorcycle Uniforms / Police Motorcycle Breeches / Police Motorcycle Breeches Year Round 5 Way Stretch. "Motorcycle Uniforms" links to /motorcycle-uniforms.html and "Police Motorcycle Breeches" to /motorcycle-uniforms/police-motorcycle-breeches.html; click each and come back.
- H1: "Police Motorcycle Breeches Year Round 5 Way Stretch".
- Short description: "12 oz. fabric, Our most popular breeches worn by motor & mounted officers nationwide. Breathable poly/cotton/lycra with DuPont Teflon water repellent & stain resistant. No returns or exchanges for motorcycle pants with added striping."
- SKU: 106BR.
- Price: "As low as: $139.99".
- Quantity field defaults to 1; Add to Cart, Add to Wish List and Add to Compare buttons are visible.
- Take screenshots of the whole page: no broken images, overlapping or clipped elements, or layout gaps.
- Console errors (browser_console_messages) and failed requests (browser_network_requests): only the known TypeError is expected.

# 2. Image Gallery

- Main image shows the navy breeches (106br_1.jpg), sharp and not stretched.
- 4 thumbnails, each labelled "View larger image"; clicking each one switches the main image (106br-2, 106br-3, 106br-1, 106br_1).
- Gallery previous/next chevrons step through the 4 images.
- "Click to view image in fullscreen" opens the fullscreen view; it can move between images and closes with its close button and with Escape.

# 3. Color and Size Options

- "Choose Color" has exactly one value: Dark Navy.
- "Choose Size" has exactly 24 values, waist 28 to 50 in steps of 2, each in length 27 and 29: 28 x 27, 28 x 29, 30 x 27, 30 x 29, ... 50 x 27, 50 x 29. Check the full list with a snapshot or browser_evaluate.
- Every color and size combination costs $139.99, so the price staying at "As low as: $139.99" after choosing options is correct. Record whether "As low as:" changes to a plain price once a size is chosen.
- Click Add to Cart with no color or size: nothing is added, and both selects report "Please select an item in the list." (check with browser_evaluate as described in the rules).
- Choose a color only, then click Add to Cart: only the size is reported missing.
- Reset a select back to "Choose an Option..." and confirm the page behaves correctly.

# 4. Pant Striping Add-on

- "Add On Products" shows an unchecked "Add Pant Striping" checkbox.
- Checking it reveals "Choose Your Striping" with a "Select" button; unchecking hides it again.
- "Select" opens a list of 56 striping options, labelled "<width> <name> <code> +$<price>", e.g. "1/2 inch Gold Braid PR6GL +$16.00". Expected prices: 37 options at +$16.00, 15 at +$20.00, 2 at +$25.00 (1.5 inch NYPD Reflect. Braid PR9NYPD, 1.5 inch New Orleans Reflect. Braid PR9GLSR), 2 at +$30.00 (1.5 inch Black w/Silver Reflect. PR9BKSR, 1.5 inch ROYAL w/Silver Relfect. PR9RBSR). Count them with browser_evaluate or a snapshot.
- Each option has a stripe image that loads; take a screenshot of the open list.
- Choosing an option closes the list and shows the choice on the Select button (e.g. "1.0 inch Heather Grey Cloth FA5HG").
- On the live site the displayed price stays $139.99 after choosing striping; record what this site shows.
- With color and size chosen and "Add Pant Striping" checked but no striping chosen, click Add to Cart and record what happens (validation message, or what gets added).
- Unchecking "Add Pant Striping" after choosing an option clears it, and Add to Cart then adds only the breeches.

# 5. Add to Cart and Cart

- Choose Dark Navy, 32 x 29, quantity 1, no striping; Add to Cart shows a success message, the mini-cart count becomes 1 and the subtotal is $139.99.
- Open the cart page: product name, SKU 106BR, color Dark Navy, size 32 x 29, quantity 1 and price $139.99 are correct.
- Add again with striping "1.0 inch Heather Grey Cloth FA5HG +$20.00": the cart shows the breeches and the striping (as an option or a separate item) and the striping costs $20.00; record how it appears and check the subtotal adds up.
- Quantity field: try 0, -1, letters and 10000 and record what happens; quantity 2 doubles the line total.
- Double-clicking Add to Cart doesn't add duplicates.
- Remove everything; the cart shows its empty state and the header button reads "Cart is empty".

# 6. Description

- Only one tab, "Description", selected by default.
- Its heading reads "Description Police Motorcycle Breeches Year Round 5 Way Stretch".
- Content includes: 67% polyester/30% cotton/3% lycra fabric; 2 front pockets, 2 rear pockets with flaps + 2 rear billy pockets; heavy duty YKK zipper; belt loops for a 1.75" inner belt; adjustable velcro ankle closure; double seat and double knee; striping in braid, cloth and reflective, 1/2", 1" and 1.5" widths; waist sizes 28 through 50 in Regular and Long lengths; Regular 27" suggested under 6' and Long 29" for 6' and above; washing instructions; "Note: Motor Breeches with added striping are not eligible for return or exchange."
- Text is formatted in paragraphs with no broken HTML or placeholder text.

# 7. Wishlist and Compare (guest)

- Add to Wish List as a guest: record what happens (login redirect, message, or nothing). Do not log in.
- Add to Compare: confirm the product is added (message and/or the header Compare link), open the compare page, check the product appears, then remove it.

# 8. Accessibility and Technical Checks

- Color and size selects have the labels "Choose Color" and "Choose Size"; the striping checkbox and Select button have accessible names.
- Choose color, size and striping, and reach Add to Cart, using only the keyboard; focus is visible on each control (take screenshots).
- Images: list images with empty alt text using browser_evaluate and compare with the known issues.
- Structured data: `() => [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.textContent.slice(0, 500))`; none is known on live.
- Measure load time with `performance.getEntriesByType('navigation')` and slow resources with `performance.getEntriesByType('resource')`; report the numbers and anything over 1 second.
- No mixed-content warnings, 404/500 responses, or failed image, JS or CSS requests apart from the known issues.
