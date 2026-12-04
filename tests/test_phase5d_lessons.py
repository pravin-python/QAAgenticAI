from __future__ import annotations

"""Phase 5A item 5: 2-confirmation lesson promotion, contradictions (quarantine / retire) and trust metadata."""

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.ingestion import lesson_trust as lt
from src.ingestion.lesson_gate import ADMITTED, CANDIDATE, evaluate_lesson, is_vision_evidence
from src.ingestion.lesson_promotion import apply_run_observation, hold_or_promote, record_contradiction, reinstate
from src.ingestion.living_memory import record_lesson

GOOD = dict(symptom="Coupon rejected for valid code", root_cause="Coupon lookup key was lower-cased so every real code missed the rules table",
            fix="Look the code up with its original case", evidence_span="app/CouponValidator.py:12@abc1234",
            test_ref="checkout::CG-03 coupon", verified_by_test=True)


def _settings(tmp_path: Path):
    return SimpleNamespace(wiki_dir=tmp_path / "wiki")


def _page(settings, project="demo", module="checkout") -> Path:
    return settings.wiki_dir / project / "lessons" / f"{module}.md"


def _record(settings, run_id, commit="abc1234", day="2026-01-01", **over):
    kw = {**GOOD, **over}
    if "evidence_span" not in over:
        kw["evidence_span"] = f"app/CouponValidator.py:12@{commit}"
    return record_lesson("demo", "checkout", settings=settings, run_id=run_id, observed_at=f"{day}T10:00:00+00:00", **kw)


def test_one_verified_run_is_only_a_hidden_candidate(tmp_path: Path):
    s = _settings(tmp_path)
    r = _record(s, "run_1")
    assert r["status"] == CANDIDATE and r["wiki_file"] is None and r["confirmation_count"] == 1
    assert "awaiting independent confirmation 1/2" in r["reasons"][0]
    assert not _page(s).exists()
    assert r["trust_tier"] == "candidate" and r["confidence_score"] == 0.5
    # the gate itself still says "fix confirmed": the promotion rule is what holds it back
    assert evaluate_lesson(**GOOD).status == ADMITTED


def test_same_run_or_same_commit_same_day_is_not_independent(tmp_path: Path):
    s = _settings(tmp_path)
    _record(s, "run_1")
    same_run = _record(s, "run_1", commit="def5678", day="2026-02-02")
    assert same_run["status"] == CANDIDATE and same_run["confirmation_count"] == 1
    same_commit_same_day = _record(s, "run_2")  # different run id but same commit and same day
    assert same_commit_same_day["status"] == CANDIDATE and same_commit_same_day["confirmation_count"] == 1
    assert not _page(s).exists()


def test_two_independent_runs_promote_by_commit_or_by_day(tmp_path: Path):
    by_commit = _settings(tmp_path / "a")
    _record(by_commit, "run_1")
    r = _record(by_commit, "run_2", commit="def5678")
    assert r["status"] == ADMITTED and r["promoted"] is True and r["confirmation_count"] == 2 and r["wiki_file"] == "lessons/checkout.md"
    page = _page(by_commit).read_text(encoding="utf-8")
    assert "Coupon lookup key was lower-cased" in page and "confirmation_count: 2" in page
    assert r["trust_tier"] == "confirmed" and r["confidence_score"] == 0.8

    by_day = _settings(tmp_path / "b")
    _record(by_day, "run_1", day="2026-01-01")
    r2 = _record(by_day, "run_2", day="2026-01-02")  # same commit, different day
    assert r2["status"] == ADMITTED and _page(by_day).exists()


def test_a_third_independent_run_raises_the_count_and_a_repeat_does_not(tmp_path: Path):
    s = _settings(tmp_path)
    _record(s, "run_1")
    _record(s, "run_2", commit="def5678")
    repeat = _record(s, "run_3", commit="def5678")  # same commit and day as run_2
    assert repeat["status"] == ADMITTED and repeat["counted"] is False
    third = _record(s, "run_4", commit="999aaaa", day="2026-03-03")
    assert third["status"] == ADMITTED and third["counted"] is True and third["deduplicated"] is True
    state = lt.lesson_state(lt.read_ledger(s.wiki_dir / "demo"), lt.lesson_key("checkout", GOOD["root_cause"]))
    assert state["confirmations"] == 3 and state["confidence_score"] == 1.0


