# QAAgenticAI — Knowledge Management Improvements: Evidence, Decisions and Flows (Phase 5F design)

> **Purpose.** Six knowledge-management changes were proposed for the Tri-Store (PostgreSQL + wiki + raw store): a business glossary, reconciliation / garbage collection, model routing, caching, multi-turn compaction with checkpointing, and an automated golden dataset with a regression gate in CI.
> This document records, for each one: **what research says, what we decided, how the flow works in this codebase, how it can fail, and how we will know it worked.**
> It is the design and evidence companion of **Phase 5F** in [03_IMPLEMENTATION_ROADMAP.md](03_IMPLEMENTATION_ROADMAP.md). Where earlier documents (00, 02, 03, 08, 09, README) state numbers or behaviours that this document corrects, the correction is listed in section 9.
>
> **Status (2026-12-04): Sections 2–6 are BUILT & TESTED** (`src/ingestion/glossary.py` with auto-propose on ingest, `src/ingestion/reconciler.py`, `src/retrieval/query_cache.py`, `providers.yaml` `fast_model`, `qa_agent/chat_session.py` tool-result clearing & `chat_turn_log`, verified by `tests/test_phase5f_kb_improvements.py`). **Section 7 (`.github/workflows/` CI gate) is kept for reference as Optional / Low Priority (solo-developer workflow runs `pytest` & `qa_kb.py eval` locally instead).**
>
> **Research notes (sources, with `official` / `paper` / `vendor-blog` / `community` tags and listed gaps):**
> [glossary](../../research_notes/KB%20management%20improvements/business_glossary_and_domain_vocabulary.md) ·
> [reconciliation](../../research_notes/KB%20management%20improvements/index_reconciliation_and_garbage_collection.md) ·
> [routing and caching](../../research_notes/KB%20management%20improvements/model_routing_and_caching.md) ·
> [compaction](../../research_notes/KB%20management%20improvements/session_compaction_and_checkpointing.md) ·
> [golden set and CI gate](../../research_notes/KB%20management%20improvements/golden_dataset_and_ci_gate.md)

---

## 1. Decisions at a glance

| # | Change | Decision | Why, in one line | Order |
|---|---|---|---|---|
| 6 | Golden dataset + `.github/workflows/` CI gate | **Optional / Low Priority (Solo-Dev)** | Kept as reference for future multi-developer PR workflows; solo developer runs `pytest`, `smoke-test`, and `eval` locally instead. | Optional (Later) |
| 1 | Business glossary | **Build, human-authored** | Real gains are reported for curated term lookup, but the headline F1 0.06 to 0.86 comes from a different task (traceability, section 2.1). Entries must be checked against the code. | 2 |
| 2 | Reconciliation / GC | **Build, report-only first** | Drift is real (missed webhooks, force-push), but the cleanup must never delete in the same run that detects. | 3 |
| 4a | Embedding cache | **Already built** (`get_cached_embeddings`) | Keyed by content hash; nothing to add. | — |
| 4b | Retrieval-result cache | **Build later, behind a flag, after measuring** | Pinned to snapshot ids, so it cannot go stale. Benefit depends on where latency really is (unmeasured here). | 4 |
| 4c | Answer cache (`query_cache`) | **Change the design** (exact match only, re-verify citations, off by default) | A cached answer skips the evidence ledger; a semantic cache is unsafe for citation-verified answers. | 5 |
| 3a | Fast model for query rewrite | **Build** (low risk, rewrite is not cited) | The Hinglish rewrite never reaches the user as evidence. | 4 |
| 3b | Model routing for answer generation | **Defer** until the golden baseline exists and a paired comparison shows no loss | Savings depend on the quality gap of the model pair; our router would be new and untested. | 6 |
| 5 | Session compaction | **Defer**; do tool-result clearing and durable sessions first | Sessions are in-memory and short; no measured degradation yet. | 7 |

> **Rule that governs all of them:** a change that touches what the agent may cite is merged only if the golden gate (section 7) shows no regression in hit rate, citation precision and abstention behaviour.

---

## 2. Business glossary

### 2.1 What the research says (and what it does not)

