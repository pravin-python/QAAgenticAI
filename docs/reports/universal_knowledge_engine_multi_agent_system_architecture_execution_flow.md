# Universal Project & Document Knowledge Engine — Multi-Agent System Architecture & Execution Flow (v3.0)

> **Revision (2026-12-04 · v3.0 Senior-Level Hardening):** Ye document deep research (`docs/reports/Agent knowledge base improvements.md`) aur latest codebase (`c0b2aaf`) audit ke hisab se upgrade hua hai. Graphify runtime mein use nahi hota (built-in AST + Tree-sitter + Framework Wiring Extractors use hote hain). Har item par **Built (`c0b2aaf`)** vs **Phase 5 / v3.0 Hardening Target** status clear rakha gaya hai; jahan hamara apna anumaan hai wahan "(anumaan)" likha hai.

---

## 1. Complete System Architecture (Visual Pipeline Flow)

```text
+---------------------------------------------------------------------------------------------------+
|                                          INPUT SOURCES                                            |
|       BRD  •  SRS  •  PDF  •  DOCX  •  Books (1000p)  •  GitHub  •  API Docs  •  DB Schema        |
+---------------------------------------------------------------------------------------------------+
                                                 │
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|                                   1. SOURCE INGESTION ENGINE                                      |
|         Upload  •  Git Clone  •  Parsing (Docling)  •  OCR  •  Commit Tracking  •  Page Gates     |
+---------------------------------------------------------------------------------------------------+
                                                 │
                        ┌────────────────────────┴────────────────────────┐
                        ▼                                                 ▼
+-----------------------------------------------+ +-------------------------------------------------+
|             2A. DOCUMENT ANALYZER             | |                2B. CODE ANALYZER                |
|  BRD, chapters, requirements, atomic tables   | |  Python AST, Tree-sitter PHP, Louvain graph,  |
|  (brd_table), diagrams, outline tree          | |  Multi-Framework Wiring (Magento 2, Shopify,  |
|                                               | |  Shopware 6, Laravel/WP, Django/FastAPI, JS)  |
+-----------------------------------------------+ +-------------------------------------------------+
                        │                                                 │
                        └────────────────────────┬────────────────────────┘
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|                                     3. KNOWLEDGE COMPILER                                         |
|      LLM Compiler   •  Knowledge Extraction  •  Entity Resolution  •  Relationships  •  Summaries |
+---------------------------------------------------------------------------------------------------+
                                                 │
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|                                4. KNOWLEDGE VALIDATION ENGINE                                     |
|       Source Verification  •  BRD vs Code Comparison  •  Evidence  •  Contradiction Detection     |
+---------------------------------------------------------------------------------------------------+
                                                 │
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|                                  5. UNIFIED KNOWLEDGE STORAGE                                     |
|  ┌───────────────────────────────────────────┐ ┌───────────────────────────────────────────────┐  |
|  │ Markdown Wiki (Git Repo)                  │ │ PostgreSQL (Canonical State & Facts)          │  |
|  │ Human & agent-readable structured wiki    │ │ Bi-temporal facts, graph edges, trace links,  │  |
|  │                                           │ │ persistent checkpoints, confidence/trust cols │  |
|  └───────────────────────────────────────────┘ └───────────────────────────────────────────────┘  |
|  ┌───────────────────────────────────────────┐ ┌───────────────────────────────────────────────┐  |
|  │ pgvector + BM25 (Semantic Search)         │ │ Object Storage                                │  |
|  │ Contextual chunks, 1 partition / project  │ │ Immutable original files & bare Git mirror    │  |
|  └───────────────────────────────────────────┘ └───────────────────────────────────────────────┘  |
+---------------------------------------------------------------------------------------------------+
                                                 │
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|             6. CRAG RELEVANCE EVALUATOR & <source_data> SANDBOX (v3.0 Hardening Layer)          |
|  Tiered CAG (<100K) vs Hybrid RAG -> Reranker Score Check -> HyDE Retry OR Hard Abstention        |
|  Read-Only Input Sandboxing: Wrap all retrieved code comments & PDF spans in <source_data>         |
+---------------------------------------------------------------------------------------------------+
                                                 │
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|      7. AGENT LAYER (Context-Isolated Swarm + Fresh-Context Critic Gate, temperature=0.0)         |
|  Parallel Specialists -> Evidence Ledger JSON (No Raw History) -> Blind Critic -> Verbatim Spans  |
+---------------------------------------------------------------------------------------------------+
                                                 │
                                                 ▼
+---------------------------------------------------------------------------------------------------+
|                              8. CHANGE DETECTION & KNOWLEDGE SYNC                                 |
|        New BRD Version  •  GitHub Commits  •  Impact Analysis  •  Incremental Reprocessing        |
+---------------------------------------------------------------------------------------------------+
```

Teen clarifications:

* **Storage mai ek hi PostgreSQL:** facts, links, full-text/BM25 aur pgvector sab ek jagah. Isse ek fact aur uska vector ek hi transaction mai update hote hain. Alag vector database tabhi, jab chunks kai million ho jayein.
* **Knowledge Compiler hamara apna hai.** `llm-wiki-compiler` sirf design reference hai (templates, `INDEX.md`, `schema.md`, `log.md`): wo ek Claude Code plugin hai, backend library nahi, aur uska change detection undefined hai. Outline tree bhi Docling ke headings se banta hai (PageIndex ka technique, uski library nahi).
* **Box 3 ke alawa har box ka bada hissa code hai, LLM nahi.** Sirf Compiler LLM hai, aur wo sirf "proposer" hai (section 3 dekhein).

---

## 2. Knowledge Base Folder Structure (Unified & Self-Updating)

Har project ka knowledge base 3 synchronized layers mein store hota hai, jisme `knowledge/<project_id>/` Git-versioned Markdown layer hoti hai:

```text
universal-knowledge-engine/
├── storage/                                  # Immutable Raw Store (Plane 1)
│   └── <project_id>/
│       ├── raw_docs/                         # Original BRDs (v1, v2), SRS, 1000p Books
│       ├── git_mirror/                       # Git mirror; read_source uses `git show <active commit>:<path>`, never the working tree
│       └── test_runs/<run_id>/               # Live QA execution artifacts: junit.xml, console_logs.json, network_errors.json, dom_snapshot.html, failure.png (Built, Phase 4C)
│   └── _frameworks/<framework>/<version>/pages/   # Official-doc snapshots (URL, fetch time, SHA-256) - built
│
├── database/                                 # PostgreSQL + Vector Store (Plane 2), one partition per project
│   ├── sources & units                       # Page-level doc units & AST symbol units (parser name/version, page range); XML/phtml/less files too
│   ├── kg_nodes & kg_edges                   # AST + framework wiring edges: scope (area), properties, provenance (EXTRACTED/INFERRED/AMBIGUOUS/HUMAN_VERIFIED/LSP_CONFIRMED/ORACLE_CONFIRMED)
│   ├── cross_repo_edges                      # Frontend fetch('/api/...') <-> Backend controller <-> BRD REQ-* (`api_contract_link`) (Built, Phase 4B)
│   ├── test_runs                             # Live Playwright/Pytest execution records & artifact paths (Built, Phase 4C)
│   ├── facts                                 # key (project_id, fact_id): endpoints, models, framework (name, version, evidence span)
│   ├── trace_links                           # REQ <-> task <-> commit <-> test, with source of link + end hashes
│   ├── bi_temporal_facts                     # Time-stamped facts (valid_from, valid_until, scope)
│   ├── events                                # Append-only: commits, BRD versions, test runs, QA results
│   ├── hybrid_index                          # pgvector (halfvec) + BM25 + pg_trgm on symbols/paths
│   └── eval_questions & eval_runs            # Golden questions with gold evidence spans, run history
│
└── knowledge/<project_id>/                   # Git-Versioned Markdown Wiki (Plane 3)
    ├── PROJECT_OVERVIEW.md                   # 100-200 lines, facts store se generate; lessons kabhi append nahi
    ├── INDEX.md                              # Live catalog of every article, version & status
    ├── schema.md                             # Naming conventions, ID rules & domain glossary
    ├── log.md                                # Append-only event history (commits, BRDs, tests)
    ├── sources/                              # Ek card per source: version, hash, parser, kitna process hua; Phase 5E: composer_manifest.md (Core vs Paid vs Free vs Custom counts)
    ├── outline/                              # ToC trees for 400p BRDs & 1000p books (page ranges)
    ├── architecture/                         # System topology, DB schema, API contracts & error codes; Phase 5C: db_state_machines.md & test_environment.md
    ├── modules/                              # Subsystem articles mapped to NetworkX Louvain communities (Phase 5C: risk_score, has_ui_selectors, required_roles + ## QA Test Scenarios & Edge Cases)
    ├── workflows/                            # End-to-end execution & business process flows
    ├── requirements/                         # Atomic REQ-* files with BRD pages, lineage & status
    ├── concepts/                             # Book concepts: definitions, full worked solutions, provenance per field
    ├── testplans/                            # TP-<REQ>.md generated test plans (`generate-tests`)
    ├── tasks/                                # Active & completed project tasks linked to commits
    ├── decisions/                            # ADRs (status: proposed / accepted / superseded)
    ├── customizations/                       # Is project ki framework wiring: overrides, plugins, observers, routes_and_layout, frontend, problems (har row file:line@commit); Phase 5E: PLUGIN_INVENTORY.md, custom_modules/, third_party_plugins/
    └── lessons/                              # Admitted lessons only (v3.0: 2-Confirmation Quarantine Gate ke baad promote)

knowledge/_frameworks/<framework>/<version>/  # Framework pack, us version ke sab projects me shared (built on demand)
    ├── PACK.md · sources/ · standards/ · wiring/ · testing/ · security/
    ├── playbooks/                            # Storefront E2E & Admin/API QA playbooks (`src/frameworks/playbooks.py`, Built Phase 4C)
    └── rules.yaml (human-reviewed) · wiring_spec.yaml · glossary.yaml
```

