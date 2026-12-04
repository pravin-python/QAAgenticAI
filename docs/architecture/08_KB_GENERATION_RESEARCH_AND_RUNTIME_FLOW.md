# QAAgenticAI — End-to-End KB Generation, Research Scope & Agent Runtime Flow

> **Purpose:** Single end-to-end reference explaining:
> 1. **Knowledge Base generate kaise hoga** (complete 7-stage ingestion & compilation pipeline)
> 2. **KB generation time par kya-kya research hoga** (Framework Knowledge Agent 10-topic research + deterministic code/BRD/glossary discovery)
> 3. **Flow mein kya change hoga** (high-ROI upgrades: Business Glossary, `reconcile`, Snapshot-Pinned Query Cache, Adaptive `fast_model` Routing, auto `graph.html`, `ask_loop.py`)
> 4. **Agent kaise kaam karega** (runtime Q&A sequence from question to citation-verified answer or abstention)

---

## 1. Knowledge Base Generate Kaise Hoga (7-Stage Pipeline)

Every time you ingest a GitHub repository, BRD, or both (`ingest-repo`, `ingest-brd`, `ingest-project`, or incremental `sync-repo`), QAAgenticAI executes a strict deterministic-first pipeline across all 3 Tri-Store planes:

```mermaid
flowchart TD
    IN["Input: GitHub Repo URL/Path + BRD (PDF/DOCX/MD) + Optional Books"] --> S1

    subgraph S1["Stage 1 [Sequential · Deterministic] — Agent 1: Ingestion & Security"]
        G1["Clone/Sync Git Mirror (Plane 1: raw_store/<project>/git_mirror/)"]
        G2["Copy Immutable BRD + Compute SHA-256 Fingerprints"]
        G3["Secrets Quarantine Gate (block .env, keys, tokens)"]
    end

    S1 --> S2["Stage 2 [Deterministic] — Framework & Package Detector<br/>Reads composer.json/lock, requirements.txt, package.json, marker files<br/>Detects exact framework + major.minor (e.g., Django 4.2, Magento 2.4)"]

    S2 --> FWQ{"Fresh Verified Framework Pack<br/>exists for framework + major.minor?"}
    FWQ -->|"YES (Reuse · 0 LLM calls)"| LINK["Link Project -> _fw_<framework>_<ver>"]
    FWQ -->|"NO (Run On-Demand)"| FWR["Stage 3 [Parallel ADK Research]<br/>Framework Knowledge Agent<br/>10-Topic Official Docs Research -> Snapshot Store -><br/>Pack Synthesizer -> Verifier -> Human Rule Approval"]
    FWR --> LINK

    LINK --> P_CODE
    LINK --> P_BRD

    subgraph S4["Stage 4 [Parallel · Deterministic] — Deep Parsing"]
        P_CODE["Agent 3: Code & Wiring Analyst<br/>Python AST / tree-sitter-php / Framework Wiring<br/>(di.xml, plugins, observers, routes, layout, .phtml)<br/>Louvain Communities + body_sha256 / callers_sha256"]
        P_BRD["Agent 2: Document & BRD Analyst<br/>Docling / pypdf + 5 Per-Page Quality Gates<br/>PageIndex ToC Outline + Atomic REQ-* Extraction"]
    end

    P_CODE --> S5
    P_BRD --> S5

    subgraph S5["Stage 5 [Sequential] — Agent 4 Compiler <-> Agent 5 Verifier (Max 2 Retries)"]
        W1["Compile 14-Folder Git Wiki (PROJECT_OVERVIEW.md <=200 lines, INDEX.md,<br/>sources/, outline/, architecture/, modules/, workflows/, requirements/, customizations/)"]
        W2["Sync Project Business Glossary (glossary.md <-> business_glossary table)"]
        W3["Auto-Generate Interactive Visual Graph (data/wiki/<project>/graph.html)"]
        W4["ETF Entity-Existence Verification Gate (quarantine as draft if retry 2 fails)"]
    end

    S5 --> S6

    subgraph S6["Stage 6 [Atomic Publish] — Embeddings, Snapshot Flip & Conformance"]
        E1["Content-Hash Embedding Cache -> NVIDIA NIM 2048-d Vectors (422 bisect resilient)"]
        E2["Atomic PostgreSQL Transaction: Carry-Forward Untouched Sources + Flip active_snapshot_id"]
        E3["Auto-Invalidate Old Snapshot query_cache + Run Approved Framework Conformance Rules"]
        E4["Git Commit Wiki + Record Lifecycle Event & Suspect Trace Links"]
    end

    S6 --> S7["Stage 7 [Periodic Maintenance]<br/>qa_kb.py reconcile (verify HEAD vs Postgres vs INDEX.md & expire orphans)<br/>qa_kb.py sync-repo (Agent 6 hash-diff rebuild of only impacted modules)"]
```

