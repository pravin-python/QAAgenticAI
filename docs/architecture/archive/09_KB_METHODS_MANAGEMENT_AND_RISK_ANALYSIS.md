# QAAgenticAI — Knowledge Base Methods, Data Types, Storage Management, Accuracy Proof & Risk Analysis

> **Purpose:** Complete technical breakdown of **every method and data type** used to **generate, store, manage, and retrieve ("get")** knowledge in QAAgenticAI, **why this architecture produces accurate, grounded results**, and an **honest Risk & Mitigation Register**.
>
> **How to read the diagrams.** Every diagram below is drawn from the code as it exists today. Boxes with a **dashed border and the word "planned"** are Phase 5F designs that are *not built* (design and evidence: [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md)). Section 7 puts everything together as the life of one question.

| Diagram | Section | Question it answers |
|---|---|---|
| Tri-Store map | 1.1 | Where does each kind of knowledge live, and who may write to it? |
| Table relationships | 1.2 | How are the PostgreSQL tables related? |
| Ingestion by source type | 2.1 | What happens to a repo, a BRD or a book before anything is stored? |
| Framework pack flow | 2.2 | How does reusable framework knowledge get built and trusted? |
| Snapshot publish and rollback | 3.1 – 3.2 | How do readers never see half-built data? |
| Incremental sync | 3.3 | How does a new commit update only what changed? |
| Requirement and link states | 3.4 | When is a requirement "tested" or "verified"? |
| Lesson admission | 3.5 | How does a lesson get into the KB? |
| Hybrid search | 4.1 | How does one `search` call find the right spans? |
| Tool choice | 4.2 | Which tool does the agent use for which question? |
| Grounding gate | 5.1 | How is a wrong or unsupported answer stopped? |
| Risk map | 6.1 | At which stage does each risk bite? |
| Life of one question | 7.1 | The whole flow, end to end |

---

## 1. Storage Architecture: 3 Planes & All Knowledge Types

Instead of dumping everything into a single vector database (which loses structure, mixes versions, and causes hallucinations), QAAgenticAI stores knowledge across **3 coordinated planes** — each storing specific types of data:

| Plane | Location | Storage Technology | Exact Knowledge Types Stored | Mutability Rule |
|---|---|---|---|---|
| **Plane 1: Immutable Raw Store** | `data/raw/<project>/` *(target: `storage/<project>/`)* | Local filesystem + Git mirror | 1. Exact Git repo mirror (`git_mirror/`) with commit history<br/>2. Original BRD PDFs / DOCX / MD (`docs/`)<br/>3. 1000-page reference books (`books/`)<br/>4. Official framework doc page snapshots (`_frameworks/<fw>/<ver>/pages/`)<br/>5. Live QA test artifacts (`test_runs/<run_id>/`: JUnit XML, DOM, `failure.png`) | **Write-once / Read-only.** Agents NEVER edit raw files. Final proof comes from here (`git show <commit>:<path>`). |
| **Plane 2: Canonical Machine Store** | PostgreSQL 17+ (`qa_agentic_ai`) | Relational SQL + `LIST` Partitioning + `pgvector` (`halfvec`) + `pg_trgm` + `pg_textsearch` (BM25 / OR-FTS) + `pgcrypto` | 1. **`sources`:** Source registry (SHA-256, parser version, page gate stats, trust tier)<br/>2. **`snapshots`:** Atomic version envelopes (`building` → `published` or `failed`; the table also allows `validating` and `rolled_back`, which the current code does not set; replaced snapshots are kept as archive files, not as a status)<br/>3. **`knowledge_units`:** Atomic chunks (`code_symbol`, `code_file`, `brd_section`, `brd_table`, `figure`, `wiki_chunk`, `outline_node`)<br/>4. **`unit_embeddings`:** 2048-dim `halfvec` vectors keyed by `(project_id, unit_id, model_id, content_sha256)`<br/>5. **`kg_nodes` & `kg_edges`:** Code + Framework Knowledge Graph (classes, methods, files, routes, plugins, observers, events, templates, `scope`, `properties`, `body_sha256`, `callers_sha256`)<br/>6. **`outline_nodes`:** Hierarchical PageIndex ToC tree (exact page ranges)<br/>7. **`requirements`:** Atomic `REQ-*` specs with BRD page spans & verification status<br/>8. **`facts`:** Bi-temporal deterministic facts (`tech_stack`, `framework`, `endpoint`, `manifest`)<br/>9. **`trace_links`:** Fingerprinted `REQ ↔ Task ↔ Commit ↔ Test` links (`candidate` / `active` / `suspect` / `closed`)<br/>10. **`events` & `lessons`:** Append-only SDLC audit log + test-confirmed QA root-cause lessons<br/>11. **`business_glossary` *(Phase 5F)*:** Client business term → code module/file/table mapping<br/>12. **`query_cache` *(Phase 5F)*:** Optional exact-match `grounded` answer cache (off by default; key and re-verification rules in doc 10) | **Transactional, with bi-temporal columns.** `valid_from` / `valid_until` and the `IS NULL` filters exist; no code sets `valid_until` to a time yet, so closing old rows is not implemented. Isolated per `project_id` partition. |
| **Plane 3: Human & Agent Wiki + Graph** | `data/wiki/<project>/` *(target: `knowledge/<project>/`)* | Standalone Git repo (Markdown + YAML frontmatter + HTML5 Canvas) | `PROJECT_OVERVIEW.md` (≤200 lines), `INDEX.md`, `schema.md`, `log.md`, `glossary.md` *(Phase 5F)*, **`graph.html`** (offline interactive visual graph), `sources/`, `outline/`, `architecture/`, `modules/`, `workflows/`, `customizations/`, `requirements/`, `concepts/`, `testplans/`, `tasks/`, `decisions/`, `lessons/` | **Navigation Aid Only (`citable: false`).** Compiled deterministically from Plane 1 & 2; every update is Git-committed. |

