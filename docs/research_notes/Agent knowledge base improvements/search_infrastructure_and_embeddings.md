# Search infrastructure and embedding choices for an AI-agent knowledge base (state as of early December 2026)

Reading notes for the report writer:

- "Vendor" means the number was measured or published by the party that sells or maintains the product. "Independent" means a third party ran it. Several "independent" sources are single-author blog benchmarks on one machine; they are labelled as such.
- "(search summary only)" means the fact came from a search-result summary and the page itself was not opened in this session. Treat those as leads, not confirmed facts.
- Anything dated before 2026 is marked "older".
- Each item ends with a "Design fit / risk" line for the planned design (one PostgreSQL holding facts, relationships, full-text search and pgvector vectors; several isolated projects; tens of thousands to a few million chunks; Hinglish queries against English documents and code).

---

## 1. pgvector today, pgvectorscale, VectorChord, and independent benchmarks against dedicated engines

### Takeaway
At tens of thousands to a few million chunks, plain pgvector with HNSW (ideally on `halfvec`) is inside the range where independent tests show single-digit-millisecond p95 latency at about 0.9 recall, so a single PostgreSQL is a sound base. The documented risks are operational, not capacity: slow and memory-hungry HNSW builds, filtered-search recall, slow vacuum, and a run of index-safety bug fixes during 2026.

### Cited Findings

**pgvector: version, maturity, licence**
- Latest released version is 0.8.7, dated 2026-10-01; 0.9.0 is listed as unreleased (adds async I/O, faster distance functions, drops Postgres 13 and 14). — [pgvector CHANGELOG](https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md)
- 2026 releases were mostly safety fixes: 0.8.2 (2026-02-25) fixed a buffer overflow in parallel HNSW builds; 0.8.3 (2026-06-17) fixed "possible HNSW index corruption during vacuuming"; 0.8.4 (2026-06-30) fixed an HNSW "graph not repaired" error and IVFFlat builds exceeding `maintenance_work_mem`; 0.8.6 and 0.8.7 fixed buffer overflows in IVFFlat builds. — [pgvector CHANGELOG](https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md)
- Iterative index scans were added in 0.8.0 (2024-10-30, older); `halfvec`, `sparsevec`, `bit` indexing and `binary_quantize` in 0.7.0 (2024-04-29, older). — [pgvector CHANGELOG](https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md)
- Licence is listed as PostgreSQL licence; 23,662 GitHub stars and last push 2026-11-12 (data pulled 2026-11-13); offered by nearly every managed Postgres provider. — [pistack.xyz, 2026-11-13](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)

