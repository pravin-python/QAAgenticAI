# QAAgenticAI Tri-Store Knowledge Engine & Google ADK Multi-Agent Team

**QAAgenticAI** ingests GitHub repositories and BRDs (PDF/DOCX/Markdown) into a research-backed **3-Plane Tri-Store** (**Immutable Raw Store + Partitioned PostgreSQL 17 + 14-Folder Git-Versioned Wiki**) and powers a **Google ADK Multi-Agent Team** (`Coordinator` → fast single Q&A agent OR parallel `BA ‖ Tech Lead ‖ QA Troubleshooter` → `Synthesizer`) with strict per-question **Evidence Ledger** citation verification and programmatic abstention.

## Architecture Highlights
- **Dynamic Multi-Provider Registry (`providers.yaml` + `src/providers/`):**
  - Default: **NVIDIA NIM** (Chat LLM, Embeddings, and Cross-Encoder Reranker) via OpenAI-compatible API + Google ADK `LiteLlm`.
  - Switch dynamically via `.env` or `--provider` to **Google Gemini**, **OpenAI GPT**, **Ollama**, or any new OpenAI-compatible provider with zero code changes.
- **3-Plane Tri-Store Knowledge Base:**
  1. **Plane 1 — Raw Store (`data/raw/<project>/` → target `storage/<project>/`):** Immutable Git mirror (`@commit` exact lines) + raw BRD/book files.
  2. **Plane 2 — Single PostgreSQL 17+ DB:** `LIST`-partitioned per `project_id` (`knowledge_units`, reversible `unit_embeddings` side table, `kg_nodes`/`kg_edges`, `outline_nodes`, `requirements`, `facts`, atomic `active_snapshot_id`). Auto-uses `pgvector`, `pg_trgm`, `pgcrypto`, and `pg_textsearch` (with OR-FTS fallback).
  3. **Plane 3 — Git-Versioned Wiki (`data/wiki/<project>/` → target `knowledge/<project>/`):** Full 14-artifact navigation wiki (`PROJECT_OVERVIEW.md` ≤200 lines, `INDEX.md`, `schema.md`, `log.md`, `sources/`, `outline/`, `architecture/`, `modules/`, `workflows/`, `requirements/`, `concepts/`, `tasks/`, `decisions/`, `lessons/`) plus **`customizations/`** (framework wiring generated from the graph, every row cited to `file:line@commit`).