### What Is Produced on Disk & in PostgreSQL

| Store | Artifacts Created Automatically |
|---|---|
| **Plane 1 (`data/raw/<project>/`)** | `git_mirror/` (commit-pinned Git mirror), `docs/` (immutable BRD copies), `_frameworks/<fw>/<ver>/pages/` (immutable official doc snapshots) |
| **Plane 2 (PostgreSQL 17)** | `projects`, `snapshots`, `sources`, `knowledge_units` (LIST-partitioned), `unit_embeddings` (`pgvector halfvec` + content-hash cache), `kg_nodes`, `kg_edges`, `outline_nodes`, `requirements`, `facts`, `trace_links`, `business_glossary` *(Phase 5F)*, `query_cache` *(Phase 5F)* |
| **Plane 3 (`data/wiki/<project>/`)** | `PROJECT_OVERVIEW.md`, `INDEX.md`, `schema.md`, `log.md`, `glossary.md` *(Phase 5F)*, `graph.html` *(Built)*, `sources/`, `outline/`, `architecture/`, `modules/`, `workflows/`, `customizations/`, `requirements/`, `concepts/`, `tasks/`, `decisions/`, `lessons/` |

---

## 2. KB Generation Time Par Kya-Kya Research Hota Hai?

During KB creation, **two distinct layers of discovery/research** run — one **public framework research layer** (reusable across all projects) and one **private project analysis layer** (strictly local, zero project code ever leaves to web search):

### A. Public Framework Research (Only When Pack Is Missing or Stale)

Triggered via `qa_kb.py framework-research --framework <name> --version <major.minor>` (using `qa_agent/framework_team/` + `src/skill/deep-research`).
- **Privacy Guarantee:** Researchers NEVER see your private project code, repo name, or identifiers.
- **Official Allowlist Guarantee:** Researchers NEVER discover "official" sites via open web search — they fetch ONLY from human-curated seed domains (e.g., `developer.adobe.com`, `experienceleague.adobe.com`, `github.com/magento/` for Magento 2; `docs.djangoproject.com` for Django).
- **The 10 Parallel Research Topics:**

| # | Topic ID | What the Researcher Investigates | Pack Output |
|---|---|---|---|
| **1** | `architecture` | Folder/module anatomy, request lifecycle, areas/scopes (`frontend`, `adminhtml`, `graphql`, `crontab`) | `architecture/*.md` |
| **2** | `standards` | Official coding standards, naming rules, official linters (`phpcs --standard=Magento2`, `ruff`, `eslint`) | `standards/*.md`, `rules.yaml` |
| **3** | `wiring` | Every declarative config file linking code (`di.xml`, `events.xml`, `routes.xml`, layout XML, `urls.py`), exact syntax & merge order | `wiring/*.md`, `wiring_spec.yaml` |
| **4** | `customization` | Official extension mechanisms (plugins vs preferences vs observers) and forbidden anti-patterns (direct `ObjectManager`, core edits) | `customization/*.md`, `rules.yaml` |
| **5** | `data` | Models, ORM, `db_schema.xml` / migrations, indexing & query patterns | `architecture/*.md` |
| **6** | `frontend` | Template resolution & theme fallback, `.phtml`, RequireJS / Knockout / Hyvä / static asset bundling | `wiring/*.md` |
| **7** | `testing` | Unit, integration, functional (PHPUnit, MFTF, Pytest, Playwright) conventions & fixtures | `testing/*.md` |
| **8** | `security` | Auth/ACL, CSRF, XSS output escaping, CSP/SRI, performance & caching rules | `security/*.md`, `rules.yaml` |
| **9** | `oracles` | CLI tools & generated metadata commands (`bin/magento dev:di:info`, `n98-magerun2`, `manage.py show_urls`) | `oracles.md` |
| **10** | `upgrade` | Breaking changes & deprecations for the exact detected `major.minor` version | `upgrade/*.md` |