**pgvector: index types and limits**
- HNSW defaults: `m` = 16, `ef_construction` = 64, `hnsw.ef_search` = 40. It can be created on an empty table (no training step). IVFFlat needs data first; `lists` guidance is rows/1000 up to 1M rows and sqrt(rows) above; `ivfflat.probes` default 1. — [pgvector README](https://github.com/pgvector/pgvector)
- Index dimension limits: `vector` up to 2,000 dimensions for HNSW/IVFFlat; `halfvec` up to 4,000; `bit` up to 64,000; `sparsevec` up to 1,000 non-zero elements (HNSW only). Storage allows up to 16,000 dimensions. — [pgvector README](https://github.com/pgvector/pgvector)
- A non-partitioned table has a default limit of 32 TB; replication and point-in-time recovery work through the write-ahead log. — [pgvector README](https://github.com/pgvector/pgvector)

**pgvector: halfvec and binary quantisation (measured, older, by a pgvector contributor)**
- `halfvec` versus `vector`, HNSW, 1M vectors at 1536 dimensions (dbpedia-openai), `ef_construction` = 256: index 7,734 MB to 3,867 MB, build 377 s to 163 s, recall at `ef_search` 40 unchanged at 96.8%, QPS 567 to 578. Test machine was a 64-vCPU r7gd.16xlarge. Dated April 2024 (older). — [Jonathan Katz blog](https://jkatz05.com/post/postgres/pgvector-scalar-binary-quantization/)
- Binary quantisation on the same 1536-dimension set: index 473 MB (16x smaller). Recall without re-ranking 60 to 69%; with re-ranking on original vectors 91.6% at `ef_search` 40 and 99.0% at 200. — [Jonathan Katz blog](https://jkatz05.com/post/postgres/pgvector-scalar-binary-quantization/)
- Binary quantisation failure mode: on lower-dimension sets it collapsed (sift-128 about 2.5% recall; gist-960 0.00% even with re-ranking). The author attributes this to lack of bit diversity. — [Jonathan Katz blog](https://jkatz05.com/post/postgres/pgvector-scalar-binary-quantization/)

**pgvector: filtering and iterative scans**
- Approximate indexes apply filters after the index scan. README example: with a 10% match rate and `ef_search` 40, only about 4 rows match on average. — [pgvector README](https://github.com/pgvector/pgvector)
- Iterative scans: `hnsw.iterative_scan` = `strict_order` or `relaxed_order`; `hnsw.max_scan_tuples` default 20,000; `hnsw.scan_mem_multiplier` default 1; `ivfflat.iterative_scan` with `ivfflat.max_probes`. — [pgvector README](https://github.com/pgvector/pgvector)
- Recommended filter strategies: B-tree index on the filter column for exact search when few rows match; partial indexes for a few distinct values; partitioning for many distinct values. — [pgvector README](https://github.com/pgvector/pgvector)
- "Fewer results than LIMIT" has three listed causes: `ef_search`, dead tuples, and filters. NULL vectors (and zero vectors for cosine) are not indexed. HNSW vacuuming can be slow; the README suggests `REINDEX CONCURRENTLY` first. — [pgvector README](https://github.com/pgvector/pgvector)

**pgvector: build time and memory**
- Builds are much faster when the graph fits in `maintenance_work_mem`; Postgres logs a notice when it no longer fits. Parallel build uses `max_parallel_maintenance_workers` (default 2). In Docker, `--shm-size` must be at least `maintenance_work_mem`. — [pgvector README](https://github.com/pgvector/pgvector)
- A build that spills past `maintenance_work_mem` "can turn a 30-minute build into about 6 hours" (blog claim, not a measured benchmark). — [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)
- Independent, September 2026, 1.18M vectors at 100 dimensions on 8 vCPU / 16 GB: pgvector HNSW build 617 s (COPY 45 s), peak RAM 2,765 MiB, 2.2 GiB on disk. — [computingforgeeks](https://computingforgeeks.com/qdrant-weaviate-milvus-pgvector/)
- MariaDB Foundation test, March 2026, 1M vectors at 1536 dimensions on an old Xeon without AVX-512: pgvector index build took 2.5 to 3 hours. — [MariaDB Foundation](https://mariadb.org/big-vector-search-benchmark-10-databases-comparison/)
- Practitioner critique (published October 2025, updated July 2026): HNSW builds on "a few million vectors can consume 10+ GB of RAM" on the production database and can run for hours; Postgres has no good way to throttle index builds; HNSW inserts cause lock contention under heavy write load. The article does not discuss iterative scans. — [Alex Jacobs, "The case against pgvector"](https://alex-jacobs.com/posts/the-case-against-pgvector/)

**Benchmarks against dedicated engines**
- Independent single-box test (September 2026; glove-100-angular, 1.18M vectors, HNSW m=16 / ef_construction=200; PostgreSQL 17 + pgvector, Qdrant 1.19, Weaviate 1.27, Milvus 2.5). p95 latency at recall@10 of about 0.90: Milvus and Weaviate about 3 ms, Qdrant 5.3 ms, pgvector 6.3 ms. Time to a queryable index: Milvus 4.8 min, Qdrant about 6 min, Weaviate about 7 min, pgvector about 11 min. Peak RAM: Qdrant 937 MiB, pgvector 2,765 MiB, Weaviate 3,689 MiB, Milvus 4,195 MiB. Caveats: single sequential client, no filtering, 100-dimension vectors. — [computingforgeeks](https://computingforgeeks.com/qdrant-weaviate-milvus-pgvector/)
- MariaDB Foundation run of ann-benchmarks (2026-03-11, dbpedia-openai 1M x 1536). QPS at about 94% recall: MariaDB and RediSearch 850 to 1,000; Weaviate, pgvectorscale and pgvecto.rs 470 to 570; pgvector about 250; OpenSearch, Qdrant and Milvus 90 to 150. Caveats: MariaDB is itself a vendor; several competitor versions were old (Qdrant 1.5.1, OpenSearch 2.6.0, Weaviate 1.19 beta); Elasticsearch was not tested. — [MariaDB Foundation](https://mariadb.org/big-vector-search-benchmark-10-databases-comparison/)
- Vendor (Tiger Data, April 2025, older): 50M Cohere vectors at 768 dimensions on r6id.4xlarge (16 vCPU, 128 GB). Postgres with pgvector 0.6.1 + pgvectorscale 0.7.0 gave 471.57 QPS versus Qdrant 1.13.4 at 41.47 QPS at 99% recall. Qdrant had better tail latency (p99 38.71 ms versus 74.60 ms) and built its index in about 3.3 hours versus about 11.1 hours for the then single-threaded pgvectorscale build. The authors state they may not have found Qdrant's best configuration. — [Tiger Data blog](https://www.tigerdata.com/blog/pgvector-vs-qdrant)
- VectorDBBench is maintained and sponsored by Zilliz (the company behind Milvus), so its leaderboard is not vendor-neutral. — [VectorDBBench repository](https://github.com/zilliztech/VectorDBBench)
- A seven-engine comparison updated July 2026 reports the engines roughly tie on retrieval accuracy with pgvector at the low end of nDCG@10 (search summary only). — [AIMultiple](https://aimultiple.com/open-source-vector-databases)

**pgvectorscale (StreamingDiskANN)**
- How it works: a `diskann` index access method inspired by Microsoft DiskANN, written in Rust (PGRX), with Statistical Binary Quantization (default 2 bits per dimension below 900 dimensions, 1 otherwise) and query-time rescoring (`diskann.query_rescore` default 50). — [pgvectorscale README](https://github.com/timescale/pgvectorscale)
- Filtering: label-based filtered DiskANN using a `SMALLINT[]` column and the `&&` operator; label values limited to the smallint range; parallel builds do not support labels; any other WHERE clause is post-filtered. — [pgvectorscale README](https://github.com/timescale/pgvectorscale)
- Licence: PostgreSQL licence. The README describes the project as early-stage. Index creation on UNLOGGED tables fails. Results use relaxed ordering. — [pgvectorscale README](https://github.com/timescale/pgvectorscale)
- Releases: 0.9.1 is the latest (dated "04 Sep"; the page shows no year); it is a security-hardening release after which some older indexes must be dropped and recreated. 0.9.0 ("04 Nov") added PG18 support and concurrent index build. 0.7.1 fixed "poor recall with label filters". 0.8.0 fixed crashes on concurrent inserts. — [pgvectorscale releases](https://github.com/timescale/pgvectorscale/releases)
- 3,164 stars; last push 2026-10-14; available on Timescale/Tiger Cloud "and some others". — [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)
- Not available on AWS RDS (stated by a practitioner; article updated July 2026). — [Alex Jacobs](https://alex-jacobs.com/posts/the-case-against-pgvector/)
- Vendor claim (older): versus Pinecone s1 on 50M x 768 vectors at 99% recall, 28x lower p95 latency and 16x higher throughput. — [pgvectorscale README](https://github.com/timescale/pgvectorscale)

**VectorChord**
- How it works: successor to pgvecto.rs; `vchordrq` index (recommended) and `vchordg` (graph); RaBitQ compression with 4-bit and 8-bit types plus automatic re-ranking; uses pgvector's vector type and syntax; supports prefiltering and multi-vector MaxSim. — [VectorChord repository](https://github.com/tensorchord/VectorChord); [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)
- Licence: dual AGPLv3 or Elastic License v2. Current image tag shows v1.1.1. — [VectorChord repository](https://github.com/tensorchord/VectorChord)
- 1,841 stars; last push 2026-08-06; managed availability "limited, mostly self-hosted". — [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)
- Vendor claims: 100M x 768-dimension vectors on an AWS i4i.xlarge at $247/month; 100M vectors indexed in about 20 minutes; RaBitQ8 "<1% recall loss"; 26x more vectors per dollar than pgvector. No QPS or latency figures on the README. — [VectorChord repository](https://github.com/tensorchord/VectorChord)
- Vendor comparison: VectorChord docs report 1,565 inserts/s versus 107 for pgvectorscale and higher QPS above 95% recall (search summary only). — [VectorChord docs](https://docs.vectorchord.ai/vectorchord/benchmark/pgvectorscale.html)
- EnterpriseDB published a June 2026 report comparing pgvector HNSW with VectorChord, claiming much faster builds and higher throughput for VectorChord at 1B vectors; EDB sells Postgres services (search summary only; the landing page returned 404 when fetched). — [EDB report PDF](https://www.enterprisedb.com/sites/default/files/2026-06/pgvector_vs_VectorChord_benchmarks.pdf)
- One undated single-machine third-party test (about 450K vectors at 1024 dimensions): pgvectorscale built in about 550 s versus about 1,384 s for VectorChord, but pgvectorscale recall was 2% versus 100%, so that speed figure is not meaningful (search summary only). — [Sean Pedersen blog](https://seanpedersen.github.io/posts/vector-databases)

### Inferences
- Sizing for the stated scale. Using the measured 1M x 1536 figure (7.7 GB HNSW on `vector`, 3.9 GB on `halfvec`), 3M chunks at 1536 dimensions would need roughly 23 GB of index on `vector` or about 12 GB on `halfvec`. At 1024 dimensions it is about one third less. This fits in RAM on a mid-size instance, so the "index larger than memory" trigger for pgvectorscale or VectorChord is unlikely below roughly 5 to 10 million chunks.
- `halfvec` should be the default column or index type: measured recall was unchanged while index size halved and builds were about twice as fast. Binary quantisation is only safe with high-dimension embeddings and mandatory re-ranking.
- The 2,000-dimension HNSW limit on `vector` (4,000 on `halfvec`) constrains model choice. 3072-dimension outputs (OpenAI text-embedding-3-large, Gemini default) need `halfvec` or Matryoshka truncation. 4096-dimension (Qwen3-Embedding-8B) and 5376-dimension (harrier-27b) outputs cannot be HNSW-indexed at full size at all.
- The benchmark spread (pgvector slowest of four at 6.3 ms p95 in one test, mid-pack in another, far ahead of Qdrant in a vendor test) shows results depend on configuration more than on engine. None of the tests included metadata filters, which is the design's main query shape. No published number answers the filtered, per-project case.
- pgvectorscale's label filter does not fit a `project_id` column naturally: labels are smallints matched with `&&`, and a plain `tenant_id = 42` filter falls back to post-filtering.
- Design fit / risk, pgvector: plugs in directly as a `halfvec` column on the chunk table with one HNSW index per project partition. It can introduce build-time memory spikes on the same server that serves transactional queries, and the 2026 changelog shows vacuum-related HNSW corruption bugs, so the extension version must be pinned at 0.8.4 or later and upgrades tested.
- Design fit / risk, pgvectorscale: a drop-in second index type if the index outgrows RAM. It can introduce dependence on a slow-moving, self-described early-stage extension that is absent from RDS and required index recreation in its latest release.
- Design fit / risk, VectorChord: the cheapest path to tens of millions of vectors inside Postgres. It can introduce an AGPLv3/ELv2 licence obligation if the knowledge base is distributed or offered as a service, and it is mostly self-hosted only.

### Gaps
- No independent 2026 benchmark of pgvector against Elasticsearch was found; the only OpenSearch data point used the very old 2.6.0.
- No independent benchmark of filtered or multi-tenant vector search in pgvector 0.8.x was found. The AWS Aurora blog on pgvector 0.8.0 iterative scans could not be read (page body truncated).
- No measured build time and memory for pgvector at 3 to 5 million 1024-dimension vectors on modest hardware was found; the figures above are for 1M vectors on very different machines.
- The year of pgvectorscale 0.9.1 ("04 Sep") is not shown on the releases page; 2026 is inferred from the last-push date.
- The EDB VectorChord report details and VectorChord's own benchmark tables were not read directly.

---

## 2. Keyword search inside PostgreSQL: built-in full-text search, BM25 extensions, trigram search

### Takeaway
Built-in full-text search ranks without corpus statistics and scored about half the nDCG of real BM25 in one independent test, so a BM25 extension is worth adding. As of late 2026 pg_textsearch (PostgreSQL licence, WAL-replicated, on Google Cloud SQL) is the lower-risk choice and ParadeDB pg_search (AGPL, richer features, replication only in the paid edition) the more capable one. Neither is on AWS RDS, and both leak corpus statistics across tenants unless projects are physically separated.

### Cited Findings

**Built-in full-text search**
- The PostgreSQL documentation states the ranking functions use no global information, and that ranking can be expensive because it must consult the `tsvector` of each matching document (cited from the manual; page not re-fetched this session). — [PostgreSQL docs, Controlling Text Search](https://www.postgresql.org/docs/current/textsearch-controls.html)
- Independent test (Particula, 2026-09-30, BEIR SciFact, 5,183 documents, 300 queries, PostgreSQL 18): native `tsvector` with OR semantics and `ts_rank_cd` scored nDCG@10 0.3324 with p50 16.7 ms and p95 42.2 ms. pg_textsearch 1.4.0 scored 0.6881 (p50 1.28 ms); pg_search with stemmer and stopwords scored 0.6839 (p50 0.64 ms). — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Native `websearch_to_tsquery` (AND semantics) scored nDCG@10 0.0724 and Recall@100 0.0728 on the same test: natural-language queries with AND semantics return almost nothing. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Caveats stated by that author: small corpus, single client, no concurrent writes, different tokenizers per engine. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)

**pg_textsearch (Tiger Data)**
- v1.0 general availability announced 2026-04-03; PostgreSQL licence; first released as a preview in December 2025. — [postgresql.org announcement](https://www.postgresql.org/about/news/pg_textsearch-v10-3264)
- Latest version listed is v1.6.0; supports PostgreSQL 17, 18 and 19; pre-built Linux binaries for amd64 and arm64. — [pg_textsearch README](https://github.com/timescale/pg_textsearch)
- How it works: a native C index on Postgres pages; LSM-style memtable that spills to immutable compressed segments (eight levels); Block-Max WAND for top-k; index pages are WAL-logged and work with MVCC, pg_dump, pg_upgrade and streaming replication. Queries use `ORDER BY col <@> 'terms'` or `to_bm25query()`; `k1` and `b` are tunable. — [Tiger Data blog, 2026-03-31](https://tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres); [pg_textsearch README](https://github.com/timescale/pg_textsearch)
- Vendor benchmark versus ParadeDB 0.21.6 on MS MARCO v2 (138M passages, c6i.4xlarge): index 17 GB versus 23 GB; build 17 min 37 s versus 8 min 55 s (ParadeDB about 2x faster); weighted p50 40.6 ms versus 94.4 ms; 16-client throughput 198.7 versus 22.8 TPS. Speed-up shrinks from 11.7x on one-term queries to 1.1x at eight or more terms. — [Tiger Data blog](https://tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres)
- Limitations at v1.0 (March 2026): no phrase queries, OR-only semantics, no highlighting, no fuzzy matching (pg_trgm suggested), one column per index, partition-local statistics, synchronous compaction, needs `shared_preload_libraries`. — [Tiger Data blog](https://tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres)
- Limitations still found at v1.4.0 (September 2026, independent): phrase syntax silently ignored, no fuzzy, no prefix, no Boolean queries; top-100 latency grew to 10.4 ms versus under 1 ms for pg_search; small `total_docs` drift after updates. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- The v1.6.0 README now documents Boolean filtering (AND, OR, NOT), phrase operators and prefix matching through `@@` with `tsquery`, plus expression, partial and partitioned indexes and parallel builds. This conflicts with the two earlier sources and reflects fast feature movement; not independently re-tested. — [pg_textsearch README](https://github.com/timescale/pg_textsearch)
- Remaining documented constraints: `pg_textsearch.memory_limit` default 2 GB; lexemes over 2,047 bytes ignored; `PREPARE TRANSACTION` unsupported after index creation; hot standbys need `hot_standby_feedback = on`; row-level security can expose corpus statistics; statistics are per partition. — [pg_textsearch README](https://github.com/timescale/pg_textsearch)
- Managed availability (checked by a third party on 2026-09-30): Tiger Cloud generally available; Google Cloud SQL on PostgreSQL 17+ via a flag; AlloyDB preview; Azure HorizonDB preview; Azure Flexible Server not on the roadmap; not on AWS RDS or Aurora. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres); [Tiger Data blog](https://tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres)

**ParadeDB pg_search**
- Licence: Community edition AGPL-3.0; Enterprise is commercial, included with ParadeDB Cloud. Built on Tantivy via pgrx. 9.6k stars, 248 open issues. — [ParadeDB repository](https://github.com/paradedb/paradedb)
- Version tested in September 2026 was 0.25.11 (still a 0.x series); supports PostgreSQL 15 to 18. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Features: phrase search with slop, fuzzy matching up to edit distance 2, prefix search, Boolean query builder, ngram / ICU / regex tokenizers, stemmers for 20 languages, filter pushdown into the index. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Community edition limits: the BM25 index is not physically replicated and is unavailable on other nodes after failover; high availability and read replicas are Enterprise features. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres); [ParadeDB Enterprise docs](https://docs.paradedb.com/deploy/enterprise)
- Documented limitations: designed to scale vertically on a single primary; all indexed columns must be defined at index creation and adding or removing a column requires `REINDEX`; DDL statements are not replicated. — [ParadeDB limitations](https://www.paradedb.com/docs/concepts/limitations.md)
- One ParadeDB index per table; needs at least 15 MB of `work_mem` per writing statement; no managed service on the major clouds, so RDS users must run ParadeDB as a logical-replication subscriber. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)

**VectorChord-bm25**
- Licence AGPLv3 or ELv2; implements Block-WeakAnd over a `bm25vector` type (token IDs and frequencies); tokenisation is a separate step using the pg_tokenizer.rs extension; `<&>` operator returns negative BM25 score. — [VectorChord-bm25 repository](https://github.com/tensorchord/VectorChord-bm25)
- Maturity: 381 stars, 92 commits, no tagged releases shown, no published benchmark numbers. Returns at most `bm25_catalog.bm25_limit` results (default 100). Only English has been tested. — [VectorChord-bm25 repository](https://github.com/tensorchord/VectorChord-bm25)

**Shared failure modes**
- pg_search and pg_textsearch both register an access method named `bm25`, so they cannot be installed in the same database. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Row-level-security leak: rows hidden from a tenant still changed BM25 scores by roughly 37x (pg_textsearch) and 39x (pg_search); the author advises separate indexes or partitions per clearance level. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Scores are not comparable across partitions in either engine; do not merge top-K by raw score. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)

**Trigram search**
- `pg_trgm` provides GIN and GiST operator classes that accelerate `LIKE`, `ILIKE`, regular-expression and similarity searches; a pattern with no extractable trigrams degenerates to a full-index scan (cited from the manual; page not re-fetched this session). — [PostgreSQL docs, pg_trgm](https://www.postgresql.org/docs/current/pgtrgm.html)
- Tiger Data itself points users to `pg_trgm` for fuzzy matching and typo tolerance alongside pg_textsearch. — [Tiger Data blog](https://tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres)

### Inferences
- The per-project isolation requirement and the BM25 statistics leak point to the same design: partition the chunk table by project (or use one table per project) so each project gets its own BM25 statistics and its own vector index. Partition-local IDF, listed as a limitation, is the desired behaviour here.
- The AND-semantics result (nDCG 0.07) matters for Hinglish: romanised Hindi function words ("kaise", "karna", "hai") would be required terms that never occur in English documents. Lexical queries must use OR semantics or be built from a rewritten English query.
- Code identifiers need a separate path. BM25 with an English stemmer will not match substrings of `getUserById` or partial paths; a `pg_trgm` GIN index on a symbol or path column covers substring and typo matching, with ParadeDB's ngram tokenizer as an alternative if pg_search is chosen. Identifier queries shorter than three characters will not use the trigram index.
- Design fit / risk, built-in FTS: zero new dependencies and available everywhere, usable as a fallback on RDS. It can introduce poor ranking (about half the nDCG of BM25 in the one test) and slow ranking on common terms.
- Design fit / risk, pg_textsearch: fits the "one PostgreSQL" plan with a permissive licence and physical replication. It can introduce a hosting constraint (not on RDS/Aurora) and behaviour that changed materially between v1.0 and v1.6.0 within eight months.
- Design fit / risk, pg_search: best feature set for code and fuzzy search. It can introduce an AGPL obligation and loss of the search index on failover unless the Enterprise edition is bought.
- Design fit / risk, pg_trgm: ships with PostgreSQL contrib and handles identifiers. It can introduce large GIN indexes and slow writes if applied to full chunk text rather than a narrow symbol column.

### Gaps
- No independent large-corpus (millions of documents) comparison of pg_textsearch and pg_search was found; the only independent test used 5,183 documents.
- No benchmark of BM25 or trigram search on source-code corpora inside PostgreSQL was found.
- How the default PostgreSQL text parser tokenises camelCase, snake_case and dotted identifiers was not verified from a source; it should be tested directly.
- ParadeDB's exact current version and release date in December 2026 were not confirmed (0.25.11 was current on 2026-09-30).
- Supabase and Neon availability of either BM25 extension was not verified.

---

## 3. Hybrid fusion, metadata filtering and per-project isolation, transactional consistency

### Takeaway
Reciprocal rank fusion is the safe default because it needs no score normalisation, but the evidence says a tuned weighted combination beats it and that RRF can drag results below the stronger branch when the other branch is weak. Keeping vectors in the same row as the source text gives transactional consistency for free, which is the main structural advantage of the single-PostgreSQL plan.

### Cited Findings
- Bruch, Gai and Ingber (2022, revised May 2023, older): a convex combination of lexical and semantic scores outperforms RRF in both in-domain and out-of-domain settings; RRF is sensitive to its parameters; the convex combination is largely insensitive to the choice of score normalisation and needs only a small set of training examples to tune its single weight. — [arXiv 2210.11934](https://arxiv.org/abs/2210.11934)
- Independent test (September 2026, SciFact): dense-only pgvector HNSW nDCG@10 0.4924; BM25-only 0.6881; RRF of both 0.6198 to 0.6251. Fusion with a weak dense branch scored below BM25 alone, though Recall@100 rose to about 0.92. The author advises tuning fusion weights on labelled queries. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Neither pg_search nor pg_textsearch offers a reliable native hybrid operator; hybrid is written as an RRF SQL query. — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- pgvector's README shows hybrid search with built-in full-text search and names RRF or a cross-encoder as merge options. — [pgvector README](https://github.com/pgvector/pgvector)
- Hybrid latency in that test: RRF with pg_search text branch p50 1.7 ms; with pg_textsearch p50 11.4 ms (driven by its top-100 cost). — [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Multitenancy: with a shared approximate index, one tenant's vectors affect recall for others; pgvector recommends list partitioning or separate tables for isolation. — [pgvector README](https://github.com/pgvector/pgvector)
- Post-filtering with `LIMIT 10` can return only 3 matches; oversampling leaves the right factor unknown; the planner's cost model does not reflect vector distribution and statistics go stale until `ANALYZE` runs; the difference can be "50ms" versus "5 seconds". — [Alex Jacobs](https://alex-jacobs.com/posts/the-case-against-pgvector/)
- Stale statistics after bulk load can make the planner choose a sequential scan; run `ANALYZE` first. Running two vector indexes on the same column doubles write amplification. — [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)
- pgvector data is covered by the write-ahead log, so replication and point-in-time recovery include vectors. — [pgvector README](https://github.com/pgvector/pgvector)
- pg_textsearch index pages are WAL-logged and MVCC-aware; ParadeDB Community's BM25 index is not physically replicated. — [Tiger Data blog](https://tigerdata.com/blog/pg-textsearch-bm25-full-text-search-postgres); [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)
- Dedicated-engine cost for comparison: moving vectors out of Postgres means dual writing during migration and keeping search state in sync with the transactional source of truth (search summary only). — [Sacra note on turbopuffer](https://sacra.com/chat/h/4bf92888-fe15-4d20-9391-dd5285e80e02/)

### Inferences
- Start with RRF (rank-based, so BM25's unbounded scores and cosine distances need no normalisation), log per-branch ranks, and move to a weighted combination once a few dozen labelled queries exist. The 2022 paper and the 2026 test both say untuned fusion is not automatically better than the best single branch.
- Fusion inside one SQL statement sees one MVCC snapshot, so a chunk, its `tsvector`/BM25 entry and its vector are always mutually consistent. This holds only if the embedding is written in the same transaction as the text. If embeddings are computed asynchronously (normal for API models), rows need an explicit "embedding pending" state and the lexical branch will see them before the vector branch does.
- Per-project isolation is best enforced physically (list partition per project, or schema per project) and not only through row-level security: that removes cross-project recall interference in HNSW, removes BM25 statistics leakage, and turns the project filter into partition pruning, avoiding the post-filter recall problem.
- With many small projects (thousands of partitions), per-partition HNSW indexes become an overhead. For small projects an exact scan behind a B-tree on `project_id` is both simpler and exact.
- Design fit / risk: fusion in SQL fits the single-database plan with no extra service. It can introduce a quality regression when one branch is weak (for example the lexical branch on un-rewritten Hinglish queries), so branch weights must be configurable per query type.

### Gaps
- No 2026 independent study comparing RRF and weighted fusion on agent-style or code retrieval was found; the main evidence is a 2022 paper.
- No measured data on pgvector behaviour with thousands of per-tenant partitions or partial indexes was found.

---

## 4. When teams outgrow PostgreSQL for vectors

### Takeaway
No source gives a hard limit. Practitioner and vendor guidance clusters around "pgvector is fine below roughly 10 million vectors", and the reported symptoms are build memory and time, index larger than RAM, filtered-query latency, and write contention, not raw query speed. The stated scale (up to a few million chunks per deployment) sits below every threshold found.

### Cited Findings
- Practitioner comparison on a 2M-vector RAG workload (2026): pgvector wins on cost and simplicity under 10M vectors if already on Postgres; the same write-up says turbopuffer's documentation recommends pgvector under ten million vectors (search summary only; the turbopuffer page fetched did not contain that sentence). — [dev.to comparison](https://dev.to/alexcloudstar/vector-database-comparison-2026-pgvector-pinecone-turbopuffer-and-qdrant-55ak)
- turbopuffer's own trade-offs page says it "may not suit low-scale workloads", has no free tier or open-source version, commits writes in up to 200 ms, has a consistent-read latency floor of about 10 ms, and cold queries can reach hundreds of milliseconds at P999. — [turbopuffer trade-offs](https://turbopuffer.com/docs/tradeoffs)
- Guidance by constraint (blog, November 2026): default to pgvector unless a measured problem appears; move to pgvectorscale when the index is larger than RAM or label filtering is on nearly every query; consider VectorChord for tens of millions of vectors on a budget server. — [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)
- Reported symptoms: HNSW builds needing 10+ GB of RAM for a few million vectors and running for hours on the production database; lock contention on HNSW inserts under heavy writes; IVFFlat clusters degrading until rebuilt; teams resorting to staging tables, replica builds or over-provisioned RAM. — [Alex Jacobs](https://alex-jacobs.com/posts/the-case-against-pgvector/)
- At 50M vectors a tuned Postgres (pgvector + pgvectorscale) still served 471 QPS at 99% recall on one 16-vCPU node, but the index build took about 11.1 hours versus Qdrant's 3.3 hours (vendor, April 2025, older). — [Tiger Data blog](https://www.tigerdata.com/blog/pgvector-vs-qdrant)
- Dedicated engines build faster at 1M scale: Qdrant and MariaDB under 15 minutes versus 2.5 to 3 hours for pgvector on the same old hardware. — [MariaDB Foundation](https://mariadb.org/big-vector-search-benchmark-10-databases-comparison/)
- Qdrant used the least memory in an independent 1.18M-vector test (937 MiB versus 2,765 MiB for pgvector), and its author recommends Qdrant as the default "for most stacks under a few million vectors" when data is not already in PostgreSQL. — [computingforgeeks](https://computingforgeeks.com/qdrant-weaviate-milvus-pgvector/)
- 10 million 1536-dimension vectors stored as `halfvec` are about 30 GB of raw data before index overhead. — [pistack.xyz](https://www.pistack.xyz/posts/2026-11-13-postgres-vector-search-pgvector-pgvectorscale-vectorchord/)

### Inferences
- Useful migration triggers to monitor, derived from the symptoms above: HNSW index size approaching available RAM; index build or rebuild time exceeding the maintenance window; p95 latency of project-filtered queries rising while unfiltered latency is flat; vacuum of the chunk table taking long enough to delay other maintenance; embedding write bursts (repository re-index) slowing transactional queries.
- The first step when a trigger fires does not have to be a different product: a second PostgreSQL instance dedicated to chunks and vectors keeps SQL, transactions within the chunk store, and tooling, at the cost of losing cross-database joins with the structured facts.
- Design fit / risk: staying on PostgreSQL defers a migration that the stated scale may never need. It can introduce a noisy-neighbour problem, because index builds and re-embedding runs compete with the agents' transactional reads on one server.

### Gaps
- No first-person engineering post-mortem with exact numbers from a team that migrated off pgvector in 2026 was found; most material is vendor-written.
- The "under 10M vectors" guidance attributed to turbopuffer was not confirmed on a turbopuffer page.

---

## 5. Embedding models as of late 2026 (English prose, code, cross-lingual)

### Takeaway
Among hosted models the current generation is Voyage 4 (January 2026) plus voyage-code-4 (August 2026), Cohere Embed 5 (October 2026) and Gemini Embedding 2 (stable since about April 2026); OpenAI's listed flagship is still text-embedding-3-large from January 2024. Among open models, Qwen3-Embedding and Microsoft's harrier-oss-v1 lead published multilingual MTEB results. Commercial flagships are barely present on MTEB, so nearly every quality comparison between hosted models is vendor-reported.

### Cited Findings

**Hosted models**

| Model | Released | Dimensions | Context | Price per 1M tokens | Source |
|---|---|---|---|---|---|
| voyage-4-large | Jan 2026 | 1024 default; 256, 512, 2048 | 32,000 | $0.12 | [Voyage docs](https://docs.voyageai.com/docs/embeddings), [Voyage pricing](https://docs.voyageai.com/docs/pricing) |
| voyage-4 | Jan 2026 | same | 32,000 | $0.06 | same |
| voyage-4-lite | Jan 2026 | same | 32,000 | $0.02 | same |
| voyage-code-4 | 13 Aug 2026 | same | 32,000 | $0.12 | [Voyage pricing](https://docs.voyageai.com/docs/pricing), [OpenRouter listing](https://openrouter.ai/voyageai/voyage-code-4) |
| voyage-context-4 | not stated | not stated | not stated | $0.12 | [Voyage pricing](https://docs.voyageai.com/docs/pricing) |
| Cohere embed-v5.0-pro | about 1 Oct 2026 | 2048 default; 256 to 1536 | 128k | $0.12 (press report) | [Cohere models](https://docs.cohere.com/docs/models), [HPCwire](https://www.hpcwire.com/aiwire/2026/10/01/cohere-releases-embed-5-with-pro-and-fast-tiers-for-enterprise-ai/) |
| Cohere embed-v5.0-fast | about 1 Oct 2026 | same | 128k | $0.08 (press report) | same |
| Cohere embed-v4.0 | Apr 2025 (older) | 1536 default; 256, 512, 1024 | 128k | not confirmed | [Cohere models](https://docs.cohere.com/docs/models) |
| gemini-embedding-2 | stable; updated Apr 2026 | 3072 default; 128 to 3072 | 8,192 | $0.20 text (third-party figure) | [Google AI docs](https://aistudio.google.com/docs/embeddings), [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/) |
| gemini-embedding-001 | updated Jun 2025 (older) | 3072 default; 128 to 3072 | 2,048 | not stated | [Google AI docs](https://aistudio.google.com/docs/embeddings) |
| OpenAI text-embedding-3-large | 25 Jan 2024 (older) | 3072 | 8,192 | $0.13 ($0.065 batch) | [andrew.ooo, Sept 2026](https://andrew.ooo/answers/best-embedding-models-2026-ranked/) |
| OpenAI text-embedding-3-small | 25 Jan 2024 (older) | 1536 | 8,192 | $0.02 | same |

- Voyage 4 series embeddings (large, standard, lite and the open-weight voyage-4-nano) "are compatible with each other", so documents and queries can be embedded with different tiers without re-indexing. — [Voyage docs](https://docs.voyageai.com/docs/embeddings)
- Voyage supports int8, uint8, binary and ubinary output for the 4 series; voyage-code-4 is not listed for those types on the docs page. Batch API gives a 33% discount with a 12-hour window; current models include 200M free tokens. — [Voyage docs](https://docs.voyageai.com/docs/embeddings); [Voyage pricing](https://docs.voyageai.com/docs/pricing)
- Previous Voyage generation is now priced higher than the current one: voyage-code-3 and voyage-3-large at $0.18. — [Voyage pricing](https://docs.voyageai.com/docs/pricing)
- voyage-code-4 vendor claims: on a new 19-dataset agentic code-retrieval suite, 28.25% better than Cohere Embed v4, 31.03% better than Gemini Embedding 2, 27.54% better than voyage-code-3 and 48.58% better than OpenAI text-embedding-3-large. No independent benchmark was found (search summary only). — [OpenRouter listing](https://openrouter.ai/voyageai/voyage-code-4)
- Gemini Embedding 2 is multimodal (text, image, video, audio, PDF), covers over 100 languages, normalises truncated outputs automatically, and drops the `task_type` parameter in favour of prompt prefixes; Batch API is 50% of the default price. — [Google AI docs](https://aistudio.google.com/docs/embeddings)
- Cohere Embed 5 Pro and Fast are reported to share one embedding space (headline only; not confirmed on a Cohere page). — [Digg summary](https://digg.com/ai/grs9ko2c)
- Jina: jina-embeddings-v5-text-small (0.6B, built on Qwen3-0.6B, released 2026-02-18) is licensed CC-BY-NC-4.0 (non-commercial weights); Jina reports 67.0 on MMTEB (vendor). — [Jina model page](https://jina.ai/en-US/models/jina-embeddings-v5-text-small/); [arXiv 2602.15547](https://arxiv.org/html/2602.15547v1)

**Open models**

| Model | Released | Dimensions | Context | Licence | MTEB (Multilingual) mean task | Source |
|---|---|---|---|---|---|---|
| Qwen3-Embedding-8B | Jun 2025 (older) | 4096, MRL | 32K | Apache 2.0 | 70.58 (vendor), 70.75 (MTEB results repo) | [Qwen3-Embedding repo](https://github.com/QwenLM/Qwen3-Embedding), [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/) |
| Qwen3-Embedding-4B | Jun 2025 (older) | 2560, MRL | 32K | Apache 2.0 | 69.45 | same |
| Qwen3-Embedding-0.6B | Jun 2025 (older) | 1024, MRL | 32K | Apache 2.0 | 64.33 | same |
| harrier-oss-v1-27b (Microsoft) | Mar 2026 | 5376 | 32,768 | MIT | 74.31 | [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/) |
| harrier-oss-v1-0.6b (Microsoft) | Mar 2026 | 1024 | 32,768 | MIT | 69.17 | same |
| Nemotron-3-Embed-8B (NVIDIA) | 16 Jul 2026 | 4096 | 32,768 | OpenMDW-1.1 | incomplete | same |
| granite-embedding-311m-r2 (IBM) | 29 Apr 2026 | 768, MRL 128+ | 32,768 | Apache 2.0 | not published | same |
| EmbeddingGemma-300m | Sep 2025 (older) | 768, MRL 128+ | 2,048 | Gemma Terms | 61.15 (model card) | same; [arXiv 2509.20354](https://arxiv.org/pdf/2509.20354) |
| bge-m3 | 2024 (older) | 1024 | 8,192 | MIT | 59.56 | [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/), [Qwen3-Embedding repo](https://github.com/QwenLM/Qwen3-Embedding) |
| multilingual-e5-large-instruct | 2024 (older) | not stated | not stated | not stated | 63.22 | [Qwen3-Embedding repo](https://github.com/QwenLM/Qwen3-Embedding) |

- Baselines in the Qwen table were copied from the MTEB leaderboard on 2025-06-06 (older): text-embedding-3-large 58.93, Cohere-embed-multilingual-v3.0 61.12, gemini-embedding-exp-03-07 68.37. On MTEB (English v2): Qwen3-8B 75.22, Qwen3-4B 74.60, Qwen3-0.6B 70.70, gemini-embedding-exp 73.3. — [Qwen3-Embedding repo](https://github.com/QwenLM/Qwen3-Embedding)
- Qwen3-Embedding-0.6B scored 75.41 on MTEB-Code as the first-stage retriever in the Qwen reranker evaluation (vendor). — [Qwen3-Embedding repo](https://github.com/QwenLM/Qwen3-Embedding)
- Qwen3-Embedding-8B is described as having the strongest off-the-shelf code retrieval on the independent CORE-Bench (third-party statement; the benchmark page was not opened). — [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/)
- Leaderboard coverage problem: as of September 2026, voyage-4, voyage-4-large and Cohere Embed v4 had results for only 2 of 131 multilingual MTEB tasks, and text-embedding-3-large for 109 of 131, so any quoted MTEB score for the commercial flagships is not a benchmark result. — [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/)
- An arXiv paper from August 2026 rates Qwen3-Embedding-8B as reaching frontier-tier quality (0.670 on a 22-task mean) while free to self-host (search summary only). — [arXiv 2608.12875](https://arxiv.org/pdf/2608.12875)
- Workload pricing example: 10M tokens a month costs $0.20 on voyage-4-lite, $1.20 on voyage-4-large, $1.30 on text-embedding-3-large, $2.00 on Gemini Embedding 2 (search summary only). — [rework.com](https://resources.rework.com/tools/ai-data-infra/best-embedding-models-2026)

### Inferences
- For the three workloads: (a) English prose, any current hosted flagship or Qwen3-Embedding-4B/8B is adequate and independent evidence does not separate them; (b) code, voyage-code-4 is the only current purpose-built hosted code model found, with vendor-only evidence, and Qwen3-Embedding is the open alternative with published MTEB-Code numbers; (c) cross-lingual, all current candidates claim 100+ languages but none publishes romanised-Hindi results (see section 6).
- Matryoshka truncation interacts with pgvector limits: 1024 dimensions (Voyage default, Qwen3-0.6B, harrier-0.6b) index directly as `vector` or `halfvec`; 2048 (Cohere v5 default) needs `halfvec` or truncation to 1536 or below; 3072 needs `halfvec`; 4096 and above must be truncated.
- Voyage's shared embedding space within a generation is operationally valuable: bulk-embed documents with a cheaper tier or the open-weight nano model and switch tiers without re-indexing. It does not carry across generations (voyage-3 to voyage-4 still requires re-embedding).
- Self-hosting a 4B to 8B embedding model needs a GPU and adds an inference service; the 0.6B class (Qwen3-0.6B, harrier-0.6b at 69.17) runs on modest hardware and is the realistic open option for a per-deployment install.
- Design fit / risk: a 1024-dimension hosted model stored as `halfvec(1024)` fits the plan with no index-limit issues. It can introduce vendor lock-in on a model whose quality claims are unverified by third parties, and a hard dependency on an external API for every write and every query.

### Gaps
- Mistral embedding models (mistral-embed, codestral-embed) were not researched in this session; no current price, dimension or benchmark facts are confirmed.
- nomic-embed-text-v2 and nomic-embed-code were not researched in this session.
- Whether OpenAI released a successor to text-embedding-3 after September 2026 was not verified on an OpenAI page; the only evidence is a third-party table from September 2026.
- Gemini Embedding 2 and Cohere Embed 5 prices come from third-party or press sources, not vendor pricing pages (the Cohere pricing page did not show per-model figures).
- harrier-oss-v1, Nemotron-3-Embed and granite-r2 facts come from one third-party table and were not checked against model cards.
- The live MTEB / MMTEB leaderboard could not be read directly; RTEB and code-leaderboard standings for late 2026 are unverified.

---

## 6. Hindi, romanised Hindi and Hinglish queries against English documents

### Takeaway
No benchmark was found that measures romanised-Hindi or Hinglish queries against English documents. The nearest studies show that code-switched and transliterated queries measurably degrade even strong multilingual retrievers, that reranking does not close the gap, and that translating the query before retrieval recovers much of the loss. Rewriting the query into English with an LLM before retrieval, while keeping the original query as a second branch, is the better-supported approach; it is an inference from adjacent evidence, not a measured result for Hinglish.

### Cited Findings
- Code-switching benchmark (CSR-L and CS-MTEB, arXiv April 2026, ACL Findings 2026): covers English mixed with Chinese, Japanese and seven European languages plus Korean. Hindi-English, Hinglish and romanised text are not covered; the authors state romanisation, transliteration and spelling variation are outside the paper's focus. — [arXiv 2604.17632](https://arxiv.org/html/2604.17632v1)
- Measured drops on CSR-L-Chinese (macro-average, original versus code-switched queries): e5-large-v2 −11.90; all-MiniLM-L12-v2 −12.36; ColBERT v2 −11.31; BM25 −6.56; mE5-large −6.90; Arctic-Embed-m-v2.0 −6.97; Qwen3-Embedding-0.6B −4.74; Qwen3-Embedding-8B −3.68; bge-m3 −2.38 (smallest). On CS-MTEB drops reach up to 27%. — [arXiv 2604.17632](https://arxiv.org/html/2604.17632v1)
- In the same study, two-stage reranking (Qwen3-0.6B retrieval with jina-reranker-v3 or Qwen3-Reranker) still showed drops of −2.67 and −1.98; lexicon-based vocabulary expansion improved English-only models (e5-large-v2 35.32 to 43.50) without closing the gap. Query translation was not tested. — [arXiv 2604.17632](https://arxiv.org/html/2604.17632v1)
- Transliteration "script gap" (SIGIR 2025 short paper, older): multilingual dense retrievers including BGE-M3 do not generalise to transliterated (Latinised) queries and performance "rapidly deteriorates"; fine-tuning on an even mixture of native-script and Latinised text brings cross-script matching to nearly native-script level. Languages named in the abstract are Greek and Arabic, not Hindi; no numbers in the abstract. — [arXiv 2505.08411](https://arxiv.org/abs/2505.08411)
- Cross-lingual RAG over Arabic and English corpora (2025, older): with BGE-M3, English queries over Arabic documents dropped Hit@20 by about 33% (legal) and 13% (travel) versus same-language pairs; multilingual-E5-large dropped about 42% and 33%. — [arXiv 2507.07543](https://arxiv.org/html/2507.07543v2)
- In that study, translating the query (Google Translate), retrieving once per language and merging the lists improved overall retrieval accuracy by roughly 4 to 6% for BGE-M3 and about 20% for M-E5, with no statistically significant loss on same-language cases; a "balanced" strategy (equal passages per language) performed similarly at no extra cost. — [arXiv 2507.07543](https://arxiv.org/html/2507.07543v2)
- Query-embedding interpolation (2026): with BGE-M3, the best mix of embeddings of parallel query translations beat the better monolingual endpoint in 88 of 105 settings across 35 language pairs (search summary only). — [arXiv 2606.13537](https://arxiv.org/pdf/2606.13537)
- A 2025 multilingual RAG paper comparing question translation with multilingual retrieval reports that multilingual retrieval introduces inconsistencies from cross-lingual variation in retrieved content (search summary only). — [arXiv 2504.03616](https://arxiv.org/html/2504.03616v2)
- A dedicated model exists: bhasha-embed-v0 (June 2024, older; Apache 2.0; 0.2B parameters; MuRIL base; 768 dimensions; 512-token limit) embeds Devanagari Hindi, English and romanised Hindi. Results are developer-run and published only as images; romanised test sets were produced by machine transliteration; code-mixed text is not explicitly mentioned. — [bhasha-embed-v0 model card](https://huggingface.co/AkshitaS/bhasha-embed-v0)
- Romanised-Hindi back-transliteration is a solved-enough component: a November 2025 model trained on about 1.78M Hindi pairs reports BLEU 77.57, CER 0.09 for Hindi, with higher error on short inputs; code-mixed modelling is listed as future work. — [arXiv 2511.22769](https://arxiv.org/html/2511.22769v1)
- For native-script Hindi, a 15-dataset retrieval benchmark (Hindi-BEIR, 2024, older) exists but is not code-mixed (search summary only). — [arXiv 2408.09437](https://arxiv.org/html/2408.09437v1)
- Hybrid search does not rescue the lexical side: BM25 also dropped −6.56 on code-switched queries, and AND-semantics full-text queries collapsed to nDCG 0.07 on plain English. — [arXiv 2604.17632](https://arxiv.org/html/2604.17632v1); [Particula](https://particula.tech/blog/pg-search-vs-pg-textsearch-bm25-postgres)

### Inferences
- Hinglish against English documents combines three stressors studied separately: code-switching (measured drop of about 2 to 12 points), romanisation (reported rapid deterioration for multilingual retrievers) and cross-lingual matching (13 to 42% Hit@20 drop). No model's published results cover the combination, so embedding-only handling of raw Hinglish is unverified for every candidate model.
- Rewriting versus translating: classical machine translation expects one source language in its native script, whereas Hinglish is mixed-language, non-standard in spelling, and full of English technical terms and identifiers that must not be translated. An LLM rewrite instruction ("restate this question in plain English; keep code identifiers, file names and product names unchanged") covers normalisation, translation and intent clarification in one step. This is why rewriting is the more reliable choice here; the supporting evidence is the Arabic-English translation result plus the absence of any embedding model validated on romanised Hindi.
- Run both forms and fuse them: the rewritten English query drives BM25 and the vector branch; the original query is kept for trigram or identifier matching and as a second vector query. The Arabic-English study found that merging per-language retrievals cost nothing on same-language queries, and the interpolation study suggests mixed query representations often beat either single form.
- Failure modes of rewriting: added latency and cost per query; the LLM may drop or alter an identifier, invent specificity that was not in the question, or mistranslate ambiguous romanised words (one word has many spellings). Logging original and rewritten queries side by side and evaluating on a small set of real Hinglish questions is necessary because no public benchmark can substitute.
- Model preference if raw Hinglish must be embedded anyway: favour models built on multilingual LLM backbones with small measured code-switch drops (bge-m3 −2.38, Qwen3-Embedding-8B −3.68) over English-centric models (−12). This ordering was measured on Chinese and Japanese mixing and may not transfer to romanised Hindi.
- Design fit / risk: a query-rewrite step sits in the agent's retrieval tool before the SQL call and needs no schema change. It can introduce silent meaning drift between what the user asked and what was searched, so the rewritten query should be stored with the retrieval trace.

### Gaps
- No benchmark or study of romanised-Hindi or Hinglish queries against English documents was found for any current embedding or reranking model.
- No head-to-head evaluation of LLM query rewriting versus machine translation versus direct multilingual embedding for code-mixed queries was found.
- A search summary mentioned a code-mixed chatbot report concluding that translating the code-mixed query to English is effective with current embedding models; the specific source could not be identified, so it is not cited.
- Numeric results from the transliteration paper (arXiv 2505.08411) and from bhasha-embed-v0 were not obtainable (abstract only; results published as images).
- Whether MMTEB's Indic tasks include romanised Hindi was not checked.

---

## 7. Reranking models

### Takeaway
Reranking is the best-evidenced quality lever in this area: an independent November 2026 test measured nDCG@10 rising from 0.70 to 0.82–0.86 with open rerankers at 170 to 1,080 ms per 100 candidates on a GPU. The hosted market moved in autumn 2026 (Voyage rerank-3, Cohere Rerank 5, Jina reranker v3.5), and comparisons between those newest hosted models are vendor-reported only.

### Cited Findings

**Independent measurement**
- AIMultiple (updated 2026-11-16): about 145k English Amazon reviews, 300 LLM-generated queries, first stage multilingual-e5-base top-100, NVIDIA H100. Baseline nDCG@10 0.6999, Hit@1 62.67%. — [AIMultiple](https://aimultiple.com/rerankers)

| Reranker | Parameters | nDCG@10 | Hit@1 | Rerank latency | p95 |
|---|---|---|---|---|---|
| nemotron_rerank_1b | 1.2B | 0.8593 | 83.00% | 223 ms | 351 ms |
| gte_modernbert_base | 149M | 0.8555 | 83.00% | 424 ms | 974 ms |
| jina_reranker_v3 | 560M | 0.8426 | 81.33% | 167 ms | 310 ms |
| qwen3_reranker_4b | 4B | 0.8293 | 77.67% | 1,079 ms | 1,654 ms |
| bge_reranker_v2_m3 | 568M | 0.8159 | 77.33% | 527 ms | 800 ms |
| qwen3_reranker_06b | 0.6B | 0.7979 | 73.67% | 445 ms | 775 ms |
| bge_reranker_base | 278M | 0.7969 | 74.33% | 176 ms | 278 ms |
| mxbai_rerank_xsmall | 70M | 0.7263 | 64.67% | 87 ms | 136 ms |

- Caveats from that author: one retriever, one English domain, 300 queries (top three within about 2 points), and all rerankers plateau near 88% Hit@10 because the retriever never surfaces the remaining documents; reranking 250 candidates instead of 100 gave negligible gains. Cohere and Voyage were not tested. — [AIMultiple](https://aimultiple.com/rerankers)

**Hosted models**
- Voyage: rerank-3 at $0.05 per 1M tokens and rerank-3-lite at $0.02, each with 200M free tokens; rerank-2.5 and rerank-2.5-lite remain at the same prices as older models. Cost is (query tokens x number of documents) + document tokens. — [Voyage pricing](https://docs.voyageai.com/docs/pricing)
- rerank-3 was released 2026-09-30 with 32K context. Vendor claims: beats Cohere Rerank v4.0 Pro by 2.72% NDCG@10 overall on Voyage's 95-dataset suite and by 13.84% on long documents; 2.17% code-retrieval gain over rerank-2.5; rerank-3-lite matches rerank-2.5 quality at 40% of the price. The third-party page relaying these says the long-document claim should be tested independently. — [andrew.ooo rerankers, 2026-10-03](https://andrew.ooo/answers/best-reranker-models-2026-ranked/)
- Older vendor claim: rerank-2.5 outperforms Cohere Rerank v3.5, Qwen3-Reranker-8B and rerank-2 by 7.94%, 2.25% and 1.85% (search summary only). — [MongoDB / Voyage blog](https://mongodb.com/company/blog/product-release-announcements/rerank-2-5-and-rerank-2-5-lite-instruction-following-rerankers)
- Cohere: rerank-v5.0-pro and rerank-v5.0-fast are live, 32k context, multilingual, with "Context Focus" and calibrated relevance scores, and are recommended for new projects; rerank-v4.0-pro/fast are labelled previous generation; rerank-v3.5 has 4k context. — [Cohere models](https://docs.cohere.com/docs/models)
- Cohere billing unit: one search is one query with up to 100 documents; any document over 500 tokens (including the query) is split into chunks and each chunk counts as a document. — [Cohere pricing](https://cohere.com/pricing)
- Rerank 4 list prices on a reseller: Fast $0.002 per search, Pro $0.0025 per search. — [OpenRouter comparison](https://openrouter.ai/compare/cohere/rerank-4-pro/voyageai/rerank-2.5)
- Rerank 5 is reported by one pricing aggregator to have launched 2026-10-21 and to have moved to per-token billing (Fast at $0.02 per 1M tokens); no Cohere primary source was found (search summary only). — [UsagePricing](https://www.usagepricing.com/blueprint/activity/cohere-2026-10-23-rerank-5-per-token-pricing)
- Jina reranker v3.5 (2026-08-03): 0.6B parameters on a Qwen3-0.6B backbone, listwise; weights under a non-commercial licence; available by API and through Elastic Inference Service. Vendor nDCG@10: BEIR 63.20, MIRACL (18 languages) 74.11, RTEB 70.95, versus jina-reranker-v3 62.10 / 72.20 / 68.01, Qwen3-Reranker-4B 62.28 / 76.56 / 77.68, Qwen3-Reranker-0.6B 56.94 / 67.12 / 68.41, mxbai-rerank-large-v2 62.45 / 69.65 / 70.81. — [Jina blog](https://jina.ai/news/jina-reranker-v3-5-faster-listwise-reranking-hybrid-attention-self-distillation)
- Jina v3.5 latency (vendor, A100, top-100 listwise): 305 ms mean on short passages; 10.3 s on long legal documents (down from 16.1 s for v3). — [Jina blog](https://jina.ai/news/jina-reranker-v3-5-faster-listwise-reranking-hybrid-attention-self-distillation)
- Third-party latency claim: hosted Voyage rerank-2.5 and Cohere Rerank 3.5 / 4 Pro land around 595 to 614 ms versus about 188 ms for Jina v3 (search summary only; unverified). — [alatirok.com](https://alatirok.com/best-reranker-model-2026/)

**Open models**
- Qwen3-Reranker (0.6B / 4B / 8B, 32K context, instruction-aware), vendor numbers over top-100 from Qwen3-Embedding-0.6B: MTEB-R 65.80 / 69.76 / 69.02; MMTEB-R 66.36 / 72.74 / 72.94; MTEB-Code 73.42 / 81.20 / 81.22. bge-reranker-v2-m3 in the same table: 57.03 / 58.36 / 41.38. — [Qwen3-Embedding repo](https://github.com/QwenLM/Qwen3-Embedding)
- BGE-reranker-v2-m3 and mxbai-rerank-large-v2 are listed as Apache 2.0 with about 8K context. — [andrew.ooo rerankers](https://andrew.ooo/answers/best-reranker-models-2026-ranked/)
- Code-switched queries: reranking did not remove the degradation (drops of −2.67 and −1.98 remained), and the worst single failure in that study was an English-centric model used as reranker falling from 60.17 to 25.75 on Japanese mixing. — [arXiv 2604.17632](https://arxiv.org/html/2604.17632v1)

### Inferences
- A reranker over the fused top 50 to 100 candidates is the most reliable single addition to the plan: gains of 10 to 16 nDCG points were measured independently, against unverified single-digit percentage differences between embedding flagships.
- For code, bge-reranker-v2-m3 looks weak (41.38 on MTEB-Code, vendor table) while Qwen3-Reranker-4B/8B is strong (81.2). If code is a major corpus, a default multilingual reranker should not be assumed adequate.
- Cost at agent volumes: with Voyage's formula, reranking 100 chunks of 400 tokens with a 30-token query is about 43,000 tokens, or roughly $0.002 per query at $0.05 per 1M tokens. Cohere's per-search unit charges extra when chunks exceed 500 tokens, so chunk size affects reranking cost.
- Latency is the constraint for an agent loop: 170 to 600 ms per rerank call is acceptable for one retrieval, but agents often issue several retrievals per task; a small self-hosted listwise model or a "lite / fast" hosted tier limits the cumulative delay.
- Jina's newest embedding and reranker weights are non-commercial, so self-hosting them in a product requires a commercial licence; the API has no such restriction.
- Design fit / risk: the reranker is a stateless call after the SQL fusion query, so it needs no schema change and can be swapped freely (no re-embedding). It can introduce an external dependency and latency on every retrieval, and it cannot recover documents the first stage missed.

### Gaps
- No independent benchmark including Voyage rerank-3, Cohere Rerank 5 and Jina v3.5 together was found.
- Cohere Rerank 5 release date and price are unconfirmed by a Cohere source; reported Cohere Rerank 3.5 per-search prices conflict between sources.
- ZeroEntropy zerank and Contextual AI rerankers were mentioned by secondary sources as leaders but were not researched.
- No reranker results for Hindi or romanised Hindi were found beyond Jina's aggregate MIRACL score.

---

## 8. Cost and operations of re-embedding, and versioning of embeddings

### Takeaway
At a few million chunks the API bill for a full re-embed is small (tens to a few hundred dollars); the real costs are rebuilding HNSW indexes, holding two sets of vectors during cut-over, and re-validating retrieval quality. Embeddings from different models or generations cannot be mixed in one index, so the schema should record model and version from day one.

### Cited Findings
- Gemini docs state the embedding spaces of gemini-embedding-001 and gemini-embedding-2 are incompatible and that upgrading requires re-embedding all existing data. — [Google AI docs](https://aistudio.google.com/docs/embeddings)
- Voyage states all 4-series embeddings are compatible with each other (large, standard, lite, nano). — [Voyage docs](https://docs.voyageai.com/docs/embeddings)
- Old and new vectors are not comparable and cannot share an index; use a new column or collection and backfill while the old index keeps serving (search summary only). — [Zilliz FAQ](https://zilliz.com/ai-faq/change-embedding-model-without-reindexing)
- Blue-green pattern (Qdrant guide): create a new collection, dual-write every incoming upsert, backfill in the background, switch search traffic, then disable dual writes; updates must hit both vector sets during the window (search summary only). — [Qdrant migration guide](https://qdrant.tech/documentation/tutorials-operations/embedding-model-migration/)
- Backfills should be throttled (to cap spend), idempotent and resumable; cut over slice by slice so a recall regression on one slice can be flipped back (search summary only). — [dev.to write-up](https://dev.to/gabrielanhaia/embedding-model-upgrades-without-re-indexing-100-upfront-134p)
- Google's AlloyDB guidance builds the new index with `CONCURRENTLY` and uses change tracking to avoid re-embedding rows that are already current (search summary only). — [Google Cloud blog](https://cloud.google.com/blog/products/databases/upgrade-embedding-models-in-alloydb-ai-with-zero-downtime/)
- An academic alternative (Drift-Adapter, September 2025, older) maps new-model query embeddings into the old space and reports 95 to 99% of the recall of full re-embedding; a single preprint, not established practice (search summary only). — [arXiv 2509.23471](https://arxiv.org/html/2509.23471v1)
- Batch discounts: Voyage 33% (12-hour window); Gemini 50%; OpenAI text-embedding-3-large $0.065 batch versus $0.13. — [Voyage pricing](https://docs.voyageai.com/docs/pricing); [Google AI docs](https://aistudio.google.com/docs/embeddings); [andrew.ooo](https://andrew.ooo/answers/best-embedding-models-2026-ranked/)
- Vendors reprice old generations upward relative to new ones: voyage-code-3 and voyage-3-large now cost $0.18 versus $0.12 for their successors, and carry no free tokens. — [Voyage pricing](https://docs.voyageai.com/docs/pricing)
- Index rebuild reference points: 1M x 1536 HNSW in 377 s (`vector`) or 163 s (`halfvec`) on 64 vCPU (older); 1.18M x 100 in 617 s on 8 vCPU; 1M x 1536 in 2.5 to 3 hours on an old Xeon under ann-benchmarks. — [Jonathan Katz blog](https://jkatz05.com/post/postgres/pgvector-scalar-binary-quantization/); [computingforgeeks](https://computingforgeeks.com/qdrant-weaviate-milvus-pgvector/); [MariaDB Foundation](https://mariadb.org/big-vector-search-benchmark-10-databases-comparison/)
- Extension upgrades can themselves force index rebuilds: pgvectorscale 0.9.1 requires some older indexes to be dropped and recreated. — [pgvectorscale releases](https://github.com/timescale/pgvectorscale/releases)

### Inferences
- Worked cost for the upper end of the stated scale, 3 million chunks at about 500 tokens each (1.5 billion tokens), using the list prices above: voyage-4-lite about $30; voyage-4 about $90; voyage-4-large or Cohere embed-v5.0-pro about $180 (about $120 with Voyage's batch discount); OpenAI text-embedding-3-large about $195 (about $98 batch); Gemini Embedding 2 about $300 (about $150 batch). Contextual or LLM-generated chunk prefixes, if used, would cost far more than the embedding call itself.
- Storage during cut-over doubles: 3 million vectors at 1024 dimensions are about 12.3 GB as float32 or about 6.1 GB as `halfvec`, per model, before index overhead.
- Because pgvector columns are typed by dimension and indexes are per column, a workable versioning scheme is a separate embedding table keyed by (chunk_id, model_id) with a model registry row (provider, model name, version, dimension, truncation, normalisation, query-prefix convention), one partial HNSW index per active model, and a per-project pointer to the active model. That allows per-project cut-over and instant rollback.
- Storing a content hash with each embedding lets incremental re-indexing skip unchanged chunks; this matters more for code repositories, where most files do not change between commits.
- Gemini Embedding 2 changing from a `task_type` parameter to prompt prefixes shows that the query-side convention is part of the version: it must be recorded with the model, or queries will silently use the wrong format after an upgrade.
- Choosing a model family with a shared space within a generation (Voyage 4; reportedly Cohere Embed 5 Pro/Fast) reduces but does not remove re-embedding: generation changes still require it, and vendors make staying on the old generation more expensive.
- Design fit / risk: keeping embeddings in a side table inside the same PostgreSQL makes re-embedding an ordinary resumable batch job with transactional cut-over. It can introduce a period of doubled index memory and build load on the primary, which is the same resource pressure identified in section 4.

### Gaps
- No published first-person account with measured duration and cost of re-embedding a multi-million-chunk corpus in pgvector was found; the cost figures above are arithmetic from list prices.
- Most migration-pattern facts in this section come from search summaries of vendor guides and were not read in full.
- Deprecation or end-of-life dates for gemini-embedding-001, OpenAI text-embedding-3 and Voyage 3-series models were not found.