- **Framework-aware ingestion (`src/frameworks/`, `src/ingestion/php_analyzer.py`, `magento_wiring.py`, `magento_frontend.py`):**
  - **Framework Detector:** reads manifests, lock files and marker files (no LLM) and stores `framework` facts with version, edition, role and evidence span.
  - **PHP structure with tree-sitter:** fully qualified class names, methods, inheritance, constructor-injected calls.
  - **Magento 2 wiring extractor:** `di.xml` preferences / plugins / virtual types, `events.xml`, routes, `webapi.xml`, cron, ACL, GraphQL, layout XML, `.phtml`, RequireJS mixins and Knockout templates become `kg_edges` with an area (`scope`), a provenance tag and the declaring line. Queried through `graph(operation=plugins_for | preference_for | observers_for | route_trace | template_chain | mixins_for | wiring)`.
  - **Framework packs and the `deep-research` skill (`src/skill/deep-research`):** reusable, versioned framework knowledge gathered by parallel research agents (design in [04](docs/architecture/archive/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md)). The **Framework Knowledge Agent** (`qa_agent/framework_team/`, Google ADK) runs a `ParallelAgent` of ten topic researchers, then a report writer and a pack synthesizer. Pages are fetched only from allowlisted official hosts and stored as snapshots (URL, time, SHA-256); the verifier keeps a rule only if its quote appears verbatim in a stored page; a person must approve each rule. The pack is indexed as a pseudo-project, so `search(project_id, query, scope="framework")` returns citable official-doc passages. Packs are built on demand with `framework-research`; none ships in the repository. The **Conformance Runner** (`framework-check`) checks a project against the approved rules (regex, graph query, allowlisted linters) and cites both the project span and the rule's source page.
  - **Living memory in PostgreSQL:** `events`, `tasks`, `trace_links` and `lessons` are filled by `record-task` / `record-lesson` and by every ingest. A link stores the fingerprint of both ends and becomes `suspect` when one changes; a requirement is `tested` only through a test file that names its `REQ-` id.
  - **Phase 2 and 3 additions** ([07](docs/architecture/archive/07_PHASE2_PHASE3_INTEGRATIONS.md)): per-claim support check, `ingest-book` and the Teacher (`ask --mode teach`), the webhook listener (`serve-webhook`, config in `webhooks.yaml`), `generate-tests`, `record-test-run`, the PR review bot (`review-pr`), Jira / Linear hooks (`tracker-sync`), `push-wiki` and `tune-fusion`.
  - **Hardening pass** ([07, section 6](docs/architecture/archive/07_PHASE2_PHASE3_INTEGRATIONS.md)): Django / Laravel / Symfony wiring, rule checks (`framework-suggest-checks`), snapshot archive with `snapshot-show` / `snapshot-rollback`, opt-in HNSW (`create-ann-index`), embedding signal in the support check, comment-insensitive link fingerprints, persistent webhook ids, `run-generated-tests` / `promote-tests`, ADK `Workflow` option, `golden-draft` and `smoke-test`.
  - **Lesson admission gate:** `record-lesson` writes to `lessons/` only when a test that failed before and passed after the fix is named (`--test`, `--verified`) with a code evidence span; weaker lessons stay hidden candidates, and lessons with no real root cause are rejected.
  - **Skills, MCP and plugin:** `src/skill_loader.py` + `src/skill/` (dedicated `SKILL.md` for every ADK agent: `qa-knowledge`, `qa-coordinator`, `ba-analyst`, `tech-lead-architect`, `qa-troubleshooter`, `solutions-synthesizer`, `book-teacher`, `framework-pack-synthesizer`, and `deep-research`), `.claude/skills/qa-kb-framework`, `.mcp.json` + `mcp_servers/knowledge_mcp` (read-only knowledge-base MCP server) and `.claude-plugin/plugin.json` bundling them.
  - **Phase 4 Multi-Framework, Storage/Retrieval & Live QA Execution (Built, see [03](docs/architecture/archive/03_IMPLEMENTATION_ROADMAP.md)):**
    - **18 detected frameworks + deep wiring extractors:** Magento 2 + Shopify (`shopify_extractor.py`), Shopware 6 (`shopware_extractor.py`), WordPress/WooCommerce + Laravel Blade (`wordpress_extractor.py`), Django/FastAPI (`framework_wiring.py`, `python_web_extractor.py`), and React/Next/Express/Nest/Angular (`js_ts_framework_extractor.py`) + cross-repo `api_contract_link` (`cross_repo.py`, `qa_kb.py link-repos`).
    - **Storage & retrieval hardening inside `search()`:** atomic `brd_table` units, `expand_parent`, semantic lesson dedup (`cosine >= 0.85`), CAG `<100K` `tool_result` router (`context_router.py`), `source_ids`/`frameworks` filters, eval-gated HyDE (vector-only, never citable), and auto 1-hop `expand_graph`.
    - **Sandboxed live QA bridge (`qa_kb.py run-qa`):** `src/execution/playwright_runner.py`, pre-built e-commerce QA playbooks (`storefront_e2e`, `admin_api` in `src/frameworks/playbooks.py`), and closed-loop failure triage + fix-confirmed lesson admission (`src/execution/triage_loop.py`).
  - **Phase 5 Production Hardening, Deep QA, Smart Checkout, Composer & KB Hygiene (Phases 5A–5F Built & Tested — 486 tests, 60 CLI commands, 25 PostgreSQL tables):**
    - **Phase 5A — v3.0 Hardening (`crag.py`, `sandbox.py`, `area_resolution.py`, `lesson_promotion.py`, `lesson_trust.py`):** Programmatic Abstention Lock + `temperature=0.0` verification paths, Fresh-Context Critic Gate (`support_check.py`), Corrective RAG (CRAG) reranker score loop + HyDE second-pass + Tiered CAG `<100K`, Strict Sub-Agent Context Isolation, 2-Confirmation Lesson Promotion + Auto-Quarantine + Trust Metadata, and Read-Only `<source_data>` sandboxing (`tests/test_phase5a_*.py`).
    - **Phase 5B — Operational Durability & Multimodal (`checkpoints.py`, `vision_triage.py`, `pdf_fallback.py`, `js_ts_treesitter.py`):** Step-level PostgreSQL checkpointing & interrupt/resume (`ingest_runs`, `ingest_checkpoints`, `ingest-runs`, `clear-stale-snapshots`), durable `chat --resume` + `chat-sessions`, Playwright Vision screenshot triage (`failure.png`), strict area ambiguity guard, Gate #6 PDF bookmark check + optional Tesseract/VLM OCR fallback, and JS/TS Tree-sitter pass (`tests/test_phase5b_durability.py`).
    - **Phase 5C — Deep QA Repo Knowledge Extraction (`ui_selector_extractor.py`, `schema_extractor.py`, `auth_guard_extractor.py`, `api_contract_extractor.py`, `test_environment.py`, `qa_wiki.py`):** UI selector/test-id maps, validation/regex boundary rules, DB migrations & state machines, cross-framework ACL `required_roles`, Git `fix:` churn hotspots, OpenAPI/GraphQL payload contracts, `modules/*.md` `risk_score` + QA Test Matrix, and `architecture/test_environment.md` (`tests/test_phase5c_*.py`).
    - **Phase 5D — Impact-Based Smart Checkout QA (`checkout_impact.py`, `playbooks.py`, `browser_session.py`, `price_math_oracle.py`, `checkout_executor.py`, `playwright_runner.py` facade, `triage_loop.py`):** Graph-impacted checkout test selection, pairwise Checkout Decision Matrix, deterministic Cart/Order Math Oracle, sandbox payment & async webhook interceptor, isolated cart/session reset fixtures, multi-layer blame-tracing, and 7-Step Checkout E2E gate (`tests/test_phase5d_*.py`).
    - **Phase 5E — Composer & Paid/Third-Party Plugin Intelligence (`composer_analyzer.py`):** 4-tier deterministic package classification (Core vs Custom vs Paid vs Free), selective `vendor/` plugin wiring (skipping `vendor/magento/*` core bloat), `sources/composer_manifest.md`, `customizations/PLUGIN_INVENTORY.md`, `custom_modules/`, and `third_party_plugins/` (`tests/test_phase5e_composer.py`).
    - **Phase 5F — Knowledge Hygiene & Automation (`glossary.py`, `reconciler.py`, `query_cache.py`, `chat_session.py`, `src/webhook/app.py`, `src/providers/embeddings.py`, `src/providers/usage_tracker.py`, see [10](docs/architecture/archive/10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md)):** human-approved `business_glossary` lexical/symbol query expansion + cold-start auto-drafting from **Composer, Schema/DB tables, BRD headings & code symbols** + auto post-publish `glossary-check`, report-only `reconcile` + `--repair` + separate capped `gc` (with automatic `valid_until` closure on retired snapshots), **nightly reconciliation cron (`serve-webhook` + `POST /maintenance/reconcile`)**, **post-test-run 2-confirmation auto-promotion (`record_test_run` → `lessons/*.md`)**, **parallel bulk embeddings (`64×4` NVIDIA, `100×4` OpenAI/Gemini sync + JSONL File Batch API for Gemini `files.upload`/`batches.create_embeddings` & OpenAI-compatible `files.create`/`batches.create` with automatic sync fallback + duplicate-text dedup)**, **non-blocking background `model_usage_log` token tracker (`token-usage` CLI)**, `fast_model` for Hinglish rewrite + opt-in shadow-mode logging, span timing & repeat-rate `telemetry`, opt-in exact-match re-verified `query_cache` (off by default, `grounded`-only), and token-triggered Step-1 tool-result clearing + durable `chat_turn_log` (`tests/test_phase5f_kb_improvements.py`, `tests/test_model_usage_log.py`). *(Optional / low priority for solo-dev: `.github/workflows/` CI gate — run `pytest` & `eval` locally instead.)*
    - **Open Outside Code (Live Ops & Tuning):** Live client-repo golden eval & threshold tuning (`tune-fusion --apply`), production PostgreSQL extensions (`pg_textsearch` BM25 + `pgvector >= 0.8.4`), live staging QA / tracker runs, and live Magento `bin/magento` oracle check + `framework-approve`.
