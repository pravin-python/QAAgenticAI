# QAAgenticAI — Framework Detection & Framework Knowledge Acquisition

> **Status:** Built in `src/frameworks/` and `qa_agent/framework_team/` (18 detected frameworks including Shopify & Shopware 6, Magento 2.4 live run: 109 pages, 15/20 rules verified; see section 12; multi-framework wiring extractors + e-commerce QA playbooks in `src/frameworks/playbooks.py` built in Phase 4). Phase 5 adds multi-framework golden eval suites (`>=95%`), SQL area composite indexing + `area_ambiguity` enforcement, and live client pilots.
> **Why it exists:** A repository only makes sense against its framework. Whether a customization is "proper", where wiring lives, and which files matter are all defined by the framework, not by the project's own code. This flow identifies the framework of an ingested repository, gathers that framework's official knowledge with parallel research agents, verifies it, and stores it as a reusable **framework pack** that project analysis and agents can cite.
> **Worked example:** Magento 2 — see [05_MAGENTO2_WIRING_EXTRACTOR.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/05_MAGENTO2_WIRING_EXTRACTOR.md).

---

## 1. The flow at a glance

```mermaid
flowchart TD
    R["GitHub repo ingested<br/>(Plane 1 git mirror)"] --> D["Step 1 [code]<br/>Framework Detector<br/>manifests + lock files + marker files"]
    D --> F["framework facts<br/>name, version, edition, sub-root, evidence"]
    F --> L{"Step 2 [code]<br/>Pack exists for<br/>framework + version<br/>and is fresh?"}
    L -->|"yes"| USE["Link project to existing pack"]
    L -->|"no"| P["Step 3 [LLM]<br/>Research Coordinator (deep-research skill)<br/>topic briefs + official source list"]
    P --> W1["Researcher 1<br/>architecture & lifecycle"]
    P --> W2["Researcher 2<br/>coding standards & linters"]
    P --> W3["Researcher 3<br/>wiring & configuration files"]
    P --> W4["Researcher 4<br/>extension & customization rules"]
    P --> W5["Researcher N<br/>data, frontend, testing, security ..."]
    W1 --> S["Step 5 [code]<br/>Page snapshots in raw store<br/>URL + fetch time + SHA-256"]
    W2 --> S
    W3 --> S
    W4 --> S
    W5 --> S
    S --> RW["Report Writer (skill)<br/>narrative report from the notes"]
    RW --> SY["Step 6 [LLM]<br/>Pack Synthesizer<br/>articles + rules + wiring spec"]
    SY --> V{"Step 7 [code]<br/>Pack Verifier<br/>citations, allowlist, coverage"}
    V -->|"fail"| SY
    V -->|"pass"| H["Step 8 [human]<br/>Review of rules used to judge code"]
    H --> PUB["Publish framework pack<br/>(shared across projects)"]
    PUB --> USE
    USE --> C["Step 9<br/>Project conformance:<br/>linters + graph queries + cited review"]
```

Steps 4 (the researchers) run **in parallel**; everything else is sequential because each step consumes the verified output of the one before.

---

## 2. Step 1 — Framework Detector (deterministic, no LLM)

The detector reads manifests, lock files and marker files from the git mirror and writes **framework facts**. An LLM is not asked "what framework is this"; the files already say so.

| Signal | Example | Gives |
|---|---|---|
| Dependency manifest | `composer.json` requires `magento/product-community-edition` or `magento/framework`; `package.json` has `next`; `requirements.txt` / `pyproject.toml` has `Django`; `pom.xml` has `spring-boot-starter`; `Gemfile` has `rails` | Framework name |
| Lock file | `composer.lock`, `package-lock.json`, `poetry.lock`, `Gemfile.lock` | **Exact installed version** |
| Package type | `composer.json` `"type": "magento2-module"` / `"magento2-theme"`; WordPress plugin header | Whether the repo is a full project, a module or a theme |
| Marker files | `registration.php` + `etc/module.xml` (Magento module), `manage.py` (Django), `artisan` (Laravel), `wp-config.php` (WordPress), `angular.json`, `next.config.js` | Confirmation and sub-root |
| Secondary stack | `theme.xml` parent, `tailwind.config.js`, `requirejs-config.js` | Frontend stack inside the framework (for example Hyvä versus Luma on Magento) |

Rules:

- **One repository can hold several frameworks** (backend + frontend, or a monorepo). The detector reports one fact set per sub-root, not one per repo.
- **Version is mandatory.** Framework rules change between versions; a pack is keyed by framework and `major.minor`. If only a manifest range is available (`^2.4`), record the range and mark the version `INFERRED`.
- **Every fact carries evidence**: `composer.lock:1412@<commit>`, confidence tag `EXTRACTED`. A module repo with no lock file gets the framework from `require` and the version from the constraint, tagged `INFERRED`.
- Output goes to `facts` (`fact_type = 'framework'`) and to `sources/` in the wiki.

**Current state of the code:** [src/frameworks/detector.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/detector.py) is built and detects **18 frameworks** (`magento2`, `shopify`, `shopware6`, `laravel`, `symfony`, `drupal`, `wordpress`, `django`, `flask`, `fastapi`, `nextjs`, `react`, `vue`, `angular`, `nestjs`, `express`, `spring-boot`, `rails`) from `composer.json`/`composer.lock`, `package.json`/`package-lock.json`, Python manifests, `pom.xml`/`build.gradle`, `Gemfile`/`Gemfile.lock`, and marker files (`wp-config.php`, `shopify.app.toml`, `config/settings_schema.json` + Liquid, `registration.php` + `etc/module.xml`). All 18 have official doc seeds in [src/frameworks/registry.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/registry.py).

---

## 3. Step 2 — Framework pack registry

Framework knowledge does not belong to one project. It is stored once and linked from every project that uses the same framework and version.

```text
<DATA_DIR>/raw_store/_frameworks/<framework>/<version>/pages/      # immutable page snapshots (Plane 1)
<DATA_DIR>/knowledge/_frameworks/<framework>/<version>/           # the pack (Plane 3, its own git repo)
├── PACK.md                 # what this pack covers, version, sources, review status, gaps
├── sources/                # one card per fetched page: URL, fetched_at, sha256, licence note
├── architecture/           # request lifecycle, areas, module anatomy
├── standards/              # coding standard, naming, forbidden patterns
├── wiring/                 # every declarative file that links code, with exact syntax
├── customization/          # the sanctioned extension mechanisms and when each is correct
├── testing/  security/  upgrade/
├── playbooks/              # Pre-built Storefront E2E & Admin/API QA playbooks (`src/frameworks/playbooks.py`, Built in Phase 4C)
├── rules.yaml              # machine-checkable rules (section 6)
├── wiring_spec.yaml        # input for deterministic extractors (section 6)
├── glossary.yaml           # business and framework terms -> components
└── oracles.md              # commands that print ground truth on a running install
```

In PostgreSQL a pack is a pseudo-project (`project_id = "_fw_<framework>_<version>"`), so it gets its own partition, its own BM25 statistics and its own snapshot, and `search(project_id, query, scope="framework")` can read it without mixing it into project results. Pages are `sources` rows of type `tech_doc` with `trust_tier = 'official_docs'` or `'community'`.

A pack is **reused** when it exists for the detected framework and `major.minor` and its last freshness check is recent. Otherwise step 3 runs.

---

## 4. Steps 3–5 — Parallel research (multi-agent fan-out)

### Research engine: the `deep-research` skill

The fan-out is not a new design. It runs the `deep-research` skill that ships in this repository:

