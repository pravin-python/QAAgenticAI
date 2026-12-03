# QAAgenticAI — Tri-Store Knowledge Engine & Google ADK Multi-Agent Team

**QAAgenticAI** ingests GitHub repositories and BRDs (PDF/DOCX/Markdown) into a research-backed **3-Plane Tri-Store** (**Immutable Raw Store + Partitioned PostgreSQL 17 + 14-Folder Git-Versioned Wiki**) and powers a **Google ADK Multi-Agent Team** (`Coordinator` → fast single Q&A agent OR parallel `BA ‖ Tech Lead ‖ QA Troubleshooter` → `Synthesizer`) with strict per-question **Evidence Ledger** citation verification and programmatic abstention.

## Architecture Highlights
- **Dynamic Multi-Provider Registry (`providers.yaml` + `src/providers/`):**
  - Default: **NVIDIA NIM** (Chat LLM, Embeddings, and Cross-Encoder Reranker) via OpenAI-compatible API + Google ADK `LiteLlm`.
  - Switch dynamically via `.env` or `--provider` to **Google Gemini**, **OpenAI GPT**, **Ollama**, or any new OpenAI-compatible provider with zero code changes.
- **3-Plane Tri-Store Knowledge Base:**
  1. **Plane 1 — Raw Store (`data/raw/<project>/` → target `storage/<project>/`):** Immutable Git mirror (`@commit` exact lines) + raw BRD/book files.
  2. **Plane 2 — Single PostgreSQL 17+ DB:** `LIST`-partitioned per `project_id` (`knowledge_units`, reversible `unit_embeddings` side table, `kg_nodes`/`kg_edges`, `outline_nodes`, `requirements`, `facts`, atomic `active_snapshot_id`). Auto-uses `pgvector`, `pg_trgm`, `pgcrypto`, and `pg_textsearch` (with OR-FTS fallback).
  3. **Plane 3 — Git-Versioned Wiki (`data/wiki/<project>/` → target `knowledge/<project>/`):** Full 14-artifact navigation wiki (`PROJECT_OVERVIEW.md` ≤200 lines, `INDEX.md`, `schema.md`, `log.md`, `sources/`, `outline/`, `architecture/`, `modules/`, `workflows/`, `requirements/`, `concepts/`, `tasks/`, `decisions/`, `lessons/`).
- **Google ADK Multi-Agent Team (`qa_agent/`):**
  - **Fast Path (`--mode single`):** Single grounded `qa_knowledge_agent` using 5 read-only tools (`list_projects`, `search`, `read_source`, `graph`, `query_facts`).
  - **Parallel Team (`--mode team`):** `ParallelAgent([ba_specialist_agent, tech_lead_specialist_agent, qa_troubleshooter_agent])` → `solutions_architect_synthesizer`, all sharing one per-question Evidence Ledger.
  - **Auto Router (`--mode auto`) & `adk web .`:** Agent 7 (`qa_coordinator_agent`) routes simple lookups to the fast agent and complex design/audit/QA queries to the parallel team.

## Architecture Documentation

