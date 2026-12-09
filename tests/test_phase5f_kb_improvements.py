from __future__ import annotations

"""
Tests for Doc 10 (Phase 5F — Knowledge Management Improvements):
  - §2: Human-approved Business Glossary, active-snapshot validation, lexical/symbol expansion, broken detection
  - §3: Deterministic KB Reconciler (in-sync, fast-forward, rewrite/force-push, orphan, corrupt, --repair) & capped GC
  - §4: Exact-match re-verified `query_cache` (12-part key invalidation, grounded-only, citation re-verify) & telemetry
  - §5: `fast_model` provider tier resolution and Hinglish query rewrite routing
  - §6: Multi-turn session token estimation & Step-1 tool-result clearing
"""

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.db.connection import get_connection
from src.db.schema import init_database
from src.ingestion.glossary import (
    add_glossary_entry,
    approve_glossary_entry,
    check_glossary,
    list_glossary_entries,
    propose_glossary_entries,
    sync_glossary_wiki,
)
from src.ingestion.pipeline import ingest_repository
from src.ingestion.reconciler import reconcile_project, run_gc
from src.providers.registry import ProviderRegistry
from src.retrieval.hybrid_search import hybrid_search, maybe_rewrite_hinglish_query
from src.retrieval.query_cache import (
    lookup_verified_cache,
    record_query_telemetry,
    store_grounded_answer,
    summarize_telemetry,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_wallet_repo(repo: Path) -> str:
    (repo / "apps" / "wallet").mkdir(parents=True, exist_ok=True)
    (repo / "apps" / "wallet" / "models.py").write_text(
        "class CodLedgerAccount:\n"
        "    \"\"\"Tracks cash-on-delivery settlements and holdbacks.\"\"\"\n"
        "    def credit_settlement(self, amount: float) -> float:\n"
        "        return amount * 0.98\n",
        encoding="utf-8",
    )
    (repo / "apps" / "wallet" / "README.md").write_text("# Wallet Module\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "qa@test.local")
    _git(repo, "config", "user.name", "QA")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial wallet module")
    return _git(repo, "rev-parse", "HEAD")


# ======================================================================
# §2 — Business Glossary
# ======================================================================
def test_glossary_lifecycle_validation_expansion_and_broken_detection(kb_env, tmp_path: Path):
    repo = tmp_path / "wallet_repo"
    _make_wallet_repo(repo)
    pid = "proj_glossary"

    r_ing = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)

    # 0. Auto-proposals ran automatically during ingest and stay status='proposed' (never active)
    assert r_ing["glossary_proposals"]["proposed_added"] >= 1
    assert all(e["status"] == "proposed" for e in list_glossary_entries(pid, settings=kb_env))

    # 1. Unresolved target is rejected immediately
    with pytest.raises(ValueError, match="validation failed"):
        add_glossary_entry(
            pid,
            "COD Wallet",
            maps_to=[{"kind": "symbol", "value": "NonExistentClassXYZ"}],
            settings=kb_env,
        )

    # 2. Generic stop-word cannot be approved without false_friends or note
    with pytest.raises(ValueError, match="generic stop-word"):
        add_glossary_entry(
            pid,
            "order",
            maps_to=[{"kind": "symbol", "value": "CodLedgerAccount"}],
            approved_by="Alice",
            settings=kb_env,
        )

    # 3. Re-running propose_glossary_entries is idempotent (ON CONFLICT DO NOTHING)
    prop = propose_glossary_entries(pid, settings=kb_env)
    assert prop["proposed_added"] == 0
    assert prop["skipped_existing"] >= 1

    # 4. Human add + approve
    added = add_glossary_entry(
        pid,
        "COD Wallet",
        maps_to=[
            {"kind": "symbol", "value": "CodLedgerAccount"},
            {"kind": "path", "value": "apps/wallet/models.py"},
        ],
        aliases=["cash on delivery wallet", "cod holdback"],
        note="Client term for CodLedgerAccount settlement balance",
        settings=kb_env,
    )
    assert added["status"] == "proposed"

    approved = approve_glossary_entry(pid, "COD Wallet", approved_by="Pravin", settings=kb_env)
    assert approved["status"] == "approved"
    assert approved["approved_by"] == "Pravin"

    # 5. Wiki glossary.md generated from approved rows (navigation aid, citable: false)
    sync_out = sync_glossary_wiki(pid, settings=kb_env)
    assert sync_out["approved_count"] == 1
    glossary_md = Path(sync_out["path"]).read_text(encoding="utf-8")
    assert "citable: false" in glossary_md
    assert "cod wallet" in glossary_md.lower()
    assert "CodLedgerAccount" in glossary_md

    # 6. Query expansion activates lexical/symbol branches for client term
    res = hybrid_search(pid, "How does COD Wallet calculate settlement?", settings=kb_env)
    assert res["engines"].get("glossary") == "expanded"
    assert any(m["term"] == "cod wallet" and m["citable"] is False for m in res.get("glossary_matches", []))
    assert any("apps/wallet/models.py" in (r.get("citation") or "") for r in res["results"])

    # 7. Rename symbol in repo & re-ingest -> post-publish check_glossary marks entry 'broken'
    (repo / "apps" / "wallet" / "models.py").write_text(
        "class RenamedSettlementAccount:\n"
        "    def credit_settlement(self, amount: float) -> float:\n"
        "        return amount\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "rename CodLedgerAccount")
    reingest = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    assert reingest["glossary_check"]["broken_count"] == 1

    # Broken entry is skipped at query time and reported in degraded
    res2 = hybrid_search(pid, "COD Wallet settlement", settings=kb_env)
    assert res2["engines"].get("glossary") is None
    assert "glossary_broken:1" in res2["degraded"]


# ======================================================================
# §3 — Deterministic KB Reconciler & Capped GC
# ======================================================================
def test_reconcile_drift_detection_repair_and_capped_gc(kb_env, tmp_path: Path):
    repo = tmp_path / "rec_repo"
    _make_wallet_repo(repo)
    pid = "proj_reconcile"

    r1 = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    snap1 = r1["snapshot_id"]

    # 1. Healthy DB reports in-sync (read-only)
    rep_ok = reconcile_project(pid, repair=False, settings=kb_env)
    assert rep_ok["status"] == "in-sync"
    assert Path(rep_ok["report_path"]).exists()

    # 2. Fast-forward commit inside mirror -> classified as fast-forward
    mirror = kb_env.raw_dir / pid / "git_mirror"
    (mirror / "apps" / "wallet" / "extra.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    _git(mirror, "add", ".")
    _git(mirror, "commit", "-m", "ff commit")
    rep_ff = reconcile_project(pid, repair=False, settings=kb_env)
    assert rep_ff["status"] == "fast-forward"

    # 3. Force-push / rewritten history (amend previous commit on source + mirror) -> rewrite
    (repo / "apps" / "wallet" / "models.py").write_text(
        "class CodLedgerAccount:\n"
        "    def credit_settlement(self, amount: float) -> float:\n"
        "        return amount * 0.99\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "--amend", "-m", "rewritten root commit")
    # Pull rewritten commit into mirror via hard reset to rewritten tip
    _git(mirror, "fetch", str(repo))
    _git(mirror, "reset", "--hard", "FETCH_HEAD")

    rep_rw = reconcile_project(pid, repair=False, settings=kb_env)
    assert rep_rw["status"] == "rewrite"

    # 4. Pass B --repair rebuilds into a NEW snapshot and keeps old snapshot restorable
    rep_fixed = reconcile_project(pid, repair=True, settings=kb_env)
    assert rep_fixed["repair_result"]["mode"] == "full_rebuild"
    snap2 = rep_fixed["repair_result"]["new_snapshot_id"]
    assert snap2 > snap1
    assert rep_fixed["repair_result"]["sample_citation_verified"] is True
    assert rep_fixed["repair_result"]["rollback_available"] is True

    # 5. Missing INDEX.md classified as corrupt
    index_md = kb_env.wiki_dir / pid / "INDEX.md"
    backup_idx = index_md.read_text(encoding="utf-8")
    index_md.unlink()
    rep_corrupt = reconcile_project(pid, repair=False, settings=kb_env)
    assert rep_corrupt["status"] == "corrupt"
    index_md.write_text(backup_idx, encoding="utf-8")

    # 6. Inject a retired unarchived snapshot holding stale units + orphan embedding -> GC cap & expire/purge
    with get_connection(kb_env.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO snapshots (project_id, status, trigger_type)
                VALUES (%s, 'failed', 'test_stale')
                RETURNING snapshot_id
                """,
                (pid,),
            )
            stale_snap = int(cur.fetchone()["snapshot_id"])
            # Insert several stale units so share exceeds 0.05 cap
            for i in range(5):
                cur.execute(
                    """
                    INSERT INTO knowledge_units (
                        project_id, unit_id, snapshot_id, source_id, unit_type,
                        content, indexed_text, content_sha256, parser_version
                    )
                    SELECT project_id, %s, %s, source_id, 'code_file', 'stale', 'stale', %s, 'test:1'
                    FROM sources WHERE project_id = %s LIMIT 1
                    """,
                    (f"stale_unit_{i}", stale_snap, f"sha_stale_{i}", pid),
                )
            # Also inject an orphan embedding pointing to a non-existent unit_id
            cur.execute(
                """
                INSERT INTO unit_embeddings (project_id, unit_id, model_id, content_sha256, embedding_arr, embed_status)
                SELECT project_id, 'orphan_unit_xyz', active_embed_model, 'orphan_sha', ARRAY[0.1, 0.2]::double precision[], 'ready'
                FROM projects WHERE project_id = %s
                """,
                (pid,),
            )
        conn.commit()

    rep_orphan = reconcile_project(pid, repair=False, settings=kb_env)
    assert rep_orphan["status"] == "orphan"
    assert rep_orphan["counts"]["orphan_embeddings"] == 1

    # Cap check refuses and expires NOTHING
    gc_refused = run_gc(pid, action="expire", retention_days=0, max_share=0.05, settings=kb_env)
    assert gc_refused["status"] == "cap_exceeded"
    assert gc_refused["expired_snapshots"] == []

    # Within cap: expire first, then purge in a separate run
    gc_exp = run_gc(pid, action="expire", retention_days=0, max_share=0.95, settings=kb_env)
    assert gc_exp["status"] == "ok"
    assert stale_snap in gc_exp["expired_snapshots"]

    gc_purge = run_gc(pid, action="purge", retention_days=0, max_share=0.95, settings=kb_env)
    assert gc_purge["status"] == "ok"
    assert stale_snap in gc_purge["purged_snapshots"]
    assert gc_purge["purged_orphan_embeddings"] == 1

    # Active snapshot is still intact & healthy
    assert reconcile_project(pid, repair=False, settings=kb_env)["status"] == "in-sync"


# ======================================================================
# §4 — Exact-Match Re-Verified Query Cache & Telemetry
# ======================================================================
def test_exact_query_cache_key_invalidation_and_reverification(kb_env, tmp_path: Path):
    repo = tmp_path / "cache_repo"
    commit = _make_wallet_repo(repo)
    pid = "proj_cache"

    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    short_commit = commit[:10]
    cite = f"apps/wallet/models.py:1-4@{short_commit}"

    # 1. Abstained / rejected answers are NEVER stored
    abstained = {"verdict": "abstained", "grounded": False, "answer": "No evidence found."}
    assert store_grounded_answer(pid, "Unknown?", "single", "nvidia", "m1", abstained, settings=kb_env) is False

    # 2. Grounded answer stores & replays ONLY after zero-LLM citation re-verification
    grounded = {
        "verdict": "grounded",
        "grounded": True,
        "answer": f"Settlement is defined in CodLedgerAccount [{cite}].",
        "valid_citations": [cite],
        "agents_invoked": ["qa_knowledge_agent"],
    }
    assert store_grounded_answer(pid, "Where is settlement?", "single", "nvidia", "m1", grounded, settings=kb_env) is True

    hit = lookup_verified_cache(pid, "  WHERE IS   settlement? ", "single", "nvidia", "m1", settings=kb_env)
    assert hit is not None
    assert hit["cache_hit"] is True
    assert hit["verification_mode"] == "cache_replay"

    # 3. Changing model_id or agent_mode misses cleanly
    assert lookup_verified_cache(pid, "Where is settlement?", "single", "nvidia", "m2", settings=kb_env) is None
    assert lookup_verified_cache(pid, "Where is settlement?", "team", "nvidia", "m1", settings=kb_env) is None

    # 4. Adding an approved glossary entry changes glossary_version -> cache MISS!
    add_glossary_entry(
        pid,
        "COD Wallet",
        maps_to=[{"kind": "symbol", "value": "CodLedgerAccount"}],
        approved_by="Pravin",
        settings=kb_env,
    )
    assert lookup_verified_cache(pid, "Where is settlement?", "single", "nvidia", "m1", settings=kb_env) is None

    # 5. Re-store under new glossary version, then corrupt line bounds -> re-verification rejects hit!
    bad_cite = f"apps/wallet/models.py:900-950@{short_commit}"
    bad_grounded = {
        "verdict": "grounded",
        "grounded": True,
        "answer": f"Fake lines [{bad_cite}].",
        "valid_citations": [bad_cite],
    }
    assert store_grounded_answer(pid, "Bad lines?", "single", "nvidia", "m1", bad_grounded, settings=kb_env) is True
    assert lookup_verified_cache(pid, "Bad lines?", "single", "nvidia", "m1", settings=kb_env) is None

    # 6. Telemetry tracks repeat rate using hashed questions only
    record_query_telemetry(pid, "Where is settlement?", "single", "nvidia", "m1", "grounded", total_ms=120.0, settings=kb_env)
    record_query_telemetry(pid, "where is settlement?", "single", "nvidia", "m1", "grounded", cache_hit=True, total_ms=15.0, settings=kb_env)
    stats = summarize_telemetry(pid, settings=kb_env)
    assert stats["total_queries"] == 2
    assert stats["unique_queries"] == 1
    assert stats["exact_repeat_rate"] == 0.5


# ======================================================================
# §5 — fast_model Provider Tier & Hinglish Query Rewrite
# ======================================================================
def test_fast_model_resolution_and_hinglish_rewrite(kb_env, monkeypatch: pytest.MonkeyPatch):
    reg = ProviderRegistry(settings=kb_env)
    prov, fast_mod = reg.resolve_llm_model(provider_name="nvidia", fast=True)
    assert prov == "nvidia"
    assert fast_mod == "nvidia/nemotron-3.5-bolt-e4b"

    prov_g, fast_g = reg.resolve_llm_model(provider_name="gemini", fast=True)
    assert prov_g == "gemini"
    assert fast_g == "gemini-2.5-flash-lite"

    # Hinglish rewrite must invoke get_fast_llm_client(), not heavy get_llm_client()
    fake_fast = MagicMock()
    fake_fast.complete.return_value = "Where is checkout discount calculated?"
    fake_reg = MagicMock()
    fake_reg.get_fast_llm_client.return_value = fake_fast

    cfg = SimpleNamespace(enable_hinglish_rewrite=True)
    rewritten = maybe_rewrite_hinglish_query("Checkout discount kaise calculate hota hai?", cfg, fake_reg)
    assert rewritten == "Where is checkout discount calculated?"
    fake_reg.get_fast_llm_client.assert_called_once()
    fake_reg.get_llm_client.assert_not_called()


# ======================================================================
# §6 — Multi-Turn Session Tool-Result Clearing
# ======================================================================
def test_chat_session_tool_result_clearing_reduces_tokens():
    from google.adk.sessions import InMemorySessionService
    from qa_agent.chat_session import KnowledgeChatSession

    async def _run():
        sess = KnowledgeChatSession(project_id="demo")
        sess._session_service = InMemorySessionService()
        await sess._session_service.create_session(
            app_name=sess.app_name, user_id=sess.user_id, session_id=sess.session_id
        )
        sess._session_created = True
        live_sess = await sess._get_live_session()

        # Add synthetic older events with bulky tool response + preserved user/final answer text
        bulky_payload = {"results": [{"excerpt": "x" * 4000}]}
        ev_user = SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="Where is payment?", function_response=None)]))
        ev_tool = SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text=None, function_response=SimpleNamespace(response=bulky_payload))]))
        ev_ans = SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="Payment is in pay.py [pay.py:1-5@abc].", function_response=None)]))
        ev_recent_1 = SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="Follow up?", function_response=None)]))
        ev_recent_2 = SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="Recent answer.", function_response=None)]))
        live_sess.events.extend([ev_user, ev_tool, ev_ans, ev_recent_1, ev_recent_2])

        cleared, before, after = await sess.clear_old_tool_results_async(token_trigger=100)
        assert cleared == 1
        assert before > 900
        assert after < before
        assert ev_tool.content.parts[0].function_response.response.get("_tool_result_cleared") is True
        # User question and final answer are untouched
        assert ev_user.content.parts[0].text == "Where is payment?"
        assert "pay.py:1-5@abc" in ev_ans.content.parts[0].text

    asyncio.run(_run())


# ======================================================================
# Review fixes: pack snapshot in the cache key, literal LIKE matching in glossary validation
# ======================================================================
def test_cache_key_includes_framework_pack_snapshot_and_glossary_escapes_like_wildcards(kb_env, tmp_path: Path):
    import json

    from src.frameworks.registry import pack_id
    from src.retrieval.query_cache import build_cache_key

    repo = tmp_path / "pack_key_repo"
    _make_wallet_repo(repo)
    pid = "proj_packkey"
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)

    # A user-typed `_` is matched literally: 'CodLedger_ccount' must NOT validate against 'CodLedgerAccount'
    with pytest.raises(ValueError, match="validation failed"):
        add_glossary_entry(pid, "wild card", maps_to=[{"kind": "symbol", "value": "CodLedger_ccount"}], settings=kb_env)

    pack = pack_id("magento2", "2.4.7")
    with get_connection(kb_env.database_url) as conn:
        snap = conn.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,)).fetchone()["active_snapshot_id"]
        conn.execute(
            "INSERT INTO projects (project_id, name, active_snapshot_id) VALUES (%s, %s, 1) "
            "ON CONFLICT (project_id) DO UPDATE SET active_snapshot_id = 1",
            (pack, pack),
        )
        conn.execute(
            "INSERT INTO facts (fact_id, project_id, snapshot_id, fact_type, subject_key, predicate, object_value, evidence_span) "
            "VALUES ('fw-magento', %s, %s, 'framework', 'magento2', 'detected', %s::jsonb, 'composer.json:1')",
            (pid, snap, json.dumps({"framework": "magento2", "version": "2.4.7"})),
        )
        conn.commit()
        key1, _, comps1 = build_cache_key(conn, pid, "q", "single", "nvidia", "m1", settings=kb_env)
        assert comps1["framework_pack_snapshots"] == [f"{pack}:1"]

        # A pack update does NOT flip the project snapshot, but it must change the cache key
        conn.execute("UPDATE projects SET active_snapshot_id = 2 WHERE project_id = %s", (pack,))
        conn.commit()
        key2, _, comps2 = build_cache_key(conn, pid, "q", "single", "nvidia", "m1", settings=kb_env)
    assert comps2["framework_pack_snapshots"] == [f"{pack}:2"]
    assert key1 != key2


# ======================================================================
# Production Stability Upgrades: split runner, Docker stack, nightly cron & auto-promotion, cold-start glossary
# ======================================================================
def test_playwright_runner_modular_split_and_parity():
    from src.execution import browser_session, checkout_executor, playwright_runner, price_math_oracle

    assert price_math_oracle.verify_price_integrity is playwright_runner.verify_price_integrity
    assert browser_session.ResponseCapture is playwright_runner.ResponseCapture
    assert browser_session.CheckoutFixture is playwright_runner.CheckoutFixture
    assert checkout_executor.HttpCheckoutDriver is playwright_runner.HttpCheckoutDriver
    assert checkout_executor.run_checkout_gate is playwright_runner.run_checkout_gate


def test_nightly_reconcile_scheduler_valid_until_and_post_test_auto_promotion(kb_env, tmp_path: Path):
    from fastapi.testclient import TestClient

    from src.ingestion.living_memory import record_lesson
    from src.qa_gen.test_feedback import record_test_run
    from src.webhook.app import NightlyReconcileScheduler, create_app

    repo = tmp_path / "auto_repo"
    commit = _make_wallet_repo(repo)
    pid = "proj_auto_ops"
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)

    # 1. Inject retired snapshot with active (valid_until IS NULL) stale unit -> run_gc expire closes valid_until
    with get_connection(kb_env.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO snapshots (project_id, status, trigger_type) VALUES (%s, 'failed', 'retired') RETURNING snapshot_id",
                (pid,),
            )
            ret_snap = int(cur.fetchone()["snapshot_id"])
            cur.execute(
                """
                INSERT INTO knowledge_units (
                    project_id, unit_id, snapshot_id, source_id, unit_type,
                    content, indexed_text, content_sha256, parser_version
                )
                SELECT project_id, 'stale_ku_1', %s, source_id, 'code_file', 'old', 'old', 'sha_old_1', 'test:1'
                FROM sources WHERE project_id = %s LIMIT 1
                """,
                (ret_snap, pid),
            )
        conn.commit()

    # Run via Webhook NightlyReconcileScheduler + /maintenance/reconcile endpoint
    kb_env.webhook_secret = "test_secret_123"
    app = create_app(settings=kb_env, hooks={})
    client = TestClient(app)
    r_unauth = client.post("/maintenance/reconcile")
    assert r_unauth.status_code == 401
    r_ok = client.post("/maintenance/reconcile", headers={"x-webhook-token": "test_secret_123"})
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert pid in body["projects"]
    assert ret_snap in body["projects"][pid]["gc_expire"]["expired_snapshots"]
    assert body["projects"][pid]["gc_expire"]["expired_valid_until_rows"]["knowledge_units"] == 1

    # Verify valid_until is closed on retired snapshot while active snapshot remains intact
    with get_connection(kb_env.database_url) as conn:
        row = conn.execute(
            "SELECT valid_until FROM knowledge_units WHERE project_id = %s AND unit_id = 'stale_ku_1'",
            (pid,),
        ).fetchone()
    assert row["valid_until"] is not None
    assert client.get("/health").json()["scheduler"]["last_run"] is not None

    # Also test scheduler helper directly
    sched = NightlyReconcileScheduler(kb_env)
    assert sched.enabled is True

    # 2. Post-test-run auto-promotion: 1/2 candidate lesson promoted to 2/2 when independent JUnit run passes
    kb_env.auto_promote_lessons = True
    first = record_lesson(
        pid,
        "wallet",
        symptom="COD fee rounded wrong on edge decimals",
        root_cause="Wallet fee used float division instead of integer minor units",
        fix="Use integer minor units in CodLedgerAccount.credit_settlement",
        evidence_span=f"apps/wallet/models.py:1-4@{commit[:10]}",
        test_ref="wallet::test_cod_fee_rounding",
        verified_by_test=True,
        run_id="run_fix_1",
        commit_sha="commit_a",
        observed_at="2026-12-01T10:00:00+00:00",
        settings=kb_env,
    )
    assert first["status"] == "candidate"
    assert first["confirmation_count"] == 1

    junit_pass = '<testsuite tests="1"><testcase classname="wallet" name="test_cod_fee_rounding"/></testsuite>'
    fb = record_test_run(
        pid,
        junit_pass,
        label="nightly_pass_2",
        commit_sha="commit_b",
        settings=kb_env,
    )
    assert len(fb["lesson_promotions"]) == 1
    assert fb["lesson_promotions"][0]["status"] == "admitted"
    assert fb["lesson_promotions"][0]["confirmation_count"] == 2
    assert (kb_env.wiki_dir / pid / "lessons" / "wallet.md").exists()


def test_glossary_auto_draft_solves_cold_start_with_composer_schema_and_brd(kb_env, tmp_path: Path):
    import json

    repo = tmp_path / "coldstart_repo"
    _make_wallet_repo(repo)
    pid = "proj_coldstart"
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)

    # Inject Composer custom module, Schema db_table + state_machine, and BRD outline heading
    with get_connection(kb_env.database_url) as conn:
        snap = int(
            conn.execute("SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,)).fetchone()[
                "active_snapshot_id"
            ]
        )
        src_id = conn.execute(
            "SELECT source_id FROM sources WHERE project_id = %s LIMIT 1", (pid,)
        ).fetchone()["source_id"]

        conn.execute(
            """
            INSERT INTO facts (fact_id, project_id, snapshot_id, fact_type, subject_key, predicate, object_value, evidence_span)
            VALUES
              ('f_comp', %s, %s, 'composer_package', 'acme/module-rto-penalty', 'custom_module',
               %s::jsonb, 'apps/wallet/models.py:1'),
              ('f_tbl', %s, %s, 'db_table', 'cod_settlement_ledger', 'defined_in',
               %s::jsonb, 'apps/wallet/models.py:1')
            """,
            (
                pid,
                snap,
                json.dumps({"module": "Acme_RtoPenalty", "path": "apps/wallet/models.py", "tier": "custom_module"}),
                pid,
                snap,
                json.dumps({"table": "cod_settlement_ledger", "sources": ["sql"]}),
            ),
        )
        conn.execute(
            """
            INSERT INTO outline_nodes (node_id, project_id, snapshot_id, source_id, section_number, title, level, page_start, page_end, is_generated)
            VALUES ('brd_h1', %s, %s, %s, '3.2', '3.2 Cash Settlement Ledger Flow', 2, 1, 2, FALSE)
            """,
            (pid, snap, src_id),
        )
        conn.commit()

    out = propose_glossary_entries(pid, limit=40, settings=kb_env)
    entries = {e["term"]: e for e in list_glossary_entries(pid, settings=kb_env)}
    assert out["by_source"]["composer"] >= 1
    assert out["by_source"]["schema"] >= 1
    assert out["by_source"]["brd"] >= 1
    assert "acme rto penalty" in entries
    assert "cod settlement ledger" in entries
    assert "cash settlement ledger flow" in entries
    assert all(e["status"] == "proposed" for e in entries.values())


def test_framework_pack_index_uses_single_bulk_embedding_pass(kb_env, tmp_path: Path):
    from src.frameworks.pack_index import index_pack
    from src.frameworks.registry import get_seed, pack_dir, pages_dir
    from src.frameworks.snapshots import SnapshotStore
    from src.providers.embeddings import BaseEmbedder

    calls: list[int] = []

    class _SpyBulkEmbedder(BaseEmbedder):
        provider_name = "spy"
        model_name = "bulk-1"
        dimensions = 8

        def embed_texts(self, texts, input_type="passage"):
            calls.append(len(texts))
            return [[0.1] * 8 for _ in texts]

    class _SpyRegistry:
        def get_embedder(self, **kwargs):
            return _SpyBulkEmbedder()

    seed = get_seed("django")
    assert seed is not None
    pdir = pack_dir("django", "4.2", kb_env)
    pdir.mkdir(parents=True, exist_ok=True)
    # Create 35 markdown pages (> old 24 micro-batch size) -> must embed in ONE bulk call, NOT 24 + 11!
    for idx in range(35):
        (pdir / f"topic_{idx:02d}.md").write_text(
            f"# Topic {idx}\nDetailed Django documentation passage {idx}.\n",
            encoding="utf-8",
        )
    store = SnapshotStore(pages_dir("django", "4.2", kb_env), seed)
    res = index_pack("django", "4.2", store, settings=kb_env, registry=_SpyRegistry())
    assert res["units"] == 35
    assert res["embeddings"] == "ready"
    assert calls == [35]  # single bulk call rather than 24-unit micro-loops!