### v3.0 Knowledge Storage & Memory Rules (Built vs. Hardening Upgrades)

| Storage Component | Pehle Kya Hota Tha (`c0b2aaf`) | v3.0 Senior-Level Hardening Upgrade (Phase 5) |
|---|---|---|
| **`lessons/<module>.md` & `lesson_gate.py`** | Ek verified fail→pass run par lesson `lessons/` mein admit ho sakta tha (cosine `>= 0.85` dedup ke saath). | **2-Confirmation Rule & Auto-Quarantine:** Naya lesson pehle PostgreSQL mein `candidate` state mein rehta hai; jab tak **2 alag runs** mein confirm (`confirmations >= 2`) na ho, active `lessons/*.md` mein promote nahi hota. Contradiction milne par auto-quarantine ho jata hai. |
| **PostgreSQL `bi_temporal_facts` & `knowledge_units`** | Active snapshot aur basic provenance/metadata (`trust_tier`) store hota tha. | Har chunk aur fact par **`confidence_score`**, **`trust_tier`** (`raw_authoritative` vs `derived_verified`), aur **`contradiction_count`** enforce honge. |
| **Multi-Turn QA State & Checkpoints** | `snapshot_archive.py` ingestion snapshots archive karta hai; multi-turn QA session state persistent checkpointed nahi tha. | **Persistent PostgreSQL Checkpointer (`src/db/connection.py`):** Har multi-turn QA debugging / triage session ka state step-by-step PostgreSQL mein save hoga taaki mid-run crash par exact node se resume ho sake. |
| **Retrieval Cache (`context_router.py`)** | `use_cag=False` default; har query par hybrid search chalta tha. | **Tiered CAG + CRAG:** `<100K` tokens ke single-module scope par pre-cached CAG `tool_result` context use hoga (eval-validated), aur bade multi-repo scopes par CRAG hybrid search chalega. |

### Framework knowledge flow

1. **Detect:** `src/frameworks/detector.py` **18 frameworks** (Magento 2, Shopify, Shopware 6, Laravel, Symfony, Drupal, WordPress, Django, Flask, FastAPI, Next.js, React, Vue, Angular, NestJS, Express, Spring Boot, Rails) manifests/lock files se padhta hai (koi LLM nahi) aur `framework` facts likhta hai. *(Built)*
2. **Pack check:** `_frameworks/<framework>/<version>/` hai to dobara research nahi. *(Built)*
3. **Research fan-out:** Google ADK `ParallelAgent` me 10 topic researchers (`deep-research` skill ke instructions) official docs aur coding standards laate hain; har URL ka snapshot SHA-256 ke saath; phir report writer (`deep-research/references/report-writer.md`) aur pack synthesizer (`framework-pack-synthesizer/SKILL.md`). *(Built; Magento 2.4 ka pehla live run done — 109 pages, 15/20 rules verified)*
4. **Verify:** har rule ka text stored official page me verbatim ho; `rules.yaml` human approval ke bina active nahi (`framework-approve`). *(Built)*
5. **Wiring extract:** repo ka framework wiring deterministic extractors se `kg_edges` aur `customizations/` pages me. *(Built: Magento 2 + Shopify + Shopware 6 + WordPress/WooCommerce + Laravel/Symfony + Django/FastAPI + React/Next/Express/NestJS/Angular + cross-repo `api_contract_link`)*
6. **Query:** `graph(plugins_for | preference_for | observers_for | route_trace | template_chain | mixins_for | wiring)` ya `search(..., expand_graph=True)`, phir `read_source` se declaring lines padh kar cite.

### Abhi kya bana hai vs Phase 5 (Hardening & Eval)

| Hissa | Status |
|---|---|
| Evidence ledger, grounding gate, snapshot-pinned `read_source`, eval harness | Built |
| Framework detector (18 stacks incl. Shopify & Shopware 6), PHP tree-sitter, Magento 2 wiring (`db_schema`, `mview`, `indexer`, `widget`, MFTF), `customizations/` pages | Built, end-to-end test PostgreSQL par pass |
| `kg_edges` scope/properties, `cross_repo_edges`, `test_runs`, `facts` per-project key, `events/tasks/trace_links/lessons` tables | Built |
| Pack registry, snapshot store, brief generator, verifier, ADK agent, CLI, `scope="framework"` search, MCP server | Built |
| Dedicated ADK Agent Skills (`src/skill_loader.py` + 10 skills under `src/skill/`) | Built (18/18 skill tests pass) |
| Lesson admission gate + semantic dedup (`cosine >= 0.85`, deterministic code) | Built |
| Suspect links (dono ends ka hash), "tested" sirf requirement-marked test se, `events/tasks/trace_links/lessons` tables fill | Built |
| Conformance Runner (regex + graph + allowlisted linters, sirf approved rules) | Built |
| Per-claim support check, fusion tuning, `push-wiki`, production `pg_textsearch` gate, overview facts-only | Built |
| `ingest-book` + Teacher mode (`ask --mode teach`), webhook listener | Built |
| Phase 3: `generate-tests`, `record-test-run`, `review-pr`, `tracker-sync` (Jira/Linear) | Built (live services par abhi nahi chala) |
| **Phase 4A:** Shopify & Shopware 6 detector/seeds + 5 wiring extractors (`shopify`, `shopware`, `wordpress` + Blade, `python_web`, `js_ts`) | **Built & Tested** (`test_phase4_upgrades.py`) |
| **Phase 4B:** Atomic `brd_table` units, single-hit `expand_parent`, semantic dedup (`cosine >= 0.85`), CAG `<100K` `tool_result` router, cross-repo `api_contract_link` (`link-repos`), `search()` flags (`source_ids`, `frameworks`, `use_hyde`, `expand_graph`, `use_cag`) | **Built & Tested** |
| **Phase 4C:** Live QA Bridge (`run-qa`, `playwright_runner.py`, e-commerce `playbooks.py`, read-only `triage_loop.py` + `admit_verified_fix()`) | **Built & Tested** (185 offline tests pass) |
| **Phase 5 (Next):** Multi-framework golden eval suites (`>=95%`), Playwright **Vision** screenshot triage (`failure.png`), SQL area composite index + `area_ambiguity` flag, scanned PDF OCR/VLM fallback + Gate #6, JS/TS Tree-sitter pass, live production smoke test & Magento client pilot | **Planned (Phase 5)** |

Har markdown file ke upar metadata: `id`, `type`, `status` (`draft | verified | stale`), `derived_from` (source path/page + **content hash** + commit), `valid_from`, `superseded_by`. Source ka koi hash badle to file apne aap `stale` ho jati hai.

---

