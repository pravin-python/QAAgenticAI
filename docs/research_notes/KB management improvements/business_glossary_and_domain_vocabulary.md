# Business glossary / domain vocabulary mapping for retrieval over source code and requirement documents

Evidence tags: `official` = vendor/project documentation, `paper` = arXiv / peer-reviewed / conference, `vendor-blog` = company engineering blog or marketing, `community` = individual practitioner blog. Research date: 2026-12-04. About 30 tool calls; several PDFs could not be parsed, so some numbers come from abstract pages or HTML versions only (flagged below).

> **Correction added by the coordinator, 2026-12-04:** the Q1 conclusion below ("no primary source") is **wrong**. The researcher did not have access to the project's earlier notes. The figure appears in `docs/research_notes/Agent knowledge base improvements/requirements_traceability_and_spec_workflows.md` (lines 43-45), citing arXiv 2511.02434: weighted F1 **0.06 for direct RAG (LiSSA)** versus **0.86 for ExArch**, which uses LLM-extracted component names, on **documentation-to-code traceability** (a different task from question answering). The same paper reports that naming divergence cut precision from 0.81 to 0.49 on one project. Read Q1 as "not found by web search"; the paper itself was not read in this research round.

## Q1. Does the "F1 about 0.06 -> about 0.86 from adding a glossary to a legacy-codebase retrieval system" claim exist in a primary source? What was measured?

### Takeaway
I could not find any primary source (paper, vendor material, blog) for this claim. Six differently worded searches (glossary + legacy code + F1 + 0.06/0.86, COBOL variants, case-study phrasing) returned nothing matching. Treat the claim as unverified, and do not quote it as a result. The closest verifiable glossary/terminology effect sizes are small-sample and use a different metric (see Q2).

