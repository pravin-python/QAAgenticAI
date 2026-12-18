Generated checklist for: verify home page. Validate both functional behavior and visual correctness.
Source: knowledge base of project 'mycarspares' (snapshot 6). Nothing below comes from anywhere else.

About this site (from the knowledge base; use it to know what is expected):
- The home page is the CMS page with action cms_index_index, rendered by the MGS Unero theme.
- The home page content is built from MGS Mpanel home layout XML files under app/code/MGS/Mpanel/data/themes/unero/homes/.
- The evidence contains multiple demo home layouts (full width, simple, grid background, slider, classic, collection, boxed, metro, morden, parallax, dark) but does not state which one the live mycarspares site uses.
- The theme setting in home_full_width.xml declares footer_1 and a wide layout, and hides the default header placeholder on the CMS index page with custom CSS.
- The theme setting in home_grid_background.xml declares footer_1 and header_1.
- The theme setting in home_slider.xml declares footer_2 and header_5.
- The theme setting in home_metro.xml declares footer_3 and header_3.
- The theme setting in home_morden.xml declares footer_1 and header_2.
- The MGS Mpanel helper renders home sections ordered by block_position, and blocks inside sections ordered by position.
- A fullwidth section renders inside a container-fluid; a non-fullwidth section renders inside a container.
- The home page may include a newsletter popup block after the footer container.
- The home page may include SEO markup blocks for social page and JSON breadcrumbs on the home page.

Scope rules for every section:
- Desktop only, at the fixed viewport, in a single Chromium browser, as a guest user.
- Every section starts in a fresh browser. If a cookie or consent dialog opens first, accept it before anything else, unless the section tests the dialog.
- Do not log in, create accounts, place orders, subscribe to anything, or submit any other form. Searching and opening pages is allowed.
- If the task says not to do something, don't, even if this checklist lists it.
- If you cannot find an element or feature after 3 tries, mark it "missing" and move on instead of searching again.
- Only mark an item tested if you saw it in a screenshot or snapshot, or actually used it.
- Every item below was derived from the project's source code (its knowledge base), not from the live site. When the live site behaves differently, report it as an issue with expected vs actual.

Out of scope (report these as not tested, do not attempt them):
- Mobile, tablet and other viewport sizes; responsive layouts; touch controls.
- Browsers other than Chromium.
- Logged-in customer or admin behavior; placing orders; submitting any form.
- Administration checks: product and category configuration, cache freshness, data sync, search indexing.

# 1. Page layout and structure

Home page container:
- Open the home page as a guest on desktop and confirm the main content wrapper is present.
- If the active home layout is full width, confirm the first section uses a full-width container; otherwise confirm it uses a standard container.
- Confirm sections appear in the order defined by block_position.

Header and footer theme settings:
- If the active layout is home_full_width, confirm the footer is footer_1 and the layout is wide.
- If the active layout is home_grid_background, confirm the footer is footer_1 and the header is header_1.
- If the active layout is home_slider, confirm the footer is footer_2 and the header is header_5.
- If the active layout is home_metro, confirm the footer is footer_3 and the header is header_3.
- If the active layout is home_morden, confirm the footer is footer_1 and the header is header_2.
- If the page shows a header placeholder on the home page, confirm its background behavior matches the custom CSS: none by default, #fff when active-sticky.

# 2. Owl carousel slider

Full width home slider (block1-0):
- If the page shows the full width home slider, confirm it displays three images: sl-home1.jpg, sl-home2.jpg, sl-home3.jpg.
- If the page shows the full width home slider, confirm autoplay is enabled with speed 5000 and stop_auto enabled.
- If the page shows the full width home slider, confirm navigation arrows and pagination dots are present and loop is enabled.
- If the page shows the full width home slider, confirm parallax and fullscreen are enabled and rtl is disabled.
- If the page shows the full width home slider, confirm effect is enabled.