- **The claim "adding a glossary raised F1 from 0.06 to 0.86" exists, but it measures a different task, so it is not a prediction for us.** It traces to arXiv 2511.02434 (found in our own earlier research notes, `requirements_traceability_and_spec_workflows.md`; the web search for this document missed it). There, **0.06 is the weighted F1 of direct RAG (LiSSA)** and **0.86 is ExArch**, which uses **LLM-extracted component names** from the documentation (0.85 with GPT-4o mini). The task is **documentation-to-code traceability** (which code files implement a documented component), not question answering with citations. The same paper reports failure modes: components not named in the documentation are missed, and **naming divergence for one concept cut precision from 0.81 to 0.49 on one project**. The earlier research note also records that direct retrieval collapses on large projects (best recall at top-40 of 0.027 and 0.061) because one sentence can map to hundreds of files. **We therefore do not use 0.86 as a target or a promise.**
- Verified effects are smaller and mostly not on code:
  - curated synonym queries: 67% correct vs 11% for plain queries, **35 questions** (`paper`, shop-floor terminology);
  - jargon lookup before retrieval: about 35% better than plain RAG, **58 questions**, one grader (`paper`);
  - enterprise search jargon feature: **no effect** (nDCG@10 0.9646 → 0.9639, p > 0.05);
  - query expansion helps weak retrievers and hurts strong ones (`paper`, 11 methods, 24 retrievers).
- **No study measures a human-curated glossary that maps terms to code modules or database tables on code Q&A.** We will be the first measurement, so the glossary ships with its own evaluation.
- Where to put it: Elastic recommends search-time synonyms (no reindex on change). PostgreSQL's built-in thesaurus is applied at indexing, so a change needs a reindex. No source compares query expansion, a rerank feature and answer-time context head to head.

### 2.2 Decision

- Entries are **authored and approved by a person**. An LLM may *propose* entries (from BRD terms and code identifiers), never activate them. This is the same trust rule as framework rules.
- The glossary is **expansion, not evidence.** It adds search terms; it is never citable and never appears in a citation.
- A wrong entry is worse than no entry, so every entry is **validated against the active snapshot**: each mapped path, symbol or table must resolve to a real unit, or the entry is rejected.

### 2.3 Data model (proposed)

```
business_glossary
  project_id        text        -- per project; never shared across clients
  term              text        -- the client's word, normalised (lower, trimmed)
  aliases           text[]      -- spellings, Hinglish forms, abbreviations
  maps_to           jsonb       -- [{kind: symbol|path|table|req, value: "..."}]
  false_friends     text[]      -- code names that look related but are not
  note              text
  status            text        -- proposed | approved | rejected | broken
  approved_by       text        -- person, never an agent
  validated_snapshot_id bigint  -- snapshot against which maps_to last resolved
  created_at / updated_at
  PRIMARY KEY (project_id, term)
```

The wiki file `glossary.md` is **generated from the approved rows** (like other wiki pages). The table is the source; the file is a navigation aid (`citable: false`).

### 2.4 Flow

```mermaid
flowchart TD
    A[Question, English or Hinglish] --> B[Hinglish rewrite - keeps original and English query]
    B --> C{Glossary term or alias found in query? exact, normalised match}
    C -- no --> F[Hybrid search as today]
    C -- yes --> D[Add mapped identifiers to the lexical and symbol branches only]
    D --> E[Keep the original query for the vector branch]
    E --> F
    F --> G[RRF fusion, reranker, wiki cap]
    G --> H[Evidence ledger records only retrieved spans]
    H --> I[Answer with verified citations]
    D -. glossary entry shown as context, marked non-citable .-> I
```

Why this shape: the original query still runs on every branch, so a bad entry can only *add* noise to the lexical branch, never remove a good hit. Mapped identifiers are added to the lexical and symbol (`pg_trgm`) branches because those match exact names; the vector branch keeps the user's wording.

### 2.5 Lifecycle and commands (proposed)

| Command | What it does |
|---|---|
| `glossary-propose` | LLM or script proposes entries from BRD headings and code identifiers → status `proposed`. Never active. |
| `glossary-add --term ... --maps-to ...` | A person adds an entry; it is validated immediately. |
| `glossary-approve <term>` | A person approves. Agents cannot call this. |
| `glossary-check` | Re-resolves every `maps_to` against the active snapshot. An entry that no longer resolves becomes `broken` and is **not used** until fixed. Runs after every snapshot publish. |
| `glossary-sync` | Regenerates `glossary.md` from approved rows. |

### 2.6 Failure modes

| Failure | Control |
|---|---|
| Entry points to a renamed or deleted symbol | `glossary-check` after each publish; `broken` entries are skipped, and a warning appears in the search result's `degraded` list. |
| Over-expansion drowns the exact match | Expansion adds terms to lexical and symbol branches only, capped (proposed: at most 8 identifiers per query); the original query always runs. |
| A generic word ("order", "status") expands everything | Terms in a stop list need a `false_friends` or an explicit `scope` before approval. |
| LLM-proposed entries are hallucinated | Proposals are inactive until a person approves; the validator rejects unresolved targets. |
| Glossary edit changes answers silently | The glossary version (max `updated_at` of approved rows) is part of the cache key (section 4) and is recorded in the eval report. |

