# QAAgenticAI — PostgreSQL 17 Schema, Ingestion Gates & Hybrid Retrieval (v3.0)

> **Code References:** [src/db/schema.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/schema.py) · [src/db/repository.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/repository.py) · [src/retrieval/hybrid_search.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/hybrid_search.py) · [src/retrieval/context_router.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/context_router.py) · [src/retrieval/evidence.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/evidence.py) · [src/retrieval/citation_verifier.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/citation_verifier.py) · [src/retrieval/support_check.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/support_check.py) · [src/retrieval/grounding.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/grounding.py) · [src/eval/harness.py](file:///e:/Django_project/internal/QAAgenticAI/src/eval/harness.py)
>
> This document describes what the code does today (`c0b2aafd`). Where the code is weaker than the v3.0 senior-level hardening design, the gap and target spec are explicitly stated in section 5 instead of being described as already built.

---

## 1. Plane 2 — PostgreSQL 17 Canonical Schema

All relational state, embeddings, the code graph, document outlines and time-stamped facts live in one PostgreSQL 17 database (`qa_agentic_ai`).

### Extensions (detected on `init-db`)

| Extension | Role | When absent |
|---|---|---|
| `pgvector` | `halfvec` column and cosine distance (`<=>`). **No ANN index is created by default**: vector search is an exact scan of the project partition unless `create-ann-index` built a per-model HNSW index (pgvector 0.8.4 or later). | `DOUBLE PRECISION[]` + NumPy cosine similarity (development only) |
| `pg_trgm` | Trigram GIN index on `symbol_or_path` for identifier and path lookup | Case-insensitive `ILIKE` |
| `pg_textsearch` | BM25 ranking (`<@>`) | Built-in full-text search with **OR semantics** and `ts_rank_cd` |
| `pgcrypto` | Hash and ID helpers | Python `hashlib.sha256` |

> **The full-text fallback is a real quality loss, not an equivalent.** OR semantics protects recall, but `ts_rank_cd` has no BM25 term weighting; in an independent test built-in ranking scored 0.33 nDCG@10 against 0.69 for BM25. Every `search` result now reports which engine ran (`engines.lexical` = `bm25` or `fts_or`) and lists `lexical_fallback:builtin_fts_ranking` under `degraded`. Install `pg_textsearch` before trusting retrieval numbers.

### Core tables

```mermaid
erDiagram
    projects ||--o{ snapshots : "owns"
    projects ||--o{ sources : "registers"
    snapshots ||--o{ knowledge_units : "contains"
    snapshots ||--o{ outline_nodes : "contains"
    snapshots ||--o{ kg_nodes : "contains"
    snapshots ||--o{ kg_edges : "contains"
    snapshots ||--o{ requirements : "contains"
    snapshots ||--o{ facts : "contains"
    knowledge_units ||--o{ unit_embeddings : "embedded_as"
    embedding_models ||--o{ unit_embeddings : "produced_by"

    projects {
        text project_id PK
        text name
        bigint active_snapshot_id
        text active_embed_model
        text wiki_path
    }
    snapshots {
        bigint snapshot_id PK
        text project_id FK
        text status "building | validating | published | rolled_back | failed"
        text wiki_git_commit
        text trigger_type
        jsonb stats_json
    }
    sources {
        text source_id PK
        text project_id FK
        text source_type "github_repo | brd | book | tech_doc | api_spec | db_schema"
        text version_label "commit SHA or document version"
        text content_sha256
        text parser_name
        text parser_version
        int page_count
        int pages_passed_gates
        int_array quarantined_pages
        text trust_tier
        jsonb metadata
    }
    knowledge_units {
        text unit_id PK
        text project_id PK "LIST partition key"
        bigint snapshot_id
        text source_id
        text unit_type "code_symbol | code_file | brd_section | brd_table | figure | wiki_chunk | outline_node"
        text symbol_or_path "path::symbol for code"
        text heading_path
        text content
        text context_prefix
        text indexed_text
        text content_sha256
        text commit_sha
        int line_start
        int line_end
        int pdf_page_start
        int pdf_page_end
        text printed_page_label
        text parser_version
        boolean is_generated
        text trust_tier
        timestamptz valid_from
        timestamptz valid_until
    }
    unit_embeddings {
        text project_id PK "LIST partition key"
        text unit_id PK
        text model_id PK
        text content_sha256
        float_array embedding_arr
        halfvec embedding_halfvec "added when pgvector exists"
        text embed_status "pending | ready | failed"
    }
    kg_nodes {
        text node_id PK
        bigint snapshot_id PK
        text node_kind
        text name
        text community_id
        text source_path
        int line_start
        int line_end
        text commit_sha
        text body_sha256
        text callers_sha256
    }
    kg_edges {
        text src_node_id PK
        text dst_node_id PK
        text edge_kind PK
        bigint snapshot_id PK
        text provenance_tag "EXTRACTED | LSP_CONFIRMED | INFERRED | AMBIGUOUS | HUMAN_VERIFIED"
        real confidence
        text evidence_span
    }
    requirements {
        text req_uid PK
        text source_id
        bigint snapshot_id
        text title
        text statement
        text normative_sha256
        text status "default not_verified"
        int pdf_page_start
        int pdf_page_end
        timestamptz valid_from PK
        timestamptz valid_until
    }
    facts {
        text fact_id PK
        bigint snapshot_id
        text fact_type
        text subject_key
        text predicate
        jsonb object_value
        text evidence_span "path:line@commit"
        text confidence_tag
        text scope
        timestamptz valid_until
    }
```

### Integrity properties

1. **Per-project `LIST` partitions.** `knowledge_units` and `unit_embeddings` are partitioned by `project_id`, and each partition has its own lexical and trigram indexes, so one project's corpus statistics cannot shift another's ranking.
2. **Embeddings are a reversible side table.** Keyed by `(project_id, unit_id, model_id)` with the content hash, so unchanged chunks are not re-embedded and a second model can be loaded beside the first. A query is always embedded with the model the active snapshot was built with (`projects.active_embed_model`).
3. **Snapshot publishing.** Each ingest creates a `building` snapshot and flips `projects.active_snapshot_id` only at the end. Rows of the sources that were not re-ingested are carried into the new snapshot. If the build fails, `restore_carried_rows` moves them back so the active snapshot is whole again. See section 5 for what this does not yet guarantee.
4. **Graph edges carry an area and properties.** `kg_edges` has `scope` (`global`, `frontend`, `adminhtml`, `crontab`, `graphql`, ...) in its primary key and a `properties` JSONB column (plugin `sortOrder`, `disabled`, `inherited_from`, ...), so the same relation declared in two areas does not collide. Provenance now includes `ORACLE_CONFIRMED`.
5. **Facts are keyed per project.** `facts` has `PRIMARY KEY (project_id, fact_id)`. Before this fix `fact_id` was globally unique, so two projects containing the same file overwrote each other's facts. `init_database` migrates an old database by dropping the single-column key.
6. **Lifecycle tables are filled** ([lifecycle.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/lifecycle.py)). `events` is append-only (ingests, tasks, lessons, link changes, conformance runs). `record-task` writes `tasks` and `trace_links` (task to requirement, commit). `record-lesson` writes `lessons` after the admission gate (`lesson_gate.py`, currently admitting on 1 verified fail→pass run; **v3.0 target** enforces **2 independent run confirmations** before promoting from `candidate` to active `lessons/<module>.md`, and auto-quarantines on contradiction). Every link stores the fingerprint of both ends; after each ingest `refresh_suspect_links` marks a link `suspect` when an end changed or vanished, and only a named person can confirm it (`trace-confirm`). A requirement becomes `tested` only through a test file that names its id (`REQ-...`); it falls back to `suspect` when that link goes suspect. Files are read with `git show` at the snapshot commit, never from the working tree.
7. **v3.0 Storage & Checkpointing Additions (Phase 5 Target):**
   - **Trust & Contradiction Tracking:** Enforce `confidence_score`, `trust_tier` (`raw_authoritative` vs `derived_verified`), and `contradiction_count` across `knowledge_units` and `facts` / `bi_temporal_facts`.
   - **Persistent PostgreSQL Session Checkpointing:** Persist multi-turn QA triage / LangGraph execution state step-by-step in PostgreSQL (`src/db/connection.py` checkpointer + `snapshot_archive.py` rollback) so mid-run crashes resume cleanly from the last saved node without corrupting KB state.
7. **v3.0 Storage, Trust & Checkpoint Hardening (Phase 5 Target):**
   - **2-Confirmation Lesson Promotion & Auto-Quarantine:** `lessons` already tracks `confirmations`, `contradictions`, and `status` (`candidate | admitted | retired`). Phase 5 enforces `confirmations >= 2` across independent runs before promoting a candidate lesson into active `lessons/<module>.md`, and auto-quarantines (`quarantined`) whenever `contradictions > 0`.
   - **Trust & Contradiction Enforcement:** Enforce `confidence_score`, `trust_tier` (`raw_authoritative` vs `derived_verified`), and `contradiction_count` across `knowledge_units` and bi-temporal `facts`.
   - **Persistent PostgreSQL Session Checkpointing:** Persist multi-turn QA debugging / LangGraph session state in PostgreSQL ([src/db/connection.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/connection.py)) alongside `snapshot_archive.py` rollback so mid-run crashes resume from the last saved node.

---

## 2. Deterministic Ingestion & Quality Gates

### A. Secrets gate ([secrets_gate.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/secrets_gate.py))
- Blocks credential paths (`.env`, `*.pem`, `*.key`, `id_rsa`, `secrets.*`, `service-account*.json`).
- Scans content with secret patterns (AWS keys, NVIDIA `nvapi-*`, OpenAI `sk-*`, GitHub `ghp_*`, bearer tokens, private key headers) and quarantines matching files before indexing or embedding.

### B. Code and graph analysis ([code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py))
- **Built-in analyzer (this is what fills the graph today):** Python `ast` for Python files; `tree-sitter-php` for PHP; for every other language a line-start regex that finds class and function declarations; NetworkX Louvain clustering. No LLM tokens. `parser_version` is `builtin-ast:1.1[+tree-sitter-php]`.
- **Graphify CLI (not used):** Graphify is **not** invoked and its `graph.json` is **not** loaded; only an unused `_try_run_graphify` helper remains in `code_analyzer.py`. See section 5.
- **PHP (tree-sitter-php, optional dependency):** fully qualified class and method names, inheritance, interfaces, traits, constructor injection, calls and literal event dispatches ([php_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/php_analyzer.py)). Classes outside the repository become `php_external` stubs and sit in the `external` community, which gets no wiki page. If the package is missing the analyzer falls back to the line regex and reports a warning in `analysis_warnings`.
- **Framework detection and wiring:** `src/frameworks/detector.py` detects **18 frameworks** (including Shopify & Shopware 6) from manifests, lock files and marker files and stores `framework` facts. Deep deterministic wiring extractors populate `kg_nodes`, `kg_edges`, and `facts` across:
  - **Magento 2** (`magento_wiring.py`, `magento_frontend.py`, `magento_mftf.py`): `di.xml`, `events.xml`, routes, `webapi.xml`, cron, ACL, queues, GraphQL, layout XML, `.phtml`, RequireJS, Knockout, LESS, `db_schema.xml`, `mview.xml`, `indexer.xml`, `widget.xml`, MFTF; `customizations.py` writes `customizations/*.md`.
  - **Multi-Framework Dispatcher** (`framework_wiring.py` + 5 dedicated extractors): **Django & FastAPI** (`python_web_extractor.py`: urls, models, signals, `MIDDLEWARE`, DRF serializers, FastAPI `APIRouter`/`Depends`), **Laravel & Symfony** (routes, service providers, Eloquent/Doctrine, Blade `@extends`/`@include`/`<x-*>`, `services.yaml`), **WordPress / WooCommerce** (`wordpress_extractor.py`: `add_action`, `add_filter`, `do_action`, shortcodes, `register_rest_route`), **Shopify** (`shopify_extractor.py`: Liquid `{% render %}`/`{% section %}`, `settings_schema.json`, `shopify.app.toml` webhooks, GraphQL), **Shopware 6** (`shopware_extractor.py`: `services.xml`, `.html.twig` `sw_extends`, DAL `EntityDefinition`, routes), and **React / Next.js / Express / NestJS / Angular / Vue** (`js_ts_framework_extractor.py` + frontend `fetch`/`axios` → backend endpoint `calls_api` edges + cross-repo `api_contract_link` via `cross_repo.py`).
- **Atomic tables in BRDs (`brd_parser.py`):** Markdown/TSV tables are separated from prose chunks and stored atomically as `brd_table` units preserving full cross-page `pdf_page_start`–`pdf_page_end` so tax/pricing tables are never cut mid-row.
- **Additive Phase 4 tables (`schema.py`):** `cross_repo_edges` (`api_contract_link` across separate frontend & backend `project_id`s) and `test_runs` (live Playwright/Pytest execution tracking and failure artifact paths).
- **Change hashes:** `body_sha256` (the symbol's source) and `callers_sha256` (its callers), so a later sync can rebuild only what a commit affects.
- **Deep QA Repo Knowledge Signals (`Phase 5C Target`, extending built Magento `acl.xml`/`db_schema.xml`/MFTF extractors):**
  1. **UI Selector & Test-ID Map:** Extract `data-testid`, `id`, `name`, `aria-label`, `role`, and form `action` URLs across `.phtml`, `.liquid`, `.jsx`/`.tsx`, `.vue`, and `.blade.php` (`magento_frontend.py`, `wordpress_extractor.py`, `shopify_extractor.py`, `js_ts_framework_extractor.py`) into `ui_selectors` / `kg_nodes` metadata so `playwright_runner.py` and `test_generator.py` avoid brittle XPaths.
  2. **Validation Rules, Regex & Boundary Constraints:** Extract Magento `validation.js`/`DataObject`, Laravel `FormRequest`, Django `Serializer`/`Validators`, Zod/Yup schemas, and SQL `NOT NULL`/`UNIQUE`/`CHECK` rules (`code_analyzer.py`, `php_analyzer.py`) into `requirements/` and `modules/` for negative/boundary test generation.
  3. **DB Schema, Migrations & State Machine Transitions:** Add `src/ingestion/schema_extractor.py` to parse Alembic/Django/Laravel/Prisma migrations alongside `db_schema.xml` and extract order/payment state machines (`pending -> processing -> shipped -> refunded`) into `architecture/db_state_machines.md`.
  4. **Cross-Framework Auth Roles (ACL) & Middleware Guards:** Extend `framework_wiring.py` beyond Magento `acl.xml` to Laravel Gates/Policies, Django `@permission_required`, and Express/NestJS RBAC guards, attaching `required_roles` metadata to route/API nodes for `403` role-matrix testing.
  5. **Existing Test Suite & Git Bug-Fix Hotspot Mining:** Extend `git_ingestor.py` with commit churn + `fix:`/`bug:` hotspot scoring and index existing `tests/`, MFTF, Cypress, and Playwright specs to tag high-risk regression modules and seed candidate `lessons/`.
  6. **API Request/Response Payload Contracts & Error Codes:** Add `src/ingestion/api_contract_extractor.py` for OpenAPI/Swagger, `.graphqls`, Postman collections, and controller JSON response / HTTP status codes (`200`, `400`, `401`, `422`) into `architecture/API_CATALOG.md` and `knowledge_units`.
- **Composer & Paid/Third-Party Plugin Intelligence (`Phase 5E Target`, extending selective `vendor/` MFTF reading in `wiring_common.py`):**
  - Add `src/ingestion/composer_analyzer.py` to parse root `composer.json`, `composer.lock`, `vendor/composer/installed.json`, and `app/etc/config.php` and deterministically classify every package into `core_framework` (skip deep indexing), `custom_module` (100% deep AST + XML + UI indexing), `paid_plugin` (private vendor repos such as `repo.mageplaza.com`, `composer.amasty.com`, `mirror.mirasvit.com`, `aheadworks`, `bsscommerce`, `stripe`, `razorpay` or proprietary licenses → selective deep indexing of active `di.xml`, `events.xml`, `routes.xml`, `etc/adminhtml/system.xml`, `etc/config.xml`, `db_schema.xml`, public APIs), and `free_plugin` (Packagist + OSS license → metadata + hook/interceptor surface indexing). Outputs compile to `sources/composer_manifest.md`, `customizations/PLUGIN_INVENTORY.md`, `customizations/custom_modules/`, and `customizations/third_party_plugins/`.

### C. BRD ingestion and five per-page gates ([brd_parser.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/brd_parser.py))

Each parsed page is compared with the PDF's own text layer before it is stored:

| Gate | Check | Fails when | Action |
|---|---|---|---|
| 1 | Silent drop | Raw page has ≥120 characters, parsed output has <25% of them | Quarantine page |
| 2 | Non-empty | Raw page has text, parsed output is empty | Fall back to raw text or quarantine |
| 3 | Repetition loop | Parser emits repeated 4-gram loops | Quarantine page |
| 4 | Garbage ratio | Non-printable or replacement characters above 15% | Quarantine page |
| 5 | Number preservation | Numeric tokens from the raw page are missing | Flag page in `sources.quarantined_pages` |

---

## 3. Retrieval: how an agent gets knowledge

### 3.1 The search pipeline (Built + v3.0 CRAG Loop)

```mermaid
flowchart LR
    Q["Query<br/>(English / Hinglish)"] --> RT["Tiered Context Router<br/>(<100K CAG vs Hybrid RAG)"]
    RT -->|"Hybrid RAG"| RW["Hinglish detected?<br/>LLM rewrite to English<br/>(original query kept)"]
    RW --> B1["BM25, or FTS with OR<br/>(per query)"]
    RW --> B2["pg_trgm / ILIKE<br/>on symbols and paths"]
    RW --> B3["Vector cosine<br/>(snapshot's embedding model)"]
    B1 --> RRF["Reciprocal rank fusion<br/>k=60, symbol branch x1.2"]
    B2 --> RRF
    B3 --> RRF
    RRF --> RR["Cross-encoder rerank<br/>of the fused top 50<br/>(log top-3 scores)"]
    RR --> CRAG{"CRAG Score Check<br/>[Phase 5 Target]<br/>Top-3 >= Threshold?"}
    CRAG -->|"Low Score (Pass 1)"| HYDE["HyDE Query Rewrite +<br/>Second Retrieval Pass"]
    HYDE --> RR
    CRAG -->|"Still Low after Pass 2"| AB["Hard Abstention /<br/>Ask Clarification"]
    CRAG -->|"Pass"| CAP["Wiki cap<br/>(scope=all)"]
    RT -->|"CAG <100K"| SBX["Wrap in &lt;source_data&gt;<br/>tool_result spans"]
    CAP --> MG["Optional sibling merge /<br/>expand_parent / expand_graph"]
    MG --> SBX
    SBX --> RES["top_k results, each with<br/>citation + citable flag"]
```

What each stage guarantees:

- **Snapshot isolation.** Every branch filters on `project_id`, `snapshot_id = active_snapshot_id` and `valid_until IS NULL`.
- **Tiered CAG + CRAG routing (`context_router.py`).** Single-module scopes `< 100K` tokens can preload raw units as citable `tool_result` spans via `use_cag=True` (eval-gated, never dumped in system prompts); larger or multi-repo scopes run full hybrid search with **v3.0 CRAG**: log cross-encoder reranker scores, run a HyDE second-pass retrieval if top-3 relevance falls below threshold, and abstain/clarify if confidence remains weak.
- **Read-only `<source_data>` sandboxing (v3.0 target).** All returned code comments, file contents, and PDF spans are wrapped in untrusted `<source_data>` delimiters so prompt injection inside repository or document text cannot override system instructions.
- **Hinglish rewrite.** A query is treated as Hinglish when it contains one clearly Hindi word (`kya`, `kaise`, `hai`, `batao`, ...) or two ambiguous ones (`kare`, `hua`, ...). Plain English such as "show me the login code" no longer triggers a rewrite call. Both the original and the rewritten query run through every branch; the reranker scores against the rewritten one. The rewrite is returned as `rewritten_query` so it can be audited.
- **Wiki cap.** With `scope="all"`, generated wiki chunks may take at most `top_k // 4` slots (minimum 1). They are navigation aids and must not crowd out raw spans. If raw results run out, wiki chunks fill the gap.
- **Sibling merge** is off by default. Turn it on for dense BRD questions whose answer spans one section; it replaces two or more hits under the same outline node with the whole section.
- **No silent degradation.** Every response carries:
  - `engines`: which implementation ran for `lexical` (`bm25` / `fts_or`), `vector` (`pgvector` / `numpy_scan` / `failed` / `off`) and `reranker`.
  - `degraded`: a list such as `vector_branch_failed:RuntimeError`, `rerank_failed:TimeoutError`, `lexical_fallback:builtin_fts_ranking`, `vector_branch_off:no_embedding_model`. Empty means full strength.
  - `branch_ranks` per result, for later weight tuning.
  The same events are logged as warnings. An agent that sees a non-empty `degraded` list is told to say so instead of concluding that nothing exists.

### 3.2 One citation format per kind

Tools emit the citation string; the agent copies it. The model never composes one.

| Kind | Format | Example |
|---|---|---|
| Code | `path:start-end@commit10` | `[src/services/payment.py:20-95@abc1234567]` |
| Document | `doc:<source_id> p.start-end` | `[doc:src_brd_ab12cd34ef56 p.12-13]` |

- The document form names the source, so two BRD versions or a BRD and a book in one project cannot be confused.
- Older forms without a source (`[BRD p.12]`, `[BRD:p12-13]`) still parse, and are accepted only when exactly one document was retrieved in the session; otherwise they fail as `ambiguous_source`.
- A result has `citable: true` only when it is a raw, non-generated span. Wiki chunks carry `wiki:<path> (navigation aid ...)` and `citable: false`.

### 3.3 Read-only tools ([tools.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/tools.py))

| Tool | Returns | Notes |
|---|---|---|
| `list_projects()` | Projects, active snapshot, source counts | |
| `search(project_id, query, scope="all", top_k=8, merge_siblings=False, source_ids=None, frameworks=None, expand_parent=False, use_hyde=False, expand_graph=False, use_cag=False)` | Ranked results with `citation`, `citable`, `engines`, `degraded`, and optional `graph_context` | `scope` ∈ `all \| code \| brd \| book \| wiki \| framework`. Preserves the 4-tool contract: `source_ids`/`frameworks` filter approved sources; `expand_parent=True` expands single-hit BRD chunks to their parent outline section; `use_hyde=True` runs hypothetical expansion inside the vector branch only (never citable); `expand_graph=True` attaches 1-hop `kg_edges` + `cross_repo_edges` + admitted `lessons`; `use_cag=True` preloads `<100K`-token repos via `context_router.py` as citable `tool_result` spans recorded in the Evidence Ledger |
| `read_source(project_id, ref, start_line=1, end_line=120)` | Verbatim lines or pages with a `citation` | `ref` = a `unit_id`, `brd_page:<n>`, a wiki path, or a repo file path |
| `graph(project_id, operation, target="", depth=2)` | Callers, callees, affected nodes, communities | `operation` ∈ `callers \| callees \| affected \| community_members \| communities`, plus framework wiring: `plugins_for \| preference_for \| observers_for \| route_trace \| template_chain \| mixins_for \| wiring`. Wiring rows carry `scope`, `properties`, the declaring `evidence_span` and a `read_with` hint; cite only after `read_source` on that span |
| `query_facts(project_id, query_type, filter_value="")` | Exact rows for counting and listing | `count` is the true total from `COUNT(*)`; `returned` and `truncated` say whether the listed rows are only the first part |

`read_source` on a repo path is pinned to the commit the **active snapshot** was built from, read with `git show <commit>:<path>`. It never falls back to the working tree, and it never uses a newer ingest that is still building, so `search` and `read_source` always describe the same version.

### 3.4 Evidence ledger and citation verification

```mermaid
flowchart TD
    T["Tool call returns raw spans"] --> L["Evidence ledger (per question)<br/>code: path, lines, commit<br/>doc: source_id, pages"]
    A["Agent answer with [citations]"] --> V{"Every citation covered<br/>by the ledger?"}
    L --> V
    V -->|"yes, and rules met"| OK["grounded"]
    V -->|"no"| R["One retry with the exact<br/>list of rejected citations"]
    R --> V2{"Covered now?"}
    V2 -->|"yes"| OK
    V2 -->|"no"| AB["rejected: answer replaced by<br/>No evidence found ... + what was searched"]
```

- **Ledger** ([evidence.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/evidence.py)). `search`, `read_source` and `query_facts` record every citable span they return. Generated and wiki content is not recorded.
- **Verifier** ([citation_verifier.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/citation_verifier.py)). A citation is valid only if the ledger covers it: same file and commit with every cited line inside the retrieved lines (adjacent spans are merged), or same document with every cited page retrieved. A real file with a plausible line range that no tool returned fails as `not_retrieved`. Wiki citations fail as `wiki_not_evidence`. Only bracketed citations count; `[1]`, markdown links and similar brackets are ignored.
- **Decision** ([grounding.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/grounding.py)):

| Situation | Verdict |
|---|---|
| Answer is an explicit abstention | `abstained` |
| Any citation is invalid | retry, then `rejected` |
| No tool was called (answer came from model memory) | retry, then `rejected` |
| `search` / `read_source` used but nothing cited | retry, then `rejected` |
| Only `list_projects` / `query_facts` / `graph` used, no invalid citation | `grounded` (structured rows need no span) |
| At least one valid citation and none invalid | `grounded` |

- **Programmatic abstention & Abstention Lock.** After one retry a `rejected` answer is replaced by `No evidence found in the knowledge base.` plus the queries that were searched and the citations that failed. The withheld text is kept in `rejected_draft` for debugging. `STRICT_GROUNDING=false` returns the draft with `grounded: false` instead. Under **v3.0 Hardening (Phase 5)**, `temperature=0.0` is enforced for factual Q&A, code analysis, and verification calls (`providers/llm.py`, `support_check.py`, `tools.py`), and when core claim spans or `support_check.py` thresholds fail, the system triggers a hard **Programmatic Abstention Lock** (`"No verified evidence found"` / `ABSTAIN_TEXT`) rather than permitting ungrounded rewrites.
- **Fresh-Context Critic Gate (`support_check.py`).** Today `check_support` verifies each `(claim, cited span)` pair via lexical overlap, embedding window similarity, and an optional LLM judge (`temperature=0.0`, report-only by default). Under **v3.0 Hardening**, the generator agent's reasoning trace is hidden completely and only `(Claim + Exact Source Span)` is sent to an independent critic call at `temperature=0.0` (`STRICT_SUPPORT=true` default in production) to eliminate self-confirmation bias.
- **Fallback mode.** If evidence tools ran but the ledger stayed empty (the ledger did not reach the tool calls), verification falls back to file and line bounds checks and reports `verification_mode: "bounds_only"` instead of rejecting every answer.

Every `ask` result carries `verdict`, `verdict_reason`, `verification_mode`, `attempts`, `searched`, `evidence` counts, and the valid and invalid citations.

---

## 4. Measuring retrieval ([src/eval/harness.py](file:///e:/Django_project/internal/QAAgenticAI/src/eval/harness.py))

```text
python qa_kb.py eval --project <slug> --file docs/eval/golden_questions.example.jsonl
python qa_kb.py eval --project <slug> --file <golden.jsonl> --with-agent
```

Golden file: one JSON object per line (`#` lines are skipped).

```json
{"id": "q1", "question": "Where is a charge created?", "category": "code", "gold": [{"path": "src/services/payment.py", "line_start": 20, "line_end": 95}]}
{"id": "q2", "question": "Refund window kitna hai?", "category": "brd", "gold": [{"source_id": "src_brd_ab12cd34ef56", "page_start": 12, "page_end": 13}]}
{"id": "q3", "question": "Which GraphQL resolvers exist?", "answerable": false, "category": "near_miss"}
```

| Metric | Arm | Meaning |
|---|---|---|
| `retrieval.hit_rate` | search only | Share of answerable questions whose top-k results touch a gold span |
| `retrieval.degraded_runs` | search only | Searches that ran in a weaker mode |
| `agent.evidence_hit` | `--with-agent` | Answered questions whose verified citations touch a gold span |
| `agent.abstention_recall` | `--with-agent` | Unanswerable questions the agent refused |
| `agent.false_abstention` | `--with-agent` | Answerable questions the agent refused |

Every rate is reported with its 95% Wilson interval. With 100 questions at 90% the interval is about 83–94%, and 18 of 20 correct refusals is about 70–97%, so small sets show only large changes. The harness does not judge whether the wording of an answer is correct; that needs a calibrated judge and is not built.

Use it to decide, not to decorate: run the same golden file before and after any retrieval change (BM25 extension, reranker model, fusion weights, wiki cap), and before splitting the single agent into several.

---

## 5. Known gaps (not yet built)

| Gap | Effect today | Planned fix |
|---|---|---|
| Archives instead of validity ranges | Carry-forward happens inside the publish transaction. The replaced snapshot is archived to disk before a build starts, giving `query_facts(as_of_snapshot=N)` and `snapshot-rollback`. There is still no "search as of" (vectors and search indexes are not archived) | Reference rows by validity range if as-of search is ever needed |
| HNSW index is opt-in | `create-ann-index` builds a per-model HNSW index (refused below pgvector 0.8.4); search uses it and falls back to the exact scan. Not built on the real data here (pgvector 0.8.2) | Upgrade pgvector, then build it when volume needs it |
| `pg_textsearch` optional in development | Required when `APP_ENV=production` or `REQUIRE_PG_TEXTSEARCH=true` (`init-db` fails loudly); development keeps the weaker ranking and `search` reports `degraded` | Install it locally to match production |
| Per-claim support check thresholds are untuned | Built (`support_check.py`): words, then embedding similarity, then an optional LLM judge for what is still unclear; report-only by default. Thresholds (0.5, 0.75 / 0.35) are untuned defaults | Tune on a real golden file |
| `PROJECT_OVERVIEW.md` is loaded into the system prompt | Built from facts only: `safe_inline` keeps name-like tokens (4 words max), script names, no commands, no README text | Add a golden test with a hostile README |
| Fusion weights not tuned on real data | `tune-fusion` exists and `fusion_weights.json` is read at search time; the defaults (1.2, 60) stay until it is run on a golden file | Run it on a real project |
| Graphify output is not used | The graph comes only from the built-in analyzer (the misleading Graphify CLI call was removed; `parser_version` is `builtin-ast:1.1[+tree-sitter-php]`) | Load a Graphify `graph.json` for real if it is ever needed |
| Non-Python, non-PHP languages are parsed by regex | Other languages still get class / function lines only: no namespaces, inheritance or calls. PHP is covered by tree-sitter when the package is installed | More tree-sitter grammars per framework pack |
| Multi-framework golden eval suites (`>=95%`) | `src/eval/harness.py` is built with one example JSONL, but per-framework 20–30 question golden sets and `tune-fusion` runs are not yet recorded | **Phase 5:** Add real golden sets per stack (Magento 2, Shopify, Shopware 6, Laravel/WP, Django/FastAPI, MERN/MEAN) and enforce `>=95%` citation & abstention CI gate before enabling HyDE/CAG/auto-1-hop by default |
| Playwright Vision screenshot triage | `playwright_runner.py` captures `failure.png`, `dom_snapshot.html`, `console_logs.json`, and `network_errors.json`, and `triage_loop.py` traces HTTP 4xx/5xx paths in `kg_edges`, but UI-only failures (blank screen, blocked button without HTTP 500) are not visually analyzed | **Phase 5:** Add `src/execution/vision_triage.py` using multimodal Vision (via `providers.yaml`) to inspect `failure.png` alongside DOM/console errors |
| Area composite SQL index & `area_ambiguity` flag | `kg_edges` stores `scope` (area) and `properties`, but lacks a composite index `(project_id, snapshot_id, edge_kind, dst_node_id, scope)` and `graph()` does not yet emit an explicit `area_ambiguity: true` flag + `(area=<scope>)` citation suffix when multiple areas diverge | **Phase 5:** Add composite area index in `schema.py`, explicit `area_ambiguity` warning in `graph()`, and `(area=<scope>)` in wiring citations |
| Scanned PDF OCR/VLM fallback & Gate #6 | `brd_parser.py` runs 5 gates and stores atomic `brd_table` units, but image-only scanned PDF pages stay quarantined without OCR/VLM recovery, and PDF bookmark-vs-heading check (Gate #6) is not built | **Phase 5:** Add Gate #6 (PDF bookmark verification) + optional OCR/VLM fallback for quarantined scanned pages, logged in `sources/` |
| JS/TS Tree-sitter grammar | Python uses `ast` and PHP uses `tree-sitter-php`, while `js_ts_framework_extractor.py` uses deterministic regexes | **Phase 5:** Add optional `tree-sitter-typescript` / `tree-sitter-javascript` pass for multi-line decorators and barrel re-exports |
| Live production smoke test & client pilot | Automated suite runs offline (185 passing offline tests); real PostgreSQL 17 (`pg_textsearch` + `pgvector >= 0.8.4` HNSW), real API keys, and live Magento 2 client oracle comparison (`bin/magento`) remain pending | **Phase 5:** Run live smoke test, approve verified Magento 2.4 rules (`framework-approve`), and validate against live client pilot |
| Verifier throws away paraphrases | In the first live run 58 of 110 quotes were summaries, not verbatim text, and were dropped; 5 of 20 rules could not be approved | Stricter researcher prompts (done); re-run with `--force` and compare |
| Link fingerprints cover whole files and symbols | A comment-only edit in a linked test file makes its link suspect (safe, but noisy) | Hash only the lines around the marker |
| Live LLM path not covered by tests | The suite runs offline (offline embeddings, no reranker, scripted ADK model). Retrieval quality with the real providers is measured only by `qa_kb.py eval` on a golden file | Run `eval` against a real project |
| **v3.0 Hard Abstention Lock & `temperature=0.0` enforcement** | `providers/llm.py` defaults to `temperature=0.1`; `STRICT_SUPPORT` is report-only by default; `support_check.llm_judge` and Hinglish rewrite use `0.0`, while failed answers allow a rewrite retry before abstention | **Phase 5A (v3.0):** Lock `temperature=0.0` for factual Q&A, code analysis, and verification calls (`support_check.py`, `tools.py`, `llm.py`); enforce hard `"No verified evidence found"` abstention lock on core-span or threshold failure; verify 10/10 abstention on unanswerable items in `docs/eval/golden_questions.example.jsonl` |
| **v3.0 Fresh-Context Critic Gate** | `support_check.llm_judge` inspects `(claim, span)` at `temperature=0.0`, but only inside the dispute band when `USE_LLM_SUPPORT_JUDGE=true` | **Phase 5A (v3.0):** Enforce blind Fresh-Context Critic Gate (`temperature=0.0`, zero generator reasoning trace) as a mandatory hard gate with `STRICT_SUPPORT=true` in production |
| **v3.0 CRAG Low-Confidence Loop & Score Logging** | `hybrid_search.py` runs cross-encoder reranking and supports `use_hyde=True` manually, but does not log top-3 reranker confidence scores or auto-trigger a HyDE second pass | **Phase 5A (v3.0):** Log cross-encoder reranker scores; trigger automatic HyDE query rewrite + second retrieval pass when top-3 score < threshold; abstain/clarify if still weak; verify recall lift on Hinglish/vague queries in `tests/test_retrieval_grounding.py` |
| **v3.0 Strict Sub-Agent Context Isolation** | `qa_agent/team/specialists.py` passes `{ba_findings?}`, `{tech_lead_findings?}`, `{qa_findings?}` text briefs to the synthesizer | **Phase 5A (v3.0):** Isolate parallel specialist context windows so only structured **Evidence Ledger JSON** (no raw chat history) reaches `solutions_architect_synthesizer` |
| **v3.0 2-Confirmation Lesson Promotion & Quarantine** | `lesson_gate.py` admits on 1 verified fail→pass run (`triage_loop.admit_verified_fix`); `lessons` table has `confirmations` & `contradictions` columns, and `status` allows `candidate/admitted/retired` | **Phase 5A (v3.0):** Require `confirmations >= 2` independent runs before promoting `candidate` → active `lessons/<module>.md`, add `quarantined` auto-demotion on contradiction, and enforce `confidence_score` / `trust_tier` / `contradiction_count` on `knowledge_units` & `facts` |
| **v3.0 Read-Only `<source_data>` Sandboxing & Persistent Checkpointing** | Prompts warn agents to treat repo text as untrusted data and `snapshot_archive.py` archives ingestion snapshots, but retrieved spans lack `<source_data>` XML delimiters and multi-turn QA sessions lack PostgreSQL checkpoints | **Phase 5B (v3.0):** Wrap all retrieved repo/PDF/MCP text in `<source_data>` delimiters, persist multi-turn QA session checkpoints in PostgreSQL (`src/db/connection.py`), and pass adversarial/poisoned-source `tests/test_hardening.py` + `harness.py` (`>=95%` citation accuracy, `0%` fabricated citation pass rate) |
| **Deep QA Repo Knowledge Extraction & Wiki QA Matrix** | `magento_wiring.py` already extracts `acl.xml` & `db_schema.xml` and `magento_mftf.py` extracts MFTF tests, but UI selectors, input validation regexes, cross-framework DB migrations/state machines, ACL `required_roles`, Git `fix:` churn hotspots, OpenAPI/GraphQL error payloads, and `modules/*.md` QA Test Matrices are not extracted | **Phase 5C:** Add UI selector + validation extractors, `schema_extractor.py`, cross-framework ACL guards, `git_ingestor.py` hotspot mining, `api_contract_extractor.py`, `modules/*.md` `risk_score` + `## QA Test Scenarios & Edge Cases [EXTRACTED]`, and `architecture/test_environment.md` for `test_generator.py` & `playwright_runner.py` |
| **Composer & Paid/Third-Party Plugin Blind Spot (`vendor/` skipped)** | `wiring_common.py` selectively reads `vendor/<org>/<package>/Test/Mftf/**` + `etc/module.xml` and `detector.py` reads `composer.lock` for framework versions, while all other `vendor/` plugin logic (`di.xml`, `events.xml`, `routes.xml`, `system.xml`) is skipped | **Phase 5E:** Add `composer_analyzer.py` to classify `core_framework` / `custom_module` / `paid_plugin` / `free_plugin`, selectively run wiring/`system.xml` extractors on active `paid_plugin` and `free_plugin` vendor directories (skipping `vendor/magento/*` core bloat), and compile `sources/composer_manifest.md`, `customizations/PLUGIN_INVENTORY.md`, `custom_modules/`, and `third_party_plugins/` |
| **No Project-Level Business Glossary Expansion** | Framework packs include `glossary.yaml`, but client/project-specific business terms (e.g., *"COD Wallet"*, *"RTO Penalty"*) are not mapped to project modules/files before hybrid search | **Phase 5F:** Add PostgreSQL `business_glossary` (human-approved entries, validated against the active snapshot, `glossary.md` generated from approved rows) + `glossary-propose / add / approve / check / sync` + deterministic query-time expansion in `hybrid_search.py` (added to the lexical and symbol branches; the original query always runs). Effect is unproven on code Q&A, so it ships with its own eval (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 2) |
| **No Periodic KB Reconciliation / Orphan Cleanup** | Missed webhooks or force-pushes can leave stale wiki files or orphan embeddings outside the active snapshot | **Phase 5F:** Add `qa_kb.py reconcile --project <slug>` (report-only by default): ancestor check of the mirror tip against the active snapshot, per-partition counts, `INDEX.md` check. `--repair` rebuilds into a new snapshot; expiry and purge are separate, capped runs with a retention period. Never touches a `building` snapshot (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 3) |
| **No Snapshot-Pinned Query Cache or `fast_model` Tier** | Content-hash embedding cache already exists (`get_cached_embeddings`), but repeated identical Q&A queries re-run full search + heavy LLM calls; simple lookups use the same heavy model as complex synthesis | **Phase 5F (redesigned after research):** measure span timing and repeat rate first. An answer cache, if built, is exact-match, off by default, keyed on project **and framework-pack** snapshots, glossary version, model, prompt and settings, stores only `grounded` answers, and re-verifies citations on every hit. `fast_model` is used first for the query rewrite only; answer routing waits for the golden baseline and a shadow comparison (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) sections 4 and 5) |
