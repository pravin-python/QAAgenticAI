# QAAgenticAI — Phase 1.5 / 2 / 3 Additions: Book Mode, Webhooks, Support Check, Generated Tests, Review Bot, Trackers

Everything here is deterministic first; an LLM is optional and only where stated. Nothing leaves the machine unless a person turned it on (a secret in `.env`, an entry in a config file, or an explicit flag such as `--post` / `--apply`).

## 1. Per-claim support check ([support_check.py](../../src/retrieval/support_check.py))

The evidence ledger proves a cited span was **retrieved**; it did not prove the span **supports** the sentence. After the grounding verdict, each (claim, cited span) pair is checked:

1. A deterministic checker scores the share of the claim's specific content (identifiers, numbers, rare words) found in the cited span.
2. Clearly above `SUPPORT_MIN_OVERLAP + SUPPORT_DISPUTE_BAND`: supported. Clearly below `SUPPORT_MIN_OVERLAP - SUPPORT_DISPUTE_BAND`: unsupported.
3. Inside the band only, an LLM judge answers SUPPORTED / UNSUPPORTED (`USE_LLM_SUPPORT_JUDGE=true`). Without a judge the threshold decides.
4. A claim with several citations is supported when at least one span supports it.

The answer carries `support` (claims checked, unsupported claims with the missing terms, pairs the judge decided). Default is **report only**. With `STRICT_SUPPORT=true` an answer with unsupported claims is retried once with the list of weak claims, then replaced by an abstention. Turn the whole check off with `ENABLE_SUPPORT_CHECK=false`. The threshold is a starting value; tune it on the golden file (`eval`), do not trust 0.5.

## 2. Operations hardening

| Item | Behaviour |
|---|---|
| `pg_textsearch` in production | `APP_ENV=production` (or `REQUIRE_PG_TEXTSEARCH=true`) makes `init-db` fail loudly when BM25 is missing. Development keeps the weaker built-in ranking and `search` reports `degraded`. |
| `PROJECT_OVERVIEW.md` from facts only | Names and versions pass through `safe_inline` (name-like characters, at most 4 words); npm scripts show script names, never the commands; README and package descriptions are never copied. The overview sits in the system prompt, so repository text must not reach it. |
| Fusion tuning (`tune-fusion`) | Searches once per answerable golden question (top 20), re-fuses the logged `branch_ranks` for a grid of symbol weights (0.6 to 2.0) and RRF k (20 to 100), and picks the best hit rate. `--apply` writes `<DATA_DIR>/fusion_weights.json`, read by `fusion_params`; delete the file to return to the defaults. Tuned on the fused order before reranking; keep a held-out set. |
| `push-wiki` | Pushes `knowledge/<project>` (its own git repo) to a separate team KB repository. Credentials in the URL are masked in output; `.candidates/` is kept out of the pushed repo. Runs only when called. |
| Carry-forward | Rows of untouched sources move into the new snapshot **inside the publish transaction**, so a running ingest never shrinks the active snapshot. `replaced_source_id` lets several sources of one type (books) live side by side. Older snapshots still keep no rows (no "as of" query). |

## 3. Reference book mode and the Teacher ([book_ingestor.py](../../src/ingestion/book_ingestor.py), [teacher.py](../../qa_agent/team/teacher.py))

`qa_kb.py ingest-book -p <slug> -f book.pdf --title "…"`:

