# QAAgenticAI — Phased Implementation Roadmap & Acceptance Gates

This roadmap sequences the full Tri-Store + 10-Agent architecture into clean, independently testable milestones so each phase delivers immediate value without over-engineering.

---

## Phase 1 — Core GitHub + BRD Knowledge Base & Grounded ADK Q&A (DONE)

**Goal:** Ingest a GitHub repo and BRD into PostgreSQL 17 + Git-backed wiki, and answer questions via Google ADK with verbatim citations and dynamic provider switching (NVIDIA NIM default).

### Delivered Components
- [x] **Dynamic Multi-Provider Registry:** [providers.yaml](file:///e:/Django_project/internal/QAAgenticAI/providers.yaml), [src/providers/registry.py](file:///e:/Django_project/internal/QAAgenticAI/src/providers/registry.py) (`nvidia` default, `gemini`, `openai`, `ollama`, runtime registration).
- [x] **PostgreSQL 17 Canonical Store:** [src/db/schema.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/schema.py), [src/db/repository.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/repository.py) (`pgvector 0.8.2` enabled, `pg_trgm 1.6` enabled, `LIST` partitioning, atomic snapshots, carry-forward, `embedding_cache`).
- [x] **GitHub & BRD Ingestion + Quality Gates:** [secrets_gate.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/secrets_gate.py), [git_ingestor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/git_ingestor.py), [code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py), [brd_parser.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/brd_parser.py).
- [x] **Core Wiki Compiler:** [wiki_compiler.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/wiki_compiler.py) (`PROJECT_OVERVIEW.md`, `INDEX.md`, `schema.md`, `log.md`, `sources/`, `outline/`, `modules/`, `requirements/` + ETF entity verification).
- [x] **Hybrid Search + 5 Read-Only ADK Tools + Agent + CLI:** [hybrid_search.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/hybrid_search.py), [citation_verifier.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/citation_verifier.py), [tools.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/tools.py), [qa_agent/agent.py](file:///e:/Django_project/internal/QAAgenticAI/qa_agent/agent.py), [src/cli.py](file:///e:/Django_project/internal/QAAgenticAI/src/cli.py).
- [x] **Grounding Gate:** [evidence.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/evidence.py) (per-question evidence ledger, one citation format per kind), [citation_verifier.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/citation_verifier.py) (a citation must match a retrieved span), [grounding.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/grounding.py) (one retry, then programmatic abstention; `STRICT_GROUNDING`).
- [x] **Retrieval Hardening:** `read_source` pinned to the active snapshot's commit with no working-tree fallback; `engines` / `degraded` on every search; wiki cap; exact totals in `query_facts`; failed builds return carried-forward rows to the active snapshot.
- [x] **Evaluation Harness:** [src/eval/harness.py](file:///e:/Django_project/internal/QAAgenticAI/src/eval/harness.py) and `qa_kb.py eval` (retrieval hit rate, evidence hit, abstention recall, false abstention, each with a 95% interval). Example file: `docs/eval/golden_questions.example.jsonl`.
- [x] **Unit Test Suite:** 25/25 passing tests across providers, secrets gate, BRD page gates, ETF and citation verifiers, AST analyzer, evidence ledger, grounding gate (with a scripted ADK runner), search degradation reporting, commit pinning, and the evaluation harness. **Not covered:** anything that needs a live PostgreSQL (the SQL in `read_source`, `query_facts`, `restore_carried_rows`) or a live LLM.

### Phase 1 Live Smoke Test Gate (Run Next)
1. Paste real `NVIDIA_API_KEY` into `.env`.
2. Ingest 1 real GitHub repo (`qa_kb.py ingest-repo --project <slug> --repo <url-or-path>`).
3. Ingest 1 real BRD (`qa_kb.py ingest-brd --project <slug> --file <brd.pdf>`).
4. Run `qa_kb.py search --project <slug> "..."` and check `engines` and `degraded`. An empty `degraded` list means BM25, vectors and the reranker all ran; `lexical_fallback:builtin_fts_ranking` means `pg_textsearch` is missing.
5. Verify `qa_kb.py ask --project <slug> "..."` returns `verdict: grounded` with `[path:lines@commit]` and `[doc:<source_id> p.X-Y]` citations and `verification_mode: ledger`, and returns `"No evidence found in the knowledge base."` for an out-of-scope query.
6. Write the first golden file (start with 30–50 real questions, a quarter of them unanswerable) and record the baseline: `qa_kb.py eval --project <slug> --file <golden.jsonl> --with-agent`. Every later retrieval change is compared with this run. Grow the file toward 200+; small sets only show large changes.

### Known Phase 1 Limits
- While an ingest is running, the active snapshot does not see rows of the sources that are being carried forward; older snapshots keep no rows, so there is no rollback or "as of" query.
- Vector search is an exact scan (no ANN index). `pgvector` is at 0.8.2; move to 0.8.4 or later before adding an HNSW index, because 0.8.3 and 0.8.4 fixed HNSW corruption and graph-repair bugs.
- Citation verification proves a span was retrieved, not that it supports the sentence citing it.

---

## Phase 1.5 — Full 14-Folder Tri-Store Wiki, Verifier Retry Loop & Incremental Sync (BUILT; acceptance measurements pending)

**Status:** every task below is implemented, and the follow-up weaknesses (rule checks, as-of and rollback, HNSW, embedding support signal, comment-insensitive fingerprints, persistent webhook ids, test runner, vendor MFTF, Workflow composition, golden draft and smoke gate, Django / Laravel / Symfony wiring) are built too: see [07, section 6](07_PHASE2_PHASE3_INTEGRATIONS.md). What is still open is measurement, not code: the acceptance criteria that need a golden file (`eval` baseline, fusion tuning result, per-claim threshold) have not been run on a real project. Details of the items added in this pass are in [07_PHASE2_PHASE3_INTEGRATIONS.md](07_PHASE2_PHASE3_INTEGRATIONS.md).

**Goal:** Align Plane 1 & Plane 3 100% with the Master Tri-Store spec and add Agent 6 incremental diff syncing.

### Engineering Tasks
1. **Tri-Store Folder Alignment:**
   - Standardize `<DATA_DIR>/raw_store/<project_id>/` and `<DATA_DIR>/knowledge/<project_id>/` (keeping backward compatibility with existing `data/raw` & `data/wiki` via config).
   - Scaffold & maintain all 14 wiki artifacts:
     - Auto-compile `architecture/API_CATALOG.md`, `architecture/TECH_STACK.md`, `architecture/DATA_MODELS.md` from extracted code facts & manifests.
     - Auto-compile `workflows/*.md` by tracing `endpoint -> handler -> service -> repository` call chains from `graph_edges`.
     - Initialize clean templates + schema headers for `concepts/`, `tasks/`, `decisions/`, and `lessons/`.
2. **Compiler ↔ Verifier Retry Loop (Agent 4 ↔ Agent 5):**
   - When ETF entity verification fails on an LLM-generated wiki draft, feed the exact list of ungrounded symbols back to the Compiler for **up to 2 retries**; quarantine as `status: draft` if retry 2 still fails.
3. **Agent 6 — Incremental Sync & Impact (`qa_kb.py sync-repo`):**
   - Compare incoming `body_sha256` & `callers_sha256` against the previous ready snapshot.
   - Traverse reverse `graph_edges` to identify impacted modules & linked `REQ-*` items.
   - Recompile and re-embed **only** affected units/modules; publish a new atomic snapshot and append diff summary to `log.md`.
4. **[Built] Optional Dedicated KB GitHub Sync (`qa_kb.py push-wiki`):**
   - Push `<DATA_DIR>/knowledge/<project_id>/` to a separate team KB GitHub repository without touching the application's source repo.
5. **Parallel Ingestion Runner (`qa_kb.py ingest-project`):**
   - Run Agent 2 (BRD) and Agent 3 (Code) in parallel via `concurrent.futures` when both repo & BRD are supplied together.
6. **Retrieval Hardening, part 2:**
   - **[Built] Snapshot carry-forward inside the publish transaction**, so the active snapshot is complete during a build. Earlier snapshots still keep no rows (no "as of" query; row validity ranges would be needed).
   - **[Built] `pg_textsearch` required outside development**: `APP_ENV=production` or `REQUIRE_PG_TEXTSEARCH=true` makes `init-db` fail loudly.
   - **[Built] Per-claim support check:** a deterministic checker screens each (claim, cited span) pair and an optional LLM judge settles only pairs inside the dispute band (`support_check.py`). Report-only by default, `STRICT_SUPPORT` retries then abstains. Threshold still to be tuned on the golden set.
   - **[Built] `PROJECT_OVERVIEW.md` generated from facts only** (`safe_inline`; script names, never commands).
   - **[Built] Fusion weights tuned** on the golden set from the logged `branch_ranks` (`tune-fusion`); the run on a real golden file is pending.
   - **[Built] PostgreSQL integration tests** on a throwaway database.

### Phase 1.5 Acceptance Criteria
- Re-ingesting a 1-file commit rebuilds only the impacted module(s) and skips >90% of unchanged embeddings via `embedding_cache`.
- Every compiled `architecture/*.md` and `workflows/*.md` passes ETF verification with zero ungrounded identifiers.
- `qa_kb.py eval` on the golden file shows retrieval hit rate and abstention recall no worse than the Phase 1 baseline after each change, and `degraded` is empty on every search.
- A query issued while an ingest is running returns the same results as before the ingest started.

---

## Phase 1.6 — Framework Detection, Framework Packs & Framework Wiring

**Goal:** Make the graph and the knowledge base understand the framework a repository is built on. Design: [04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/04_FRAMEWORK_KNOWLEDGE_ACQUISITION.md) and, for Magento 2, [05_MAGENTO2_WIRING_EXTRACTOR.md](file:///e:/Django_project/internal/QAAgenticAI/docs/architecture/05_MAGENTO2_WIRING_EXTRACTOR.md).

**Status:** built and covered by the automated suite (160 tests on a throwaway PostgreSQL 17, offline providers): tasks 1 to 6, dedicated skills for all 10 ADK agents (`src/skill_loader.py` + `src/skill/`), and the `customizations/` wiki pages. No framework pack ships in the repository; packs are built on demand with `qa_kb.py framework-research`. The live path was run once for Magento 2.4 (real model, real official pages): 109 pages stored, 15 of 20 proposed rules and all 11 articles verified, the rest quarantined by the verifier; see the run notes in doc 04, section 12.

### Engineering Tasks
1. **[Built] Code graph base layer:** the `graphify:` label was dropped (`builtin-ast:1.1`); PHP uses a tree-sitter pass ([php_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/php_analyzer.py)) with namespaces, fully qualified class names, methods, `extends` / `implements` and constructor types. Requires `tree-sitter` and `tree-sitter-php`.
2. **[Built] Framework Detector** ([src/frameworks/detector.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/detector.py)): reads manifests, lock files and marker files for 16 frameworks; writes `framework` facts with version and evidence span, one set per sub-root.
3. **[Built] Framework pack registry** (`src/frameworks/registry.py`, `snapshots.py`, `pack.py`, `pack_index.py`): shared `_frameworks/<framework>/<version>/` raw store, wiki and pseudo-project partition; `search(..., scope="framework")`.
4. **[Built] Research fan-out with the `deep-research` skill** (`qa_agent/framework_team/`; the agents load `src/skill/deep-research/references/*.md` as instructions) ([src/skill/deep-research](file:///e:/Django_project/internal/QAAgenticAI/src/skill/deep-research/SKILL.md)): coordinator, one researcher per fixed topic in a single parallel batch on the cheaper model tier, report writer; then page snapshots for every cited URL, the Pack Synthesizer, the Pack Verifier and human review of `rules.yaml`.
5. **Magento 2 extractor [Built]; pack is built on demand:** `kg_edges` now has `scope` and `properties`; fixture module in `tests/magento_fixture.py`; extractors for DI, events, routes, webapi, cron/ACL/queue, GraphQL, layout, templates, RequireJS, Knockout and LESS; graph operations `plugins_for`, `preference_for`, `observers_for`, `route_trace`, `template_chain`, `mixins_for`, `wiring`. Also built: `db_schema.xml`, `mview.xml`, `indexer.xml`, `widget.xml`. Still open: comparison against real-install oracles (`bin/magento`).
6. **[Built] Conformance Runner** (`src/frameworks/conformance.py`, `qa_kb.py framework-check`, also run after every repo ingest without linters): official linters plus graph-query rules, findings compiled into `customizations/` with a span in project code and a source in the pack.

### Phase 1.6 review finding (resolved)
A design review pointed out that the Magento edge table described *extraction* where *resolution* (merge by `config.php` order and area, preference chains, plugin accumulation) and MFTF traceability were needed. Audit result: `<sequence>` order, plugin accumulation and area were already built; `config.php` order, preference chains and MFTF were missing and are now built and tested. Full account, including what is still unverified on a real install: [05, "Review finding"](05_MAGENTO2_WIRING_EXTRACTOR.md).

### Phase 1.6 Acceptance Criteria
- The detector names framework and version, with an evidence span, for every repository in a test set.
- Every rule and syntax example in a published pack matches a stored official page verbatim; no rule is active without human approval.
- A second project on the same framework version triggers no research.
- On the Magento fixture module the extractor's edge list equals the expected list; on a real install, declared preferences, plugins and observers agree with the oracles to the agreed level.
- Wiring questions in the golden file are answered with citations into the XML files.

---

## Phase 2 — Google ADK Multi-Agent Team & Living SDLC Memory (BUILT; the "measure better" criterion is pending)

**Status:** all three engineering tasks are implemented. Whether the parallel team beats the single agent is not measured yet (it needs `eval --with-agent` on a golden file with multi-domain questions).

**Goal:** Upgrade from single-agent Q&A to the 10-Agent architecture with parallel specialist fan-out, BRD-vs-Code gap auditing, living QA lessons, and 1000-page reference book teaching.

### Engineering Tasks
1. **Google ADK Multi-Agent Orchestration (`qa_agent/team/`):**
   - **Agent 7 (`coordinator_agent`):** Intent classifier & router reading `PROJECT_OVERVIEW.md` + `INDEX.md`.
   - **Fast Path:** Simple factual queries route directly to the single Q&A agent (Phase 1 behavior).
   - **Complex Fan-Out Path (`SequentialAgent` + `ParallelAgent`):**
     - **Agent 8 (`ba_agent`):** BRD rules, `REQ-*` acceptance criteria, BRD-vs-Code drift audit.
     - **Agent 9 (`architect_agent`):** Blast-radius graph analysis, API/DB impact, step-by-step design plan.
     - **Agent 10 (`qa_troubleshooter_agent`):** Past `lessons/<module>.md` lookup, edge-case matrix, failure root-cause analysis.
   - **Synthesis + Deterministic Citation Gate:** Merges specialist findings and verifies all citations before output.
2. **Workflow 3 — Real-Time Upgrade Loop:**
   - CLI / API commands to record tasks (`tasks/TASK-*.md` linked to `REQ-*`), mark `REQ-*` verified on test pass, and append structured root-cause fixes to `lessons/<module>.md` with `confirmation_count`.
   - **[Built]** Git webhook listener (FastAPI, `serve-webhook`) triggering Agent 6 incremental sync on push or PR merge; HMAC-checked, per-project lock, idempotent per delivery.
3. **[Built] 1000-Page Reference Book Mode (`qa_kb.py ingest-book`, `ask --mode teach`):**
   - Ingest large PDFs into `raw_store/<project>/books/`, build hierarchical `outline/` PageIndex trees, extract `concepts/` worked examples, and enable sequential Teacher mode in Agent 10.

### Phase 2 Acceptance Criteria
- Complex prompt (*"Design refund flow + check existing code blast radius + check BRD rules"*) runs BA, Tech Lead, and Troubleshooter concurrently and returns a single citation-verified plan.
- **The fan-out is kept only if it measures better.** On the golden file's multi-domain questions, `qa_kb.py eval --with-agent` must show the team beating the single agent on evidence hit, with abstention recall no worse, by more than the confidence interval. If it does not, the single agent with role prompts stays.
- Recording a bug fix in `lessons/<module>.md` causes future queries on that module to surface the lesson without increasing `PROJECT_OVERVIEW.md` beyond 200 lines.

---

## Phase 3 — Autonomous QA Execution & CI/CD Integration (BUILT as scaffolds and hooks; not run against live services)

**Goal:** Close the loop from Knowledge Base → Automated Test Generation & Live Execution → Self-Improving Lessons.

### Engineering Tasks
- **[Built]** Generate traceable test plans & Playwright/Pytest test suites from requirements, endpoint facts and workflows (`generate-tests`). Unverifiable clauses become skipped / `fixme` tests; they never count as verification.
- **[Built]** Integrate test execution results back into requirements, `tasks/` and candidate lessons (`record-test-run`, JUnit XML). Browser/API execution itself is run by your CI; the KB consumes its report.
- **[Built]** GitHub PR review bot (`review-pr`, also from the webhook) and Jira/Linear hooks (`tracker-sync`, inbound status webhooks). HTTP calls are tested with fakes; no live GitHub, Jira or Linear server has been contacted.

---

## Phase 4 — Multi-Framework Wiring, Storage/Retrieval Scale-Up & Live QA Execution Bridge (BUILT & TESTED)

**Status:** All Phase 4A, 4B, and 4C deliverables are built and covered by automated tests ([tests/test_phase4_upgrades.py](file:///e:/Django_project/internal/QAAgenticAI/tests/test_phase4_upgrades.py): 9/9 passing; [tests/test_agent_skills.py](file:///e:/Django_project/internal/QAAgenticAI/tests/test_agent_skills.py): 18/18 passing; 185 offline tests passing across the suite). Zero breaking DB schema changes; 4-tool interface, Evidence Ledger, Lesson Gate, and Rule of Two preserved.

### Phase 4A — Multi-Framework Detection & Wiring Extractors [Built]
1. **[Built] Detector & Seed Expansion** ([detector.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/detector.py), [registry.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/registry.py)): added **Shopify** (Liquid themes, `config/settings_schema.json`, `shopify.app.toml`, Hydrogen/Remix) and **Shopware 6** (`shopware/core`, `shopware/platform`, `shopware/storefront`) — total **18 detected frameworks**.
2. **[Built] Unified Multi-Framework Wiring Dispatcher** ([framework_wiring.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/framework_wiring.py), [code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py)): dispatches deterministic extractors into existing `kg_nodes` / `kg_edges` / `facts` tables:
   - [shopify_extractor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/shopify_extractor.py): Liquid `{% render %}` / `{% section %}` trees, `settings_schema.json`, `shopify.app.toml` webhooks → handlers, GraphQL operations.
   - [shopware_extractor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/shopware_extractor.py): `services.xml` DI/subscribers/entities, `.html.twig` `sw_extends`/`sw_include`, DAL `EntityDefinition` & `#[Route]` endpoints.
   - [wordpress_extractor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/wordpress_extractor.py): WordPress/WooCommerce `add_action`/`add_filter`/`do_action`/shortcodes/`register_rest_route` + Laravel Blade (`@extends`, `@include`, `<x-*>`).
   - [python_web_extractor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/python_web_extractor.py): FastAPI `APIRouter`/`Depends`/`include_router` + Django `MIDDLEWARE` & DRF `ModelSerializer`/`ViewSet`.
   - [js_ts_framework_extractor.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/js_ts_framework_extractor.py): Next.js App/Pages routes, Express routes/middleware, NestJS `@Controller`/`@Injectable`, Angular `@Component`/routes, Redux/Zustand stores, and Frontend `fetch`/`axios` → Backend `calls_api` edges.

### Phase 4B — Storage & Retrieval Upgrades [Built]
1. **[Built] Atomic Tables & Single-Hit Parent Expansion:** [brd_parser.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/brd_parser.py) extracts atomic `brd_table` units preserving cross-page spans; [hybrid_search.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/hybrid_search.py) adds `expand_parent=True`.
2. **[Built] Semantic Deduplication Gate (`cosine >= 0.85`):** [lesson_gate.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/lesson_gate.py) & [living_memory.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/living_memory.py) merge paraphrased duplicate lessons deterministically (`confirmation_count++`, zero LLM rewrites).
3. **[Built] CAG `<100K` Tiered Context Router:** [context_router.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/context_router.py) preloads small repos/modules as citable `tool_result` spans recorded in the Evidence Ledger (never dumped into system prompt).
4. **[Built] Cross-Repo API Contract Linker:** additive `cross_repo_edges` table ([schema.py](file:///e:/Django_project/internal/QAAgenticAI/src/db/schema.py)) + [cross_repo.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/cross_repo.py) + CLI `qa_kb.py link-repos`.
5. **[Built] 4-Tool Retrieval Extensions Inside `search()`:** [tools.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/tools.py) & [hybrid_search.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/hybrid_search.py) support `source_ids`, `frameworks`, `expand_parent`, `use_hyde` (internal vector query only, never citable), `expand_graph` (auto 1-hop `kg_edges` + `cross_repo_edges` + admitted `lessons`), and `use_cag`.

### Phase 4C — Live QA Execution Bridge & Closed-Loop Auto-Healing [Built]
1. **[Built] Pre-Built E-Commerce QA Playbooks:** [playbooks.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/playbooks.py) (`storefront_e2e` & `admin_api` with Magento 2, Shopify, Shopware 6, WordPress, and default route profiles + Playwright spec generator).
2. **[Built] Sandboxed Playwright/Pytest Runner:** [playwright_runner.py](file:///e:/Django_project/internal/QAAgenticAI/src/execution/playwright_runner.py) + additive `test_runs` table + CLI `qa_kb.py run-qa` (allowlisted staging URL guard, captures `junit.xml`, `console_logs.json`, `network_errors.json`, `dom_snapshot.html`, `failure.png`, `run_summary.json`, auto-feeds `test_feedback.record_test_run()`).
3. **[Built] Closed-Loop Triage & Verified Fix Admission:** [triage_loop.py](file:///e:/Django_project/internal/QAAgenticAI/src/execution/triage_loop.py) (`triage_failed_run()` read-only graph correlation + `admit_verified_fix()` blocking flaky/unconfirmed runs and admitting only **failed-before → passed-after** fixes through `lesson_gate.py`).

---

## Phase 5 — Senior-Level Production Hardening (v3.0), Vision Triage & Multi-Framework Golden Eval (NEXT)

**Goal:** Close the 6 senior-level production hardening vulnerabilities (cross-checked against `c0b2aaf`) plus the remaining v2.0 Blueprint operational gaps so agents achieve **`>= 95%` citation accuracy**, **`0%` fabricated citation pass rate**, and **10/10 unanswerable abstention** on live client projects.

### Phase 5A — Senior-Level Production Hardening Execution Plan (6 Vulnerabilities)

| # | Hardening Upgrade | Target Modules | Verification Gate |
|---|---|---|---|
| **1** | **Enforce Hard Abstention Lock & `temperature=0.0`** | `src/retrieval/support_check.py`, `src/retrieval/grounding.py`, `src/retrieval/tools.py`, `src/providers/llm.py` | Lock `temperature=0.0` for factual Q&A, code analysis, and verification calls; wire hard `"No verified evidence found"` fallback on core-span or threshold failure. **Verify:** Add 10 unanswerable questions to `docs/eval/golden_questions.example.jsonl` → `10/10` `"No evidence found"` returns. |
| **2** | **Fresh-Context Critic Gate (Anti-Confirmation Bias)** | `src/retrieval/support_check.py`, `qa_agent/team/orchestrator.py` | Hide generator reasoning trace completely; send only `(Claim + Exact Source Span)` to an independent critic call at `temperature=0.0` with `STRICT_SUPPORT=true` in production. |
| **3** | **CRAG Low-Confidence Loop & Score Logging + Tiered CAG** | `src/retrieval/hybrid_search.py`, `src/retrieval/context_router.py` | Log cross-encoder reranker scores; if top-3 relevance falls below threshold, auto-trigger HyDE query rewrite + second retrieval pass; if still low, abstain / ask clarification. Use pre-cached CAG `<100K` tokens for single-module scopes and CRAG hybrid search for multi-repo scopes. **Verify:** Measurable recall lift on Hinglish/vague queries in `tests/test_retrieval_grounding.py`. |
| **4** | **Strict Sub-Agent Context Isolation** | `qa_agent/team/specialists.py`, `qa_agent/team/orchestrator.py`, `src/skill/solutions-synthesizer/SKILL.md` | Parallel specialists (`BA`, `Tech Lead`, `Troubleshooter`) operate in isolated context windows and pass ONLY structured **Evidence Ledger JSON** (no raw chat history) to `solutions_architect_synthesizer`. |
| **5** | **2-Confirmation Lesson Promotion Rule & Trust Metadata** | `src/ingestion/lesson_gate.py`, `src/execution/triage_loop.py`, `src/db/schema.py` | Keep new QA lessons in PostgreSQL `lessons` (`status='candidate'`) until confirmed across `>= 2` independent runs before promoting to active `lessons/<module>.md`; auto-quarantine on contradiction; enforce `confidence_score`, `trust_tier`, and `contradiction_count` on units & facts. |
| **6** | **Read-Only `<source_data>` Sandboxing & Adversarial Eval** | `src/retrieval/tools.py`, `src/mcp_config.py`, `tests/test_hardening.py`, `src/eval/harness.py` | Deterministically wrap all retrieved repo code, comments, PDF text, and MCP outputs in untrusted `<source_data>` XML delimiters. **Verify:** Inject fake rules into a dummy repo file + test broken line citations via `pytest tests/test_hardening.py` and `src/eval/harness.py` → citation accuracy `>= 95%` and fabricated citation pass rate `0%`. |

### Phase 5B — Operational Durability, Vision Triage & Multi-Framework Completeness

1. **Persistent PostgreSQL Checkpointing & Atomic Snapshots (`src/db/connection.py`, `src/db/snapshot_archive.py`):**
   - Enable persistent PostgreSQL session checkpointing for multi-turn QA debugging / LangGraph-style triage flows alongside `snapshot_archive.py` rollback so mid-run crashes never corrupt KB state.
   - **Verify:** Interrupt a multi-step ingestion or QA run mid-flight and restart → pipeline resumes cleanly from the last saved checkpoint.
2. **Multi-Framework Golden Eval Suites & CI Accuracy Gate (`>= 95%`):**
   - Build 20–30 real golden questions + unanswerable/near-miss traps per stack (Magento 2, Shopify, Shopware 6, Laravel/WordPress, Django/FastAPI, MERN/MEAN).
   - Run `qa_kb.py eval --with-agent` and `qa_kb.py tune-fusion --apply` before enabling HyDE, CAG `<100K`, or `expand_graph=True` by default.
3. **Playwright + Vision Screenshot Triage (`src/execution/vision_triage.py`):**
   - Analyze `failure.png` via multimodal Vision (configured in `providers.yaml`) to diagnose UI-only regressions (blank screen, blocked CTA, broken layout) where no HTTP 500 occurred; outputs stay read-only triage notes (never citable as source code).
4. **Strict Area Resolution Index & Ambiguity Guard:**
   - Add composite SQL index `ON kg_edges (project_id, snapshot_id, edge_kind, dst_node_id, scope)`.
   - When `graph()` is queried without an explicit area and multiple areas (`frontend`, `adminhtml`, `graphql`) override the same class, return all areas with `area_ambiguity: true` and `(area=<scope>)` citation qualifiers (never silently assume `global`).
5. **Scanned PDF OCR/VLM Fallback & Gate #6:**
   - Add Gate #6 (verify detected headings against PDF bookmarks) and optional OCR/VLM fallback (Tesseract / MinerU / Vision) for image-only quarantined PDF pages, flagged in `sources/`.
6. **Tree-sitter AST for JavaScript / TypeScript & Live Production Smoke Test:**
   - Add optional `tree-sitter-typescript` / `tree-sitter-javascript` pass inside `js_ts_framework_extractor.py` for multi-line decorators, barrel re-exports, and wrapper API clients.
   - Run live PostgreSQL 17 (`pg_textsearch` BM25 + `pgvector >= 0.8.4` HNSW via `create-ann-index`) with real API keys, approve pending Magento 2.4 rules (`framework-approve`), and validate Magento wiring against live `bin/magento` oracles.

### Phase 5 Acceptance Criteria
- `qa_kb.py eval --with-agent` achieves **`>= 95%`** citation accuracy, **`0%`** fabricated citation pass rate, and **`10/10`** abstention on unanswerable golden traps.
- Multi-step ingestion and QA triage runs survive mid-run interrupts and resume from the last PostgreSQL checkpoint without state corruption.
- Multi-area Magento/framework queries never silently return `global` when `frontend`/`adminhtml` overrides diverge.
- UI-only Playwright failures capture `failure.png` + Vision triage report without polluting `lessons/` until 2-confirmation admission passes.
