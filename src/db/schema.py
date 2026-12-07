from __future__ import annotations

import re
from typing import Optional

import psycopg

from src.db.connection import PostgresCapabilities, detect_capabilities, get_connection


CORE_SCHEMA_SQL = """
-- 1. Projects & Atomic Snapshot Registry
CREATE TABLE IF NOT EXISTS projects (
    project_id          TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    active_snapshot_id  BIGINT,
    active_embed_model  TEXT,
    wiki_path           TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    status              TEXT NOT NULL CHECK (status IN ('building','validating','published','rolled_back','failed')),
    wiki_git_commit     TEXT,
    trigger_type        TEXT NOT NULL,
    stats_json          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at        TIMESTAMPTZ
);

-- 2. Immutable Source Registry (Git Mirrors, BRDs, Docs)
CREATE TABLE IF NOT EXISTS sources (
    source_id           TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    source_type         TEXT NOT NULL CHECK (source_type IN ('github_repo','brd','book','tech_doc','api_spec','db_schema')),
    display_name        TEXT NOT NULL,
    uri                 TEXT NOT NULL,
    version_label       TEXT NOT NULL,
    content_sha256      TEXT NOT NULL,
    parser_name         TEXT,
    parser_version      TEXT,
    page_count          INT,
    pages_passed_gates  INT,
    quarantined_pages   INT[] NOT NULL DEFAULT '{}',
    trust_tier          TEXT NOT NULL DEFAULT 'raw_authoritative',
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 3. Hierarchical Document Outline (PageIndex ToC Tree)
CREATE TABLE IF NOT EXISTS outline_nodes (
    node_id             TEXT NOT NULL,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    snapshot_id         BIGINT NOT NULL,
    source_id           TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    parent_node_id      TEXT,
    section_number      TEXT,
    title               TEXT NOT NULL,
    level               INT NOT NULL DEFAULT 1,
    page_start          INT,
    page_end            INT,
    printed_page_label  TEXT,
    summary             TEXT,
    is_generated        BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (snapshot_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_outline_proj_snap ON outline_nodes (project_id, snapshot_id, source_id);

-- 4. Project-Partitioned Knowledge Units (Verbatim Code Symbols, BRD Clauses, Tables, Wiki Chunks)
CREATE TABLE IF NOT EXISTS knowledge_units (
    unit_id             TEXT NOT NULL,
    project_id          TEXT NOT NULL,
    snapshot_id         BIGINT NOT NULL,
    source_id           TEXT NOT NULL,
    unit_type           TEXT NOT NULL CHECK (unit_type IN (
                            'code_symbol','code_file','brd_section','brd_table',
                            'figure','wiki_chunk','outline_node'
                        )),
    parent_unit_id      TEXT,
    outline_node_id     TEXT,
    symbol_or_path      TEXT,
    heading_path        TEXT,
    content             TEXT NOT NULL,
    context_prefix      TEXT,
    indexed_text        TEXT NOT NULL,
    content_sha256      TEXT NOT NULL,
    commit_sha          TEXT,
    line_start          INT,
    line_end            INT,
    pdf_page_start      INT,
    pdf_page_end        INT,
    printed_page_label  TEXT,
    bbox_json           JSONB,
    parser_version      TEXT NOT NULL,
    is_generated        BOOLEAN NOT NULL DEFAULT FALSE,
    trust_tier          TEXT NOT NULL DEFAULT 'raw_authoritative',
    scope               TEXT NOT NULL DEFAULT 'default',
    valid_from          TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until         TIMESTAMPTZ,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (project_id, snapshot_id, unit_id)
) PARTITION BY LIST (project_id);

-- 5. Reversible Embedding Side Table (Keyed by project + unit + model)
CREATE TABLE IF NOT EXISTS embedding_models (
    model_id            TEXT PRIMARY KEY,
    provider            TEXT NOT NULL,
    model_name          TEXT NOT NULL,
    dimensions          INT NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS unit_embeddings (
    project_id          TEXT NOT NULL,
    unit_id             TEXT NOT NULL,
    model_id            TEXT NOT NULL REFERENCES embedding_models(model_id),
    content_sha256      TEXT NOT NULL,
    embedding_arr       DOUBLE PRECISION[],
    embed_status        TEXT NOT NULL CHECK (embed_status IN ('pending','ready','failed')) DEFAULT 'pending',
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, unit_id, model_id)
) PARTITION BY LIST (project_id);

-- 6. Code Knowledge Graph (Hydrated from Graphify / Tree-sitter AST)
CREATE TABLE IF NOT EXISTS kg_nodes (
    project_id          TEXT NOT NULL,
    snapshot_id         BIGINT NOT NULL,
    node_id             TEXT NOT NULL,
    node_kind           TEXT NOT NULL,
    name                TEXT NOT NULL,
    community_id        TEXT,
    source_path         TEXT,
    line_start          INT,
    line_end            INT,
    commit_sha          TEXT,
    body_sha256         TEXT,
    callers_sha256      TEXT,
    properties          JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (project_id, snapshot_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_lookup ON kg_nodes (project_id, snapshot_id, name);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_comm ON kg_nodes (project_id, snapshot_id, community_id);

CREATE TABLE IF NOT EXISTS kg_edges (
    project_id          TEXT NOT NULL,
    snapshot_id         BIGINT NOT NULL,
    src_node_id         TEXT NOT NULL,
    dst_node_id         TEXT NOT NULL,
    edge_kind           TEXT NOT NULL,
    scope               TEXT NOT NULL DEFAULT 'global',
    provenance_tag      TEXT NOT NULL CHECK (provenance_tag IN ('EXTRACTED','LSP_CONFIRMED','ORACLE_CONFIRMED','INFERRED','AMBIGUOUS','HUMAN_VERIFIED')),
    confidence          REAL NOT NULL DEFAULT 1.0,
    evidence_span       TEXT,
    properties          JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope)
);
CREATE INDEX IF NOT EXISTS idx_kg_edges_src ON kg_edges (project_id, snapshot_id, src_node_id);
CREATE INDEX IF NOT EXISTS idx_kg_edges_dst ON kg_edges (project_id, snapshot_id, dst_node_id);

-- 7. Extracted BRD Requirements (Permanent UID + Normative Hash)
CREATE TABLE IF NOT EXISTS requirements (
    req_uid             TEXT NOT NULL,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    snapshot_id         BIGINT NOT NULL,
    source_id           TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    section_anchor      TEXT NOT NULL,
    title               TEXT NOT NULL,
    statement           TEXT NOT NULL,
    normative_sha256    TEXT NOT NULL,
    category            TEXT NOT NULL DEFAULT 'functional',
    status              TEXT NOT NULL DEFAULT 'not_verified',
    pdf_page_start      INT,
    pdf_page_end        INT,
    evidence_unit_id    TEXT,
    valid_from          TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until         TIMESTAMPTZ,
    PRIMARY KEY (project_id, req_uid, valid_from)
);
CREATE INDEX IF NOT EXISTS idx_reqs_active ON requirements (project_id, snapshot_id) WHERE valid_until IS NULL;

-- 8. Bi-Temporal Scoped Facts (Exact SQL counts/listings for query_facts)
CREATE TABLE IF NOT EXISTS facts (
    fact_id             TEXT NOT NULL,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    snapshot_id         BIGINT NOT NULL,
    fact_type           TEXT NOT NULL,
    subject_key         TEXT NOT NULL,
    predicate           TEXT NOT NULL,
    object_value        JSONB NOT NULL,
    evidence_unit_id    TEXT,
    evidence_span       TEXT NOT NULL,
    confidence_tag      TEXT NOT NULL DEFAULT 'EXTRACTED',
    scope               TEXT NOT NULL DEFAULT 'global',
    valid_from          TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until         TIMESTAMPTZ,
    PRIMARY KEY (project_id, snapshot_id, fact_id)
);
CREATE INDEX IF NOT EXISTS idx_facts_active ON facts (project_id, snapshot_id, fact_type) WHERE valid_until IS NULL;

-- 9. Append-only event log (tasks, merges, test runs, BRD versions, lesson candidates)
CREATE TABLE IF NOT EXISTS events (
    event_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    event_type          TEXT NOT NULL,
    subject_key         TEXT,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_events_subject ON events (project_id, event_type, subject_key);

-- 10. Tasks
CREATE TABLE IF NOT EXISTS tasks (
    task_id             TEXT NOT NULL,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    title               TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'planned',
    requirement_ids     TEXT[] NOT NULL DEFAULT '{}',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, task_id)
);

-- 11. Requirement <-> task <-> commit <-> test <-> code links. Each link stores the fingerprint of
--     both ends at the moment it was accepted; a changed end makes the link suspect.
CREATE TABLE IF NOT EXISTS trace_links (
    link_id             TEXT NOT NULL,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    src_kind            TEXT NOT NULL,
    src_key             TEXT NOT NULL,
    dst_kind            TEXT NOT NULL,
    dst_key             TEXT NOT NULL,
    link_type           TEXT NOT NULL,
    origin              TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('candidate','active','suspect','closed')),
    src_hash            TEXT,
    dst_hash            TEXT,
    evidence_span       TEXT,
    valid_from          TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until         TIMESTAMPTZ,
    PRIMARY KEY (project_id, link_id)
);
CREATE INDEX IF NOT EXISTS idx_links_src ON trace_links (project_id, src_kind, src_key) WHERE valid_until IS NULL;
CREATE INDEX IF NOT EXISTS idx_links_dst ON trace_links (project_id, dst_kind, dst_key) WHERE valid_until IS NULL;

-- 12. Lessons learned from fixes and test results. Only 'admitted' lessons are shown to agents.
CREATE TABLE IF NOT EXISTS lessons (
    lesson_id           TEXT NOT NULL,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    module              TEXT NOT NULL,
    scope               TEXT NOT NULL,
    symptom             TEXT NOT NULL,
    root_cause          TEXT NOT NULL,
    fix                 TEXT,
    origin              TEXT NOT NULL CHECK (origin IN ('fix_confirmed','failure_only')),
    evidence            JSONB NOT NULL DEFAULT '[]'::jsonb,
    source_event_ids    BIGINT[] NOT NULL DEFAULT '{}',
    confirmations       INT NOT NULL DEFAULT 0,
    contradictions      INT NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate','admitted','retired')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, lesson_id)
);
CREATE INDEX IF NOT EXISTS idx_lessons_module ON lessons (project_id, module) WHERE status = 'admitted';

-- 13. Webhook deliveries already processed (idempotency that survives a restart)
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id         TEXT PRIMARY KEY,
    source              TEXT NOT NULL,
    event               TEXT,
    repository          TEXT,
    received_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_time ON webhook_deliveries (received_at);

-- 14. Cross-Repo Links (Frontend API calls <-> Backend endpoints <-> BRD REQ-*)
CREATE TABLE IF NOT EXISTS cross_repo_edges (
    edge_id             TEXT PRIMARY KEY,
    workspace_id        TEXT NOT NULL DEFAULT 'default',
    src_project_id      TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    src_node_id         TEXT NOT NULL,
    dst_project_id      TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    dst_node_id         TEXT NOT NULL,
    edge_kind           TEXT NOT NULL DEFAULT 'api_contract_link',
    api_path            TEXT,
    method              TEXT,
    evidence_span       TEXT,
    provenance_tag      TEXT NOT NULL DEFAULT 'EXTRACTED',
    properties          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cross_repo_src ON cross_repo_edges (src_project_id, edge_kind);
CREATE INDEX IF NOT EXISTS idx_cross_repo_dst ON cross_repo_edges (dst_project_id, edge_kind);

-- 15. Live QA Test Runs (Playwright / Pytest execution tracking & failure artifacts)
CREATE TABLE IF NOT EXISTS test_runs (
    run_id              TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    base_url            TEXT NOT NULL,
    runner_kind         TEXT NOT NULL CHECK (runner_kind IN ('playwright','pytest','mixed')),
    status              TEXT NOT NULL CHECK (status IN ('passed','failed','error','skipped')),
    passed_count        INT NOT NULL DEFAULT 0,
    failed_count        INT NOT NULL DEFAULT 0,
    skipped_count       INT NOT NULL DEFAULT 0,
    artifacts_dir       TEXT,
    summary_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_test_runs_proj ON test_runs (project_id, created_at DESC);

-- 16. Project Business Glossary (Phase 5F, doc 10 §2): human-approved domain terms -> code/DB/REQ targets
CREATE TABLE IF NOT EXISTS business_glossary (
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    term                  TEXT NOT NULL,
    aliases               TEXT[] NOT NULL DEFAULT '{}',
    maps_to               JSONB NOT NULL DEFAULT '[]'::jsonb,
    false_friends         TEXT[] NOT NULL DEFAULT '{}',
    note                  TEXT,
    status                TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','approved','rejected','broken')),
    approved_by           TEXT,
    validated_snapshot_id BIGINT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, term)
);
CREATE INDEX IF NOT EXISTS idx_glossary_status ON business_glossary (project_id, status);

-- 17. Exact-Match Snapshot-Pinned Answer Cache (Phase 5F, doc 10 §4; off by default, grounded-only)
CREATE TABLE IF NOT EXISTS query_cache (
    cache_key             TEXT PRIMARY KEY,
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    snapshot_id           BIGINT NOT NULL,
    normalised_question   TEXT NOT NULL,
    key_components        JSONB NOT NULL DEFAULT '{}'::jsonb,
    answer                TEXT NOT NULL,
    verdict               TEXT NOT NULL CHECK (verdict = 'grounded'),
    citations             JSONB NOT NULL DEFAULT '[]'::jsonb,
    metadata              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_query_cache_proj ON query_cache (project_id, snapshot_id);

-- 18. Span Timing & Repeat-Rate Telemetry (Phase 5F, doc 10 §4.5 & §6.3; hashed question only)
CREATE TABLE IF NOT EXISTS query_telemetry (
    telemetry_id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    snapshot_id           BIGINT,
    question_sha256       TEXT NOT NULL,
    agent_mode            TEXT,
    provider              TEXT,
    model_id              TEXT,
    verdict               TEXT,
    cache_hit             BOOLEAN NOT NULL DEFAULT FALSE,
    rewrite_ms            DOUBLE PRECISION,
    search_ms             DOUBLE PRECISION,
    rerank_ms             DOUBLE PRECISION,
    generation_ms         DOUBLE PRECISION,
    verification_ms       DOUBLE PRECISION,
    total_ms              DOUBLE PRECISION,
    prompt_tokens_est     INT,
    completion_tokens_est INT,
    turn_no               INT,
    session_id            TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_query_telemetry_proj ON query_telemetry (project_id, snapshot_id, created_at DESC);

-- 19. Minimal Durable Multi-Turn Chat Log (Phase 5F, doc 10 §6.3; independent of ADK internals)
CREATE TABLE IF NOT EXISTS chat_turn_log (
    turn_id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id            TEXT NOT NULL,
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    turn_no               INT NOT NULL,
    question              TEXT NOT NULL,
    answer                TEXT NOT NULL,
    verdict               TEXT NOT NULL,
    citations             JSONB NOT NULL DEFAULT '[]'::jsonb,
    prompt_tokens_est     INT NOT NULL DEFAULT 0,
    tool_results_cleared  BOOLEAN NOT NULL DEFAULT FALSE,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chat_turn_log_sess ON chat_turn_log (session_id, turn_no);

-- 19b. Chat answers proposed as wiki concepts. Human-only approval; approval re-verifies every cited span.
-- `citations` holds [{citation, kind, sha256}] taken when the answer was proposed (sha256 = hash of the cited lines).
CREATE TABLE IF NOT EXISTS saved_concepts (
    concept_id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    slug                  TEXT NOT NULL,
    title                 TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed','approved','rejected','stale')),
    question              TEXT NOT NULL,
    answer                TEXT NOT NULL,
    citations             JSONB NOT NULL DEFAULT '[]'::jsonb,
    source_session_id     TEXT,
    source_turn_no        INT,
    snapshot_id           BIGINT,
    proposed_by           TEXT,
    decided_by            TEXT,
    decision_note         TEXT,
    wiki_path             TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at            TIMESTAMPTZ,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (project_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_saved_concepts_status ON saved_concepts (project_id, status);

-- 19c. Agent working memory (what is going on / what is not), a notebook that agents and people share.
-- Notes are context, never evidence: they cannot be cited and answers must still be confirmed from source.
CREATE TABLE IF NOT EXISTS agent_memory (
    memory_id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    slug                  TEXT NOT NULL,
    mem_type              TEXT NOT NULL CHECK (mem_type IN ('status','progress','open_question','feedback','decision','note')),
    title                 TEXT NOT NULL,
    body                  TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','archived')),
    source                TEXT NOT NULL DEFAULT 'human' CHECK (source IN ('human','agent','system')),
    author                TEXT,
    session_id            TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (project_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_agent_memory_proj ON agent_memory (project_id, status, updated_at DESC);

-- 20. Ingest Runs & Step Checkpoints (Phase 5B durability; see src/db/checkpoints.py).
-- A run records who is building a snapshot (host, pid, heartbeat); a checkpoint records one completed step.
-- Readers never look at these tables: only the atomic snapshot publish changes what they see.
CREATE TABLE IF NOT EXISTS ingest_runs (
    snapshot_id           BIGINT PRIMARY KEY REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
    project_id            TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    kind                  TEXT NOT NULL,
    fingerprint           TEXT NOT NULL,
    prev_snapshot_id      BIGINT,
    state                 TEXT NOT NULL DEFAULT 'running' CHECK (state IN ('running','interrupted','completed','abandoned')),
    owner_host            TEXT,
    owner_pid             INT,
    attempts              INT NOT NULL DEFAULT 1,
    last_error            TEXT,
    started_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at           TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ingest_runs_proj ON ingest_runs (project_id, kind, state);
CREATE TABLE IF NOT EXISTS ingest_checkpoints (
    snapshot_id           BIGINT NOT NULL REFERENCES snapshots(snapshot_id) ON DELETE CASCADE,
    step                  TEXT NOT NULL,
    attempt               INT NOT NULL DEFAULT 1,
    payload               JSONB NOT NULL DEFAULT '{}'::jsonb,
    completed_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_id, step)
);

-- 21. Exact Provider Model Call & Token Usage Audit Log (non-blocking micro-batched background writer)
CREATE TABLE IF NOT EXISTS model_usage_log (
    usage_id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    project_id            TEXT,
    snapshot_id           BIGINT,
    provider              TEXT NOT NULL,
    model_name            TEXT NOT NULL,
    role                  TEXT NOT NULL CHECK (role IN ('llm', 'embed', 'rerank')),
    operation             TEXT NOT NULL DEFAULT 'sync',
    input_tokens          INT NOT NULL DEFAULT 0,
    output_tokens         INT NOT NULL DEFAULT 0,
    total_tokens          INT NOT NULL DEFAULT 0,
    tokens_estimated      BOOLEAN NOT NULL DEFAULT FALSE,
    item_count            INT NOT NULL DEFAULT 1,
    latency_ms            DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    status                TEXT NOT NULL DEFAULT 'ok',
    error_message         TEXT,
    metadata              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_model_usage_proj_role ON model_usage_log (project_id, role, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_model_usage_provider ON model_usage_log (provider, model_name, created_at DESC);
"""