Simple home slider (block61-0):
- If the page shows the simple home slider, confirm it displays three images: slider_simple_1.jpg, slider_simple_2.jpg, slider_simple_3.jpg.
- If the page shows the simple home slider, confirm autoplay is enabled with speed 6000 and stop_auto enabled.
- If the page shows the simple home slider, confirm pagination and loop are enabled, but navigation arrows are disabled.
- If the page shows the simple home slider, confirm fullscreen, parallax, and rtl are disabled.

Classic home slider (block48-0):
- If the page shows the classic home slider, confirm it displays three images: slider_simple_01.jpg, slider_simple_02.jpg, slider_simple_03.jpg.
- If the page shows the classic home slider, confirm autoplay is enabled with speed 6000 and stop_auto disabled.
- If the page shows the classic home slider, confirm navigation, pagination, and loop are enabled, fullscreen enabled, parallax and rtl disabled.

Boxed home slider (block11-0):
- If the page shows the boxed home slider, confirm it displays two images: boxed_slider_1.jpg, boxed_slider_2.jpg.
- If the page shows the boxed home slider, confirm autoplay is enabled with speed 5000 and stop_auto enabled.
- If the page shows the boxed home slider, confirm navigation, pagination, and loop are enabled, fullscreen disabled, parallax and rtl disabled.

# 3. Static content blocks

Simple and minimalist block (block2-0):
- If the page shows the simple and minimalist block, confirm it displays a heading and a description paragraph.

Featured collections block (block18-0 / block50-0):
- If the page shows the featured collections block, confirm it displays a title and a note paragraph.

About us block (block12-0):
- If the page shows the about us block, confirm it displays a title, a description, and a Learn More link pointing to about-us.
- If the page shows the about us image block, confirm it displays an image linking to about-us.

Newsletter block (block15-0):
- If the page shows the newsletter block, confirm it displays the title Get Discount 20% Off, the description Subscribe our newsletter and get discount 20% off, and a subscription form.

Slider tabs block (block16-0):
- If the page shows the slider tabs block, confirm it displays tab items with titles and descriptions and corresponding background images.

Slider background block (block39-0):
- If the page shows the slider background block, confirm it displays item contents with titles and descriptions and corresponding background images.

# 4. Product blocks

Category products block (block3-0):
- If the page shows the category products block, confirm it displays products from categories 50, 46, 47, 48, 49, limited to 8, with 4 per row, in a tabbed grid with load more enabled.

Attribute products block (block62-0 / block49-0 / block13-0):
- If the page shows the best seller products block, confirm it displays products with attribute is_bestseller_product, limited to 8, with 4 per row, no slider, no load more.
- If the page shows the featured products block, confirm it displays products with attribute is_featured_product, limited to 8, with 4 per row, no slider, no load more.
- If the page shows the popular products slider block, confirm it displays the title Popular Products, products with attribute is_bestseller_product, limited to 8, with 4 per row, slider enabled with navigation, no autoplay, no pagination.

# 5. Promo banners

Collection home banners (block25):
- If the page shows the collection home banners, confirm banners with identifiers unero_modern_short_tshirts_banner, unero_modern_basic_backoacks_banner, unero_modern_leather_sneaker_banner, and unero_modern_simple_snapbacks_banner are displayed.

# 6. Instagram block

Instagram widget (block27-0):
- If the page shows the Instagram block, confirm it displays the title See It Styled On Instagram, up to 10 items, 5 per row, low resolution, links enabled, slider enabled with navigation, no likes, comments, autoplay, or pagination.

# 7. Blog block

Latest posts block (block22-0):
- If the page shows the latest posts block, confirm it displays the title From Our Blog, 3 posts, thumbnails and short content limited to 150 characters, no slider, no autoplay, no pagination.

# 8. Newsletter popup

Home newsletter popup:
- If the page shows a newsletter popup, confirm it appears after the footer area.