def test_a_run_without_an_id_is_never_independent():
    a, b = {"run_id": "", "commit_sha": "x", "day": "2026-01-01"}, {"run_id": "r2", "commit_sha": "y", "day": "2026-01-02"}
    assert lt.are_independent(a, b) is False
    assert lt.are_independent({"run_id": "r1", "commit_sha": "x", "day": "d1"}, {"run_id": "r2", "commit_sha": "x", "day": "d1"}) is False
    assert lt.are_independent({"run_id": "r1", "commit_sha": "x", "day": "d1"}, {"run_id": "r2", "commit_sha": "y", "day": "d1"}) is True


def test_failed_after_fix_quarantines_then_retires_and_hides_the_lesson(tmp_path: Path):
    s = _settings(tmp_path)
    _record(s, "run_1")
    _record(s, "run_2", commit="def5678")
    assert "Coupon lookup key" in _page(s).read_text(encoding="utf-8")

    q = apply_run_observation("demo", test_ref="checkout::CG-03 coupon", test_name="CG-03 coupon", status="failed", run_id="run_9", commit_sha="fff0000", settings=s)
    assert len(q) == 1 and q[0]["status"] == lt.QUARANTINED and q[0]["removed_from_wiki"] is True
    assert q[0]["contradiction_count"] == 1 and q[0]["trust_tier"] == "quarantined"
    assert "Coupon lookup key" not in _page(s).read_text(encoding="utf-8")  # hidden from agents

    # a confirmation while quarantined is refused, never silently re-admitted
    held = _record(s, "run_10", commit="1112222", day="2026-04-04")
    assert held["status"] == lt.QUARANTINED and "reinstate" in held["reasons"][0]
    assert "Coupon lookup key" not in _page(s).read_text(encoding="utf-8")

    r = apply_run_observation("demo", test_ref="checkout::CG-03 coupon", test_name="CG-03 coupon", status="failed", run_id="run_11", commit_sha="fff1111", settings=s)
    assert r[0]["status"] == lt.RETIRED and r[0]["contradiction_count"] == 2

    key = lt.lesson_key("checkout", GOOD["root_cause"])
    back = reinstate("demo", key, "qa.lead", settings=s)
    assert back["status"] == CANDIDATE and back["reinstated_by"] == "qa.lead"
    assert lt.lesson_state(lt.read_ledger(s.wiki_dir / "demo"), key)["confirmations"] == 0


def test_the_failing_run_that_started_the_lesson_is_not_a_contradiction(tmp_path: Path):
    s = _settings(tmp_path)
    _record(s, "run_1", test_ref="checkout::CG-03 coupon (failed:run_0 -> passed:run_1)")
    assert apply_run_observation("demo", test_ref="checkout::CG-03 coupon", status="failed", run_id="run_0", settings=s) == []
    assert apply_run_observation("demo", test_ref="checkout::CG-03 coupon", status="failed", run_id="run_5", settings=s, flaky=True) == []


def test_candidate_that_passes_again_on_the_same_commit_is_quarantined(tmp_path: Path):
    """The supposed failing scenario passed on the very same code: the failure was not reproducible (flaky or environmental)."""
    s = _settings(tmp_path)
    weak = record_lesson("demo", "checkout", symptom="Coupon step failed once", root_cause="Probably a stale session in the coupon step handler",
                         fix="", test_ref="checkout::CG-03 coupon", run_id="run_1", commit_sha="abc1234", settings=s)
    assert weak["status"] == CANDIDATE
    other_commit = apply_run_observation("demo", test_ref="checkout::CG-03 coupon", status="passed", run_id="run_2", commit_sha="def5678", settings=s)
    assert other_commit == []  # the code changed in between: a pass after a fix is not a contradiction
    same = apply_run_observation("demo", test_ref="checkout::CG-03 coupon", status="passed", run_id="run_3", commit_sha="abc1234", settings=s)
    assert len(same) == 1 and same[0]["status"] == lt.QUARANTINED and same[0]["contradiction_kind"] == "passed_without_fix"
    assert same[0]["removed_from_wiki"] is False and not _page(s).exists()


