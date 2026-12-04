# QAAgenticAI — Master Tri-Store Knowledge Base Architecture (v3.0 Hardened Specification)

> **Status:** Authoritative Engineering Specification (Phases 1–4 Built & Tested at `c0b2aafd` · **Phase 5 / v3.0 Senior-Level Production Hardening Target Defined**)  
> **Runtime Stack:** Python 3.10+ · Google ADK · PostgreSQL 17 (`pgvector`, `pg_trgm`, `pgcrypto`, `pg_textsearch` + Persistent Checkpointer) · Dynamic Multi-Provider Registry (NVIDIA NIM default, Gemini, OpenAI, Ollama) · Git-Versioned Markdown Wiki

---

## 1. Architectural Philosophy

AI coding & QA agents fail in production when knowledge is stored in a single flat vector store or unstructured Markdown dump:

- Raw files get overwritten or lost, breaking auditability.
- Version mixing (`BRD_v1` + `BRD_v2` or old/new Git commits) causes silent contradictions.
- LLM-generated summaries drift away from actual source code and introduce hallucinated symbol names or line numbers.

**QAAgenticAI solves this with a 3-Plane Coordinated Tri-Store Architecture**, where each plane has a single strict responsibility and **no plane silently overwrites another**:

```mermaid
flowchart LR
    subgraph P1["Plane 1: Immutable Raw Store (raw_store/)"]
        G["git_mirror/<br/>Exact Git Commit History"]
        B["brd/<br/>Original PDF/DOCX/MD + SHA-256"]
        BK["books/<br/>Reference Manuals & Textbooks"]
    end

    subgraph P2["Plane 2: Canonical State & Search (PostgreSQL 17)"]
        S["sources & snapshots<br/>Atomic Version Isolation"]
        U["knowledge_units + unit_embeddings<br/>LIST-Partitioned, pgvector halfvec"]
        KG["kg_nodes & kg_edges<br/>Built-in AST + Tree-sitter + Framework Wiring"]
        F["facts & outline_nodes<br/>Bi-Temporal + PageIndex ToC"]
    end

    subgraph P3["Plane 3: Git-Versioned Wiki (knowledge/)"]
        OV["PROJECT_OVERVIEW.md (<=150-200 lines)<br/>INDEX.md · schema.md · log.md"]
        MOD["sources/ · outline/ · architecture/<br/>modules/ · workflows/ · requirements/"]
        MEM["concepts/ · tasks/ · decisions/ · lessons/"]
    end

    P1 -->|"Deterministic Parsing<br/>(Secrets Gate + Page Gates + AST)"| P2
    P2 -->|"Verified Compilation<br/>(ETF + Citation Gate)"| P3
    P3 -.->|"Navigation Aid Only<br/>(Never Final Citation Authority)"| P2
    P1 -.->|"Final Verbatim Proof<br/>(file:line@commit / doc:source p.X-Y)"| P2
```

### Closed-Loop v3.0 Hardened Execution & Retrieval Flow (Built Core + Phase 5 Target)

Between **Hybrid Retrieval (`context_router.py` / `hybrid_search.py`)** and the **Multi-Agent Swarm**, v3.0 adds a closed-loop **CRAG Relevance Evaluator**, read-only **`<source_data>` sandboxing**, **Strict Sub-Agent Context Isolation**, and a **Fresh-Context Critic Gate**:

```mermaid
flowchart TD
    Q["User / QA Query<br/>(English or Hinglish)"] --> ROUTER["Tiered Context Router (context_router.py)<br/><100K tokens: CAG tool_result spans | >=100K: Hybrid RAG"]
    ROUTER -->|"Hybrid Search"| HS["hybrid_search.py<br/>BM25 + pg_trgm + Vector + Cross-Encoder Reranker"]
    HS --> CRAG{"CRAG Relevance Evaluator<br/>[Phase 5 Target]<br/>Top-3 Reranker Score >= Threshold?"}
    CRAG -->|"No (Pass 1)"| HYDE["HyDE Query Rewrite +<br/>Second-Pass Retrieval"]
    HYDE --> CRAG2{"Pass 2 Score >= Threshold?"}
    CRAG2 -->|"No"| ABS1["Hard Abstention / Clarification<br/>'No evidence found in the knowledge base.'"]
    CRAG -->|"Yes"| SB["Read-Only Input Sandboxing<br/>Wrap spans in untrusted &lt;source_data&gt; + trust_tier<br/>[Phase 5 Target]"]
    CRAG2 -->|"Yes"| SB
    ROUTER -->|"CAG &lt;100K"| SB
    SB --> SWARM["Context-Isolated Parallel Swarm<br/>BA || Tech Lead || Troubleshooter<br/>Emit Structured Evidence Ledger JSON (No Raw History)"]
    SWARM --> SYN["Solutions Architect Synthesizer<br/>(temperature=0.0 Target)"]
    SYN --> CRITIC{"Fresh-Context Critic Gate<br/>Citation Verifier + Blind (Claim + Span) Critic<br/>temperature=0.0 [Phase 5 Target]"}
    CRITIC -->|"Pass"| OUT["Grounded Response + Verbatim Citations"]
    CRITIC -->|"Fail (after 1 retry)"| ABS2["Programmatic Abstention Lock<br/>'No evidence found in the knowledge base.'"]
```