### 2.7 Acceptance

- On a golden set with **business-term questions** (section 7), top-3 hit rate with the glossary is **not lower** than without it, and the paired comparison (McNemar) is reported. Improvement is the goal; no improvement is a valid result and the feature stays off.
- An injected broken entry is detected by `glossary-check` and skipped at query time.

---

## 3. Reconciliation and garbage collection

### 3.1 What the research says

- **Force-push is the classic miss.** A code-search indexer that checked "does the commit exist" instead of "is it an ancestor" indexed incrementally from a rewritten history and left scrubbed content searchable (`issue`, GitLab). The fix is an **ancestor check** (`git merge-base --is-ancestor`: exit 0 yes, 1 no) with a full rebuild on failure.
- GitHub does not redeliver failed webhooks; a delivery fails after a 10-second timeout (`official`). **Missed events are the consumer's problem**, which is why a periodic check is needed.
- Safe publish is atomic: write elsewhere, verify, then swap (Elasticsearch alias swap, Zoekt temp-directory rename).
- Cleanup safety pattern: **dry-run report → soft expire → purge after a retention period** (Docker registry GC `--dry-run`; Git's 2-week prune grace; Atlassian's April 2022 incident of 883 sites deleted by a script given wrong IDs led to soft delete with retention).
- **pgvector facts (`official`, changelog):** 0.8.3 (2026-06-17) fixed possible HNSW index corruption during vacuuming; 0.8.4 (2026-06-30) fixed the `hnsw graph not repaired` error and an insert error during HNSW vacuuming. 0.8.2 fixed a parallel HNSW build overflow. The README recommends `REINDEX CONCURRENTLY` before `VACUUM` and monitoring recall against an exact scan. The latest verified release was 0.8.7 (2026-10-01).
- **Not found:** any published reconciler that covers vector, lexical, graph and wiki together; any authoritative retention length or deletion cap. Those numbers are ours to choose.

### 3.2 Decision

`reconcile` is **read-only by default**. It reports. Repair rebuilds *derived* things into a **new** snapshot. Deletion is a separate, later, capped step. Nothing is purged in the same run that first flagged it.

### 3.3 What we already have (do not rebuild)

- Atomic snapshots with `status` (`building / validating / published / rolled_back / failed`) and `projects.active_snapshot_id`; carry-forward inside the publish transaction.
- Snapshot archive (`<DATA_DIR>/snapshots/<project>/<id>.jsonl.gz`, keep 25), `snapshot-show`, `snapshot-rollback`.
- `sync-repo` hash-diff sync; webhook listener with `webhook_deliveries`.
- Content-hash embedding cache.

### 3.4 Flow: three passes

```mermaid
flowchart TD
    S[reconcile --project P] --> L[Take per-project advisory lock; skip any snapshot in building or validating]
    L --> A[Pass A: detect, read-only]
    A --> A1[Mirror tip per tracked ref vs sources.version_label of the active snapshot]
    A1 --> A2{git merge-base --is-ancestor indexed tip?}
    A2 -- yes, same --> OK[in-sync]
    A2 -- yes, ahead --> FF[fast-forward: incremental sync-repo]
    A2 -- no --> RW[rewrite: full rebuild needed]
    A2 -- error or commit missing --> RW
    A --> A3[Count units, embeddings, graph nodes, wiki files per partition vs the tree]
    A3 --> CR[Classify: in-sync, fast-forward, rewrite, missing-ref, orphan, corrupt]
    CR --> R[Write report file and an events row. Exit here unless --repair]
    R --> B[Pass B: repair, only with --repair]
    B --> B1[Fast-forward: sync-repo into a new snapshot]
    B --> B2[Rewrite, missing, corrupt: full build into a new snapshot]
    B1 --> V[Verify new snapshot: counts, citations of a sample resolve]
    B2 --> V
    V --> P[Atomic publish of the new snapshot. Old snapshot becomes archived, not deleted]
    P --> C[Pass C: GC, separate command, capped]
    C --> C1[expire candidates: set expired_at, purge_after]
    C1 --> C2[purge only after purge_after, only if unreferenced by any published or archived snapshot we keep]
```

### 3.5 Rules