def test_legacy_single_run_mode_is_explicit_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    s = _settings(tmp_path)
    assert lt.promotion_mode(s) == lt.TWO_CONFIRMATIONS  # the default
    monkeypatch.setenv("LESSON_PROMOTION_MODE", "single_run")
    assert lt.promotion_mode(s) == lt.SINGLE_RUN
    r = _record(s, "run_1")
    assert r["status"] == ADMITTED and r["confirmation_count"] == 1 and _page(s).exists()
    monkeypatch.setenv("LESSON_PROMOTION_MODE", "two_confirmations")
    assert lt.promotion_mode(s) == lt.TWO_CONFIRMATIONS


def test_required_confirmations_is_configurable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    s = _settings(tmp_path)
    monkeypatch.setenv("LESSON_REQUIRED_CONFIRMATIONS", "3")
    _record(s, "run_1")
    assert _record(s, "run_2", commit="def5678")["status"] == CANDIDATE
    assert _record(s, "run_3", commit="999aaaa")["status"] == ADMITTED


def test_vision_notes_and_screenshots_can_never_create_a_lesson(tmp_path: Path):
    s = _settings(tmp_path)
    assert is_vision_evidence("data/raw/p/test_runs/r1/vision_triage.md") and is_vision_evidence("failure.png") and not is_vision_evidence("src/pay.py:4@abc1234")
    for span in ("failure.png", "vision_triage.md:1@abc1234", "[vision] blank screen"):
        decision = evaluate_lesson(GOOD["symptom"], GOOD["root_cause"], GOOD["fix"], span, GOOD["test_ref"], True)
        assert decision.status == CANDIDATE and "not code evidence" in decision.reasons[0]
        out = record_lesson("demo", "checkout", settings=s, **{**GOOD, "evidence_span": span}, run_id="r1")
        assert out["status"] == CANDIDATE
    assert not _page(s).exists()


def test_contradiction_api_validates_kind_and_unknown_lessons(tmp_path: Path):
    s = _settings(tmp_path)
    with pytest.raises(ValueError):
        record_contradiction("demo", "checkout", "x", kind="bogus", settings=s)
    assert record_contradiction("demo", "checkout", "never recorded", kind="failed_after_fix", settings=s)["status"] == "unknown_lesson"


def test_trust_metadata_is_deterministic():
    assert lt.trust_metadata(0, 0, CANDIDATE) == {"confidence_score": 0.2, "trust_tier": "candidate", "contradiction_count": 0}
    assert lt.trust_metadata(2, 0, ADMITTED)["confidence_score"] == 0.8
    assert lt.trust_metadata(2, 1, lt.QUARANTINED) == {"confidence_score": 0.4, "trust_tier": "quarantined", "contradiction_count": 1}
    assert lt.trust_metadata(1, 3, lt.RETIRED)["confidence_score"] == 0.0


