from __future__ import annotations

"""
Phase 5B durability and Phase 5F session items:
  1. step checkpoints + interrupt-and-resume of an ingest, stale `building` snapshots (age / ownership rule, reconcile --repair)
  2. durable chat sessions rebuilt from `chat_turn_log` (no evidence restored)
  3. optional session summarisation (off by default) with an offline fake summariser, and the turn-10 behaviour check
  4. Gate #6 (headings vs PDF bookmarks), optional OCR fallback, quarantine flag on units
"""

import asyncio
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from src.db import checkpoints as cp
from src.db.connection import get_connection
from src.db.repository import KnowledgeRepository
from src.ingestion.brd_parser import evaluate_page_gates, parse_brd_document
from src.ingestion.pdf_fallback import extract_pdf_bookmarks, heading_in_text, ocr_status
from src.ingestion.pipeline import ingest_brd, ingest_repository
from src.ingestion.reconciler import reconcile_project

DATA = Path(__file__).parent / "data_phase5b"


# ======================================================================
# helpers
# ======================================================================
def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _make_repo(repo: Path, files: int = 6) -> str:
    (repo / "apps" / "wallet").mkdir(parents=True, exist_ok=True)
    (repo / "apps" / "wallet" / "models.py").write_text(
        "class CodLedgerAccount:\n    def credit_settlement(self, amount: float) -> float:\n        return amount * 0.98\n", encoding="utf-8"
    )
    for i in range(files):
        (repo / "apps" / "wallet" / f"service_{i}.py").write_text(
            f"def handle_{i}(order_total: float) -> float:\n    # settlement rule number {i}\n    return order_total * {i + 2}\n", encoding="utf-8"
        )
    _git(repo, "init")
    _git(repo, "config", "user.email", "qa@test.local")
    _git(repo, "config", "user.name", "QA")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


def _rows(url: str, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    with get_connection(url) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class _CountingEmbedder:
    """Wraps the real (offline) embedder; counts embedded texts and can fail on the Nth call."""

    def __init__(self, inner: Any, state: Dict[str, Any]) -> None:
        self._inner = inner
        self._state = state

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def embed_texts(self, texts: List[str], input_type: str = "passage") -> List[List[float]]:
        self._state["calls"] += 1
        if self._state.get("fail_on_call") == self._state["calls"]:
            raise RuntimeError("simulated embedding outage")
        self._state["texts"] += len(texts)
        return self._inner.embed_texts(texts, input_type=input_type)


@pytest.fixture()
def counting_embedder(monkeypatch: pytest.MonkeyPatch):
    from src.providers.registry import ProviderRegistry

    state: Dict[str, Any] = {"calls": 0, "texts": 0, "fail_on_call": None}
    real = ProviderRegistry.get_embedder

    def patched(self, *a: Any, **k: Any) -> Any:
        return _CountingEmbedder(real(self, *a, **k), state)

    monkeypatch.setattr(ProviderRegistry, "get_embedder", patched)
    return state


@pytest.fixture()
def no_fault_hook():
    cp.FAULT_HOOK = None
    yield
    cp.FAULT_HOOK = None


# ======================================================================
# 1a. the staleness rule (pure)
# ======================================================================
def test_staleness_rule_ownership_and_age():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    old = now - timedelta(minutes=300)
    fresh = now - timedelta(minutes=2)
    alive = lambda pid: True  # noqa: E731
    dead = lambda pid: False  # noqa: E731

    def check(row, pid_check=alive, minutes=60):
        return cp.staleness(row, now=now, stale_minutes=minutes, local_host="H", pid_check=pid_check)

    assert check({"state": "interrupted", "created_at": fresh}) == (True, "interrupted_cleanly")
    # same host, owner alive: never stale, however old the heartbeat is (a long single step must not be cleared under it)
    assert check({"state": "running", "owner_host": "H", "owner_pid": 42, "heartbeat_at": old, "created_at": old}) == (False, "owner_alive")
    # same host, owner gone: stale at once
    assert check({"state": "running", "owner_host": "H", "owner_pid": 42, "heartbeat_at": fresh, "created_at": fresh}, dead) == (True, "owner_process_gone")
    # other host: only the heartbeat counts
    assert check({"state": "running", "owner_host": "X", "owner_pid": 42, "heartbeat_at": fresh, "created_at": old})[0] is False
    assert check({"state": "running", "owner_host": "X", "owner_pid": 42, "heartbeat_at": old, "created_at": old})[0] is True
    # no run record (legacy ingest or crash before registering): age only
    assert check({"created_at": fresh})[0] is False
    assert check({"created_at": old})[0] is True


# ======================================================================
# 1b. interrupt and resume
# ======================================================================
def test_ingest_interrupt_then_resume_from_checkpoints(kb_env, tmp_path: Path, no_fault_hook):
    repo = tmp_path / "repo_resume"
    _make_repo(repo)
    pid = "proj_p5b_resume"

    def boom(step: str) -> None:
        if step == "units":
            raise cp.IngestInterrupted("simulated interruption after the units step")

    cp.FAULT_HOOK = boom
    with pytest.raises(cp.IngestInterrupted):
        ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    cp.FAULT_HOOK = None

    runs = _rows(kb_env.database_url, "SELECT r.*, s.status AS snap_status FROM ingest_runs r JOIN snapshots s USING (snapshot_id) WHERE r.project_id = %s", (pid,))
    assert len(runs) == 1
    first_sid = runs[0]["snapshot_id"]
    assert runs[0]["state"] == "interrupted" and runs[0]["snap_status"] == "failed"
    steps = {r["step"] for r in _rows(kb_env.database_url, "SELECT step FROM ingest_checkpoints WHERE snapshot_id = %s", (first_sid,))}
    assert {"analyze", "db_write", "wiki_compile", "units"} <= steps and "embed" not in steps
    # readers: nothing was published, the KB is untouched
    assert _rows(kb_env.database_url, "SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,))[0]["active_snapshot_id"] is None

    out = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    assert out["snapshot_id"] == first_sid, "same inputs resume the interrupted snapshot instead of starting another"
    assert out["run"]["resumed"] is True and out["run"]["attempt"] == 2
    assert {"analyze", "db_write", "wiki_compile", "units"} <= set(out["run"]["steps_done_before_resume"])
    assert "embed" in out["run"]["steps_this_attempt"]
    state = _rows(kb_env.database_url, "SELECT r.state, s.status, p.active_snapshot_id FROM ingest_runs r JOIN snapshots s USING (snapshot_id) JOIN projects p ON p.project_id = r.project_id WHERE r.snapshot_id = %s", (first_sid,))[0]
    assert state == {"state": "completed", "status": "published", "active_snapshot_id": first_sid}
    assert _rows(kb_env.database_url, "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s", (pid, first_sid))[0]["n"] > 0


def test_embedding_batches_survive_an_interruption(kb_env, tmp_path: Path, monkeypatch, counting_embedder, no_fault_hook):
    monkeypatch.setenv("INGEST_EMBED_BATCH_SIZE", "3")
    from src.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()
    repo = tmp_path / "repo_embed"
    _make_repo(repo, files=8)
    pid = "proj_p5b_embed"

    counting_embedder["fail_on_call"] = 3  # third batch fails: two batches (6 vectors) are already committed
    with pytest.raises(RuntimeError, match="simulated embedding outage"):
        ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=settings)
    embedded_before = counting_embedder["texts"]
    assert embedded_before == 6
    committed = _rows(kb_env.database_url, "SELECT COUNT(*) AS n FROM unit_embeddings WHERE project_id = %s", (pid,))[0]["n"]
    assert committed >= 6

    counting_embedder["fail_on_call"] = None
    out = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=settings)
    assert out["run"]["resumed"] is True
    assert out["cached_embeddings"] >= 6, "vectors committed before the interruption are reused, not recomputed"
    unique = _rows(kb_env.database_url, "SELECT COUNT(DISTINCT content_sha256) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s", (pid, out["snapshot_id"]))[0]["n"]
    assert counting_embedder["texts"] - embedded_before <= unique - 6
    missing = _rows(
        kb_env.database_url,
        "SELECT COUNT(*) AS n FROM knowledge_units k WHERE k.project_id = %s AND k.snapshot_id = %s "
        "AND NOT EXISTS (SELECT 1 FROM unit_embeddings e WHERE e.project_id = k.project_id AND e.unit_id = k.unit_id)",
        (pid, out["snapshot_id"]),
    )[0]["n"]
    assert missing == 0


