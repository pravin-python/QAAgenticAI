# Magento demo storefront QA

On 21 December 2026, all 18 read-only checks passed in headless Chrome at a 1440 by 900 desktop viewport. Each check used a fresh guest session. The live checks used Playwright independently of the review queue.

| Page and task | Expected behaviour | Observed |
| --- | --- | --- |
| [Home](https://magento249-agent.demoproject.info/) - open every category and subcategory from the header | Hover over the parent for nested links. Each link should point to its expected path, return HTTP 200 on click and display the selected heading. | All six top-level and eight nested destinations matched the paths and headings in the test fixture. |
| [Bags](https://magento249-agent.demoproject.info/gear/bags.html) - find Joust Duffle Bag | Exactly one matching card should show $34.00 and link to /joust-duffle-bag.html. | One card matched the price and link. |
| [Product](https://magento249-agent.demoproject.info/joust-duffle-bag.html) - open the product from Bags | The heading and price should match the listing. SKU 24-MB01 should be in stock with Add to Cart enabled. | Name, price, SKU, stock and button state matched. No item was added. |
| [Home](https://magento249-agent.demoproject.info/) - use the header search to find Joust Duffle Bag | Open the hidden search field, enter the name and press Enter. The query should appear in the URL and heading, with a visible link to the intended product. | One matching link led to /joust-duffle-bag.html. Related products also appeared. |
| [Search results](https://magento249-agent.demoproject.info/catalogsearch/result/?q=zzqanonexistent8732) - submit an unmatched query | The heading should echo zzqanonexistent8732, the page should display "Your search returned no results." and there should be no product links in the results. | All three conditions matched. The query was submitted from the header using Enter. |

The menu included What's New, Women, Men, Gear, Training and Sale. Women and Men each exposed Tops and Bottoms. Gear exposed Bags, Fitness Equipment and Watches. Training exposed Video Download.

The price, inventory, routes and labels are regression baselines from the initial walkthrough. A planned catalogue change may require updating them. These checks do not establish the merchant's intended pricing.

## Generator replay

The original menu run counted two questions as coverage. A second run for the Bags listing initially stopped because the explorer could not map a template. After recovery, the AI designer checked the URL and omitted the requested heading. The expected-result check flagged the missing heading. The revised designer produces one listing case with both assertions.

The new guest runs produced 20 pending-review cases across five tasks. The 14 navigation cases compare the clicked label with the page heading and check the response and URL path. Both search runs include a functional case and a separate check for the hidden field, its opener and its accessible name. The listing and product runs each have one case. Chrome reports the accessible name as Search. The placeholder is Search entire store here...

| Run under testgen_output/magento | Generated cases | Main check |
| --- | ---: | --- |
| verified-menu | 14 | Each top-level and nested destination |
| verified-search-hit | 2 | Result heading and named product link |
| verified-search-empty | 2 | Empty-result notice and zero product links |
| verified-listing | 1 | Click through to the product, then check URL and heading |
| verified-details | 1 | SKU, price, stock and Add to Cart availability |

Each folder contains cases.md and cases.json. The search and listing runs reused saved AI requirements. The menu and product-detail runs used explicit task briefs. The replays used live HTML and browser observations to identify controls. The design stage then generated cases from the supplied expectations. The AI provider and memory interruptions prevented five uninterrupted AI runs from start to finish.

The automatic paths cover simple English requests with explicit expected values, a verified starting interaction, and Magento desktop menus with level-0 links and nested .html paths. Other requests use the regular designer. The independent browser tests verify exact destination URLs. The 18 browser checks include the search field checks within both search tasks. They ran separately from the 20 generated cases and did not change their approval status.

## Repeat the guest checks

Use the project virtual environment with Playwright and Google Chrome installed. From the repository root in PowerShell run

```powershell
$env:MAGENTO_DEMO_LIVE = '1'
.venv\Scripts\python.exe -m pytest tests/test_magento_storefront.py -q
Remove-Item Env:MAGENTO_DEMO_LIVE
```

The live tests skip by default. The offline regression checks are in tests/test_testgen_category_navigation.py and tests/test_testgen_task_expectations.py.