1. Same page gates as a BRD (stored text compared with the PDF's text layer), raw copy in `raw/<project>/books/`, PageIndex outline in `outline/`. No requirements are extracted from a book.
2. `concepts/<book>/<chapter>.md`: definitions, theorems, lemmas, examples, exercises with their page range; a Solution or Proof right after an example/exercise/theorem is attached to it, so a worked solution is one entry with all its steps. Pages are signposts (non-citable); the exact text is read from the real page.
3. `search(scope="book")` returns only book pages; `scope="brd"` now excludes them.
4. `ask --mode teach` (also picked by `auto` for book questions) runs the Teacher: navigate the outline, read the exact pages, teach in numbered steps with `[doc:<source_id> p.X-Y]` on each step, end with a check question. If the book has no worked solution it says so and labels its own reasoning as uncited.

## 4. Webhook listener ([src/webhook/app.py](../../src/webhook/app.py), [webhooks.yaml](../../webhooks.yaml))

`qa_kb.py serve-webhook --port 8088` (refuses to start without `WEBHOOK_SECRET`).

| Endpoint | Does |
|---|---|
| `POST /webhook/github` | HMAC-SHA256 check (`X-Hub-Signature-256`, constant time). `push` to the tracked branch or a **merged** PR into it starts `sync-repo` (one sync per project at a time). An opened / updated PR starts the review bot when `review: true` and `GITHUB_TOKEN` is set. Repositories not in `webhooks.yaml` are ignored; each delivery id runs once. |
| `POST /webhook/jira?project=` | Header `X-Webhook-Token`. A status change is applied to the linked task. |
| `POST /webhook/linear?project=` | `Linear-Signature` HMAC. Same. |
| `GET /health` | Status and listed repositories. |

Work runs in the background so the sender gets `202` at once.

## 5. Phase 3

### 5.1 Generated tests ([test_generator.py](../../src/qa_gen/test_generator.py))
`qa_kb.py generate-tests -p <slug> [--reqs REQ-1,REQ-2] [--kind pytest|playwright|both]` writes, per requirement, a test plan `testplans/TP-<REQ>.md` in the wiki and test files in `<DATA_DIR>/generated_tests/<project>/`. Clauses ("shall", "must", "within …") become test cases; numbers with units become boundary cases (the limit and one step beyond); endpoints whose path or handler shares words with the requirement get a smoke test. Every file carries the `REQ-*` id and the BRD page to cite. Anything the knowledge base cannot check becomes a **skipped / `fixme`** test that says what to verify by hand, and a skipped test never verifies anything. Files stay outside the application repository until a person reviews and copies them.

### 5.2 Test results back into the KB ([test_feedback.py](../../src/qa_gen/test_feedback.py))
`qa_kb.py record-test-run -p <slug> --junit report.xml --label build-42`. JUnit is parsed without entity expansion or network access. Per requirement named by the run: any failure sets `failed` (linked tasks become `blocked`, a hidden candidate lesson is kept); only passes set `verified`, and only when an **active marker link** proves a committed test names the requirement. Tasks get the result text, and become `verified` when all their requirements are. Every step is an `events` row.

### 5.3 Pull request review bot ([pr_review.py](../../src/integrations/pr_review.py), [github.py](../../src/integrations/github.py))
`qa_kb.py review-pr -p <slug> --repo owner/name --pr 12 [--post]` (or `--files a.py,b.py`). No LLM. For the changed files it reports: callers outside the files (blast radius), linked requirements and already-suspect links, framework wiring declared in the files, conformance findings already recorded, and "code changed but no test did". Every line is cited to the snapshot commit. It informs a reviewer; it never approves or blocks, and posts only with `--post` (or `review: true` in the webhook config).

### 5.4 Jira and Linear ([trackers.py](../../src/integrations/trackers.py))
Outbound: `qa_kb.py tracker-sync -p <slug> --task TASK-101 --tracker jira|linear [--apply]`; dry run unless `--apply`. The issue key is stored as a trace link `task -> tracker issue`, which makes the sync idempotent. Inbound (webhooks above): planned / in progress / blocked can be set from the tracker; **`verified` can never come from a tracker**, only from a test run.

## 6. Configuration summary (`.env`)

`APP_ENV`, `REQUIRE_PG_TEXTSEARCH`, `ENABLE_SUPPORT_CHECK`, `STRICT_SUPPORT`, `SUPPORT_MIN_OVERLAP`, `SUPPORT_DISPUTE_BAND`, `USE_LLM_SUPPORT_JUDGE`, `FUSION_SYMBOL_WEIGHT`, `FUSION_RRF_K`, `WEBHOOK_SECRET`, `WEBHOOK_CONFIG_PATH`, `GITHUB_TOKEN`, `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY`, `LINEAR_API_KEY`, `LINEAR_TEAM_ID`.

## 7. Known limits

- The support checker is lexical; a paraphrase with different vocabulary can be flagged (turn on the judge for the borderline band).
- Concept extraction is pattern-based (Definition / Theorem / Example …); books with other conventions need extra markers.
- Generated tests are scaffolds: smoke tests plus honest skips, not full behavioural suites. *(Phase 4C plans a sandboxed `src/execution/playwright_runner.py`, pre-built e-commerce QA `playbooks/`, and closed-loop failure artifact triage → `qa_troubleshooter` → `lesson_gate.py`; see [03_IMPLEMENTATION_ROADMAP.md](03_IMPLEMENTATION_ROADMAP.md).)*
- The review bot sees the snapshot as of the last ingest; files added after it are listed as unknown.
- The webhook listener keeps its idempotency list in memory; a restart forgets old delivery ids.
- Nothing here has been run against live GitHub, Jira or Linear servers: HTTP calls are tested with fakes.
