# Magento guest homepage coverage review

The original full homepage request produced nine search cases and eight questions. The revised run completed context, exploration, read-only browser discovery and design. It produced 127 distinct case titles for 14 requested areas. All cases await review. A design gap count of zero means each planned check has a case. It does not establish a storefront pass.

The dedicated generator currently applies to the numbered 14-area guest homepage checklist on a detected Hyva storefront with expected behaviour supplied. Other tasks use the standard generator. Live discovery uses a desktop viewport. Mobile interactions, visual consistency and keyboard behaviour need separate verification.

| Requested area | Browser candidates | Manual | Design gaps |
| --- | ---: | ---: | ---: |
| R1 Header, website logo and homepage navigation. | 1 | 1 | 0 |
| R2 All main categories and their subcategories, including dropdown menus and redirections. | 18 | 0 | 0 |
| R3 Search icon, search field, autocomplete suggestions, valid searches, invalid searches, empty searches and keyboard submission. | 5 | 9 | 0 |
| R4 Customer account icon, Sign In and Create an Account navigation. | 3 | 1 | 0 |
| R5 Shopping cart icon, empty minicart behaviour, opening and closing the minicart. | 2 | 1 | 0 |
| R6 Homepage banners, promotional sections, sliders, images, buttons and CTA redirections. | 0 | 6 | 0 |
| R7 Featured products, product cards, product names, images, prices, ratings and product detail page navigation. | 32 | 16 | 0 |
| R8 Add to Cart, Wishlist, Compare and product options wherever available. | 0 | 5 | 0 |
| R9 Newsletter subscription field and validation, if available. | 0 | 3 | 0 |
| R10 Footer sections, informational links, customer service links, social media links and copyright information. | 4 | 6 | 0 |
| R11 Broken links, missing images, incorrect redirections and JavaScript console errors. | 0 | 2 | 0 |
| R12 Responsive layout, alignment, overlapping elements, scrolling and visual consistency. | 0 | 3 | 0 |
| R13 Keyboard navigation, focus states, accessible labels and image alternative text. | 2 | 2 | 0 |
| R14 Page refresh, browser back navigation and repeated interactions. | 0 | 5 | 0 |
| **Total** | **67** | **60** | **0** |

## Live findings

About, Privacy and Terms and Conditions in the footer each use a fragment-only placeholder. Each should open its corresponding content page. Assign real CMS destinations in the storefront and retest the final URLs and page headings. This workspace change flags these links and leaves their checks manual. It does not change storefront content.

## Independent browser verification

The opt-in Chrome suite passed 30 checks on the initial run and both remaining account checks on rerun after correcting selectors. The checks cover all 14 menu destinations, the Bags listing and product details, matching and empty results via Enter and button, short and whitespace queries, input length, account forms, the empty minicart, newsletter validity, horizontal overflow at three widths and link consistency across 16 product cards.

These 32 checks are separate from execution of the 127 generated cases. They do not establish visual or accessibility compliance, correct external destinations or correct behaviour for cart mutations, wishlist or compare. The run created no accounts, orders or subscriptions.

## Review files

- [Generated cases and original task](../../testgen_output/magento/homepage-coverage-final/cases.md)
- [Structured cases](../../testgen_output/magento/homepage-coverage-final/cases.json)
- [Live discovery evidence](../../testgen_output/magento/homepage-coverage-final/live_probe.json)
- [Browser tests](../../tests/test_magento_storefront.py)
- [Offline regression tests](../../tests/test_testgen_homepage.py)

The generated files are local run artifacts. To repeat the browser checks, set MAGENTO_DEMO_LIVE to 1 and run the storefront test module with pytest, Playwright and Chrome installed.
