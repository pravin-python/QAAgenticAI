# QAAgenticAI — Magento 2 Framework Wiring: Problem, Research & Extractor Design

> **Status:** Built and tested (see the implementation status below). The design was backed by research on 2026-12-03. Facts come from reading Adobe's developer documentation, the `magento/magento2` source (`2.4-develop`), the Graphify `v8` source and the listed tools' own pages; nothing was executed. Items marked **unverified** were not confirmed from a primary source.
> **Parent flow:** [04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md). This document is the Magento 2 instance of that flow's `wiring_spec` and framework extractor.

---


## Implementation status

| Requirement | State | Where |
|---|---|---|
| **Resolution, not only extraction** | Built. Module load order comes from `app/etc/config.php` when the repository holds it (a module set to 0 is disabled and none of its files take part); otherwise it is approximated from `<sequence>` with a topological order (`Magento_*` first). Files are read in that order so later declarations win. | `magento_wiring.py` (`parse_config_php`, `_apply_config_php`, `module_load_order`) |
| Preference "last wins" and chains | Built. Every declared preference is an edge; the winner is flagged `effective_guess`, conflicts are reported, and a chain (A -> B, B -> C) gets a `resolves_to` edge to the end of the chain with the whole chain as a property. Cycles are reported. An area preference overrides the global one for that area. | `_emit_preferences`, `_resolve_preference_chains` |
| Plugins accumulate, `disabled`, `sortOrder` | Built. Plugins add up per target and area; `disabled="true"` and `sortOrder` are properties; an area file that disables a global plugin borrows its class. | `_emit_plugins` |
| **Area on every edge** | Built. `kg_edges.scope` (`global`, `frontend`, `adminhtml`, `webapi_rest`, `crontab`, `graphql`, `mftf`) is part of the primary key, so the same interface can have different wiring per area without contradiction. | `schema.py`, `wiring_common.py` |
| **MFTF** | Built. `Test/Mftf/{Test,ActionGroup,Page,Section,Data,Suite}/*.xml` become nodes (`mg_mftf_*`) with `opens_page`, `uses_action_group`, `uses_section`, `uses_data`, `tests_module` edges. Each test with a `<testCaseId>` becomes a `test_case` fact; a requirement whose text names that id is linked to the test as a marker link (`verified_by`), so requirement -> test traceability is deterministic. | `magento_mftf.py`, `lifecycle.py` (`sync_marker_links`) |
| Data layer files | Built: `db_schema.xml`, `mview.xml`, `indexer.xml`, `widget.xml`. | `magento_wiring.py` (`extract_data_layer`) |