### 1.1 Tri-Store map: where knowledge lives and who may write to it

```mermaid
flowchart LR
    subgraph IN["Inputs"]
        I1["GitHub repository"]
        I2["BRD, specs, books<br/>PDF, DOCX, MD"]
        I3["Official framework docs<br/>allowlisted hosts only"]
        I4["Test runs<br/>JUnit, DOM, failure.png"]
    end
    subgraph P1["Plane 1: Raw store, write-once"]
        R1["git_mirror/ with full history"]
        R2["docs/ and books/ originals"]
        R3["_frameworks/fw/ver/pages/"]
        R4["test_runs/"]
    end
    subgraph P2["Plane 2: PostgreSQL 17, canonical, one partition per project"]
        D1["knowledge_units<br/>sources, outline_nodes"]
        D2["unit_embeddings<br/>halfvec 2048"]
        D3["kg_nodes, kg_edges"]
        D4["requirements, facts"]
        D5["events, tasks, trace_links, lessons"]
        D6["business_glossary, query_cache<br/>planned Phase 5F"]:::planned
    end
    subgraph P3["Plane 3: Git wiki, navigation aid only, never citable"]
        W1["PROJECT_OVERVIEW.md, INDEX.md"]
        W2["modules, architecture, requirements, lessons"]
        W3["graph.html offline graph"]
    end
    AG["ADK agents<br/>5 read-only tools"]
    USER["User answer<br/>with verified citations"]

    I1 --> R1
    I2 --> R2
    I3 --> R3
    I4 --> R4
    P1 -->|"parse, quality gates, embed"| P2
    P2 -->|"compile deterministically"| P3
    P2 -->|"search, graph, query_facts"| AG
    P1 -->|"read_source = git show commit:path"| AG
    P3 -.->|"hints only"| AG
    AG --> USER

    classDef planned stroke-dasharray: 5 5,stroke:#888,color:#888
```

**Reading the map:** only the deterministic pipeline writes to Planes 2 and 3; agents have read-only tools. Final proof of any claim comes from Plane 1 (the exact commit or PDF page), not from the wiki.

### 1.2 How the PostgreSQL tables relate

Foreign keys exist where drawn with real keys (`projects`, `snapshots`, `sources`, `requirements`, `facts`, `events`, `tasks`, `trace_links`, `lessons`, `test_runs`). The partitioned tables `knowledge_units` and `unit_embeddings` and the graph tables are linked by `(project_id, snapshot_id, unit_id)` values, not by foreign-key constraints.

```mermaid
erDiagram
    projects ||--o{ snapshots : "has"
    projects ||--o{ sources : "has"
    projects ||--o{ requirements : "has"
    projects ||--o{ facts : "has"
    projects ||--o{ events : "logs"
    projects ||--o{ tasks : "tracks"
    projects ||--o{ trace_links : "links"
    projects ||--o{ lessons : "learns"
    projects ||--o{ test_runs : "runs"
    sources ||--o{ outline_nodes : "has ToC"
    sources ||--o{ requirements : "yields"
    sources ||--o{ knowledge_units : "produces"
    snapshots ||--o{ knowledge_units : "versions"
    snapshots ||--o{ kg_nodes : "versions"
    knowledge_units ||--o{ unit_embeddings : "embedded as"
    embedding_models ||--o{ unit_embeddings : "model"
    kg_nodes ||--o{ kg_edges : "src and dst"

    projects {
        text project_id PK
        bigint active_snapshot_id "the one snapshot readers see"
        text active_embed_model
    }
    snapshots {
        bigint snapshot_id PK
        text status "building, published, failed"
        text wiki_git_commit
        text trigger_type
    }
    sources {
        text source_id PK
        text source_type "github_repo, brd, book, tech_doc"
        text version_label "commit or version"
        text content_sha256
        text trust_tier
    }
    knowledge_units {
        text unit_id PK
        text unit_type "code_symbol, brd_section, wiki_chunk"
        text commit_sha
        int line_start
        int pdf_page_start
        text content_sha256
        timestamptz valid_until "NULL means active"
    }
    unit_embeddings {
        text unit_id PK
        text model_id PK
        text content_sha256 "cache key"
        text embed_status "pending, ready, failed"
    }
    kg_nodes {
        text node_id PK
        text node_kind
        text body_sha256
        text callers_sha256
    }
    kg_edges {
        text edge_kind
        text scope "area, for example frontend"
        text provenance_tag "EXTRACTED, ORACLE_CONFIRMED"
    }
    requirements {
        text req_uid PK
        text status "not_verified, tested, verified, failed, suspect"
        int pdf_page_start
    }
    trace_links {
        text link_id PK
        text status "candidate, active, suspect, closed"
        text src_hash
        text dst_hash
    }
    lessons {
        text lesson_id PK
        text status "candidate, admitted, retired"
        int confirmations
    }
```

---

## 2. Generation & Ingestion Methods (Generate Time Par Kaise Banta Hai)

Every source goes through **specialized deterministic parsers and quality gates** before anything is stored:

| # | Method / Engine | Used For | How It Works (Code Reference) | Why This Method? |
|---|---|---|---|---|
| **1** | **Secrets Quarantine Gate** | Every repo file | Blocks credential paths (`.env`, `*.pem`, `*.key`, `secrets.*`) and regex-scans content for AWS, NVIDIA, OpenAI, GitHub and Google keys and private-key blocks ([secrets_gate.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/secrets_gate.py)). | Prevents API keys or passwords from ever entering embeddings or LLM context. |
| **2** | **Framework & Manifest Detector** | Repo root & sub-roots | Deterministic parsing of `composer.json`/`lock`, `requirements.txt`, `pyproject.toml`, `package.json`, `pom.xml`, `Gemfile`, `go.mod`, and marker files (`manage.py`, `registration.php`, `etc/module.xml`) ([detector.py](file:///e:/Django_project/internal/QAAgenticAI/src/frameworks/detector.py)). | Zero-LLM exact version detection (`Django 4.2`, `Magento 2.4`) with `file:line` proof. |
| **3** | **AST & Tree-Sitter Code Parsing** | Source code | Python `ast` for `.py`, `tree-sitter-php` for `.php`/`.phtml` (FQCN classes, methods, inheritance, constructor injection), multi-lang JS/TS/web extractors ([code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py), [php_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/php_analyzer.py)). | Exact line ranges (`line_start`–`line_end`), real symbol boundaries, zero token cost. |
| **4** | **Framework Wiring Extractors** | Declarative configs | Deterministic XML/JS/HTML parsers (`lxml` with `sourceline`) for Magento 2 (`di.xml` preferences/plugins/virtualTypes, `events.xml`, `routes.xml`, layout XML, `.phtml`, RequireJS, Hyvä), Django/FastAPI, Laravel/WP, Shopify, Shopware 6, React/Next ([magento_wiring.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/magento_wiring.py)). | Captures hidden framework execution chains invisible to plain syntax parsers. |
| **5** | **Community Clustering & Change Hashes** | Code graph | NetworkX **Louvain** community detection groups related files/symbols into logical modules; computes `body_sha256` & `callers_sha256` per symbol ([code_analyzer.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/code_analyzer.py)). | Creates clean subsystem articles (`modules/*.md`) and enables Agent 6 incremental diff sync. |
| **6** | **Document Parsing + 5 Per-Page Quality Gates** | BRDs & 1000p Books | LibreOffice DOCX→PDF + Docling (`pypdf`/`python-docx` fallback) validated page-by-page against the raw PDF text layer: (1) length ratio parsed vs raw (0.70 to 1.60), (2) token overlap of at least 0.70, (3) numbers preserved, (4) a paragraph repeated 3 or more times, (5) empty page ([brd_parser.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/brd_parser.py)). | Guarantees no BRD table, number, or page silently disappears during OCR/PDF extraction. |
| **7** | **PageIndex ToC & `REQ-*` Extractor** | BRDs & Books | Builds hierarchical `outline_nodes` with exact `page_start`–`page_end` and extracts atomic `REQ-*` / normative statements with page spans. | Lets agents navigate 400–1000 page documents like a human reading a Table of Contents. |
| **8** | **Parallel 10-Topic Framework Research** | Reusable Framework Packs | Google ADK `ParallelAgent` (10 researchers on allowlisted official hosts only) → immutable page snapshots → Report Writer → Pack Synthesizer → Deterministic verbatim Quote Verifier → Human approval ([qa_agent/framework_team/](file:///e:/Django_project/internal/QAAgenticAI/qa_agent/framework_team/agents.py)). | Gives agents verified official framework knowledge (`_fw_magento2_2_4`) reused across all projects. |
| **9** | **Wiki Compilation + ETF 2-Retry Gate** | Plane 3 Markdown Wiki | Compiles 14-folder wiki + `customizations/` + `graph.html`. Optional LLM summaries pass deterministic **ETF Entity-Existence Check** (max 2 retries; quarantined as `draft` if still ungrounded) ([wiki_compiler.py](file:///e:/Django_project/internal/QAAgenticAI/src/ingestion/wiki_compiler.py)). | Stops hallucinated class/file names from ever being marked `verified` in the wiki. |
| **10** | **Content-Hash Cached Dense Embeddings + 422 Bisect** | `unit_embeddings` | Checks `(project_id, model_id, content_sha256)` cache first; embeds only new/changed chunks via NVIDIA `nemotron-3.5-embed-1b` (2048-d). On HTTP 400/422 content-safety errors, automatically **binary-bisects** the batch so 1 screened chunk never kills 31 valid chunks ([embeddings.py](file:///e:/Django_project/internal/QAAgenticAI/src/providers/embeddings.py)). | 90%+ cost savings on re-ingests + production resilience on real 200+ file codebases. |

### 2.1 Ingestion by source type: what is checked before anything is stored

```mermaid
flowchart TD
    subgraph REPO["GitHub repository"]
        A1["Secrets quarantine gate<br/>blocks .env, keys, tokens"] --> A2["Framework and manifest detector<br/>composer.json, requirements.txt, marker files"]
        A2 --> A3["AST and tree-sitter parsing<br/>exact line ranges per symbol"]
        A3 --> A4["Framework wiring extractors<br/>di.xml, events, routes, layout, MFTF"]
        A4 --> A5["Louvain communities<br/>body_sha256 and callers_sha256"]
    end
    subgraph DOC["BRD, spec or reference book"]
        B1["LibreOffice DOCX to PDF, Docling or pypdf"] --> B2{"5 per-page gates<br/>empty page, length ratio, token overlap, numbers kept, repeated paragraph"}
        B2 -->|"page passes"| B3["PageIndex ToC and atomic REQ-* extraction"]
        B2 -->|"page fails"| B4["page listed in quarantined_pages and flagged, its text is still chunked"]
    end
    A5 --> U["knowledge_units<br/>code_symbol, code_file"]
    A5 --> G["kg_nodes, kg_edges, facts"]
    B3 --> U2["knowledge_units<br/>brd_section, brd_table, figure"]
    B3 --> O["outline_nodes, requirements"]
    U --> EM
    U2 --> EM
    subgraph EM["Embeddings"]
        E1{"content_sha256 already embedded for this model?"} -->|"yes"| E2["reuse, no API call"]
        E1 -->|"no"| E3["NVIDIA NIM 2048-d vectors"]
        E3 -->|"HTTP 400 or 422"| E4["binary bisect: only the flagged chunk is skipped"]
    end
    EM --> V["unit_embeddings"]
    G --> W["Wiki compiler<br/>14 folders, graph.html"]
    O --> W
    W --> W2{"ETF entity-existence check<br/>named classes and files must exist"}
    W2 -->|"ok"| W3["wiki committed to its own Git repo"]
    W2 -->|"fails twice"| W4["page kept as draft, not verified"]
```

### 2.2 Framework pack flow: reusable knowledge about Magento, Django and others

```mermaid
flowchart TD
    D["Detector finds framework and major.minor<br/>for example Magento 2.4"] --> Q{"Verified pack exists<br/>and is fresh?"}
    Q -->|"yes"| L["Link the project to _fw_magento2_2_4<br/>0 LLM calls"]
    Q -->|"no"| R["10 parallel ADK researchers<br/>official hosts only, from the registry"]
    R --> S["Immutable page snapshots in Plane 1"]
    S --> SY["Pack synthesizer<br/>articles, rules, wiring, glossary, oracles"]
    SY --> VF{"Verifier: every quote found verbatim in a stored page?"}
    VF -->|"at least 50% of items verified"| PV["Pack marked verified"]
    VF -->|"less"| PU["Pack stays unverified"]
    PV --> H{"Rule approved by a person?"}
    H -->|"yes"| ACT["Rule becomes active<br/>used by framework-check"]
    H -->|"no"| INACT["Rule stays inactive"]
    PV --> L
    L --> USE["Agents search with scope framework<br/>conformance runner checks project code against active rules"]
```

---

## 3. Storage & Lifecycle Management Methods (Store Karte Time Kaise Manage Hota Hai)

How QAAgenticAI keeps Plane 1, Plane 2, and Plane 3 synchronized without corruption or version mixing:

1. **Per-Project `LIST` Partitioning:** Every project gets its own PostgreSQL partition (`knowledge_units_p_<slug>`, `unit_embeddings_p_<slug>`). Project A's term frequencies or vectors can NEVER pollute Project B's rankings.
2. **Atomic Snapshot Publishing & In-Transaction Carry-Forward:**
   - Every ingest starts in a staging snapshot (`status = 'building'`).
   - Previously ingested sources of other types (e.g., keeping GitHub repo units when uploading BRD v2) are carried forward **inside the single publish transaction** right before `projects.active_snapshot_id` flips.
   - Concurrent readers never see half-built data or missing sources; failed builds leave the old active snapshot 100% intact.
3. **Snapshot Archiving & Rollback (`snapshot-show`, `snapshot-rollback`):** Replaced snapshots are archived so teams can run "as of snapshot N" queries or roll back cleanly.
4. **Bi-Temporal Versioning (`valid_from`, `valid_until`):** The columns exist and every active query enforces `valid_until IS NULL`, but **no code sets `valid_until` to a time yet**: closing old rows is not implemented (planned).
5. **Agent 6 Incremental Hash-Diff Sync (`qa_kb.py sync-repo`):** Re-parses the whole repository and always publishes a new snapshot. It compares `body_sha256` & `callers_sha256` against the previous active snapshot and walks reverse `kg_edges` (2-hop blast radius) to decide which module wiki pages are recompiled; unchanged wiki files & cached embeddings are reused.
6. **Fingerprinted Traceability (`trace_links`):** Links `REQ ↔ Task ↔ Commit ↔ Test` store fingerprints of both ends; if code or requirement changes, the link automatically flips to `suspect` until re-confirmed (`trace-confirm`).
7. **Test-Confirmed Lesson Admission Gate (`lesson_gate.py`):** Only fixes backed by a real code span and verified test pass enter `lessons/<module>.md`; unconfirmed ideas remain hidden candidates, and `PROJECT_OVERVIEW.md` is NEVER polluted by lessons.
8. **Periodic Reconciliation *(Phase 5F, `qa_kb.py reconcile`, report-only by default)*:** Compares the `git_mirror` tip (ancestor check) vs the PostgreSQL active snapshot vs `INDEX.md` and per-partition counts, and classifies drift. Repair builds a new snapshot; expiry and purge are separate, capped runs after a retention period (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 3).

### 3.1 Atomic snapshot publish: readers never see half-built data

```mermaid
sequenceDiagram
    autonumber
    participant CLI as ingest-repo, ingest-brd, sync-repo
    participant PG as PostgreSQL
    participant RD as Readers: agents and tools
    participant WK as Wiki Git repo

    CLI->>PG: create staging snapshot, status building
    CLI->>PG: archive the current active snapshot to a jsonl.gz file
    Note over RD,PG: readers keep using projects.active_snapshot_id, still the old one
    CLI->>PG: write units, graph, facts, requirements and embeddings under the new snapshot_id
    CLI->>WK: compile wiki and git commit
    alt build succeeds
        CLI->>PG: BEGIN
        CLI->>PG: carry forward rows of sources that were not re-ingested
        CLI->>PG: snapshot status published, wiki commit recorded
        CLI->>PG: SET active_snapshot_id to the new snapshot
        CLI->>PG: COMMIT
        RD->>PG: next query sees the new snapshot
    else build fails
        CLI->>PG: rollback and mark snapshot failed
        Note over RD,PG: active_snapshot_id is unchanged, old data is intact
    end
```

### 3.2 Snapshot states and rollback

```mermaid
stateDiagram-v2
    [*] --> building: create staging snapshot
    building --> published: publish, atomic flip of active_snapshot_id
    building --> failed: error, the old snapshot stays active
    published --> building: snapshot-rollback N, new snapshot restored from archive N
    note right of published
        A later publish makes another snapshot active.
        The replaced one is kept as an archive file,
        so as-of queries and rollback still work.
    end note
```

A rollback never rewrites history: it creates a **new** snapshot (`trigger_type = rollback_to_N`) from the archive, after archiving the state it replaces, so the rollback can itself be undone.

### 3.3 Incremental sync: a new commit updates only what changed

```mermaid
flowchart TD
    N["New commit arrives<br/>webhook or qa_kb.py sync-repo"] --> H["Re-parse the whole repository<br/>compute body_sha256 and callers_sha256 per symbol"]
    H --> C{"Compare hashes with the active snapshot"}
    C -->|"all equal"| X["Wiki pages and embeddings are reused"]
    X --> P
    C -->|"some differ"| CH["Changed symbols"]
    CH --> B["Walk reverse kg_edges, 2 hops<br/>blast radius"]
    B --> M["Impacted modules only"]
    M --> W["Recompile only those wiki pages"]
    M --> E["Re-embed only chunks whose content_sha256 changed"]
    W --> P["Publish as a new snapshot, section 3.1"]
    E --> P
    P --> L["Check trace_links: a changed end flips a link to suspect"]
```

### 3.4 When a requirement counts as tested or verified

```mermaid
stateDiagram-v2
    [*] --> not_verified: requirement extracted from the BRD
    not_verified --> tested: an active marker link from a test file names it
    suspect --> tested: marker link is active again
    tested --> verified: a passing test run is recorded
    tested --> failed: a failing test run is recorded
    tested --> suspect: marker link or test changed or vanished
    verified --> suspect: marker link or test changed or vanished
    failed --> suspect: marker link or test changed or vanished
```

A tracker (Jira, Linear) can never set `verified`. Only a recorded passing run does.

```mermaid
stateDiagram-v2
    [*] --> candidate: link proposed
    candidate --> active: accepted, fingerprints of both ends stored
    active --> suspect: either end changed or went missing
    suspect --> active: ends match again, or a person runs trace-confirm
    active --> closed: valid_until set
    suspect --> closed: valid_until set
```

Fingerprints: code ends use `n1:` (code without comments), so a comment-only edit does not make a link suspect.

### 3.5 Lesson admission: how a lesson enters the KB

```mermaid
flowchart TD
    F["Failing test run or a fix commit"] --> C{"Real code span<br/>and verified fail then pass?"}
    C -->|"no"| H["Stored as candidate<br/>origin failure_only, hidden from agents"]
    C -->|"yes"| D{"Same lesson already admitted?<br/>semantic duplicate check"}
    D -->|"yes"| M["Merge into it, confirmations plus 1"]
    D -->|"no"| A["Admitted<br/>origin fix_confirmed"]
    A --> L["Shown in wiki lessons/module.md and to agents"]
    A -->|"a later test contradicts it"| X["contradictions plus 1, may be retired"]
    P["PROJECT_OVERVIEW.md is never edited by lessons"]:::note
    classDef note stroke-dasharray: 3 3
```

Phase 5A (planned) raises the bar to two independent confirmations before a lesson becomes active.

---

## 4. Retrieval ("Get") Methods: 6 Distinct Ways Agents Fetch Knowledge

A single vector search is terrible for code and specifications (it misses exact function names, cannot count totals, and cannot trace call chains). Therefore QAAgenticAI gives Google ADK agents **6 complementary retrieval methods** exposed cleanly through **5 Read-Only Tools** ([tools.py](file:///e:/Django_project/internal/QAAgenticAI/src/retrieval/tools.py)):

| # | Retrieval Method | Underlying Mechanism | Best Used For | Tool Interface |
|---|---|---|---|---|
| **1** | **Lexical Keyword Ranking** | `pg_textsearch` **BM25** (`<@>`) or built-in PostgreSQL **OR-semantics FTS** (`ts_rank_cd`) | Exact business terms, error messages, config keys, `REQ-*` IDs | `search(project_id, query, scope)` |
| **2** | **Trigram Symbol & Path Matching** | PostgreSQL **`pg_trgm` GIN index** on `symbol_or_path` (weighted `1.2x` in RRF) | Exact class/method/file names (`send_request`, `ProductRepository::save`, `di.xml`) | `search(project_id, query, scope)` |
| **3** | **Dense Semantic Vector Search** | **`pgvector halfvec(2048)`** cosine distance (`<=>`) with NVIDIA `nemotron-3.5-embed-1b` (+ Hinglish→English dual-branch rewrite + Phase 5F Business Glossary expansion) | Conceptual questions & paraphrased queries (*"user login kaise hota hai?"*) | `search(project_id, query, scope)` |
| **4** | **Fusion, Reranking & Context Shaping** | **Reciprocal Rank Fusion (`k=60`)** → **NVIDIA `nemotron-3.5-rerank-1b` cross-encoder** → **Wiki Cap (`≤ top_k // 4`)** → optional sibling merge / parent expansion / 1-hop graph expansion / `scope="framework"` | Combining all 3 search branches into high-precision top-K raw spans without wiki crowding | `search(..., scope="all\|code\|brd\|wiki\|framework")` |
| **5** | **Knowledge Graph Traversal** | Recursive SQL traversal over `kg_nodes` & `kg_edges` (area-scoped via `scope` & `properties`) | `callers`, `callees`, `affected` (blast radius), `communities`, Magento `plugins_for`, `preference_for`, `observers_for`, `route_trace`, `template_chain`, `mixins_for` | `graph(project_id, operation, target, depth)` |
| **6** | **Deterministic SQL Facts + Commit-Pinned Verbatim Reader** | Exact `COUNT(*)` / filtered SQL on `facts`, `requirements`, `outline_nodes`, `sources` + **`git show <commit>:<path>`** for raw code lines & exact BRD page lookup | Exact counts/lists ("how many endpoints/apps/requirements?") & verbatim line-by-line proof before citing | `query_facts(...)` & `read_source(...)` |

> **Plus 2 Fast-Path Accelerators:**
> - **CAG `<100K` Context Router** (`context_router.py`): For tiny single-module scopes, loads direct spans without multi-hop search overhead.
> - **Exact-match Answer Cache *(Phase 5F, off by default)***: identical repeated questions under an identical key (project and framework-pack snapshots, glossary version, model, prompt, settings) may return a previously `grounded` answer after its citations are re-verified. Speed gain not yet measured (see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 4).

### 4.1 Hybrid search: what one `search` call does

```mermaid
flowchart TD
    Q["search(project, query, scope, top_k)"] --> CG{"CAG enabled and scope under 100K tokens?<br/>off by default, eval-gated"}
    CG -->|"yes"| CG2["Preload all units as citable spans"]
    CG -->|"no"| RW{"Hinglish words in the query?"}
    RW -->|"yes"| RW2["Rewrite to English, keep the original too"]
    RW -->|"no"| BR
    RW2 --> BR
    GL["Glossary expansion<br/>planned Phase 5F: lexical and symbol branches only"]:::planned -.-> BR
    subgraph BR["Three branches over the active snapshot, filtered by scope"]
        L["Lexical: BM25 or built-in OR full-text search"]
        S["Symbol and path: pg_trgm, weight 1.2"]
        V["Vector: halfvec cosine, exact scan or optional HNSW"]
    end
    BR --> F["Reciprocal rank fusion, k = 60"]
    F --> RR["Cross-encoder reranker<br/>falls back to fusion order on error"]
    RR --> WC["Wiki cap: at most top_k // 4 wiki chunks"]
    WC --> OPT["Optional: sibling merge, parent expansion, 1-hop graph context"]
    OPT --> LG["Every returned span is written to the evidence ledger"]
    CG2 --> LG
    LG --> OUT["Result list with citation strings, plus engines and degraded flags"]
    classDef planned stroke-dasharray: 5 5,stroke:#888,color:#888
```

`engines` and `degraded` tell the agent when a branch ran in a weaker mode (for example `lexical_fallback:builtin_fts_ranking`), so a degraded search is never mistaken for "nothing exists".

### 4.2 Which tool for which question

```mermaid
flowchart LR
    Q["What does the question need?"]
    Q -->|"find code or text about a topic, paraphrase, Hinglish"| T1["search"]
    Q -->|"who calls this, what breaks if it changes, which plugins hit a class"| T2["graph"]
    Q -->|"how many, list all, requirement status"| T3["query_facts"]
    Q -->|"exact lines before citing"| T4["read_source"]
    Q -->|"which projects exist"| T5["list_projects"]
    T1 --> C1["Raw spans: the answer must cite them"]
    T4 --> C1
    T2 --> C2["Structured rows: no citation needed, truncated flag is reported"]
    T3 --> C2
    T5 --> C2
    C1 --> GT["Grounding gate, section 5.1"]
    C2 --> GT
```

---

## 5. Ye Sab Karne Se Result Proper Kyun Aayega? (Engineering Proof)

| Common AI / Naive RAG Failure | Why Naive RAG Gives Wrong Answers | How QAAgenticAI Prevents It (Result Guarantee) |
|---|---|---|
| **Hallucinated files or line numbers** | LLM invents plausible paths like `src/auth.py:42` from memory | **Per-Question Evidence Ledger + Citation Verifier:** Tools record every returned span; the agent MUST copy exact `[path:start-end@commit]` or `[doc:<source_id> p.X-Y]` strings. Unretrieved citations fail verification, trigger 1 retry, and otherwise lock into **Programmatic Abstention**. |
| **Missed code identifiers / wrong function** | Pure vector embeddings confuse `getUser` vs `createUser` | **3-Way Hybrid Search + `1.2x` `pg_trgm` Symbol Boost + Cross-Encoder Reranker** ranks exact symbols at the top. |
| **Wrong counts ("there are 4 endpoints" when 19 exist)** | Vector `top_k=8` cannot count all items in a repo | Agents are instructed to use **`query_facts`** (`SELECT COUNT(*)`) for all counts and inventories, with explicit `truncated` flags. |
| **Old vs New version confusion (`BRD v1` + `v2`)** | Old chunks remain in vector DB alongside new ones | **Atomic `active_snapshot_id` + `valid_until IS NULL` + `git show @commit`** ensures every search, graph walk, and file read sees ONE exact snapshot. |
| **Framework blind spots (Magento plugins, Django URLs)** | AST alone misses XML DI, observers, layout handles, routes | **Dedicated Framework Wiring Extractors + Official Framework Packs (`scope="framework"`)** connect config wiring straight into `kg_edges`. |
| **Silent PDF / Table data loss** | PDF parsers drop multi-column tables or loop on scans | **5 Deterministic Per-Page Quality Gates** catch length loss, low token overlap, lost numbers, repeated paragraphs and empty pages before storage. |
| **Hinglish / Client Jargon mismatch** | Users ask in Hinglish (*"refund window kitna hai"*) or client terms (*"COD Wallet"*) | **Dual-Branch Hinglish Rewrite** (keeps original + English query) + **Phase 5F Business Glossary Expansion** map domain terms directly to code. |
| **Answering when data doesn't exist** | Chatbots bluff when asked about missing features | **Strict Grounding Gate** enforces explicit `"No evidence found in the knowledge base."` whenever evidence is absent (verified on live GraphQL/crypto trap tests). |

### 5.1 The grounding gate: how a wrong answer is stopped

```mermaid
flowchart TD
    A["Agent draft answer"] --> V["Citation verifier<br/>every cited string must equal a span this turn's tools returned"]
    V --> D{"decide_grounding"}
    D -->|"model abstained"| AB1["abstained, shown as is"]
    D -->|"empty, invalid citation, no tool used,<br/>or search used but nothing cited"| R{"Retry already used?<br/>maximum 1 retry"}
    R -->|"no"| RP["Retry prompt names the bad citations"]
    RP --> A
    R -->|"yes"| AB2["Programmatic abstention:<br/>No evidence found in the knowledge base,<br/>plus the searches that were tried"]
    D -->|"valid citations,<br/>or only structured tools used"| SC{"Support check enabled?"}
    SC -->|"no"| OK
    SC -->|"yes"| S1["Per claim: lexical overlap, then embedding similarity,<br/>then optional LLM judge"]
    S1 --> ST{"STRICT_SUPPORT on?"}
    ST -->|"no, default"| RPT["Unsupported claims are reported, answer still shown"]
    ST -->|"yes"| RT["Unsupported claim goes back through retry, then abstention"]
    RPT --> OK["Grounded answer shown with its verdict"]
```

The ledger is created fresh for every question (and every turn of a chat), so a citation can only ever be checked against evidence retrieved *for that question*.

---

## 6. Honest Risk Register & Mitigations

No production AI system has zero risk. Below are the **real operational risks** in this architecture and how each is controlled:

| # | Risk | Severity | What Can Go Wrong Today | Built-In / Planned Mitigation |
|---|---|---|---|---|
| **1** | **`pg_textsearch` (BM25) missing on local Windows Postgres** | **High** (for prod quality) | Lexical branch falls back to PostgreSQL `ts_rank_cd` (OR-FTS), which scores noticeably lower than true BM25 (~0.33 vs ~0.69 nDCG@10 in benchmarks). | **No silent degradation:** every `search()` explicitly sets `engines.lexical = "fts_or"` and flags `degraded: ["lexical_fallback:builtin_fts_ranking"]`. **Production action:** deploy PostgreSQL 17 with `pg_textsearch` (Linux/Docker) before trusting final eval baselines. |
| **2** | **NVIDIA NIM Content-Safety HTTP 422 on Code Chunks / Reranker** | **Medium** | Real-world auth/security/HTML chunks occasionally trigger NVIDIA's content-safety filter (observed live: 35/412 chunks on `student-skill-swap`, 13/588 chunks on Magento docs, and occasional 422 on reranker). | **Mitigated live:** `OpenAICompatibleEmbedder` auto-bisects batches on 422 so only the single flagged chunk skips vectorization (remaining searchable via FTS + `pg_trgm` + `kg_nodes`); reranker safely falls back to RRF order and reports degradation. Optional: switch `ACTIVE_EMBED_PROVIDER` / `ACTIVE_LLM_PROVIDER` dynamically in `.env` (Gemini / OpenAI / Ollama). |
| **3** | **Exact Vector Scan Scaling (`pgvector 0.8.2`, No HNSW yet)** | **Medium** (at >50k units) | Vector search currently performs an exact scan within the project's `LIST` partition — fast for <20k units, slower beyond 50k–100k units. | Upgrade `pgvector` to **`>= 0.8.4`** (avoiding 0.8.2 HNSW graph-repair bugs) and run built-in `qa_kb.py create-ann-index --model <id>`. |
| **4** | **Citation Exists ≠ Claim Truly Supported** | **Medium** | An agent can cite a real retrieved span that does not actually prove the sentence it wrote. | Built-in **per-claim support check** (`src/retrieval/support_check.py`, `ENABLE_SUPPORT_CHECK`) + Phase 5 **Fresh-Context Critic Gate** (`temperature=0.0`, blind to generator reasoning). |
| **5** | **Static Analysis Limits on Dynamic Runtime Behavior** | **Medium** | Dynamic PHP/Python reflection, runtime event names (`<_eventPrefix>_save_after`), or DB-stored CMS/config overrides cannot be 100% resolved statically. | Tagged honestly as `INFERRED` / `AMBIGUOUS` (never `EXTRACTED`); verified against live CLI oracles (`bin/magento dev:di:info`, `n98-magerun2`) → promoted to `ORACLE_CONFIRMED`. |
| **6** | **Prompt Injection Hidden Inside Untrusted Repos / PDFs** | **High** (security) | Malicious comments inside a third-party repo README, vendor plugin, or fetched web page could try to hijack agent instructions. | **Read-only tool boundary** (agents cannot write/execute arbitrary commands) + explicit untrusted-data system rule + Phase 5 `<source_data>` XML sandboxing + allowlisted domains only during framework research. |
| **7** | **Reasoning Model Latency & Token Cost (Multi-Agent Team)** | **Medium** | Running `ParallelAgent` (3 specialists + synthesizer) on a heavy reasoning model (`nemotron-3.5-super-vl-120b-a12b`) costs ~3× tokens and 15–45s per turn. | **`--mode auto` intent router** sends simple questions to the fast single agent; **Phase 5F** adds `fast_model` for the query rewrite first (answer routing only after a shadow comparison) and an optional exact-match answer cache (gains not yet measured; see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md)); multi-agent team is judged strictly by `qa_kb.py eval --with-agent` so complexity is kept only where it beats single-agent recall. |
| **8** | **KB Drift Over Time (Missed Webhooks / Stale Glossary)** | **Low–Medium** | Force pushes, un-synced branches, or outdated business glossary entries cause stale answers. | **Agent 6 `sync-repo`** + **Trace Link `suspect` detection** + **Phase 5F `qa_kb.py reconcile`** (report-only, then capped repair) + **Golden Eval regression gate** (`qa_kb.py eval`, to be run in CI as a deterministic retrieval-only check, see [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md) section 7). |

### 6.1 Risk map: at which stage each risk bites

```mermaid
flowchart LR
    subgraph ING["Ingest"]
        I1["Parse and extract"]
        I2["Embed"]
    end
    subgraph STO["Store and keep fresh"]
        S1["Snapshots, wiki, graph"]
    end
    subgraph RET["Retrieve"]
        R1["Lexical, symbol, vector"]
        R2["Rerank"]
    end
    subgraph ANS["Answer"]
        A1["Generate with tools"]
        A2["Grounding gate"]
    end
    I1 --> I2 --> S1 --> R1 --> R2 --> A1 --> A2

    K5["Risk 5: dynamic code cannot be resolved statically"]:::risk -.-> I1
    K6["Risk 6: prompt injection in repos and PDFs"]:::risk -.-> I1
    K6 -.-> A1
    K2["Risk 2: NIM content-safety 422"]:::risk -.-> I2
    K2 -.-> R2
    K8["Risk 8: drift, missed webhooks, stale glossary"]:::risk -.-> S1
    K1["Risk 1: BM25 extension missing, weaker lexical scores"]:::risk -.-> R1
    K3["Risk 3: exact vector scan slows beyond 50k units"]:::risk -.-> R1
    K7["Risk 7: team mode latency and token cost"]:::risk -.-> A1
    K4["Risk 4: a real citation does not prove the claim"]:::risk -.-> A2
    classDef risk stroke:#c0392b,color:#c0392b
```

---

## 7. Putting It Together

### 7.1 The life of one question

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant AG as ADK agent
    participant TL as Read-only tools
    participant PG as PostgreSQL, active snapshot
    participant GIT as Raw git mirror
    participant GT as Grounding gate

    U->>AG: question in English or Hinglish
    Note over AG: --mode auto picks single, team or teach by deterministic rules
    AG->>TL: search(project, query, scope)
    TL->>PG: lexical, symbol and vector branches, fuse, rerank
    PG-->>TL: ranked spans
    TL-->>AG: spans with citation strings, each recorded in this turn's evidence ledger
    AG->>TL: read_source(path, lines) for exact proof
    TL->>GIT: git show commit:path
    GIT-->>TL: verbatim lines
    TL-->>AG: lines and citation
    AG->>GT: draft answer citing path:10-45 at commit
    GT->>GT: verify citations against the ledger, then support check
    alt every citation is valid
        GT-->>U: answer with citations, verdict grounded
    else first failure
        GT-->>AG: retry prompt
        AG->>GT: second draft
    else still invalid
        GT-->>U: No evidence found in the knowledge base, with what was searched
    end
```

### 7.2 Where the planned Phase 5F pieces would plug in (not built)

```mermaid
flowchart TD
    Q["Question"] --> AC{"Answer cache hit?<br/>exact key, planned, off by default"}:::planned
    AC -->|"hit"| RV["Re-verify cited spans against the commit"]:::planned
    RV -->|"all resolve"| OUT["Return cached answer, cache_hit = true"]:::planned
    RV -->|"any fails"| RW
    AC -->|"miss"| RW["Query rewrite<br/>fast_model first, planned"]:::planned
    RW --> GL["Glossary expansion<br/>human-approved entries, planned"]:::planned
    GL --> S["Hybrid search, section 4.1"]
    S --> G["Answer and grounding gate, section 5.1"]
    G -->|"verdict grounded"| ST["Store in cache"]:::planned
    G -->|"abstained or rejected"| NO["Never cached"]

    subgraph BG["Background, planned"]
        REC["reconcile: report-only drift check<br/>ancestor test, counts, INDEX.md"]:::planned
        CI["CI gate: tests plus deterministic retrieval eval<br/>against a committed baseline"]:::planned
    end
    REC -.-> S
    CI -.-> G
    classDef planned stroke-dasharray: 5 5,stroke:#888,color:#888
```

Each planned piece ships only after the golden gate shows no regression; evidence, keys, failure modes and acceptance tests are in [10](10_KNOWLEDGE_MANAGEMENT_IMPROVEMENTS.md).