1. **Detect never writes** except the report and an `events` row.
2. **Expire and purge are different runs.** Purge requires `purge_after` to have passed *and* a fresh re-check that nothing references the item.
3. **Cap:** refuse to expire if the candidates exceed a configured share of a project's units (default proposed: 20%). A large number means the detector is wrong, not that the data is.
4. **Never touch a snapshot that is `building` or `validating`** (a concurrent ingest would be damaged) and never the active one.
5. **Rewrite is normal.** "Indexed commit not found in the mirror" (Git prunes unreachable objects after about 2 weeks; bare repos have no reflog by default) means rebuild, not error.
6. **Derived files** (`INDEX.md`, `graph.html`, wiki pages) are regenerated, never edited in place. The wiki repo gets the same detector on its own history.
7. **HNSW only if enabled:** after removing many rows from a partition, `REINDEX CONCURRENTLY`, or drop a whole retired-snapshot partition; measure recall against an exact scan. Require pgvector ≥ 0.8.4 (already enforced for `create-ann-index`).
8. Retention length, cap and cadence are **project decisions** (no source gives a number); defaults above are placeholders.

### 3.6 Schema note

Row-level `valid_until` exists on the bi-temporal tables, but the schema for `unit_embeddings` should be checked before implementing row-level expiry. The safer first version works at **snapshot / source granularity** (`expired_at`, `purge_after` on the snapshot or source record) and avoids per-row flags on vector tables.

### 3.7 Acceptance

- A test that injects each drift type (stale mirror tip, rewritten history, deleted file, orphan embedding, missing wiki page) is detected and **classified correctly** in report mode.
- `--repair` on a rewrite produces a new published snapshot and leaves the old one restorable with `snapshot-rollback`.
- A run with a deliberately wrong detector input hits the cap and **deletes nothing**.
- A real `reconcile` on the current database reports "in sync" (it was verified manually on 2026-12-04: zero orphan embeddings, snapshot commit equals mirror HEAD for both repositories).

---

## 4. Caching

### 4.1 What the research says

- **Semantic caches are unreliable and attackable.** In one study correct and incorrect hits overlap in similarity (mean 0.84 vs 0.85); a fixed 0.97 threshold still gave 5.2% wrong answers at a 67% hit rate. Another found 84.2% of hits invalid at threshold 0.90 on a chat dataset. CacheAttack reached 81.1% injection success against GPTCache. LiteLLM's own documentation says its semantic cache is meant for single-shot prompts and replays stale answers on agentic traffic. **No false-positive measurement exists for grounded RAG**, so none of these numbers is a prediction for us.
- Safer layers, in the order we trust them (the ranking is our inference): embedding cache by content hash → provider prefix cache → snapshot-pinned retrieval-result cache → exact-match answer cache. A semantic answer cache is the dangerous one.
- Provider prompt caching exists (Anthropic, OpenAI, Gemini) with minimum token lengths and TTLs; any change to tools or prefix invalidates it. Whether LiteLLM passes cache breakpoints through unchanged, and whether NVIDIA NIM caches prefixes, **were not verified**.
- **Where the time goes is not documented for a stack like ours.** One large-corpus study puts retrieval near 35% of time to first token; a small local setup was generation-dominated (about 0.23 s retrieval + rerank vs about 0.76 s generation). So a retrieval cache may not pay off on a small corpus. **We must instrument our own spans before building it.**

### 4.2 Decision per layer

| Layer | Status | Key | Decision |
|---|---|---|---|
| Embedding cache | *Built* | `(project_id, model_id, content_sha256)` | Keep. |
| Provider prefix cache | Not used | provider-side | Try when the system prompt and tool list are stable; check that LiteLLM forwards it. Measure token cost before and after. |
| Retrieval-result cache | Proposed | see 4.3 | Build only after span timing shows retrieval + rerank is a large share. |
| Answer cache (`query_cache`) | Proposed in Phase 5F | see 4.3 | **Redesigned:** exact match, re-verify, off by default. |
| Semantic answer cache | **Rejected** | — | Not compatible with per-claim citation verification. |

### 4.3 The cache key (the part that makes it safe)

A cached entry is valid only if **everything that can change the answer** is in the key:

```
key = hash(
  project_id,
  active_snapshot_id,                  -- the project's data
  framework pack snapshot ids,         -- a pack is its own pseudo-project with its own snapshot; a pack update does NOT flip the project's snapshot
  glossary_version,                    -- an edit changes retrieval
  agent_mode, scope, top_k,
  provider, model_id, prompt_version,  -- a different model or prompt is a different answer
  retrieval settings hash,             -- fusion weights, reranker on/off, support-check strict on/off
  normalised_question                  -- exact text after trim/case/whitespace only
)
```