### Cited Findings
- No search result contained a glossary-augmented legacy-code retrieval study reporting F1 0.06 -> 0.86. The search tool itself reported it could not confirm where the figures come from. Searches covered: "glossary retrieval legacy code F1 0.06 0.86", "business glossary improves code retrieval F1 0.86 legacy COBOL", "adding glossary to RAG raised F1 legacy codebase case study", "domain vocabulary mapping business terms to code modules retrieval evaluation legacy" — [search: glossary+legacy+F1](https://blog.continue.dev/accuracy-limits-of-codebase-retrieval) (closest hit, `vendor-blog`: discusses F1 for file selection in codebase retrieval but reports no 0.06 or 0.86 figure; I did not read it in full)
- Near-miss, NOT the claim: PhRAG (spare-parts retrieval, not code, not a glossary) reports weighted F1 for spec *extraction* of 0.06 -> 0.19 for Code Llama 7B and 0.36 -> 0.59 for GPT-5.2; supervised best about 0.88. Different task (NER-style extraction, FabNER-simple), different intervention (few-shot extraction pipeline). A number like "0.06" appears there only coincidentally — [PhRAG, arXiv 2606.03367](https://arxiv.org/html/2606.03367) (`paper`)
- Other near-misses surfaced and ruled out: SWE-QA retrieval F1@k reached only 0.26 at k=3 — [SWE-QA](https://arxiv.org/pdf/2604.24814) (`paper`, from search snippet only); an API-retrieval refinement raising macro-F1 45.1 -> 64.8 (no glossary) (`paper`, snippet only, source not identified).
- A retrofit-RAG-onto-legacy-software paper reports retrieval hit@1 of 0.95 on two GitHub codebases but does not test glossaries — [arXiv 2611.23931](https://arxiv.org/pdf/2611.23931) (`paper`, snippet only)
- Business-rule extraction from COBOL literature exists (COBREX, COBRAIN, "translate technical terms to non-technical terms") but reports no retrieval F1 with a glossary — [COBRAIN, ACM](https://dl.acm.org/doi/10.1145/3756681.3756982); [Connecting Legacy Code, Business Rules and Documentation](https://www.researchgate.net/publication/221343180_Connecting_Legacy_Code_Business_Rules_and_Documentation) (`paper`, snippets only)

### Inferences
- A jump from 0.06 to 0.86 F1 is far larger than any glossary/term-expansion effect I could verify in 2023-2026 literature (Q2). Even the most dramatic verified result (11% -> 67% correct answers, 35 questions) is accuracy, not F1, and tiny-sample. A baseline of 0.06 suggests a deliberately broken baseline (e.g. pure semantic search over code with business-language queries and an exact-match scorer) or a different task definition; I cannot say which because the source is missing.
- If the claim came from an internal experiment or a vendor slide, the dataset, query set size, metric definition (file-level vs chunk-level vs answer-level F1) and whether the glossary was built from the test answers (leakage) are all unknown. These are the first things to ask before reusing the number.

### Gaps
- Original source not found. Possible reasons: it is an internal/unpublished result, a slide deck, a social post, or a mis-remembered figure. Not found in arXiv, ACL Anthology, vendor docs or the engineering blogs the search tool indexes. Search was US-only and limited to what the search tool indexes; I did not search LinkedIn/X/YouTube directly.
- Nothing can be stated about dataset, metric, baseline or method of the claim.

---

## Q2. What credible 2023-2026 studies measure the effect of domain glossaries / domain-term query expansion / concept-to-code mapping on code or enterprise retrieval? Effect sizes.

### Takeaway
Direct, well-controlled evidence for a *business-glossary -> code* mapping is thin: I found no paper evaluating it on code QA. Adjacent evidence shows (a) large gains from term/synonym expansion in small industrial QA tests, (b) moderate gains from LLM-based expansion and enriched indexing in code retrieval, and (c) null or negative results when retrieval is already strong. Effect sizes are context-dependent and often confounded.

### Cited Findings
**Terminology / glossary expansion (document QA)**
- Shopfloor terminology study (AHFE 2025): 35 operator questions from a wire-harness manufacturing manual; plain queries vs queries expanded with curated synonyms; human-judged answer correctness. Terminology-enhanced queries: 67% correct on average vs 11% for plain queries. Retrieval pipeline, LLM and grading criteria not described on the page I read — [Shopfloor Terminology for RAG](https://openaccess.cms-conferences.org/publications/book/978-1-964867-75-5/article/978-1-964867-75-5_186) (`paper`, abstract page only)
- ITEM (Integrated Term Enhancement Methodology), IJCNN 2024: extracts key terms and explanations from knowledge documents into a term dictionary used to enhance queries; a citing source says it improves accuracy over strong dense-retrieval RAG with fewer tokens. I could not retrieve the abstract's numbers or the full text — [Bei et al., Manufacturing Domain QA with Integrated Term Enhanced RAG (Crossref record)](https://api.crossref.org/works/10.1109%2FIJCNN60899.2024.10649905); description via [search result summary](https://bohrium.dp.tech/paper/arxiv/66df84e001d2a3fbfcc21e68) (`paper`, no figures verified)
- Golden-Retriever (industrial KB, jargon dictionary lookup in a SQL DB + question augmentation): 58 multiple-choice new-hire quiz questions, one human grader, 5 trials. Llama3 total score 21.2 (vanilla) / 27.0 (RAG) / 38.0 (Golden-Retriever); averaged over 3 LLMs +57.3% vs vanilla and +35.0% vs RAG. Dictionary lookup was not ablated separately; dataset unreleased; no significance testing — [Golden-Retriever, arXiv 2408.00798](https://arxiv.org/html/2408.00798v1) (`paper`)
- Fintech agentic RAG (A-RAG vs B-RAG): 30,000+ chunks, 85 QA pairs; Hit@5 strict 54.12% -> 62.35%, mean semantic score 6.35 -> 7.04, latency 0.79 s -> 5.02 s. Includes a local-glossary acronym-resolution agent, but acronym resolution is not isolated (several components changed at once). On the benchmark's acronym questions, coverage fell 57.14% -> 42.85% (authors attribute to over-filtering/misprioritised near-duplicates). The paper is internally inconsistent about the benchmark size (27 vs 17 pairs) — [Fintech RAG, arXiv 2510.25518](https://arxiv.org/html/2510.25518v1) (`paper`)

**Negative / null result**
- JARGES (enterprise search, Solr, learning-to-rank): jargon detection + RoBERTa synonym expansion as an LTR feature. nDCG@10 0.9646 -> 0.9639 (p > 0.05, 20 queries, 2,544 judged pairs); ablation also negligible. Authors blame limited query diversity and few jargon-rich pairs. Only 53 of 126 hand-listed "jargon buster" terms appeared in the generated list — [JARGES, SciTePress 2025](https://scitepress.org/publishedPapers/2025/137295/pdf/index.html) (`paper`)

**Code retrieval / concept-to-code**
- DeepCodeSeek (ServiceNow, 850 code-completion scenarios, 705 with clear intent; index of 277 namespaces / 3,337 APIs): BM25 baseline top-5/top-40 = 26.69/53.02, MRR@40 0.19; hypothetical-code-generation query expansion 63.93/87.86, MRR 0.53. Enriched indexing (namespace grouping + JSDoc): @5 36.71 -> 58.21, @40 54.12 -> 85.36 (baseline not a pure JSDoc-vs-raw comparison). Knowledge-graph scope filtering cut candidates about 59%, no accuracy number. LLM reranking about +6.8 points @5. Paper has internal inconsistencies (e.g., claimed 2.5x latency gain has no 0.6B row in latency table) — [DeepCodeSeek, arXiv 2509.25716](https://arxiv.org/html/2509.25716v1) (`paper`). This is expansion by an LLM and metadata enrichment, not a human glossary, but is the closest enterprise "concept-to-code" index result I verified.
- RepoRift (agentic RAG adds repo context to vague queries before embedding): CodeSearchNet Success@10 78.2%, Success@1 34.6%; abstract gives no baseline numbers — [arXiv 2408.11058](https://arxiv.org/abs/2408.11058) (`paper`, abstract only; I could not parse the PDF for baselines)
- ReCo (rewrite codebase + generation-augmented query): reported accuracy gains up to 35.7% (sparse), 27.6% (zero-shot dense), 23.6% (fine-tuned dense); ACL 2024 — [arXiv 2401.04514](https://www.arxiv.org/abs/2401.04514) (`paper`, abstract only; "gain" appears to be relative)
- Requirement-to-code traceability: LLM-generated synthetic trace links as data augmentation raised F1 by up to 28.59% — [arXiv 2509.20149](https://arxiv.org/pdf/2509.20149) (`paper`, snippet only; unclear if relative). A 2026 trace-link paper reports that adding *generic* domain context to the prompt ("artifacts from an aerospace system") raised recall about +0.09 and F2 about +0.04 at about -0.06 precision on CM1 validation, and the gain did not carry to test (F2 0.57 vs 0.70) — [arXiv 2602.01253](https://arxiv.org/html/2602.01253) (`paper`; I read only the first 100k of 157k characters)

**Survey / meta-evidence**
- Weller et al. (EACL Findings 2024): 11 expansion techniques, 12 datasets, 24 retrievers; strong negative correlation between retriever strength and expansion gain; expansions add recall but also noise and shift keyword focus; helps weaker models and under large distribution shift (long-query shift), otherwise avoid — [arXiv 2309.08541](https://arxiv.org/abs/2309.08541v1) (`paper`)
- Sadeghi & Lin (SIGIR-AP 2026) compare 13 LLM query-expansion methods across 22 LLM configs and 25 collections and argue reported gains are hard to compare across studies — [PDF](https://cs.uwaterloo.ca/%7Ejimmylin/publications/Sadeghi_Lin_SIGIR-AP2026b.pdf) (`paper`, from search summary only; I did not read it)

### Inferences
- Verified effects divide into two regimes: weak lexical/semantic baselines facing a large vocabulary gap (BM25 26.7 -> 63.9 top-5; plain vs curated-synonym 11% -> 67%), where large gains are plausible; and strong baselines where gains vanish (JARGES; Weller). For hybrid BM25+dense with reranking, expect the smaller regime unless the corpus has a real operator-vs-code vocabulary gap.
- None of these isolate a human-curated glossary mapping terms to code artifacts, so any effect size for the target system must be measured on its own question set.

### Gaps
- No study found that measures a business glossary mapped to code modules/DB tables on code question answering with a human-curated mapping.
- ITEM numbers, RepoRift baselines, ReCo absolute numbers, and the Sadeghi & Lin results could not be verified from full text.
- I did not search CoIR/CodeSearchNet query-expansion papers beyond ReCo/RepoRift, nor ontology-based concept location literature from before 2023.

---

## Q3. Failure modes (hallucinated entries, stale entries, over-expansion hurting precision) and recommended mitigations

### Takeaway
Documented failure modes: expansions add noise and reduce precision; LLM-generated expansions can be hallucinated or misaligned with the corpus; undetected-term/ambiguity errors; stale entries. Recommended mitigations in sources: ground expansions in the corpus, keep the glossary small and human-reviewed, version it in git with PR review, and measure with representative queries. Several of these come from community opinion rather than measured studies.

### Cited Findings
- Expansion noise: expansions "add additional noise" that makes separating top relevant documents harder and change the keywords retrievers focus on, hurting strong retrievers — [Weller et al.](https://arxiv.org/abs/2309.08541v1) (`paper`)
- LLM expansion hallucination/misalignment: CSQE paper states misalignment between expansions and the corpus causes hallucination and outdated information; mitigation is mixing in corpus-derived text (BM25 + corpus-steered expansion beat LLM-only expansion on two web datasets) — [Corpus-Steered Query Expansion, arXiv 2402.18031](https://arxiv.org/abs/2402.18031) (`paper`, abstract level)
- Gains from LLM expansion may be inflated by benchmark knowledge leakage; improvements occurred consistently only when generated docs contained sentences entailed by the ground-truth evidence (Yoon et al., ACL 2025 Findings, fact-verification benchmarks) — via [search summary of arXiv 2504.14175](https://arxiv.org/abs/2504.14175) (`paper`, not read directly)
- HyDE misreads ambiguous terms without corpus context ("What is Bel?"), yielding unrelated embeddings and poor retrieval — [LlamaIndex HyDE demo](https://developers.llamaindex.ai/python/examples/query_transformations/hydequerytransformdemo/) (`official`, from search summary)
- Acronym/glossary pipeline can over-filter: A-RAG acronym-category coverage fell 57.14% -> 42.85% — [arXiv 2510.25518](https://arxiv.org/html/2510.25518v1) (`paper`)
- Golden-Retriever observed model-dependent failures: adding unrequested expansions (Llama3), adding Japanese translations (Shisa); unknown terms fall back to "contact the knowledge base manager to add new terms"; paper does not describe how entries are created or updated — [arXiv 2408.00798](https://arxiv.org/html/2408.00798v1) (`paper`)
- JARGES: TF-IDF-divergence jargon detection cannot flag terms with similar prominence in general and domain text (e.g. "Hilary"); generated synonyms were checked only cursorily — [SciTePress](https://scitepress.org/publishedPapers/2025/137295/pdf/index.html) (`paper`)
- Practitioner guidance on glossary hygiene (single author opinion): keep it as `docs/glossary.md` in the repo; each entry = business meaning, exact code identifier, false friends, optionally DB table/ADR links; review in PRs and require a glossary update when a PR introduces a new term; prefer about 20 living entries to 200 dead ones; AI may draft entries but humans decide; "a wrong glossary is worse than none"; glossary documents legacy naming debt rather than fixing it — [Sense of blog, 2026-07](https://blog.senseof.tech/2026/07/16/the-domain-glossary/) (`community`)
- Cody's engineering paper lists code-specific checks as guardrails against hallucination: parsing, type matching, running generated tests, confirming referenced symbols exist — [Cody, arXiv 2408.05344](https://arxiv.org/html/2408.05344) (`paper`/`vendor`, same-company)
- Elastic cautions relevant to synonym lists: a reference to a nonexistent synonym set makes the index inoperable; invalid rules raise errors unless `lenient`; many inline synonyms bloat cluster size — [Elastic docs](https://www.elastic.co/docs/solutions/search/full-text/search-with-synonyms) (`official`)
- Palo Alto Networks describes a synonym-aware RAG with query-side expansion and document-side expansion mapping aliases/acronyms to official product names. Page returned HTTP 403 to my fetch, so only a search-snippet summary was available and I could not verify details such as curation process or numbers — [Palo Alto engineering blog](https://live.paloaltonetworks.com/t5/engineering-blogs/bridging-the-language-gap-our-journey-to-a-synonym-aware-rag/ba-p/1236616) (`vendor-blog`, unverified)

### Inferences
- For a citation-grounded system, the key extra risk is a glossary entry that points at a file/table that no longer exists or never did. Verification that every mapped target (path, symbol, table) resolves in the indexed commit, run in CI at ingest time, directly addresses hallucinated and stale entries; this is consistent with Cody's symbol-existence checks but I did not find a source describing it for glossaries specifically.
- Because expansion terms alter BM25 scoring, glossary-added terms should be weighted below original query terms and logged, so over-expansion can be diagnosed (inference; not directly sourced).
- Provenance fields (who approved, source document span, commit hash, review date) follow from the "wrong glossary is worse than none" opinion plus the need to cite exact spans, but no source specifies such a schema.

### Gaps
- No empirical study of stale-entry decay rates or glossary-drift in code repositories found.
- No measured study of hallucination rates in LLM-drafted glossaries found.
- No source gave recommended expansion-weight values or term-count limits with evidence.

---

## Q4. Best practice for how a glossary enters the retrieval pipeline: query expansion, separate index, reranking feature, or answer-time context?

### Takeaway
No source ranks these four options head-to-head for code. Evidence supports: search-time (query-side) expansion as the default because updates need no reindex (Elastic official guidance); pre-retrieval term resolution with a lookup (Golden-Retriever, A-RAG) and enriched indexing (DeepCodeSeek) as the demonstrated gains; and doubt about reranking-feature use (JARGES null result). Answer-time context is used for definitions but is untested separately.

### Cited Findings
- Query-side vs index-time: Elastic recommends search-time synonyms "in most use cases" because rules update without reindexing; index-time stores added terms in the inverted index, affects term statistics used for scoring, and requires reindexing to update; `synonym_graph` handles multi-word synonyms and is search-time only — [Elastic docs](https://www.elastic.co/docs/solutions/search/full-text/search-with-synonyms) (`official`)
- PostgreSQL (the target stack): the synonym dictionary does single words only; the thesaurus dictionary handles phrases (`sample words : indexed words`), longest match wins, and is applied at indexing, so changing a thesaurus requires reindexing; sessions read dictionary files once, so `ALTER TEXT SEARCH DICTIONARY` is needed to reload — [PostgreSQL 17 docs, 12.6](https://www.postgresql.org/docs/17/textsearch-dictionaries.html) (`official`). Hence for a BM25 index built on tsvector, a Postgres thesaurus is an index-time mechanism, while query-side expansion would be done in application code before `to_tsquery` (inference).
- Enriched indexing (document-side) gave large measured gains in a code-API index: namespace grouping + JSDoc @5 36.71 -> 58.21 — [DeepCodeSeek](https://arxiv.org/html/2509.25716v1) (`paper`)
- Pre-retrieval jargon resolution: Golden-Retriever identifies jargon in the question, looks it up in a database to get extended names/descriptions, and augments the question before retrieval; QA scores up 35% vs plain RAG on average (58 questions) — [arXiv 2408.00798](https://arxiv.org/html/2408.00798v1) (`paper`)
- Glossary as agent context: A-RAG's acronym-resolution component "appends in-line definitions to prevent downstream agents from misinterpreting shorthand"; expansion happens at both query reformulation and re-ranking. Effect not isolated — [arXiv 2510.25518](https://arxiv.org/html/2510.25518v1) (`paper`)
- As a reranking feature: JARGES used jargon score as a ninth LTR feature with no significant effect (nDCG@10 0.9646 vs 0.9639) — [SciTePress](https://scitepress.org/publishedPapers/2025/137295/pdf/index.html) (`paper`)
- Corpus-steering beats LLM-only expansion; combining original query with corpus-derived terms is the recommended direction — [arXiv 2402.18031](https://arxiv.org/abs/2402.18031) (`paper`)
- LlamaIndex HyDE supports `include_original=True` to keep the original query alongside the generated text — [LlamaIndex docs](https://developers.llamaindex.ai/python/framework/optimizing/advanced_retrieval/query_transformations/) (`official`, from search summary)
- Cody uses a two-stage design: retrieval optimised for recall from multiple complementary sources, then a pointwise ranker (trained to predict relevance, thresholded by score or token budget) optimised for precision — [Cody, arXiv 2408.05344](https://arxiv.org/html/2408.05344) (`paper`/`vendor`)

### Inferences
- A reasonable layering for the target system: (1) deterministic lookup of glossary terms in the user query; (2) add mapped identifiers (module names, table names, file paths) as extra BM25 terms and/or an extra dense query, always keeping the original query; (3) glossary-linked chunk metadata as a filter/boost candidate source; (4) pass matched entry text (definition + provenance) to the LLM as answer-time context but not as citable evidence, since a glossary entry is not a source span. Items 2-4 are my design suggestion built on the cited evidence, not a validated recipe.
- Treating the glossary as a *separate retrieval source* that proposes candidate files (union before reranking) matches Cody's "complementary sources" principle and avoids altering BM25 statistics; no source tested this specifically.
- Given JARGES, adding glossary signal only as a reranker feature is the least supported option.

### Gaps
- No paper compares query expansion vs separate index vs rerank feature vs answer-time context for glossaries; the ordering above rests on indirect evidence.
- No source on how to handle glossary entries inside pgvector/hybrid-fusion (e.g., RRF weighting) found.

---

## Q5. How do real systems (Sourcegraph, GitHub Copilot, Glean, Elastic, LlamaIndex, etc.) handle synonyms / domain terms / entity linking?

### Takeaway
Only Elastic and PostgreSQL document explicit, admin-managed synonym mechanisms. Glean documents (in marketing-level terms) that it understands org-specific terminology and custom synonyms, and says it learns synonyms from usage. For Sourcegraph/Cody and GitHub Copilot I found no documented user-curated glossary or synonym feature; both document code-search/semantic-index mechanisms.

### Cited Findings
- Elastic: Synonyms API (since 8.10) creates synonym sets usable at search time only, editable through API/Kibana UI, with automatic analyzer reload; file-based or inline synonym filters needed for index-time use — [Elastic docs](https://www.elastic.co/docs/solutions/search/full-text/search-with-synonyms) (`official`); [Elastic Synonyms UI blog](https://www.elastic.co/search-labs/blog/elasticsearch-synonyms-ui) (`vendor-blog`, seen only in search results)
- PostgreSQL: synonym and thesaurus dictionaries as above — [PostgreSQL 17 docs](https://www.postgresql.org/docs/17/textsearch-dictionaries.html) (`official`)
- Glean: documentation lists "industry-standard acronyms", "organization-specific terminology" and "custom synonyms and abbreviations" under natural-language processing; the page does not say whether admins can override — [Glean docs](https://docs.glean.com/administration/search/about) (`official`). Glean blog says models learn which words colleagues use as synonyms, and that exact matching stays essential for identifiers and acronyms; knowledge graph links projects, people, customers, products — [Glean blog](https://glean.com/blog/enterprise-ai-knowledge-graph) (`vendor-blog`, from search summary; marketing, no metrics). Admin curation mechanics not verified.
- GitHub Copilot: repository indexing builds a semantic code search index so that agents find code "by meaning" when exact names are unknown; falls back to grep/text search while indexing; honours content exclusions — [GitHub docs, repository indexing](https://docs.github.com/en/copilot/concepts/prompting-and-context/repository-indexing) (`official`, from search summary). I found no documentation of a glossary, synonym or entity-linking feature, and no embedding/ranking details.
- Sourcegraph Cody: context from keyword search, embeddings (older docs) and code-graph analysis; keyword search can be query-rewritten to add terms; a ranker stage then selects items — [Cody context docs](https://sourcegraph.com/docs/cody/core-concepts/context) (`official`, from search summary); [Cody paper, arXiv 2408.05344](https://arxiv.org/html/2408.05344) (`paper`, the article I read did not describe query rewriting or give numbers). I did not verify the current status of embeddings or code graph in Cody; the search tool could not confirm any removal.
- LlamaIndex: documents HyDE and step-decompose query transforms; I found no LlamaIndex documentation for glossary/synonym transforms or entity linking in my searches — [LlamaIndex query transformations](https://developers.llamaindex.ai/python/framework/optimizing/advanced_retrieval/query_transformations/) (`official`)
- ServiceNow DeepCodeSeek: builds a knowledge graph from platform metadata to prune the search scope, enriches indexed code with structured JSDoc/API usage, then LLM query generation and reranking — [arXiv 2509.25716](https://arxiv.org/html/2509.25716v1) (`paper`/`vendor`)

### Inferences
- Production systems mostly bury vocabulary handling in learned models (Glean) or semantic indexes (Copilot); only search engines (Elastic, Postgres) expose curated synonym lists. A curated glossary-to-code map is therefore closest to Elastic-style search-time synonyms plus a ServiceNow-style metadata/knowledge-graph scope, not to what Copilot/Cody expose.

### Gaps
- Could not confirm Glean admin-curated synonym controls, Sourcegraph's current context architecture, Copilot's retrieval internals, or LlamaIndex entity-linking features. Palo Alto blog was not fetchable.
- No evaluation numbers from any of these vendors on the effect of synonyms/glossaries.