## 3. Complete Roster: 4 Pipeline Workers + 7 Execution Agents

Pehle ye farq: jo kaam code kar sakta hai (parse, hash, diff, existence check), wo **deterministic worker** hai, LLM agent nahi. LLM ka likha har text galti ki jagah hai, isliye pipeline mai LLM sirf wahan hai jahan samajhna zaroori hai.

* **Tier A — Knowledge Pipeline (4 workers, Celery):** knowledge banate, verify karte aur update karte hain.
* **Tier B — Execution & Problem-Solving (7 agents, LLM):** queries, tasks, design, QA aur teaching.

| # | Name | Type | Core Responsibility | Tools | Write access |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1** | **Ingestion & Parser Worker** | Code | Docling/pypdf se parse; page gates (section 10) + split-table stitch; Python AST + Tree-sitter PHP + Multi-Framework Wiring extractors; secrets gate. | Docling, pypdf, AST, Tree-sitter, Wiring Extractors | Sirf staging units |
| **2** | **Knowledge Compiler** | **LLM (proposer)** | Units + code graph + real code lines se template ke hisab se article draft likhta hai. | Templates, `read_source` | Sirf draft articles (staging) |
| **3** | **Verifier** | Code first, small model, LLM judge last | Tiered check (section 6): entity existence, span/quote match, claim-vs-span support. | AST symbol tracer, span matcher, HHEM/MiniCheck-type checker | Status flags: `verified / stale / rejected` |
| **4** | **Sync & Impact Worker** | Code | Git diff, symbol-body hash, caller-set change, suspect links; rebuild queue banata hai. | Git, hash store, Doorstop-style fingerprints | Rebuild queue, `log.md` |
| **5** | **Coordinator & Router** | LLM | Request classify karta hai, Hinglish sawaal ko English mai rewrite karta hai, plan banata hai. | `INDEX.md`, intent classifier | Kuchh nahi |
| **6** | **Project Manager (PM)** | LLM | Goals ko tasks mai todta hai, requirement coverage dekhta hai, release readiness. | `query_facts`, `tasks/`, `requirements/` | Tasks ka proposal |
| **7** | **Business Analyst (BA)** | LLM | BRD requirements aur business rules, BRD-vs-code gaps, BRD version delta. | `outline/`, `requirements/`, `search` | Link/requirement proposals (review queue) |
| **8** | **Solutions Architect** | LLM | Design, dependencies, blast radius, ADR draft. | `graph`, `architecture/`, `decisions/` | ADR proposal (`proposed`) |
| **9** | **Technical Lead** | LLM | Code-level solution, PR review, module fixes. | `read_source`, `modules/`, `lessons/` | PR/patch proposal; merge nahi |
| **10** | **Troubleshooter / QA** | LLM | Browser/API tests chalata hai, bug ka root cause nikalta hai. | Playwright/API runner (sandbox) | **Wiki mai nahi**; sirf lesson-candidate event |
| **11** | **Teacher** | LLM | 1000p book se step-by-step padhata hai (section 13). | `outline/`, `concepts/`, `read_source`, calculator | Learner attempt log |

**Rollout rule:** Shuruat **ek hi agent** se karo, jiske paas 4 tools aur role prompts (BA / Architect / Tech Lead modes) hon. Alag agents tabhi banao jab evaluation (section 11) dikhaye ki isse sahi jawab badhe. Research mai complex scaffolds simple loop se consistently behtar nahi nikle, aur teen parallel agents ka kharcha teen guna hota hai.

---

## 4. Execution Topology: Kaun Parallel, Kaun Sequential?

### A. Parallel Execution Groups

1. **Parallel Group 1 — Ingestion (Knowledge Build):** Document Analyzer (`2A`) aur Code Analyzer (`2B`) parallel, kyunki BRD/book parsing aur AST parsing ek doosre pe dependent nahi.
2. **Parallel Group 2 — Multi-perspective analysis (sirf complex change requests pe, aur sirf agar evaluation mai fayda dikhe):** BA, Architect aur Tech Lead parallel. Simple sawaalon pe ek hi agent.
3. **Parallel Group 3 — Hybrid retrieval branches (`search` ke andar):** Vector, BM25, symbol trigram aur graph traversal parallel, fir fusion aur reranking.

### B. Sequential Chains

1. **Knowledge Compilation Chain:**
   `Ingestion Worker` ──► `Compiler (draft)` ──► `Verifier` ──► `Publish (snapshot cut-over)`
   *(Verifier pass nahi karta to article publish nahi hota.)*
2. **Action & QA Chain:**
   `Analysis` ──► `PM (task breakdown)` ──► `Troubleshooter/QA (sandbox test)` ──► `Verifier (citation & evidence check)` ──► `Final Output`
3. **Knowledge Upgrade Chain:**
   `Event (PR merge / test result / new BRD)` ──► `Sync Worker` ──► `Compiler` ──► `Verifier` ──► `Snapshot Cut-Over`
   *(Har commit pe nahi: PR merge pe, debounce ke saath, warna updates ki baadh aur kharcha dono badhte hain.)*

---

## 5. End-to-End Agentic Workflow (Step-by-Step · v3.0 Closed-Loop CRAG + Fresh Critic)

```text
[User Query / New Task / Git Commit / QA Failure]
                       │
                       ▼
┌──────────────────────────────────────────────────────────┐
│ STEP 1: Coordinator & Router + Retrieval Sandboxing      │  ──► Intent classify + Hinglish rewrite +
│  • Tiered CAG (<100K) vs Hybrid RAG -> CRAG Score Check  │      Low score par HyDE second-pass; still low -> Abstain
│  • Read-Only Sandboxing: wrap spans in <source_data>     │
└──────────────────────┬───────────────────────────────────┘
                       │
        ┌──────────────┼──────────────┐             (STEP 2: STRICT CONTEXT-ISOLATED PARALLEL FAN-OUT)
        ▼              ▼              ▼
┌──────────────┐ ┌──────────────┐ ┌──────────────┐
│  BA Agent    │ │  Architect   │ │  Tech Lead   │  ──► Isolated context windows; Synthesizer ko raw history nahi,
│ (BRD & REQs) │ │ (Graph/ADRs) │ │ (Code/Bugs)  │      sirf Structured Evidence Ledger JSON bhejte hain
└──────┬───────┘ └──────┬───────┘ └──────┬───────┘
       └──────────────┼──────────────┘             (FAN-IN: Structured Evidence Ledger JSON -> temperature=0.0)
                      ▼
┌──────────────────────────────────────────────────────────┐
│ STEP 3: PM / Troubleshooter / Teacher Agent (Serial)     │  ──► Task plan / QA sandbox test / Book worked steps
│         (Persistent PostgreSQL Session Checkpoints)      │      Crash par last saved checkpoint se resume
└──────────────────────┬───────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────┐
│ STEP 4: Fresh-Context Critic Gate (temperature=0.0)      │  ──► Blind to generator reasoning: sirf (Claim + Exact Span)
│         Citation Verifier + Support Check                │      verify karta hai; final jawab raw span cite karta hai
└──────────────────────┬───────────────────────────────────┘
                       │
          ┌────────────┴────────────┐
          ▼ (Verified)              ▼ (Failed / Missing Evidence)
┌──────────────────────┐  ┌──────────────────────────────────────┐
│ Grounded Response +  │  │ Programmatic Abstention Lock         │
│ Exact Citations      │  │ ("No verified evidence found")       │
└──────────┬───────────┘  └──────────────────────────────────────┘
           │
           ▼ (If New Fix / New Commit / New Task)
┌──────────────────────────────────────────────────────────┐
│ STEP 5: Sync & Impact Worker (Async Loop)                │  ──► tasks/, modules/ incrementally; lessons/ sirf
│         2-Confirmation Quarantine Gate                   │      >= 2 independent confirmations ke baad promote
└──────────────────────────────────────────────────────────┘
```

---

## 6. Hallucination Roknay ke Rules & Failure Guardrails (v3.0 Verifier, Grounding & Sandboxing)