The earlier Phase 5F text keyed only on `(project_id, snapshot_id, agent_mode, query_hash)`. That **misses framework-pack updates, glossary edits, model and prompt changes** and could serve a stale or differently-produced answer.

### 4.4 Answer-cache flow

```mermaid
flowchart TD
    Q[Question] --> K[Build key from 4.3]
    K --> H{Exact key hit and verdict was grounded?}
    H -- no --> N[Normal path: search, answer, verify]
    N --> V{Verdict grounded?}
    V -- yes --> W[Store answer, citation list, key, created_at]
    V -- no, abstained or rejected --> X[Never store]
    H -- yes --> R[Re-verify every cited span against the commit and page range: cheap, no LLM]
    R --> RV{All citations still resolve?}
    RV -- yes --> OUT[Return cached answer, mark cache_hit=true, loaded into the ledger as cache_replay]
    RV -- no --> N
```

Rules: **only `grounded`** answers are stored; **abstentions are never stored**; **a hit is re-verified** (the citations must still resolve to the same bytes), because the cache must not become a path around the evidence ledger; every response says `cache_hit`; the feature is **off by default** and the answer text is stored with the keys so it can be purged by snapshot.

### 4.5 Measure before building

1. Log a hash of each question (not the text) with timing for: rewrite, search, rerank, generation, verification, total.
2. After a representative period, compute the **repeat rate** of identical normalised questions per snapshot, and the share of time in retrieval + rerank.
3. Decision rule (ours, to be revised with data): build the answer cache only if the exact-repeat rate is high enough to matter; build the retrieval cache only if retrieval + rerank is a large share of time.

The earlier targets "`<50 ms` hits" and "50–70% lower LLM cost" are **unmeasured projections** and are removed as acceptance criteria.

### 4.6 Acceptance

- A hit returns only after re-verification, and a deliberately altered snapshot, pack, glossary entry, model id or prompt version **misses**.
- Abstained and rejected answers never appear in the cache table.
- The golden eval gives the **same** verdicts with the cache on as off (cache must not change quality).

---

## 5. Model routing

### 5.1 What the research says

- **RouteLLM (read in full, `paper`):** on MT-Bench, 95% of GPT-4 quality retained at 3.66× lower cost; on MMLU 92% at 1.41×; on GSM8K 87% at 1.49×. Routers trained only on chat-preference data were near random on MMLU and GSM8K, so **a router does not transfer across tasks.**
- **Hybrid-LLM (read in full, `paper`):** the drop in quality when 40% of queries go to the small model was 0.0–0.2% for a small model gap, 2.9–3.5% for a medium gap and 10.3–13.8% for a large gap. **The saving depends on how far apart the two models are.**
- Adaptive-RAG's complexity classifier was only 54.5% accurate and about 31% of multi-step queries were labelled single-step.
- A small model as a relevance grader (CRAG-style): an independent reproduction found its evaluator labelled 88.3% of one benchmark "Ambiguous". LLM-judge agreement with humans is moderate (kappa roughly 0.2–0.45, from search summaries).
- **Not found:** any routing result on citation-verified RAG; any report of router drift in production.

### 5.2 What our current router is, and is not

`classify_query_complexity` (`qa_agent/team/orchestrator.py`) is a **deterministic regex router that picks the agent mode** (`teach`, `team`, `single`). It does **not** choose a model, and its quality has never been measured. It must not be described as a quality router.

### 5.3 Decision

| Step | Decision |
|---|---|
| **3a. `fast_model` for the Hinglish/English rewrite** | **Build.** The rewrite output is never cited; the original query still runs. Low risk, easy to compare on retrieval hit rate. |
| 3b. `fast_model` for answer generation on `single` mode | **Defer** until the golden baseline exists. Run it in **shadow mode** first: both models answer, only the default model's answer is returned, results are compared offline. |
| Small-model relevance grader before generation | **Not planned.** Weak evidence, and a wrong "irrelevant" label would suppress good evidence. The reranker and the grounding gate already do this job. |
| Learned router | **Not planned.** Needs preference data we do not have and showed poor transfer. |

### 5.4 Flow (shadow mode for 3b)

```mermaid
flowchart TD
    Q[Question] --> M[classify_query_complexity: mode only]
    M -->|single| D[default_model answers: returned to the user]
    M -->|single, sampled| F[fast_model answers in shadow: not returned]
    D --> G[Grounding gate and verifier]
    F --> G2[Same gate, offline]
    G --> OUT[Answer]
    G2 --> LOG[Log verdict, citation precision, abstention for both]
    LOG --> CMP[Paired comparison on the same questions]
```

### 5.5 Acceptance for turning 3b on