- **Google ADK Multi-Agent Team (`qa_agent/`):**
  - **Fast Path (`--mode single`):** Single grounded `qa_knowledge_agent` using 5 read-only tools (`list_projects`, `search`, `read_source`, `graph`, `query_facts`).
  - **Parallel Team (`--mode team`):** `ParallelAgent([ba_specialist_agent, tech_lead_specialist_agent, qa_troubleshooter_agent])` → `solutions_architect_synthesizer`, all sharing one per-question Evidence Ledger.
  - **Auto Router (`--mode auto`) & `adk web .`:** Agent 7 (`qa_coordinator_agent`) routes simple lookups to the fast agent and complex design/audit/QA queries to the parallel team.

## Architecture Documentation

| Document | Contents |
|---|---|
| **[MASTER_GUIDE.md](docs/architecture/MASTER_GUIDE.md)** | **Start here.** One document that explains the whole project: how knowledge is built, stored, found and verified, framework packs and wiring, integrations and CLI, status, risks and the Phase 5F plan. 34 diagrams. Merges documents 00 to 10 and the reports; follows the code where they differ (Appendix A lists the differences) |
| [00_MASTER_ARCHITECTURE.md](docs/architecture/archive/00_MASTER_ARCHITECTURE.md) | **v3.0** Tri-Store architecture, closed-loop CRAG + Fresh-Context Critic flow, 14-folder Git wiki, dynamic providers, 6 senior-level anti-hallucination guardrails, and **Target Project Folder Structure** |
| [01_MULTI_AGENT_DESIGN.md](docs/architecture/archive/01_MULTI_AGENT_DESIGN.md) | **v3.0** 10-Agent specification, context-isolated parallel specialists (Evidence Ledger JSON), Fresh-Context Critic Gate (`temperature=0.0`), 2-Confirmation Lesson Gate, and read-only tool contracts |
| [02_DATA_SCHEMA_AND_RETRIEVAL.md](docs/architecture/archive/02_DATA_SCHEMA_AND_RETRIEVAL.md) | **v3.0** PostgreSQL 17 ER diagram & partitioning, trust/contradiction & checkpointing targets, 5 BRD per-page quality gates, CRAG hybrid search + reranker + evidence ledger |
| [03_IMPLEMENTATION_ROADMAP.md](docs/architecture/archive/03_IMPLEMENTATION_ROADMAP.md) | Phased delivery plan (Phases 1–4 Built & Tested → Phase 5 Senior-Level Production Hardening, 4-Step Execution Plan & Golden Eval `>= 95%` Gates) |
| [04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md](docs/architecture/archive/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md) | Framework detection from manifests, reusable framework packs, parallel `deep-research` + `framework-pack-synthesizer` fan-out, pack verification, and project conformance checks |
| [07_PHASE2_PHASE3_INTEGRATIONS.md](docs/architecture/archive/07_PHASE2_PHASE3_INTEGRATIONS.md) | Per-claim support check (with v3.0 Fresh-Context Critic & `temperature=0.0` target), reference-book mode and Teacher, webhook listener, generated tests, test-run feedback, PR review bot, Jira/Linear hooks, production gates |
| [06_AGENT_MCP_INTEGRATION.md](docs/architecture/archive/06_AGENT_MCP_INTEGRATION.md) | Connecting external MCP servers to the ADK agents through `agent_mcp.yaml` (allowlisted tools, `<source_data>` untrusted sandboxing target, secrets from `.env`, per-agent scope), and exposing the knowledge base as an MCP server |
| [05_MAGENTO2_WIRING_EXTRACTOR.md](docs/architecture/archive/05_MAGENTO2_WIRING_EXTRACTOR.md) | Magento 2 wiring problem, research on Graphify and existing tools, graph model, extractors for `di.xml` / events / routes / layout / `.phtml` / RequireJS, validation oracles (design) |
| [08_KB_GENERATION_RESEARCH_AND_RUNTIME_FLOW.md](docs/architecture/archive/08_KB_GENERATION_RESEARCH_AND_RUNTIME_FLOW.md) | **End-to-End Flow Guide:** 7-stage KB generation pipeline, 10-topic Framework Research scope, Before/After flow upgrades (Glossary, `reconcile`, Query Cache, `fast_model`, `graph.html`, `ask_loop.py`), and runtime Agent Q&A sequence |
| [09_KB_METHODS_MANAGEMENT_AND_RISK_ANALYSIS.md](docs/architecture/archive/09_KB_METHODS_MANAGEMENT_AND_RISK_ANALYSIS.md) | **Methods, Types, Accuracy & Risk Analysis:** All 3 storage planes & 12 data types, 10 ingestion/generation methods, 8 lifecycle controls, 6 retrieval ("get") methods, engineering proof of why results are accurate, and 8-item Risk Register with mitigations |
| [10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md](docs/architecture/archive/10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) | **Phase 5F design and evidence:** research-backed decisions (build / defer / redesign) for the business glossary, reconciliation and GC, caching, model routing, session compaction and the golden-set CI gate, each with a flow diagram, data model, failure modes and acceptance test; corrects unmeasured claims in earlier docs. Sources: `docs/research_notes/KB management improvements/` |
| [universal_knowledge_engine_multi_agent_system_architecture_execution_flow.md](docs/reports/universal_knowledge_engine_multi_agent_system_architecture_execution_flow.md) | **v3.0** Hinglish Master System Architecture & Execution Flow blueprint (CRAG Layer 6, Fresh-Context Critic Gate, `<source_data>` sandboxing, 2-Confirmation Quarantine Gate, Persistent Checkpointing) |

