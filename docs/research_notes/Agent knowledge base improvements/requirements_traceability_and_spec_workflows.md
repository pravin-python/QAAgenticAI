# Requirements-to-code-to-test traceability and spec/task-driven workflows for AI agents (state as of December 2026)

Reading conventions used in these notes:
- Evidence tags: [peer-reviewed], [preprint], [thesis], [vendor docs], [vendor claim], [independent write-up], [snippet-only] (seen only in a search snippet, full text not opened).
- "Older" marks material from before 2025.
- "Design" means our design: append-only events for tasks/commits/test runs; links stored as facts with evidence and validity dates; requirement status planned > implemented > tested only on evidence; low-confidence links go to human review.
- Per-item "how it plugs in / what it could break" notes are in each section's Inferences block, because they are my reasoning and not sourced facts.

## 1. Traceability link recovery with LLMs, embeddings or RAG (2023-2026): accuracy, pipeline shapes, remaining errors

### Takeaway
On the standard requirement-to-code benchmarks, the best honestly evaluated zero-training LLM pipelines still sit at roughly F1 0.3-0.6 (eTour ~0.5-0.6, iTrust ~0.3-0.4, SMOS ~0.4, Dronology ~0.3), and their own authors say this is not good enough for unattended use. What clearly works better is (a) changing the problem (issue-to-commit linking reaches P@1 0.82-0.95; documentation that names code elements reaches F1 ~0.8), (b) inserting an intermediate vocabulary/architecture artefact (doc-to-code F1 rises from <0.4 to ~0.86), and (c) reusing human-validated links as retrieval examples (98.9% validation accuracy in one industrial study).

### Cited Findings