On the held-out golden set the paired comparison shows **no statistically meaningful loss** in hit rate, citation precision or abstention correctness, **and** a measured cost saving. With about 30–50 questions only large differences are detectable (section 7.2), so the shadow log must collect enough real questions first.

---

## 6. Session compaction and checkpointing

### 6.1 What the research says

- Long contexts degrade: NoLiMa (`paper`) found 11 of 13 models fall below 50% of their short-context baseline at 32K tokens; RULER found roughly half of tested models stay satisfactory at 32K; Chroma's context-rot report (`vendor-blog`, 18 models) shows the same pattern, and distractors make it worse. No 2026 re-measurement of current frontier models was found.
- **Clearing old tool results matched LLM summarisation on solve rate at about half the cost** in one coding-agent study (`paper`, SWE-agent only). Anthropic calls tool-result clearing the "safest lightest touch" and says summarisation is lossy.
- Summaries drift and can invent: fact drift and confabulation are documented, and one 2026 paper reports confabulation persisting even when the correct content is in context.
- **No published guidance exists on compacting while keeping verbatim citations.** The closest design (a preprint tested only on small models) keeps tool observations verbatim in an addressable store and leaves recall placeholders in the context.
- Checkpointing: LangGraph checkpoints each step and can resume. ADK `DatabaseSessionService` persists the event log and state; **nothing found says it resumes a half-finished invocation**; ADK's Python schema changed at v1.22.0 and needs a migration; a compaction-event deserialisation bug was reported for 1.18–1.21 (a fix in 1.22.1 was *not confirmed*).
- No source gives a turn-count or break-even threshold for building compaction.

### 6.2 What we have

`qa_agent/chat_session.py` (`KnowledgeChatSession`) is **multi-turn already**, on ADK `InMemorySessionService`. History is lost when the process exits. Each turn starts a fresh evidence ledger, so **citations are always checked against spans retrieved in that turn** — compaction can never invalidate a citation, as long as old evidence is not reused without re-retrieval.

### 6.3 Decision and order

1. **Measure first:** log tokens per turn and turns per session. Compaction is justified only if sessions actually grow long (trigger on tokens, not turn count; the only published default we found is 100K tokens, which is a vendor default, not a recommendation for us).
2. **Tool-result clearing before summarisation:** drop old `search` / `read_source` results from the prompt; keep the user questions and the final answers. If a later turn needs the evidence, it searches again.
3. **Never put evidence spans inside a summary.** A summary may say what was discussed; evidence is re-retrieved and re-cited each turn.
4. **If an LLM summary is ever used:** use a custom prompt that names what must survive (open questions, decisions, entity names), and run the citation-pass-rate eval on multi-turn conversations before and after.
5. **Durable sessions** (PostgreSQL-backed) only when users need to resume after a restart. Pin the ADK version, test the migration, and store **our own** minimal turn log (question, final answer, verdict, citations) so a resume does not depend on ADK internals.
6. The planned ingestion / triage **checkpoint-and-resume** (Phase 5) is a different thing from chat compaction and proceeds on its own track.

### 6.4 Flow

```mermaid
flowchart TD
    T[New user turn] --> C{Tokens of history above the trigger?}
    C -- no --> RUN[Run turn as today, fresh ledger]
    C -- yes --> S1[Step 1: clear old tool results from history, keep questions and answers]
    S1 --> C2{Still above the trigger?}
    C2 -- no --> RUN
    C2 -- yes --> S2[Step 2: optional LLM summary of older turns, evidence spans excluded]
    S2 --> RUN
    RUN --> L[Ledger, verifier, abstention gate per turn]
    L --> LOG[Append to own turn log: question, answer, verdict, citations]
```

### 6.5 Acceptance

- A multi-turn script of at least 10 turns shows the **citation pass rate and abstention behaviour of turn 10 are not worse** than the same question asked in a fresh session.
- Clearing tool results lowers prompt tokens per turn by a reported amount.

---

## 7. Golden dataset and regression gate in CI *(Optional / Low Priority — Solo-Dev Reference)*

> **Priority note:** Because this project is currently developed by a solo developer, GitHub Actions CI (`.github/workflows/`) is **optional and low priority** — not a blocker or prerequisite. Run `pytest`, `qa_kb.py smoke-test`, and `qa_kb.py eval` locally as needed, and revisit this section only when moving to a multi-developer PR workflow.

### 7.1 What exists