---

## Target Project Folder Structure

```text
QAAgenticAI/
│
├── storage/                                  # ═════ PLANE 1: Immutable Raw Store ═════
│   └── <project_id>/
│       ├── raw_docs/                         # Original 1000p Books (PDF), 400p BRDs, SRS
│       ├── git_mirror/                       # Git repo mirror (exact commit & branch history)
│       └── artifacts/                        # Extracted images, diagram bounding boxes, formula crops
│   └── _frameworks/<framework>/<version>/    # Framework pack sources: page snapshots (URL, fetch time, SHA-256)
│       └── pages/
│
├── database/                                 # ═════ PLANE 2: Canonical Machine Store (PostgreSQL 17+) ═════
│   ├── migrations/                           # PostgreSQL DDLs & schema versioning
│   │   ├── 001_source_units.sql              # Page-level doc units & AST symbol spans (hashes)
│   │   ├── 002_kg_graph.sql                  # Tree-sitter AST + framework wiring nodes & edges (scope = area, properties, provenance incl. ORACLE_CONFIRMED)
│   │   ├── 003_traceability.sql              # Doorstop-style links: REQ <-> Task <-> Commit <-> Test (tables: events, tasks, trace_links, lessons)
│   │   ├── 004_bitemporal_facts.sql          # Time-stamped facts, keyed by (project_id, fact_id) (valid_from, valid_until)
│   │   └── 005_hybrid_index.sql              # pgvector (halfvec) + BM25 + pg_trgm indices
│   ├── seeds/                                # Initial domain seeds & schema definitions
│   └── queries/                              # Optimized SQL routines (fast graph walk, suspect link check)
│
├── config/                                   # Central configuration & environments
│   ├── base.yaml                             # Global settings (chunk size, rate limits)
│   ├── models.yaml                           # Dynamic model registry (NVIDIA NIM, Gemini, OpenAI, Ollama)
│   ├── database.yaml                         # Postgres, Vector, Object Store endpoints
│   └── environments/
│       ├── development.yaml
│       ├── staging.yaml
│       └── production.yaml
│
├── knowledge/                                # ═════ PLANE 3: Git-Versioned Markdown Wiki ═════
│   └── <project_id>/                         # Human & Agent readable live projection
│       ├── PROJECT_OVERVIEW.md               # 100-200 lines: Architecture, tech stack & standing orders
│       ├── INDEX.md                          # Live catalog: article links, hashes & verification status
│       ├── schema.md                         # Section rules, ID conventions & domain glossary
│       ├── log.md                            # Append-only audit log: snapshot publishes & merge events
│       ├── sources/                          # One card per source (PDF hash, parser version, coverage)
│       ├── outline/                          # 1000p Books & 400p BRD hierarchical ToC trees
│       ├── architecture/                     # System topology, DB schemas, API & deployment maps
│       ├── modules/                          # Subsystem articles (NetworkX Louvain communities / framework modules)
│       ├── workflows/                        # End-to-end execution flows (Domain -> Flow -> Step)
│       ├── requirements/                     # Atomic REQ-* specs with BRD page pointers
│       ├── concepts/                         # Book concepts: theories, definitions, worked solutions
│       ├── tasks/                            # Active & completed tasks (linked to commits)
│       ├── decisions/                        # Architecture Decision Records (ADRs)
│       ├── customizations/                   # Framework wiring (overrides, plugins, observers, routes, frontend, problems) - cited file:line@commit
│       └── lessons/                          # Post-testing lessons (bugs, root cause, confirmation counters)
│   └── _frameworks/<framework>/<version>/    # Framework pack shared by every project on that version (built by `framework-research`, see docs/architecture/04)
│       ├── PACK.md  sources/  standards/  wiring/  testing/  security/
│       └── rules.yaml  wiring_spec.yaml  glossary.yaml    # rules.yaml is human-reviewed
│
├── prompts/                                  # ═════ Prompts & Schemas (Zero Python Code) ═════
│   ├── schemas/                              # Strict JSON/Pydantic output validation contracts
│   │   ├── qa_response.json
│   │   ├── worked_solution.json
│   │   └── test_failure_analysis.json
│   ├── system/                               # Base personas (Jinja2)
│   │   ├── qa_auditor.jinja2
│   │   ├── teacher_pedagogy.jinja2
│   │   └── code_analyst.jinja2
│   └── user_templates/                       # Dynamic prompt templates
│       ├── qa_grounded_answer.jinja2
│       └── generate_test_cases.jinja2
│
├── skills/                                   # ═════ Executable Micro-Capabilities ═════
│   ├── document_analysis/                    # Docling + PageIndex ToC + BRD EARS extractor
│   ├── code_intelligence/                    # Tree-sitter AST (+ PHP), framework wiring (Magento 2: di/events/routes/layout/RequireJS/KO) -> kg_edges
│   ├── framework_knowledge/                  # Framework detector + packs from official docs via the deep-research skill (src/frameworks, src/skill/deep-research)
│   ├── qa_verification/                      # Citation span verifier, suspect detector, lesson updater
│   └── teaching_pedagogy/                    # Step-by-step book problem solver
│
├── agents/                                   # ═════ Google ADK Agent Reasoning Loops ═════
│   ├── base_agent.py                         # Shared ADK grounding runner, ledger & tool bindings
│   ├── qa_agent.py                           # QA Agent Loop: Plan -> Search -> Verify -> Cite
│   ├── teacher_agent.py                      # Teacher Agent: ToC Navigate -> Read Spans -> Solve
│   └── debate_coordinator.py                 # Coordinator + ParallelAgent fan-out + synthesis
│
├── workflows/                                # ═════ Background Orchestration (Temporal / Async) ═════
│   ├── ingestion_workflow.py                 # Raw PDF/Book/Repo -> Docling/AST -> Database -> Wiki
│   ├── commit_sync_workflow.py               # GitHub Webhook -> Hash Diff -> Impact Linker
│   └── test_feedback_workflow.py             # Test Runner -> Lessons Update -> Auto-recompile
│
├── tools/                                    # Custom tool adapters & executions
│   ├── docling_parser.py                     # Docling PDF parser bridge
│   ├── tree_sitter_engine.py                 # Multi-language code parser
│   ├── repomix_packer.py                     # Context compression bridge
│   └── git_client.py                         # Git mirror & wiki commit/tag manager
│
├── mcp_servers/                              # Model Context Protocol (MCP) implementations
│   ├── codebase_mcp/                         # Code intelligence MCP server (server.py, tools.json)
│   └── knowledge_mcp/                        # Built: read-only KB MCP server (server.py, tools.json), registered in .mcp.json
│
├── evals/                                    # ═════ Quality Gates & Evaluation ═════
│   ├── benchmarks/                           # Synthetic benchmark datasets
│   ├── golden_datasets/                      # Ground-truth Q&A with exact spans (books + BRDs)
│   └── suites/                               # Faithfulness, citation accuracy, teacher & code nav suites
│
├── tests/                                    # Unit & integration tests (unit/, integration/)
├── scripts/                                  # Maintenance, seeding & migration CLI (bootstrap_project.py, reindex_full.py)
├── Dockerfile
├── docker-compose.yml                        # PostgreSQL 17+, Temporal, SeaweedFS, Redis
├── pyproject.toml
└── README.md
```

