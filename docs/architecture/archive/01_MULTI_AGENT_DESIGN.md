# QAAgenticAI — 10-Agent Team & Google ADK Workflow Specification (v3.0)

> **Design Principle:** Use **deterministic zero-LLM Python engines** wherever static parsing, hashing, graph math, or verification suffices; reserve **LLM agents (Google ADK)** for synthesis, reasoning, multi-source correlation, and interactive problem-solving.  
> **v3.0 Hardening Contract:** Factual Q&A, code analysis, and critic verification enforce `temperature=0.0`, `<source_data>` read-only sandboxing, CRAG low-confidence retry, strict sub-agent context isolation (Evidence Ledger JSON only), and a Fresh-Context Critic Gate.

---

## 1. The 10-Agent Team

The system is organized into two distinct groups:
- **Group A (6 Backend Knowledge Construction & Maintenance Agents):** Build, verify, and incrementally synchronize the Tri-Store.
- **Group B (4 User & SDLC Execution Agents):** Consume the verified Tri-Store via read-only tools to answer questions, design systems, audit BRDs, and troubleshoot QA issues.

### Group A: Knowledge Construction & Maintenance Agents (Backend Pipeline)

| # | Agent Name | Execution Type | Core Responsibility | Output / Deliverable | Code Module |
|---|---|---|---|---|---|
| **1** | **Ingestion & Security Agent** | Deterministic Python | Receives Git repos, BRDs, and reference books; computes SHA-256 fingerprints; quarantines `.env`, private keys, and secrets before parsing. | Clean raw files in `raw_store/<project>/` + `sources/*.md` metadata cards. | [git_ingestor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/git_ingestor.py), [secrets_gate.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/secrets_gate.py) |
| **2** | **Document & Book Analyst Agent** | Deterministic Python (Docling / pypdf + 5 Gates) | Converts DOCX→PDF (LibreOffice), parses PDFs/DOCX/MD, runs 5 per-page quality gates against PDF text layer, builds PageIndex ToC tree, extracts atomic `REQ-*` items. | `outline/*.md`, `outline_nodes`, `requirements/REQ-*.md`, page-grounded `brd_chunk` units. | [brd_parser.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/brd_parser.py) |
| **3** | **Code & Graph Analyst Agent** | Deterministic Python (AST + Tree-sitter + NetworkX + Multi-Framework Wiring Extractors) | Runs zero-LLM Python AST, Tree-sitter PHP, and deterministic wiring extractors for **Magento 2, Shopify, Shopware 6, Laravel/WordPress, Django/FastAPI, and React/Next/Express/NestJS/Angular** + Louvain clustering + cross-repo `api_contract_link`; computes `body_sha256` & `callers_sha256`; extracts API endpoints & manifests. *(Graphify CLI is not used.)* **Phase 5C/5E Target:** extract UI selectors (`data-testid`/`name`/`id`/form `action`), validation/regex boundary rules, multi-framework DB migrations & order/payment state machines, cross-framework ACL `required_roles`, Git `fix:` churn hotspots, OpenAPI/GraphQL payload & error contracts, plus **Composer & Paid/Third-Party Plugin Intelligence** (`composer_analyzer.py` classifying `core_framework` / `custom_module` / `paid_plugin` / `free_plugin` for selective `vendor/` `di.xml`/`events.xml`/`routes.xml`/`system.xml`/`db_schema.xml` indexing). | `kg_nodes`, `kg_edges`, `cross_repo_edges`, logical module communities, endpoint/manifest `facts`, (`ui_selectors`, plugin inventory, and risk/ACL metadata in Phase 5C/5E). | [code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py), [framework_wiring.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/framework_wiring.py) |
| **4** | **Knowledge Compiler Agent** | Deterministic + Optional LLM (NVIDIA NIM default) | Compiles structured Markdown wiki articles (`PROJECT_OVERVIEW.md`, `INDEX.md`, `architecture/`, `modules/`, `workflows/`, `requirements/`, `concepts/`) with `derived_from` hashes and contextual search chunks. **Phase 5C/5E Target:** populate `risk_score` / `has_ui_selectors` / `required_roles` frontmatter, `## QA Test Scenarios & Edge Cases [EXTRACTED]` matrix per module, `architecture/db_state_machines.md`, `architecture/test_environment.md`, `sources/composer_manifest.md`, `customizations/PLUGIN_INVENTORY.md`, `customizations/custom_modules/`, and `customizations/third_party_plugins/`. | Draft wiki articles + `wiki_chunk` units for hybrid search. | [wiki_compiler.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/wiki_compiler.py) |
| **5** | **Citation & Fact Verifier Agent** | Deterministic Gatekeeper | Validates every compiled article (ETF entity-existence check against the code graph) and every agent answer: each citation must match a span the tools returned during that question (the evidence ledger). Answers that fail are retried once and then replaced by an abstention. | Promotes articles to `status: verified` OR rejects with exact error list (max 2 compiler retries before `status: draft` quarantine). For answers: `grounded`, `abstained` or `rejected`. | [wiki_compiler.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/wiki_compiler.py), [citation_verifier.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/citation_verifier.py) |
| **6** | **Sync & Impact Agent** | Deterministic Hash-Diff Engine | Triggered on Git commit/webhook, BRD v2 upload, or QA test result; diffs `body_sha256` & `callers_sha256` and traverses reverse dependencies to mark only affected modules/requirements `stale` and rebuild incrementally. | Incremental `snapshots` publish + updated `INDEX.md` & `log.md`. | [pipeline.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/pipeline.py) *(Phase 1.5 incremental diff)* |