# ---------------------------------------------------------------------------
# PostgreSQL mirror (throwaway database, or the real one with TEST_DB_MODE=shared)
# ---------------------------------------------------------------------------
def test_database_mirrors_status_and_trust_columns(kb_env, tmp_path: Path):
    import psycopg
    from psycopg.rows import dict_row

    from src.db.schema import init_database
    from src.ingestion.pipeline import ingest_repository
    from tests.test_lifecycle_and_conformance import CODE, _git_repo

    init_database(kb_env.database_url)
    init_database(kb_env.database_url)  # the new migration is idempotent
    project = f"p5d_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(_git_repo(tmp_path / "repo", CODE)), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)

    def row():
        with psycopg.connect(kb_env.database_url, row_factory=dict_row) as conn:
            return conn.execute("SELECT * FROM lessons WHERE project_id = %s", (project,)).fetchall()

    good = dict(symptom="Duplicate charge", root_cause="Missing idempotency key check on retry", fix="Unique key on charge",
                evidence_span="src/pay.py:2@abc1234", test_ref="tests/test_pay.py::test_charge", verified_by_test=True)
    first = record_lesson(project, "payments", settings=kb_env, run_id="r1", observed_at="2026-01-01T00:00:00+00:00", **good)
    assert first["status"] == CANDIDATE
    r = row()
    assert len(r) == 1 and r[0]["status"] == "candidate" and r[0]["confirmations"] == 1 and r[0]["trust_tier"] == "candidate"
    second = record_lesson(project, "payments", settings=kb_env, run_id="r2", observed_at="2026-01-02T00:00:00+00:00", **good)
    assert second["status"] == ADMITTED
    r = row()
    assert r[0]["status"] == "admitted" and r[0]["confirmations"] == 2 and r[0]["trust_tier"] == "confirmed" and r[0]["confidence_score"] == pytest.approx(0.8)
    assert len(r[0]["confirmation_runs"]) == 2

    out = apply_run_observation(project, test_ref="tests/test_pay.py::test_charge", status="failed", run_id="r9", settings=kb_env)
    assert out[0]["status"] == "quarantined"
    r = row()
    assert r[0]["status"] == "quarantined" and r[0]["contradictions"] == 1 and r[0]["contradiction_count"] == 1 and r[0]["trust_tier"] == "quarantined"
    out = apply_run_observation(project, test_ref="tests/test_pay.py::test_charge", status="failed", run_id="r10", settings=kb_env)
    assert out[0]["status"] == "retired"
    assert row()[0]["status"] == "retired" and row()[0]["contradiction_count"] == 2
    with psycopg.connect(kb_env.database_url, row_factory=dict_row) as conn:
        types = {e["event_type"] for e in conn.execute("SELECT event_type FROM events WHERE project_id = %s", (project,)).fetchall()}
        assert {"lesson_candidate", "lesson_admitted", "lesson_quarantined", "lesson_retired"} <= types
        cols = {c["column_name"] for c in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name IN ('knowledge_units','facts')").fetchall()}
        assert {"confidence_score", "contradiction_count", "trust_tier"} <= cols
        # the legacy admission query used by search never sees a quarantined or retired lesson
        assert conn.execute("SELECT count(*) AS n FROM lessons WHERE project_id = %s AND status = 'admitted'", (project,)).fetchone()["n"] == 0


def test_a_recorded_failing_test_run_quarantines_the_lesson_it_disproves(kb_env, tmp_path: Path):
    """`record_test_run` (the JUnit feedback loop) applies the contradiction rules: a test that failed again after its fix was confirmed."""
    from src.ingestion.pipeline import ingest_repository
    from src.qa_gen.test_feedback import record_test_run
    from tests.test_lifecycle_and_conformance import CODE, _git_repo

    project = f"p5dfb_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(_git_repo(tmp_path / "repo", CODE)), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    good = dict(symptom="Duplicate charge", root_cause="Missing idempotency key check on retry", fix="Unique key on charge",
                evidence_span="src/pay.py:2@abc1234", test_ref="tests/test_pay.py::test_charge", verified_by_test=True)
    record_lesson(project, "payments", settings=kb_env, run_id="r1", observed_at="2026-01-01T00:00:00+00:00", **good)
    assert record_lesson(project, "payments", settings=kb_env, run_id="r2", observed_at="2026-01-02T00:00:00+00:00", **good)["status"] == ADMITTED
    page = kb_env.wiki_dir / project / "lessons" / "payments.md"
    assert "idempotency key" in page.read_text(encoding="utf-8")

    junit = '<testsuite tests="1" failures="1"><testcase classname="tests.test_pay" name="test_charge"><failure message="duplicate charge again"/></testcase></testsuite>'
    out = record_test_run(project, junit, label="run_after_fix", settings=kb_env)
    assert [c["status"] for c in out["lesson_contradictions"]] == ["quarantined"] and out["lesson_contradictions"][0]["contradiction_kind"] == "failed_after_fix"
    assert "idempotency key" not in page.read_text(encoding="utf-8")
    again = record_test_run(project, junit, label="run_after_fix", settings=kb_env)  # the same run id is not counted twice
    assert again["lesson_contradictions"] == []