> **Note on Current Layout:** The active Phase 1 / 1.5 implementation runs cleanly under `src/`, `qa_agent/`, `data/`, and `tests/` and maps directly into the target structure above (see [00_MASTER_ARCHITECTURE.md §6](docs/architecture/archive/00_MASTER_ARCHITECTURE.md) for the exact 1-to-1 migration map). Framework-aware code lives in `src/frameworks/` (detector) and `src/ingestion/` (`php_analyzer.py`, `wiring_common.py`, `magento_wiring.py`, `magento_frontend.py`, `customizations.py`); design in [04](docs/architecture/archive/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md) and [05](docs/architecture/archive/05_MAGENTO2_WIRING_EXTRACTOR.md). Framework packs under `_frameworks/` are built on demand by `framework-research`. External MCP servers for the agents are configured in `agent_mcp.yaml` (code: `src/mcp_config.py`, see [06](docs/architecture/archive/06_AGENT_MCP_INTEGRATION.md)).

---

## Quick Start

### 1. Create virtual environment & install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# Known-good versions (Python 3.10, tested 2026-12-04): pip install -r requirements.lock.txt
# Tests need PostgreSQL 17 reachable with the DATABASE_URL in .env; they create and drop their own
# throwaway databases (qa_test_*), or set TEST_DATABASE_URL.

