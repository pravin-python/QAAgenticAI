# QAAgenticAI — Phase 1.5 / 2 / 3 Additions: Book Mode, Webhooks, Support Check, Generated Tests, Review Bot, Trackers

Everything here is deterministic first; an LLM is optional and only where stated. Nothing leaves the machine unless a person turned it on (a secret in `.env`, an entry in a config file, or an explicit flag such as `--post` / `--apply`).

## 1. Per-claim support check & Fresh-Context Critic Gate ([support_check.py](../../../src/retrieval/support_check.py))

The evidence ledger proves a cited span was **retrieved**; it did not prove the span **supports** the sentence. After the grounding verdict, each (claim, cited span) pair is checked:

1. A deterministic checker scores the share of the claim's specific content (identifiers, numbers, rare words) found in the cited span.
2. Clearly above `SUPPORT_MIN_OVERLAP + SUPPORT_DISPUTE_BAND`: supported. Clearly below `SUPPORT_MIN_OVERLAP - SUPPORT_DISPUTE_BAND`: unsupported.
3. Inside the band only, embedding similarity runs first (`SUPPORT_USE_EMBEDDINGS`), then an LLM judge answers SUPPORTED / UNSUPPORTED at `temperature=0.0` (`USE_LLM_SUPPORT_JUDGE=true`). Without a judge the threshold decides.
4. A claim with several citations is supported when at least one span supports it.

The answer carries `support` (claims checked, unsupported claims with the missing terms, pairs the judge decided). Default today is **report only**. With `STRICT_SUPPORT=true` an answer with unsupported claims is retried once with the list of weak claims, then replaced by an abstention. Turn the whole check off with `ENABLE_SUPPORT_CHECK=false`. The threshold is a starting value; tune it on the golden file (`eval`), do not trust 0.5.

> **v3.0 Hardening Target (Fresh-Context Critic Gate & Abstention Lock):** In Phase 5 production mode, the LLM judge becomes a mandatory **Fresh-Context Critic Gate** (`temperature=0.0` enforced across factual Q&A, code analysis, and verification calls), strictly blind to the generator agent's reasoning trace (receiving only `(Claim + Exact Source Span)` wrapped in `<source_data>` delimiters). Failing core claims trigger a **Programmatic Abstention Lock** (`"No verified evidence found"` / `ABSTAIN_TEXT`) rather than an ungrounded rewrite.

> **v3.0 Hardening Target (Fresh-Context Critic Gate & Hard Abstention Lock):**
> - **Fresh-Context Critic Gate:** Hide the generator agent's reasoning trace completely and pass ONLY `(Claim + Exact Source Span)` to an independent verifier call at `temperature=0.0` (eliminating self-confirmation bias).
> - **Temperature `0.0` & Hard Abstention Lock:** Lock `temperature=0.0` for all factual Q&A, code analysis, and verification calls (`support_check.py`, `tools.py`, `providers/llm.py`) and enable `STRICT_SUPPORT=true` + `STRICT_GROUNDING=true` in production so threshold or core-span failures deterministically return `"No verified evidence found"`.

## 2. Operations hardening

| Item | Behaviour |
|---|---|
| `pg_textsearch` in production | `APP_ENV=production` (or `REQUIRE_PG_TEXTSEARCH=true`) makes `init-db` fail loudly when BM25 is missing. Development keeps the weaker built-in ranking and `search` reports `degraded`. |
| `PROJECT_OVERVIEW.md` from facts only | Names and versions pass through `safe_inline` (name-like characters, at most 4 words); npm scripts show script names, never the commands; README and package descriptions are never copied. The overview sits in the system prompt, so repository text must not reach it. |
| Fusion tuning (`tune-fusion`) | Searches once per answerable golden question (top 20), re-fuses the logged `branch_ranks` for a grid of symbol weights (0.6 to 2.0) and RRF k (20 to 100), and picks the best hit rate. `--apply` writes `<DATA_DIR>/fusion_weights.json`, read by `fusion_params`; delete the file to return to the defaults. Tuned on the fused order before reranking; keep a held-out set. |
| `push-wiki` | Pushes `knowledge/<project>` (its own git repo) to a separate team KB repository. Credentials in the URL are masked in output; `.candidates/` is kept out of the pushed repo. Runs only when called. |
| Carry-forward | Rows of untouched sources move into the new snapshot **inside the publish transaction**, so a running ingest never shrinks the active snapshot. `replaced_source_id` lets several sources of one type (books) live side by side. Older snapshots still keep no rows (no "as of" query). |