Limits: the `vendor`, `lib`, `dev`, `setup` and `pub` folders are skipped, with two selective exceptions: `vendor/<org>/<package>/Test/Mftf/**` (plus that package's `etc/module.xml`) and `dev/tests/acceptance/**/*.xml` are read, so core and third-party MFTF tests appear in the graph while the rest of `vendor` stays unread; the real runtime state (`bin/magento`) is not queried, so everything is "declared" wiring. *(Phase 5E extends this selective `vendor/` pattern via `composer_analyzer.py` so active `paid_plugin` and `free_plugin` packages also have `di.xml`, `events.xml`, `routes.xml`, `etc/adminhtml/system.xml`, `etc/config.xml`, and `db_schema.xml` indexed while `vendor/magento/*` core packages stay excluded.)*

**Why not Graphify for this:** Graphify builds a generic code graph. It does not read `di.xml`, merge declarations by module order and area, follow preference chains or know MFTF, and it has no extractor plug-in point (section 2.1). It stays a possible base layer for languages we do not parse ourselves; the Magento resolution is our own extractor.

## Review finding: "extraction" was written where "resolution" was needed (what happened and how it was fixed)

**The finding (design review of section 4.2).** The edge table said "lxml extracts `<preference for= type=>` with line numbers". That describes *extraction*. Magento's answer is never in one file: it is the **merged result** of many files, in a module order, per area. A plan that only extracts gives `graph(symbol)` a wrong answer, for example the class named in one `di.xml` while a later module or another area replaces it. The review named three gaps:

1. **No resolution.** Missing: the enabled-module list (`app/etc/config.php`), the `<sequence>` topological order, the preference "last wins" chain, plugins that *accumulate* instead of overriding, `disabled="true"` and `sortOrder`.
2. **No `area` dimension.** `global`, `frontend`, `adminhtml`, `webapi_rest`, `crontab`. Without it the same interface has two edges that are both "true" and nobody can say which applies when.
3. **MFTF missing.** `Test/Mftf/**` was not in the file-type table, although the `<testCaseId>` annotation is the deterministic source of requirement-to-test traceability.

**What we found when we audited our own code against it** (before changing anything):

| Point | State at audit | Action |
|---|---|---|
| `<sequence>` order, plugin accumulation, `disabled`, `sortOrder` | Already built | None |
| Area on every edge | Already built (`kg_edges.scope` in the primary key) | None; `mftf` scope added later |
| `config.php` enabled list and real load order | **Missing.** Order was approximated from `<sequence>` only; a disabled module still contributed wiring | Built: `parse_config_php`, `_apply_config_php`. Its list is the load order; a module set to 0 is disabled and its files are dropped from every extractor; modules absent from the list get a finding |
| Preference chain (A -> B, B -> C) | **Half.** Only a per-interface "last wins" guess; the chain was not followed | Built: `_resolve_preference_chains` writes `resolves_to` (`INFERRED`, chain stored), area preference overrides global for that area, cycles are reported |
| MFTF | **Missing entirely** | Built: `magento_mftf.py` (tests, pages, sections, action groups, data, suites; `test_case` facts) and `lifecycle.sync_marker_links` (a requirement whose text names the `testCaseId` is linked to the test, so it can become `tested`) |

**How it is checked.** `tests/test_magento_resolution_mftf.py` (5 tests) builds a module tree with a `config.php` that disables one module, a two-step preference chain and a full MFTF folder, and asserts: the load order follows `config.php`; the disabled module adds no edge and produces a `module_disabled` finding; `IFACE -> REPO -> FastRepository` yields a `resolves_to` edge carrying the chain; the MFTF test links to its page, section, action group, data and module; and an ingested requirement that names `MC-1234` is linked to that MFTF test and becomes `tested`. The whole suite (142 tests) passes.

**What is still not true.**
- This was verified on a fixture module, not on a real Magento install; nothing was compared with `bin/magento` output.
- Without `config.php` in the repository the load order is still an approximation, and "the module loaded last wins" for preferences is an assumption (Adobe does not state it). The edge says so (`effective_guess`).
- `vendor`, `lib`, `dev`, `setup` and `pub` are not walked, except vendor MFTF folders and `dev/tests/acceptance` (added later).
- Everything is *declared* wiring. Next step: run the oracles on a real install and compare.

**Why not Graphify.** Graphify builds a generic code graph; it does not read `di.xml`, merge declarations by module order and area, follow preference chains or know MFTF, and has no extractor plug-in point (section 2.1). It remains a possible base layer for languages we do not parse ourselves.

## 1. The problem

In Magento 2 the behaviour of a request is decided mostly outside PHP class bodies. A code graph built from PHP syntax alone shows classes and direct calls, and misses:

- which class actually runs when an interface is requested (`di.xml` preferences),
- which plugin methods wrap a call (`di.xml` plugins),
- which observers react to an event (`events.xml`),
- which controller a URL reaches and which layout it renders (`routes.xml`, layout XML),
- which template a block renders and which JavaScript that template starts (`.phtml`, `x-magento-init`),
- which JavaScript modules extend others (`requirejs-config.js` mixins).

An agent asked "what happens when an order is placed" then answers from the visible calls and misses every plugin and observer. Other teams report the same gap: a fresh Magento install is about 66k XML and PHP files, and agents miss plugin chains, DI preferences and observers because the execution path is not visible from code files alone ([Belicza](https://dev.to/davidbelicza/5000-task-magento-mcp-discovery-2amk), an individual's write-up).

### 1.1 The gap in this codebase is larger than "Graphify skips XML"

Reading [code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py) shows two problems that come before any Magento work:

| Finding | Effect |
|---|---|
| `_try_run_graphify` runs Graphify, but its `graph.json` is used only to set the `parser_version` label. No Graphify node or edge is loaded. | The graph in PostgreSQL always comes from the built-in analyzer, while the label says `graphify:<version>`. |
| The built-in analyzer handles PHP with line-start regexes. It finds `class` and `interface` declarations only. It does not match `public function ...` (methods), `final class`, namespaces, `extends` / `implements`, or any call. | For a Magento module the PHP layer holds file nodes and some class names, with no methods, no inheritance and no calls. |
| `.phtml`, `.xml`, `.html` and `.less` are not in `CODE_EXTENSIONS`. | Templates, all configuration and Knockout templates are never read. |

So step 0 of this design is the PHP base layer. Wiring edges need fully qualified class names (FQCN) to attach to, and today there are none.

---

## 2. What the research found

### 2.1 Graphify (`v8`)

| Question | Finding |
|---|---|
| `.phtml` | In no extension set, so skipped. But `extract.py` already maps `.phtml` to the PHP language family, and `.graphifyrc` accepts `language.phtml=php`, which should send templates through the PHP extractor (PHP pass, then a JavaScript pass over `<script>` bodies). Plausible from the source, **not run**. |
| `.xml` | Not parsed. Only package manifests such as `pom.xml` are read. No `.graphifyrc` alias can route XML to an extractor. |
| `.html`, `.less` | `.html` is a document (LLM pass only, skipped by `--code-only`). `.less` is unclassified. |
| AMD `define([...])` | Not mentioned anywhere in the source that was read; treated as not modelled. |
| Extension point | None shipped. An extractor-plugin entry point is an open proposal ([#1070](https://github.com/Graphify-Labs/graphify/issues/1070), [PR #4875](https://github.com/Graphify-Labs/graphify/pull/4875)). Adding a language means patching Graphify. |
| `merge-graphs` | Has open bugs: tag collisions can merge unrelated nodes ([#5706](https://github.com/Graphify-Labs/graphify/issues/5706)), `source_file` dropped from nodes ([#4522](https://github.com/Graphify-Labs/graphify/issues/4522)). |
| PHP class identity | Node ids are built from the file path and a lower-cased name. `use` imports keep only the last segment, and member calls are matched by the lower-cased last segment. Namespace-aware resolution is in open pull requests ([#2617](https://github.com/Graphify-Labs/graphify/pull/2617)). Two classes with the same short name in different namespaces are ambiguous. |
| Magento | No Magento work. Open proposals exist for a Laravel layer ([#4633](https://github.com/Graphify-Labs/graphify/issues/4633)) and generic XML walkers. |

Conclusion: Graphify cannot be the owner of Magento wiring, and its PHP ids are not FQCN-based, which Magento wiring needs everywhere. It remains useful for other languages and for JavaScript.

### 2.2 Tools that already index Magento wiring

| Tool | What it covers | Headless export | Licence, latest seen |
|---|---|---|---|
| [infinri/mage-context](https://packagist.org/packages/infinri/mage-context) | Module graph, DI resolution maps, plugin chains, event graph, routes, cron, layout handles, UI components, DB schema | Yes: `compile` writes a bundle of JSON files with shipped JSON schemas. The JSON shapes were **not inspected**. | MIT, `dev-master` (2026-11-11) |
| [mage-os-lab/magento2-lsp](https://github.com/mage-os-lab/magento2-lsp) | `di.xml`, `events.xml`, layout XML, `.phtml` resolution with theme fallback and Hyvä, `routes.xml`, `webapi.xml`, `acl.xml`, `db_schema.xml`, UI components. RequireJS not mentioned. | MCP tools (merged DI config, plugins for a method, event observers, template overrides, class hierarchy). No documented bulk export. | MIT, v1.0.1 (2026-04-14) |
| [cresset/magequery](https://github.com/cresset-tools/magequery) | `di`, `plugins`, `events`, `config`, routes; reads source only, cites file and line | JSON output not confirmed | EUPL-1.2, v0.31.0 (2026-12-02) |
| [magento2-phpstorm-plugin](https://github.com/magento/magento2-phpstorm-plugin) | Plugins, Web API, RequireJS, GraphQL, XML/JS references; has an MCP toolset | Needs a running JetBrains IDE | OSL-3.0 |
| [n98-magerun2](https://netz98.github.io/n98-magerun2/command-docs/development/dev-module-list) | Module list, observer list, route list, with `--format json` | Needs a bootstrappable Magento install | MIT, 10.2.0 (2026-12-02) |
| [bitExpert/phpstan-magento](https://github.com/bitExpert/phpstan-magento) | Teaches PHPStan about generated factories, proxies, extension attributes | No wiring export | MIT, v0.45.0 |
| [krejcif/magector](https://github.com/krejcif/magector) | Vector search over PHP, JS and the XML files | Vector index, not a graph | MIT |

No tool was found that writes `di.xml`, events and layout into a graph store with commit-pinned `file:line` evidence. Several cover most of the parsing.

### 2.3 Decision

1. **Do not start by writing parsers.** Spend a short spike on `mage-context` and `magento2-lsp` against one real module: inspect the JSON, check that every record carries file and line, and check licence fit. Outcome is one of: import its output as the wiring source, use it as a test oracle, or neither.
2. **Own the graph model and the evidence either way.** Whatever produces the facts, edges land in `kg_edges` with `path:line@commit` evidence, an area and a provenance tag, so the citation verifier and snapshots work unchanged.
3. **If the spike says "build"**, implement the extractor in section 5, driven by a reviewed `wiring_spec.yaml` from the Magento framework pack.

---

## 3. Corrections to the first plan

The first plan (XML parser, `.phtml` extractor, RequireJS resolver, merge into `kg_edges`, compile `customizations/`) has the right shape. Research changes these details:

| First plan | Correction | Source |
|---|---|---|
| Treat `.phtml` as a temporary `.php` file | Not needed. `tree-sitter-php` ships two grammars; the `php` grammar parses mixed files and returns the HTML as opaque `text` nodes. A second pass reads `x-magento-init` and `data-mage-init` out of those text nodes. | [tree-sitter-php](https://github.com/tree-sitter/tree-sitter-php) |
| Parse XML with `xml.etree` | `xml.etree` gives no line numbers. Use `lxml` (`sourceline`) or `tree-sitter-xml`, because every edge needs `file:line`. | [tree-sitter-xml](https://github.com/tree-sitter-grammars/tree-sitter-xml) |
| `FrontNameRoute --routes_to--> ControllerAction` and layout handle from the front name | The URL uses `frontName`; the **layout handle uses the route `id`**: `<routeId>_<controller>_<action>`, lower-cased. They can differ, and several modules can share one route id. | [Routing](https://developer.adobe.com/commerce/php/development/components/routing) |
| `PluginClass --intercepts--> TargetClass` | The edge must be **method-level**: `Plugin::beforeSave` → `Target::save`. The plugin method name is the prefix plus the target method with its first letter capitalised. Plugins declared on an interface or parent apply to implementations and subclasses. | [Plugins](https://developer.adobe.com/commerce/php/development/components/plugins) |
| One plugin edge per `<plugin>` tag | `name` is the merge key. The same name in another module or area can set `disabled="true"`. A plugin `type` can be a virtual type. | same |
| Regex for `requirejs-config.js` | The file is JavaScript, not JSON. Parse the `config` object literal with a JavaScript parser. `map` and `paths` aliases hide real paths. | [RequireJS](https://developer.adobe.com/commerce/frontend-core/javascript/requirejs) |
| Knockout template found from `data-bind` in HTML | The link starts in the JS component: `template: 'Vendor_Module/product/list'` becomes `Vendor_Module/template/product/list.html`, that is `view/<area>/web/template/product/list.html` (`/template` is inserted after the first segment, `.html` appended). | `Magento_Ui` `template/loader.js` in `magento/magento2` |
| `EventManager::dispatch()` → event node | Works for literal names. Many names are built at run time: `<_eventPrefix>_save_after` and eight sibling events in `AbstractModel`, `controller_action_predispatch_<fullActionName>`, `layout_render_before_<fullActionName>`. These need pattern edges from each model's `_eventPrefix`, tagged as inferred. | `AbstractModel.php`, `FrontController.php` in `magento/magento2` |
| Not in the plan | **Generated classes.** `FooFactory`, `Foo\Proxy`, `Foo\Interceptor`, `FooExtension`, `FooExtensionInterface` and others have no source file. Calls to them must resolve to `Foo`. | `Framework/Code/Generator.php` |
| Not in the plan | **Areas.** `etc/di.xml` is global; `etc/frontend`, `adminhtml`, `graphql`, `webapi_rest`, `webapi_soap`, `crontab` apply on top. Every wiring edge needs an area. | [di.xml](https://developer.adobe.com/commerce/php/development/build/dependency-injection-file) |
| Not in the plan | **More wiring files:** `webapi.xml`, `crontab.xml`, `schema.graphqls`, `communication.xml` / `queue_*.xml`, `extension_attributes.xml`, `acl.xml`, `ui_component/*.xml`, checkout `jsLayout`. | section 5 |
| Not in the plan | **Hyvä.** Hyvä storefronts drop RequireJS, Knockout and jQuery for Alpine.js and Tailwind, and keep layout XML, blocks, view models and `.phtml`. Detect it and skip the RequireJS, Knockout and LESS extractors for that theme. | [Hyvä technical vision](https://docs.hyva.io/welcome/technical-vision.html) |

---

## 4. Graph model

### 4.1 Node identity

Wiring refers to classes by FQCN, so PHP nodes are keyed by FQCN, not by file path.

| Node kind | `node_id` | Created by |
|---|---|---|
| `php_class`, `php_interface` | `php:Vendor\Module\Model\Foo` | PHP base layer |
| `php_method` | `php:Vendor\Module\Model\Foo::save` | PHP base layer |
| `php_generated` | `php:Vendor\Module\Model\FooFactory` (property `generated_from`) | Generated-class resolver |
| `php_external` | `php:Magento\Catalog\Model\Product` when the file is not in the repo | Any extractor that references it |
| `mg_virtual_type` | `mg:vtype:<name>` | `di.xml` |
| `mg_module` | `mg:module:Vendor_Module` | `registration.php`, `module.xml` |
| `mg_event` | `mg:event:<lowercased name>` | `events.xml`, dispatch sites |
| `mg_route` | `mg:route:<area>:<routeId>` (property `front_name`) | `routes.xml` |
| `mg_layout_handle` | `mg:handle:<area>:<handle>` | Layout XML |
| `mg_block` | `mg:block:<area>:<handle>:<block name>` | Layout XML |
| `mg_template` | `mg:tpl:Vendor_Module::path/file.phtml` | Layout XML, `.phtml` files |
| `js_module` | `js:Vendor_Module/js/view/x` | RequireJS resolver |
| `ko_template` | `ko:Vendor_Module/template/x.html` | JS components |
| `mg_webapi_route`, `mg_cron_job`, `mg_acl_resource`, `mg_queue_topic`, `mg_graphql_field`, `mg_ui_component` | `mg:<kind>:<natural key>` | Their files |
| `file` | `file:<repo path>` | Existing |

A class that is referenced but not present (core Magento, another vendor) becomes a `php_external` stub, so the edge is kept and visibly points outside the repository.

### 4.2 Edge kinds

| Edge | From → To | Declared in |
|---|---|---|
| `prefers` | interface or class → implementation | `di.xml` `<preference>`, one edge per area (`scope`); the winner is chosen by module load order from `config.php` (flag `effective_guess`) |
| `resolves_to` | interface → end of its preference chain | Resolution pass: A → B and B → C gives A → C, `INFERRED`, with the chain as a property |
| `plugin_before` / `plugin_after` / `plugin_around` | plugin method → target method | `di.xml` `<plugin>` + method names in the plugin class |
| `injects` | class → class, interface or virtual type | Constructor types, and `di.xml` `<argument xsi:type="object">` |
| `virtual_of` | virtual type → base class | `di.xml` `<virtualType>` |
| `generated_from` | generated class → source class | Naming rule |
| `observes` | observer class → event | `events.xml` |
| `dispatches` | method → event | PHP `dispatch('literal')`; pattern edges for `_eventPrefix` |
| `depends_on` | module → module | `module.xml` `<sequence>`, `composer.json` `require` |
| `routes_to` | route → controller class | `routes.xml` + `Controller/` directory convention |
| `uses_handle` | controller → layout handle | `routeId_controller_action` |
| `includes_handle` | layout handle → layout handle | `<update handle>` |
| `declares_block` | layout handle → block | `<block>`, `<referenceBlock>` |
| `block_class` | block → PHP class | `class=""` (default `Magento\Framework\View\Element\Template`) |
| `uses_template` | block → template | `template=""`, resolved by fallback |
| `view_model` | block → PHP class | `<argument xsi:type="object">` |
| `calls_block_method` | template → PHP method | `$block->method()` in `.phtml`, typed by the layout's block class |
| `initializes_js` | template or layout → JS module | `x-magento-init`, `data-mage-init`, `jsLayout` `component` items |
| `amd_requires` | JS module → JS module | `define([...])`, `require([...])` |
| `mixin_of` | mixin JS module → target JS module | `requirejs-config.js` `config.mixins` |
| `renders_template` | JS module → Knockout template | `defaults.template` |
| `imports_style` | LESS file → LESS file | `@import`, `//@magento_import` |
| `exposes` | Web API route → service interface method | `webapi.xml` |
| `requires_acl` | route, Web API route or controller → ACL resource | `webapi.xml`, `ADMIN_RESOURCE`, `system.xml` |
| `runs` | cron job → class method | `crontab.xml` |
| `handles` | queue topic or consumer → class method | `communication.xml`, `queue_consumer.xml` |
| `resolves` | GraphQL field → resolver class | `schema.graphqls` `@resolver` |
| `opens_page` / `uses_section` / `uses_action_group` / `uses_data` | MFTF test → page, section, action group, data entity | `Test/Mftf/**` (`{{Page.url}}`, `{{Section.element}}`, `ref=`, `createData`) |
| `tests_module` | MFTF test → module | folder of the `Test/Mftf` tree; the test's `<testCaseId>` is stored as a `test_case` fact and links a requirement to the test |
| `references` / `subscribes_to` / `implemented_by` / `rendered_by` | table → table, view → table, indexer or view → class, widget → block | `db_schema.xml`, `mview.xml`, `indexer.xml`, `widget.xml` |

### 4.3 Schema changes this needs

`kg_edges` today has the key `(project_id, snapshot_id, src_node_id, dst_node_id, edge_kind)` and no property column. Magento wiring needs:

| Change | Why |
|---|---|
| Add `scope TEXT NOT NULL DEFAULT 'global'` to `kg_edges` and include it in the primary key | The same preference or plugin can be declared differently per area |
| Add `properties JSONB` to `kg_edges` | `plugin name`, `sortOrder`, `disabled`, declaring module, `effective` flag, declared-in span |
| Add provenance value `ORACLE_CONFIRMED` | An edge checked against compiled metadata or a CLI oracle is stronger than `EXTRACTED` from one file |
| Add the node kinds above | `node_kind` is free text today; document the list |

---

## 5. Extractors

All extractors are deterministic. None calls an LLM. Each emits edges with `evidence_span = path:line@commit`.

### Step 0 — PHP base layer (blocks everything else)

Parser: `tree-sitter-php` (`php` grammar, MIT). Output per file:

- namespace, class / interface / trait, `extends`, `implements`, `use` aliases resolved to FQCN;
- methods with visibility, `final`, `static` (needed for the plugin limits below);
- constructor parameter types → `injects` edges. Constructor injection makes most Magento calls typeable: a call `$this->orderRepository->save()` resolves through the property's constructor type;
- `protected $_eventPrefix`, `ADMIN_RESOURCE` constants, literal `dispatch('...')` calls;
- FQCN ↔ file mapping from `composer.json` PSR-4 `autoload` and `registration.php`.

Either finish the Graphify adapter so `graph.json` is really loaded for the other languages, or remove the `graphify:` label. For PHP in a Magento project this layer replaces both the regex analyzer and Graphify, because neither gives FQCN identity.

### Wiring extractors

| # | Input | Reads | Emits | Traps |
|---|---|---|---|---|
| 1 | `registration.php`, `etc/module.xml`, `composer.json` | Module name, `<sequence>`, `require` | `mg_module`, `depends_on` | `app/etc/config.php` (enabled list and order) exists only in a full project, not in a module repo |
| 2 | `etc/di.xml`, `etc/<area>/di.xml` | `preference`, `type/plugin`, `virtualType`, `argument xsi:type="object"` | `prefers`, `plugin_*`, `virtual_of`, `injects` | Merge by plugin `name`; `disabled` from another module; virtual-type plugin classes; type names that are interfaces or parents; `Foo\Proxy` arguments |
| 3 | `etc/events.xml`, `etc/<area>/events.xml` + PHP dispatch sites | `event/observer` (`instance`, `disabled`) | `observes`, `dispatches` | Names are lower-cased at dispatch; dynamic names need pattern edges |
| 4 | `etc/frontend/routes.xml`, `etc/adminhtml/routes.xml` + `Controller/` tree | `route id`, `frontName`, `module` (`before` / `after`) | `mg_route`, `routes_to`, `uses_handle` | Admin controllers live under `Controller/Adminhtml`; reserved-word actions get an `Action` suffix (`List` → `ListAction`); several modules can share a front name |
| 5 | `view/<area>/layout/*.xml`, theme `Vendor_Module/layout/` | `block`, `referenceBlock`, `container`, `move`, `update`, `argument` | handles, blocks, `block_class`, `uses_template`, `view_model`, `includes_handle`, `initializes_js` (from `jsLayout`) | A theme can remove, move or re-template any block; `override/` folders replace instead of merge |
| 6 | `view/<area>/templates/**/*.phtml` | `$block->x()`, `$viewModel` use, `x-magento-init`, `data-mage-init`, inline `require([...])` | `calls_block_method`, `initializes_js` | One template can serve several blocks; init JSON is often built from PHP, so some values are not static; `$this` forwards to the block |
| 7 | `requirejs-config.js` (module and theme), `view/<area>/web/js/**/*.js` | `map`, `paths`, `shim`, `deps`, `config.mixins`; `define([...])`; `defaults.template` | `js_module`, `amd_requires`, `mixin_of`, `renders_template` | Aliases; merge order across library, modules and themes; skip when the theme is Hyvä |
| 8 | `view/<area>/ui_component/*.xml` | component names, `dataProvider` class, `component` items | `mg_ui_component`, `injects`, `initializes_js` | Same-named files from several modules merge |
| 9 | `web/css/source/*.less` | `@import`, `//@magento_import` | `imports_style` | `@magento_import` expands by globbing every module and theme; one file does not show the graph |
| 10 | `webapi.xml`, `crontab.xml`, `acl.xml`, `schema.graphqls`, `communication.xml`, `queue_*.xml`, `extension_attributes.xml` | routes, jobs, resources, resolvers, handlers, attributes | `exposes`, `requires_acl`, `runs`, `resolves`, `handles`, `generated_from` | `indexer.xml`, `mview.xml`, `widget.xml`, `email_templates.xml`, `db_schema.xml` were **not researched** |

### Resolution passes (run after the extractors)

1. **Class hierarchy** — so a plugin on an interface or parent attaches to each implementation's method.
2. **Plugin method pairing** — for each `<plugin>`, list the plugin class's public `before*` / `after*` / `around*` methods and pair each with the target method. Drop pairs the framework cannot intercept: final classes and methods, non-public or static methods, `__construct`, `__destruct`, virtual types, classes implementing `NoninterceptableInterface`.
3. **Generated classes** — map suffix names (`Factory`, `\Proxy`, `\Interceptor`, `Extension`, `ExtensionInterface`, `Repository`, `SearchResults`, ...) to their source class.
4. **Theme chain** — from `theme.xml` `<parent>`; detect Hyvä when the chain contains a `Hyva/` theme or `hyva-themes/*` packages are required.
5. **Template and static-file fallback** — theme module folder, ancestor themes, `view/<area>`, then `view/base`.
6. **RequireJS aliases** — apply `map` and `paths` before resolving a module id to a file.

### Declared versus effective

Two different questions get two different answers:

- **Declared** edges say "this file declares this wiring". They come from one file and line and are `EXTRACTED`.
- **Effective** wiring says "this is what runs in area X". It depends on module load order, area layering, `disabled` flags, theme fallback and enabled modules. It is computed, stored with `properties.effective = true`, and tagged `INFERRED` until an oracle confirms it.

Adobe's documentation does not state which module wins a conflicting `preference`; "later in module load order wins" is an assumption until checked against compiled metadata. A module-only repository has no `app/etc/config.php`, so only declared wiring can be produced for it.

---

## 6. Validation

A static extractor for a framework with this much merging will be wrong in places. Checks, strongest first:

| Oracle | Gives | Needs |
|---|---|---|
| `generated/metadata/<area>.php` | Effective `arguments`, `preferences`, `instanceTypes` per area, as plain PHP arrays | `setup:di:compile` on an install. File names of the plugin lists contain a pipe character, which breaks on Windows (third-party report) |
| `generated/metadata/*plugin-list.php` | Merged plugin declarations, inherited lists per type, method-level lookup | same; exact file names **unverified** |
| `bin/magento dev:di:info <class> [area]` | Preference, constructor parameters, plugins for one class | A bootstrapped install |
| `n98-magerun2 dev:module:observer:list`, `route:list` with `--format json` | Observers per event and area; routes | A bootstrapped install |
| `mage-context` / `magento2-lsp` output | An independent static reading of the same files | Nothing but the source |
| Fixture module | Hand-written module with one of every construct and a known expected edge list | Nothing |

Acceptance for the extractor:

- Every edge has a `path:line@commit` span that the citation verifier accepts.
- On the fixture module, the edge list equals the expected list exactly.
- On one real project with an install available: declared preferences, plugins and observers match the oracle for at least the agreed share; every mismatch is explained or filed.
- Edges confirmed by an oracle are promoted to `ORACLE_CONFIRMED`.
- Golden questions that need wiring ("which plugins run on `ProductRepository::save` in the frontend?", "which observers fire on `sales_order_place_after`?") are added to `qa_kb.py eval` with gold spans in the XML files.

---

## 7. What agents and the wiki get

- **`graph` tool operations** to add: `plugins_for` (class or method, by area), `preference_for`, `observers_for` (event), `route_trace` (URL → controller → handle → blocks → templates → JS), `template_chain` (template → overriding themes), `mixins_for` (JS module).
- **`knowledge/<project>/customizations/`** compiled from the graph by code, as tables, one row per wiring item with its span:
  - `overrides.md` — preferences and virtual types;
  - `plugins.md` — by target class and method, with sort order, area and `disabled`;
  - `observers.md` — by event;
  - `routes_and_layout.md` — route → controller → handle → blocks → templates;
  - `frontend.md` — mixins, `x-magento-init` components, theme overrides.
  An LLM writes only the short introduction of each page; the tables are generated and need no verification beyond the spans.
- **Conformance** uses `rules.yaml` from the Magento framework pack (document 04). Rules are taken from Adobe's documentation and the official coding standard, each with its stored source; none is asserted here from memory.

---

## 8. Build order

1. **PHP base layer** with FQCN identity; fix or relabel the Graphify adapter. *Check:* a Magento module's classes, methods, `extends` and constructor types appear in `kg_nodes` / `kg_edges`.
2. **Spike** on `mage-context` and `magento2-lsp` (section 2.3). *Check:* a written decision: import, oracle or neither.
3. **Schema changes** (section 4.3) and the fixture module with its expected edge list.
4. **Module, `di.xml` and `events.xml` extractors** plus the hierarchy, plugin-pairing and generated-class passes. *Check:* fixture passes; `plugins_for` and `observers_for` answer with spans.
5. **Routes, layout XML and `.phtml`.** *Check:* `route_trace` returns one connected path for a fixture route.
6. **Frontend**: RequireJS, mixins, Knockout templates, UI components, `jsLayout`; skipped for Hyvä themes. *Check:* `mixins_for` on a fixture component.
7. **Remaining files** (extractor 10) and LESS.
8. **Oracle comparison** on a real install, then `customizations/` compilation and golden questions.

Each step ships with its tests before the next starts.

---

## 9. Not verified

- Which module wins a conflicting `preference`, and how preference chains interact with plugins.
- Exact file names under `generated/metadata` and the default path of generated code.
- Whether a class with any final public method can be intercepted (a third-party claim).
- `indexer.xml`, `mview.xml`, `widget.xml`, `email_templates.xml`, `db_schema.xml`, and the `config.xml` side of `system.xml`.
- The JSON shapes of `mage-context`, and the response format of `magento2-lsp` MCP tools.
- Hyvä Checkout and third-party extensions that still ship RequireJS inside a Hyvä storefront.
- Layout file collection order: two Adobe pages disagree on whether theme or module files load first.
- That `language.phtml=php` in `.graphifyrc` works as the source suggests.
- Nothing in this document was executed.

## 10. Sources

- Adobe Commerce developer documentation: [dependency injection file](https://developer.adobe.com/commerce/php/development/build/dependency-injection-file), [plugins](https://developer.adobe.com/commerce/php/development/components/plugins), [proxies](https://developer.adobe.com/commerce/php/development/components/proxies), [events and observers](https://developer.adobe.com/commerce/php/development/components/events-and-observers/), [routing](https://developer.adobe.com/commerce/php/development/components/routing), [component load order](https://developer.adobe.com/commerce/php/development/build/component-load-order), [layout XML instructions](https://developer.adobe.com/commerce/frontend-core/guide/layouts/xml-instructions), [theme inheritance](https://developer.adobe.com/commerce/frontend-core/guide/themes/inheritance), [JavaScript init](https://developer.adobe.com/commerce/frontend-core/javascript/init), [RequireJS](https://developer.adobe.com/commerce/frontend-core/javascript/requirejs), [mixins](https://developer.adobe.com/commerce/frontend-core/javascript/mixins), [UI component XML](https://developer.adobe.com/commerce/frontend-core/ui-components/concepts/xml-declaration), [CSS preprocessing](https://developer.adobe.com/commerce/frontend-core/guide/css/preprocess), [web API services](https://developer.adobe.com/commerce/php/development/components/web-api/services), [GraphQL resolvers](https://developer.adobe.com/commerce/webapi/graphql/develop/resolvers), [message queue configuration](https://developer.adobe.com/commerce/php/development/components/message-queues/configuration)
- `magento/magento2` (`2.4-develop`) source files: `Framework/Code/Generator.php`, `Framework/Interception/PluginListGenerator.php`, `Framework/Model/AbstractModel.php`, `Framework/App/FrontController.php`, `Framework/App/Router/ActionList.php`, `Framework/Module/ModuleList/Loader.php`, `Framework/View/Design/Fallback/RulePool.php`, `Magento_Ui` `template/loader.js`, `Developer/Console/Command/DiInfoCommand.php`
- Graphify `v8`: [repository](https://github.com/Graphify-Labs/graphify/tree/v8), `detect.py`, `extract.py`, `rcfile.py`, `ids.py`, `ARCHITECTURE.md`, and the issues linked above
- Hyvä: [technical vision](https://docs.hyva.io/welcome/technical-vision.html), [base layout resets](https://docs.hyva.io/hyva-themes/advanced-topics/generated-base-layout-resets.html), [compatibility modules](https://docs.hyva.io/hyva-themes/compatibility-modules/technical-deep-dive.html)
- Tools: linked in section 2.2