# Optional (recommended for full layout/table PDF parsing):
pip install docling
```

### 2. Configure `.env`
```powershell
Copy-Item .env.example .env
```
Edit `.env` with your local PostgreSQL connection string (`DATABASE_URL`) and your `NVIDIA_API_KEY` (and optionally `GEMINI_API_KEY` / `OPENAI_API_KEY`).

### 3. Initialize PostgreSQL Schema
```powershell
python qa_kb.py init-db
python qa_kb.py providers
```

### 4. Ingest a GitHub Repo + BRD into the same Project
```powershell
# Option A: Parallel Workflow 1 ingest (Agent 2 BRD || Agent 3 Code -> Atomic Snapshot)
python qa_kb.py ingest-project --project ecommerce --repo https://github.com/org/repo.git --brd path\to\BRD_v1.pdf --version v1

# Option B: Ingest separately (carry-forward preserves the other source atomically)
python qa_kb.py ingest-repo --project ecommerce --repo https://github.com/org/repo.git --compile-wiki
python qa_kb.py ingest-brd --project ecommerce --file path\to\BRD_v1.pdf --version v1

# Agent 6: Incremental Sync (rebuilds only modules affected by new Git commits)
python qa_kb.py sync-repo --project ecommerce

# Check Knowledge Base status
python qa_kb.py status --project ecommerce

