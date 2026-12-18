
Below is a generic Magento 2 Category Page End-to-End Testing Checklist, following the same structure and level of detail as your homepage checklist. It covers functional behavior, visual validation, navigation, filtering, sorting, pagination, product interactions, accessibility, and technical performance.

# Magento 2 Category Page End-to-End Checklist

Validate both functional behavior and visual correctness of the Magento 2 category listing page.

## Scope rules for every section

- Desktop only, at the fixed viewport, in a single Chromium browser, as a guest user.
- Adding products to the cart and removing them is allowed. Do not check out, place orders, log in, create accounts, subscribe to the newsletter, or submit any other form.
- If the task says not to do something, don't, even if this checklist lists it.
- If you cannot find an element or feature after 3 tries (e.g. layered navigation or compare), mark it "missing" and move on instead of searching again.
- Only mark an item tested if you saw it in a screenshot or snapshot, or actually used it.
- Use an existing category URL or navigate to the category through the main navigation.

## Out of scope (report these as not tested, do not attempt them)

- Mobile, tablet and other viewport sizes; responsive layouts; touch controls.
- Browsers other than Chromium.
- Logged-in customer behavior, logout, wishlist for logged-in users.
- Checkout, payment, shipping and order placement.
- Newsletter submission, invalid or duplicate subscription handling.
- Magento backend checks: category configuration, product assignments, catalog rules, indexing, cache configuration, inventory configuration and scheduled updates.
- Database validation and direct backend/API modifications.

# 1. Category Page Rendering and Layout

Page rendering:

- Category page loads without HTTP 4xx/5xx errors.
- Correct category page URL is displayed.
- Correct page title and browser tab title are displayed.
- Category heading matches the selected category.
- Category description, if available, displays correctly.
- Breadcrumb navigation displays the correct hierarchy.
- Header, navigation, main content and footer render correctly.
- Category page sections appear in the expected order.
- No blank sections, duplicated content or unexpected whitespace.
- Page renders correctly after refresh.

Visual validation (scroll the full page and take screenshots):

- Category banner and images load without broken-image placeholders.
- No overlapping elements, clipped content or content outside its container.
- Fonts, colors, spacing and typography are consistent.
- Category heading and description are readable and correctly aligned.
- Product listing grid has consistent spacing and alignment.
- Sidebar and product listing columns are properly positioned.
- No unexpected horizontal scrolling.
- Buttons, links, dropdowns and interactive elements have consistent styling.

Technical validation:

- No JavaScript errors in the console (browser\_console\_messages).
- No failed critical network requests (browser\_network\_requests).
- Loading indicators disappear after content loads.
- No infinite loading or unexpected page reloads.
- Page renders correctly after refreshing.

# 2. Header, Breadcrumbs and Navigation

Logo and navigation:

- Logo is visible, correctly positioned and links to the homepage.
- Main navigation items are visible and correctly styled.
- Hovering over navigation items opens mega menus, if available.
- Clicking the relevant navigation category opens the correct category page.
- Active navigation state reflects the current category.
- Navigation links do not lead to unexpected 404 pages.

Breadcrumbs:

- Breadcrumbs display the correct category hierarchy.
- Each breadcrumb label is correct.
- Clicking the homepage breadcrumb navigates to the homepage.
- Clicking a parent category breadcrumb opens the correct parent category.
- Current category is displayed as the final breadcrumb.
- Breadcrumb links do not contain broken or incorrect URLs.

Category navigation:

- Parent and child categories display correctly, if available.
- Clicking a child category opens the correct category page.
- Category links navigate to the correct destinations.
- Browser back and forward navigation work correctly.

# 3. Category Banner and Description

Banner rendering:

- Category banner displays correctly, if available.
- Banner image loads without errors.
- Image proportions are maintained without unexpected distortion.
- Banner content is correctly aligned.
- Promotional text, headings and CTA buttons are visible.
- Banner links navigate to the correct destinations.
- No broken or empty banner sections.

Category description:

- Category description displays the expected content.
- Text formatting, paragraphs, headings and links render correctly.
- No HTML tags or unwanted formatting characters are visible.
- Expand/collapse functionality works, if available.
- Read More and Read Less controls work correctly.
- Description does not overlap the product listing or other sections.