*Built:* `golden-draft` (drafts questions from the index), `eval` (retrieval hit rate with a **Wilson 95% interval**, and with `--with-agent` also citation correctness, abstention recall and false abstention), `smoke-test`, `tune-fusion`. The offline baseline is **26 of 30 (87%)**, Wilson 95% **[0.70, 0.95]**; endpoint questions were **0 of 3** (Wilson [0.00, 0.56]) because nested handlers are not symbol units. Offline deterministic embeddings exist for tests. **There is no CI** (`.github/` does not exist).

### 7.2 Statistics: what a small set can and cannot show

Wilson intervals (computed for this document, not taken from a source):

| Result | Wilson 95% |
|---|---|
| 26 / 30 | 0.70 – 0.95 |
| 45 / 50 | 0.79 – 0.96 |
| 90 / 100 | 0.83 – 0.95 |
| 30 / 30 (perfect) | lower bound 0.89 |
| 60 / 60 (perfect) | lower bound 0.94 |

Paired comparison of two runs on the same questions uses the **exact McNemar test** on the questions that flipped. From the research note's own calculation: 5 wins and 0 losses gives p = 0.0625 (not significant); 6–0 gives p = 0.031; 7–1 gives p = 0.070; 10–2 gives p = 0.039. So **about 6 or more questions must flip in one direction** before a change is distinguishable from noise.

Consequences:
- On 30 questions, **a 2–3 question swing is noise.** Do not accept or reject a change on it.
- A CI gate should **fail on a significant loss** (paired test) or on a drop below an absolute floor, not on any one-question difference.
- Sources recommend Wilson or Jeffreys intervals for small n and warn against normal-approximation intervals below a few hundred items (`paper`). **No source gives a minimum set size**; a figure of about 100 was seen only in a search summary of a page that returned HTTP 403, and is not used here.

### 7.3 Building the set without fooling ourselves