# Interactive Visual Knowledge Graph (auto-generated as data/wiki/<project>/graph.html on every ingest/sync)
python qa_kb.py export-graph --project ecommerce
Start-Process data\wiki\ecommerce\graph.html
```

### 5. Interactive Q&A Loop (Script-Based Multi-Turn Chat)
Run the standalone loop script (defaults to `DEFAULT_PROJECT_SLUG` in `.env`, remembers conversation history across turns, and enforces Evidence Ledger citation verification on every answer):
```powershell
# Standalone Q&A loop script (recommended)
.\.venv\Scripts\python.exe ask_loop.py
.\.venv\Scripts\python.exe ask_loop.py --project student-skill-swap --mode auto

# Equivalent CLI command
.\.venv\Scripts\python.exe qa_kb.py chat --project student-skill-swap --mode auto
```
**Available commands inside the Q&A loop:**
- `/project <slug>` — Switch active Knowledge Base (e.g. `student-skill-swap`, `_fw_magento2_2_4`)
- `/mode <auto|single|team|teach>` — Switch between fast single agent, parallel BA+TechLead+QA team, or Teacher mode
- `/provider <nvidia|gemini|openai|ollama|default>` — Hot-swap LLM provider mid-session
- `/status` — Show active project snapshot & unit counts
- `/clear` — Start a fresh conversation session
- `exit` / `quit` — Exit the loop

### 6. One-Shot Ask, Living Memory, Framework Packs & ADK Web UI
```powershell
# Auto intent routing (simple -> fast single agent; design/audit/QA -> parallel BA+TechLead+QA team)
python qa_kb.py ask --project ecommerce --mode auto "Compare payment code against BRD requirements and highlight contradictions or risks"

# Force Parallel Multi-Agent Team (Agent 8 BA || Agent 9 Tech Lead || Agent 10 QA -> Synthesizer)
python qa_kb.py ask --project ecommerce --mode team "Design refund flow and check blast radius"

# Force Fast Single Agent or switch provider dynamically per command
python qa_kb.py ask --project ecommerce --mode single --provider gemini "List all API endpoints in this repository"

# Workflow 3 Living Memory (deterministic gatekeeper)
python qa_kb.py record-task --project ecommerce --id TASK-101 --title "Align refund window to 30 days" --reqs REQ-PAY-001
python qa_kb.py record-lesson --project ecommerce --module payments --symptom "14-day rejection" --root-cause "Hardcoded 14d limit in refund handler" --fix "Read 30d from config" --evidence "src/refund.py:42@abc1234" --test "tests/test_refund.py::test_30d" --verified

# Framework knowledge (Framework Knowledge Agent, Google ADK)
python qa_kb.py framework-detect --repo E:\path\to\repo
python qa_kb.py framework-research --framework magento2 --repo E:\path\to\repo --researcher-model <cheaper-model>
python qa_kb.py framework-status --framework magento2 --version 2.4
python qa_kb.py framework-approve magento2 2.4 <rule_id> --by "Your Name"
python qa_kb.py framework-verify --framework magento2 --version 2.4      # re-check the whole pack against the stored pages
python qa_kb.py framework-index --framework magento2 --version 2.4       # (re)index without new research
python qa_kb.py framework-check --project ecommerce                       # conformance against approved rules
python qa_kb.py ingest-book --project ecommerce --file book.pdf --title "Payments Handbook"
python qa_kb.py ask --project ecommerce --mode teach "Explain worked example 3.2 step by step"
python qa_kb.py generate-tests --project ecommerce --kind both
python qa_kb.py record-test-run --project ecommerce --junit report.xml --label build-42
python qa_kb.py review-pr --project ecommerce --repo owner/repo --pr 12            # add --post to comment
python qa_kb.py tracker-sync --project ecommerce --task TASK-101 --tracker jira     # add --apply to create
python qa_kb.py serve-webhook --port 8088                                          # needs WEBHOOK_SECRET and webhooks.yaml
python qa_kb.py push-wiki --project ecommerce --remote <team-kb-repo-url>
python qa_kb.py tune-fusion --project ecommerce --file golden.jsonl [--apply]
python qa_kb.py golden-draft --project ecommerce --out golden.jsonl            # draft golden file from the KB's own facts (review it)
python qa_kb.py smoke-test --project ecommerce --golden golden.jsonl            # Phase 1 gate (add --no-llm to skip model calls)
python qa_kb.py snapshots --project ecommerce                                   # archived snapshots
python qa_kb.py snapshot-show --project ecommerce --snapshot 3 --query endpoints # "as of" question
python qa_kb.py snapshot-rollback --project ecommerce --snapshot 3 [--wiki]
python qa_kb.py ann-status; python qa_kb.py create-ann-index --model <id>       # opt-in HNSW (pgvector >= 0.8.4)
python qa_kb.py framework-suggest-checks --framework magento2 --version 2.4
python qa_kb.py run-generated-tests --project ecommerce --base-url http://localhost:8000
python qa_kb.py promote-tests --project ecommerce --to ./tests
python qa_kb.py trace-links --project ecommerce --status suspect          # links whose end changed
python qa_kb.py trace-confirm --project ecommerce --link <link_id> --by "Your Name"
python qa_kb.py ask --project ecommerce --mode single "How should a plugin on a final method be handled in Magento?"  # uses scope=framework