1. **Citation API / Evidence Ledger se nikle + Programmatic Abstention Lock:** Tools `search_result` / ledger-tracked blocks return karte hain (`source` = `path:start-end@commit` ya `doc:<source_id> p.start-end`). **v3.0 Hardening:** Core claim ke cited span ya threshold fail hone par output rewrite karne ke bajay hard-coded `"No verified evidence found"` return hota hai (`temperature=0.0` factual Q&A, code analysis aur verification par enforced).
2. **Fresh-Context Critic Gate (Verifier ke teen tier):** (a) code: cited span exist karta hai aur ledger/quote match karta hai; (b) chhota checker (`support_check.py`: lexical + embedding similarity); (c) **Blind Fresh-Context Critic (`temperature=0.0`)** — generator agent ki reasoning trace hide karke sirf `(Claim + Exact Source Span)` verify karta hai taaki self-confirmation bias zero ho.
3. **Wiki article ki verification:** pehle deterministic check ki article mai jo function, class, file, flag, config key aaye wo graph mai us commit pe maujood hain (ETF); fir sentence-by-sentence check code aur ek-hop dependency context ke against.
4. **Wiki page retrieval aid hai, citation nahi.** Final jawab raw source span cite karta hai (`citable: true` only).
5. **Abstention mechanism:** jab claim citation ya support check fail kare, code jawab ko `"No evidence found"` mai badal de. Sirf prompt mai permission kaafi nahi: context mai jawab na ho tab bhi models 15-40% sawaalon pe galat jawab dete hain.
6. **Ek jawab, ek snapshot:** purana aur naya version mix nahi hota (`snapshot_id`).

### Failure Modes & v3.0 Guardrails Table

| Failure Mode / Risk | Guardrail & Recovery Rule | Target / Code Module |
|---|---|---|
| **Low Retrieval Confidence** | Reranker top-3 score log karein; threshold se neeche ho toh **CRAG HyDE second-pass search** chalayein; phir bhi low rahe toh hallucinate karne ke bajay abstain / clarification maangein. | `src/retrieval/hybrid_search.py`, `context_router.py` |
| **Untrusted Repo Prompt Injection** | Ingested code comments, READMEs, PDF spans, aur MCP snippets ko hamesha read-only **`<source_data>` untrusted delimiters** mein wrap karein; `secrets_gate.py` credentials block karta hai. | `src/retrieval/tools.py`, `src/mcp_config.py`, `secrets_gate.py` |
| **Mid-Run Crash / Session Loss** | Multi-turn QA triage / LangGraph sessions **persistent PostgreSQL checkpoints** se exact node par resume hon + atomic **`snapshot_archive.py`** rollback se active KB kabhi corrupt na ho. | `src/db/connection.py`, `src/db/snapshot_archive.py` |
| **Fake Citations / Misinterpretation** | **Programmatic Abstention Lock** + **Fresh-Context Critic Gate** (`temperature=0.0`, blind to generator reasoning) + `STRICT_GROUNDING` / `STRICT_SUPPORT`. | `citation_verifier.py`, `support_check.py`, `grounding.py` |
| **Context Rot / Token Bloat** | `PROJECT_OVERVIEW.md` cap (`<=200` lines) + **Strict Sub-Agent Context Isolation** (Specialists Synthesizer ko raw history nahi, sirf **Evidence Ledger JSON** dete hain). | `qa_agent/team/orchestrator.py`, `specialists.py` |
| **Flaky Tests / Memory Poisoning** | **2-Confirmation Promotion Rule** (`candidate` in Postgres → `>= 2` runs confirm par active `lessons/<module>.md`; contradiction par auto-quarantine). | `lesson_gate.py`, `triage_loop.py`, `schema.py` |

---

## 7. Agents Knowledge Base se Data Kaise Get Karte Hain? (4-Tool Interface)

Koi agent direct database ya raw folder dump nahi padhta. Sab ek **Knowledge Retrieval Engine (4 read-only tools)** se data lete hain. Tools ki sankhya 4 hi rahe: routing `search` ke andar hoti hai, kyunki agents alag semantic tool ko bahut kam use karte hain.

1. **`search(query, scope)`:** Tiered CAG + CRAG routing (`context_router.py` `<100K` tokens single-module preload as `tool_result` spans, ya `hybrid_search.py` Vector + BM25 OR + symbol trigram + RRF + Cross-Encoder Reranker). **v3.0 CRAG Loop:** reranker top-3 score threshold se kam ho toh HyDE query rewrite se second pass chalta hai, aur saare returned spans `<source_data>` delimiters mein wrap hote hain. *(Phase 4B Built inside `search()`: `source_ids`/`frameworks` filters, `expand_parent`, `use_hyde`, `use_cag`, `expand_graph`.)*
2. **`read_source(source_id, start, end)`:** Raw store se exact lines (`commit:path:line`) ya exact pages (`page_start–page_end`).
3. **`graph(symbol, relation_type, depth)`:** Callers, callees, impacted files aur `REQ-*` trace links, har edge pe tag (`EXTRACTED / INFERRED / HUMAN_VERIFIED`).
4. **`query_facts(structured_filter)`:** Counting aur listing wale sawaal ("kitne tasks pending", "kaunsi requirements failed") seedha SQL se.

Prompt mai sirf `PROJECT_OVERVIEW.md` (100-200 lines, jo repo khud nahi dikhata wahi: build/test, non-obvious rules, tools ki index). LLM-generated context files se kharcha ~20% badha aur success nahi, isliye ise facts store se generate karo aur isme lessons kabhi append mat karo.

---

## 8. Continuous Learning & Real-Time Upgrade Loop

Har SDLC aur QA event ek **append-only event** hai, aur status sirf saboot se aage badhta hai:

| Event | Status / badlav | Knowledge mai kya hota hai |
| :--- | :--- | :--- |
| Task create | `planned` | `tasks/TASK-<id>.md`, requirement se link (task banate waqt chuna hua) |
| PR merge | `implemented` | Sync Worker changed functions aur unke callers ka hash check karta hai; sirf impacted `modules/*.md` stale; Compiler → Verifier se rebuild |
| Test pass (requirement-marked) | `tested` | Test evidence requirement aur module pe jud jata hai |
| Test fail | `failed` | Lesson **`candidate`** event PostgreSQL mein (seedha active `lessons/` mein nahi) |
| Fix + 2nd independent pass (**v3.0**) | `admitted` | **2-Confirmation Quarantine Gate:** Jab tak `confirmations >= 2` runs na hon, active `lessons/<module>.md` mein promote nahi hota; contradiction par auto-quarantine |
| Naya BRD version | `changed` | Badli requirements ke purane links band; naye `not_verified` |

**Status ke niyam:**
* `tested` sirf tab jab test par requirement marker ho. Coverage sirf dikhata hai ki code chala, ye nahi ki requirement poori hui.
* Link ka type uske source se aata hai (merged PR, passing test), kisi model ke shabdon se nahi.
* Purana fact kabhi delete nahi hota, usko closing date milti hai.

**Lessons admission rules (v3.0 2-Confirmation Quarantine Gate)** (kismat se hui failure se bana lesson agle session ko 11.6% baar galat raaste le gaya, jabki waise 0.4%):
1. Lessons safal fix aur passing run se bhi bante hain, sirf failure se nahi; "no lesson" ek valid outcome hai.
2. **2-Confirmation Promotion Rule & Auto-Quarantine (v3.0 Phase 5):** Koi bhi naya QA lesson seedha active `lessons/<module>.md` mein nahi jaata — pehle PostgreSQL mein `candidate` state mein rehta hai, aur jab tak kam se kam **2 alag runs** mein confirm (`confirmations >= 2`) na ho jaye, promote nahi hota. Contradiction milne par auto-quarantine (`status = 'quarantined'`) ho jata hai.
3. Har lesson ek chhota record: `id`, source events, root cause ka evidence, scope, `confidence_score`, `trust_tier`, aur confirm/contradict counters.
4. Merge aur update deterministic code se (`cosine >= 0.85` dedup). Poora LLM rewrite nahi: ek rewrite mai playbook 18,282 se 122 tokens ho gaya aur accuracy baseline se neeche gayi.
5. Consolidation job reviewable diff propose karta hai, in-place edit nahi.
6. Lessons module ke hisab se tab dikhte hain jab agent usi module ko chhue; overview mai nahi.
7. Raw events wiki ke saath search ho sakte rahein: distilled memory mai evidence kho jata hai.
8. Flaky test lesson loop ko galat lessons dega, isliye flaky tests alag mark aur quarantine hon.

---

## 9. Requirement ↔ Task ↔ Code ↔ Test Links