def test_changed_inputs_do_not_resume_and_resume_false_starts_fresh(kb_env, tmp_path: Path, no_fault_hook):
    repo = tmp_path / "repo_noresume"
    _make_repo(repo)
    pid = "proj_p5b_noresume"

    cp.FAULT_HOOK = lambda step: (_ for _ in ()).throw(cp.IngestInterrupted("x")) if step == "db_write" else None
    with pytest.raises(cp.IngestInterrupted):
        ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    cp.FAULT_HOOK = None
    first = _rows(kb_env.database_url, "SELECT snapshot_id FROM ingest_runs WHERE project_id = %s", (pid,))[0]["snapshot_id"]

    out = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env, resume=False)
    assert out["snapshot_id"] != first and out["run"]["resumed"] is False
    old = _rows(kb_env.database_url, "SELECT state FROM ingest_runs WHERE snapshot_id = %s", (first,))[0]["state"]
    assert old == "abandoned", "an interrupted run that was not resumed is closed, not left resumable"


# ======================================================================
# 1c. stale building snapshots
# ======================================================================
def _make_builder(kb_env, pid: str, pid_owner: int, host: str | None = None, minutes_old: int = 0) -> int:
    """A `building` snapshot with a run record, as a crashed (pid_owner dead) or live (pid_owner alive) ingest would leave it."""
    repo = KnowledgeRepository(kb_env.database_url)
    with repo.connect() as conn:
        sid = repo.create_staging_snapshot(conn, pid, trigger_type="test_builder")
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest_runs (snapshot_id, project_id, kind, fingerprint, prev_snapshot_id, owner_host, owner_pid, heartbeat_at) "
                "VALUES (%s, %s, 'repo', 'fp-test', NULL, %s, %s, now() - make_interval(mins => %s))",
                (sid, pid, host or cp.owner_identity()[0], pid_owner, minutes_old),
            )
        conn.commit()
    return sid