# Phase 5F Knowledge Hygiene: Business Glossary, Reconciler/GC, Telemetry & Opt-In Exact Cache
# (Note: `glossary-propose` & `glossary-check` run automatically during ingest-repo / ingest-brd / ingest-project;
#  just inspect proposed terms and approve the ones you want!)
python qa_kb.py glossary-list --project ecommerce --status proposed
python qa_kb.py glossary-add --project ecommerce --term "COD Wallet" --maps-to symbol:CodLedgerAccount --maps-to path:apps/wallet/models.py --alias "cash on delivery wallet"
python qa_kb.py glossary-approve "COD Wallet" --project ecommerce --by "Your Name"
python qa_kb.py glossary-sync --project ecommerce
python qa_kb.py reconcile --project ecommerce                       # report-only by default
python qa_kb.py reconcile --project ecommerce --repair              # rebuild into a new atomic snapshot
python qa_kb.py gc --project ecommerce --action expire --retention-days 14 --max-share 0.20
python qa_kb.py gc --project ecommerce --action purge --max-share 0.20
python qa_kb.py telemetry --project ecommerce
python qa_kb.py ask --project ecommerce --cache "Where is settlement?"  # opt-in exact-match re-verified cache

# Auto Framework Research (set AUTO_FRAMEWORK_RESEARCH=true in .env or pass --auto-framework-research)
python qa_kb.py ingest-repo --project ecommerce --repo https://github.com/org/repo.git --auto-framework-research

# Benchmark Single vs Multi-Agent Team on Golden Questions
python qa_kb.py eval --project ecommerce --file docs/eval/golden_questions.example.jsonl --with-agent --mode single
python qa_kb.py eval --project ecommerce --file docs/eval/golden_questions.example.jsonl --with-agent --mode team

# Optional: Containerized Local Stack (PostgreSQL 17 + pgvector 0.8.7 + Playwright + LibreOffice + Webhook + MCP)
docker compose up -d --build

# Launch Google ADK Web UI (exposes Agent 7 Coordinator + Fast Agent + Parallel Team)
adk web .
```
Select `qa_agent` in the ADK Web UI dropdown and start chatting!

### 7. Agentic Test Generation (`testgen`)

The `testgen` command runs all 6 pipeline stages in one go:
**Context → Explorer → Designer → Judge → Executor (AI agent on Playwright MCP) → Report**

```bash
# All 6 stages: context, explore, design, judge, execute, report (default)
python qa_kb.py testgen \
  --project car \
  --task "Test the search feature: form hidden until toggle clicked; query under 3 chars shows validation; valid query filters and shows count; no-match shows empty state." \
  --url "http://127.0.0.1:PORT"

# Stop after stage 4 (cases.json only, browser never opens)
python qa_kb.py testgen \
  --project car \
  --task "..." \
  --url "http://127.0.0.1:PORT" \
  --no-execute

# Run stages 5-6 separately on an existing run folder
python qa_kb.py testgen-execute --run testgen_output/<run-folder>

# Re-run the judge on an edited cases.json
python qa_kb.py testgen-judge --run testgen_output/<run-folder>

# Re-render report.md from an existing execution.json (no browser)
python qa_kb.py testgen-report --run testgen_output/<run-folder>
```

**Output per run** (`testgen_output/<project>-<task>-<timestamp>/`):

| File | Stage | Contents |
|------|-------|----------|
| `requirements.json` | 1 | KB findings with citations |
| `ui_map.json` | 2 | Observed elements and interactions |
| `cases.json` | 3-4 | Approved test cases (source of truth) |
| `cases.md` | 3-4 | Human-readable cases |
| `artifacts/<case>/` | 5 | Evidence per case: steps, checks, console, network, screenshot, every browser call (`calls/`) and the executor's claims (`executor.json`) |
| `execution.json` | 5 | Per-case verdict: pass / fail_app_bug / fail_test_defect / blocked |
| `report.md` | 6 | Summary for people |

**Allowed hosts:** by default only `localhost` / `127.0.0.1`. Add `--allow-host staging.example.test` for non-localhost staging. Production hosts are refused.

**Rate limits:** default 2 LLM retries (`QA_LLM_RETRIES=2`). Override per run: `QA_LLM_RETRIES=4 python qa_kb.py testgen ...`