---

### Group B: Execution & Problem-Solving Agents (Google ADK Team)

| # | Agent Name | Google ADK Role | Core Responsibility | Primary KB Artifacts & Tools |
|---|---|---|---|---|
| **7** | **Project Coordinator & PM Agent** | Root `LlmAgent` / Router | Reads `PROJECT_OVERVIEW.md`, classifies intent (Quick Q&A, BRD Audit, Architecture Design, Bug Investigation, Book Teaching), routes simple questions directly or fans out complex tasks to specialists. | `PROJECT_OVERVIEW.md`, `INDEX.md`, `tasks/`, `list_projects` |
| **8** | **Business Analyst (BA) Agent** | Specialist `LlmAgent` (Parallel branch) | Analyzes BRD specs, business rules, edge cases, acceptance criteria, and BRD-vs-Code contradictions. | `outline/`, `requirements/`, `workflows/`, `search(scope="brd")`, `query_facts("requirements")` |
| **9** | **Solutions Architect & Tech Lead Agent** | Specialist `LlmAgent` (Parallel branch + Synthesizer) | Produces system design, API/DB change plans, call-graph blast-radius analysis, and step-by-step technical implementation plans. | `architecture/`, `modules/`, `decisions/`, `graph(...)`, `read_source(...)`, `query_facts("endpoints")` |
| **10** | **Troubleshooter, QA & Teacher Agent** | Specialist `LlmAgent` (Parallel branch / Teaching mode) | Investigates bugs, validates live/code behavior, records root-cause learnings in `lessons/`, and teaches step-by-step worked examples from 1000-page reference books. | `lessons/`, `concepts/`, `modules/`, `read_source(...)`, `search(scope="all")` |