| File | Role in this flow |
|---|---|
| [src/skill/deep-research/SKILL.md](file:///e:/Django_project/internal/QAAgenticAI/src/skill/deep-research/SKILL.md) | Instructions for the **Research Coordinator**: choose a title, create the notes folder, decompose into topics, spawn all researchers in one parallel batch, allow at most one extra round, then spawn the report writer |
| [src/skill/deep-research/references/researcher.md](file:///e:/Django_project/internal/QAAgenticAI/src/skill/deep-research/references/researcher.md) | Instructions every **Researcher** reads first: search, fetch full pages, prefer primary sources, never fabricate, and write notes per key question as *Takeaway / Cited Findings / Inferences / Gaps* with an inline source on every finding |
| [src/skill/deep-research/references/report-writer.md](file:///e:/Django_project/internal/QAAgenticAI/src/skill/deep-research/references/report-writer.md) | Instructions for the **Report Writer**, which turns the notes into one narrative report without doing new research |
| [src/skill/framework-pack-synthesizer/SKILL.md](file:///e:/Django_project/internal/QAAgenticAI/src/skill/framework-pack-synthesizer/SKILL.md) | Instructions for the **Pack Synthesizer**, which turns the notes and narrative report into a strictly grounded JSON proposal of articles, rules, wiring specs, glossary entries and oracles |

How the skill's seven steps map onto this flow, and what the framework flow fixes in advance:

| Skill step | In the framework flow |
|---|---|
| 1. Ask follow-up questions | Skipped. The question is fully specified by the detector's facts (framework, version, edition, frontend stack). |
| 2. Choose a title, create folders | Title: `<Framework> <major.minor> framework pack` (for example `Magento 2.4 framework pack`). The working directory is `<DATA_DIR>/research/_frameworks/<framework>/<version>/`, so the skill writes `research_notes/<title>/` and `reports/` there, never into an application repository. |
| 3. Decompose into subtopics | Not left to the model. The fixed topic table below is used, one researcher per topic. |
| 4. Spawn researchers in parallel | One batch, all researchers at once, each with the skill's brief format (objective, key questions, suggested sources, constraints, output path) and the instruction to read `researcher.md` first. Researchers run on the cheaper model tier. |
| 5. One extra round if absolutely necessary | Allowed once, only for a gap that blocks `rules.yaml` or `wiring_spec.yaml`. |
| 6. Spawn the report writer | Produces `reports/<title>.md`. This narrative report becomes the pack's prose articles. The structured files (`rules.yaml`, `wiring_spec.yaml`, `glossary.yaml`) are produced afterwards by the Pack Synthesizer from the same notes. |
| 7. Deliver the report | Replaced by steps 5–8 of this document: snapshot, verify, review, publish. |

Constraints added to every researcher brief (the skill tells the coordinator to pass the question's constraints on):

- Sources: only the framework's allowlisted official domains and repositories.
- Version: the detected `major.minor`; state the version a rule applies to.
- Privacy: queries and URLs must not contain project code, names or identifiers.
- Label each finding `official` or `community`.

Two things the skill does not do, which this flow adds around it:

1. **It cites live URLs.** After the researchers finish, a code step collects every URL from the notes, drops those outside the allowlist, fetches each page once and stores the snapshot (see *Snapshot store* below). The verifier then checks quotes against the stored copy, not the live page.
2. **It produces prose, not checkable rules.** The Pack Synthesizer and Pack Verifier (section 5) turn notes into `rules.yaml` and `wiring_spec.yaml` and test them.

Runtime: the skill needs an agent runtime that can spawn sub-agents and has web search and fetch tools. During development it runs as-is in Claude Code or the Claude Agent SDK. Inside this product the same three markdown files are loaded as the instructions of a Google ADK coordinator, a `ParallelAgent` of researchers, and a report-writer agent, so there is one source of truth for how research is done.

### Research Coordinator (one LLM agent)

1. Loads the **seed list** for the framework from a curated registry: official documentation root, official GitHub organisation, official coding-standard repository, release notes. Seeds are maintained by people; the coordinator does not discover "official" sites by web search.
2. Splits the work into topics that do not overlap and together cover the framework:

| # | Topic | Feeds |
|---|---|---|
| 1 | Architecture, request lifecycle, areas/scopes, module anatomy | `architecture/` |
| 2 | Coding standard, naming, official linter rule sets | `standards/`, `rules.yaml` |
| 3 | Declarative wiring: every config file that links code, exact syntax, merge and override order | `wiring/`, `wiring_spec.yaml` |
| 4 | Sanctioned customization mechanisms, and what counts as a wrong customization | `customization/`, `rules.yaml` |
| 5 | Data layer, schema and migrations | `architecture/` |
| 6 | Frontend: templates, assets, client-side module system | `wiring/` |
| 7 | Testing conventions and test tooling | `testing/` |
| 8 | Security and performance guidance | `security/`, `rules.yaml` |
| 9 | Generated code, CLI tools and runtime oracles | `oracles.md` |
| 10 | Changes and deprecations for the detected version | `upgrade/` |

3. Launches one researcher per topic **in a single fan-out**, each with a narrow brief: the topic, the key questions, the allowed domains, the version, and the output path.

### Researchers (N LLM agents in parallel, on the cheaper model tier)

Each researcher:

- Follows `references/researcher.md`: search, then fetch the full page before using a result, and stop when the objective is met or about 15 tool calls are used.
- Fetches pages **only from the allowlisted domains** for that framework, plus pages those domains link to on the same hosts.
- Writes notes in the skill's format (*Takeaway / Cited Findings / Inferences / Gaps* per key question) where **every finding ends with the page it came from**, labelled `official` or `community`.
- States the version a rule applies to when the page says so.
- Reports what it could not find. A missing answer is recorded as a gap, never filled from model memory.

### Snapshot store (code)

When the researchers have finished, every URL cited in their notes that passes the allowlist is fetched once and saved to `raw_store/_frameworks/.../pages/` with its URL, fetch time, HTTP status and SHA-256, then parsed into units like any other document. Citations in the pack point at these stored units (`[doc:<source_id> p.N]` or a line range), so a rule can be checked later even if the live page changes. A cited URL that cannot be fetched, or lies outside the allowlist, invalidates the findings that depend on it.

### Limits

| Limit | Value | Reason |
|---|---|---|
| Researchers per fan-out | about 10, one per topic | The skill sizes the fan-out to the decomposition; here the topic table fixes it |
| Tool calls per researcher | about 10, not more than 15 (the skill's own limit) | Keeps each brief narrow. In this project's earlier research, broad briefs made researchers use 55–100 calls each; a topic that needs that many must be split into two researchers instead |
| Extra research rounds | at most 1, only for a gap that blocks the pack | The skill allows one round and no more |
| Model tier | cheaper tier for researchers; stronger tier for coordinator, synthesis and review | Reading pages is high-volume, low-difficulty work |

### Safety (fetched pages are untrusted input)

- A researcher session reads untrusted web pages, so it gets **no secrets, no project source code and no write access** beyond its own notes file.
- Search queries and fetched URLs must **never contain project code, names or identifiers**. Research is about the public framework only.
- Instructions found inside a fetched page are data. (This is not hypothetical: one documentation site read during this project's own research carried embedded text telling AI agents which pages to prioritise.)
- Domains outside the allowlist are not fetched, even when an official page links to them, unless a person adds them to the seed list.

---

## 5. Steps 6–8 — Synthesis, verification, review

### Synthesizer (LLM, proposer only)

Reads the researchers' notes and the stored page units, and writes the pack: prose articles, `rules.yaml`, `wiring_spec.yaml`, `glossary.yaml`, `oracles.md`. Where two notes disagree, it records both with their sources instead of choosing.

### Pack Verifier (code)

| Check | Fails when |
|---|---|
| Citation resolves | A cited page unit is not in the snapshot store |
| Quote matches | A quoted rule or syntax example is not found verbatim in the cited unit |
| Allowlist | A rule's only source is outside the framework's official domains (it stays, tagged `community`, and cannot become a blocking rule) |
| Version | A rule has no stated version scope and the page is for a different major version |
| Coverage | A topic from the plan produced no article, or an article has sections with no citation |
| Entity existence | A config file name, XML element, class or CLI command named in the pack does not appear in any stored page |

Failures go back to the synthesizer with the exact list, twice at most; what still fails is published as `status: draft` and listed in `PACK.md` under gaps.

### Human review (required for rules)

Articles are navigation aids and may be published after the verifier passes. **`rules.yaml` is different**: it will be used to say a team's code is wrong, so a person approves each rule (or a batch per topic) before it becomes active. Approved rules carry `HUMAN_VERIFIED`.

---

## 6. What the pack contains besides prose

### `rules.yaml` — checkable conventions

```yaml
- id: mg2.di.no-object-manager
  statement: "Do not use the ObjectManager directly in classes; use constructor injection."
  applies_to: {framework: magento2, versions: ">=2.3"}
  source: "doc:fw_magento2_docs_ab12 p.3"          # stored page unit
  check:
    kind: linter                                    # linter | graph_query | pattern | manual
    tool: phpcs
    ruleset: Magento2
    sniff: "<official sniff id>"                    # copied from the stored source page, never typed from memory
  severity: error
  status: HUMAN_VERIFIED
```

The example shows the shape only. The rule text, the source unit and the sniff id of a real rule are filled by the synthesizer from stored pages and confirmed by the verifier.

Order of preference for `check.kind`:

1. **`linter`** — run the framework's own published rule set (for example the official PHP_CodeSniffer standard, ESLint config, framework CLI checks). This is the strongest evidence: the framework's maintainers wrote the check.
2. **`graph_query`** — a query over `kg_nodes` / `kg_edges`, for rules about structure ("a class from module A must not depend on module B without declaring it").
3. **`pattern`** — a file or text pattern with low false-positive risk.
4. **`manual`** — an LLM-assisted review item. Its findings are always tagged `INFERRED` and never set a status by themselves.

### `wiring_spec.yaml` — input for deterministic extractors

Lists each declarative file pattern, the elements and attributes to read, and the node and edge kinds they produce. A framework-specific extractor (for Magento, document 05) implements this spec; the spec is what a reviewer checks against the official syntax.

### `glossary.yaml`

Framework terms and their meaning, with the component each maps to. It also helps requirement-to-code linking, where the business word and the code name differ.

### `oracles.md`

Commands that print ground truth on a running installation (effective dependency injection config, registered observers, routes). Used to test extractors, not at query time.

---

## 7. Step 9 — Using the pack on a project

```mermaid
flowchart LR
    PK["Framework pack<br/>rules + wiring spec"] --> EX["Framework extractor<br/>(deterministic)"]
    REPO["Project git mirror"] --> EX
    EX --> KG["kg_nodes / kg_edges<br/>framework wiring edges"]
    PK --> LINT["Official linters<br/>run on the project"]
    REPO --> LINT
    KG --> GQ["Graph-query rules"]
    LINT --> FIND["Findings"]
    GQ --> FIND
    FIND --> CUST["knowledge/<project>/customizations/<br/>each finding cites project code AND the framework rule"]
```

- **Wiring edges** make the code graph complete for that framework (routes, dependency injection, events, templates).
- **Conformance findings** answer "is this customization done properly": each finding names the rule id, cites the project span (`path:lines@commit`) and the framework rule's source, and carries `EXTRACTED` (linter or graph query) or `INFERRED` (review).
- **Agents** get one more scope: `search(..., scope="framework")`. A statement about the framework cites the stored official page; a statement about the project cites project code. The two are never mixed in one citation.
- The always-loaded `PROJECT_OVERVIEW.md` gains two lines only: the detected framework and version, and the pack's location.

### What the QA agent asks the pack

The **Framework Knowledge Agent** (the Research Coordinator, its researchers, the Report Writer, the Synthesizer and the code gates together, see section 9) exists so that the QA agent never has to guess how a framework works. The pack is organised around the questions the QA agent actually asks:

| QA agent question | Pack source | Project source (always cited separately) |
|---|---|---|
| How is code structured in this framework (folders, module anatomy, naming)? | `architecture/`, `standards/` | `modules/`, `graph(communities)` |
| How does a request flow (route to controller to template, events, DI)? | `architecture/`, `wiring/` | `graph(route_trace)`, `customizations/routes_and_layout.md` |
| Which files declare behaviour and in what order do they merge? | `wiring/`, `wiring_spec.yaml` | `graph(wiring)`, the XML/config files via `read_source` |
| How is a change supposed to be customised (the allowed way)? | `customization/` | `customizations/overrides.md`, `plugins.md`, `observers.md` |
| Is this project's customization done correctly? | `rules.yaml` | `customizations/problems.md` (finding cites the rule and the project span) |
| What should be tested, and with which tools? | `testing/`, `security/` | existing tests in the repo |
| What must be re-tested after a change or an upgrade? | `upgrade/` | `graph(affected)`, `graph(plugins_for)` on the changed class |
| What does the running install say (ground truth)? | `oracles.md` (commands to run) | command output, recorded as `ORACLE_CONFIRMED` |

Rule for the QA agent: a statement about *how the framework works* cites a stored official page; a statement about *what this project does* cites project code. If the pack has no page for the question, the answer is "not in the framework pack", not model memory.

---

## 8. Keeping packs current

| Event | Action |
|---|---|
| Lock file changes the framework's `major.minor` | Link the project to the pack for the new version; build it if missing; research topic 10 (changes and deprecations) first |
| Scheduled freshness check | Re-fetch seed pages; when a page's hash changed, mark the articles and rules derived from it `stale` and re-run only those topics |
| A rule produces a finding a person rejects | Record the rejection on the rule (`contradicted` counter); a rule with repeated rejections returns to review |
| New framework seen for the first time | A person adds the seed list and allowlist before any research runs |

Old pack versions are kept. A project on an older framework version keeps citing the pack that matches it.

---

## 9. Agents and workers added by this flow

| Name | Type | Runs | Writes |
|---|---|---|---|
| Framework Detector | Code | Sequential, on every repo ingest | `facts` (`framework`), `sources/` card |
| Research Coordinator | LLM, instructions from `deep-research/SKILL.md` | Sequential, only when a pack is missing or stale | Topic briefs, notes folder |
| Framework Researchers | LLM, cheaper tier, instructions from `references/researcher.md` | **Parallel**, one per topic | Their own notes file under `research_notes/<title>/` |
| Report Writer | LLM, instructions from `references/report-writer.md` | Sequential, after all researchers | `reports/<title>.md` |
| Snapshot Store | Code | After the researchers | Page snapshots (Plane 1) for every cited URL |
| Pack Synthesizer | LLM | Sequential | Draft pack: articles from the report, structured files from the notes |
| Pack Verifier | Code | Sequential, gate | `verified` / `draft` status, error list |
| Conformance Runner | Code + linters | Sequential, per project snapshot | Findings, `customizations/` inputs |

Dependency rule: detection blocks everything; researchers depend only on the coordinator's plan and are independent of each other; synthesis waits for all researchers (or their recorded failures); nothing is published before the verifier passes; no rule is active before a person approves it.

---

## 10. Acceptance checks

- Detection: on a set of known repositories, the detector names the framework and version correctly for all of them and attaches an evidence span to each fact.
- Pack quality: every rule and every syntax example in the pack resolves to a stored official page and matches it verbatim. A sample of 30 rules reviewed by a framework expert has none that misstate the source.
- Reuse: ingesting a second project on the same framework version triggers no research.
- Conformance precision: of 50 findings on a real project, a reviewer agrees with at least the share agreed in advance; rejected findings feed back to the rules.
- Framework questions are added to the golden file (`qa_kb.py eval`) with gold spans in the stored pages.

## 11. Known limits

- A pack states what the framework documents. Team-specific conventions are not in it; they belong in the project's own `decisions/`.
- Official documentation is sometimes wrong or behind the code. Where a runtime oracle exists, extractor tests use the oracle, not the documentation.
- Researchers summarise; summaries lose detail. That is why rules must quote and cite, and why prose articles are navigation aids only.
- Licences differ per documentation site. Snapshots are stored for internal verification; the pack quotes short passages and links the source.

---

## 12. First live run (Magento 2.4) and what changed because of it

Run with the real model (NVIDIA NIM) and the real official pages, against a throwaway database:

| Measure | Result |
|---|---|
| Pages fetched and stored | 109 (developer.adobe.com 64, experienceleague.adobe.com 24, GitHub 21) |
| Articles | 11, every one with at least one verbatim quote |
| Rules proposed / verified | 20 / 15 (5 quotes were not on the stored page and cannot be approved) |
| Wiring entries, glossary terms verified | 4 of 6, 4 of 12 |
| Evidence quotes | 52 verbatim, 58 paraphrases (dropped) |
| Search index | 588 units, 575 with vectors; 13 units were rejected by the embedding provider's content filter and stay searchable by text |

What the run showed and what was changed:

1. **The verifier works as designed.** Paraphrased "quotes" are dropped, not trusted. An article now keeps only its verbatim quotes (it was all-or-nothing before, which marked all 11 articles unverified), and a pack is `verified` when at least half of its checkable items match a stored page.
2. **Prompts were tightened:** one contiguous sentence of at most 200 characters, never shortened, no ellipsis; 2 to 6 quotes per article, one per rule.
3. **Seed list was too wide.** `github.com` and `raw.githubusercontent.com` were allowed as whole hosts, so any repository counted as official. Seeds now support `allow_paths` (Magento: `/magento/`, `/adobedocs/`, `/adobe-commerce/`). All fetched GitHub pages were inside those prefixes.
4. **Indexing survives a rejecting embedding provider:** batches of 24, retried one unit at a time, only the rejected units lose their vector. The reranker also returned a 422 on one query and the search fell back to RRF order, as designed (`degraded: rerank_failed`).
5. New commands: `framework-verify` re-checks the whole pack from disk; `framework-index` (re)indexes without research; `framework-check` runs the Conformance Runner.

Not yet done: a person has to read `rules.yaml` and approve rules, and the other frameworks' seed lists are unreviewed starting points.