LLM se "ye code ye requirement implement karta hai" nikalna abhi bharosemand nahi hai (sabse achhi peer-reviewed pipeline ka average F1 0.32; GPT-5 lagane se bhi sudhar nahi). Isliye links **kaam ke waqt banein**, inference sirf candidate de:

| Link | Kahan se aata hai | Kamzori |
| :--- | :--- | :--- |
| Requirement → task | Task banate waqt chuna jata hai | Insaan ki galti |
| Task → commit/PR | Branch ya PR title mai task ID, **merge pe enforce** | Bina enforcement ke ~60% commits pe ID nahi hoti; bundled PR links ko mota kar deta hai |
| Commit → files | Git diff | 40 files badli to 40 link |
| Files → tests | coverage.py per-test contexts | Coverage execution dikhata hai, verification nahi |
| Test → requirement | Test pe requirement marker, tool se checked | Marker iraada batata hai, sahi hona nahi |

**Suspect links:** har link pe dono sire ka hash accept karte waqt store hota hai (Doorstop model). Koi sira badle to link `suspect` aur requirement `needs_reverification` jab tak insaan ya naya passing test clear na kare. Hash function body aur requirement ke normative text ka ho, poori file ka nahi.

**Purane code ke liye:** inference sirf candidates deta hai jo **human review queue** mai jaate hain. Do cheezein accuracy badhati hain: reviewed glossary (business term → component → files; F1 0.86 vs 0.06) aur issue→commit matching (top-1 precision 0.82-0.95). **"Link nahi mila" ka matlab "implement nahi hua" nahi hai**, wo "unknown" hai.

**BRD requirements:** BRD ko section aur numbering se deterministic units mai todo (re-run par same units), LLM sirf chhote snippets ke audit ke liye. ID ek baar assign, kabhi content se nahi. Naye version mai ID tabhi aage badhe jab similarity bahut high ho, baaki review mai; `supersedes / split-from / merged-into` lineage likho. Jis requirement ke numbers ya "shall/may" badle ho use hamesha review karo.

---

## 10. Ingestion Gates (Parsing Quality)

Parsers chupchaap galti karte hain (ek AI parser ne jaan-boojhkar galat likhe shabdon mai se 58.6% "theek" kar diye), isliye parsing aur indexing ke beech gates:

1. Parsed page count = raw PDF ka page count. **DOCX ko pehle PDF mai badlo**, tabhi page numbers asli hote hain.
2. Har page ka text PDF ke text layer se match: length ratio, shared words, numbers aur units.
3. Detected headings PDF bookmarks ya printed contents page se match, outline tree banne se pehle.
4. Repeated paragraphs nahi; page ke neeche khatam hui table agle page ki table se check.
5. Fail hone par: doosra parser (MinerU / Azure Document Intelligence), fir insaan. Ye gates hamara anumaan hain; unki false-alarm rate kisi ne nahi mapi.

Har unit pe: parser name/version/config, PDF page index **aur** printed page label, page **range** (chunk page ke beech mai shuru ho sakta hai), aur `generated` flag model-likhi cheezon (figure description, context prefix) pe. Figure alag unit: image, page, box, caption, aur alag flagged description.

---

## 11. Evaluation Harness (Pehle Banao)

Research mai kisi ne ye nahi naapa ki "cited wiki + code graph" agent ko behtar banata hai. Isliye build se pehle naap:

* **Golden set:** shuruat 200 sawaal (anumaan; 100 pe 90% accuracy ka asli range ~83-94% rehta hai). 25-30% unanswerable: nothing-found, near-miss aur out-of-date (purane commit pe maujood function). Har sawaal ke saath gold evidence span.
* **Judge:** temperature 0, repeats, doosre model-family ka judge, 50-100 expert-annotated outputs pe calibrate. Wrong-answer aur wrong-refusal alag.
* **Configuration arms (ContextBench-style):** (1) sirf grep + read, (2) + graph, (3) + wiki articles, (4) + embeddings. Har arm pe context precision aur recall. Ek arm tabhi rakho jab wo measurable fayda de.
* **Overview test:** fixed task set pe `PROJECT_OVERVIEW.md` ke saath aur bina.
* **Seeded poison aur injection items** test set mai.

---

## 12. Safety: Stored Content Untrusted Hai

Planted jhooth bhi asli span hota hai aur har citation check pass kar leta hai (paanch planted texts se 90% attack success ek study mai).

* **Rule of Two:** koi agent session in teen mai se do se zyada na rakhe: untrusted input padhna, sensitive access/private data, bahar kuchh badalna ya bhejna. Troubleshooter browser pages padhta hai, isliye uska wiki mai write access nahi, secrets nahi, sirf sandbox test credentials.
* Stored content sirf `tool_result` blocks mai, source label ke saath; system prompt mai kabhi nahi.
* Har unit aur page pe trust tier; summary apne source se upar rank nahi hoti.
* Lessons aur decisions description ki tarah store hon, imperative ("hamesha X karo") ki tarah nahi. Ingested AGENTS.md / CLAUDE.md / README repository ke baare mai data hain, instructions nahi.
* Agent edits `decisions/` aur `lessons/` mai proposed record ya PR ke roop mai; machine-owned state (task status, fact validity) free-text pages se bahar.
* Read path read-only aur secret-free.

---

## 13. Teacher Agent (1000-Page Books)

* Teacher pehle `outline/` tree se section dhoondhta hai, `read_source` se asli pages padhta hai, `concepts/` se worked solutions, fir samjhata hai.
* **Poore worked solutions store karo** (statement, full steps, final answer, pages), page pointer nahi. Jin tutors ne strong accuracy di, sab ke prompt mai exact problem ka vetted solution tha.
* Page references **system likhe**, un pages ki id se jo khuli; model type na kare (best retrieval ne sahi page 68.6% pe pehle rakha, aur LLM re-ranker ne page numbers gadh liye).
* Concept page ke har field pe provenance: `book (page)`, `generated`, `human-reviewed`. "Common mistakes", figure descriptions aur practice questions zyadatar generated honge.
* Book ka apna order default; LLM-extracted prerequisite links (F1 0.29-0.35, 28% galat edges ulte) sirf reviewed "pehle ye revise karo" suggestions.
* Jis number ko book se copy nahi kiya, wo calculator tool se. Generated practice questions learner ko dikhne se pehle review. Seedha answer nahi, ek-ek step; learner aage badh sake.
* Mastery aur review scheduling chhote code mai (jaise FSRS) attempt log ke upar; LLM mastery estimate chance level pe hai.
* Out-of-book sawaalon ke liye alag test set: kisi published tutor ne uski refusal accuracy nahi mapi.

---

## 14. Inter-Agent Dependency Matrix

| Consumer | Depends On | Kya Input Leta Hai? | Dependency Type |
| :--- | :--- | :--- | :--- |
| **Compiler** | `Ingestion & Parser Worker` | Parsed units, `outline/`, `graph.json`, real code lines | **Hard Blocking (Sequential)** |
| **Verifier** | `Compiler` + execution agents | Draft articles, proposed answers, cited spans | **Hard Blocking (Gatekeeper)** |
| **BA / Architect / Tech Lead** | `Coordinator` | Rewritten sub-queries, `project_id`, `snapshot_id` | **Parallel Trigger (agar eval mai fayda)** |
| **PM Agent** | `BA` + `Architect` | `REQ-*` list, effort aur blast radius | **Fan-In Aggregation** |
| **Troubleshooter / QA** | `Tech Lead` + `BA` | Expected behavior (BRD), endpoints/locators, past lessons | **Sequential Execution** |
| **Sync & Impact Worker** | Git webhooks (PR merge) + QA results | Merged diffs, requirement-marked test results | **Event-Driven Async** |
| **Teacher** | `outline/` + `concepts/` | Chapter hierarchy, page ranges, vetted solutions | **On-Demand Sequential** |

---

## 15. Build Order (Research ke Hisab se)

1. **Measurement harness** (section 11): golden set aur grep+read baseline.
2. **Retrieval aur ingestion, jo schema nahi badalte:** BM25 extension (pg_textsearch), reranker, ingestion gates, `search_result` citations, per-project partition.
3. **Verifier ke tiers** aur wiki ke liye entity-existence check.
4. **Link enforcement:** task ID merge gate, coverage contexts, suspect links, review queue.
5. **Lesson loop sabse aakhir mai,** admission gate ke peeche; iska coding mai evidence sabse kamzor aur hazard sabse saaf hai.
6. **Multi-agent split** sirf tab jab step 1 ka harness fayda dikhaye.