- **Circularity:** questions generated from our own index mirror what our extractor already sees. Research (`paper`) finds synthetic sets rank *retriever configurations* similarly to human sets, while *absolute* scores are biased upward. So: **use synthetic questions for relative comparisons only; never quote their absolute score as accuracy.**
- **Human review step:** every drafted question is read by a person before it enters the set (DeepEval's own docs tell users to inspect generated inputs). Questions get a `source` tag: `human`, `drafted-reviewed`, `trap`.
- **Include what the generator cannot see:** business-term (glossary) questions, Hinglish phrasing, multi-hop questions, **unanswerable traps** for abstention, and real questions from users as they appear.
- **Split:** a **tuning set** (used by `tune-fusion` and any threshold work) and a **held-out set** that nothing is ever tuned on. This is our inference; no source covers overfitting a tuned parameter to a golden set.

### 7.4 What gates a pull request, and what does not

| Check | Deterministic? | Gates PR? |
|---|---|---|
| `pytest` suite (186 tests; the PostgreSQL ones run against a throwaway or shared test database) | yes | **yes** |
| Retrieval-only eval on the Magento fixture with offline hash embeddings: hit rate and gold recall | yes | **yes**, against a committed baseline |
| Citation-verifier unit checks (fabricated citation must fail) | yes | **yes** |
| Agent eval (`--with-agent`: LLM answers, abstention, citation precision) | **no** (LLM judges and providers vary even at temperature 0) | **no**, runs nightly or on demand, trend only |
| Live provider smoke test | no | no |

### 7.5 The gate rule (proposed)

1. A **baseline file** (`eval/baseline.json`) is committed: per-question pass/fail on the held-out set, plus aggregate rate and Wilson interval, plus the settings hash.
2. The PR run produces the same file. The gate **fails** if the aggregate falls below an **absolute floor** *or* a paired exact McNemar test against the baseline is significant in the wrong direction.
3. Updating the baseline is a **separate, reviewed change** that states why (code changed the index, questions added). A baseline is never updated in the same commit as the code that lowered it.
4. Gated metrics: hit@k, gold recall, and **citation precision and abstention recall from deterministic checks only**. **No numeric thresholds have an authoritative source**; the floor starts at the current measured baseline minus a margin chosen after a few runs show the run-to-run variation (the retrieval-only run should have none).

### 7.6 CI workflow shape (not run yet; assembled from official pages)

- Image: `pgvector/pgvector`, tags that exist for PostgreSQL 17 include `pg17` and `0.8.7-pg17`. **Pin a specific tag** (and verify it again when building the workflow).
- The extension must be created in each database: `CREATE EXTENSION vector;`.
- Service container with `--health-cmd pg_isready` plus interval, timeout and retries, and a port mapping; `actions/setup-python` with `cache: pip`; install from `requirements.lock.txt`.
- Job order: install → `pytest` → build Magento fixture index with offline embeddings → `eval` → compare to baseline → upload the report as an artifact.
- **Not verified:** job duration, and that the pinned action versions work with Python 3.10 (check when writing it).
- **The extension `pg_textsearch` is not in this image**, so the lexical branch runs the built-in full-text fallback in CI. The baseline must be produced under the same fallback, or it will not compare. (Doc 09 risk 1 already notes the fallback scores lower than true BM25.)

### 7.7 Acceptance

- A deliberately broken retriever (for example fusion weight set to zero) **fails the gate** on a PR.
- Re-running the gate on an unchanged branch gives an identical report.
- A change that only adds questions does not fail the gate.

---

## 8. Rollout and measurement plan

```mermaid
flowchart LR
    A[1. Golden set + CI gate] --> B[2. Glossary + glossary eval]
    A --> C[3. reconcile report-only]
    A --> D[4. Span timing + fast_model for rewrite]
    D --> E[5. Retrieval cache or answer cache if the data says so]
    A --> F[6. Shadow mode for answer routing]
    F --> G[7. Compaction, if sessions are long]
    C --> H[reconcile --repair, then GC with retention]
```

| Change | What we measure | Done when |
|---|---|---|
| Golden set | Set size by tag, held-out split, run-to-run variation | CI fails on an injected regression; report is reproducible |
| Glossary | Top-3 hit on business-term questions, with vs without, paired test | Not worse; ideally significantly better; broken entry skipped |
| Reconcile | Detection per injected drift type; false positive rate on healthy projects | All classified; cap prevents mass expiry; healthy DB reports in-sync |
| Fast model (rewrite) | Hit rate with rewrite by fast vs default model | No loss on held-out; latency measured |
| Caches | Repeat rate, share of time in retrieval + rerank, miss on every key change | Only built if data justify; verdicts identical with cache on and off |
| Routing (answers) | Shadow comparison: hit, citation precision, abstention, cost | No meaningful loss, measured saving |
| Compaction | Tokens per turn, turns per session, turn-10 vs fresh citation pass rate | Only built if sessions are long; no quality loss |

---

## 9. Corrections to earlier documents (made with this document)

| Earlier statement (location) | Problem | Now |
|---|---|---|
| `query_cache` keyed by `(project_id, snapshot_id, agent_mode, query_hash)` (00, 02, 03, 08) | Misses framework-pack snapshot, glossary version, model, prompt, settings | Key in section 4.3; exact match; re-verify on hit; off by default |
| "`<50 ms`" and "50–70% lower LLM cost" for cached answers (03, 08) | Unmeasured projections | Removed as targets; measure first (4.5) |
| "~40–50% lower latency and token cost" for `fast_model` routing (08) | Unmeasured; research shows saving depends on the model-pair gap | Rewrite first; answer routing in shadow mode (section 5) |
| "Massive recall and precision lift" from the glossary (08) | No verified effect on code Q&A; the 0.06→0.86 figure is from a different task (documentation-to-code traceability, arXiv 2511.02434, LLM-extracted component names) | Hedged; measured on our own golden set (2.7) |
| `reconcile --fix` "expires orphan rows (`valid_until = NOW()`)" (02, 03, 09) | Detect and delete in one run; no cap; row-level on vector tables unverified | Report-only default, repair into a new snapshot, expire then purge later with a cap (section 3) |
| `ask_loop.py` multi-turn loop listed under "already built" (03) | True, but it runs on `InMemorySessionService`: no durable sessions, no compaction | Section 6.2 and 6.3 |
| Glossary populated by LLM (implied in 08) | A wrong entry hurts retrieval | Human approval; validation against the snapshot (2.2) |

---

## 10. What research could not settle (carried forward honestly)

- Whether the "F1 0.06 → 0.86" result (arXiv 2511.02434, traceability task) transfers to question answering over code. It was measured on a different task with LLM-extracted component names, not a human-approved glossary.
- Any measurement of a **human-curated glossary mapped to code** for code Q&A.
- False-positive rates of caches on **grounded** RAG; where time goes in a BM25 + pgvector + reranker + verifier stack.
- Routing results on **citation-verified** RAG; production router drift.
- Guidance for compacting while keeping verbatim citations; a break-even point for compaction.
- Authoritative thresholds for hit@k, recall@k, MRR, citation precision, abstention recall; the minimum golden-set size; baseline governance. The values in sections 7.2–7.5 are computed here or are our inference and are labelled as such.
- Retention length, caps and cadence for garbage collection.
- Whether ADK's durable session service resumes a half-finished invocation.

Several source pages were read through summarising fetch tools or only as search summaries; each research note marks which. Re-verify a figure at its source before quoting it outside this repository.