## 3. Reference book mode and the Teacher ([book_ingestor.py](../../../src/ingestion/book_ingestor.py), [teacher.py](../../../qa_agent/team/teacher.py))

`qa_kb.py ingest-book -p <slug> -f book.pdf --title "…"`:

1. Same page gates as a BRD (stored text compared with the PDF's text layer), raw copy in `raw/<project>/books/`, PageIndex outline in `outline/`. No requirements are extracted from a book.
2. `concepts/<book>/<chapter>.md`: definitions, theorems, lemmas, examples, exercises with their page range; a Solution or Proof right after an example/exercise/theorem is attached to it, so a worked solution is one entry with all its steps. Pages are signposts (non-citable); the exact text is read from the real page.
3. `search(scope="book")` returns only book pages; `scope="brd"` now excludes them.
4. `ask --mode teach` (also picked by `auto` for book questions) runs the Teacher: navigate the outline, read the exact pages, teach in numbered steps with `[doc:<source_id> p.X-Y]` on each step, end with a check question. If the book has no worked solution it says so and labels its own reasoning as uncited.

## 4. Webhook listener ([src/webhook/app.py](../../../src/webhook/app.py), [webhooks.yaml](../../../webhooks.yaml))

`qa_kb.py serve-webhook --port 8088` (refuses to start without `WEBHOOK_SECRET`).

| Endpoint | Does |
|---|---|
| `POST /webhook/github` | HMAC-SHA256 check (`X-Hub-Signature-256`, constant time). `push` to the tracked branch or a **merged** PR into it starts `sync-repo` (one sync per project at a time). An opened / updated PR starts the review bot when `review: true` and `GITHUB_TOKEN` is set. Repositories not in `webhooks.yaml` are ignored; each delivery id runs once. |
| `POST /webhook/jira?project=` | Header `X-Webhook-Token`. A status change is applied to the linked task. |
| `POST /webhook/linear?project=` | `Linear-Signature` HMAC. Same. |
| `GET /health` | Status and listed repositories. |

Work runs in the background so the sender gets `202` at once.

## 5. Phase 3

### 5.1 Generated tests ([test_generator.py](../../../src/qa_gen/test_generator.py))
`qa_kb.py generate-tests -p <slug> [--reqs REQ-1,REQ-2] [--kind pytest|playwright|both]` writes, per requirement, a test plan `testplans/TP-<REQ>.md` in the wiki and test files in `<DATA_DIR>/generated_tests/<project>/`. Clauses ("shall", "must", "within …") become test cases; numbers with units become boundary cases (the limit and one step beyond); endpoints whose path or handler shares words with the requirement get a smoke test. Every file carries the `REQ-*` id and the BRD page to cite. Anything the knowledge base cannot check becomes a **skipped / `fixme`** test that says what to verify by hand, and a skipped test never verifies anything. Files stay outside the application repository until a person reviews and copies them.

### 5.2 Test results back into the KB ([test_feedback.py](../../../src/qa_gen/test_feedback.py))
`qa_kb.py record-test-run -p <slug> --junit report.xml --label build-42`. JUnit is parsed without entity expansion or network access. Per requirement named by the run: any failure sets `failed` (linked tasks become `blocked`, a hidden candidate lesson is kept); only passes set `verified`, and only when an **active marker link** proves a committed test names the requirement. Tasks get the result text, and become `verified` when all their requirements are. Every step is an `events` row.

### 5.3 Pull request review bot ([pr_review.py](../../../src/integrations/pr_review.py), [github.py](../../../src/integrations/github.py))
`qa_kb.py review-pr -p <slug> --repo owner/name --pr 12 [--post]` (or `--files a.py,b.py`). No LLM. For the changed files it reports: callers outside the files (blast radius), linked requirements and already-suspect links, framework wiring declared in the files, conformance findings already recorded, and "code changed but no test did". Every line is cited to the snapshot commit. It informs a reviewer; it never approves or blocks, and posts only with `--post` (or `review: true` in the webhook config).

### 5.4 Jira and Linear ([trackers.py](../../../src/integrations/trackers.py))
Outbound: `qa_kb.py tracker-sync -p <slug> --task TASK-101 --tracker jira|linear [--apply]`; dry run unless `--apply`. The issue key is stored as a trace link `task -> tracker issue`, which makes the sync idempotent. Inbound (webhooks above): planned / in progress / blocked can be set from the tracker; **`verified` can never come from a tracker**, only from a test run.

## 6. Hardening pass: the "weak or unfinished" list, implemented

Each item below was listed as a known weakness; each now has code and tests (`tests/test_hardening.py`, `tests/test_framework_wiring.py`).

| Weakness | What was done | Where |
|---|---|---|
| Pack rules had no `check`, so the Conformance Runner listed them as manual | `validate_check` drops malformed or unsafe model-written checks (bad regex, nested quantifiers, unknown edge kind, linter outside the allowlist) to `manual` with a reason; `suggest_check` proposes a check when a rule's text clearly names a pattern (ObjectManager, around plugins, global observers, unescaped template output, `csrf_exempt`, `DEBUG = True`, raw SQL, `{!!`, `var_dump`); suggestions are marked `origin: suggested`; `framework-suggest-checks` applies them and an approved rule that changes must be approved again. `CHECK_GUIDE` is the text a synthesizer prompt can include. | `src/frameworks/checks.py`, `pack.verify_draft` |
| Wiring only for Magento 2 | Static extractors for **Django** (urls and `include()` chains to function and class-based views, models and ForeignKey / OneToOne / ManyToMany, `@receiver` signals, admin registration, INSTALLED_APPS, middleware, management commands), **Laravel** (verbs, `resource` / `apiResource`, prefix / controller / middleware groups, `Class@method`, service-provider bindings, `EventServiceProvider::$listen`, Eloquent relations), **Symfony** (`#[Route]` and `@Route`, `routes.yaml`, `services.yaml` arguments and aliases, event subscribers, `#[AsEventListener]`, Doctrine relations). Same edge vocabulary as Magento (`routes_to`, `observes`, `prefers`, `injects`, `relates_to`, `registered_in`), endpoint facts, findings for views that cannot be resolved. A failing extractor never stops the ingest. | `src/ingestion/framework_wiring.py` |
| No "as of" query or rollback | The snapshot about to be replaced is archived (`<DATA_DIR>/snapshots/<project>/<id>.jsonl.gz`, last 25 kept) **before the build touches any row** (a re-ingest rewrites rows in place). `query_facts(..., as_of_snapshot=N)` and `snapshot-show` answer summary, endpoints, tech_stack, frameworks, conformance, requirements, files and modules for that state; `snapshot-rollback` loads an archive into a new snapshot and publishes it (the replaced state is archived first, so a rollback can be undone; `--wiki` also resets the wiki files to the recorded commit). Embeddings are not archived: they stay in `unit_embeddings`. `snapshots` lists them. | `src/db/snapshot_archive.py` |
| Vector search was an exact scan | `create-ann-index --model <id>` builds a partial HNSW expression index `(embedding_halfvec::halfvec(N))` per model; search uses it (engine `pgvector_hnsw`: nearest 8x candidates from the index, then the snapshot / scope filter) and falls back to the exact scan on any problem. Refused on pgvector older than 0.8.4 unless `--force` (0.8.3 / 0.8.4 fixed HNSW corruption). `ann-status` shows version and per-model state. Not built on this machine's real data: it runs pgvector 0.8.2. | `src/db/ann.py`, `hybrid_search._vector_search` |
| Support checker was lexical | Inside the dispute band the checker now compares embeddings first (the claim against the best 60-word window of the span; `SUPPORT_SIM_HIGH` 0.75 / `SUPPORT_SIM_LOW` 0.35); only still-unclear pairs go to the LLM judge. Off with `SUPPORT_USE_EMBEDDINGS=false`. | `support_check.embedding_similarity` |
| A comment-only edit made a link suspect | File fingerprints hash the code **without comments and layout** (`n1:` prefix); `REQ-` markers and `testCaseId` found in comments are kept in the hash, so adding, removing or renaming a marker still counts. Links written with the old whole-text hash are upgraded silently when their file is unchanged. | `lifecycle.normalized_code` |
| Webhook delivery ids were lost on restart | Stored in `webhook_deliveries` (30 days); the in-memory list stays as a fallback when no database is reachable. | `src/webhook/app.py`, `schema.py` |
| Generated tests could not be run | `run-generated-tests --base-url ...` runs the generated pytest files (or Playwright when `npx` exists) and records the JUnit result; `promote-tests --to <repo folder>` copies them into the repository without overwriting. POST / PUT / PATCH smoke tests are generated only with `--allow-writes` (and carry a warning); DELETE is never generated. Generated tests live outside the repository, so a pass cannot make a requirement `verified` until they are promoted and the repository re-ingested; a failure still marks it `failed`. | `src/qa_gen/test_runner.py` |
| MFTF in `vendor` / `dev` was skipped | `vendor/<org>/<package>/Test/Mftf/**` (plus that package's `etc/module.xml`, so the test knows its module) and `dev/tests/acceptance/**/*.xml` are read selectively; nothing else under those folders is. | `wiring_common.scan_files`, `magento_mftf.py` |
| Deprecated ADK `ParallelAgent` / `SequentialAgent` | One composition layer (`src/adk_compat.py`). A root pipeline (the framework research agent) can run as an ADK `Workflow` with `ADK_USE_WORKFLOW=true` (tested both ways: same state, same authors). The team pipeline is a sub-agent of the coordinator, where ADK does not yet allow a Workflow, so it stays legacy with the known warning silenced. | `src/adk_compat.py` |
| No golden file, no smoke gate | `golden-draft` writes a draft golden file from the knowledge base's own facts (endpoint handlers, symbols, requirements, near-miss endpoints, absent technologies, a quarter unanswerable) flagged `"draft": true`; `smoke-test` runs the Phase 1 gate (providers, search hit rate, no degradation, a grounded answer, an abstention; `--no-llm` skips the model steps). | `src/eval/golden_draft.py`, `src/eval/smoke.py` |

**First local baseline (offline, not the real providers).** On a throwaway database with this repository as the repo and the architecture report as the BRD, offline hash embeddings, no reranker: 30 answerable draft questions, hit rate 26/30 (87%, 95% CI 70 to 95%). By category: symbols 25/26, requirement 1/1, endpoints 0/3 (the handlers are nested functions inside `create_app`, which the symbol units do not expose; `query_facts("endpoints")` answers those). Every run was `degraded` because `pg_textsearch` and a reranker were not in use. `tune-fusion` (dry run) preferred symbol weight 1.5 and k 20 (27/30), a one-question difference that is not significant, so nothing was applied. The golden file is self-generated; treat these numbers as a regression baseline, not as quality with real users or real providers.

## 7. Configuration summary (`.env`)

`APP_ENV`, `REQUIRE_PG_TEXTSEARCH`, `ENABLE_SUPPORT_CHECK`, `STRICT_SUPPORT`, `SUPPORT_MIN_OVERLAP`, `SUPPORT_DISPUTE_BAND`, `USE_LLM_SUPPORT_JUDGE`, `SUPPORT_USE_EMBEDDINGS`, `SUPPORT_SIM_HIGH`, `SUPPORT_SIM_LOW`, `ADK_USE_WORKFLOW`, `FUSION_SYMBOL_WEIGHT`, `FUSION_RRF_K`, `WEBHOOK_SECRET`, `WEBHOOK_CONFIG_PATH`, `GITHUB_TOKEN`, `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY`, `LINEAR_API_KEY`, `LINEAR_TEAM_ID`.

## 8. Known limits

- The support checker scores words, then embeddings, then (optionally) a judge; thresholds are untuned defaults. *(v3.0 Phase 5 enforces Fresh-Context Critic Gate at `temperature=0.0` + `STRICT_SUPPORT=true` abstention lock.)*
- Concept extraction is pattern-based (Definition / Theorem / Example …); books with other conventions need extra markers.
- Generated tests are scaffolds: smoke tests plus honest skips, not full behavioural suites. *(Phase 4C built the sandboxed [playwright_runner.py](../../../src/execution/playwright_runner.py), e-commerce QA [playbooks.py](../../../src/frameworks/playbooks.py) (`storefront_e2e`, `admin_api`), closed-loop failure [triage_loop.py](../../../src/execution/triage_loop.py), and CLI `qa_kb.py run-qa` / `link-repos`. Phase 5 adds multimodal Vision screenshot triage for UI-only defects, **2-Confirmation Lesson Promotion + Auto-Quarantine**, **CRAG low-confidence HyDE loop**, **`<source_data>` sandboxing**, **Strict Sub-Agent Context Isolation**, **Persistent PostgreSQL Checkpointing**, **Phase 5C Deep QA Repo Extraction**, and **Phase 5D Impact-Based Smart Checkout Testing & Stateful E-Commerce QA**; see [03_IMPLEMENTATION_ROADMAP.md](03_IMPLEMENTATION_ROADMAP.md).)*
- The review bot sees the snapshot as of the last ingest; files added after it are listed as unknown.
- Nothing here has been run against live GitHub, Jira or Linear servers: HTTP calls are tested with fakes.