**LiSSA (KIT, ICSE 2025) - embedding retrieval then LLM yes/no classification** [peer-reviewed]
- Pipeline: preprocess artefacts into elements, embed, retrieve top-k target elements per source element, prompt an LLM to classify each candidate pair (KISS prompt "P1" or chain-of-thought prompt "P2"), aggregate to artefact-level links. Evaluated with GPT-4o (gpt-4o-2024-05-13) and GPT-4o mini, top-20 retrieval - [LiSSA paper, KIT repository](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Requirement-to-code results, GPT-4o, no preprocessing, CoT prompt (precision / recall / F1 / F2): SMOS .590/.195/.294/.226; eTour .409/.734/.526/.633; iTrust .199/.451/.276/.360; Dronology-RE .226/.344/.273/.311; Dronology-DD .177/.380/.241/.309 - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Retrieval-only (no LLM) is the recall ceiling: eTour recall .815 at precision .216; iTrust recall .531 at precision .058; Dronology-RE recall .420. The LLM step mainly buys precision and loses some recall - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Average F1 over the five tasks: LiSSA GPT-4o CoT .322 (F2 .368), GPT-4o mini CoT .295; baselines VSM-opt .282, LSI-opt .285, FTLR .278, FTLR-opt .303. The win over per-project-optimised IR baselines is statistically significant on average but small in absolute terms; it is not significant on SMOS (the only Italian-language dataset) - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Chain-of-thought beat the simple classification prompt on F1; splitting code into chunks or methods was on average not beneficial - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Cost: about $850 for the GPT-4o requirement-to-code evaluation versus about $30 with GPT-4o mini "for worse, but comparable results" - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Scale failure: for documentation-to-code on the two largest projects, best retrieval-only recall at top-40 was 0.027 (JabRef) and 0.061 (TEAMMATES); weighted-average F1 including large projects was 0.081 (0.249 without them). One sentence can map to hundreds of code files, which breaks top-k retrieval - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Authors' own verdict: the performance "does not yet enable fully automated TLR in practical applications; even for semi-automated settings (F2-score), the performance remains insufficient for practice" - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)
- Stated challenges: terms like "related" or "traceability link" are too ambiguous for the LLM; retrieval caps recall; closed models mean training-data leakage cannot be ruled out - [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088)

**"Rethinking Requirement-to-Code Traceability Through Single-Agent and Multi-Agent Approaches" (Banerjee, Abualhaija, Bianculli, Briand; arXiv, 6 Nov 2026) - whole-repository context instead of retrieval** [preprint; most recent comparable result found]
- Setup: GPT-5 (GPT-5-2025-08-07), temperature 0, text-embedding-3-large, K=20 for the retrieval baseline. Datasets: eTour (58 use cases, 116 code files, 308 true links), iTrust (131, 226, 286), Dronology (57 requirements, 184 files, 393 links) - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- Results as precision / recall / F2 (%), macro average over the three datasets: LiSSA original GPT-4o 27.8/51.0/43.5; LiSSA with GPT-5 43.6/42.3/41.5; single-agent "Tracer" (whole repository in context) with conservative prompt 43.5/50.4/46.8 and recall-oriented prompt 17.8/80.9/46.3; "Corrector" (self-verification) 26.9/66.5/49.4; multi-agent "Debater" 35.8/60.2/50.8 (prompt P1) and 24.5/71.0/49.5 (P2) - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- Per dataset (P/R/F2 %): Tracer P1 eTour 56.0/61.0/59.9, iTrust 30.2/64.3/52.5, Dronology 44.5/25.7/28.1; Debater P1 eTour 47.5/70.5/64.2, iTrust 23.8/74.4/52.3, Dronology 36.1/35.9/35.9 - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- Swapping GPT-4o for GPT-5 inside the same retrieve-then-classify pipeline raised precision but lowered recall and did not improve macro F2 (43.5 to 41.5): a stronger model alone does not fix the pipeline - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- Retrieval bottleneck quantified: the IR-only stage misses 60 eTour links, 134 iTrust links and 217 Dronology links before any LLM judgement happens - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- Human review load (share of all candidate pairs the approach returns for validation): LiSSA-GPT-5 4.67% on eTour for 54.9% recall; Tracer P2 16.96% for 87.3% recall; Debater P2 11.85% for 83.4% recall; on iTrust Tracer P2 needs 7.16% for 85.7% recall - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- When each shape works: retrieval suits requirements that echo the code's vocabulary; whole-repository single-agent suits well-documented, consistently named code and is misled by wrong comments/names (eTour's translated identifiers); debate helps with indirect, conflicting or distributed evidence. In iTrust 92% of inspected use cases (97 of 105) were "scattered" across files; in eTour 65% shared vocabulary with their linked files. Authors warn aggregate metrics hide large variability - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- No token, dollar or runtime cost reported in the portion read - [arXiv 2611.09162](https://arxiv.org/html/2611.09162)

**Adding code context and agentic recovery (Klemens, KIT master's thesis, Nov 2025)** [thesis]
- Built on LiSSA; tested LLM class summaries, Javadoc enhancement, class skeletons and call/dependency context. Finding: context "can be beneficial and improve both the precision and recall of LiSSA's retrieval when applied appropriately", but "these improvements are modest and depend on the careful selection of strategies and preprocessing techniques" - [KIT thesis](https://publikationen.bibliothek.kit.edu/1000190417/174831090)
- Its tool-using agent variant: "both the precision and recall of our agentic approach currently fall short of traditional Information Retrieval (IR)-based techniques", with results strongly dependent on the initial prompt and tools given - [KIT thesis](https://publikationen.bibliothek.kit.edu/1000190417/174831090)
- An earlier KIT thesis using retrieval plus LLM reported F1 0.388 (SMOS), 0.478 (eTour), 0.313 (iTrust) [snippet-only] - [Ewald thesis](https://mcse.kastel.kit.edu/downloads/theses/ma-ewald.pdf)

**Intermediate artefacts: architecture/component names between documentation and code (KIT; ICSA 2025 extended, arXiv rev. Mar 2026)** [preprint extending peer-reviewed work]
- Documentation-to-code, weighted-average F1 on the original benchmark: TAROT .29, FTLR .28, CodeBERT .36, ArDoCode .62, LiSSA (direct RAG) .06, TransArC .87 (TransArC needs a manually written architecture model as the intermediate) - [arXiv 2511.02434](https://arxiv.org/html/2511.02434)
- ExArch replaces the manual model with LLM-extracted component names from the documentation and reaches weighted F1 .86 (GPT-4o), .85 (GPT-4o mini); on the revised benchmark GPT-4o .87, GPT-5 .86 - [arXiv 2511.02434](https://arxiv.org/html/2511.02434)
- Documented failure modes: components not mentioned in the docs are omitted; naming divergence for the same concept (PersistenceTier vs DataStorage) cut precision from 0.81 to 0.49 on one project; code-derived names pull in test and utility packages; overly general names cause false positives when all packages share a prefix; LLMs could not return reliable line numbers; run-to-run variance (e.g. precision +/- .10) - [arXiv 2511.02434](https://arxiv.org/html/2511.02434)

**Direct LLM tracing when documentation names code elements (Alor, Khatoonabadi, Shihab; arXiv Jun 2025)** [preprint]
- Documentation-to-code on two modern open-source projects (precision/recall/F1 %): Claude 3.5 Sonnet 95.3/68.0/79.4 (Crawl4AI) and 87.0/74.8/80.4 (Unity Catalog); GPT-4o 96.8/53.0/68.5 and 99.7/53.2/69.3; TF-IDF 50.3/58.7/54.2 and 77.6/62.6/69.3; CodeBERT 22.8/87.7/36.2 and 6.4/100/12.0 - [arXiv 2506.16440](https://arxiv.org/html/2506.16440v1)
- False-positive taxonomy for Claude: on Crawl4AI 61.3% "implicit assumption" and 30.7% "phantom link" (link to something that does not exist); on Unity Catalog 32.6% "architecture pattern bias" - [arXiv 2506.16440](https://arxiv.org/html/2506.16440v1)
- Explanations of why a link exists were fully correct only 42.9-71.1% of the time (strict) though 97.8-99.8% (relaxed); complete multi-step trace chains matched fully in 12.8-80.2% of cases - [arXiv 2506.16440](https://arxiv.org/html/2506.16440v1)
- Baseline thresholds were tuned on the evaluation data, so baselines are optimistic; only two projects - [arXiv 2506.16440](https://arxiv.org/html/2506.16440v1)

**Reusing validated links as retrieval examples (TVR, automotive, arXiv 2025, v4 Jan 2026)** [preprint; proprietary data]
- Retrieves previously labelled requirement pairs as few-shot reasoning examples (not domain documents). Reports 98.87% accuracy for validating existing requirement-to-requirement links, 85.50% correctness for recovering 502 missing links, and 97.13% on unseen phrasings. Data is proprietary; pair count differs between paper versions (2,312 vs 2,132) - [arXiv 2504.15427](https://arxiv.org/abs/2504.15427)

**Industrial requirement-to-test links (APSEC 2026)** [peer-reviewed, industrial]
- Extending the RAG approach to requirements containing images: F1 0.310 on three industrial sets versus 0.114 for the replicated text-only baseline; 49 of 171 industrial test links recovered (precision .338, recall .287). Main bottleneck was failing to retrieve related text for image queries; confidence filtering removed true links along with false ones; authors say recovered links must be reviewed by practitioners - [arXiv 2610.34503](https://arxiv.org/abs/2610.34503)

**Prompt-engineering studies on older requirement-to-design/test sets** [preprint]
- TraceLLM (Feb 2026): on CM1 test split with GPT-4o-mini, zero-shot precision 0.52, recall 0.59, F2 0.57; few-shot results vary strongly with which examples are chosen (std 0.04-0.08). Observed errors: over-linking (any relationship read as a trace), indirect-relation false positives (two artefacts sharing a mechanism), confusion between fulfil / depend / test relations - [arXiv 2602.01253](https://arxiv.org/html/2602.01253)
- A 2025 study on LLM data augmentation for requirement-to-code reports that prompt strategy mattered more than the choice of LLM [snippet-only] - [arXiv 2509.20149](https://arxiv.org/abs/2509.20149v1)

**Claims to treat with caution**
- R2Code (arXiv Apr 2026) reports F1 0.73 average over iTrust/eTour/SMOS/eANCI/RETRO with hierarchical decomposition, bidirectional alignment, self-reflection and cached code summaries, and a 41.7% token reduction ($463 to $286 on iTrust). But its dataset sizes do not match the standard ones (it lists eTour with 316 requirements and 1,162 links; the standard set has 58 and 308), its BM25 baseline (F1 0.62 on iTrust) is far above IR baselines elsewhere (VSM-opt F1 0.217 in LiSSA), and the paper contradicts itself (conclusion claims gains "up to 14.1%" while its table maximum is 8.4%). Not comparable to the results above - [arXiv 2604.22432](https://arxiv.org/html/2604.22432); [LiSSA paper](https://publikationen.bibliothek.kit.edu/1000179816/164563088); [arXiv 2611.09162](https://arxiv.org/html/2611.09162)
- MPLinker reports average F1 around 0.95 across projects using an LLM plus a graph neural network; this is a trained model on a different task setting and not comparable to zero-training requirement-to-code [snippet-only] - [arXiv 2509.05585](https://arxiv.org/html/2509.05585v1)
- SpecMap (Jan 2026, datasheet-to-code for embedded C/C++): hierarchical narrowing repository > file > symbol, up to 73.3% file-mapping accuracy, 84% fewer tokens and ~80% less runtime than a flat approach; no precision/recall in abstract, no venue - [arXiv 2601.11688](https://arxiv.org/abs/2601.11688)

**Cost data points**
- GPT-5.1 as a reranker for issue-commit linking: $128.10 for 41,203 issues (about $0.004 per issue, batch API) - [arXiv 2605.00447](https://arxiv.org/html/2605.00447)
- R2Code's self-reported per-true-link cost: $0.40 (plain RAG+LLM) vs $0.25 - [arXiv 2604.22432](https://arxiv.org/html/2604.22432)

### Inferences
- Approximate F1 computed by me from the published precision/recall in arXiv 2611.09162: Tracer P1 eTour ~0.58, iTrust ~0.41, Dronology ~0.33; Debater P1 eTour ~0.57, iTrust ~0.36, Dronology ~0.36. So between early 2025 (GPT-4o) and late 2026 (GPT-5, agents) the best eTour F1 moved from ~0.53 to ~0.58 and iTrust from ~0.28 to ~0.41. Progress is real but slow; nothing published approaches the >0.9 needed to set a status automatically.
- The benchmark link structure matters for us: these datasets are many-to-many (iTrust has ~2.2 files per use case and 92% of use cases are scattered). A BRD requirement like "checkout" will also map to many files. Recall, not precision, is the binding constraint, and the retrieval stage is where links are lost.
- Pipeline ranking supported by the evidence: (1) a curated intermediate vocabulary/component model (ExArch/TransArC) gives by far the largest lift; (2) whole-repository or agentic reading helps recall on well-named code but floods reviewers with false positives; (3) CoT helps a little; (4) code chunking and LLM code summaries give modest, inconsistent gains; (5) a stronger LLM in the same pipeline gives little.
- Design fit and risk:
  - Retrieve-then-judge (LiSSA shape): plugs in as a candidate-link generator that writes link facts with the retrieved evidence and a confidence, all routed to review. Risk: it silently never proposes links the retriever missed, so "no link found" must not be read as "not implemented".
  - Whole-repo single agent / debate: use as a second, recall-oriented pass for requirements that still have no accepted link. Risk: review queue grows 3-4x (5% to 12-17% of all pairs) and precision of 18-36% will erode reviewer trust.
  - Intermediate glossary/component model (business term > component/module > files): plugs in as its own fact type ("checkout" is-realised-by OrderService) reviewed once by a human and then reused for every requirement. Risk: components not named in any document are invisible, and one wrong glossary fact propagates to many links, so glossary facts need validity dates and re-review when code is renamed.
  - Validated links as few-shot examples (TVR shape): our reviewed link facts become the retrieval corpus for judging new candidates. Risk: early reviewer mistakes get amplified, and the 98.9% figure is for validating existing links in one proprietary dataset, not for discovering new ones.
  - LLM-written rationale stored as "evidence": only 43-71% of explanations were strictly correct in one study, so evidence should be pointers (file, symbol, commit, test id) that a human or script can check, not free-text justification.

### Gaps
- No LLM-era results found for LibEST or for the broader CoEST set (Albergate, eAnci beyond the R2Code claim); recent papers concentrate on eTour, iTrust, SMOS, Dronology.
- No study found that evaluates link recovery from a large business requirements document (hundreds of pages, non-technical wording) to a modern multi-service codebase; all benchmarks are small Java systems with 58-131 requirements.
- No published evaluation found of Python/Django or polyglot repositories for requirement-to-code recovery.
- Token/dollar costs of the 2026 whole-repository and debate approaches were not in the text I could read.
- I did not verify venue acceptance for arXiv 2611.09162, 2604.22432, 2601.11688 or 2602.01253.
- Peer-reviewed ICSE/FSE 2026 results beyond those listed were not located in this session.

## 2. Practical link sources that need no inference: IDs in commits/branches/PRs, test markers, code annotations, coverage

### Takeaway
Explicit references are precise when present but incomplete by default: in open-source projects roughly 40-48% of commits carry no issue reference, with project-level variation from 15% to 76%, so completeness comes only from enforcement (hooks, CI gates, compiler). Machine-checkable markers in code and tests plus per-test coverage contexts give exact, cheap links for the code-to-test half; nothing found measures how reliable requirement markers in tests are in practice.

### Cited Findings

**Issue/requirement IDs in commit messages**
- Six large Apache-style projects (older, ICSE 2018): on average only about 60% of commits were linked to an issue via an ID in the message; pooled, ~48% of commits had no link; project variation ranged from 15% unlinked (Derby) to ~76% unlinked (Maven). About 43.3% of improvements and 42.4% of bugs had no commit associated [peer-reviewed, older] - [Rath et al., Traceability in the Wild](https://arxiv.org/pdf/1804.02433)
- Same study, recovering missing links with a classifier over process, stakeholder and text features: 96% recall at 33% precision when recommending three candidate issues at commit time; over 89% precision at 50% recall for back-filling; when manually checked on genuinely unlinked commits precision fell to 0.30-0.32 (Derby) and 0.04-0.11 (Maven) [older] - [Rath et al.](https://arxiv.org/pdf/1804.02433)
- Links built from commit logs are a biased sample of all fixes, which can distort conclusions drawn from them [older, FSE 2010] - [Bachmann et al., The Missing Links](https://www.microsoft.com/en-us/research/publication/the-missing-links-bugs-and-bug-fix-commits/)
- Pattern-matching pitfalls: version numbers in commit messages caused false ID matches, and a heuristic linker added up to 59.4% more links in the worst project [snippet-only, older] - [Herbold et al.](https://arxiv.org/pdf/1911.08938)
- Recovering the missing issue-commit links is far easier than requirement-to-code (2026, three datasets, up to 208,858 true links): dense retrieval recall@10 82.4-88.3%; reranking P@1 0.842-0.949 (trained RCLinker) and 0.822-0.953 (GPT-5.1 zero-shot). A time window of one year after issue creation plus 30 days around closure contains 97% of true links; 12-14% of true links are committed after the issue is closed [preprint] - [Morgan et al., arXiv 2605.00447](https://arxiv.org/html/2605.00447)
- Its failure modes: commits that reference similar issues, merged branches bundling several fixes, vocabulary mismatch. Ground truth itself comes from issue keys in commit messages, which the authors acknowledge is imperfect (13 of 400 sampled links were wrong) - [arXiv 2605.00447](https://arxiv.org/html/2605.00447)

**Conventions enforced by platforms**
- GitHub: closing keywords (close/closes/closed, fix/fixes/fixed, resolve/resolves/resolved) followed by `#123` or `owner/repo#123` in a PR description; they work only when the PR targets the default branch; a keyword in a commit message closes the issue on merge but the PR is not listed as linked; at most 10 issues per PR and 10 PRs per issue [vendor docs] - [GitHub Docs](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue)
- Jira: links are created by finding the issue key in the branch name (`git checkout -b JRA-123-<name>`), commit message (`git commit -m "JRA-123 ..."`), or PR title/source branch; keys are case-sensitive ("JRA-123" works, "jra-123" does not); sync can take minutes [vendor docs] - [Atlassian Support](https://support.atlassian.com/jira-software-cloud/docs/reference-issues-in-your-development-work/)

**Markers in code that a tool or compiler checks**
- StrictDoc: `@relation(REQ-ID, scope=function)` markers in a docstring or comment above a function (Python and C; `scope=class` Python only), or forward links from the requirement via `RELATIONS:` / `TYPE: File` with a path and `FUNCTION`; must be enabled with the `REQUIREMENT_TO_SOURCE_TRACEABILITY` feature; generated pages show "functions covered by requirements" [vendor docs] - [StrictDoc docs](https://strictdoc.readthedocs.io/en/stable/_source_files/tests/integration/features/source_code_traceability/_RELATION_FIELD/test.itest.html); [StrictDoc PR 1972](https://github.com/strictdoc-project/strictdoc/pull/1972/files)
- Sphinx-Needs ecosystem: sphinx-codelinks scans source comments for need-ID references and one-line need definitions (example marker `@need:`); the Eclipse S-CORE project uses comment prefixes such as `req-Id:`; a reference to a non-existent need ID raises a build warning [vendor docs / project docs] - [sphinx-codelinks on PyPI](https://pypi.org/project/sphinx-codelinks/); [useblocks guide](https://x-as-code.useblocks.com/how-to-guides/trace-code/index.html); [Eclipse S-CORE docs](https://eclipse-score.github.io/docs-as-code/main/how-to/source_to_doc_links.html)
- Doorstop: an item can list `references` to files with an optional `keyword` to find in the file and, with `item_sha_required: true`, a stored sha256 of the referenced file [vendor docs] - [Doorstop item reference](https://doorstop.readthedocs.io/en/latest/reference/item.html)
- OpenFastTrace: workflow is to write specification items in Markdown, add coverage tags in source code, and run the tracer, which also "helps you find outdated code passages" [vendor docs] - [OFT user guide index](https://raw.githubusercontent.com/itsallcode/openfasttrace/main/doc/user_guide/user_guide.md)
- ReqToCode (Mar 2026, single-author preprint, no evaluation): generate one language-native constant per requirement (e.g. a Java enum) and reference it with annotations such as `@TracesSWR` / `@VerifiesSWR`; removing a requirement breaks the build, deprecating it produces warnings. Stated limits: the compiler cannot detect a missing reference and cannot check that the annotated code really implements the requirement. It cites a survey of 55 practitioners in which 80% named cost as the main barrier to traceability [preprint] - [arXiv 2603.13999](https://arxiv.org/html/2603.13999v1)

**Test-to-requirement markers**
- Tessl spec format: a `[@test] ../tests/...py` link is written next to the requirement it verifies, and each spec declares `targets:` globs for the code files it describes [vendor docs] - [Tessl spec-format](https://tessl.io/registry/tessl-labs/spec-driven-development/1.0.4/files/spec-format.md)
- Kiro: property-based tests are derived from EARS requirements; hovering a property shows its originating requirement and linked task; property tests are optional by default [vendor docs] - [Kiro correctness docs](https://kiro.dev/docs/specs/correctness/)
- Spec Kit task lines carry a user-story tag (`- [ ] T010 [P] [US1] Contract test for ... in tests/contract/test_[name].py`), not a functional-requirement ID, and tests are optional unless requested [vendor docs] - [spec-kit tasks template](https://raw.githubusercontent.com/github/spec-kit/main/templates/tasks-template.md)
- sphinx-test-reports imports JUnit-style XML test results as need objects that can be linked to specification needs [vendor docs] - [Sphinx-Needs docs](https://sphinx-needs.readthedocs.io/en/latest/)
- BMAD's Test Architect "trace" workflow builds a requirements-to-tests matrix with FULL / PARTIAL / NONE coverage and then a gate decision PASS / CONCERNS / FAIL / WAIVED; reference thresholds 100% for P0, >=90% for P1, >=80% overall; the gate phase is skipped if no real test execution results are supplied [vendor docs, snippet-level] - [TEA run-trace how-to](https://bmad-code-org.github.io/bmad-method-test-architecture-enterprise/how-to/workflows/run-trace); [TEA command reference](https://bmad-code-org.github.io/bmad-method-test-architecture-enterprise/reference/commands/)

**Test-to-code links from coverage and naming**
- coverage.py dynamic contexts: `dynamic_context = "test_function"` records, per executed line, which test function ran it; data lives in the SQLite `.coverage` file; `coverage html --show-contexts` lists the tests per line; pytest-cov exposes this through `--cov-context` [vendor docs] - [coverage.py contexts](https://coverage.readthedocs.io/en/latest/contexts.html)
- TCTracer (older, ICSE 2020 / EMSE 2022) combines dynamic call information with naming: mean average precision 78% for test-to-function and 93% for test-class-to-class (journal version: 85% and 92%). Naming conventions alone can be 100% precise but fail when projects do not follow them and can have poor recall even when they do [peer-reviewed, older; partly snippet] - [TCTracer ICSE 2020](https://discovery-pp.ucl.ac.uk/id/eprint/10091100/1/icse20.pdf); [TCTracer EMSE](https://link.springer.com/article/10.1007/s10664-021-10079-1)

### Inferences
- Explicit IDs are high-precision evidence but default-incomplete; the only way the "implemented" status can rest on them is a merge gate that rejects a PR without a task or requirement ID. Unlinked commits should be treated as "unknown", not "unrelated".
- The cheapest reliable chain for us is two hops, not one: requirement > task (created by us, so the link is known at birth) > commit/PR (ID in branch name or PR title, enforced) > files changed (from the diff) > tests (per-test coverage contexts). This avoids semantic requirement-to-code inference for all new work; inference is only needed for code that predates the knowledge base.
- Design fit and risk:
  - Task/requirement IDs in branch and PR: plug in as the primary evidence for "implemented" link facts, emitted by the commit event. Risk: one PR bundling several tasks or a squash-merge losing per-commit IDs makes links coarser than they look; a commit touching 40 files links all 40 to the requirement.
  - Issue-commit recovery model for back-fill: plug in as a low-confidence proposer for historical commits, with the 1-year/30-day window as a filter. Risk: its training labels are the same ID convention, so it inherits that bias.
  - Code markers (`@relation`, `@need:`): plug in as durable links that survive refactoring and can be re-read on every commit to refresh validity dates. Risk: markers assert intent, not correctness, and agents will happily copy a marker onto unrelated code.
  - Per-test coverage contexts: plug in as evidence on each test-run event, giving exact test > line facts and therefore test > requirement by composition. Risk: coverage shows execution, not verification (a test can run checkout code without asserting anything about it), and the data is large and slower to collect.
  - Requirement markers on tests: needed so "tested" is not inferred from coverage alone. Risk: optional by default in every tool reviewed, so coverage of the marker itself must be measured.

### Gaps
- No empirical study found on how accurate or complete requirement IDs in test names/markers are in real projects.
- No measured overhead figures for coverage.py dynamic contexts were on the page read.
- I could not open OpenFastTrace's reference page (404), so its exact item-ID and tag syntax and its "outdated coverage" rule are unverified here; from prior knowledge (not verified this session) items are identified as `type~name~revision` and code tags name the covered item and revision, so a revision bump makes old tags report as outdated.
- No data found on how often AI coding agents omit or mis-assign issue/requirement IDs in commits.
- All commit-linking statistics are from open-source Apache/Jira projects; no enterprise data found.

## 3. Spec-driven development tools and formats for AI coding agents

### Takeaway
All the mainstream tools keep Markdown files in the repository (requirements, design, tasks) but none maintains a verified requirement-to-code link: Kiro links tasks to numbered acceptance criteria, Spec Kit numbers requirements (FR-001) but ties tasks to user stories, OpenSpec identifies requirements by heading text, Task Master has no requirement field at all. OpenSpec's delta files (ADDED/MODIFIED/REMOVED merged into a living spec on archive) are the only widely used change model; independent reports consistently describe review overload, spec drift and specs that agree with wrong code.

### Cited Findings

**Shared vocabulary**
- Three levels: spec-first (spec written before coding, used for the task), spec-anchored (kept and updated after the task), spec-as-source (humans edit only the spec) [independent write-up, Oct 2025, older but still the reference taxonomy] - [Böckeler on martinfowler.com](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html)

**GitHub Spec Kit**
- Status read Dec 2026: open-source toolkit, about 153.6k stars, 2,564 commits; no version number shown on the repository page; requires Python 3.11+ and uv; commands now exposed as skills (`/speckit-constitution`, `-specify`, `-plan`, `-tasks`, `-implement`, `-converge`) plus bundled bug-fix and idea-assessment extensions [vendor docs] - [spec-kit repository](https://github.com/github/spec-kit)
- Files: `.specify/memory` (constitution); per feature a folder such as `specs/001-...` on its own branch, which in one hands-on test held eight files (spec, plan, tasks, research, data-model, api, component) - [spec-kit repository](https://github.com/github/spec-kit); [Böckeler](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html)
- Identification: user stories with priority P1/P2/P3 and Given/When/Then scenarios; functional requirements `FR-001`...; success criteria `SC-001`...; open questions marked `[NEEDS CLARIFICATION: ...]` - [spec template](https://raw.githubusercontent.com/github/spec-kit/main/templates/spec-template.md)
- Tasks: `[ID] [P?] [Story] Description` with file path, e.g. T010 [P] [US1]; grouped by user story; the template does not reference FR IDs - [tasks template](https://raw.githubusercontent.com/github/spec-kit/main/templates/tasks-template.md)
- Change handling: revise `spec.md` first, regenerate or edit plan and tasks, run analyze, re-implement; `/speckit.converge` checks completeness and appends tasks for gaps; the docs warn that "flow-back" editing of any artefact can leave silent drift, and community extensions (Reconcile, Retrospective, Spec Sync) exist to repair drift after implementation [vendor docs, snippet-level] - [evolving specs guide](https://raw.githubusercontent.com/github/spec-kit/main/docs/guides/evolving-specs.md); [spec persistence models](https://github.github.com/spec-kit/concepts/spec-persistence.html)
- Independent measurement (Scott Logic, Nov 2025, one developer, hobby app, Copilot with Claude Sonnet 4.5): first feature took 33.5 min agent time plus 3.5 h review for 689 lines of code and 2,577 lines of Markdown; the same developer's usual iterative prompting produced ~1,000 lines in 8 min agent time plus ~24 min review/testing; he estimates "around ten times faster" without Spec Kit; the Spec Kit run still shipped one bug that could not be expressed as a spec fix [independent write-up, n=1] - [Scott Logic](https://blog.scottlogic.com/2025/11/26/putting-spec-kit-through-its-paces-radical-idea-or-reinvented-waterfall.html)
- Other reports: the agent ignored research notes and regenerated classes that already existed; "I'd rather review code than all these markdown files" - [Böckeler](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html). Brownfield trial: the first constitution missed project-specific rules and the tool introduced service layers against team convention [snippet-only] - [EPAM](https://www.epam.com/insights/ai/blogs/using-spec-kit-for-brownfield-codebase)

**AWS Kiro specs**
- Files per spec: `requirements.md` (user stories plus acceptance criteria in EARS, e.g. "WHEN a user submits valid registration data THE SYSTEM SHALL create a new user account"), `design.md`, `tasks.md`; bugfix specs use `bugfix.md` (current / expected / unchanged behaviour); a "Quick Spec" mode generates all three without approval gates [vendor docs] - [Kiro specs](https://kiro.dev/docs/specs/); [requirements-first](https://kiro.dev/docs/specs/feature-specs/requirements-first/)
- Linking: tasks list the requirement numbers they trace back to (e.g. 1.1, 1.2, 1.3) [independent observation, Oct 2025] - [Böckeler](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html)
- Execution: Kiro builds a dependency graph of tasks and runs independent ones concurrently in "waves" - [Kiro specs](https://kiro.dev/docs/specs/)
- Correctness properties: Kiro extracts properties from EARS criteria and generates property-based tests; on failure it shrinks to a minimal counterexample and offers to fix the spec, the implementation or the test. Stated limits: "It provides evidence of correctness, not a proof"; a weak or wrong property "will pass while the real behavior is still wrong"; IDE-only [vendor docs] - [Kiro correctness](https://kiro.dev/docs/specs/correctness/)
- Change: edit `requirements.md` and ask Kiro to update design and tasks to match; no delta format documented - [requirements-first](https://kiro.dev/docs/specs/feature-specs/requirements-first/)
- Criticism: a small bug fix became 4 user stories with 16 acceptance criteria, "like using a sledgehammer to crack a nut" - [Böckeler](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html)
- EARS itself (Rolls-Royce, published 2009, older): ubiquitous, state-driven (While), event-driven (When), optional feature (Where), unwanted behaviour (If/Then) and combinations, always in the same clause order - [Mavin, EARS](https://alistairmavin.com/ears/)

**OpenSpec (Fission-AI)**
- Status: CLI 1.13.2 released 2026-09-23, about 70.4k stars as read 2026-09-26 [independent guide] - [developertoolkit.ai](https://developertoolkit.ai/en/ecosystem/frameworks/openspec/)
- Files: `openspec/specs/<domain>/spec.md` is the living source of truth; each change is a folder `openspec/changes/<name>/` with `proposal.md`, `design.md`, `tasks.md` and delta specs under `specs/<domain>/spec.md`; finished changes move to `openspec/changes/archive/YYYY-MM-DD-<name>/` [vendor docs] - [OpenSpec concepts](https://raw.githubusercontent.com/Fission-AI/OpenSpec/main/docs/concepts.md)
- Requirement format: `### Requirement: <name>` with SHALL/MUST text and `#### Scenario:` blocks in GIVEN/WHEN/THEN; requirements are identified by heading name, there are no numeric IDs - [OpenSpec concepts](https://raw.githubusercontent.com/Fission-AI/OpenSpec/main/docs/concepts.md)
- Deltas: `## ADDED Requirements` (appended on archive), `## MODIFIED Requirements` (replace the existing one), `## REMOVED Requirements` (deleted); tasks are hierarchical checkboxes (`- [ ] 1.1 ...`) - [OpenSpec concepts](https://raw.githubusercontent.com/Fission-AI/OpenSpec/main/docs/concepts.md)
- Failure reports: archive refuses a MODIFIED block if the header does not match or if it drops a scenario; an open parser bug (PR 1490) meant an indented requirement heading was invisible and could be silently deleted when the block above it was removed [independent guide; project PR; snippet-level] - [developertoolkit.ai](https://developertoolkit.ai/en/ecosystem/frameworks/openspec/); [OpenSpec PR 1490](https://github.com/Fission-AI/OpenSpec/pull/1490)
- Thoughtworks describes it as lightweight and spec-anchored and notes that keeping the persistent spec current "still requires discipline" [independent, snippet-only] - [Thoughtworks Radar: OpenSpec](https://www.thoughtworks.com/radar/tools/openspec)

**BMAD Method**
- Status: v7 on main (v6.12 legacy, bug-fix only), about 56.1k stars, MIT; role agents for analysis, planning/design, slicing, build/verify, plus optional modules including Test Architect; outputs under `_bmad-output/` [vendor docs] - [BMAD-METHOD repository](https://github.com/bmad-code-org/BMAD-METHOD)
- Traceability lives in the Test Architect module (requirements-to-tests matrix and release gate, see section 2); the main README does not describe how FR/NFR IDs link to stories or code - [BMAD-METHOD repository](https://github.com/bmad-code-org/BMAD-METHOD)

**Task Master (claude-task-master)**
- Status: about 28.6k stars; MIT with Commons Clause; default MCP setup loads 36 tools (~21,000 tokens of context) [vendor docs] - [Task Master repository](https://github.com/eyaltoledano/claude-task-master)
- Model: a PRD at `.taskmaster/docs/prd.txt` is parsed into `tasks.json`, keyed by tag (workstream); task fields `id`, `title`, `description`, `status` (pending, in-progress, done, review, deferred, cancelled), `dependencies`, `priority`, `details`, `testStrategy`, `subtasks`. There is no field linking a task to a PRD requirement ID, a commit or a test; `testStrategy` is free text [vendor docs] - [task-structure.md](https://raw.githubusercontent.com/eyaltoledano/claude-task-master/main/docs/task-structure.md)

**Tessl**
- 2025 launch: Spec Registry in open beta (10,000+ usage specs for open-source libraries) and a spec-as-source Framework in closed beta; generated files carried "GENERATED FROM SPEC - DO NOT EDIT" and one spec mapped to one code file [vendor claim; independent observation] - [Tessl launch post](https://tessl.io/blog/tessl-launches-spec-driven-framework-and-registry/); [Böckeler](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html)
- 2026: the product is now described as registry/package manager for skills and plugins, governance, evals, observability and an agent in open beta; a Japanese comparison updated Oct 2026 says Tessl shifted focus to a skills registry and evaluation platform; its `tessl-labs/spec-kit` tile was archived on 4 Feb 2026 - [Tessl docs](https://docs.tessl.io/); [issoh.co.jp comparison](https://www.issoh.co.jp/md/tech/8732); [Tessl registry](https://tessl.io/registry/tessl-labs/spec-kit/0.6.4)
- Surviving format (`spec-driven-development` tile, v2.0.1, "no framework or special commands"): `*.spec.md` with YAML frontmatter `name`, `description`, `targets` (paths or globs of the code it describes), prose requirements, and inline `[@test]` links - [Tessl spec-format](https://tessl.io/registry/tessl-labs/spec-driven-development/1.0.4/files/spec-format.md); [Tessl registry](https://tessl.io/registry/tessl-labs/spec-driven-development)
- Non-determinism: regenerating code from the same spec gave different output, forcing ever more specific specs - [Böckeler](https://www.martinfowler.com/articles/exploring-gen-ai/sdd-3-tools.html)

**Cross-tool evidence from real use**
- Asana (in-house `/spec-driven` harness, ~3 months, voluntary use): seven engineers, 524 merged PRs, PRs per week up 38%, explicit revert rate 1.2% vs 1.66%; authors state the comparison was not controlled. Failures: a detailed spec carried a wrong assumption and "the spec, code, and tests agreed with each other" until a race created duplicate data; spec review became a bottleneck; research notes were sometimes subtly wrong; headings and checkboxes inside examples were mis-parsed as tasks until a single shared Markdown parser replaced per-command parsing; finished specs left in the monorepo became orphans and are being moved to an archive [independent write-up, self-reported] - [Asana engineering](https://asana.com/inside-asana/spec-driven-development)
- Thoughtworks Radar (Nov 2025, "Assess", now dropped from the current edition): workflows "remain elaborate and opinionated", some tools "generate lengthy spec files that are hard to review", and the field may be relearning that "handcrafting detailed rules for AI ultimately doesn't scale" - [Thoughtworks Radar](https://www.thoughtworks.com/radar/techniques/spec-driven-development)
- Recurring critique: specs go stale for the same reason design docs and wikis did; one proposal is to make spec drift fail CI like a failing test [independent, snippet-only] - [DZone](https://dzone.com/articles/spec-driven-development); [dev.to, K. Sharda](https://dev.to/kunalsharda/spec-driven-development-with-ai-is-real-now-the-stale-spec-is-the-part-nobody-fixed-2001)

### Inferences
- None of these tools would solve our hard problem: they link requirement > task well (Kiro, Spec Kit via stories) and task > code only through the agent's own work log. The BRD-to-existing-code link is out of scope for all of them.
- Formats worth copying: Kiro's numbered acceptance criteria with task back-references; EARS as the sentence template for extracted requirements (it makes atomicity and testability checkable); OpenSpec's change folder with ADDED/MODIFIED/REMOVED deltas; Tessl's `targets:` globs and `[@test]` links as a human-editable way to state requirement > code/test links in the file itself.
- Design fit and risk:
  - Kiro-style three files with numbered criteria: maps to requirement, design and task records; task events already carry the criterion numbers. Risk: Kiro generates its own requirements, so there would be two requirement ID spaces (BRD IDs and spec numbers) unless spec criteria are forced to cite the BRD ID.
  - Spec Kit: FR-001/SC-001/T001 IDs are easy to ingest as events. Risk: IDs restart in every feature folder (FR-001 exists in each), tasks point to stories not FRs, and review cost was measured at hours of Markdown per small feature.
  - OpenSpec deltas: the closest existing match to our validity-dated facts; each archived change is an append-only event that says which requirements were added, modified or removed. Risk: identity is the heading text, so a rename is a remove plus add and history is lost; a parser bug has already caused silent requirement deletion.
  - Task Master: usable as a task store. Risk: no requirement field, so traceability would have to be bolted on in `details` text.
  - Tessl `targets`/`[@test]`: a cheap explicit link source the agent maintains while coding. Risk: an agent-maintained link is a claim, not evidence; without a check it will drift exactly like the specs.
  - General: the Asana incident (spec, code and tests all consistent and all wrong) means "tested" in our status model proves agreement with the requirement as written, not that the requirement was understood correctly.

### Gaps
- Kiro's exact task-to-requirement syntax and current pricing/GA status were not on the pages read; the linking claim rests on an Oct 2025 hands-on article.
- Current release numbers and dates for Spec Kit, BMAD and Task Master were not shown on the pages read.
- No controlled study found comparing defect rates or delivery time with and without spec-driven tools; the Scott Logic and Asana numbers are single-team, uncontrolled.
- A "Spec-Driven Development Benchmark 2026" (Uvik Software) was mentioned in a secondary article but I did not see its results.
- No reports found of any of these tools being used with a pre-existing BRD of several hundred pages as the requirement source.

## 4. Requirement extraction from long documents with LLMs; duplicates, atomicity; matching requirements between document versions

### Takeaway
Published extraction accuracy ranges from F1 ~0.81-0.88 (independent-looking gold sets) to self-reported 98% on proprietary data; the consistent failure pattern is missed requirements (implicit, legal, cross-referenced, or lost when the whole document is fed at once) plus over-extraction of informational text, and segmentation errors of a few percent. For version matching, the one study with numbers recovers 100% of carried-over requirements by embedding similarity (threshold 0.9) but only ~80% of new ones; no tool or paper found offers a tested method for keeping LLM-assigned requirement IDs stable across document versions.

### Cited Findings

**Extraction accuracy**
- ReqFusion (Mar 2026; PDF/DOCX/PPTX, German industrial tender documents; 1,050 validated requirements, 200-item evaluation subset, three annotators, Cohen's kappa 0.78 for identification): GPT-4 alone P 0.84 / R 0.79 / F1 0.81; Claude-3 alone 0.82/0.85/0.83; Llama 0.76/0.72/0.74; three providers with a generic prompt 0.74/0.68/0.71; with category-guided (PEGS) prompts 0.89/0.87/0.88 [preprint] - [arXiv 2603.23482](https://arxiv.org/html/2603.23482v1)
- Same study, cross-model agreement as a hallucination filter: false-positive rate 34% for items extracted by one provider versus 8% for items confirmed by two or more; items with confidence below 0.5 go to mandatory human review - [arXiv 2603.23482](https://arxiv.org/html/2603.23482v1)
- Same study, error breakdown: 16 false negatives in legal/regulatory clauses; 10 false negatives where the requirement lives in a referenced external standard ("shall comply with DIN EN ISO 9001"); 10 informational statements wrongly extracted; 5 aspirational summary statements tagged as goals; 7 duplicate false positives survived deduplication at cosine similarity > 0.85. Atomicity was not evaluated - [arXiv 2603.23482](https://arxiv.org/html/2603.23482v1)
- Automotive RAG framework (Mar 2026, same lab): 98.2% extraction accuracy, precision 0.984, recall 0.980 on 669 requirements, versus 82.1% for ungrounded GPT-4 and 78.8% for a BERT baseline. Residual errors: ambiguous requirement boundaries in legacy documents 1.2%, requirements spanning several tables 0.4%, OCR artefacts 0.2%. All results are self-reported on proprietary data; the paper's own dataset counts do not add up (412+178+145+95 = 830, not 669) and the accuracy metric is not defined [preprint, vendor-style claim] - [arXiv 2603.20534](https://arxiv.org/html/2603.20534v2)
- DLR aerospace pipeline (IEEE Aerospace 2026; 225 requirements, synthetic ECSS-style corpus): feeding whole documents to an LLM was abandoned because prompts exceeded context windows, cost and time scaled poorly, and "hallucination rates increased as prompts grew and spanned multiple documents"; RAG over requirement blocks "still missed necessary cross-document context". Final design: LLM induces per-document-family parsing rules from a small sample, rules are frozen into deterministic regex-style parsers, LLMs are used only for focused audits on short snippets [peer-reviewed] - [DLR paper](https://elib.dlr.de/224950/3/Automated_Extraction_and_Cross-Document_Analysis_of_Aerospace_Project_Requirements_Using_LLMs_copyright.pdf)
- Same study: the parser missed 7 of 225 requirement blocks (3.1%) through PDF mis-segmentation; duplicate requirement-ID collisions detected 4 of 4; semantic duplicates surfaced by bge-m3 cosine similarity above a threshold and clustered for human review; LLM ambiguity detection reached balanced accuracy 0.70-0.80 for the best models, with models differing sharply in miss rate (about 15 missed items for one model versus about 60 for another) - [DLR paper](https://elib.dlr.de/224950/3/Automated_Extraction_and_Cross-Document_Analysis_of_Aerospace_Project_Requirements_Using_LLMs_copyright.pdf)
- Related signals [snippet-only]: extracting requirements from stakeholder conversations gave recall ~94-100% with precision only ~41-73% depending on temperature - [arXiv 2606.25867](https://arxiv.org/pdf/2606.25867); LLM extraction of formal specifications fails mainly by oversimplifying and by fabricating - [arXiv 2504.01294](https://arxiv.org/abs/2504.01294v1); an audit of an LLM "splitter" in another domain found 3.8%-15.9% of supposedly atomic items still bundled several independently checkable requirements, depending on model - [arXiv 2609.16023](https://arxiv.org/pdf/2609.16023)

**Matching requirements between two versions of a document**
- SK hynix (DVCon; M-PHY specification v4.1 to v6.0): embed every requirement of the old version and every atomic text unit of the new version (E5-Mistral embeddings); similarity 1.0 = "exact match", above threshold 0.9 = "good match" (carried over, possibly reworded); below threshold an ensemble of 15 fine-tuned classifiers decides new requirement versus non-requirement. Result: 100% of inherited requirements recognised, about 80% of new requirements recognised, overall F1 0.901 versus 0.754 for prior work. On v6.0: 3 identical, 550 similar, 569 new, 1,770 non-requirement sentences. Sentence splitting was not fully reliable and needed manual review [industry conference paper, single document family] - [DVCon paper](https://dvcon-proceedings.org/wp-content/uploads/1027-2.pdf)
- Automotive workflow study (Feb 2026): monolithic "big-bang" prompting misses critical changes in large specifications; section-wise decomposition with diversity sampling and lightweight NLP sanity checks improves completeness and correctness; no numbers in the abstract [preprint] - [arXiv 2602.19614](https://arxiv.org/abs/2602.19614)
- RE 2026 paper on structural difference visualisation represents baseline and current requirements as triple graphs and aligns matched entities; the abstract gives no matching method and no accuracy [peer-reviewed, abstract only] - [arXiv 2609.28002](https://arxiv.org/abs/2609.28002)

**How existing tools keep identity stable (all rely on a human- or tool-assigned ID, never on content)**
- Doorstop: the item UID is the file name; fingerprint covers UID, text, references and link UIDs, so a text change changes the fingerprint but not the identity - [Doorstop item reference](https://doorstop.readthedocs.io/en/latest/reference/item.html)
- Sphinx-Needs: IDs must match `needs_id_regex`; if `:id:` is omitted an ID is hashed from the title, which stays stable only "if you don't change the title" - [Sphinx-Needs need directive](https://sphinx-needs.readthedocs.io/en/latest/directives/need.html)
- OpenSpec: identity is the requirement heading; a changed heading does not match on archive - [developertoolkit.ai](https://developertoolkit.ai/en/ecosystem/frameworks/openspec/)
- ReqIF: each SpecObject carries an internal identifier and last-change timestamp; the schema requires identifiers to be unique within a document, and a real Polarion export violated this with duplicate identifiers [vendor support note] - [IBM support note](https://www.ibm.com/support/pages/node/7267274); [Eclipse RMF documentation](https://download.eclipse.org/rmf/documentation/rmf-latex/mainse9.html)

### Inferences
- A workable version-matching procedure, assembled from the evidence: (1) deterministic segmentation by section and numbering; (2) exact-hash match; (3) embedding match above a high threshold carries the old ID forward and records a "modified" event with both texts; (4) everything else is classified new/non-requirement and gets a new ID; (5) old IDs with no match get a "removed or merged" event for human confirmation. The weak step is (4): ~20% of genuinely new requirements were missed in the only measured study.
- Splits and merges are the unsolved case: one old requirement becoming two (or two becoming one) is neither a clean match nor a clean add/remove, and no source measured it. A lineage relation (supersedes / split-from / merged-into) is needed rather than forcing a 1:1 ID mapping.
- Page references are a poor identity key (pages shift between versions) but a good evidence pointer; section number plus heading path plus normalised text hash is a sturdier anchor.
- Design fit and risk:
  - Multi-model agreement at extraction: plugs into our confidence field (single-model items to review). Risk: triples extraction cost and agreement can be shared error (all models skip implicit legal clauses).
  - Rule-induced deterministic parser plus LLM audits (DLR shape): gives repeatable extraction so re-running on the same document yields the same IDs. Risk: rules are per document family; a new BRD template silently drops blocks (3% in their test).
  - Embedding-threshold version matching: plugs in as a "requirement revised" event that keeps the ID and flips downstream links to suspect. Risk: a reworded requirement that changes meaning (a threshold value, "shall" to "may") scores above 0.9 and is carried forward as "same".
  - Semantic duplicate clustering: plugs in as "duplicate-of" candidate facts for review. Risk: 7 false duplicate merges in a 200-item sample shows it must never auto-merge.

### Gaps
- No study found that measures stability of LLM-extracted requirement sets across repeated runs on the same document (same count, same boundaries), which is what stable IDs depend on.
- No measured evaluation found of atomicity (over- and under-splitting) for LLM requirement extraction specifically.
- No benchmark dataset of paired requirement-document versions with labelled changed/split/merged requirements was found.
- No evidence found on extraction from documents of several hundred pages; evaluated corpora are 200-1,050 requirements.
- The DVCon study uses fine-tuned classifiers on one hardware specification family; transfer to business prose is untested.

## 5. Established requirements-management practice worth copying ("requirements as code")

### Takeaway
The mature plain-text tools converge on the same small data model: one stable human-assigned ID per item, typed directed links stored on the child item, and a content fingerprint or revision number captured on the link at review time so that any later change to the parent makes the link "suspect" until a person clears it. Doorstop documents this most completely; StrictDoc adds function-level source links; Sphinx-Needs has the richest ecosystem but no built-in suspect-link mechanism that I could confirm.

### Cited Findings

**Doorstop (YAML files in git; older but actively documented)**
- One YAML file per item; UID is the file name; fields `active`, `derived`, `normative`, `level`, `header`, `text`, `links`, `references` (legacy `ref`), `reviewed` [vendor docs] - [Doorstop item reference](https://doorstop.readthedocs.io/en/latest/reference/item.html)
- Links live on the child and store the parent's fingerprint at last review: `links:` / `- REQ001: avwblqPimDJ2OgTrRCXxRPN8FQhUBWqPIXm7kSR95C4=`; an unreviewed link has `null` - [Doorstop item reference](https://doorstop.readthedocs.io/en/latest/reference/item.html)
- Fingerprint = SHA256 over UID, `text`, `ref`, `references` and the UIDs in `links` (plus configured extra attributes); it excludes `active`, `derived`, `normative`, `level`, `header`, so cosmetic edits do not trigger review - [Doorstop item reference](https://doorstop.readthedocs.io/en/latest/reference/item.html)
- "When the fingerprint of a parent item changes, the link is reported as suspect during validation"; `doorstop clear <item> [parents]` clears suspect links; `doorstop review` records the current fingerprint; validation also warns on unreviewed changes, empty text, link cycles, and errors on links to inactive or unknown items and on missing external references; `--strict-child-check` reports items with no child links - [Doorstop validation](https://doorstop.readthedocs.io/en/latest/cli/validation.html)
- RTEMS adopted the fingerprint idea, switched the hash from MD5 to SHA256, and specifies that the fingerprint should cover normative content only [project docs, snippet-only] - [RTEMS requirements tooling](https://docs.rtems.org/docs/6.1/eng/req/tooling.html)

**StrictDoc**
- Describes itself as a close successor of Doorstop with a separate codebase; both encourage keeping documentation next to code [vendor docs, snippet-only] - [StrictDoc FAQ](https://strictdoc.readthedocs.io/en/latest/strictdoc_02_faq.html)
- Bi-directional requirement-to-source tracing via `@relation(..., scope=function)` markers or `RELATIONS` of `TYPE: File` with `FUNCTION`, behind a feature flag; language-aware for Python and C/C++ since 2024, with test and coverage report integration planned for 2025 [vendor docs / slides, snippet-level] - [StrictDoc PR 1972](https://github.com/strictdoc-project/strictdoc/pull/1972/files); [StrictDoc traceability matrix](https://strictdoc.readthedocs.io/en/latest/traceability_matrix.html)

**Sphinx-Needs (useblocks)**
- Version 9.3.0 at time of reading; Sphinx extension where each "need" (requirement, spec, test, etc.) is a directive with `:id:`, `:status:`, `:tags:`, `:links:` and configurable extra link types with incoming/outgoing labels (e.g. `:tests:` rendered as "is tested by"); import/export for Jira, GitHub, spreadsheets; companion sphinx-test-reports turns test-result XML into linkable needs [vendor docs] - [Sphinx-Needs](https://sphinx-needs.readthedocs.io/en/latest/); [need directive](https://sphinx-needs.readthedocs.io/en/latest/directives/need.html)
- Conditional links: `TARGET_ID[condition]` evaluates a filter on the target need and emits a warning when false - [need directive](https://sphinx-needs.readthedocs.io/en/latest/directives/need.html)
- A hash-on-link proposal exists only as a discussion ("details of the calculation ... need to be further specified"), and `needextend` merely flags a need as modified; a separate small extension, sphinx-graph, does implement fingerprinted links that fail the build until re-reviewed [snippet-only] - [Sphinx-Needs discussion 1481](https://github-users.yhajoa.workers.dev/useblocks/sphinx-needs/discussions/1481); [sphinx-graph listing](https://awesome.ecosyste.ms/projects/github.com%2Fdanieleades%2Fsphinx-graph)

**OpenFastTrace**
- Requirement management and tracing suite; jar 4.10.0 referenced; Java 17+; only the latest version is supported; items written in Markdown, coverage tags in source, tracer reports uncovered and outdated items [vendor docs] - [OpenFastTrace repository](https://github.com/itsallcode/openfasttrace); [OFT user guide index](https://raw.githubusercontent.com/itsallcode/openfasttrace/main/doc/user_guide/user_guide.md)

**ReqIF (exchange format, OMG; older)**
- Latest formal version 1.2 (July 2016); requirements are SpecObjects with user-defined attributes plus internal identifier and last-change timestamp; links are SpecRelations that can carry their own attributes [standard / encyclopedia] - [OMG ReqIF](https://www.omg.org/spec/ReqIF); [Wikipedia: ReqIF](https://en.wikipedia.org/wiki/Requirements_Interchange_Format)

**Suspect links in commercial tools (same concept, useful scoping rules)**
- Jama Connect: a link becomes suspect when an upstream item changes; a reviewer clears it manually once the downstream item is confirmed or updated [vendor docs] - [Jama help](https://help.jamasoftware.com/en/manage-content/coverage-and-traceability/relationships/clear-suspect-links.html)
- IBM DOORS Next: link validity depends only on attributes flagged "affects link validity"; a user reported that parent-of links were not flagged when the parent changed [vendor docs; user forum] - [IBM link validity](https://www.ibm.com/docs/SSYMRC_7.0.3/com.ibm.jazz.vvc.doc/topics/c_linkval.html); [Jazz forum](https://jazz.net/forum/questions/268707/why-arent-requirements-flagged-as-suspect-links-show-up-if-they-are-a-parent-of-another-requirement)
- PTC: traces are marked suspect automatically after an upstream requirement is modified and cleared with a "Clear Suspect" action - [PTC help](https://support.ptc.com/help/rvs/r13.5.0.0/en/IntegrityHelp/int-user/client_docs_managing_suspect_trace_relationships.html)

**Does traceability pay off at all (older controlled evidence)**
- Controlled experiment with 71 subjects on real maintenance tasks: subjects with requirement traceability were about 24% faster and produced about 50% more correct solutions [peer-reviewed, 2015, older] - [Mäder and Egyed, GI digital library](https://dl.gi.de/items/690677a5-bbad-45af-8843-2380ea5ee92f/full)

### Inferences
- The Doorstop link record (child, parent, parent-fingerprint-at-review) is almost exactly our "fact with evidence and validity dates": a link fact should store the content hash of both ends at the time it was accepted, and a nightly or per-commit check that recomputes hashes turns stale facts "suspect" without any inference.
- Copy the scoping rule too: hash only normative content (requirement statement and acceptance criteria; for code, the symbol body or file blob), not formatting, headers or status, otherwise every reformat floods the review queue.
- For code ends, the equivalent of the parent fingerprint is the git blob or symbol hash at the linking commit; Doorstop's optional `sha` on references is the precedent.
- Design fit and risk:
  - Fingerprint-on-link suspect detection: plugs directly into validity dates (a link is valid from accept-time until either end's hash changes). Risk: in an actively developed codebase file-level hashes change constantly, so file-granularity links will be permanently suspect; symbol-level hashing or "changed lines intersect linked range" is needed, and that is more engineering.
  - Typed links (implements, verifies, refines, duplicates): plugs into status rules (only "verifies" links from passing test runs move a requirement to tested). Risk: LLMs confuse relation types (noted in section 1), so the type must come from the link source, not from a model's wording.
  - Human "clear suspect" action as an event: fits the append-only log. Risk: bulk clearing becomes a rubber stamp; the DOORS scoping complaint shows users also need to see why something was not flagged.
  - ReqIF export: lets the knowledge base exchange with enterprise RM tools. Risk: identifier uniqueness is not guaranteed by real exporters.

### Gaps
- Could not open StrictDoc's user guide (404 on three URL variants), so its MID (machine identifier) semantics, ReqIF support and git-revision diff/changelog feature are unverified here.
- Could not open OpenFastTrace's reference page; revision-based "outdated coverage" behaviour is unverified here (see section 2 gap).
- Sphinx-Needs: no confirmed built-in suspect-link or change-detection mechanism found; `needs.json` export format and ubCode/ubTrace products were not verified.
- No comparative evaluation of these tools (adoption numbers, defect outcomes) was found; evidence is documentation plus one older experiment.
- Exact ReqIF 1.2 clauses on identifier immutability were not read.

## 6. Change impact analysis from a requirement change to affected code and tests

### Takeaway
Measured LLM results exist for requirement-to-requirement impact (recall 86-96% while showing engineers only 2-9% of the requirement set) and for code-to-code impact (F1 only 22-33% even with static analysis plus agents); I found no measured study of the full chain requirement change > affected code > affected tests, so in practice that chain is only as good as the stored links it traverses.

### Cited Findings

**Requirement change > impacted requirements**
- ProReFiCIA (Oct 2025): the full requirement list is given to the LLM with a natural-language change rationale; a second pass re-queries the requirements not selected the first time to counter lost-in-the-middle; a fine-tuned NLI model plus top-50% ranking filters false positives. Best configuration: recall 93.3% on the public WASP set (72 requirements, 5 changes) and 95.8% on an industry-derived set (192 requirements, 11 changes); the returned set is 8.5% and 2.1% of all requirements respectively [preprint] - [arXiv 2511.00262](https://arxiv.org/html/2511.00262v1)
- Average over 64 prompt variants on WASP (recall / precision / F2 %): GPT-4o 82.7/65.0/77.1; DeepSeek-R1 90.6/31.4/62.9; Llama-3-405B 85.7/51.2/74.9; Gemini-2.0-flash-lite 82.0/58.8/73.7 - so prompt wording changes results materially - [arXiv 2511.00262](https://arxiv.org/html/2511.00262v1)
- Scope limit: the impact set contains requirements only; code, design and tests are not targets; datasets are small - [arXiv 2511.00262](https://arxiv.org/html/2511.00262v1)
- A follow-up direction uses explicit requirement dependencies and reports macro-averaged recall per change request with a cost metric [snippet-only] - [DRILS, arXiv 2610.33920](https://arxiv.org/pdf/2610.33920)

**Code change > impacted code**
- katIA (Nov 2026; 1,931 manually labelled changed entities from 263 commits in 22 Java projects): static impact set refined by an LLM. F1 with Gemini 2.5 Flash: single prompt 22.4% (fully-qualified-name matching) / 27.0% (class-and-entity matching); three-agent variant 29.1% / 33.3%; median generation time rose from 0.57 s to 11.2 s and tokens from 1,235 to 6,462. Authors note that dataset and setup choices can bias reported CIA results [preprint] - [arXiv 2611.10958](https://arxiv.org/abs/2611.10958)
- LLMs act mainly as filters over the static impact set: precision rises but true impacts are dropped; even the best multi-agent variant still missed many impacted entities [snippet-level summary of the same paper] - [arXiv 2611.10958](https://arxiv.org/pdf/2611.10958)
- A GPT-5 study of code-change impact found adding diff-hunk context gave only slight improvement [snippet-only] - [arXiv 2512.19481](https://arxiv.org/pdf/2512.19481)

**Requirement delta > architecture > regression tests (workflow evidence)**
- Automotive pipeline (Feb 2026): requirement deltas are identified section by section, propagated into a SysML v2 model validated by compilation and static analysis, and regression tests stay traceable by explicitly mapping specification variables to architectural ports and states; monolithic prompting "misses critical changes"; qualitative only [preprint] - [arXiv 2602.19614](https://arxiv.org/abs/2602.19614)

**Link-based impact (what traversal of stored links can and cannot give)**
- Requirement-to-code links recoverable automatically top out around recall 0.5-0.8 at precision 0.2-0.5 (section 1), and industrial requirement-to-test recovery reached recall .287 - [arXiv 2611.09162](https://arxiv.org/html/2611.09162); [arXiv 2610.34503](https://arxiv.org/abs/2610.34503)
- Humans given traceability solved maintenance tasks ~24% faster and ~50% more correctly [older, 2015] - [Mäder and Egyed](https://dl.gi.de/items/690677a5-bbad-45af-8843-2380ea5ee92f/full)
- Tool practice: an upstream change marks downstream links suspect and a reviewer clears them (Doorstop, Jama, PTC, DOORS Next) - [Doorstop validation](https://doorstop.readthedocs.io/en/latest/cli/validation.html); [Jama help](https://help.jamasoftware.com/en/manage-content/coverage-and-traceability/relationships/clear-suspect-links.html)

### Inferences
- Impact from a requirement change to code and tests is, on current evidence, a graph traversal problem over stored links, not an inference problem: changed requirement > its accepted implementing files/symbols > tests whose coverage contexts touch those lines. Its recall equals link recall, which is why enforced explicit links (section 2) matter more than a better impact model.
- The requirement-to-requirement result is usable now as a first hop: when a BRD requirement changes, an LLM pass over the full requirement list finds other requirements to re-examine, at a review cost of a few percent of the set.
- Code-level LLM impact prediction (F1 ~0.3) is too weak to decide which code is "unaffected"; it can only add candidates.
- Design fit and risk:
  - Suspect propagation on requirement-revised events: plugs straight into validity dates (links from the revised requirement become suspect; status drops from tested/implemented to "needs re-verification" until cleared or re-evidenced). Risk: a heavily linked requirement (many files) generates a large review burst on every wording fix, so hashing only normative text and distinguishing editorial from semantic change is essential.
  - LLM requirement-to-requirement impact pass: plugs in as "possibly-impacted" candidate facts with the change rationale as evidence. Risk: measured only on sets of 72-192 requirements; a BRD with thousands will hit lost-in-the-middle effects the paper already had to work around, and precision as low as 31% for some models.
  - Coverage-context test selection: plugs in to answer "which tests must re-run for this requirement". Risk: tests that should exist but do not are invisible; impact analysis over links never reveals missing coverage.

### Gaps
- No measured study found of LLM- or link-based impact analysis that starts from a natural-language requirement change and is scored against the code files and tests that actually had to change.
- No cost-per-change-request figures in the requirement-impact paper as read; its threats-to-validity section was not in the text retrieved.
- No evidence found on how impact analysis accuracy degrades as stored links age (link decay rates in real projects).
- Regression test selection driven by requirement changes was not covered by any source found in this session.