Language-server se AST `INFERRED` edges ki batch confirmation baad ka option hai (har language ke liye alag toolchain chahiye).

---

## 16. Phase 4 Built Guardrails & Phase 5 Hardening Roadmap

Phase 4A/4B/4C code mein implement ho chuke hain aur sections 6, 7, 8, 11, 12 ke saare safety rules strictly enforced hain:

1. **4-Tool Interface intact (Sec 7):** `source_ids`, `frameworks`, `expand_parent`, `use_hyde`, `use_cag`, aur `expand_graph` sab `search()` ke andar hain — naye retrieval tools nahi banaye gaye.
2. **CAG & HyDE anti-hallucination (Sec 6 & 12):** `context_router.py` CAG preload kabhi system prompt mein dump nahi karta — sirf citable `tool_result` blocks (`path:line@commit`) deta hai aur Evidence Ledger mein register karta hai. HyDE snippet sirf vector branch mein chalta hai, kabhi citable evidence nahi banta.
3. **Live Playwright Runner "Rule of Two" (Sec 8 & 12):** `playwright_runner.py` sirf allowlisted staging/localhost `QA_BASE_URL` chalata hai (`ExecutionSafetyError` on non-allowlisted hosts). `triage_loop.py` strictly read-only hai; failure sirf `candidate` event banata hai, aur `admit_verified_fix()` flaky runs ko reject karke **failed-before → passed-after** re-run par `lesson_gate.py` + deterministic cosine dedup (`>= 0.85`) chalata hai (**Phase 5 v3.0** ise **2-Confirmation Quarantine Gate** tak tighten karega: `confirmations >= 2` ke bina active `lessons/*.md` promotion nahi).
4. **Eval Gate (Sec 11):** `use_hyde`, `use_cag`, aur `expand_graph` default `False` hain jab tak Phase 5 ke golden suites (`>= 95%` citation accuracy, `0%` fabricated citation pass rate, `10/10` unanswerable abstention) par measurable gain prove na ho.
5. **Phase 5 Senior-Level Hardening Execution Checklist (4 Production Steps):**
   - *Step 1 (`support_check.py`, `tools.py`, `providers/llm.py`):* Factual Q&A, code analysis, aur verification calls par `temperature=0.0` lock + hard abstention fallback + Fresh-Context Critic Gate; `docs/eval/golden_questions.example.jsonl` mein 10 unanswerable questions par `10/10` `"No evidence found"`.
   - *Step 2 (`hybrid_search.py`):* Reranker scores log + CRAG low-confidence HyDE second-pass; Hinglish/vague queries par `test_retrieval_grounding.py` recall lift.
   - *Step 3 (`src/db/connection.py`, `snapshot_archive.py`):* Persistent PostgreSQL checkpointing + rollback; mid-run interrupt ke baad last saved checkpoint se clean resume.
   - *Step 4 (`tests/test_hardening.py`, `src/eval/harness.py`):* Dummy file fake-rule injection + broken line citations + `<source_data>` sandboxing eval → citation accuracy `>= 95%`, fabricated citation pass rate `0%`.

---

## 17. Complete Problem → Solution Playbook (Zero Hallucination, Agentic QA Data & Safe Self-Updating KB)

| Goal / Problem | Exact Built Solution (Codebase) | Phase 5 Final Hardening |
|---|---|---|
| **1. Agent kabhi hallucinate na kare** (fake file/line/page ya unsupported claim) | • Per-question **Evidence Ledger** (`evidence.py`) + **Citation Verifier** (`citation_verifier.py`) + 1 retry → automatic abstention (`grounding.py`)<br>• **Per-Claim Support Check** (`support_check.py`) har claim ko cited span se match karta hai<br>• `read_source` pinned `git show <commit>:<path>` padhta hai (zero version mixing)<br>• `PROJECT_OVERVIEW.md` facts-only (`safe_inline`); CAG sirf `tool_result` spans mein; HyDE non-citable | • **Programmatic Abstention Lock + `temperature=0.0`** (10/10 unanswerable abstention)<br>• **Fresh-Context Critic Gate** (blind to generator reasoning)<br>• **`<source_data>` sandboxing** + poisoned-source eval (`>= 95%` citation accuracy, `0%` fabricated) |
| **2. Agentic QA testing ke waqt agent ko proper data milta rahe** | • **18 frameworks detected** + deep wiring extractors (Magento 2, Shopify, Shopware 6, WordPress/WooCommerce, Laravel/Symfony, Django/FastAPI, React/Next/Express/Nest/Angular)<br>• **Cross-Repo `api_contract_link`** (`cross_repo.py`, `link-repos`) Frontend `fetch()` ko Backend endpoint se jodta hai<br>• **Atomic `brd_table` units** + `expand_parent` + `source_ids`/`frameworks` toggles + `expand_graph=True` (1-hop wiring + cross-repo + lessons ek hi call mein)<br>• Pre-built E-Commerce QA Playbooks (`playbooks.py`: `storefront_e2e`, `admin_api`) + `playwright_runner.py` failure bundle (`junit`, `console`, `4xx/5xx`, `DOM`, `failure.png`) | • **6 Deep QA Repo Extraction Signals (Sec 18):** UI selectors/test-ids, validation/regex constraints, DB migrations & state machines, cross-framework ACL `required_roles`, Git `fix:` churn hotspots, OpenAPI/GraphQL error payloads<br>• **3 Wiki Compilation Upgrades:** `risk_score` frontmatter, `## QA Test Scenarios & Edge Cases`, `architecture/test_environment.md`<br>• **CRAG low-confidence HyDE loop** + **Tiered CAG `<100K`** + **Sub-Agent Context Isolation** (Evidence Ledger JSON only)<br>• **Playwright Vision triage** + SQL area composite index + `area_ambiguity: true` + OCR/VLM Gate #6 + JS/TS Tree-sitter pass |
| **3. KB hamesha accurately aur safely update hoti rahe** | • **GitHub Webhook + Sync Engine** (`sync_engine.py`, `serve-webhook`): `body_sha256` & `callers_sha256` diff se sirf impacted `modules/*.md` rebuild hote hain; Doorstop suspect links flag hote hain (`lifecycle.py`)<br>• **Atomic Snapshot Cut-Over:** `active_snapshot_id` tabhi flip hota hai jab validation gates pass hon (zero broken live state)<br>• **Closed-Loop QA Upgrade:** `run-qa` → `test_runs` + `test_feedback.py` (`REQ` failed/verified, `task` blocked/verified) → `triage_loop.py` → fix ke baad passing re-run par hi `admit_verified_fix()` + `lesson_gate.py` + **cosine `>= 0.85` dedup** se `lessons/<module>.md` update hota hai (`PROJECT_OVERVIEW.md` kabhi bloat nahi hota) | • **2-Confirmation Quarantine Gate** (`confirmations >= 2` to promote `candidate` → active `lessons/<module>.md`; contradiction par auto-quarantine)<br>• **Persistent PostgreSQL Checkpointing** + `snapshot_archive.py` rollback<br>• Production PostgreSQL 17 (`pg_textsearch` + `pgvector >= 0.8.4` HNSW) smoke test + Magento 2.4 `framework-approve` + client pilot |

---

## 18. Deep QA Repo Knowledge Extraction (Phase 5C — Next-Level QA Testing)

Static code graph (built-in AST + Tree-sitter + framework wiring) aur Wiki Compiler ke baad, zero-flaky selectors, exact edge-case payloads, DB state validation, aur hidden business rules ke liye repo ingestion aur wiki compilation mein **6 extraction signals** aur **3 compilation upgrades** add kiye ja rahe hain *(note: Magento 2 `acl.xml`, `db_schema.xml`, aur `MFTF` pehle se built hain; Phase 5C ise cross-framework aur UI/validation/churn level tak extend karta hai)*:

### A. Repo se Extract Karne Wale 6 High-Impact Knowledge Signals