# 4. Category Product Listing and Product Cards

Product listing:

- Products load successfully on the category page.
- Product count displayed matches the visible listing context, without validating backend category counts.
- Product cards are displayed in the expected grid layout.
- Product order is consistent with the selected sorting option.
- No unexpected duplicate products.
- No blank product cards or missing product information.
- Products belong to the selected category.
- Out-of-stock products are displayed according to the storefront behavior.

Product card information:

- Product images load correctly.
- Product names display correctly without unexpected truncation.
- Product prices display correctly.
- Original and special prices display correctly, if applicable.
- Discount percentages and sale labels display correctly, if available.
- Product ratings and review counts display correctly, if available.
- Product SKU is not unexpectedly displayed unless configured.
- Product availability or stock status displays correctly, if available.
- Configurable product labels and swatches display correctly, if available.
- Product images are not stretched, distorted or incorrectly cropped.

Product card navigation:

- Clicking a product image opens the correct product detail page.
- Clicking a product name opens the correct product detail page.
- Product URLs are valid and do not return 404 errors.
- Browser back returns to the category page.
- Product information remains consistent between the listing and product detail page.

Product actions:

- Add to Cart button is visible and correctly styled.
- Simple products can be added to the cart.
- Configurable products redirect to the product page or show required option selection, as configured.
- Required product options cannot be bypassed.
- Add to Cart displays the appropriate success or error message.
- Out-of-stock products cannot be added to the cart.
- Compare functionality works, if available.
- Quick View functionality works, if available.
- Wishlist functionality for guest users is checked only if available and permitted by the task.
- Product swatches work, if available.
- Selecting a swatch updates the product image or displayed selection correctly, if configured.

# 5. Layered Navigation and Filters

Filter availability:

- Layered navigation sidebar or filter toolbar is visible, if available.
- Filter headings and labels display correctly.
- Filter options are relevant to the current category.
- Product counts beside filter options display correctly, if available.
- Filters are expanded or collapsed according to the default configuration.

Filter functionality:

- Selecting a single filter updates the product listing.
- Filtered products match the selected attribute.
- Selected filter values are visibly highlighted.
- Active filter labels appear correctly.
- Product count updates after applying a filter, if displayed.
- Multiple filters can be applied together.
- Applying multiple values within the same filter works, if supported.
- Applying filters from different attributes works correctly.
- Removing an individual filter clears only that selection.
- Clear All removes all active filters.
- Product listing updates correctly after removing filters.
- No-results message appears when filters return no matching products.
- Removing filters restores the expected product listing.

Price filter:

- Minimum and maximum price inputs display correctly, if available.
- Price slider works, if available.
- Selecting a price range filters products correctly.
- Minimum and maximum price values are handled correctly.
- Invalid or reversed price ranges are handled appropriately.
- Clearing the price filter restores the original listing.
- Currency symbols and price formatting are correct.

Filter navigation:

- Filter selection updates the URL, if supported.
- Refreshing a filtered page preserves the selected filters, if configured.
- Browser back and forward navigation handle filter states correctly.
- Filter combinations do not produce broken URLs or unexpected errors.

# 6. Sorting and Product Display Controls

Sorting:

- Sort By dropdown is visible.
- Default sorting option is selected correctly.
- Sorting options display correctly (e.g. Position, Product Name, Price).
- Sorting by Product Name works in ascending order.
- Sorting by Product Name works in descending order, if supported.
- Sorting by Price works in ascending order.
- Sorting by Price works in descending order.
- Sorting by Position works, if available.
- Sorting by other available attributes works correctly.
- Product listing updates after changing the sorting option.
- Selected sorting option remains visible after the update.
- Sorting works correctly when filters are applied.

Display controls:

- Grid view is available and displays correctly.
- List view is available and displays correctly.
- Switching from grid to list view works.
- Switching from list to grid view works.
- Selected display mode persists after refresh, if configured.
- Product image, name, price and actions remain correctly aligned in both views.

Products per page:

- Items per page dropdown is visible, if available.
- Available quantity options display correctly.
- Selecting a different quantity updates the listing.
- The correct number of products is displayed according to the selected option and available results.
- Selected quantity persists after refresh, if configured.

# 7. Pagination and Load More

Pagination controls:

- Pagination controls display when multiple pages are available.
- Current page number is highlighted correctly.
- Next page button works.
- Previous page button works.
- Clicking a specific page number opens the correct page.
- First and last page navigation works, if available.
- Pagination controls are hidden or disabled appropriately when not required.
- No unexpected duplicate products across pages.
- Products on different pages are loaded correctly.
- Pagination does not produce 404 or 500 errors.

Load More / Infinite Scroll:

- Load More button works, if available.
- Additional products load after clicking Load More.
- Previously loaded products remain visible.
- No unexpected duplicate products appear.
- Loading indicator disappears after loading.
- Infinite scroll loads additional products when reaching the bottom, if configured.
- Infinite scroll does not repeatedly load the same products.
- Page position does not jump unexpectedly.
- Browser back and forward navigation behave correctly.

# 8. Empty Category and No-Results Scenarios

- Empty category displays an appropriate message.
- No-results message appears when filters return no products.
- Search or filtering with an unavailable combination does not break the page.
- Clear Filters option is available and works, if applicable.
- No broken product grid or blank product cards appear.
- Category heading and breadcrumbs remain visible.
- Navigation and footer remain accessible.
- No unexpected JavaScript errors occur in empty states.

# 9. Promotional Content and CMS Blocks

Promotional sections:

- Promotional banners display correctly.
- Promotional images load without errors.
- Discount and promotional text is displayed correctly.
- Coupon information is formatted correctly, if available.
- Promotional links navigate to the correct destinations.
- CTA buttons are visible and functional.
- Promotional prices match the displayed product prices.
- Expired or placeholder promotional content is not unexpectedly displayed, based on visible storefront behavior.

CMS blocks and widgets:

- Category-specific CMS blocks render correctly.
- CMS content appears in the expected location.
- Images, links and text formatting display correctly.
- No raw HTML or unexpected markup is visible.
- No duplicated or empty CMS blocks.
- Product widgets display the correct products, if available.
- Product widget links navigate to the correct product pages.

# 10. Mini-Cart and Cart Integration

Add to cart:

- Add a product from the category listing.
- Success message appears after adding the product.
- Mini-cart item count updates correctly.
- Mini-cart displays the correct product image and name.
- Product price and quantity display correctly.
- Subtotal updates correctly.
- Adding the same product again updates the quantity or line items according to storefront behavior.
- Adding multiple different products updates the mini-cart correctly.

Mini-cart:

- Clicking the cart icon opens the mini-cart.
- Mini-cart opens and closes correctly.
- Product information is displayed correctly.
- Quantity information is correct.
- Subtotal is calculated correctly.
- Remove item functionality works.
- Removing an item updates the cart count and subtotal.
- Empty cart message appears after removing all items.
- View Cart link opens the correct cart page.
- Cart contents remain consistent when navigating between category and product pages.

Do not proceed to checkout.

# 11. Localization and Currency

- Category name and description display in the expected language.
- Product names and descriptions use the expected language.
- Filter labels and sorting options use the expected language.
- Buttons, messages and navigation labels are translated correctly.
- No unexpected untranslated strings appear.
- Prices use the correct currency symbol.
- Decimal and thousand separators follow the expected locale format.
- Price filters use the correct currency.
- Currency switching works, if supported.
- Language and store switching work, if available.
- Selected store context persists after refresh, if configured.

# 12. Customer Journeys

Execute the following end-to-end scenarios using the category page.

Category navigation:

- Open the homepage.
- Navigate to a category through the main navigation.
- Verify category heading, breadcrumbs and product listing.
- Open a child category, if available.
- Return to the parent category using breadcrumbs.
- Use browser back and confirm navigation works.

Category to product:

- Open a category page.
- Select a product from the listing.
- Verify product name, image, price and availability.
- Navigate back to the category page.
- Confirm the category page loads correctly.

Filter to product:

- Open a category page.
- Apply one available filter.
- Verify the resulting products.
- Apply an additional filter.
- Remove one selected filter.
- Open a product from the filtered results.
- Navigate back and verify the filter state.

Sort and pagination:

- Open a category with multiple products.
- Change sorting to Price.
- Verify product order.
- Change sorting to Product Name.
- Navigate to the next page.
- Navigate back to the previous page.
- Verify sorting and pagination behave correctly.