- **Verification & Reuse:** Every cited URL is saved as an immutable snapshot in Plane 1; `Pack Verifier` checks every rule & quote verbatim word-for-word; rules stay `proposed` until a human approves them (`qa_kb.py framework-approve`); and the second project on the same framework version reuses the pack with **zero research calls**.

### B. Private Project Analysis (100% Local & Deterministic)

Runs on every project repo/BRD without sending private code to any search engine:
1. **Tech Stack & Framework Detection:** Manifests, lockfiles, marker files, and (Phase 5E) 4-tier Composer classification (Core vs Custom vs Paid Plugins vs Free Extensions).
2. **Code & Wiring Graph Extraction:** Functions, classes, methods, imports, calls, HTTP endpoints, plus framework wiring (Magento `di.xml`/plugins/observers/routes/layout/`.phtml`/RequireJS, Django/FastAPI routes & models, etc.) + Louvain communities + `body_sha256` / `callers_sha256`.
3. **BRD & Document Extraction:** Page-by-page parsing checked by 5 deterministic quality gates (silent drop, non-empty, repetition loop, garbage ratio, numeric preservation), PageIndex ToC tree, and atomic `REQ-*` specifications.
4. **Domain Glossary Mapping *(Phase 5F)*:** Links client-specific business terms (`glossary.md` ↔ `business_glossary`) to exact modules, files, tables, and `REQ-*` IDs so retrieval bridges business vocabulary and legacy code identifiers.

---

## 3. Flow Mein Kya Change Hoga? (Upgrades vs Previous Baseline)

| Area | Previous Flow (Phase 1) | Updated Flow (With Built + Phase 5F Upgrades) | Impact |
|---|---|---|---|
| **Domain Terminology** | Direct search only — legacy/client terms (*"COD Wallet"*, *"RTO Penalty"*) missed code classes with different names | **Project Business Glossary (`glossary.md` + `business_glossary` table)** expands business terms into mapped modules/symbols before hybrid search | Expected recall gain on client/legacy codebases; **not yet measured on code Q&A** (no verified study; shipped with its own golden eval, see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 2) |
| **Repeated Queries** | Every identical question re-ran full search + reranker + multi-step LLM calls | **Exact-match answer cache (`query_cache`, off by default)** keyed on project **and framework-pack** snapshots, glossary version, mode, scope, model, prompt version and settings; stores ONLY `verdict == 'grounded'` answers; **every hit re-verifies its citations** | Faster repeated questions; **speed and cost gain not yet measured** (repeat rate and span timing are logged first, see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 4) |
| **Model Selection** | Single heavy model (`default_model`, e.g., Nemotron 120B) used for Hinglish rewrite, simple lookups, AND complex synthesis | **Adaptive Model Routing (`providers.yaml` `fast_model` vs `default_model`)**: `fast_model` first handles only the Hinglish/English rewrite (never cited); simple `single` answers move to it only after a shadow-mode comparison on the golden set shows no loss; `default_model` keeps `team` synthesis & audits | Saving depends on the quality gap between the two models (research: 0–0.2% quality drop for a small gap, 10–14% for a large gap at 40% routed); **not yet measured here** (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 5) |
| **Long-Term KB Hygiene** | No periodic integrity check between Git `HEAD`, PostgreSQL vectors, and `INDEX.md` | **Deterministic Reconciliation (`qa_kb.py reconcile --project <slug>`, report-only by default)** checks the mirror tip (ancestor test) vs the active snapshot, per-partition counts and `INDEX.md`; `--repair` rebuilds into a new snapshot; expire and purge are separate capped runs after a retention period (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 3) | Drift is detected and classified before anything is deleted |
| **Visual Exploration** | Graph existed only inside Postgres tables | **Auto-Generated Offline `graph.html`** built automatically on every `ingest-repo` / `ingest-project` / `sync-repo` (+ `qa_kb.py export-graph`) | Instant click-to-inspect code graph in browser |
| **Interactive Testing** | One-shot `qa_kb.py ask` CLI calls only | **Script-Based Multi-Turn Q&A Loop (`ask_loop.py` / `qa_kb.py chat`)** with conversation memory + live `/project`, `/mode`, `/provider` switching | Natural multi-turn project Q&A with strict grounding on every turn |
| **Already Built (No Rebuild Needed)** | — | **Content-Hash Embedding Cache** (`get_cached_embeddings`) and **Golden Eval Suite** (`golden-draft`, `smoke-test`, `eval`, `tune-fusion`) already exist and stay integrated | Zero duplicate engineering |

