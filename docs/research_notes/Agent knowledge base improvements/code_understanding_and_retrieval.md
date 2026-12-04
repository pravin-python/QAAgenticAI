# Code understanding and retrieval for AI agents: alternatives and complements to the planned Graphify + module-article design (state as of December 2026)

Reading notes for the report writer:

- "Vendor" means the number was produced by the company or authors who make the thing being measured. "Independent" means it was measured by someone else. Most numbers in this field are vendor numbers.
- Anything dated before 2026 is marked "older".
- Each key question ends with "Inferences", which holds the "how it plugs into our design, and what it could break" statements for each item. Those are my reasoning, not sourced facts.
- Where a detail came only from a search-result snippet and I did not open the page, it is marked "snippet only".

---

## 1. Repository maps: Aider's repo map and similar "map of the repo in the prompt" approaches

### Takeaway
Aider's repo map is a tree-sitter symbol outline ranked by personalised PageRank and trimmed to about 1k tokens (up to about 8k when no files are in the chat). The evidence that it helps is thin and old: one vendor result from 2024 (correct file found in 70.3% of SWE-bench Lite tasks) plus academic graph-plugin papers. I found no independent ablation of the map itself.

### Cited Findings

**Aider repo map (Aider-AI/aider)**
- What it is: a "concise map of your whole git repository" listing files with their most important classes and functions, including types and call signatures, sent to the LLM with each change request — [Aider docs](https://aider.chat/docs/repomap.html)
- How it is built: tree-sitter parses each file to find definitions and references; the tree-sitter version replaced an earlier ctags-based map (older, Oct 2023) — [Aider blog, 2023](https://aider.chat/2023/10/22/repomap.html)
- Ranking: a graph where each source file is a node and edges connect files with dependencies; the code calls `nx.pagerank(G, weight="weight", **pers_args)` on a networkx MultiDiGraph, with personalisation for files in the chat and mentioned files or identifiers — [repomap.py source](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/repomap.py)
- Edge weights in the source: mentioned identifiers ×10; long snake/kebab/camel-case identifiers (8+ characters) ×10; identifiers starting with `_` ×0.1; identifiers defined in more than 5 places ×0.1; references from files in the chat ×50; reference counts dampened with a square root — [repomap.py source](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/repomap.py)
- Size: `map_tokens` defaults to 1024 and `map_mul_no_files` defaults to 8, so the map can grow about eightfold when no files are in the chat; the docs say `--map-tokens` "defaults to 1k tokens" and the map expands "especially when no files have been added to the chat" — [repomap.py source](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/repomap.py); [Aider docs](https://aider.chat/docs/repomap.html)
- Budget fitting: binary search over the number of ranked tags, stopping when within 15% of the token target — [repomap.py source](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/repomap.py)
- What it stores / freshness: tags are cached on disk with `diskcache` in `.aider.tags.cache.v{N}`, keyed by filename with the file's mtime; a file is re-parsed only when its mtime changes — [repomap.py source](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/repomap.py)
- Fallback for weak grammars: when a file yields definitions but no references, every Pygments `Token.Name` token is treated as a reference — [repomap.py source](https://raw.githubusercontent.com/Aider-AI/aider/main/aider/repomap.py)
- Evidence it helps (vendor, older, May 2024): Aider resolved 79 of 300 SWE-bench Lite tasks (26.3%); it "identified the correct file to edit in 70.3% of the benchmark tasks" using the repo map; the post states aider "does not use RAG, vector search, tools or give the LLM access to search the web" — [Aider SWE-bench Lite post](https://aider.chat/2024/05/22/swe-bench-lite.html)
- The 2023 launch post includes no benchmark numbers for the map, and says automatically finding the files that need changes was future work — [Aider blog, 2023](https://aider.chat/2023/10/22/repomap.html)
- Documented limits: the map includes only the identifiers "most often referenced by other portions of the code"; in large repositories even the map alone may be too large for the context window — [Aider docs](https://aider.chat/docs/repomap.html)
- Licence and maintenance: Apache licence; latest PyPI release 0.86.2 on 12 Feb 2026; the release before that was 0.86.1 on 13 Aug 2025 — [PyPI aider-chat](https://pypi.org/project/aider-chat/)

**Reimplementations and research relatives**
- Standalone reimplementations of the same technique exist, including a Python package and a Rust crate (I did not evaluate them) — [pyrepomap on PyPI](https://pypi.org/project/pyrepomap/); [repo-mapper crate](https://docs.rs/crate/repo-mapper/0.0.1)
- RepoGraph (older, Oct 2024; authors' own numbers; snippet only): a plug-in graph of line-level definitions and references; adding it to Agentless with Claude 3.5 Sonnet raised the SWE-bench Lite resolve rate from 27.67 to 30.33 — [RepoGraph paper](https://arxiv.org/html/2410.14684v2)
- LocAgent (older, Mar 2025; authors' own numbers; snippet only): a directed heterogeneous graph of code structure and dependencies for localisation; the authors report a 12% improvement in downstream issue resolution at Pass@10 — [LocAgent paper](https://arxiv.org/html/2503.09089)
- Anthropic's May 2026 guidance for large codebases recommends building "a lightweight codebase map" when the directory structure does not convey the layout — [Claude blog, May 2026](https://claude.com/blog/how-claude-code-works-in-large-codebases-best-practices-and-where-to-start)
- A June 2026 preliminary study on agent retrieval listed a static repo-map arm in its design but reports it as untested — [Xu, arXiv 2608.13568](https://arxiv.org/html/2608.13568)

### Inferences
- Aider's edges are name-based: a reference to `foo` links to every definition named `foo`. This is the same class of error as Graphify's INFERRED edges. The source code shows Aider manages it by down-weighting names defined in more than 5 places and private names, not by resolving them.
- Fit with our design: a ranked, token-budgeted symbol outline could be generated from the same tree-sitter pass Graphify already runs, cached by file hash, and returned by the `graph` tool or prepended to a module article. Seeding the PageRank with the agent's query terms gives a query-specific map with no LLM cost. Risk: it adds a second ranking that can disagree with the community structure, and on large repositories a fixed budget drops most symbols, so an agent may wrongly conclude a symbol does not exist.
- Aider's release cadence slowed sharply (one release between Aug 2025 and Dec 2026). Treat it as a technique to copy, not a dependency to track.

### Gaps
- I found no independent ablation that measures task success with and without a repo map on a current model. The 70.3% figure is vendor-run, on 2024 models, and has no "without map" control.
- A community analysis claims a default budget formula of `max(1024, min(max_input_tokens/8, 4096))`; I could not confirm it in the source I read.
- The RepoGraph and LocAgent numbers were read from search snippets, not from the full papers.

---

## 2. Language-server-based code navigation for agents

### Takeaway
Language servers give agents compiler-grade definitions, references, implementations and call hierarchy without running a full build, but they need a per-language binary, a resolved workspace and warm-up time. The only independent measurement I found (small, June 2026) says the benefit is conditional: better precision on "find all references", no token saving on ordinary localisation, and agents ignore the tool unless routed to it.

### Cited Findings

**Claude Code built-in LSP tool (Anthropic)**
- What it gives: after each file edit the tool reports type errors and warnings; Claude can also jump to a definition, find all references, get type information, list symbols in a file, search workspace symbols, find implementations of an interface, and trace call hierarchies — [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference.md)
- Setup: the tool stays inactive until a code intelligence plugin is installed; the user must install the language server binary themselves and have it on `PATH` — [Claude Code code intelligence docs](https://code.claude.com/docs/en/plugins/code-intelligence.md)
- Coverage: official plugins for C/C++ (clangd), C# (csharp-ls), Go (gopls), Java (jdtls), Kotlin, Lua, PHP (intelephense), Python (pyright), Ruby (ruby-lsp), Rust (rust-analyzer), Swift (sourcekit-lsp), TypeScript/JavaScript, plus Liquid maintained by Shopify; other languages need a custom `.lsp.json` — [Claude Code code intelligence docs](https://code.claude.com/docs/en/plugins/code-intelligence.md)
- Documented failure modes: server does not start (binary missing); "memory use increases while the server indexes the project"; "False positive diagnostics in a monorepo: diagnostics report imports as unresolved when they aren't" — [Claude Code code intelligence docs](https://code.claude.com/docs/en/plugins/code-intelligence.md)
- Not available in cloud sessions: "Claude Code doesn't start plugin language servers" there — [Claude Code code intelligence docs](https://code.claude.com/docs/en/plugins/code-intelligence.md)
- Server configuration includes `startupTimeout`, a `requestTimeout` defaulting to 60000 ms, `restartOnCrash` and `maxRestarts`, which indicates hangs and crashes are expected operating conditions — [Claude Code plugin manifest reference](https://code.claude.com/docs/en/plugins-reference)
- Anthropic's position (vendor, May 2026): without LSP, "Claude pattern-matches on text and can land on the wrong symbol"; LSP is "one of the highest-value investments" for multi-language codebases; a listed common mistake is "Assuming that it's automatic" — [Claude blog, May 2026](https://claude.com/blog/how-claude-code-works-in-large-codebases-best-practices-and-where-to-start)

**Serena (oraios/serena)**
- What it is: an open-source MCP toolkit giving agents symbol-level retrieval, editing and refactoring; default backend is language servers, with an optional paid JetBrains plugin backend — [Serena README](https://github.com/oraios/serena)
- Tools: find symbol, symbol overview, find referencing symbols, find declaration, find implementations, diagnostics, rename, replace symbol body, insert before/after symbol, safe delete; type hierarchy, move, inline and dependency search need the JetBrains backend — [Serena README](https://github.com/oraios/serena)
- Coverage: "over 40" languages on the LSP backend — [Serena README](https://github.com/oraios/serena)
- Setup: `uv` is the only stated prerequisite; some languages need extra dependencies — [Serena README](https://github.com/oraios/serena)
- Documented limits: find declaration "generally fails for declarations in external dependencies"; find implementations depends on the language server; LSP-backend rename works on symbols only — [Serena README](https://github.com/oraios/serena)
- Licence: the Serena application is GPL-3.0-or-later; its LSP wrapper library SolidLSP (`src/solidlsp`) is MIT; combined distributions fall under the GPL — [Serena README](https://github.com/oraios/serena)
- Maintenance: latest release 2.1.0 on 19 Oct 2026; 2.0.0 on 13 Oct 2026; 1.0.0 on 3 Apr 2026; requires Python 3.11 to 3.14 — [PyPI serena-agent](https://pypi.org/project/serena-agent/)
- Popularity: 31.9k stars, 84 open issues — [Serena README](https://github.com/oraios/serena)

**multilspy (Microsoft)**
- A Python LSP client library from the NeurIPS 2023 "Monitor-Guided Decoding" work (older); offers `request_definition`, `request_references`, `request_completions`, `request_hover`, `request_document_symbols`; handles download of platform-specific server binaries and setup/teardown — [multilspy README](https://github.com/microsoft/multilspy)
- Coverage: Java (Eclipse JDTLS), Python (jedi-language-server), Rust, C#, TypeScript/JavaScript, Go, Dart, Ruby, Kotlin, PHP, C++ — [multilspy README](https://github.com/microsoft/multilspy)
- Licence MIT; 615 stars; 43 open issues; no tagged releases shown; the README says not every LSP request is covered — [multilspy README](https://github.com/microsoft/multilspy)

**Other integrations**
- mcp-language-server (isaacphi): MCP server exposing `definition`, `references`, `diagnostics`, `hover`, `rename_symbol`, `edit_file`; tested with gopls, rust-analyzer, pyright, typescript-language-server, clangd; BSD-3-Clause; 1.6k stars; README says "This is beta software"; no tagged releases shown — [mcp-language-server README](https://github.com/isaacphi/mcp-language-server)
- OpenCode: 34 built-in language servers, disabled by default; some auto-install; its docs warn that language servers can "get out of sync" and "use significant memory", can slow agent workflows, and "aren't always a net positive", and suggest having the agent run lint or typecheck commands instead — [OpenCode LSP docs](https://opencode.ai/docs/lsp/)

**Measured quality**
- Independent, preliminary (single author, June 2026; 3 repos: requests, remeda, hono; Claude Opus 4.8, Sonnet 4.6, Haiku 4.5; pylsp and pyright): on symbol-named localisation the LSP costs 6% to 118% more tokens; on reference-completeness it improves precision but saves tokens only for the weakest model; on multi-file renames grep solved all cases while a location-only LSP failed about three-quarters by missing a call site; models chose semantic retrieval 0% to 6% of the time on localisation — [Xu, arXiv 2608.13568](https://arxiv.org/abs/2608.13568)
- Same study, named failure modes: hard to install or initialise (measured by per-language setup success and cold-start cost); API too limited (agent falls back to grep); edits invalidate the index (re-index latency) — [Xu, arXiv 2608.13568 full text](https://arxiv.org/html/2608.13568)
- Same study: jedi's reference resolution was "too incomplete", so pyright replaced pylsp as the reference oracle — [Xu, arXiv 2608.13568 full text](https://arxiv.org/html/2608.13568)
- Vendor (maker of an LSP MCP server; snippet only): claims 5x token savings on a 15K-line Go codebase and 34x on a 319K-line codebase, counting only input bytes — [agent-lsp post](https://dev.to/daynablackwell/we-measured-it-lsp-saves-ai-agents-5-34x-tokens-vs-grep-427)
- Third party (CircleCI, June 2026; snippet only): Claude Code with LSP came out ahead on every total with Sonnet; on Opus the gains were mainly in tokens, and in one task LSP used more tool-output tokens than grep (3,666 vs 3,041) — [CircleCI blog](https://circleci.com/blog/claude-code-lsp/)

### Inferences
- Answer to "exact definitions, references and call hierarchy without a full build?": yes for the operations, and none of the sources requires compiling the project. But the Serena and Claude Code caveats (external-dependency declarations fail; unresolved-import false positives in monorepos; memory growth while indexing) show accuracy depends on the server being able to resolve the workspace and its dependencies.
- A language server answers questions about a live checkout, not about an immutable commit. Our design cites `file:line@commit`, so any LSP result would have to be produced against a checkout of that exact commit and stored with it.
- Fit with our design (two options). (a) Batch: run a language server through SolidLSP or multilspy over the git mirror at index time to confirm or reject Graphify's INFERRED edges and promote confirmed ones to a new "RESOLVED" tag. (b) Live: expose `definition` / `references` as agent tools. Risk for (a): one more per-language toolchain to install and keep working, cold-start and memory cost on large repositories, and silent incompleteness (jedi-class servers miss references). Risk for (b): the independent study suggests agents will mostly not call it and it can cost more tokens than grep.
- Serena's GPL-3.0 licence matters if its code is embedded in our service; SolidLSP alone is MIT. This needs a licence check before adoption.

### Gaps
- I found no measurement of language-server cold-start time or memory on large repositories from a neutral source. One analyst claims minutes to tens of minutes for large Rust, C++, TypeScript or Java projects, but gives it as reasoning, not data — [dev.to analysis](https://dev.to/harrisonsec/agent-retrieval-is-a-cost-curve-problem-why-claude-code-doesnt-use-rag-5c6m)
- I could not verify how Cursor exposes language-server data to its agent.
- Serena's README did not describe its index/caching behaviour, and I did not read its changelog for v2 changes.
- An older package listing showed Serena v0.1.4 (Aug 2025) as MIT; the current licence is GPL. I did not find when or why it changed.
- Per-server build prerequisites (for example a compilation database for clangd) were not verified in this research.

---

## 3. Automatic, incrementally updated code documentation

### Takeaway
RepoAgent has the most precise published change-detection rule (regenerate a function's doc when its source changes or when its set of callers changes), but it is Python-only and looks dormant. The hosted products (DeepWiki, Google Code Wiki) publish almost nothing about how they detect changes, and the only cross-tool quality benchmark (CodeWikiBench, written by a competitor) scores all of them between 47% and 69%, with C/C++ worst.

### Cited Findings

**RepoAgent (OpenBMB)**
- Unit documented: classes and functions are the atomic units, found by AST analysis and attached to a project tree — [RepoAgent paper, Feb 2024 (older)](https://arxiv.org/html/2402.16667v1)
- Method: the Jedi library extracts bidirectional caller/callee relationships into a directed acyclic graph (cycles are ignored); objects are documented in bottom-up topological order so callees are documented first — [RepoAgent paper](https://arxiv.org/html/2402.16667v1)
- Change detection: a Git pre-commit hook; a doc is regenerated when the object's source is modified, when its referrers stop referencing it, or when it gains new references. A change in what the object itself calls does not trigger an update — [RepoAgent paper](https://arxiv.org/html/2402.16667v1)
- Sync with commits: "each git commit will trigger the RepoAgent's hook"; `repoagent diff` previews which docs will change — [RepoAgent README](https://github.com/OpenBMB/RepoAgent)
- Cost: for the greenlet repository (1k to 10k lines), 86,587 prompt tokens and 79,113 completion tokens with gpt-4-0125; generated docs are typically 0.4k to 1k tokens each — [RepoAgent paper](https://arxiv.org/html/2402.16667v1)
- Quality (authors' own human study): preferred over human-written docs in 70% of 150 samples on Transformers and 91% on LlamaIndex — [RepoAgent paper](https://arxiv.org/html/2402.16667v1)
- Stated limits: Python only (depends on Jedi); "AI-generated documentation may need human review"; no standard benchmark for doc quality — [RepoAgent paper](https://arxiv.org/html/2402.16667v1)
- Licence Apache-2.0; 1.1k stars; 239 commits; no tagged releases shown; README default model is still gpt-3.5-turbo — [RepoAgent README](https://github.com/OpenBMB/RepoAgent)

**DeepWiki (Cognition / Devin)**
- What it produces: wikis with architecture diagrams, source links and summaries, generated automatically when repositories are connected; a free public version covers public GitHub repositories — [Devin docs: DeepWiki](https://docs.devin.ai/work-with-devin/deepwiki.md)
- Unit: pages planned by "cluster-based planning" by default; a `.devin/wiki.json` file replaces that planning with an explicit page list (`title`, `purpose`, optional `parent` and `page_notes`) plus `repo_notes` — [Devin docs: DeepWiki](https://docs.devin.ai/work-with-devin/deepwiki.md)
- Limits: at most 30 pages (80 for enterprise), 100 notes, 10,000 characters per note — [Devin docs: DeepWiki](https://docs.devin.ai/work-with-devin/deepwiki.md)
- Cost: low effort is free; medium is about 5 to 10 ACUs per wiki; high is about 20 to 40 ACUs per wiki; enterprise organisations always run at low effort — [Devin docs: DeepWiki](https://docs.devin.ai/work-with-devin/deepwiki.md)
- Refresh: the docs describe committing `wiki.json` and then "regenerate your wiki"; no automatic refresh schedule or change-detection method is documented — [Devin docs: DeepWiki](https://docs.devin.ai/work-with-devin/deepwiki.md)

**deepwiki-open (AsyncFuncAI)**
- Open-source reimplementation ("my own implementation attempt of DeepWiki"); documents a whole repository from GitHub, GitLab or Bitbucket; MIT; 18.5k stars; 214 open issues; no tagged releases shown; the README does not describe incremental updates — [deepwiki-open README](https://github.com/AsyncFuncAI/deepwiki-open)

**Google Code Wiki**
- Launched in public preview on 13 Nov 2025 (older); "scans the full codebase and regenerates the documentation after each change"; sections and chat answers link to code files, classes and functions; generates architecture, class and sequence diagrams; a Gemini chat uses the wiki as its knowledge base — [Google Developers Blog](https://developers.googleblog.com/en/introducing-code-wiki-accelerating-your-code-understanding/)
- Availability at launch: public repositories only; a Gemini CLI extension for private repositories was "coming soon" with a waitlist; no pricing; no detail on unit of documentation or how changes are detected — [Google Developers Blog](https://developers.googleblog.com/en/introducing-code-wiki-accelerating-your-code-understanding/)
- Reported accuracy problems (independent press, Nov 2025): the chat denied PostgreSQL support for an ASP.NET Core cache that Microsoft's docs say exists; a Vue reviewer called the output an "educated guess" about a fifth the length of the code; it did not flag that the vuejs/vue repository reached end of life two years earlier; the site carries the disclaimer "Gemini can make mistakes, so double-check it" — [The Register](https://www.theregister.com/2025/11/17/google_previews_code_wiki/)
- A commenter concern recorded in the same article: docs that change completely from day to day waste readers' time — [The Register](https://www.theregister.com/2025/11/17/google_previews_code_wiki/)

**CodeWiki (FSoft AI4Code) and CodeWikiBench**
- Method: tree-sitter builds a dependency graph (calls, inheritance, attribute access, imports collapsed into one `depends_on` relation); the repository is recursively partitioned into a module tree; an agent documents each leaf module and may delegate sub-modules (depth capped at 3); parent pages are synthesised from child pages — [CodeWiki paper v5](https://arxiv.org/html/2510.24428v5)
- Unit: one Markdown page per module in the tree; languages: Python, Java, JavaScript, TypeScript, C, C++, C# — [CodeWiki paper v5](https://arxiv.org/html/2510.24428v5)
- Benchmark results (authors' own benchmark; rubric derived from each project's official docs; LLM judges; 7 repos, 86K to 1.4M lines): CodeWiki 68.79 average, DeepWiki 64.06, deepwiki-open 50.05, OpenDeepWiki 47.13 — [CodeWiki paper v5](https://arxiv.org/html/2510.24428v5)
- Weak spot: on C and C++ CodeWiki scored 53.24 against DeepWiki's 56.39; on electron (C++) both were under 45 — [CodeWiki paper v5](https://arxiv.org/html/2510.24428v5)
- Caveats stated by the authors: rubrics not fully human-verified; LLM judging may be biased; the human pilot had 3 participants; incremental, version-aware documentation is listed as future work — [CodeWiki paper v5](https://arxiv.org/html/2510.24428v5)

**Accuracy evidence that applies to all LLM-written docs**
- Older (2024) study, snippet only: GPT-4 produced statements that incorrectly describe the program's intent or behaviour in about one fifth of 540 manually inspected generated comments — [arXiv 2406.14836](https://arxiv.org/html/2406.14836v1)
- DocAgent (Meta, 2025, older; snippet only): checks "truthfulness" by verifying that code entities named in a doc exist in the repository dependency graph; reported existence ratios of 95.74% and 88.17% for two model configurations — [DocAgent paper](https://arxiv.org/html/2504.08725v2)

### Inferences
- Our plan ("regenerate an article only when its source files change") is coarser than RepoAgent's rule in one direction and narrower in another: it misses the case where an article's description of "who calls this module" goes stale because a caller elsewhere changed. RepoAgent's rule (source changed, or the set of referrers changed) could be applied at community level using Graphify's graph. Risk: it depends on edge accuracy, so wrong INFERRED edges would cause both missed and spurious regenerations.
- DocAgent's entity-existence check is a cheap, deterministic guard we could run on every generated article: every symbol and `file:line@commit` the article cites must resolve in the graph and the git mirror. It catches invented names, not wrong descriptions of behaviour.
- DeepWiki's `wiki.json` shows a useful control: a human-authored page list and notes that override automatic clustering. That would let owners correct a bad Graphify community split. Risk: it becomes one more file that can go stale.
- CodeWiki's top-down module tree is an alternative to "one article per graph community". Risk: its published weakness on C/C++ and the fact that its 69% score is against its own rubric.
- Full regeneration after every change (Google's stated approach) is the opposite of our hash-gated plan. The Register's commenter concern (docs churning daily) is an argument for our approach, and for diffing regenerated articles before replacing them.

### Gaps
- No vendor documents how DeepWiki or Code Wiki detect changes, or their per-repository cost at scale.
- I could not verify whether Google's Gemini CLI extension for private repositories has shipped as of December 2026, or Code Wiki's current pricing.
- I found no independent study of DeepWiki or Code Wiki error rates; the only numbers are CodeWikiBench (written by the CodeWiki authors) and press anecdotes.
- A third-party directory flagged RepoAgent as inactive; I could not see commit dates on its GitHub page to confirm.
- A 2026 line of work argues LLM-as-judge doc evaluation is unreliable and proposes question-answering-based scoring; I saw this only in a search snippet and could not attribute it to a specific paper.

---

## 4. Agentic search (grep and file reads in a loop) versus embedding-index retrieval

### Takeaway
The makers split into two camps: Anthropic, OpenAI Codex and Aider ship no embedding index; Cursor, Augment and Sourcegraph keep a semantic index alongside grep; Cognition/Windsurf trained a fast model to do the grep loop. Every "which is better" number comes from a vendor with a stake, and the few public measurements agree only on this: adding semantic search raises precision or cuts tokens, grep is still needed, and results vary by task and model.

### Cited Findings

**Anthropic (Claude Code)**
- Stated design (vendor, May 2026): Claude Code "operates locally on the developer's machine and doesn't require a codebase index to be built, maintained, or uploaded to a server"; the stated reason is that "embedding pipelines can't keep up with active engineering teams"; "Each developer's instance works from the live codebase" — [Claude blog, May 2026](https://claude.com/blog/how-claude-code-works-in-large-codebases-best-practices-and-where-to-start)
- Stated limit: "If you ask it to find all instances of a vague pattern across a billion-line codebase, you'll hit context-window limits before the work begins"; grep for common names can return thousands of matches — [Claude blog, May 2026](https://claude.com/blog/how-claude-code-works-in-large-codebases-best-practices-and-where-to-start)
- Mitigations Anthropic recommends: layered CLAUDE.md files, read-only exploration subagents, deny rules for generated files, a lightweight codebase map, and LSP so Claude "searches by symbol, not by string" — [Claude blog, May 2026](https://claude.com/blog/how-claude-code-works-in-large-codebases-best-practices-and-where-to-start)
- Search tool: Grep is built on ripgrep and respects `.gitignore` — [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference.md)
- Secondary reports say early Claude Code used a local vector database and that its creator said agentic search "outperformed" it, judged by "some internal benchmarks" and "mostly vibes"; I could not verify the original wording, and no evaluation was published — [OfficeChai report](https://officechai.com/ai/claude-researcher-explains-how-agentic-search-performed-better-than-rag-for-code-generation/)

**Cursor**
- Vendor (Nov 2025, older): adding semantic search to grep raised answer accuracy by 12.5% on average (6.5% to 23.5% by model) on Cursor's own "Cursor Context Bench"; in an online A/B test, code retention rose 0.3% overall and 2.6% on codebases with 1,000+ files; without semantic search there were 2.2% more dissatisfied follow-up requests — [Cursor blog: semantic search](https://cursor.com/blog/semsearch)
- Cursor trains its own embedding model on agent session traces, using an LLM to rank which content would have helped at each step; it says grep and semantic search together give the best outcomes — [Cursor blog: semantic search](https://cursor.com/blog/semsearch)
- Keeping the index fresh (vendor, Jan 2026): a Merkle tree of file hashes finds changed files; changed files are split into syntactic chunks; embeddings are cached by chunk content so unchanged chunks are not recomputed — [Cursor blog: secure indexing](https://cursor.com/blog/secure-codebase-indexing)
- Reusing a teammate's index (clones average 92% similarity) cut time-to-first-query from 7.87 s to 525 ms at the median and from 4.03 hours to 21 s at the 99th percentile; semantic search is unavailable until indexing is 80% complete — [Cursor blog: secure indexing](https://cursor.com/blog/secure-codebase-indexing)

**Cognition (Windsurf, Devin)**
- Vendor (Oct 2025, older): embedding search is fast but "can be inaccurate for complex queries" and "can even be counterproductive, as the agent can give too much weight to irrelevant information"; agentic search is flexible but slow and makes the agent read tens of thousands of irrelevant tokens — [Cognition blog: SWE-grep](https://cognition.com/blog/swe-grep)
- "our agent trajectories were often spending >60% of their first turn just retrieving context" — [Cognition blog: SWE-grep](https://cognition.com/blog/swe-grep)
- Their answer: SWE-grep and SWE-grep-mini, models trained with reinforcement learning to issue up to 8 parallel grep/read/glob calls per turn for at most 4 turns; reported speeds over 650 and over 2,800 tokens per second; evaluated on an internal dataset that cannot be reproduced; the authors call the comparison "not meant to be an extremely rigorous benchmark" — [Cognition blog: SWE-grep](https://cognition.com/blog/swe-grep)

**Sourcegraph (Cody, Amp)**
- Cody's current docs describe agentic context fetching, on by default, which "uses LLM reflection and basic tool use steps to gather and refine context" — [Sourcegraph docs](https://sourcegraph.com/docs/cody/capabilities/agentic-context-fetching)
- Sourcegraph's MCP server offers "Keyword and semantic search, navigation, commit history, diffs, and ownership" across indexed repositories — [Sourcegraph MCP](https://sourcegraph.com/mcp)
- Amp has a "Librarian" subagent for searching remote codebases (public GitHub and connected private repositories); Amp's docs do not state whether it uses embeddings — [Amp news: Librarian](https://ampcode.com/news/librarian)

**Aider and OpenAI Codex**
- Aider "does not use RAG, vector search, tools"; it relies on the repo map (older, 2024) — [Aider SWE-bench Lite post](https://aider.chat/2024/05/22/swe-bench-lite.html)
- Codex CLI: I found no official OpenAI statement of rationale. Third-party analysis says it has no embeddings or vector store and searches through a generic shell tool running `rg`; a user feature request for a local semantic index exists — [third-party analysis](https://sugarforever.github.io/understanding-fantastic-coding-agents/chapters/file-search/); [openai/codex issue 5181](https://github.com/openai/codex/issues/5181)

**Augment Code**
- Vendor (Feb 2026): its Auggie CLI scored 51.80% on 731 SWE-bench Pro problems in a self-run comparison against Cursor, Claude Code and Codex, attributing the gap to retrieval; its Context Engine became available as an MCP server on 6 Feb 2026 — [Augment blog](https://augmentcode.com/blog/auggie-tops-swe-bench-pro); [Augment changelog](https://www.augmentcode.com/changelog/context-engine-mcp-in-ga)

**OpenCode**
- Its docs take a cautious line on always-on semantic tooling: language servers "aren't always a net positive" — [OpenCode LSP docs](https://opencode.ai/docs/lsp/)

**Measured comparisons that are at least partly public**
- turbopuffer engineer (vendor of a vector store, but using the public ContextBench, 50 tasks, 2026): stock Claude Code had 65% file precision; with 50-line windowed reads plus semantic search (tree-sitter chunks, voyage-code-3) it reached 87%; stock Claude Code had the highest file recall, and adding semantic search sometimes lowered recall; part of the precision gain came from windowed reads, not semantic search — [AI Engineer Europe 2026 talk](https://ai.engineer/talks/zKk7sDMGDEQ-benchmarking-semantic-code-retrieval-on-claude)
- Same talk's conclusion: semantic search suits tasks where related code uses different keywords; grep suits import tracing and known identifiers; Claude Code "is oriented toward grep, and adding a tool does not automatically provide a reliable policy for using it" — [AI Engineer Europe 2026 talk](https://ai.engineer/talks/zKk7sDMGDEQ-benchmarking-semantic-code-retrieval-on-claude)
- Academic (Oct 2026): small (<2B parameter) localisation agents using a local late-interaction semantic search tool beat the same agents using grep on localisation accuracy, with 44.1% lower latency on CPU and 29.1% fewer tokens, on tasks from SWE-bench Lite and Multi-SWE-bench Flash — [Lasbordes et al., arXiv 2610.05099](https://arxiv.org/abs/2610.05099)
- Academic (Feb 2026): on ContextBench, Agentless (described as embedding-based retrieval) had the lowest Pass@1 of five agents with GPT-5 (0.452 against 0.472 to 0.512), but the agents differ in more than retrieval — [ContextBench paper](https://arxiv.org/html/2602.05892)
- Independent, preliminary: models default to grep even when a semantic tool is available (0% to 6% use on localisation) — [Xu, arXiv 2608.13568](https://arxiv.org/abs/2608.13568)

### Inferences
- The vendors' reasons line up with their architecture. Anthropic's main argument against an index is staleness on a developer's live working copy. Our knowledge base is a server-side mirror keyed by commit, so that argument is weaker for us: an index entry tagged with a commit is never "wrong", only "not the newest".
- The arguments that do transfer to us are cost and complexity (an embedding pipeline to operate) and the observation that agents under-use tools they were not trained on. If we add a semantic tool, the `search` tool should route internally (lexical plus semantic behind one interface) instead of offering the agent two tools to choose between.
- Fit with our design: our `search` / `read_source` / `graph` tools already are agentic search over a mirror. The known weakness "search is keyword-only" matches the case every source agrees semantic search helps: conceptual queries where the code uses different words. Adding a chunk-level embedding index with Cursor-style content-hash caching fits the existing file-hash incremental model. Risk: a second index that must be invalidated in step with the graph and the articles, and embedding results that pull the agent toward plausible but irrelevant code (Cognition's stated failure).
- Cognition's ">60% of first turn" figure and ContextBench's "recall over precision" finding both say the cost of agentic search is wasted reading. Module articles with exact citations are a direct answer to that, provided the citations are correct.

### Gaps
- No neutral, reproducible head-to-head of "grep only" versus "grep plus embeddings" on a frontier agent across many repositories exists in what I found. Cursor's and Augment's numbers are self-run; turbopuffer's covers 50 tasks.
- Anthropic has not published the internal evaluation behind its choice.
- I could not confirm from primary sources how Amp or Codex search internally, or OpenAI's reasons.
- I did not verify Windsurf's current documentation beyond a search snippet describing Fast Context.

---

## 5. Code-specific chunking and embeddings

### Takeaway
Chunking along syntax-tree boundaries gives a measured, modest gain over fixed-size chunks (about +2 to +4 points retrieval recall, +4 to +7 points on completion tasks, under +3 on SWE-bench). Code-tuned embedding models beat general ones, but the size of the gain depends on who measured it: vendors claim 13% to 17%, an independent test found about 0.03 nDCG@10, and a 2026 benchmark shows all embedding models drop sharply on agent-style repository retrieval.

### Cited Findings

**AST chunking: cAST (CMU and Augment Code; EMNLP Findings 2025, older)**
- Method: parse with tree-sitter, recursively split oversized AST nodes, greedily merge small sibling nodes; chunk size measured in non-whitespace characters, maximum 2000; tested on Python, Java, C#, TypeScript — [cAST paper](https://arxiv.org/html/2506.15655v2)
- Retrieval gain over fixed-size line chunks on RepoEval: Recall@5 +1.8 to +4.3 points across three embedding models (for example 83.9 vs 82.1 with CodeSage) — [cAST paper](https://arxiv.org/html/2506.15655v2)
- Generation gain on RepoEval: Pass@1 +4.0 to +6.7 points (for example StarCoder2-7B 73.2 vs 67.6 with CodeSage) — [cAST paper](https://arxiv.org/html/2506.15655v2)
- On SWE-bench Lite the effect is small: Recall@5 about 18% either way (+0.7 to +1.1); Claude 3.7 Sonnet Pass@1 +0.3 to +2.7 points — [cAST paper](https://arxiv.org/html/2506.15655v2)
- Merging matters more than splitting: split-only chunks scored far lower (nDCG 53.5 vs 71.1 with BGE) — [cAST paper](https://arxiv.org/html/2506.15655v2)
- Not uniform: with some embedding models cAST was slightly worse (BGE RepoEval nDCG 71.1 vs 71.3; BGE-large and GIST-large on SWE-bench with Gemini) — [cAST paper](https://arxiv.org/html/2506.15655v2)
- Stated limits: no higher-level context attached to chunks, code files only, static analysis only — [cAST paper](https://arxiv.org/html/2506.15655v2)
- Production use: Cursor splits changed files into syntactic chunks before embedding; turbopuffer's test setup parses with tree-sitter and embeds with voyage-code-3 — [Cursor blog: secure indexing](https://cursor.com/blog/secure-codebase-indexing); [AI Engineer Europe 2026 talk](https://ai.engineer/talks/zKk7sDMGDEQ-benchmarking-semantic-code-retrieval-on-claude)

**Embedding models**
- voyage-code-3 (vendor, Dec 2024, older): claims 13.80% better than OpenAI text-embedding-3-large and 16.81% better than CodeSage-large on Voyage's own suite of 32 datasets; 32K-token context; output dimensions 2048/1024/512/256; int8 and binary quantisation; API only — [Voyage blog](https://blog.voyageai.com/2024/12/04/voyage-code-3/)
- jina-code-embeddings 0.5b and 1.5b (Aug 2025, older): built on Qwen2.5-Coder; in the authors' own table voyage-code-3 still has the highest average (79.23 overall) against jina 1.5b (79.04), jina 0.5b (78.41), gemini-embedding-001 (77.38), jina-embeddings-v4 (74.11) and Qwen3-Embedding-0.6B (73.49) — [jina-code-embeddings paper](https://arxiv.org/html/2508.21290v1)
- nomic-embed-code: 7B parameters, based on Qwen2.5-Coder-7B, Apache-2.0, open weights; on CodeSearchNet (vendor table) it scores 81.7 Python / 80.5 Java / 93.8 Go against voyage-code-3's 80.8 / 80.5 / 93.2 and OpenAI text-embedding-3-large's 70.8 / 72.9 / 87.6 — [nomic-embed-code model card](https://huggingface.co/nomic-ai/nomic-embed-code)
- Qodo-Embed-1 (vendor, Feb 2025, older): 1.5B model with open weights under OpenRAIL++-M, 7B model offered commercially; claims CoIR scores of 68.53 and 71.5 against OpenAI text-embedding-3-large's 65.17 — [Qodo blog](https://www.qodo.ai/blog/qodo-embed-1-code-embedding-code-retrieval/)
- Vendor tables conflict: Nomic's table puts Qodo-Embed-1-7B at 59.9 on CodeSearchNet Python, well below OpenAI's general model at 70.8, the reverse of Qodo's CoIR ordering — [nomic-embed-code model card](https://huggingface.co/nomic-ai/nomic-embed-code); [Qodo blog](https://www.qodo.ai/blog/qodo-embed-1-code-embedding-code-retrieval/)
- Voyage's parent company argues the CoIR benchmark is inflated by a noisily labelled dataset (CoSQA) (snippet only) — [MongoDB blog](https://mongodb.com/company/blog/technical/how-do-we-evaluate-vector-based-code-retrieval)
- 2026 entrants I saw only as self-reported claims: zembed-1 (ZeroEntropy) and EmbeddingGemma 2 — [ZeroEntropy post](https://www.zeroentropy.dev/articles/best-embedding-for-code/); [EmbeddingGemma 2 paper](https://arxiv.org/pdf/2610.37364)
- Cursor does not use an off-the-shelf model: it trains its own on agent traces — [Cursor blog: semantic search](https://cursor.com/blog/semsearch)

**Independent or semi-independent measurements**
- Qdrant (vector-database vendor, not the model's maker; Nov 2026): a code-tuned model (papr-embed-code-1) beat the general Qwen3-Embedding model it was trained from by 0.034 nDCG@10 (4B size) and 0.026 (0.6B size) on code it had not been trained on, and lost 0.016 and 0.003 on prose — [Qdrant blog](https://qdrant.tech/blog/papr-embed-code/)
- Same test: BM25 alone was far below dense search; equal-weight BM25 fusion made every task worse; the authors advise starting without BM25 and adding it at low weight only if users search exact identifiers — [Qdrant blog](https://qdrant.tech/blog/papr-embed-code/)
- Same test: a 1-bit-quantised 4B model (328 bytes per vector) scored higher than an unquantised 0.6B model while using about 12 times less RAM; the 4B model embeds about four times slower — [Qdrant blog](https://qdrant.tech/blog/papr-embed-code/)
- CORE-Bench (EMNLP 2026; 180K+ queries built from code-search tasks and SWE-bench-series instances): representative embedding models show a "sharp drop from traditional code search to code retrieval in agentic coding settings"; simple supervised fine-tuning significantly improves them — [CORE-Bench abstract](https://arxiv.org/abs/2606.11864)

### Inferences
- The cAST result is strongest where the task is "complete this code using similar code elsewhere" and weakest on issue localisation (SWE-bench). Our use (an agent asking where something is implemented) is closer to the second, so expect a small gain from AST chunking alone.
- Since Graphify already parses with tree-sitter, AST chunking is nearly free to add: chunk boundaries can be the same function/class nodes the graph uses, which also gives every chunk a graph node id and a `file:line@commit` range.
- The Qdrant finding on BM25 was measured on text-to-code benchmarks (HumanEval, MBPP, WikiSQL), not on repository search with identifier-heavy queries. It should not be read as "lexical search is unnecessary" for our case; every agent vendor in section 4 keeps grep.
- Fit with our design: embed (a) AST chunks of source and (b) the module articles, keyed by content hash so only changed chunks are re-embedded. This directly addresses "search is keyword-only". Risks: model choice rests on vendor numbers that contradict each other; changing the model later forces a full re-embed; a 7B open model needs a GPU, while API models (Voyage, Gemini) send source code to a third party.
- CORE-Bench implies off-the-shelf scores on classic code-search leaderboards will overstate what we get on agent queries. A small internal evaluation set is needed before choosing a model.

### Gaps
- I did not find a neutral 2026 leaderboard comparing voyage-code-3, Qodo, Nomic, Jina, Gemini and Qwen3 models on repository-level retrieval; CORE-Bench may contain one, but I read only its abstract.
- I could not confirm current prices for any embedding API, the licence of the jina-code-embeddings weights, or whether a successor to voyage-code-3 exists.
- No source measured AST chunking against fixed-size chunking with a 2026 frontier agent in the loop.

---

## 6. Static-analysis graphs for precise call and data-flow facts

### Takeaway
None of these is realistic as a general-purpose layer across many languages for a small team. Joern is the only actively released tool that builds a call and data-flow graph without a working build; CodeQL is blocked by its licence for private code; GitHub's stack graphs is archived; Glean and Kythe are heavy infrastructure built for monorepo owners.

### Cited Findings

**CodeQL (GitHub)**
- Build requirement: a `none` build mode creates the database from source without compiling; it is supported for all interpreted languages and for C/C++, C#, Java and Rust; Kotlin is not analysed in that mode — [GitHub docs: build options](https://docs.github.com/en/code-security/reference/code-scanning/codeql/codeql-build-options-and-steps-for-compiled-languages)
- Accuracy trade-off stated by GitHub: "Creating a CodeQL database without a build may produce less accurate results than using autobuild or manual build steps" — [GitHub docs: build options](https://docs.github.com/en/code-security/reference/code-scanning/codeql/codeql-build-options-and-steps-for-compiled-languages)
- Licence: free analysis rights apply only to codebases released under an OSI-approved licence; automated analysis and CI use on other code requires a paid GitHub Advanced Security licence — [CodeQL licence terms](https://securitylab.github.com/tools/codeql/license)
- Current docs wording: the CLI is free on public repositories on GitHub.com and available on private repositories for customers with a GitHub Code Security licence — [GitHub docs: CodeQL CLI](https://docs.github.com/en/code-security/codeql-cli/about-the-codeql-cli)

**Joern (code property graph)**
- How it works: builds code property graphs from "fuzzy" parsing and stores them in an in-memory graph database; it can import code "even if a working build environment cannot be supplied or parts of the code are missing" — [Joern docs](https://docs.joern.io/)
- Languages in the official table: C/C++, Java, JavaScript, Python, x86/x64 binaries, with further frontends in the repository (for example TypeScript via jssrc2cpg, Jimple) — [Joern docs](https://docs.joern.io/); [Joern README](https://raw.githubusercontent.com/joernio/joern/master/README.md)
- Maintenance: latest release v4.0.697 on 2 Dec 2026; releases are near-daily and automated — [Joern releases](https://github.com/joernio/joern/releases)
- Agent integration: a third-party MCP server (codebadger) wraps Joern and lists Go, Kotlin, C#, PHP, Ruby and Swift among supported languages — [codebadger](https://github.com/Lekssays/codebadger)

**Stack graphs (GitHub)**
- Status: "This repository was archived by the owner on Sep 9, 2025. It is now read-only"; the README says it "is no longer supported or updated by GitHub"; dual MIT/Apache-2.0 — [github/stack-graphs](https://github.com/github/stack-graphs)

**Glean (Meta)**
- What it is: a "System for collecting, deriving and working with facts about source code", queried with its own Angle language; BSD licence; 1.4k stars; no tagged releases — [Glean README](https://github.com/facebookincubator/Glean)
- Languages: native indexers for C/C++, Hack, Haskell, JavaScript/Flow, Python; others (Rust, Go, TypeScript, Java, .NET) through SCIP or LSIF; several of Meta's own indexers are not open-sourced — [Glean README](https://github.com/facebookincubator/Glean)
- Incremental indexing (older, Dec 2024): the goal is cost proportional to the change, but "it isn't possible to achieve O(changes) for many programming languages"; Glean stacks a new database over the old one and hides facts from changed files — [Meta engineering blog](https://engineering.fb.com/2024/12/19/developer-tools/glean-open-source-code-indexing/)

**Kythe (Google)**
- Maintenance: latest release v0.0.76 (16 July, year inferred as 2026 from the page); about 7 releases in 2025 and 2 in 2026; release notes reference C++, Go, Java, TypeScript, Protobuf and Rust tooling — [Kythe releases](https://github.com/kythe/kythe/releases)
- Staffing: a Wikipedia entry reports the US-based Kythe team was laid off in April 2024 and replaced by a maintenance team (snippet only) — [Wikipedia: Google Kythe](https://www.wikipedia.org/wiki/Google_Kythe)

### Inferences
- "Precise" in these tools comes from per-language front ends, and each front end is a separate thing to install, feed and debug. Across "many languages" the operating cost scales with the number of languages, not with the amount of code.
- Joern is the one candidate worth a spike: no build needed, permissive enough to run on private code as far as I could see, very active, and it yields call-graph and data-flow edges that could verify or replace Graphify's INFERRED call edges for C/C++, Java, JavaScript/TypeScript and Python. Risks: the graph lives in memory (no neutral sizing data found), fuzzy parsing is itself approximate when code is missing, and it is a JVM/Scala toolchain that sits outside our Python stack.
- CodeQL would give the best data-flow facts but its licence rules it out for private repositories unless the organisation already pays for GitHub Code Security.
- Stack graphs should be removed from consideration. Glean and Kythe make sense only if we already produced SCIP indexes (already researched) and needed a fact store at monorepo scale, which is not the stated need.
- Section 2's language servers cover the "exact definition and reference" need with far less machinery than any tool here; these tools add data-flow, which our stated design does not yet require.

### Gaps
- No neutral figures for Joern memory or build time on large repositories were found.
- Joern's licence was not confirmed from a primary source in this research.
- I did not find 2026 primary-source confirmation of Kythe's staffing or roadmap, nor of Glean's build requirements and platform support.
- I found no report of any of these tools being used as the general retrieval layer of a shipping coding agent.

---

## 7. Benchmarks of repository-level understanding and code retrieval

### Takeaway
The benchmarks agree on three things: single-shot retrieval (BM25 or embeddings) finds the right files well under half the time on real issues; agents that search iteratively do better but over-read, favouring recall over precision; and more elaborate agent scaffolding has not clearly beaten a simple loop. None of them tests a pre-built knowledge base of articles plus graph, so our design's central bet is unmeasured.

### Cited Findings
- SWE-bench (2023, older): the original baseline used BM25 to choose files; BM25 returned a superset of the files edited in the gold patch in roughly 40% of instances at a 27,000-token limit (snippet only) — [SWE-bench paper](https://arxiv.org/pdf/2310.06770)
- cAST's SWE-bench Lite runs (2025, older) show embedding retrieval of chunks reaching only about 17% to 18% Recall@5 — [cAST paper](https://arxiv.org/html/2506.15655v2)
- ContextBench (Feb 2026): 1,136 tasks from 66 repositories in 8 languages, drawn from SWE-bench Verified, Multi-SWE-bench, SWE-PolyBench and SWE-bench Pro, each with expert-annotated gold context (4,548 files, 23,116 blocks, 522,115 lines); scores recall and precision at file, block and line level — [ContextBench paper](https://arxiv.org/html/2602.05892)
- ContextBench findings: more complex scaffolds did not consistently beat the simple mini-SWE-agent baseline on context metrics; models broaden context to raise recall, which lowers precision; higher gold-context recall correlates with higher Pass@1; a share of retrieved gold context is never used in the final patch ("usage drop" 0.179 for GPT-5 to 0.435 for Devstral 2) — [ContextBench paper](https://arxiv.org/html/2602.05892)
- ContextBench Pass@1 with GPT-5: mini-SWE-agent 0.472, Agentless 0.452, SWE-agent 0.490, OpenHands 0.490, Prometheus 0.512; with mini-SWE-agent, Claude Sonnet 4.5 reached 0.530 — [ContextBench paper](https://arxiv.org/html/2602.05892)
- CodeRAG-Bench (2024, older; NAACL Findings 2025): 9k tasks and 25M retrieval documents; models benefit significantly when given the canonical documents, but "current retrieval models face challenges in selecting useful documents, particularly for open-domain and repository-level tasks", and repository-level gains were limited — [CodeRAG-Bench](https://arxiv.org/abs/2406.14497)
- RepoQA (June 2024, older): 500 "find the function matching this description" tasks over 50 repositories in 5 languages with 16K tokens of code in context; 33 models tested; the best three averaged 90.6%; most models scored higher with comments removed (gpt-4-turbo 76.4% to 92.6%), Gemini models were the exception — [RepoQA paper](https://arxiv.org/html/2406.06025v1)
- LongCodeU (2025, older) argues RepoQA alone is insufficient to evaluate long code understanding (snippet only) — [LongCodeU paper](https://arxiv.org/pdf/2503.04359)
- CORE-Bench (EMNLP 2026): embedding models drop sharply when moved from classic code search to agent-style repository retrieval with in-repository distractors — [CORE-Bench abstract](https://arxiv.org/abs/2606.11864)
- Localisation benchmarks (2026, snippet only): BM25 reached Recall@5 of 55.7 on LocBench and 35.3 on MuLocBench against 76.6 and 42.0 for the Agentless pipeline — [LARGER paper](https://arxiv.org/pdf/2605.16352)
- Semantic search inside small agents beat grep inside the same agents on SWE-bench Lite and Multi-SWE-bench Flash localisation, with fewer tokens (Oct 2026) — [Lasbordes et al., arXiv 2610.05099](https://arxiv.org/abs/2610.05099)
- Vendor-only benchmarks that cannot be reproduced: Cursor Context Bench and Cognition CodeSearch Eval — [Cursor blog: semantic search](https://cursor.com/blog/semsearch); [Cognition blog: SWE-grep](https://cognition.com/blog/swe-grep)
- Documentation quality: CodeWikiBench is the only cross-tool benchmark found, and it is rubric-plus-LLM-judge, authored by one of the competitors — [CodeWiki paper v5](https://arxiv.org/html/2510.24428v5)

### Inferences
- Which context strategy works, as far as the evidence goes: iterative search by a capable model beats single-shot retrieval; adding a semantic channel improves precision or cost; structure (graphs, repo maps) helped in authors' own 2024 to 2025 experiments on weaker models; scaffold complexity has shown little benefit with 2026 models.
- ContextBench's precision problem (agents over-read) is the measurable benefit our module articles could deliver: a correct article should raise precision by pointing the agent to exact lines. The same benchmark's "recall predicts success" finding is the risk: an article that omits or mis-cites a relevant file lowers recall and the agent may trust it and stop searching.
- Fit with our design: ContextBench's method (gold files, blocks and lines; recall and precision; usage drop) is directly reusable as an acceptance test. Run an agent on a sample of tasks with (a) grep and read only, (b) plus graph, (c) plus articles, (d) plus embeddings, and compare context precision and recall. Without this we cannot tell whether the articles and the INFERRED edges help or hurt. Risk: its tasks are bug fixes on open-source repositories that models may have memorised, so absolute numbers will flatter every configuration.
- RepoQA's result (about 90% at 16K tokens) says that once the right code is in context, current models understand it; the hard part is getting it there. That supports spending effort on retrieval accuracy over richer summaries.

### Gaps
- No benchmark found evaluates LLM-written wiki articles or a persistent code graph as the agent's retrieval source, on any model.
- I did not find a benchmark of knowledge freshness (how answer quality decays as the index or docs lag behind commits).
- ContextBench's per-metric recall and precision table was garbled in extraction; only Pass@1 values are reported above with confidence.
- Several figures in this section (SWE-bench BM25 40%, LocBench/MuLocBench, LongCodeU) came from search snippets and should be checked against the papers before being quoted in a final report.