---

## 2. Plane-by-Plane Storage Contract

Root directory is configured via `DATA_DIR` in `.env`:
- **Local Windows Dev:** `DATA_DIR=./data`
- **Production Linux Server:** `DATA_DIR=/srv/knowledge_engine`

### Plane 1 — Immutable Raw Archive (`<DATA_DIR>/raw_store/<project_id>/`)

Never edited by any LLM or agent. Every ingested artifact is stored with its SHA-256 fingerprint and pinned version/commit.

```text
<DATA_DIR>/raw_store/<project_id>/
├── git_mirror/                  # Full checked-out Git mirror (preserves .git commit history AND allows direct AST/Tree-sitter/wiring parsing)
├── brd/                         # Original immutable BRD files (e.g., <sha12>_BRD_v1.pdf, converted PDF if DOCX)
├── books/                       # Large reference books, RFCs, compliance manuals (Built, Phase 2)
└── test_runs/<run_id>/          # Live Playwright/Pytest artifacts: junit.xml, console_logs.json, network_errors.json, dom_snapshot.html, failure.png, run_summary.json (Built, Phase 4C)
```

> **Engineering Note (Checked-out Mirror vs Bare Repo):** Using a checked-out mirror (`git_mirror/`) instead of a bare repo (`git_mirror.git/`) lets Tree-sitter, deterministic Python AST parsers, and framework wiring extractors read files directly on disk while retaining full `.git` history and exact `commit_sha` provenance. `read_source` still reads pinned commits via `git show <commit>:<path>`, never the working tree.

### Plane 2 — Canonical State & Hybrid Search Engine (`PostgreSQL 17+`)

Single local PostgreSQL 17 database (`qa_agentic_ai`) acting as both relational source of truth and hybrid retrieval engine:
- **Extensions:** `pgvector` (`halfvec`, exact scan today; opt-in HNSW via `create-ann-index` on pgvector `>= 0.8.4`), `pg_trgm` (trigram symbol search), `pgcrypto`, and `pg_textsearch` for BM25. Without `pg_textsearch` the lexical branch falls back to built-in full-text ranking, which is measurably weaker; every search result reports which engine ran.
- **Snapshots:** Ingestion writes go into a `building` snapshot and `active_snapshot_id` flips at the end inside the publish transaction (`snapshot_archive.py` archives the replaced snapshot for `snapshot-show` / `snapshot-rollback`).
- **Bi-Temporal History:** Superseded facts/units are never deleted — their `valid_until` timestamp is closed while the new snapshot opens a fresh record.
- **v3.0 Storage, Memory & Durability Rules (Phase 5 Hardening Targets):**
  - **2-Confirmation Lesson Promotion Rule & Auto-Quarantine:** New QA lessons start in PostgreSQL `lessons` with `status='candidate'` and are NOT promoted to active `knowledge/<project_id>/lessons/<module>.md` until confirmed across **at least 2 independent runs** (`confirmations >= 2`). Any subsequent contradiction (`contradictions > 0`) auto-quarantines the lesson out of active retrieval. *(Codebase today admits on 1 verified fail->pass run in `lesson_gate.py` + `triage_loop.py` with cosine `>= 0.85` dedup; 2-confirmation + auto-quarantine tightens this in Phase 5.)*
  - **Chunk & Fact Trust Columns:** Enforce `confidence_score`, `trust_tier` (`raw_authoritative` vs `derived_verified`), and `contradiction_count` across `knowledge_units` and `facts` / `bi_temporal_facts`.
  - **Persistent PostgreSQL Checkpointing:** Multi-turn QA triage and debugging sessions persist step-by-step LangGraph/agent state in PostgreSQL (alongside `snapshot_archive.py` rollback) so mid-run crashes resume cleanly from the last saved node without state corruption.
  - **Tiered CAG + CRAG Retrieval Routing (`context_router.py`):** Single-module scopes `< 100K` tokens use pre-cached CAG `tool_result` spans (once eval-validated), while larger multi-repo scopes run the CRAG hybrid search + reranker confidence loop.
  - **Project Business Glossary, Query Cache & Reconciliation (Phase 5F Targets; design and evidence in [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md)):**
    - `business_glossary` table (generated into `knowledge/<project_id>/glossary.md`) maps client/domain terms to modules, files, DB tables, and `REQ-*` IDs for query-time expansion. Entries are **human-approved** and validated against the active snapshot; the glossary is expansion only and never citable.
    - Answer cache (`query_cache`): **exact match only, off by default.** The key covers the project snapshot, framework-pack snapshots, glossary version, mode, scope, model, prompt version and settings; only `grounded` answers are stored, and every hit is re-verified against the cited spans. Speed and cost gains are **not yet measured** (doc 10 section 4).
    - `qa_kb.py reconcile` is **report-only by default**: it compares the mirror tip (ancestor check) and per-partition counts against the active snapshot; repair builds a new snapshot; expiry and purge are later, capped runs (doc 10 section 3).