| # | Repo Knowledge Signal | QA Testing ke Liye Kyun Zaroori Hai? | Kahan & Kaise Add Karein? (Target) |
|---|---|---|---|
| **1. UI Selector & Test-ID Map** | `.phtml`, `.liquid`, `.jsx`/`.tsx`, `.vue`, `.blade.php` mein exact `data-testid`, `id`, `name`, `aria-label`, `role`, aur form `action` URLs | Brittle XPaths khatam honge aur `playwright_runner.py` / `test_generator.py` mein flaky UI tests ~80% kam honge | `src/ingestion/magento_frontend.py`, `wordpress_extractor.py`, `shopify_extractor.py`, `js_ts_framework_extractor.py` → `ui_selectors` / `kg_nodes` metadata |
| **2. Validation Rules, Regex & Boundary Constraints** | Magento `validation.js` / `DataObject`, Laravel `FormRequest`, Django `Serializer` / `Validators`, Zod/Yup schemas, SQL `NOT NULL` / `UNIQUE` / `CHECK` | `test_generator.py` sirf happy-path nahi, balki **exact negative & boundary test cases** (max length, invalid regex, negative cart qty, duplicate email) generate karega | `src/ingestion/code_analyzer.py` + `php_analyzer.py` → `requirements/` & `modules/` |
| **3. DB Schema, Migrations & State Machine Transitions** | Order/Payment State Machines (`pending -> processing -> shipped -> refunded`), Alembic/Django/Laravel/Prisma migrations + `db_schema.xml` | Illegal transitions (`cancelled` order → `refund`) aur post-test DB state assertions automatically verify honge | `src/ingestion/schema_extractor.py` → `architecture/db_state_machines.md` |
| **4. Auth Roles, Permissions (ACL) & Middleware Guards** | Magento `acl.xml` (built), Laravel Gates/Policies, Django `@permission_required`, Express/NestJS RBAC guards | Customer vs Admin role par automatic **`403 Forbidden` Security & Role-Matrix Tests** banenge | `src/ingestion/framework_wiring.py` → route/API nodes par `required_roles` metadata |
| **5. Existing Test Suite & Git Bug-Fix History Mining** | Existing `tests/`, MFTF, Cypress/Playwright specs + Git history ke `fix:` / `bug:` commits (high-churn hotspot files) | High-churn hotspot modules **High-Priority Regression** mark honge aur `lessons/` candidates seed honge | `src/ingestion/git_ingestor.py` → commit churn + `fix:` hotspot analyzer |
| **6. API Request/Response Payload Contracts & Error Codes** | OpenAPI/Swagger, `.graphqls` schemas, Postman collections, aur controller response JSON + HTTP codes (`200`, `400`, `401`, `422`) | QA agent ko exact request body keys, headers, aur expected error codes milenge — bina guess kiye | `src/ingestion/api_contract_extractor.py` → `architecture/API_CATALOG.md` & `knowledge_units` |

### B. KB Compilation & Retrieval Mein 3 Quality Upgrades (`wiki_compiler.py` + `test_generator.py`)

1. **Testability & Risk Scoring Frontmatter (`modules/*.md`):** Har module article ke YAML frontmatter mein `risk_score` (Git bug-fix frequency + payment/checkout exposure), `has_ui_selectors: true/false`, aur `required_roles` add honge taaki `test_generator.py` sabse pehle high-risk modules ke tests banaye.
2. **Pre-Built `## QA Test Scenarios & Edge Cases [EXTRACTED]` Matrix (`modules/*.md`):** Har module wiki mein ek structured QA Test Matrix section compile hoga (Preconditions, Valid Inputs, Invalid Boundary Inputs, Expected DB State, UI Selectors) jise `test_generator.py` seedha consume karega.
3. **Environment & Seed Data Profile (`architecture/test_environment.md`):** `.env.example`, `docker-compose.yml`, fixtures, aur seeders se safe non-secret test profiles, sample product SKUs, coupon codes, aur payment sandbox flags extract honge (`secrets_gate.py` real credentials ko block karta rahega).

### C. Prioritized Next Steps (Codebase Implementation Order)

1. **Priority 1 — UI Selector & Form Constraint Extractor (`src/ingestion/`):** `magento_frontend.py`, `wordpress_extractor.py`, `shopify_extractor.py`, aur `js_ts_framework_extractor.py` ko extend karke DOM attributes, form `action`, aur input validation rules `kg_nodes` metadata mein save karein. *Verification:* Kisi bhi form component par `graph()` chalane par exact input fields, validation rules, aur submit endpoint ek saath return hon.
2. **Priority 2 — Git Bug-Hotspot & DB Schema/ACL Extractor (`git_ingestor.py`, `schema_extractor.py`, `framework_wiring.py`):** Git `fix:` churn hotspots, DB migration state transitions, aur `required_roles` guards extract karein. *Verification:* `modules/*.md` YAML frontmatter mein `risk_score` aur `required_roles` auto-populate hon.
3. **Priority 3 — Module Wiki QA Test Matrix (`wiki_compiler.py`, `test_generator.py`):** Har module mein `## QA Test Scenarios & Edge Cases [EXTRACTED]` compile karein aur `test_generator.py` ko exact extracted selectors consume karne ke liye wire karein. *Verification:* Generated Playwright specs mein guessed locators ki jagah repo se extracted exact selectors use hon.

---

## 19. Impact-Based Smart Checkout Testing & Stateful E-Commerce QA (Phase 5D)

E-commerce stacks (Magento 2, Shopify, WooCommerce, Shopware 6, MERN/MEAN) mein **Checkout** sabse revenue-critical aur fragile flow hai — ek chhota DI plugin, JS mixin, shipping rule, ya tax calculation change poora order flow break kar sakta hai. Har commit par 30+ minute ka full checkout suite chalane ke bajay, Phase 5D **3–5 minute** mein exact regression verify karne ke liye **6 Checkout QA Capabilities** aur **Standard 7-Step Checkout E2E Gate** add karta hai:

### A. Checkout & E-Commerce Functional Testing ke 6 Critical Upgrades

| # | Missing E-Commerce QA Capability | Checkout Testing mein Kyun Zaroori Hai? | `QAAgenticAI` Codebase Target |
|---|---|---|---|
| **1. Graph-Driven Impact Checkout Selection** *(Blast-Radius)* | Har commit par 100+ checkout cases chalana slow (30+ min) hota hai | Built-in AST + `magento_wiring.py` / `framework_wiring.py` (`graph(affected)`) se check karein ki changed file (`di.xml`, shipping plugin, payment controller, cart JS) checkout graph ke kis node ko chhooti hai — aur **sirf impacted checkout scenarios** run karein | `src/qa_gen/test_generator.py` (`select_impacted_checkout_tests(changed_files)`) |
| **2. Checkout State-Matrix & Permutation Engine** | Bugs single path mein nahi, combinations mein aate hain (Guest/Logged-in × Simple/Configurable × Coupon / 100% Discount × Free/Flat Shipping × COD/Stripe/UPI × Out-of-stock cart) | Edge cases jaise *"100% discount coupon + zero payment gateway"* ya *"out-of-stock item in saved cart"* miss nahi honge | `src/frameworks/playbooks.py` (Pairwise E-Commerce Checkout Decision Matrix) |
| **3. Payment Gateway Sandbox & Webhook Interceptor** | Async webhooks (`payment_intent.succeeded`, `order.paid`) fail hone par UI success dikhta hai par order `Pending Payment` mein atak jata hai | UI "Thank You" page ke saath backend webhook delivery aur order status transition verify hoga | `src/execution/playwright_runner.py` (`page.on("response")` XHR/Fetch/GraphQL interceptor + sandbox card/UPI auto-filler) |
| **4. Deterministic Math & Price Integrity Oracle** | Rounding, tier pricing, aur multi-currency mein 1-rupee/cent mismatch se payment gateway order reject kar deta hai | LLM se math karwane ke bajay deterministic Python calculator assert karega: `Subtotal - Discount + Tax + Shipping == Grand Total` | `src/execution/playwright_runner.py` (Cart & Order Math Assertion Engine) |
| **5. Isolated Test Data & Cart Reset Fixture** | Purane failed test ka cart item, logged-in session, ya exhausted coupon agle test ko false-fail karta hai | Har checkout run clean state (`fresh guest/customer session + known in-stock SKU + reset coupon`) se start aur cleanup par reset hoga | `src/execution/playwright_runner.py` (pre-test API/cookie reset + post-test cleanup hook) |
| **6. Multi-Layer Failure Triage (UI vs API vs DB vs Plugin)** | Checkout fail hone par exact pata chale ki selector toota hai, HTTP `500` aaya hai, ya Magento/WooCommerce plugin ne exception diya | `network_errors` + console/server log + `graph()` blame-tracing se exact culprit `file:line@commit` niklega | `src/execution/triage_loop.py` + `src/ingestion/lesson_gate.py` (2-confirmation gate ke through) |