# Brings a database created by an earlier version up to date. Safe to run on every init.
MIGRATIONS_SQL = """
DO $$
BEGIN
    IF to_regclass('snapshots') IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'snapshots' AND column_name = 'expired_at'
    ) THEN
        ALTER TABLE snapshots ADD COLUMN expired_at TIMESTAMPTZ;
        ALTER TABLE snapshots ADD COLUMN purge_after TIMESTAMPTZ;
    END IF;
    IF to_regclass('kg_edges') IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'kg_edges' AND column_name = 'scope'
    ) THEN
        ALTER TABLE kg_edges ADD COLUMN scope TEXT NOT NULL DEFAULT 'global';
        ALTER TABLE kg_edges ADD COLUMN properties JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE kg_edges DROP CONSTRAINT IF EXISTS kg_edges_pkey;
        ALTER TABLE kg_edges ADD PRIMARY KEY (project_id, snapshot_id, src_node_id, dst_node_id, edge_kind, scope);
    END IF;
    -- facts used to be keyed by fact_id (then project_id, fact_id), and knowledge_units / outline_nodes
    -- did not include snapshot_id in their PK, causing a re-ingest to overwrite active snapshot rows mid-build.
    -- Including snapshot_id in all three PKs keeps the active snapshot 100% visible until atomic publish.
    IF to_regclass('facts') IS NOT NULL AND EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('facts') AND contype = 'p' AND array_length(conkey, 1) < 3
    ) THEN
        ALTER TABLE facts DROP CONSTRAINT facts_pkey;
        ALTER TABLE facts ADD PRIMARY KEY (project_id, snapshot_id, fact_id);
    END IF;
    IF to_regclass('outline_nodes') IS NOT NULL AND EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('outline_nodes') AND contype = 'p' AND array_length(conkey, 1) < 2
    ) THEN
        ALTER TABLE outline_nodes DROP CONSTRAINT outline_nodes_pkey;
        ALTER TABLE outline_nodes ADD PRIMARY KEY (snapshot_id, node_id);
    END IF;
    IF to_regclass('knowledge_units') IS NOT NULL AND EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('knowledge_units') AND contype = 'p' AND array_length(conkey, 1) < 3
    ) THEN
        ALTER TABLE knowledge_units DROP CONSTRAINT knowledge_units_pkey;
        ALTER TABLE knowledge_units ADD PRIMARY KEY (project_id, snapshot_id, unit_id);
    END IF;
    IF to_regclass('kg_edges') IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'kg_edges_provenance_tag_check'
          AND conrelid = to_regclass('kg_edges')
          AND pg_get_constraintdef(oid) LIKE '%ORACLE_CONFIRMED%'
    ) THEN
        ALTER TABLE kg_edges DROP CONSTRAINT IF EXISTS kg_edges_provenance_tag_check;
        ALTER TABLE kg_edges ADD CONSTRAINT kg_edges_provenance_tag_check CHECK (
            provenance_tag IN ('EXTRACTED','LSP_CONFIRMED','ORACLE_CONFIRMED','INFERRED','AMBIGUOUS','HUMAN_VERIFIED')
        );
    END IF;
END $$;
-- Phase 5A item 5: trust metadata (additive only, safe to re-run).
--   lessons: confidence_score / trust_tier / confirmation_runs, a read-only contradiction_count that mirrors the
--            existing `contradictions` column, and the 'quarantined' status (set on a contradiction).
--   knowledge_units, facts: confidence_score / contradiction_count (knowledge_units already has trust_tier).
-- Every ALTER is guarded by a catalog lookup, so a database that is already up to date takes NO table lock (a bare
-- ADD COLUMN IF NOT EXISTS still locks the table, which would stall concurrent ingests on every init). On the partitioned
-- knowledge_units the column is added to the parent and inherited by every project partition.
DO $$
DECLARE
    spec TEXT[];
BEGIN
    FOREACH spec SLICE 1 IN ARRAY ARRAY[
        ARRAY['lessons', 'confidence_score', 'DOUBLE PRECISION NOT NULL DEFAULT 0'],
        ARRAY['lessons', 'trust_tier', 'TEXT NOT NULL DEFAULT ''candidate'''],
        ARRAY['lessons', 'confirmation_runs', 'JSONB NOT NULL DEFAULT ''[]''::jsonb'],
        ARRAY['lessons', 'contradiction_count', 'INT GENERATED ALWAYS AS (contradictions) STORED'],
        ARRAY['knowledge_units', 'confidence_score', 'DOUBLE PRECISION NOT NULL DEFAULT 1.0'],
        ARRAY['knowledge_units', 'contradiction_count', 'INT NOT NULL DEFAULT 0'],
        ARRAY['facts', 'trust_tier', 'TEXT NOT NULL DEFAULT ''raw_authoritative'''],
        ARRAY['facts', 'confidence_score', 'DOUBLE PRECISION NOT NULL DEFAULT 1.0'],
        ARRAY['facts', 'contradiction_count', 'INT NOT NULL DEFAULT 0'],
        -- review items 6 and 7: what kind of answer a concept came from, and when it stops being trusted
        ARRAY['saved_concepts', 'verdict', 'TEXT'],
        ARRAY['saved_concepts', 'volatility', 'TEXT'],
        ARRAY['saved_concepts', 'expires_at', 'TIMESTAMPTZ'],
        -- review item 7: agent notes expire, wait for a person (review queue) and are tied to a snapshot and commit
        ARRAY['agent_memory', 'review_status', 'TEXT NOT NULL DEFAULT ''approved'''],
        ARRAY['agent_memory', 'reviewed_by', 'TEXT'],
        ARRAY['agent_memory', 'reviewed_at', 'TIMESTAMPTZ'],
        ARRAY['agent_memory', 'expires_at', 'TIMESTAMPTZ'],
        ARRAY['agent_memory', 'snapshot_id', 'BIGINT'],
        ARRAY['agent_memory', 'commit_sha', 'TEXT']
    ] LOOP
        IF to_regclass(spec[1]) IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = spec[1] AND column_name = spec[2]
        ) THEN
            EXECUTE format('ALTER TABLE %I ADD COLUMN %I %s', spec[1], spec[2], spec[3]);
        END IF;
    END LOOP;
    IF to_regclass('lessons') IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('lessons') AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%quarantined%'
    ) THEN
        ALTER TABLE lessons DROP CONSTRAINT IF EXISTS lessons_status_check;
        ALTER TABLE lessons ADD CONSTRAINT lessons_status_check CHECK (status IN ('candidate','admitted','quarantined','retired'));
    END IF;
END $$;
-- Phase 5B item 4 (area resolution): created here, after the `scope` column is guaranteed to exist, so an older
-- database that is migrated in the same run cannot fail on it. Guarded: a schema without kg_edges is left alone.
-- Additive and idempotent.
DO $$
BEGIN
    IF to_regclass('kg_edges') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS idx_kg_edges_area_resolution ON kg_edges (project_id, snapshot_id, edge_kind, dst_node_id, scope);
    END IF;
END $$;
"""