> **Phase 1 Optimization:** In Phase 1, a single grounded Google ADK `LlmAgent` ([qa_agent/agent.py](file:///e:/Django_project/internal/QAAgenticAI/qa_agent/agent.py)) handles direct repo + BRD Q&A cleanly and cheaply. In Phase 2, the Coordinator adds Google ADK `ParallelAgent` + `SequentialAgent` fan-out for complex multi-domain requests.
>
> **Gate for the fan-out:** it ships only if `qa_kb.py eval --with-agent` shows it beats the single agent on the same golden questions (higher evidence hit, no worse abstention) by more than the confidence interval. Published benchmarks do not show complex scaffolds consistently beating a simple tool loop, and three parallel specialists cost roughly three times the tokens.
>
> **Teacher mode (Agent 10, teaching branch):** `qa_agent/team/teacher.py`, reached by `ask --mode teach` or by `auto` for book questions. It navigates the outline, reads the exact book pages with `read_source`, teaches in numbered cited steps and states when the book has no worked solution. Details: [07](07_PHASE2_PHASE3_INTEGRATIONS.md).
>
> **Write boundary:** Group B agents read through the tools and never write to the wiki or database directly. Where a row above says an agent "records" something (tasks, decisions, lessons, glossary terms), it emits a proposal event that the deterministic pipeline admits or rejects.
>
> **Interactive Q&A & Phase 5F Runtime Upgrades:** Interactive multi-turn terminal Q&A runs via `ask_loop.py` / `qa_kb.py chat` (`qa_agent/chat_session.py`, ADK `InMemorySessionService` with fresh per-turn Evidence Ledger). Phase 5F adds a snapshot-pinned `query_cache` check (grounded answers only), project `business_glossary` query expansion, and adaptive `fast_model` vs `default_model` routing before calling specialists. Full end-to-end pipeline & runtime sequence: [08_KB_GENERATION_RESEARCH_AND_RUNTIME_FLOW.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/08_KB_GENERATION_RESEARCH_AND_RUNTIME_FLOW.md).
>
> **v3.0 Context Isolation & Input Sandboxing (Phase 5 Hardening Target):**
> - **Read-Only `<source_data>` Sandboxing:** All retrieved repo code, comments, PDF text, and MCP snippets are wrapped in `<source_data>` untrusted delimiters before entering any agent prompt.
> - **Strict Sub-Agent Context Isolation:** Each parallel specialist (`ba_specialist_agent`, `tech_lead_specialist_agent`, `qa_troubleshooter_agent`) searches inside its own isolated context window and passes ONLY a structured **Evidence Ledger JSON** (`claims`, `exact_spans`, `tool_queries`) to `solutions_architect_synthesizer` — never raw chat history or verbose search dumps.
> - **Persistent PostgreSQL Checkpointing:** Multi-turn QA triage and debugging sessions persist step-by-step state in PostgreSQL so mid-run crashes resume cleanly from the last saved node without corrupting state.
>
> **Dedicated Agent Skills (`src/skill_loader.py` + `src/skill/`):** Every Google ADK agent loads its role instructions from a version-controlled `SKILL.md` (single source of truth shared with `.claude-plugin/plugin.json`):
> - `qa_knowledge_agent` → `src/skill/qa-knowledge/SKILL.md`
> - `qa_coordinator_agent` → `src/skill/qa-coordinator/SKILL.md`
> - `ba_specialist_agent` → `src/skill/ba-analyst/SKILL.md`
> - `tech_lead_specialist_agent` → `src/skill/tech-lead-architect/SKILL.md`
> - `qa_troubleshooter_agent` → `src/skill/qa-troubleshooter/SKILL.md`
> - `solutions_architect_synthesizer` → `src/skill/solutions-synthesizer/SKILL.md`
> - `teacher_agent` → `src/skill/book-teacher/SKILL.md`
> - `framework_researcher` / `report_writer` → `src/skill/deep-research/references/{researcher,report-writer}.md`
> - `pack_synthesizer` → `src/skill/framework-pack-synthesizer/SKILL.md`
>
> **Framework knowledge (Phase 1.6):** a second pipeline identifies the framework of a repository and builds a reusable framework pack with a parallel research fan-out (Framework Detector, Research Coordinator, parallel Researchers, Report Writer, Pack Synthesizer, Pack Verifier, Conformance Runner). Together these form one logical **Framework Knowledge Agent**: it researches a framework in depth (coding structure, how it works, how customization is done, testing, security, upgrades) and stores the result once, so the QA agent can answer "how does this framework behave" from stored official pages instead of memory. Status: built in `src/frameworks/` and `qa_agent/framework_team/` (including the Conformance Runner) and run with `qa_kb.py framework-research` / `framework-check`; first live run documented in doc 04, section 12. The research step runs the repository's `deep-research` skill and `framework-pack-synthesizer` skill. See [04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md); the Magento 2 wiring extractor is specified in [05_MAGENTO2_WIRING_EXTRACTOR.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/05_MAGENTO2_WIRING_EXTRACTOR.md).
>
> **Live QA Execution Bridge (Phase 4C Built · Phase 5D Checkout Hardened):** Agent 10 (`qa_troubleshooter_agent`) pairs with the sandboxed `src/execution/playwright_runner.py`, e-commerce QA `src/frameworks/playbooks.py` (`storefront_e2e`, `admin_api`), and `src/execution/triage_loop.py` under the Rule of Two (allowlisted staging/localhost URLs only, zero direct wiki writes; failures capture `junit.xml`, `console_logs.json`, `network_errors.json`, `dom_snapshot.html`, `failure.png` and emit candidate events; `admit_verified_fix()` promotes a lesson through `lesson_gate.py` + cosine `>= 0.85` dedup ONLY after a fix passes re-run). Phase 5 adds multimodal Vision screenshot analysis for UI-only defects, plus **Phase 5D Impact-Based Smart Checkout Testing** (graph-affected checkout filtering in `test_generator.py`, pairwise checkout decision matrix in `playbooks.py`, deterministic cart/order math oracle, sandbox payment/webhook interception, isolated cart/session reset fixtures, and the 7-step checkout deployment gate). See [03_IMPLEMENTATION_ROADMAP.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/03_IMPLEMENTATION_ROADMAP.md).

---

## 2. End-to-End Agentic Workflows

### Workflow 1: Knowledge Creation Flow (New Repo, BRD, or Book)

```mermaid
flowchart TD
    IN["New Source<br/>(GitHub Repo / BRD PDF-DOCX / Book)"] --> A1["Step 1 [Sequential]<br/>Agent 1: Ingestion & Security<br/>SHA-256 + Raw Archive + Secrets Gate"]
    A1 --> A2["Step 2A [Parallel]<br/>Agent 2: Document & Book Analyst<br/>Docling + 5 Page Gates + PageIndex + REQ-*"]
    A1 --> A3["Step 2B [Parallel]<br/>Agent 3: Code & Graph Analyst<br/>AST + Tree-sitter + Wiring + Louvain + Hashes"]
    A2 --> A4["Step 3 [Sequential]<br/>Agent 4: Knowledge Compiler<br/>Generate modules/, outline/, architecture/,<br/>workflows/, requirements/ + Hybrid Chunks"]
    A3 --> A4
    A4 --> A5{"Step 4 [Sequential]<br/>Agent 5: Citation & Fact Verifier<br/>(ETF + Line/Page Bounds Gate)"}
    A5 -->|"FAIL (retry < 2)"| A4
    A5 -->|"FAIL (retry == 2)"| Q["Mark status: draft<br/>Log unverified entities"]
    A5 -->|"PASS"| A6["Step 5 [Atomic Publish]<br/>Agent 6: Sync & Impact<br/>Flip active_snapshot_id in PostgreSQL +<br/>Git commit Wiki + Update INDEX.md & log.md"]
    Q --> A6
```

---

### Workflow 2: Query & Problem-Solving Flow (v3.0 Closed-Loop CRAG + Fresh-Context Critic)

```mermaid
flowchart TD
    U["User / Developer / QA Query<br/>(English or Hinglish)"] --> C["Agent 7: Project Coordinator<br/>Reads PROJECT_OVERVIEW.md + Intent Classification<br/>(Tiered CAG &lt;100K vs CRAG Hybrid Search)"]
    C -->|"Simple Fact / Lookup<br/>(Fast Path - Phase 1)"| FAST["Single Grounded ADK LlmAgent<br/>Read-Only Tools + &lt;source_data&gt; Sandbox<br/>(temperature=0.0)"]
    C -->|"Complex Design / Audit / Debug<br/>(Parallel Fan-Out - Phase 2+)"| PAR["Google ADK ParallelAgent<br/>(Strict Context Isolation)"]
    subgraph PAR["Parallel Specialist Evidence Gathering (Isolated Context Windows)"]
        BA["Agent 8: BA Agent<br/>BRD Rules & REQ-*"]
        TL["Agent 9: Tech Lead Agent<br/>Graph Blast Radius & APIs"]
        QA["Agent 10: Troubleshooter Agent<br/>Past Lessons & Edge Cases"]
    end
    FAST --> CRAG{"CRAG Relevance Evaluator<br/>Top-3 Reranker Score >= Threshold?"}
    PAR --> CRAG
    CRAG -->|"Low Score (Pass 1)"| HYDE["HyDE Query Rewrite +<br/>Second Retrieval Pass"]
    HYDE --> CRAG2{"Score >= Threshold?"}
    CRAG2 -->|"Still Weak"| ABS0["Hard Abstention:<br/>No verified evidence found"]
    CRAG -->|"Pass"| LEDGER["Structured Evidence Ledger JSON<br/>(No Raw Chat History)"]
    CRAG2 -->|"Pass"| LEDGER
    LEDGER --> SYN["Solutions Architect Synthesis<br/>Unified Plan + Exact Raw Spans<br/>(temperature=0.0)"]
    SYN --> VER{"Agent 5: Fresh-Context Critic Gate<br/>(temperature=0.0, Blind to Generator Reasoning)<br/>Claim + Exact Span + Evidence Ledger"}
    VER -->|"All citations & support verified"| OUT["Grounded Response +<br/>Verbatim Citations"]
    VER -->|"Invalid / unsupported core claims"| RETRY["Controlled Retry (max 1) OR<br/>Programmatic Abstention Lock"]
    RETRY --> VER2{"Critic Gate again"}
    VER2 -->|"Pass"| OUT
    VER2 -->|"Fail"| ABS["Programmatic Abstention Lock:<br/>No verified evidence found<br/>+ what was searched"]
```

---

### Workflow 3: Real-Time SDLC Upgrade Loop (Living Memory)

```mermaid
sequenceDiagram
    participant Dev as Developer / QA / CI
    participant PM as Agent 7 (Coordinator/PM)
    participant Sync as Agent 6 (Sync & Impact)
    participant QA as Agent 10 (Troubleshooter/QA)
    participant KB as Tri-Store (Postgres + Git Wiki)

    Dev->>PM: Event 1: New Task Created
    PM->>KB: Write tasks/TASK-101.md linked to REQ-PAY-001 (status: planned)

    Dev->>Sync: Event 2: Git Commit / PR Merged
    Sync->>KB: Diff body_sha256 & callers_sha256 via reverse graph
    Sync->>KB: Rebuild ONLY affected modules/*.md & requirements/*.md (~5% of wiki)

    Dev->>QA: Event 3A: QA Tests PASS
    QA->>KB: Update REQ-* status -> verified + attach test evidence

    Dev->>QA: Event 3B: QA Test FAIL & Root-Cause Fix
    QA->>KB: Append structured root cause + fix to lessons/<module>.md (confirmation_count++)
```

---

### Workflow 4: Agentic Live QA Testing, Failure Triage & Self-Updating KB Loop (Phase 4C Built)

```mermaid
flowchart TD
    KB["Verified Tri-Store KB<br/>(Requirements + Multi-Framework Wiring + Cross-Repo Links + Lessons)"] --> GEN["Playbooks (storefront_e2e / admin_api / Checkout Matrix)<br/>+ test_generator.py (Graph Impact Filter)"]
    GEN --> RUN["playwright_runner.py (`qa_kb.py run-qa`)<br/>Allowlisted Staging URL · Isolated Cart Fixture<br/>7-Step Checkout + Math Oracle + Webhook Capture"]
    RUN -->|"PASS (marker-linked)"| VER["test_feedback.py<br/>REQ -> verified · Task -> verified · test_runs logged"]
    RUN -->|"FAIL"| ART["Capture Artifacts in raw/<proj>/test_runs/<run_id>/<br/>junit.xml · console_logs · 4xx/5xx · dom_snapshot · failure.png"]
    ART --> FB["test_feedback.py<br/>REQ -> failed · Task -> blocked · Hidden Candidate Lesson"]
    ART --> TRI["triage_loop.py (Read-Only)<br/>Correlate failing URLs -> facts / kg_edges / cross_repo_edges"]
    TRI --> FIX["Developer / Agent Fix + Re-Run"]
    FIX -->|"PASS (0 failures, not flaky)"| GATE["admit_verified_fix() -> lesson_gate.py<br/>Cosine >= 0.85 Dedup<br/>v3.0 Target: 2-Confirmation Gate -> lessons/<module>.md<br/>(Auto-Quarantine on Contradiction)"]
```

**How this guarantees zero hallucination & fresh KB data during QA:**
1. **Rich Grounded QA Data:** Agents query one unified `search()` tool supporting `source_ids`/`frameworks` toggles, atomic `brd_table` units, `expand_parent`, optional HyDE (vector-only, never citable), optional CAG `<100K` (`tool_result` spans in ledger), and `expand_graph=True` (1-hop wiring + cross-repo links + admitted module lessons).
2. **Zero Silent Memory Poisoning (2-Confirmation Promotion Rule):** Failing tests NEVER write straight into `lessons/` or `PROJECT_OVERVIEW.md`; flaky runs are rejected by `admit_verified_fix()`, and semantically duplicate root causes (`cosine >= 0.85`) increment `confirmation_count` deterministically. Under **v3.0 Hardening (Phase 5)**, a new QA lesson stays in PostgreSQL `lessons` (`status='candidate'`) until confirmed across **at least 2 independent runs** (`confirmations >= 2`) before promotion to active `lessons/<module>.md`, and any contradicting run triggers **auto-quarantine**.
3. **Crash-Safe Multi-Turn Checkpointing (v3.0 Target):** Multi-turn QA triage and debugging sessions persist step-by-step state in PostgreSQL checkpoints alongside `snapshot_archive.py` rollback so mid-run interrupts resume cleanly.

---

## 3. Parallel vs. Sequential Execution & Dependency Matrix

| Phase / Task | Execution Mode | Active Agents | Strict Dependency Rule |
|---|---|---|---|
| **Source Ingestion** | Sequential | Agent 1 (Ingestion & Security) | Runs first; blocks all downstream analyzers until secrets gate & SHA-256 lock pass. |
| **Repo & Document Parsing** | Parallel | Agent 2 (Doc Analyst) ‖ Agent 3 (Code Analyst) | Both depend on Agent 1; fully independent of each other. |
| **Wiki Compilation** | Sequential | Agent 4 (Knowledge Compiler) | Depends on both Agent 2 & Agent 3 so BRD `REQ-*` and code communities can be cross-linked. |
| **Verification & Publish** | Sequential | Agent 5 (Verifier) → Agent 6 (Sync) | Depends on Agent 4; no snapshot flips `ready` before verification gates complete. |
| **Simple Q&A Lookup** | Sequential (Fast Path) | Grounded ADK Q&A Agent → Fresh-Context Critic Gate | Single LLM loop (`temperature=0.0` target) using 5 read-only tools + `<source_data>` sandboxing for low latency & token cost. |
| **Complex Design / Audit** | Parallel Fan-Out → Merge | Coordinator → `[BA ‖ Tech Lead ‖ Troubleshooter]` → Architect → Fresh-Context Critic | Specialists gather raw evidence in isolated contexts and emit only Structured Evidence Ledger JSON (no raw history); Architect merges verified spans; blind critic checks `(Claim + Span)` at `temperature=0.0`. |
| **1000-Page Book Teaching** | Sequential | Agent 10 (Teacher mode) | `outline/` ToC → `read_source` exact pages → `concepts/` worked examples → step-by-step explanation. |

---

## 4. Read-Only Retrieval Tool Contract (Used by All Group B Agents)

Group B agents NEVER directly write to PostgreSQL or read arbitrary unindexed files. They interact strictly through 5 scoped, read-only tools ([src/retrieval/tools.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/tools.py)):

1. **`list_projects()`** — Lists ingested projects, active snapshot IDs, and source counts.
2. **`search(project_id, query, scope="all", top_k=8, merge_siblings=False, ...)`** — Hybrid retrieval (BM25 or OR-FTS + `pg_trgm` + vector, RRF, cross-encoder reranker, Hinglish rewrite kept beside the original query). `scope` ∈ `all | code | brd | book | wiki | framework`. Each result carries a ready `citation`, a `citable` flag, and (v3.0 target) reranker confidence score + `<source_data>` sandboxing; the response carries `engines` and `degraded` so weaker modes are visible. Under v3.0 CRAG, low top-3 reranker scores trigger a HyDE second pass before returning or abstaining.
3. **`read_source(project_id, ref, start_line=1, end_line=120)`** — `ref` is a `unit_id`, `brd_page:<n>`, a wiki path, or a repo file path. Code is read with `git show` at the active snapshot's commit. Returns the text and its `citation`.
4. **`graph(project_id, operation, target="", depth=2)`** — `operation` ∈ `callers | callees | affected | community_members | communities` over `kg_nodes` and `kg_edges`.
5. **`query_facts(project_id, query_type, filter_value="")`** — Exact SQL rows for `summary`, `sources`, `requirements`, `outline`, `endpoints`, `tech_stack`, `files`, `modules`. `count` is the true total; `truncated` says when the listed rows are only the first part.

**Citation contract.** Tools emit one format per kind, `[path:start-end@commit]` for code and `[doc:<source_id> p.start-end]` for documents, and record every citable span in a per-question evidence ledger. The agent copies citation strings; the verifier accepts only citations the ledger covers. Wiki chunks are `citable: false`. Full details: [02_DATA_SCHEMA_AND_RETRIEVAL.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/archive/02_DATA_SCHEMA_AND_RETRIEVAL.md), section 3.