### B. Standard 7-Step Checkout E2E Deployment Gate (`test_runner.py` & `playwright_runner.py`)

1. **Product Discovery & Variant Selection:** Category/Search → PDP → Size/Color swatch selection → Stock availability check.
2. **Cart Mutations & Math Check:** Add to cart → Quantity increment/decrement → Mini-cart & Cart page total sync.
3. **Promo Code & Tax Calculation:** Valid coupon apply → Invalid/expired coupon rejection → Shipping address/pincode change par Tax/GST & Shipping recalculation.
4. **Customer Auth State:** Guest checkout email entry vs Existing customer login (saved addresses load check).
5. **Shipping & Payment Method Switching:** Standard vs Express toggle par Grand Total update → Sandbox Card / COD / Wallet selection.
6. **Order Placement & Network Verification:** "Place Order" click → Double-click prevention → Payment API `200 OK` → Redirect to Order Success page with valid Order ID.
7. **Post-Order State & Inventory Check:** "My Orders" mein order status (`Processing` / `Pending`) aur product stock decrement verify karna.

### C. 5-Day Implementation Sequence

1. **Days 1–2 (`playbooks.py`, `test_generator.py`):** Checkout Permutation Matrix aur `graph(affected)` based `select_impacted_checkout_tests(changed_files)` banayein. *Verify:* Shipping/discount file mein dummy change par sirf impacted checkout tests select hon.
2. **Days 3–4 (`playwright_runner.py`):** Cart & Order Math validator, sandbox payment form filler, XHR/GraphQL capture, aur pre/post session reset fixture add karein. *Verify:* Galat tax/total par runner test fail mark karke screenshot + API response save kare.
3. **Day 5 (`triage_loop.py`, `lesson_gate.py`):** Failed checkout API endpoint ko `graph()` se trace karke culprit plugin/controller `file:line@commit` nikalen aur candidate/2-confirmation lesson gate mein record karein. *Verify:* Planted coupon bug par exact culprit file + line number identify hokar `lesson_gate.py` mein log ho.

---

## 20. Composer & Paid/Third-Party Plugin Intelligence Pipeline (Phase 5E)

Real-world Magento 2, Laravel, Shopware 6, aur WordPress/WooCommerce projects mein core framework ke alawa **Custom Modules (`app/code/`)** aur **Paid/Third-Party Plugins (`composer.json`, `composer.lock`, `vendor/`)** hi ~70% business logic (payment gateways, shipping rules, ERP sync, custom checkout, promotions) chalate hain. Agar engine `vendor/` ko poori tarah skip kare toh paid plugin interceptors invisible reh jate hain, aur agar poora `vendor/` index kare toh DB bloat ho jata hai. Phase 5E (`wiring_common.py` ke existing selective MFTF reader ko extend karte hue) **4-tier deterministic classification** aur **selective plugin indexing** add karta hai:

### A. Composer se 4-Tier Package Classification (`src/ingestion/composer_analyzer.py`)

`composer.json`, `composer.lock`, `vendor/composer/installed.json`, aur `app/etc/config.php` ko deterministically parse karke har package ko classify kiya jata hai:

| Category | Detection Rule (`composer.json` / `composer.lock` / Directory) | Examples | Knowledge Base Action |
|---|---|---|---|
| **1. Core Framework** | `magento/*`, `laravel/framework`, `symfony/*`, `shopware/core`, `wordpress/core` | `magento/module-checkout`, `magento/module-sales` | **Skip Deep Indexing** (sirf version aur interface signatures rakhein taaki DB bloat na ho) |
| **2. Custom In-House Code** | `app/code/<ClientVendor>/*`, `app/design/*`, custom `src/` packages | `app/code/Acme/CustomCheckout` | **100% Deep AST + XML + UI Indexing** + Full Wiki Articles (`modules/` & `customizations/custom_modules/`) |
| **3. Paid / Commercial Plugins** | `composer.lock` mein private repo URL (`repo.mageplaza.com`, `composer.amasty.com`, `mirror.mirasvit.com`, `aheadworks`, `bsscommerce`, `stripe`, `razorpay`) OR proprietary license in `composer.json` | `amasty/module-one-step-checkout`, `mageplaza/layered-navigation`, `stripe/module-payments` | **Selective Deep Indexing** (sirf active plugins ke `di.xml`, `events.xml`, `routes.xml`, `system.xml`, `db_schema.xml`, aur public APIs index karein; internal boilerplate skip karein) |
| **4. Open-Source / Free Extensions** | `packagist.org` source URL + MIT/BSD/GPL license + `type: magento2-module` / `wordpress-plugin` | `msp/recaptcha`, `smile/elasticsuite` | **Metadata + Hook/Plugin Surface Indexing** (ye core checkout/cart ko kahan intercept kar raha hai) |

### B. Paid Plugin ka 4-Step Deep Extraction & Wiki Structure (`customizations/` Upgrade)

1. **Identity & License Extraction (`composer.lock` + `etc/module.xml` + `app/etc/config.php`):** Package name, version, vendor, `<sequence>` dependencies, aur enabled (`1`) vs disabled (`0`) status extract hota hai.
2. **Core Interception & Override Mapping (`di.xml` + `events.xml` + `routes.xml` + `db_schema.xml`):** Kaunse core class/flow ko hijack kar raha hai (e.g., `aroundSaveAddressInformation` on `ShippingInformationManagement`), custom URLs, aur plugin DB tables extract hote hain.
3. **Admin Configuration & Feature Flags (`etc/adminhtml/system.xml` + `etc/config.xml`):** Feature toggles aur exact XML config paths (e.g., `payment/stripe_payments/active`) extract hote hain.
4. **Targeted QA Test Scenarios (`test_generator.py`):** Extracted hooks, routes, aur admin toggles se plugin-specific test cases (e.g., Stripe 3DS redirect, custom delivery date persistence in `sales_order`) generate hote hain.

```text
knowledge/<project_id>/
├── sources/
│   └── composer_manifest.md          # Complete inventory: Total packages, Core vs Paid vs Free vs Custom counts
└── customizations/
    ├── PLUGIN_INVENTORY.md           # Master table: Plugin Name | Vendor | Paid/Free | Enabled | Version | Hooked Flows
    ├── custom_modules/               # In-house app/code/* custom modules deep docs (e.g., acme_custom_checkout.md)
    └── third_party_plugins/          # Paid & 3rd-party vendor/* plugins analysis (e.g., amasty_onestepcheckout.md, stripe_payments.md)
```

### C. 3-Step Implementation Sequence

1. **Step 1 (`src/ingestion/composer_analyzer.py`):** Root `composer.json`, `composer.lock`, `vendor/composer/installed.json`, aur `app/etc/config.php` parse karke `core_framework`, `paid_plugin`, `free_plugin`, aur `custom_module` classify karein. *Verify:* `sources/composer_manifest.md` mein exact counts dikhen.
2. **Step 2 (`src/ingestion/magento_wiring.py`, `framework_wiring.py`, `wiring_common.py`):** Sirf classified `paid_plugin` aur `free_plugin` ke `vendor/<vendor>/<module>/` folders par `di.xml`, `events.xml`, `routes.xml`, `system.xml`, aur `db_schema.xml` chalayein — `vendor/magento/*` skip rakhte hue. *Verify:* `graph("Magento\\Quote\\Model\\Quote")` mein custom modules ke saath paid plugin interceptors bhi ek hi graph mein dikhen.
3. **Step 3 (`src/ingestion/wiki_compiler.py`, `src/qa_gen/test_generator.py`):** `customizations/PLUGIN_INVENTORY.md`, `customizations/custom_modules/*.md`, aur `customizations/third_party_plugins/*.md` compile karke `test_generator.py` se link karein. *Verify:* Kisi bhi paid plugin ke baare mein poochne par agent exact functionality, config paths, aur QA test checklist cite kare.