Add to cart:

- Open a category page.
- Add an eligible product to the cart.
- Verify the success message.
- Open the mini-cart.
- Verify product name, image, quantity and subtotal.
- Open the cart page.
- Verify the added product and quantity.
- Remove the product.
- Verify the cart count and subtotal update.
- Confirm the empty-cart message.

# 13. Accessibility

Measure where possible, using the browser\_evaluate scripts below. If a check cannot be measured, give a visual assessment from screenshots and label it "(visual check)" in your findings. Only write "not verified" if neither works.

### Text contrast (WCAG AA)

Minimum contrast requirements:

- 4.5:1 for normal text.
- 3:1 for large text.

Run this script; it lists visible text below the required contrast ratio.

js

```js
() => {
  const rgb = c => c.startsWith('rgb')
    ? c.match(/[\d.]+/g).map(Number) : null;

  const lum = c => {
    const [r, g, b] = rgb(c).slice(0, 3).map(v => {
      v /= 255;
      return v <= 0.03928
        ? v / 12.92
        : ((v + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };

  const bg = el => {
    for (; el; el = el.parentElement) {
      const c = getComputedStyle(el).backgroundColor;
      const a = rgb(c);
      if (a && (a.length < 4 || a[3] > 0)) return c;
    }
    return 'rgb(255, 255, 255)';
  };

  const out = [];

  for (const el of document.querySelectorAll('body *')) {
    const text = [...el.childNodes]
      .filter(n => n.nodeType === 3)
      .map(n => n.textContent.trim())
      .join(' ').trim();

    const s = getComputedStyle(el);
    const back = bg(el);

    if (!text || !el.getClientRects().length ||
        s.visibility === 'hidden' ||
        !rgb(s.color) || !rgb(back)) continue;

    const [l1, l2] = [lum(s.color), lum(back)];
    const ratio = (Math.max(l1, l2) + 0.05) /
                  (Math.min(l1, l2) + 0.05);

    const size = parseFloat(s.fontSize);
    const large = size >= 24 ||
      (size >= 18.66 && +s.fontWeight >= 700);

    if (ratio < (large ? 3 : 4.5)) {
      out.push({
        text: text.slice(0, 60),
        ratio: +ratio.toFixed(2),
        color: s.color,
        background: back,
        fontSize: s.fontSize
      });
    }
  }

  return out.slice(0, 40);
}
```

The script cannot accurately evaluate background images and gradients. Check category banners, promotional sections and product labels visually in screenshots.

### Target sizes (WCAG 2.2)

Interactive targets should be at least 24x24 CSS pixels, subject to WCAG exceptions.

Run this script; it lists visible interactive elements smaller than 24x24 pixels.

js

```js
() => [...document.querySelectorAll(
  'a, button, input, select, textarea, [role=button], [tabindex]'
)]
  .map(el => ({
    el,
    r: el.getBoundingClientRect()
  }))
  .filter(({el, r}) =>
    r.width > 0 &&
    r.height > 0 &&
    (r.width < 24 || r.height < 24) &&
    getComputedStyle(el).visibility !== 'hidden'
  )
  .slice(0, 40)
  .map(({el, r}) => ({
    tag: el.tagName,
    text: (
      el.innerText ||
      el.getAttribute('aria-label') ||
      el.getAttribute('title') ||
      ''
    ).trim().slice(0, 40),
    width: Math.round(r.width),
    height: Math.round(r.height)
  }))
```

Pay particular attention to:

- Filter checkboxes.
- Filter expand/collapse controls.
- Sorting dropdown.
- Grid/list view controls.
- Pagination buttons.
- Product swatches.
- Add to Cart buttons.
- Compare and wishlist icons.

### Keyboard and focus indicators

- Start from the top of the category page and press Tab about 10 times.
- Take screenshots after every few presses.
- Check that focus indicators are visible on navigation, filters, sorting, product links and buttons.
- Confirm focus order follows the visual order.

Run this script to inspect the focused element:

js

```js
() => {
  const el = document.activeElement;
  const s = getComputedStyle(el);

  return {
    tag: el.tagName,
    text: (
      el.innerText ||
      el.getAttribute('aria-label') ||
      ''
    ).trim().slice(0, 40),
    outline: `${s.outlineStyle} ${s.outlineWidth} ${s.outlineColor}`,
    boxShadow: s.boxShadow
  };
}
```