def _safe_partition_suffix(project_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", project_id.lower()).strip("_")
    return cleaned[:40] or "default"


def init_database(database_url: Optional[str] = None) -> PostgresCapabilities:
    """Create all core tables and enable any available extensions (pgvector, pg_textsearch, pg_trgm)."""
    with get_connection(database_url) as conn:
        caps = detect_capabilities(conn)
        from src.config import get_settings

        if get_settings().pg_textsearch_required and not caps.has_pg_textsearch:
            raise RuntimeError(
                "pg_textsearch (BM25) is required in this profile (APP_ENV=production or REQUIRE_PG_TEXTSEARCH=true) "
                "but is not installed. Install it, or set REQUIRE_PG_TEXTSEARCH=false to accept the weaker built-in ranking."
            )
        with conn.cursor() as cur:
            cur.execute(CORE_SCHEMA_SQL)
            cur.execute(MIGRATIONS_SQL)
            if caps.has_pgvector:
                cur.execute(
                    """
                    ALTER TABLE unit_embeddings
                    ADD COLUMN IF NOT EXISTS embedding_halfvec halfvec
                    """
                )
        conn.commit()
    return caps


def ensure_project_partitions(
    conn: psycopg.Connection,
    project_id: str,
    caps: Optional[PostgresCapabilities] = None,
) -> None:
    """Create isolated LIST partitions & indexes for a single project (eliminates cross-project BM25/vector leakage)."""
    caps = caps or detect_capabilities(conn)
    suffix = _safe_partition_suffix(project_id)
    ku_part = f"knowledge_units_p_{suffix}"
    emb_part = f"unit_embeddings_p_{suffix}"

    from psycopg import sql

    with conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {} PARTITION OF knowledge_units FOR VALUES IN ({})"
            ).format(sql.Identifier(ku_part), sql.Literal(project_id))
        )
        cur.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {} PARTITION OF unit_embeddings FOR VALUES IN ({})"
            ).format(sql.Identifier(emb_part), sql.Literal(project_id))
        )

        # Snapshot + active filter index
        cur.execute(
            f"""
            CREATE INDEX IF NOT EXISTS idx_{suffix}_ku_snap
            ON {ku_part} (snapshot_id, unit_type) WHERE valid_until IS NULL
            """
        )

        # Lexical index: pg_textsearch BM25 if installed, else PostgreSQL GIN tsvector
        if caps.has_pg_textsearch:
            try:
                cur.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_{suffix}_ku_bm25
                    ON {ku_part} USING bm25 (indexed_text)
                    """
                )
            except Exception:
                conn.rollback()
                cur.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_{suffix}_ku_fts
                    ON {ku_part} USING gin (to_tsvector('english', indexed_text))
                    """
                )
        else:
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_{suffix}_ku_fts
                ON {ku_part} USING gin (to_tsvector('english', indexed_text))
                """
            )

        # Symbol / path trigram index
        if caps.has_pg_trgm:
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_{suffix}_ku_trgm
                ON {ku_part} USING gin (symbol_or_path gin_trgm_ops)
                """
            )
        else:
            cur.execute(
                f"""
                CREATE INDEX IF NOT EXISTS idx_{suffix}_ku_sym
                ON {ku_part} (symbol_or_path)
                """
            )

        # Content hash cache lookup on embeddings
        cur.execute(
            f"""
            CREATE INDEX IF NOT EXISTS idx_{suffix}_emb_hash
            ON {emb_part} (model_id, content_sha256) WHERE embed_status = 'ready'
            """
        )

    conn.commit()
