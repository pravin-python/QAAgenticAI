from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from src.ingestion.lesson_gate import ADMITTED, CANDIDATE, REJECTED, candidates, evaluate_lesson
from src.ingestion.living_memory import record_lesson

GOOD = dict(symptom="Duplicate refund charge", root_cause="Missing idempotency key check on refund retry", fix="Enforce unique key",
            evidence_span="src/pay.py:42@abc1234", test_ref="tests/test_refund.py::test_idempotent", verified_by_test=True)


def test_gate_decisions():
    # the gate still answers "fix confirmed" for one verified fail-then-pass run; the 2-confirmation promotion rule
    # (lesson_trust / lesson_promotion) is applied on top of it by record_lesson
    assert evaluate_lesson(**GOOD).status == ADMITTED
    assert evaluate_lesson(**{**GOOD, "verified_by_test": False}).status == CANDIDATE
    assert evaluate_lesson(**{**GOOD, "test_ref": ""}).status == CANDIDATE
    assert evaluate_lesson(**{**GOOD, "fix": ""}).status == CANDIDATE
    assert evaluate_lesson(**{**GOOD, "evidence_span": ""}).status == CANDIDATE
    assert evaluate_lesson(**{**GOOD, "root_cause": "unknown"}).status == REJECTED
    assert evaluate_lesson(**{**GOOD, "root_cause": "bug"}).status == REJECTED
    assert evaluate_lesson(**{**GOOD, "symptom": " "}).status == REJECTED


def test_only_test_confirmed_lessons_reach_the_wiki(tmp_path: Path):
    settings = SimpleNamespace(wiki_dir=tmp_path / "wiki")
    wiki = settings.wiki_dir / "demo"

    weak = record_lesson("demo", "payments", symptom="Refund failed", root_cause="Probably a race in the refund handler", fix="",
                         evidence_span="src/pay.py:10@abc", settings=settings)
    assert weak["status"] == CANDIDATE and weak["wiki_file"] is None and not (wiki / "lessons/payments.md").exists()
    assert len(candidates(wiki)) == 1 and candidates(wiki)[0]["reasons"]

    none = record_lesson("demo", "payments", symptom="x", root_cause="unknown", fix="y", settings=settings)
    assert none["status"] == REJECTED and len(candidates(wiki)) == 1

    # Phase 5A item 5 (deliberate change): ONE verified fail-then-pass run is no longer enough. It is held as a hidden candidate.
    one = record_lesson("demo", "payments", settings=settings, run_id="run_1", observed_at="2026-01-01T10:00:00+00:00", **GOOD)
    assert one["status"] == CANDIDATE and one["confirmation_count"] == 1 and one["wiki_file"] is None
    assert not (wiki / "lessons/payments.md").exists()
    assert len(candidates(wiki)) == 2 and "awaiting independent confirmation" in candidates(wiki)[1]["reasons"][0]

    # a second, independent run (new run id and another day) admits it
    ok = record_lesson("demo", "payments", settings=settings, run_id="run_2", observed_at="2026-01-02T10:00:00+00:00", **GOOD)
    assert ok["status"] == ADMITTED and ok["confirmation_count"] == 2 and ok["promoted"] is True
    page = (wiki / "lessons/payments.md").read_text(encoding="utf-8")
    assert "tests/test_refund.py::test_idempotent" in page and "Probably a race" not in page