| Document | Contents |
|---|---|
| [00_MASTER_ARCHITECTURE.md](docs/architecture/00_MASTER_ARCHITECTURE.md) | Tri-Store architecture, 14-folder Git wiki, dynamic providers, anti-hallucination rules, and **Target Project Folder Structure** |
| [01_MULTI_AGENT_DESIGN.md](docs/architecture/01_MULTI_AGENT_DESIGN.md) | 10-Agent specification (Group A backend pipeline + Group B Google ADK team), 3 end-to-end workflows, dependency matrix, and read-only tool contracts |
| [02_DATA_SCHEMA_AND_RETRIEVAL.md](docs/architecture/02_DATA_SCHEMA_AND_RETRIEVAL.md) | PostgreSQL 17 ER diagram & partitioning, Graphify/AST analysis, 5 BRD per-page quality gates, hybrid search + reranker + evidence ledger |
| [03_IMPLEMENTATION_ROADMAP.md](docs/architecture/03_IMPLEMENTATION_ROADMAP.md) | Phased delivery plan (Phase 1 → Phase 1.5 → Phase 1.6 → Phase 2 → Phase 3) with acceptance gates |
| [04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md](docs/architecture/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md) | Framework detection from manifests, reusable framework packs, parallel `deep-research` fan-out, pack verification, and project conformance checks (design) |
| [05_MAGENTO2_WIRING_EXTRACTOR.md](docs/architecture/05_MAGENTO2_WIRING_EXTRACTOR.md) | Magento 2 wiring problem, research on Graphify and existing tools, graph model, extractors for `di.xml` / events / routes / layout / `.phtml` / RequireJS, validation oracles (design) |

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
│
├── database/                                 # ═════ PLANE 2: Canonical Machine Store (PostgreSQL 17+) ═════
│   ├── migrations/                           # PostgreSQL DDLs & schema versioning
│   │   ├── 001_source_units.sql              # Page-level doc units & AST symbol spans (hashes)
│   │   ├── 002_kg_graph.sql                  # Graphify / Tree-sitter AST nodes & edges
│   │   ├── 003_traceability.sql              # Doorstop-style links: REQ <-> Task <-> Commit <-> Test
│   │   ├── 004_bitemporal_facts.sql          # Time-stamped facts (valid_from, valid_until)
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
│       ├── modules/                          # Subsystem articles (Graphify Leiden / Louvain communities)
│       ├── workflows/                        # End-to-end execution flows (Domain -> Flow -> Step)
│       ├── requirements/                     # Atomic REQ-* specs with BRD page pointers
│       ├── concepts/                         # Book concepts: theories, definitions, worked solutions
│       ├── tasks/                            # Active & completed tasks (linked to commits)
│       ├── decisions/                        # Architecture Decision Records (ADRs)
│       └── lessons/                          # Post-testing lessons (bugs, root cause, confirmation counters)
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
│   ├── code_intelligence/                    # Tree-sitter AST + Graphify community sync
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
│   └── knowledge_mcp/                        # Wiki & Tri-Store read-only query server (server.py, tools.json)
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

> **Note on Current Layout:** The active Phase 1 / 1.5 implementation runs cleanly under `src/`, `qa_agent/`, `data/`, and `tests/` and maps directly into the target structure above (see [00_MASTER_ARCHITECTURE.md §6](docs/architecture/00_MASTER_ARCHITECTURE.md) for the exact 1-to-1 migration map).

---

## Quick Start

### 1. Create virtual environment & install dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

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
```

### 5. Ask Questions (Single Fast Agent, Parallel Multi-Agent Team, or ADK Web UI)
```powershell
# Auto intent routing (simple -> fast single agent; design/audit/QA -> parallel BA+TechLead+QA team)
python qa_kb.py ask --project ecommerce --mode auto "Compare payment code against BRD requirements and highlight contradictions or risks"

# Force Parallel Multi-Agent Team (Agent 8 BA || Agent 9 Tech Lead || Agent 10 QA -> Synthesizer)
python qa_kb.py ask --project ecommerce --mode team "Design refund flow and check blast radius"

# Force Fast Single Agent or switch provider dynamically per command
python qa_kb.py ask --project ecommerce --mode single --provider gemini "List all API endpoints in this repository"

# Workflow 3 Living Memory (deterministic gatekeeper)
python qa_kb.py record-task --project ecommerce --id TASK-101 --title "Align refund window to 30 days" --reqs REQ-PAY-001
python qa_kb.py record-lesson --project ecommerce --module payments --symptom "14-day rejection" --root-cause "Hardcoded 14d limit" --fix "Read 30d from config"

# Benchmark Single vs Multi-Agent Team on Golden Questions
python qa_kb.py eval --project ecommerce --file docs/eval/golden_questions.example.jsonl --with-agent --mode single
python qa_kb.py eval --project ecommerce --file docs/eval/golden_questions.example.jsonl --with-agent --mode team

# Launch Google ADK Web UI (exposes Agent 7 Coordinator + Fast Agent + Parallel Team)
adk web .
```
Select `qa_agent` in the ADK Web UI dropdown and start chatting!