- See [02_DATA_SCHEMA_AND_RETRIEVAL.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/02_DATA_SCHEMA_AND_RETRIEVAL.md) for the exact SQL DDL and retrieval pipeline, and [08_KB_GENERATION_RESEARCH_AND_RUNTIME_FLOW.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/08_KB_GENERATION_RESEARCH_AND_RUNTIME_FLOW.md) for the end-to-end KB generation, research, and agent runtime flow.

### Plane 3 — Git-Versioned Markdown Wiki (`<DATA_DIR>/knowledge/<project_id>/`)

A standalone local Git repository per project (never polluting the application's own code repository; optionally pushed to a dedicated team KB GitHub repo such as `org/<project>-kb`).

```text
<DATA_DIR>/knowledge/<project_id>/
├── PROJECT_OVERVIEW.md   # Strictly <=150-200 lines: stack, commands, architecture map, standing rules
├── INDEX.md              # Automated 1-line-per-article catalog with snapshot_id & verification status
├── schema.md             # Naming conventions, YAML frontmatter rules, provenance tags, glossary rules
├── log.md                # Append-only audit log of every ingest, snapshot publish, sync, and QA run
├── glossary.md           # Human-curated client/business term -> module/file/table dictionary (Phase 5F, synced with PostgreSQL business_glossary)
├── graph.html            # Self-contained offline interactive HTML5 Canvas Knowledge Graph (Built: auto-generated on ingest/sync + `qa_kb.py export-graph`)
├── sources/              # Source metadata cards (Git URL, Commit SHA, BRD SHA-256, page gate report); Phase 5E adds composer_manifest.md (Core vs Paid vs Free vs Custom counts)
├── outline/              # PageIndex hierarchical ToC trees with exact page ranges (BRDs & books)
├── architecture/         # System topology, API_CATALOG.md (contracts & error codes), DATA_MODELS.md, TECH_STACK.md; Phase 5C adds db_state_machines.md & test_environment.md
├── modules/              # One article per NetworkX Louvain community / framework module (Phase 5C adds risk_score, has_ui_selectors, required_roles frontmatter + ## QA Test Scenarios & Edge Cases [EXTRACTED])
├── workflows/            # End-to-end execution & business flows (Domain -> Route -> Service -> DB)
├── requirements/         # Atomic REQ-* specifications with BRD page pointers & code trace status
├── concepts/             # Cross-module patterns, domain definitions, textbook worked examples (concepts/<book>/<chapter>.md from `ingest-book`)
├── testplans/            # TP-<REQ>.md test plans generated from requirements (`generate-tests`)
├── tasks/                # One file per engineering/QA task (status, REQ link, PR/commit, test result)
├── decisions/            # Architecture Decision Records (ADRs) with context & rationale
├── customizations/       # Framework wiring found in the repo (overrides, plugins, observers, routes, frontend, problems), every row cited file:line@commit; Phase 5E adds PLUGIN_INVENTORY.md, custom_modules/, third_party_plugins/
└── lessons/              # Scoped root-cause & fix learnings from QA failures (with confirmation count)

<DATA_DIR>/knowledge/_frameworks/<framework>/<version>/   # Framework pack shared by all projects on that version (Built, on demand; e-commerce QA playbooks in src/frameworks/playbooks.py)
<DATA_DIR>/raw_store/_frameworks/<framework>/<version>/pages/   # Fetched official-doc snapshots (URL, fetch time, SHA-256)
```

---

## 3. Wiki File Format & Ownership Rules

Every compiled Markdown article in Plane 3 MUST include structured YAML frontmatter so agents and incremental sync pipelines can verify freshness deterministically:

```yaml
---
id: mod-auth-service
project_id: my-app
snapshot_id: 4
type: module               # source | outline | architecture | module | workflow | requirement | concept | task | decision | lesson
status: verified           # verified | draft | stale | quarantined
commit: a1b2c3d4e5
derived_from:
  - {path: src/auth/service.py, symbol: verify_token, body_hash: 9f8e7d6c5b4a, callers_hash: 1a2b3c4d5e6f, commit: a1b2c3d4e5}
---
```

### Folder Ownership & Lifecycle Matrix

| Path | Generated By | Phase | Updated On |
|---|---|---|---|
| `PROJECT_OVERVIEW.md` | Knowledge Compiler | Phase 1 (Built) | Every published snapshot (capped ≤200 lines) |
| `INDEX.md`, `schema.md`, `log.md` | Knowledge Compiler / Sync | Phase 1 (Built) | Every published snapshot / SDLC event |
| `sources/` | Ingestion & Security | Phase 1 (Built) | Every repo or document ingest |
| `outline/` | Document Analyst | Phase 1 (Built) | Every BRD or book ingest |
| `modules/` | Code Analyst + Compiler | Phase 1 (Built) · Phase 5C Enhanced | Repo ingest / incremental commit diff; **Phase 5C** populates `risk_score`, `has_ui_selectors`, `required_roles` frontmatter + `## QA Test Scenarios & Edge Cases [EXTRACTED]` matrix |
| `requirements/` | Document Analyst + Compiler | Phase 1 (Built) · Phase 5C Enhanced | BRD ingest / QA verification status update + extracted code validation/boundary constraints |
| `architecture/` | Code Analyst + Compiler | Phase 1.5 (Built) · Phase 5C Enhanced | Repo ingest (APIs, manifests, DB models); **Phase 5C** adds `db_state_machines.md`, API payload/error contracts, and `test_environment.md` seed profile |
| `workflows/` | Code Analyst + Compiler | Phase 1.5 | Repo + BRD cross-link compilation |
| `customizations/` | Framework wiring extractors + `customizations.py` + `composer_analyzer.py` | Phase 1.6 & 4A (Built: Magento 2 + Shopify, Shopware 6, Laravel/WP, Django/FastAPI, JS/TS) · Phase 5E Enhanced | Repo ingest / incremental sync; generated from graph edges only, never hand-edited; **Phase 5E** adds `PLUGIN_INVENTORY.md`, `custom_modules/`, and `third_party_plugins/` via selective `vendor/` scanning of classified paid/free plugins (skipping core framework bloat) |
| `_frameworks/<fw>/<ver>/` | Framework research fan-out (`deep-research` + `framework-pack-synthesizer` skills) + human review of `rules.yaml` + QA playbooks (`playbooks.py`) | Phase 1.6 & 4C (Built) · Phase 5D Enhanced | Framework version change or pack refresh; **Phase 5D** adds pairwise Checkout Decision Matrix, graph-impact checkout selection, math oracle, sandbox webhook checks, and isolated cart/session reset fixtures |
| `concepts/` | Document Analyst + Compiler | Phase 2 | Reference book / glossary ingest |
| `tasks/` | PM / Coordinator Agent | Phase 2 | Task creation, PR merge, QA run |
| `decisions/` | Solutions Architect / Humans | Phase 2 | Architecture Decision Record creation |
| `lessons/` | Troubleshooter / QA Agent | Phase 2 (Built) · Phase 5 Hardened | QA bug failure + verified root-cause fix (`admit_verified_fix`); **v3.0 Target:** stays `candidate` in PostgreSQL until **2 independent confirming runs** (`confirmations >= 2`), with auto-quarantine on contradiction |

---

## 4. Dynamic Multi-Provider Layer

All LLM, embedding, and reranker integrations are decoupled behind a dynamic configuration file ([providers.yaml](file:///e:/Django_project/internal/QAAgenticAI/providers.yaml)) and factory registry ([src/providers/registry.py](file:///e:/Django_project/internal/QAAgenticAI/src/providers/registry.py)):

- **Default Provider:** **NVIDIA NIM**
  - LLM: `nvidia/nemotron-3.5-super-vl-120b-a12b` (or `meta/llama-3.3-70b-instruct` via Google ADK `LiteLlm` OpenAI-compatible endpoint)
  - Adaptive Fast Tier *(Phase 5F, staged)*: `fast_model` in `providers.yaml` is first used only for the Hinglish/English query rewrite (never cited). Using it for `single` answers waits for the golden baseline and a shadow-mode comparison; `default_model` keeps `team` synthesis, audits and architecture reasoning (doc 10 section 5).
  - Embeddings: `nvidia/nemotron-3.5-embed-1b` (2048 dims, `passage` / `query` input types, with automatic HTTP 422 binary-bisection resilience)
  - Reranker: `nvidia/nemotron-3.5-rerank-1b`
- **Hot-Swappable Providers (zero code change):**
  - `gemini` (Google Gemini native ADK + `google-genai` embeddings)
  - `openai` (OpenAI GPT + `text-embedding-3-*`)
  - `ollama` (Local open-weight models via OpenAI-compatible endpoint)
  - Any custom OpenAI-compatible provider added to `providers.yaml` or registered at runtime via `registry.register_provider(...)`.
- **Independent Role Switching:** `.env` allows mixing providers per role (`ACTIVE_LLM_PROVIDER`, `ACTIVE_EMBED_PROVIDER`, `ACTIVE_RERANK_PROVIDER`), plus per-query CLI overrides (`--provider`, `--model`).

---

## 5. Mandatory Anti-Hallucination Rules (v3.0 Defense-in-Depth)

1. **Raw Source Is Final Authority:** Markdown wiki files are navigation aids only. Every factual claim in an answer MUST be backed by a raw span: `[path/to/file.py:10-45@commit]` or `[doc:<source_id> p.12-13]`. The agent copies these strings from tool results; it never composes them. A citation is accepted only if a tool actually returned that span during the same question (the evidence ledger), not merely because the file and line range exist.
2. **Strict Version & Snapshot Isolation:** Queries always filter by `project_id`, `snapshot_id = active_snapshot_id`, and `valid_until IS NULL`. `read_source` reads code with `git show` at the commit the active snapshot was built from, never from the working tree or a newer ingest. Never mix `BRD_v1` and `BRD_v2` or two different commits in one answer.
3. **Never Auto-Append Lessons to `PROJECT_OVERVIEW.md`:** `PROJECT_OVERVIEW.md` stays strictly ≤150–200 lines to prevent context bloat. `lessons/<module>.md` files are retrieved on demand only when an agent inspects that module.
4. **Bi-Temporal History (No Silent Deletes):** Historical requirements, code facts, and snapshots remain auditable via `valid_from` / `valid_until` timestamps and Git wiki commits.
5. **Programmatic Abstention Lock:** Enforced in code, not only in the prompt. Today, `grounding.py` retries once and replaces failed answers with `"No evidence found in the knowledge base."` (plus searched queries and failed citations). **v3.0 Hardening** locks `STRICT_GROUNDING=true` + `STRICT_SUPPORT=true` and `temperature=0.0` on factual Q&A, code analysis, and verification calls so if core cited `file:line@commit` or PDF page spans fail verification or fall below threshold, the pipeline deterministically returns `"No verified evidence found"` instead of risking an ungrounded rewrite. See 02, section 3.4.
6. **Fresh-Context Critic Gate (`temperature=0.0`):** `support_check.py` verifies claim-vs-span support. **v3.0 Hardening** hides the generator agent's reasoning trace completely and passes only `(Claim + Exact Source Span)` to an independent critic call at `temperature=0.0` to eliminate self-confirmation bias.
7. **CRAG Low-Confidence Fallback & Read-Only `<source_data>` Sandboxing:** Cross-encoder reranker scores are logged; if top-3 relevance falls below threshold, `hybrid_search.py` runs a HyDE query rewrite pass and re-retrieves before answering or abstaining. All retrieved repo comments, code, and PDF spans are wrapped in untrusted `<source_data>` delimiters so prompt injection cannot hijack agent instructions.
8. **Strict Sub-Agent Context Isolation & 2-Confirmation Lesson Gate:** Parallel specialists (`BA`, `Tech Lead`, `Troubleshooter`) search in isolated context windows and pass only a structured **Evidence Ledger JSON** (never raw chat history) to the Synthesizer. New QA lessons require **2 independent run confirmations** before promoting from `candidate` in PostgreSQL to active `lessons/<module>.md`, and auto-quarantine on contradiction.
9. **No Silent Degradation & Measure Before Changing:** If a search branch or the reranker fails, or the lexical branch runs on the weak fallback, the result says so in `engines` and `degraded`. Retrieval changes (CRAG threshold, HyDE, CAG `<100K`, auto 1-hop graph bundling, fusion weights) and multi-agent fan-outs are judged with `qa_kb.py eval` on a golden question set, not by inspection.
10. **Zero-Hallucination & Safe KB Update Problem-Solution Matrix (v3.0):**

| Problem / Failure Mode | Built Defense in QAAgenticAI (`c0b2aaf`) | Senior-Level v3.0 / Phase 5 Hardening |
|---|---|---|
| **1. Fake File, Line, or Page Citations** | Per-question **Evidence Ledger** (`evidence.py`) + **Citation Verifier** (`citation_verifier.py`) + 1 retry → programmatic abstention (`grounding.py`) | **Programmatic Abstention Lock:** Hard-code immediate `"No verified evidence found"` fallback when core claim spans fail; enforce `temperature=0.0` + multi-framework golden eval (`>=95%` accuracy, `0%` fabricated pass rate) |
| **2. Real Citation, Wrong Meaning (Misinterpretation)** | **Per-claim Support Check** (`support_check.py`: lexical overlap + embedding similarity + optional LLM judge) | **Fresh-Context Critic Gate:** Hide generator reasoning trace; send only `(Claim + Exact Source Span)` to independent critic at `temperature=0.0`; hard abstention on threshold fail |
| **3. Wrong Tool / Low Retrieval Confidence** | `context_router.py` (`<100K` CAG) + `hybrid_search.py` (BM25 + Vector + `pg_trgm` + Reranker) | **Corrective RAG (CRAG) Loop:** Log reranker top-3 scores; if below threshold, run HyDE query rewrite second pass; if still weak, abstain/ask clarification instead of guessing |
| **4. Context Rot & Token Bloat in Long Runs** | `PROJECT_OVERVIEW.md` cap (`<=200` lines, `safe_inline`) + `agents` role skills (`src/skill/`) | **Strict Sub-Agent Context Isolation:** Each parallel specialist (`BA`, `Tech Lead`, `Troubleshooter`) runs in an isolated context window and passes ONLY structured **Evidence Ledger JSON** (no raw chat history) to Synthesizer |
| **5. Flaky QA Tests / Memory Poisoning** | **Lesson Admission Gate** (`lesson_gate.py`) + `triage_loop.admit_verified_fix()` (fail→pass + cosine `>= 0.85` dedup) | **2-Confirmation Promotion Rule:** Keep new lessons in PostgreSQL `candidate` state until confirmed across `>= 2` independent runs; auto-quarantine on contradiction; wire **Playwright Vision screenshot triage** |
| **6. Prompt Injection via Untrusted Repo/Docs** | `secrets_gate.py` + `PROJECT_OVERVIEW.md` facts-only + CAG strictly in `tool_result` + allowlisted Playwright URLs | **Read-Only `<source_data>` Sandboxing:** Deterministically wrap all retrieved repo code, comments, PDF text, and MCP spans in `<source_data>` delimiters + add hostile-README/poisoned-source eval suite |
| **7. Mid-Run Crash / Session Loss or KB Drift** | Atomic `active_snapshot_id` cut-over, `snapshot_archive.py` rollback, `body_sha256` + `callers_sha256` diff (`sync_engine.py`), Doorstop suspect links (`lifecycle.py`) | **Persistent PostgreSQL Checkpointing:** Persist multi-turn LangGraph/ADK QA session state in PostgreSQL + atomic `snapshot_archive.py` rollback; test mid-run interrupt/resume; add SQL area composite index + Gate #6 OCR/VLM + JS/TS Tree-sitter |

---

## 6. Target Project Folder Structure

As QAAgenticAI scales from Phase 1 into the full production platform (10-Agent Google ADK team, Temporal background workflows, MCP servers, framework packs, and DeepEval/golden eval suites), the repository follows this modular layout:

```text
QAAgenticAI/
│
├── storage/                                  # ═════ PLANE 1: Immutable Raw Store ═════
│   └── <project_id>/
│       ├── raw_docs/                         # Original 1000p Books (PDF), 400p BRDs, SRS
│       ├── git_mirror/                       # Git repo mirror (exact commit & branch history)
│       └── artifacts/                        # Extracted images, diagram bounding boxes, formula crops
│
├── database/                                 # ═════ PLANE 2: Canonical Machine Store (PostgreSQL 17+) ═════
│   ├── migrations/                           # PostgreSQL DDLs & schema versioning
│   │   ├── 001_source_units.sql              # Page-level doc units & AST symbol spans (hashes)
│   │   ├── 002_kg_graph.sql                  # Built-in AST / Tree-sitter + framework wiring nodes & edges (EXTRACTED/INFERRED/ORACLE_CONFIRMED)
│   │   ├── 003_traceability.sql              # Doorstop-style links: REQ <-> Task <-> Commit <-> Test
│   │   ├── 004_bitemporal_facts.sql          # Time-stamped facts (valid_from, valid_until, scope)
│   │   └── 005_hybrid_index.sql              # pgvector (halfvec) + BM25 (pg_textsearch) + pg_trgm indices
│   ├── seeds/                                # Initial domain seeds & schema definitions
│   └── queries/                              # Optimized SQL routines (fast graph walk, suspect link check)
│   # Logical tables managed in PostgreSQL 17+:
│   #   sources & knowledge_units · kg_nodes & kg_edges · cross_repo_edges · trace_links ·
│   #   facts (bi-temporal) · events (append-only) · tasks · lessons · test_runs · unit_embeddings · eval_questions & eval_runs
│
├── config/                                   # Central configuration & environments
│   ├── base.yaml                             # Global settings (chunk size, rate limits)
│   ├── models.yaml                           # Dynamic provider & model registry (NVIDIA NIM, Gemini, OpenAI, Ollama)
│   ├── database.yaml                         # PostgreSQL 17+, Vector, Object Store endpoints
│   └── environments/
│       ├── development.yaml
│       ├── staging.yaml
│       └── production.yaml
│
├── knowledge/                                # ═════ PLANE 3: Git-Versioned Markdown Wiki ═════
│   └── <project_id>/                         # Human & Agent readable live projection
│       ├── PROJECT_OVERVIEW.md               # 100-200 lines: Architecture, tech stack & standing orders
│       ├── INDEX.md                          # Live catalog: every article link, hash & status
│       ├── schema.md                         # Section rules, ID conventions & domain glossary
│       ├── log.md                            # Append-only audit log: snapshot publishes & merge events
│       ├── sources/                          # One card per source (PDF hash, parser version, coverage)
│       ├── outline/                          # Hierarchical PageIndex ToC trees for BRDs & 1000p books
│       ├── architecture/                     # System topology, DB schemas, API & deployment maps
│       ├── modules/                          # Subsystem articles (NetworkX Louvain communities / framework modules)
│       ├── workflows/                        # End-to-end execution flows (Domain -> Flow -> Step)
│       ├── requirements/                     # Atomic REQ-* specs with BRD page pointers
│       ├── concepts/                         # Book concepts: theories, definitions, worked solutions
│       ├── tasks/                            # Active & completed tasks (linked to REQ-* & commits)
│       ├── decisions/                        # Architecture Decision Records (ADRs)
│       ├── customizations/                   # Framework wiring: overrides, plugins, observers, routes, frontend, problems (cited file:line@commit)
│       └── lessons/                          # Post-testing lessons (bugs, root cause, confirmation counters)
│   └── _frameworks/<framework>/<version>/    # Framework pack shared across projects (PACK.md, standards/, wiring/, rules.yaml, wiring_spec.yaml, playbooks/ [Phase 4]) - built on demand
│
├── prompts/                                  # ═════ Prompts & Output Schemas (Zero Python Code) ═════
│   ├── schemas/                              # Strict JSON/Pydantic output validation contracts
│   │   ├── qa_response.json                  # QA Agent output contract (citations, confidence, spans)
│   │   ├── worked_solution.json              # Teacher Agent step-by-step solution contract
│   │   └── test_failure_analysis.json        # Test failure root-cause analysis contract
│   ├── system/                               # Base personas (Jinja2)
│   │   ├── qa_auditor.jinja2                 # QA Agent Core Persona (Rigorous, Source-Grounded)
│   │   ├── teacher_pedagogy.jinja2           # Teacher persona (1000p book explanations)
│   │   └── code_analyst.jinja2               # AST & Graph reasoning persona
│   └── user_templates/                       # Dynamic prompt templates
│       ├── qa_grounded_answer.jinja2         # Exact context injection with [EXTRACTED] evidence
│       └── generate_test_cases.jinja2        # Requirement-to-test-case generation prompt
│
├── skills/                                   # ═════ Executable Micro-Capabilities ═════
│   ├── document_analysis/
│   │   ├── SKILL.md
│   │   ├── parse_1000p_book.py               # Docling + PageIndex ToC generator
│   │   └── extract_brd_specs.py              # BRD EARS / REQ-* extractor
│   ├── code_intelligence/
│   │   ├── SKILL.md
│   │   ├── ast_tree_sitter.py                # Python AST + Tree-sitter symbol & caller-graph generator
│   │   └── wiring_extractors.py              # Multi-framework wiring extractors (Built: Magento 2, Shopify, Shopware 6, Laravel/WP, Django/FastAPI, JS/TS)
│   ├── qa_verification/                      # QA Agent Specific Skills
│   │   ├── SKILL.md                          # QA verification rules (citation ledger, source check)
│   │   ├── verify_citation_spans.py          # Page/line & evidence ledger span verifier
│   │   ├── trace_suspect_detector.py         # Flags suspect requirements when code changes
│   │   └── ace_lesson_updater.py             # Test pass/fail -> lessons/ updater
│   └── teaching_pedagogy/
│       ├── SKILL.md
│       └── generate_worked_solution.py       # Step-by-step book problem solver
│
├── agents/                                   # ═════ Google ADK Agent Reasoning Loops ═════
│   ├── base_agent.py                         # Shared ADK grounding runner, ledger & tool bindings
│   ├── qa_agent.py                           # QA Agent Loop: Plan -> Search -> Verify -> Cite
│   ├── teacher_agent.py                      # Teacher Agent: ToC Navigate -> Read Spans -> Solve
│   └── debate_coordinator.py                 # Coordinator + ParallelAgent fan-out + consensus synthesis
│
├── workflows/                                # ═════ Background Orchestration (Temporal / Async) ═════
│   ├── ingestion_workflow.py                 # Raw PDF/Book/Repo -> Docling/AST -> Database -> Wiki
│   ├── commit_sync_workflow.py               # GitHub Webhook -> Hash Diff -> Impact Linker
│   └── test_feedback_workflow.py             # Test Runner -> Lessons Update -> Auto-recompile
│
├── tools/                                    # Custom tool adapters & low-level executions
│   ├── docling_parser.py                     # Docling PDF parser bridge
│   ├── tree_sitter_engine.py                 # Multi-language code parser (Python, PHP, JS/TS)
│   ├── repomix_packer.py                     # Context compression bridge
│   └── git_client.py                         # Git mirror & wiki commit/tag manager
│
├── mcp_servers/                              # Model Context Protocol (MCP) implementations
│   ├── codebase_mcp/                         # Code intelligence MCP server
│   │   ├── server.py
│   │   └── tools.json
│   └── knowledge_mcp/                        # Wiki & Tri-Store read-only query server
│       ├── server.py
│       └── tools.json
│
├── evals/                                    # ═════ Quality Gates & Evaluation ═════
│   ├── benchmarks/                           # Synthetic benchmark datasets
│   ├── golden_datasets/                      # Curated ground-truth Q&A with exact spans
│   │   ├── 1000p_book_qa_golden.json         # Textbook Q&A with exact page spans
│   │   └── brd_requirements_golden.json      # BRD & code ground truth
│   └── suites/                               # Automated evaluation runners (Wilson CI / DeepEval)
│       ├── test_qa_faithfulness.py           # Faithfulness, grounding & abstention test
│       ├── test_citation_accuracy.py         # 100% ledger citation match check
│       ├── test_teacher_agent.py             # Worked-example accuracy checks
│       └── test_code_navigation.py           # Graph & symbol navigation recall checks
│
├── tests/                                    # Unit & integration tests
│   ├── unit/
│   └── integration/
│
├── scripts/                                  # Maintenance, seeding, and migration CLI
│   ├── bootstrap_project.py                  # Initialize new project in Tri-Store
│   └── reindex_full.py                       # Force full re-indexing of a codebase
│
├── Dockerfile
├── docker-compose.yml                        # PostgreSQL 17 (pgvector + pg_textsearch), Temporal, SeaweedFS, Redis
├── pyproject.toml                            # Package & dependency definitions
└── README.md
```

### Current Implementation → Target Folder Mapping

The working Phase 1 / 1.5 codebase currently lives under compact `src/`, `qa_agent/`, and `data/` folders and maps 1-to-1 into the target layout above as components mature:

| Target Directory | Current Location in Workspace |
|---|---|
| `storage/<project>/` | `data/raw/<project>/` (configured via `DATA_DIR`) |
| `knowledge/<project>/` | `data/wiki/<project>/` (configured via `DATA_DIR`) |
| `database/` | `src/db/` ([schema.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/schema.py), [repository.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/repository.py), [connection.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/connection.py)) |
| `config/` | `providers.yaml`, `agent_mcp.yaml` (external MCP servers for agents, loaded by `src/mcp_config.py`), `.env`, [src/config.py](file:///e:/Django_project/internal/QAAgenticAI/src/config.py) |
| `agents/` | `qa_agent/` ([agent.py](file:///e:/Django_project/internal/QAAgenticAI/qa_agent/agent.py), [qa_agent/team/](file:///e:/Django_project/internal/QAAgenticAI/qa_agent/team/orchestrator.py)) |
| `skills/` & `tools/` | `src/ingestion/`, `src/retrieval/`, `src/skill/` |
| `skills/code_intelligence/` (framework wiring) | `src/ingestion/php_analyzer.py`, `wiring_common.py`, `magento_wiring.py`, `magento_frontend.py`, `customizations.py` |
| `skills/framework_knowledge/` | `src/frameworks/` (`detector.py`, `registry.py`, `snapshots.py`, `briefs.py`, `pack.py`, `pack_index.py`) and the ADK agent in `qa_agent/framework_team/` |
| `workflows/` (webhook, book, tests) | `src/webhook/app.py` (listener), `src/ingestion/book_ingestor.py`, `src/ingestion/wiki_sync.py`, `src/qa_gen/` (`test_generator.py`, `test_feedback.py`) |
| `tools/` (integrations) | `src/integrations/` (`github.py`, `pr_review.py`, `trackers.py`), `src/retrieval/support_check.py`, `src/eval/tune.py` |
| `agents/` (Teacher) | `qa_agent/team/teacher.py` |
| `mcp_servers/knowledge_mcp/` | Built: `mcp_servers/knowledge_mcp/server.py`, registered in `.mcp.json`; plugin manifest `.claude-plugin/plugin.json` |
| `workflows/` | [src/ingestion/pipeline.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/pipeline.py), [src/ingestion/sync_engine.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/sync_engine.py), [src/ingestion/living_memory.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/living_memory.py) |
| `evals/` | [src/eval/harness.py](file:///e:/Django_project/internal/QAAgenticAI/src/eval/harness.py), `docs/eval/` |
| `prompts/`, `mcp_servers/`, `scripts/`, `Dockerfile` | Planned for Phase 2 / 3 |