- Tab through filter controls and verify they can receive keyboard focus.
- Open a filter using the keyboard, if supported.
- Select and deselect filter options using the keyboard.
- Navigate pagination using the keyboard.
- Open a navigation menu using the keyboard.
- Open a menu or mini-cart and press Escape; verify it closes, if supported.
- Tab to a product link, press Enter and verify navigation.

### Screen reader (use the snapshot)

- Category page has a meaningful H1 heading.
- Heading hierarchy is logical.
- Breadcrumbs have meaningful accessible labels.
- Product images have appropriate alt text.
- Product links have meaningful accessible names.
- Product prices are readable.
- Filter checkboxes have accessible labels.
- Sorting dropdown has an accessible name.
- Pagination controls have meaningful labels.
- Buttons and icons have accessible names.
- Product cards do not contain confusing duplicate links.
- Form controls have associated labels.
- Main content, navigation and footer landmarks are defined.

### Information not conveyed by color alone (visual check)

- Active filters are distinguishable through more than color alone.
- Selected swatches have a visible selection indicator.
- Sale and discount information includes text or symbols.
- Out-of-stock products have clear textual indicators.
- Focused controls have visible indicators.
- Links inside text are distinguishable by more than color.

### Accessibility integrations

- Accessibility widget opens and closes, if present.
- Accessibility statement link opens a valid page, if present.

# 14. Performance and Technical Validation

Use browser\_evaluate with the Performance API, such as `performance.getEntriesByType('navigation')` for page load timing and `performance.getEntriesByType('resource')` for slow or large resources.

Page performance:

- Category page loads within an acceptable time.
- Report measured DOMContentLoaded and page load times.
- No excessive loading indicators or prolonged skeleton screens.
- Product listing becomes visible without unnecessary delays.
- Filter and sorting interactions respond without unexpected delays.
- Pagination loads without excessive waiting.
- No major layout shifts during loading.

Network requests:

- No unexpected 404 or 500 responses.
- No failed product image requests.
- No failed JavaScript, CSS or font requests.
- No failed category or product API requests.
- No unexpected CORS errors.
- No mixed-content warnings on HTTPS.
- No repeated unnecessary requests when applying filters or sorting.

Resource validation:

- Product images use reasonable formats and sizes.
- Below-the-fold product images lazy load, where configured.
- Images do not cause significant layout shifts.
- JavaScript, CSS and fonts load successfully.
- No unusually large resources or requests taking over 1 second without explanation.

JavaScript validation:

- No uncaught JavaScript errors.
- No unexpected console warnings affecting category functionality.
- Filter interactions do not generate JavaScript errors.
- Sorting and pagination do not generate JavaScript errors.
- Add to Cart interactions do not generate JavaScript errors.

Page state validation:

- Refreshing the category page works correctly.
- Directly opening the category URL works correctly.
- Browser back and forward navigation work.
- Filter and sorting URL parameters behave correctly, if supported.
- No unexpected redirects or broken URL parameters.

## 15\. Final Test Summary

Record the final test results using the following format.

| Test status | Description                                |
| ----------- | ------------------------------------------ |
| Pass        | Feature works as expected                  |
| Fail        | Feature does not work as expected          |
| Missing     | Feature is not available on the storefront |
| Not tested  | Feature is out of scope or was not tested  |
| Blocked     | Testing could not continue due to an issue |

Final execution summary:

- Total test cases:
- Passed:
- Failed:
- Missing:
- Not tested:
- Blocked:

Issues found:

For every failure, record:

- Test case / section:
- Issue title:
- Steps to reproduce:
- Expected result:
- Actual result:
- Screenshot or evidence:
- Severity: Critical / High / Medium / Low.

Final validation:

- Category page renders correctly.
- Product listing and product details are consistent.
- Filters and sorting work correctly.
- Pagination and display controls work correctly.
- Product navigation works correctly.
- Add to Cart and mini-cart functionality work correctly.
- Visual layout is consistent.
- No critical JavaScript or network errors.
- Accessibility checks are completed or documented.
- Out-of-scope items are reported as not tested.

Testing result: Pass / Fail / Blocked.