---

## 4. Agent Kaise Kaam Karega? (Runtime Q&A Flow)

When a user asks a question via `ask_loop.py`, `qa_kb.py chat`, `qa_kb.py ask`, or `adk web .`, the request flows through this exact grounded runtime loop:

```mermaid
sequenceDiagram
    actor User as User / QA Engineer
    participant Loop as ask_loop.py / ADK Session
    participant Cache as Snapshot-Pinned query_cache
    participant Pre as Glossary Expander + Hinglish Rewrite (fast_model)
    participant Router as Agent 7: Complexity & Model Router
    participant Single as Fast Single Agent (qa_knowledge_agent)
    participant Team as Parallel Team (BA || TechLead || QA -> Synthesizer)
    participant Tools as 5 Read-Only Tools + Hybrid Search + Evidence Ledger
    participant Gate as Agent 5: Citation & Support Verifier

    User->>Loop: Question (English or Hinglish)
    Loop->>Cache: Lookup (project_id, active_snapshot_id, mode, normalized_query)
    alt Cache HIT (previous verified grounded answer for same snapshot)
        Cache-->>User: Return verified answer + citations (<50ms)
    else Cache MISS
        Loop->>Pre: Expand client terms via business_glossary + Hinglish -> English (fast_model)
        Pre->>Router: Enriched query + active PROJECT_OVERVIEW.md

        alt Simple factual lookup (mode=single or auto->single)
            Router->>Single: Run on fast_model (or default_model)
            Single->>Tools: search / read_source / graph / query_facts
            Tools-->>Single: Verbatim raw spans + records every span in Evidence Ledger
            Single-->>Gate: Draft answer with copied [citations]
        else Complex design / BRD audit / blast radius / QA triage (mode=team or auto->team)
            Router->>Team: ParallelAgent([Agent 8 BA, Agent 9 Tech Lead, Agent 10 QA])
            Team->>Tools: Concurrent read-only tool calls (shared per-question Evidence Ledger)
            Tools-->>Team: Verbatim BRD, Code, Graph, Lessons & Framework spans
            Team->>Team: Solutions Architect Synthesizer (default_model) merges briefs
            Team-->>Gate: Unified answer with copied [citations]
        end

        Gate->>Gate: Verify EVERY [citation] exists in Evidence Ledger (+ optional claim support check)
        alt Valid citations (PASS)
            Gate->>Cache: Store in query_cache (pinned to active_snapshot_id)
            Gate-->>User: GROUNDED Answer + Verified Citations + Tool Trace
        else Invalid / missing citations (FAIL)
            Gate->>Loop: 1 Auto-Retry with exact rejected citations list
            alt Retry PASSES
                Gate->>Cache: Store in query_cache
                Gate-->>User: GROUNDED Answer + Verified Citations
            else Retry FAILS
                Gate-->>User: Programmatic Abstention ("No evidence found in the knowledge base.")
            end
        end
    end
```

### Non-Negotiable Agent Behavior Rules at Runtime
1. **Read-Only Tool Boundary:** Group B agents (`Coordinator`, `QA Agent`, `BA`, `Tech Lead`, `Troubleshooter`, `Teacher`) NEVER write directly to PostgreSQL or wiki files. Any task/lesson/glossary update goes through deterministic CLI/pipeline gates.
2. **Cache Safety:** `query_cache` (exact match, off by default) ONLY stores answers with `verdict == "grounded"`. Its key includes the project snapshot, the framework-pack snapshots, the glossary version, model, prompt version and settings (a glossary edit or pack update does **not** flip the project snapshot, so they must be in the key), and every hit re-verifies its citations before it is returned. Abstentions are never cached (design: [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 4).
3. **Zero Silent Fallback:** Every search reports `engines` and `degraded` (e.g., if `pg_textsearch` is absent or NVIDIA reranker returns HTTP 422); agents never pretend degraded search means "nothing exists."
4. **Verbatim Proof Only:** Wiki articles (`modules/`, `architecture/`, `glossary.md`) are navigation aids (`citable: false`). Every factual claim must cite raw `[path:start-end@commit]` or `[doc:<source_id> p.X-Y]` returned by tools in that turn.