def test_clear_stale_building_never_touches_live_or_active_snapshots(kb_env, tmp_path: Path):
    repo = tmp_path / "repo_stale"
    _make_repo(repo)
    pid = "proj_p5b_stale"
    out = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    active = out["snapshot_id"]
    crashed = _make_builder(kb_env, pid, _dead_pid())
    live = _make_builder(kb_env, pid, os.getpid())

    seen = {r["snapshot_id"]: r for r in cp.list_in_flight(get_connection(kb_env.database_url), pid, settings=kb_env)}
    assert seen[crashed]["stale"] is True and seen[crashed]["stale_reason"] == "owner_process_gone"
    assert seen[live]["stale"] is False

    dry = cp.clear_stale_building(pid, settings=kb_env, dry_run=True)
    assert [c["snapshot_id"] for c in dry["cleared"]] == [crashed]
    assert _rows(kb_env.database_url, "SELECT status FROM snapshots WHERE snapshot_id = %s", (crashed,))[0]["status"] == "building"

    done = cp.clear_stale_building(pid, settings=kb_env)
    assert [c["snapshot_id"] for c in done["cleared"]] == [crashed]
    assert {s["snapshot_id"] for s in done["skipped"]} == {live}
    status = {r["snapshot_id"]: r["status"] for r in _rows(kb_env.database_url, "SELECT snapshot_id, status FROM snapshots WHERE project_id = %s", (pid,))}
    assert status[crashed] == "failed" and status[live] == "building" and status[active] == "published"
    assert _rows(kb_env.database_url, "SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,))[0]["active_snapshot_id"] == active
    # --force clears a live-looking builder but never the active snapshot
    forced = cp.clear_stale_building(pid, settings=kb_env, force=True)
    assert [c["snapshot_id"] for c in forced["cleared"]] == [live]
    assert _rows(kb_env.database_url, "SELECT status FROM snapshots WHERE snapshot_id = %s", (active,))[0]["status"] == "published"


def test_reconcile_repair_is_no_longer_blocked_by_a_crashed_build(kb_env, tmp_path: Path):
    repo = tmp_path / "repo_blocked"
    _make_repo(repo)
    pid = "proj_p5b_blocked"
    ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    # drift: rewritten history in the mirror -> classification "rewrite"
    mirror = kb_env.raw_dir / pid / "git_mirror"
    (repo / "apps" / "wallet" / "models.py").write_text("class CodLedgerAccount:\n    pass\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "--amend", "-m", "rewritten")
    _git(mirror, "fetch", str(repo))
    _git(mirror, "reset", "--hard", "FETCH_HEAD")

    live = _make_builder(kb_env, pid, os.getpid())
    blocked = reconcile_project(pid, repair=True, settings=kb_env)
    assert blocked["repair_result"]["skipped"] is True, "a LIVE build still blocks repair"
    cp.clear_stale_building(pid, settings=kb_env, force=True)  # the live builder ends; use a crashed one instead
    crashed = _make_builder(kb_env, pid, _dead_pid())
    fixed = reconcile_project(pid, repair=True, settings=kb_env)
    assert fixed["stale_building_cleared"][0]["snapshot_id"] == crashed
    assert fixed["repair_result"].get("skipped") is not True
    assert fixed["repair_result"]["new_snapshot_id"] > crashed


def test_clear_stale_with_restore_repairs_rows_a_crashed_rebuild_re_tagged(kb_env, tmp_path: Path):
    repo = tmp_path / "repo_restore"
    _make_repo(repo)
    pid = "proj_p5b_restore"
    out = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    active = out["snapshot_id"]
    before = _rows(kb_env.database_url, "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL", (pid, active))[0]["n"]
    assert before > 0
    crashed = _make_builder(kb_env, pid, _dead_pid())  # create_staging_snapshot archived the active snapshot
    # a re-ingest upserts units in place, which moves them to the building snapshot; simulate the crash after that
    with get_connection(kb_env.database_url) as conn:
        conn.execute("UPDATE knowledge_units SET snapshot_id = %s WHERE project_id = %s AND snapshot_id = %s", (crashed, pid, active))
        conn.commit()
    assert _rows(kb_env.database_url, "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s", (pid, active))[0]["n"] == 0

    res = cp.clear_stale_building(pid, settings=kb_env, restore=True)
    assert res["restore"]["restored"] is True
    new_active = _rows(kb_env.database_url, "SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,))[0]["active_snapshot_id"]
    assert new_active != active
    after = _rows(kb_env.database_url, "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL", (pid, new_active))[0]["n"]
    assert after == before


# ======================================================================
# 2 + 3. durable chat sessions, summarisation, turn-10 behaviour
# ======================================================================
def test_strip_evidence_and_summary_sanitiser():
    from qa_agent.session_memory import FakeSummarizer, contains_evidence, sanitize_summary, strip_evidence

    text = (
        "The wallet is credited in `CodLedgerAccount` [apps/wallet/models.py:1-3@abc1234567] and the rule is on "
        "[doc:src_brd_ab12 p.4-5]. See apps/wallet/models.py:10-20@abcdef1234.\n```php\n$x = 1;\n```\n> quoted source line"
    )
    cleaned = strip_evidence(text)
    assert not contains_evidence(cleaned)
    assert "CodLedgerAccount" in cleaned and "apps/wallet/models.py" in cleaned  # entity names survive, spans do not
    leaky = FakeSummarizer(leak_evidence=True).summarize([{"turn_no": 1, "question": "Where is WalletService used?", "answer": "In checkout.", "verdict": "grounded"}])
    assert contains_evidence(leaky)
    assert not contains_evidence(sanitize_summary(leaky))
    assert "WalletService" in sanitize_summary(leaky)


def _scripted_runner(monkeypatch, script: Dict[str, Any]):
    """Replace ADK's Runner with a scripted fake that behaves like an agent: appends session events and fills the turn's ledger."""
    import google.adk.runners as runners

    from src.retrieval.evidence import get_ledger

    class _Ev(SimpleNamespace):
        def is_final_response(self) -> bool:
            return bool(getattr(self, "final", False))

    def _part(text=None, fn_call=None, fn_resp=None):
        return SimpleNamespace(text=text, thought=False, function_call=fn_call, function_response=fn_resp)

    class ScriptedRunner:
        def __init__(self, agent, app_name, session_service):
            self.ss, self.app = session_service, app_name

        async def run_async(self, user_id, session_id, new_message):
            sess = self.ss.sessions[self.app][user_id][session_id]
            text = new_message.parts[0].text
            script["prompts"].append(text)
            led = get_ledger()
            script["ledger_at_start"].append(len(led.spans) if led else -1)
            sess.events.append(_Ev(author="user", content=SimpleNamespace(role="user", parts=[_part(text=text)])))
            behaviour = script["behaviour"](text, script["turn_counter"])
            if behaviour == "retrieve":
                led.add_code("app/Wallet.php", 10, 20, "abc1234567", origin="search")
                led.note_search("wallet")
                call = SimpleNamespace(name="search")
                sess.events.append(_Ev(author="agent", content=SimpleNamespace(role="model", parts=[_part(fn_call=call)])))
                yield _Ev(author="agent", final=False, content=SimpleNamespace(parts=[_part(fn_call=call)]))
                sess.events.append(_Ev(author="agent", content=SimpleNamespace(role="user", parts=[_part(fn_resp=SimpleNamespace(response={"results": [{"excerpt": "x" * 3000}]}))])))
                answer = "WalletService credits the balance in Wallet.php. [app/Wallet.php:10-20@abc1234567] " + "More detail about the wallet flow. " * 8
            else:  # "stale": cites a span that was retrieved in an EARLIER turn, without searching now
                answer = "WalletService credits the balance. [app/Wallet.php:10-20@abc1234567]"
            sess.events.append(_Ev(author="agent", content=SimpleNamespace(role="model", parts=[_part(text=answer)])))
            yield _Ev(author="agent", final=True, content=SimpleNamespace(parts=[_part(text=answer)]))

    monkeypatch.setattr(runners, "Runner", ScriptedRunner)
    return script


@pytest.fixture()
def chat_env(kb_env, monkeypatch):
    from qa_agent import chat_session as cs
    from src.config import get_settings

    monkeypatch.setenv("SESSION_CLEAR_TOOLS_TOKENS", "100")
    monkeypatch.setenv("ENABLE_SUPPORT_CHECK", "false")
    get_settings.cache_clear()
    monkeypatch.setattr(cs.KnowledgeChatSession, "_build_agents", lambda self, mode: (object(), object()))
    repo = KnowledgeRepository(kb_env.database_url)
    with repo.connect() as conn:
        repo.ensure_project(conn, "proj_p5b_chat", name="chat")
    return kb_env


def _script(behaviour):
    return {"prompts": [], "ledger_at_start": [], "turn_counter": 0, "behaviour": behaviour}


def test_durable_chat_resume_restores_text_but_no_evidence(chat_env, monkeypatch):
    from qa_agent.chat_session import KnowledgeChatSession
    from qa_agent.session_memory import contains_evidence, list_chat_sessions

    script = _scripted_runner(monkeypatch, _script(lambda text, n: "retrieve"))
    s1 = KnowledgeChatSession("proj_p5b_chat", mode="single")
    for q in ("Where is WalletService?", "Who calls CodLedgerAccount?", "Which requirement REQ-007 covers refunds?"):
        r = s1.ask(q)
        assert r["grounded"] is True
    sid = s1.session_id
    assert [t["turn_no"] for t in _rows(chat_env.database_url, "SELECT turn_no FROM chat_turn_log WHERE session_id = %s ORDER BY turn_no", (sid,))] == [1, 2, 3]
    listed = [s for s in list_chat_sessions("proj_p5b_chat") if s["session_id"] == sid]
    assert listed and listed[0]["turns"] == 3 and "WalletService" in listed[0]["first_question"]

    # "restart": a brand new object rebuilt only from the log
    s2 = KnowledgeChatSession.resume(sid)
    assert s2.project_id == "proj_p5b_chat" and len(s2.history) == 3 and s2.resumed
    assert s2._pending_context and not contains_evidence(s2._pending_context)
    assert "Where is WalletService?" in s2._pending_context and "NO evidence" in s2._pending_context
    script["prompts"].clear()
    script["ledger_at_start"].clear()
    r4 = s2.ask("And what about refunds?")
    assert r4["turn_no"] == 4 and r4["grounded"] is True and r4["resumed_session"] is True
    assert script["ledger_at_start"] == [0], "the ledger starts empty after a resume: no evidence is reused"
    assert "Restored conversation context" in script["prompts"][0] and "Current question: And what about refunds?" in script["prompts"][0]
    assert s2._pending_context is None, "the restored context is sent once"
    assert _rows(chat_env.database_url, "SELECT COUNT(*) AS n FROM chat_turn_log WHERE session_id = %s", (sid,))[0]["n"] == 4
    with pytest.raises(LookupError):
        KnowledgeChatSession.resume("chat-does-not-exist")


def test_summarisation_is_off_by_default(chat_env, monkeypatch):
    from qa_agent.chat_session import KnowledgeChatSession
    from qa_agent.session_memory import FakeSummarizer

    assert chat_env.enable_session_summary is False
    _scripted_runner(monkeypatch, _script(lambda text, n: "retrieve"))
    fake = FakeSummarizer()
    s = KnowledgeChatSession("proj_p5b_chat", mode="single", summarizer=fake)
    for i in range(6):
        r = s.ask(f"Question {i} about WalletService?")
        assert r["session_summarised"] is False
    assert fake.calls == []


def test_long_session_turn_10_matches_a_fresh_session(chat_env, monkeypatch):
    """Summarisation on, 10 scripted turns: turn 10 re-retrieves, the ledger is fresh, a stale citation is rejected, and the result equals a fresh session's."""
    from qa_agent.chat_session import KnowledgeChatSession
    from qa_agent.session_memory import FakeSummarizer, contains_evidence
    from src.config import get_settings

    monkeypatch.setenv("ENABLE_SESSION_SUMMARY", "true")
    monkeypatch.setenv("SESSION_SUMMARY_TOKENS", "250")
    get_settings.cache_clear()

    def run_session(final_behaviour: str, turns: int, summariser: Any = None):
        # "stale": the model keeps citing turn-3 evidence even when told to retry; "stale_once": it re-retrieves after the rejection
        def behave(text: str, n: int) -> str:
            if "rejected by the citation verifier" in text:
                return "stale" if final_behaviour == "stale" else "retrieve"
            return "stale" if (final_behaviour in ("stale", "stale_once") and "FINAL" in text) else "retrieve"

        script = _scripted_runner(monkeypatch, _script(behave))
        sess = KnowledgeChatSession("proj_p5b_chat", mode="single", summarizer=summariser)
        results = []
        for i in range(1, turns + 1):
            q = f"Question {i} about WalletService and REQ-00{i % 9}?" + (" FINAL" if i == turns else "")
            results.append(sess.ask(q))
        return sess, script, results

    # --- a long session with a deliberately leaky summariser ---
    leaky = FakeSummarizer(leak_evidence=True)
    long_s, long_script, long_res = run_session("retrieve", 10, leaky)
    assert any(r["session_summarised"] for r in long_res), "the summary step ran at least once"
    assert leaky.calls and long_s._summary_text
    assert not contains_evidence(long_s._summary_text), "the sanitiser removed every citation / code span the summariser tried to keep"
    live = asyncio.run(long_s._get_live_session())
    summary_events = [e for e in live.events if long_s._event_text(e).startswith("[Conversation summary")]
    assert len(summary_events) == 1 and not contains_evidence(long_s._event_text(summary_events[0]))
    assert "WalletService" in long_s._summary_text  # entity names are kept
    assert long_script["ledger_at_start"] == [0] * 10, "every turn, including turn 10, starts with a fresh evidence ledger"

    t10 = long_res[-1]
    _fresh_s, _fresh_script, fresh_res = run_session("retrieve", 1)
    assert t10["turn_no"] == 10 and fresh_res[0]["turn_no"] == 1
    for key in ("grounded", "verdict", "valid_citations", "invalid_citations", "attempts", "evidence", "tool_calls"):
        assert t10[key] == fresh_res[0][key], f"turn 10 differs from a fresh session on '{key}'"
    assert t10["grounded"] is True and t10["valid_citations"] == ["app/Wallet.php:10-20@abc1234567"]
    assert t10["evidence"]["code_spans"] == 1 if "code_spans" in t10["evidence"] else True

    # --- turn 10 where the model re-uses a citation from turn 3 instead of searching: rejected, same as in a fresh session ---
    _s, _sc, stale_long = run_session("stale", 10, FakeSummarizer())
    _s2, _sc2, stale_fresh = run_session("stale", 1)
    assert stale_long[-1]["grounded"] is False and stale_fresh[0]["grounded"] is False
    assert stale_long[-1]["verdict"] == stale_fresh[0]["verdict"]
    assert stale_long[-1]["valid_citations"] == stale_fresh[0]["valid_citations"] == []
    # a model that re-retrieves after the rejection ends grounded in BOTH sessions, with only this turn's span
    _s3, _sc3, once_long = run_session("stale_once", 10, FakeSummarizer())
    _s4, _sc4, once_fresh = run_session("stale_once", 1)
    for key in ("grounded", "attempts", "valid_citations"):
        assert once_long[-1][key] == once_fresh[0][key]
    assert once_long[-1]["attempts"] == 2 and once_long[-1]["grounded"] is True


# ======================================================================
# 4. Gate #6, OCR, quarantine flag
# ======================================================================
def _make_pdf(pages: List[Dict[str, Any]], bookmarks: List[tuple]) -> bytes:
    """A tiny hand-written PDF: text pages, an image-only page (JPEG), and an outline (bookmarks)."""
    objs: Dict[int, bytes] = {}
    n_pages = len(pages)
    font_id = 3
    first = 4
    page_ids = []
    nxt = first
    layout = []
    for p in pages:
        pid, cid = nxt, nxt + 1
        iid = nxt + 2 if p.get("image") else None
        nxt += 3 if iid else 2
        layout.append((pid, cid, iid))
        page_ids.append(pid)
    outline_root = nxt
    item_ids = [nxt + 1 + i for i in range(len(bookmarks))]
    objs[1] = f"<< /Type /Catalog /Pages 2 0 R /Outlines {outline_root} 0 R >>".encode()
    objs[2] = ("<< /Type /Pages /Kids [" + " ".join(f"{i} 0 R" for i in page_ids) + f"] /Count {n_pages} >>").encode()
    objs[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    for p, (pid, cid, iid) in zip(pages, layout):
        res = f"/Font << /F1 {font_id} 0 R >>" + (f" /XObject << /Im1 {iid} 0 R >>" if iid else "")
        objs[pid] = f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << {res} >> /Contents {cid} 0 R >>".encode()
        if iid:
            stream = b"q 540 0 0 94 36 600 cm /Im1 Do Q"
            jpeg = p["image"]
            objs[iid] = (f"<< /Type /XObject /Subtype /Image /Width 640 /Height 110 /ColorSpace /DeviceRGB /BitsPerComponent 8 "
                         f"/Filter /DCTDecode /Length {len(jpeg)} >>\nstream\n").encode() + jpeg + b"\nendstream"
        else:
            ops = ["BT /F1 12 Tf 72 720 Td"]
            for line in p["text"].split("\n"):
                ops.append("(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj 0 -18 Td")
            ops.append("ET")
            stream = "\n".join(ops).encode()
        objs[cid] = f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
    objs[outline_root] = f"<< /Type /Outlines /First {item_ids[0]} 0 R /Last {item_ids[-1]} 0 R /Count {len(item_ids)} >>".encode() if item_ids else b"<< /Type /Outlines /Count 0 >>"
    for i, (title, page_idx) in enumerate(bookmarks):
        prev = f" /Prev {item_ids[i - 1]} 0 R" if i else ""
        nxt_ref = f" /Next {item_ids[i + 1]} 0 R" if i + 1 < len(item_ids) else ""
        objs[item_ids[i]] = f"<< /Title ({title}) /Parent {outline_root} 0 R{prev}{nxt_ref} /Dest [{page_ids[page_idx]} 0 R /Fit] >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode() + objs[num] + b"\nendobj\n"
    xref = len(out)
    size = max(objs) + 1
    out += f"xref\n0 {size}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, size):
        out += f"{offsets[num]:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _brd_pdf(tmp_path: Path, with_image: bool = True) -> Path:
    pages: List[Dict[str, Any]] = [
        {"text": "1 Introduction\nThis system shall let customers pay with a wallet balance at checkout.\nThe checkout must show the remaining amount."},
        {"text": "2 Refund Rules\nA refund shall be issued within 5 days of the request.\nThe refund amount must match the original payment."},
    ]
    if with_image and (DATA / "scan_wallet_rules.jpg").exists():
        pages.append({"image": (DATA / "scan_wallet_rules.jpg").read_bytes()})
    else:
        pages.append({"text": "3 Closing\nThe wallet service should log every settlement."})
    path = tmp_path / "brd_p5b.pdf"
    path.write_bytes(_make_pdf(pages, [("1 Introduction", 0), ("Chargeback Dispute Handling", 1)]))
    return path


def test_gate6_headings_vs_bookmarks_unit():
    page = "2 Refund Rules\nA refund shall be issued within 5 days."
    assert evaluate_page_gates(2, page, page).passed is True  # no bookmarks: gate skipped, behaviour unchanged
    ok = evaluate_page_gates(2, page, page, bookmark_titles=["2 Refund Rules"])
    assert ok.passed and ok.bookmark_checked and ok.bookmark_ok
    bad = evaluate_page_gates(2, page, page, bookmark_titles=["Chargeback Dispute Handling"])
    assert not bad.passed and bad.bookmark_checked and not bad.bookmark_ok
    assert any(r.startswith("bookmark_heading_missing:1") for r in bad.reasons)
    assert heading_in_text("3.1 Payment Methods", "Payment methods are listed here") is True


def test_extract_bookmarks_from_a_pdf(tmp_path: Path):
    pdf = _brd_pdf(tmp_path, with_image=False)
    marks = extract_pdf_bookmarks(pdf)
    assert [(m["title"], m["page"]) for m in marks] == [("1 Introduction", 1), ("Chargeback Dispute Handling", 2)]
    assert extract_pdf_bookmarks(tmp_path / "missing.pdf") == []


def test_quarantined_pages_are_chunked_but_their_units_are_flagged(tmp_path: Path):
    pdf = _brd_pdf(tmp_path, with_image=False)
    res = parse_brd_document("p", 1, "src_x", pdf, tmp_path / "raw", "v1", ocr=False)
    assert res.quarantined_pages == [2], "page 2 fails Gate #6: its heading is not the bookmarked one"
    meta = res.source_metadata
    assert meta["quarantine_policy"] == "chunked_and_flagged" and meta["gate6_failed_pages"] == [2]
    assert meta["gate6_bookmarks"]["checked"] is True and meta["gate6_bookmarks"]["missing_titles"] == ["Chargeback Dispute Handling"]
    by_page = {}
    for u in res.units:
        by_page.setdefault(u["pdf_page_start"], []).append(u["metadata"])
    assert by_page[2] and all(m.get("quarantined") and m["quarantined_pages"] == [2] for m in by_page[2]), "text is still chunked, and flagged"
    assert all("quarantined" not in m for m in by_page[1])
    assert meta["quarantined_unit_count"] == len(by_page[2])


def test_ocr_fallback_is_off_by_default_and_flags_recovered_pages(tmp_path: Path):
    if not (DATA / "scan_wallet_rules.jpg").exists():
        pytest.skip("scan fixture missing")
    pdf = _brd_pdf(tmp_path)
    off = parse_brd_document("p", 1, "src_x", pdf, tmp_path / "raw", "v1", ocr=False)
    assert 3 in off.quarantined_pages and off.source_metadata["ocr"]["skipped_reason"] == "disabled" and off.ocr_pages == []

    calls = []

    def fake_ocr(data: bytes, ext: str) -> str:
        calls.append(ext)
        return "3 Wallet Payment Rules\nThe wallet must be debited before the order is confirmed."

    on = parse_brd_document("p", 1, "src_x", pdf, tmp_path / "raw2", "v1", ocr=True, ocr_func=fake_ocr)
    assert calls == [".jpg"] and on.ocr_pages == [3]
    assert 3 in on.quarantined_pages, "OCR text cannot be checked against a text layer, so the page stays quarantined"
    assert on.source_metadata["ocr"]["ocr_recovered_pages"] == [3] and on.source_metadata["ocr"]["engine"] == "custom"
    ocr_units = [u for u in on.units if (u["metadata"] or {}).get("ocr")]
    assert ocr_units and all(u["metadata"]["quarantined"] for u in ocr_units)
    assert any("must be debited" in u["content"] for u in ocr_units)


def test_ocr_missing_engine_is_skipped_gracefully(tmp_path: Path, monkeypatch):
    if not (DATA / "scan_wallet_rules.jpg").exists():
        pytest.skip("scan fixture missing")
    import src.ingestion.pdf_fallback as pf

    monkeypatch.setattr(pf, "tesseract_path", lambda: None)
    res = parse_brd_document("p", 1, "src_x", _brd_pdf(tmp_path), tmp_path / "raw", "v1", ocr=True)
    assert res.ocr_pages == [] and res.source_metadata["ocr"]["skipped_reason"] == "tesseract_not_installed"
    assert 3 in res.quarantined_pages


@pytest.mark.skipif(not ocr_status()["available"], reason="tesseract binary not installed")
def test_real_tesseract_reads_the_scanned_page(tmp_path: Path):
    if not (DATA / "scan_wallet_rules.jpg").exists():
        pytest.skip("scan fixture missing")
    res = parse_brd_document("p", 1, "src_x", _brd_pdf(tmp_path), tmp_path / "raw", "v1", ocr=True)
    assert res.ocr_pages == [3], res.source_metadata["ocr"]
    text = " ".join(u["content"] for u in res.units if (u["metadata"] or {}).get("ocr")).lower()
    assert "wallet" in text and "payment" in text


def test_ingest_brd_stores_gate6_and_ocr_flags_in_source_metadata(kb_env, tmp_path: Path):
    pdf = _brd_pdf(tmp_path, with_image=False)
    out = ingest_brd("proj_p5b_brd", pdf, version_label="v1", skip_embeddings=True, settings=kb_env)
    assert out["quarantined_pages"] == [2]
    src = _rows(kb_env.database_url, "SELECT metadata, quarantined_pages FROM sources WHERE project_id = %s", ("proj_p5b_brd",))[0]
    assert src["quarantined_pages"] == [2]
    assert src["metadata"]["quarantine_policy"] == "chunked_and_flagged" and src["metadata"]["gate6_failed_pages"] == [2]
    flagged = _rows(kb_env.database_url, "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND (metadata->>'quarantined') = 'true'", ("proj_p5b_brd",))[0]["n"]
    assert flagged >= 1
    steps = {r["step"] for r in _rows(kb_env.database_url, "SELECT step FROM ingest_checkpoints c JOIN ingest_runs r USING (snapshot_id) WHERE r.project_id = %s", ("proj_p5b_brd",))}
    assert {"parse", "units"} <= steps


# ======================================================================
# 1d. a REAL killed process, and the new CLI commands
# ======================================================================
def test_killed_process_leaves_a_stale_build_that_resumes_and_the_cli_sees_it(kb_env, tmp_path: Path):
    import json

    from typer.testing import CliRunner

    from src.cli import app

    repo = tmp_path / "repo_kill"
    _make_repo(repo)
    pid = "proj_p5b_kill"
    script = tmp_path / "kill_run.py"
    script.write_text(
        "import os, sys\n"
        "from src.db import checkpoints as cp\n"
        "from src.ingestion.pipeline import ingest_repository\n"
        "cp.FAULT_HOOK = lambda step: os._exit(137) if step == 'units' else None\n"  # hard exit: no except, no cleanup
        "ingest_repository(sys.argv[1], sys.argv[2], compile_wiki_with_llm=False)\n",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.run([sys.executable, str(script), pid, str(repo)], cwd=str(root), env={**os.environ, "PYTHONPATH": str(root)}, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 137, proc.stderr[-800:]

    row = _rows(kb_env.database_url, "SELECT r.state, r.owner_pid, s.status, s.snapshot_id FROM ingest_runs r JOIN snapshots s USING (snapshot_id) WHERE r.project_id = %s", (pid,))[0]
    assert row["state"] == "running" and row["status"] == "building", "nothing ran the failure handler: the snapshot is left `building`"
    sid = row["snapshot_id"]
    with get_connection(kb_env.database_url) as conn:
        verdict = {r["snapshot_id"]: r for r in cp.list_in_flight(conn, pid, settings=kb_env)}[sid]
    assert verdict["stale"] is True and verdict["stale_reason"] == "owner_process_gone"

    runner = CliRunner()
    listed = runner.invoke(app, ["ingest-runs", "-p", pid])
    assert listed.exit_code == 0 and "owner_process_gone" in listed.output.replace("\n", "").replace(" ", "").replace("|", "") or "stale" in listed.output
    dry = runner.invoke(app, ["clear-stale-snapshots", "-p", pid, "--dry-run"])
    assert dry.exit_code == 0 and str(sid) in dry.output
    assert _rows(kb_env.database_url, "SELECT status FROM snapshots WHERE snapshot_id = %s", (sid,))[0]["status"] == "building"  # dry run changed nothing

    out = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    assert out["snapshot_id"] == sid and out["run"]["resumed"] is True
    assert "units" in out["run"]["steps_done_before_resume"]
    assert _rows(kb_env.database_url, "SELECT status FROM snapshots WHERE snapshot_id = %s", (sid,))[0]["status"] == "published"

    # a second crash that is NOT resumed (inputs changed) is cleared by the command instead
    crashed = _make_builder(kb_env, pid, _dead_pid())
    cleared = runner.invoke(app, ["clear-stale-snapshots", "-p", pid])
    assert cleared.exit_code == 0 and str(crashed) in cleared.output
    assert _rows(kb_env.database_url, "SELECT status FROM snapshots WHERE snapshot_id = %s", (crashed,))[0]["status"] == "failed"


def test_resume_skips_completed_analysis_wiki_and_brd_parse_steps(kb_env, tmp_path: Path, monkeypatch, no_fault_hook):
    """When resuming after `units`, neither repo analysis/wiki compile nor BRD parsing is repeated."""
    from src.ingestion import pipeline as pl
    from src.ingestion.wiki_compiler import WikiCompiler

    # --- repo: interrupt after `units`, then verify analyze_repository & compile_code_modules are skipped on resume ---
    repo = tmp_path / "repo_skip"
    _make_repo(repo)
    pid_repo = "proj_p5b_skip_repo"
    cp.FAULT_HOOK = lambda step: (_ for _ in ()).throw(cp.IngestInterrupted("stop after units")) if step == "units" else None
    with pytest.raises(cp.IngestInterrupted):
        ingest_repository(pid_repo, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    cp.FAULT_HOOK = None

    def _forbid(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("already-completed step should not be re-executed on resume")

    monkeypatch.setattr(pl, "analyze_repository", _forbid)
    monkeypatch.setattr(WikiCompiler, "compile_code_modules", _forbid)
    out_repo = ingest_repository(pid_repo, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    assert out_repo["run"]["resumed"] is True
    assert "units" in out_repo["run"]["steps_done_before_resume"]
    assert out_repo["run"]["steps_this_attempt"] == ["embed"]
    assert out_repo["units_stored"] > 0

    # --- BRD: interrupt after `units`, then verify parse_brd_document is skipped on resume ---
    pdf = _brd_pdf(tmp_path, with_image=False)
    pid_brd = "proj_p5b_skip_brd"
    cp.FAULT_HOOK = lambda step: (_ for _ in ()).throw(cp.IngestInterrupted("stop after brd units")) if step == "units" else None
    with pytest.raises(cp.IngestInterrupted):
        ingest_brd(pid_brd, pdf, version_label="v1", skip_embeddings=True, settings=kb_env)
    cp.FAULT_HOOK = None

    monkeypatch.setattr(pl, "parse_brd_document", _forbid)
    out_brd = ingest_brd(pid_brd, pdf, version_label="v1", skip_embeddings=True, settings=kb_env)
    assert out_brd["run"]["resumed"] is True
    assert {"parse", "units"} <= set(out_brd["run"]["steps_done_before_resume"])
    assert "parse" not in out_brd["run"]["steps_this_attempt"]
    assert "units" not in out_brd["run"]["steps_this_attempt"]
    assert out_brd["quarantined_pages"] == [2]
    assert out_brd["units_stored"] > 0


def test_retrieval_reports_quarantined_brd_units_via_trust_tier(kb_env, tmp_path: Path):
    """Quarantined BRD pages remain searchable (recall over silence) and retrieval reports quarantined flags + trust_tier."""
    from src.retrieval.hybrid_search import hybrid_search
    from src.retrieval.tools import read_source

    pdf = _brd_pdf(tmp_path, with_image=False)
    pid = "proj_p5b_ret_quar"
    ingest_brd(pid, pdf, version_label="v1", skip_embeddings=True, settings=kb_env)

    # Page 2 ("Refund Rules") failed Gate #6 -> chunked with trust_tier='raw_quarantined' and explicit quarantined flags
    res_q = hybrid_search(pid, "refund issued within 5 days original payment", scope="brd", top_k=5, settings=kb_env)
    q_hits = [r for r in res_q["results"] if "refund" in (r.get("excerpt") or "").lower()]
    assert q_hits, "quarantined page text must still be retrievable"
    assert all(r["trust_tier"] == "raw_quarantined" for r in q_hits)
    assert all(r.get("quarantined") is True and r.get("quarantined_pages") == [2] for r in q_hits)

    # read_source also surfaces quarantine metadata on both unit_id and brd_page lookups
    rs_unit = read_source(pid, q_hits[0]["unit_id"])
    assert rs_unit.get("quarantined") is True and rs_unit.get("quarantined_pages") == [2]
    assert rs_unit.get("trust_tier") == "raw_quarantined"
    rs_page = read_source(pid, "brd_page:2")
    assert rs_page["sections"] and all(s.get("quarantined") is True and s.get("quarantined_pages") == [2] for s in rs_page["sections"])

    # Page 1 ("Introduction") passed all gates -> trust_tier='raw_authoritative', no quarantined key
    res_ok = hybrid_search(pid, "wallet balance checkout remaining amount", scope="brd", top_k=5, settings=kb_env)
    ok_hits = [r for r in res_ok["results"] if "wallet balance" in (r.get("excerpt") or "").lower()]
    assert ok_hits and all(r["trust_tier"] == "raw_authoritative" and "quarantined" not in r for r in ok_hits)


def test_reingest_keeps_active_snapshot_units_visible_during_build_and_after_crash(kb_env, tmp_path: Path, no_fault_hook):
    """Staging a re-ingest into snapshot S2 must never hide or overwrite active snapshot S1's rows before atomic publish."""
    from src.retrieval.hybrid_search import hybrid_search

    repo = tmp_path / "repo_isolated"
    _make_repo(repo)
    pid = "proj_p5b_reingest_iso"

    out1 = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    s1 = out1["snapshot_id"]
    s1_units_before = _rows(
        kb_env.database_url,
        "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
        (pid, s1),
    )[0]["n"]
    s1_facts_before = _rows(
        kb_env.database_url,
        "SELECT COUNT(*) AS n FROM facts WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
        (pid, s1),
    )[0]["n"]
    assert s1_units_before > 0

    # Commit v2 changing models.py (same unit_ids overlap!)
    (repo / "apps" / "wallet" / "models.py").write_text(
        "class CodLedgerAccount:\n"
        "    def credit_settlement(self, amount: float) -> float:\n"
        "        return amount * 0.95  # UPDATED_V2_RATE\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v2 rate update")

    # Interrupt v2 re-ingest RIGHT AFTER `units` has inserted all S2 rows
    cp.FAULT_HOOK = lambda step: (_ for _ in ()).throw(cp.IngestInterrupted("crash after S2 units")) if step == "units" else None
    with pytest.raises(cp.IngestInterrupted):
        ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    cp.FAULT_HOOK = None

    # Active snapshot S1 MUST STILL have 100% of its units and facts intact & searchable!
    assert _rows(kb_env.database_url, "SELECT active_snapshot_id FROM projects WHERE project_id = %s", (pid,))[0]["active_snapshot_id"] == s1
    s1_units_mid = _rows(
        kb_env.database_url,
        "SELECT COUNT(*) AS n FROM knowledge_units WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
        (pid, s1),
    )[0]["n"]
    s1_facts_mid = _rows(
        kb_env.database_url,
        "SELECT COUNT(*) AS n FROM facts WHERE project_id = %s AND snapshot_id = %s AND valid_until IS NULL",
        (pid, s1),
    )[0]["n"]
    assert s1_units_mid == s1_units_before, "active snapshot units disappeared while S2 was building!"
    assert s1_facts_mid == s1_facts_before, "active snapshot facts disappeared while S2 was building!"

    mid_search = hybrid_search(pid, "CodLedgerAccount credit_settlement", scope="code", top_k=5, settings=kb_env)
    assert mid_search["snapshot_id"] == s1 and mid_search["results"]
    assert any("0.98" in (r.get("excerpt") or "") for r in mid_search["results"])
    assert not any("UPDATED_V2_RATE" in (r.get("excerpt") or "") for r in mid_search["results"])

    # Now resume S2 -> atomic publish switches readers to S2 and cleanly retires superseded S1 rows
    out2 = ingest_repository(pid, str(repo), compile_wiki_with_llm=False, settings=kb_env)
    s2 = out2["snapshot_id"]
    assert out2["run"]["resumed"] is True and s2 > s1
    after_search = hybrid_search(pid, "CodLedgerAccount credit_settlement UPDATED_V2_RATE", scope="code", top_k=5, settings=kb_env)
    assert after_search["snapshot_id"] == s2
    assert any("UPDATED_V2_RATE" in (r.get("excerpt") or "") for r in after_search["results"])
    assert reconcile_project(pid, repair=False, settings=kb_env)["status"] == "in-sync"


def test_vlm_fallback_and_cli_chat_sessions(chat_env, tmp_path: Path, monkeypatch):
    """VLM fallback triggers when OCR yields nothing (engine deduplicated), and `chat-sessions` / `chat --resume` CLI work."""
    from typer.testing import CliRunner

    from qa_agent.chat_session import KnowledgeChatSession
    from src.cli import app

    if (DATA / "scan_wallet_rules.jpg").exists():
        img = (DATA / "scan_wallet_rules.jpg").read_bytes()
        pdf = tmp_path / "two_scans.pdf"
        pdf.write_bytes(_make_pdf([{"image": img}, {"image": img}], []))
        res = parse_brd_document(
            "p", 1, "src_vlm", pdf, tmp_path / "raw_vlm", "v1",
            ocr=True,
            ocr_func=lambda _d, _e: "",
            vlm_func=lambda _d, _e: "1 Scan Clause\nThe system shall verify scanned signatures.",
        )
        assert res.ocr_pages == [1, 2]
        assert res.source_metadata["ocr"]["engine"] == "custom+vlm"
        assert all(u["trust_tier"] == "raw_ocr_quarantined" for u in res.units)

    _scripted_runner(monkeypatch, _script(lambda text, n: "retrieve"))
    s = KnowledgeChatSession("proj_p5b_chat", mode="single")
    s.ask("CLI chat-sessions smoke check about WalletService?")

    runner = CliRunner()
    listed = runner.invoke(app, ["chat-sessions", "-p", "proj_p5b_chat"])
    assert listed.exit_code == 0 and s.session_id in listed.output
    missing = runner.invoke(app, ["chat", "--resume", "chat-missing-id-xyz"])
    assert missing.exit_code != 0 and "No logged turns" in missing.output
