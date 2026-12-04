# Phase 5A hardening: settings, production profile, what is and is not verified

Status of each item, the settings that control it, and the numbers that can be measured offline. Nothing here is a measured quality
gain on a live model or a live project: the offline numbers test the controls (gate, verifier, fence), not model behaviour.

## Settings (all in `src/config.py`; defaults are the safe, previous behaviour)

| Setting (env) | Default | What it does |
|---|---|---|
| `ANSWER_PROFILE` | `default` | `production` switches on, together: strict support, the LLM judge for disputed pairs, the critic gate (scope `all`, fail-closed) and the abstention lock that `STRICT_GROUNDING=false` cannot undo. Explicit opt-in only; `APP_ENV=production` does **not** turn it on silently. |
| `STRICT_SUPPORT` | `false` | Unchanged. An answer whose claim is not supported by its cited span is retried once, then replaced by `No evidence found in the knowledge base.` |
| `CRITIC_GATE` / `CRITIC_SCOPE` / `CRITIC_FAIL_CLOSED` | `false` / `disputed` / `false` | Fresh-context critic. `disputed` = only the dispute band; `all` = every claim. Fail-closed = an unavailable critic makes the claim unsupported. |
| `CRITIC_PROVIDER` / `CRITIC_MODEL` | unset | Optional separate model for the critic (an independent call). |
| `ENABLE_CRAG` | `false` | CRAG loop (HyDE second pass, then abstain / clarify). Off until evaluated. |
| `CRAG_MIN_TOP3_SCORE` | `0.0` | Threshold on the mean of the top-3 cross-encoder scores. **Placeholder**: scores are model-specific logits; calibrate on the golden set. |
| `CRAG_ON_LOW` | `abstain` | `abstain` or `clarify` (the agent asks one question, `Clarification needed: ...`). |
| `ENABLE_CAG_TIER` / `CAG_TOKEN_THRESHOLD` | `false` / `100000` | Tiered CAG: one small source is preloaded as citable spans, anything else goes to hybrid search. Off until evaluated. |
| `SOURCE_DATA_SANDBOX` | `true` | Wrap retrieved text and MCP output in `<source_data>`. A security control: leave on. The switch exists for rollback only. |

Production profile in a `.env` file:

```
ANSWER_PROFILE=production
ENABLE_SUPPORT_CHECK=true
SUPPORT_USE_EMBEDDINGS=true
# optional: a different model for the critic
# CRITIC_PROVIDER=...
# CRITIC_MODEL=...
```

Cost of the profile: one extra LLM call per cited claim (critic, scope `all`) and a higher chance of an abstention when the critic is
unavailable. Neither has been measured here. The false-abstention rate under the profile must be checked with `qa_kb.py eval --with-agent`
before it is used on a live project.

## Item status

| # | Item | Built | Verified offline | Not verified |
|---|---|---|---|---|
| 1 | Locked `temperature=0.0`, abstention lock, 10 unanswerable questions | Yes: `src/providers/temperature.py`; every ADK agent has `generate_content_config` at 0.0; rewrite, HyDE, judge and critic use `factual_complete`; `grounding_locked`; production profile | Temperature is 0.0 on all agents; 12/12 unanswerable golden questions end as the abstention in the gate simulation | A live model at 0.0 on a live project (`eval --with-agent`); the provider honouring 0.0 |
| 2 | Fresh-context critic gate | Yes: `critic_judge`, `build_critic_prompt`, scope `disputed`/`all`, fail-closed, `run_support_check` | The critic prompt holds only (claim + fenced span); it can only downgrade; fail-closed behaviour | Critic quality on real claims; cost; agreement with the generator's model |
| 3 | CRAG loop + score logging + tiered CAG | Yes, behind `ENABLE_CRAG` / `ENABLE_CAG_TIER` (off) | The loop mechanism with scripted passes; spans of withheld results leave the ledger; scores are logged | **Any recall lift** on Hinglish or vague queries; the threshold value; CAG gain |
| 4 | Strict sub-agent context isolation | Yes: `qa_agent/team/ledger_handoff.py`; specialists end with an `after_agent_callback`; the synthesizer has `include_contents="none"` | The real ADK team pipeline with a scripted model: the synthesizer sees only the verified ledger JSON and the question | Behaviour with a live model; a specialist that ignores the JSON output contract falls back to its cited sentences only |
| 6 | `<source_data>` sandboxing and adversarial eval | Yes: `src/retrieval/sandbox.py` on `search`, `framework_search`, `read_source`, `graph`, `query_facts`; MCP tools wrapped at the toolset; the rule is in every agent prompt | A repository file with fake instructions is fenced; the planted closing tag is escaped; fabricated and broken citations are rejected; citation accuracy 11/11 and fabricated-citation pass rate 0/9 on the offline fixture | Whether a live model resists injected text: the fence lowers the risk, it does not remove it. 11 citations is a small sample: the 95% Wilson lower bound is 0.74, so the `>= 95%` target is **not** proven by this fixture |
| 5B-4 | Area resolution | Yes: composite index in the migrations; `graph(area=...)` | Ambiguity flag, qualifiers and the explicit-area filter on the Magento fixture | A real multi-area project at scale |
| 5F | Paired glossary comparison | Yes: `run_glossary_paired`, exact McNemar | McNemar reference values from doc 10; the machinery on a scripted fixture | Whether the glossary helps: needs a real project and 30+ business-term questions |

## Reproduce the offline numbers

```
.venv/Scripts/python.exe -m src.eval.harness
TEST_DB_MODE=shared .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/test_phase5a_*.py
```

Glossary comparison on a real project (needs real gold spans in the questions file):

```
.venv/Scripts/python.exe -c "from src.eval.harness import run_glossary_paired; import json; print(json.dumps(run_glossary_paired('<project>', 'docs/eval/golden_glossary_questions.example.jsonl'), indent=2))"
```

## Known limits

* The fence marks text as data; it does not remove instructions from it. The citation verifier is the independent second control.
* `graph(area=...)` pushes `e.scope = ANY([area, 'global'])` into SQL before the row limit so the composite index `idx_kg_edges_area_resolution` can be used directly; without an explicit `area`, ambiguity is computed on the rows returned (up to the 80-row limit).
* CRAG needs real cross-encoder scores. With no reranker or the RRF fallback it is skipped and the result says so.
* The teacher agent was given the locked temperature and `<source_data>` rule, but not the ledger hand-off (it has no parallel specialists).
