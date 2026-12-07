from __future__ import annotations

"""The system fills the working memory itself (ingest, task, abstained question, concept) and status questions get a separate,
labelled, never-grounded answer built from those notes."""

import json
import uuid

import pytest

from src.db.connection import get_connection
from src.retrieval.citation_verifier import CitationCheckReport
from src.retrieval.grounding import GROUNDED, NEEDS_RETRY, WORKING_MEMORY, decide_grounding
from tests.magento_fixture import build_fixture

SESSION = "sess_auto_1"


@pytest.fixture
def shop(kb_env, tmp_path):
    from src.ingestion.pipeline import ingest_repository
    from src.retrieval.tools import read_source

    source = build_fixture(tmp_path / "shop", with_composer=True)
    project = f"am_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    span = read_source.__wrapped__(project, "app/code/Acme/Checkout/etc/di.xml", 1, 6)
    return project, span["citation"], kb_env


def _notes(project, st, **kw):
    from src.ingestion.agent_memory import list_memory

    return {n["title"]: n for n in list_memory(project, settings=st, **kw)}


def _log_turn(st, project, citation):
    with get_connection(st.database_url) as conn:
        conn.execute(
            "INSERT INTO chat_turn_log (session_id, project_id, turn_no, question, answer, verdict, citations) VALUES (%s, %s, 1, %s, %s, 'grounded', %s::jsonb)",
            (SESSION, project, "How does Acme checkout extend the layout processor?",
             f"Acme_Checkout declares the plugin acme_checkout_quote in di.xml [{citation}].", json.dumps([citation])),
        )
        conn.commit()


# ---- 1. the system writes the notes ------------------------------------------------------------------------------------
def test_an_ingest_leaves_a_system_note_without_anyone_calling_remember(shop):
    project, _, st = shop
    note = _notes(project, st)["Last ingest: repo"]
    assert note["source"] == "system" and note["mem_type"] == "status" and "repo ingest published" in note["body"]
    assert (st.wiki_dir / project / "memory" / "last_ingest_repo.md").exists()  # mirrored into the wiki index too


def test_recording_a_task_writes_and_updates_one_progress_note(shop):
    from src.ingestion.living_memory import record_task

    project, _, st = shop
    record_task(project, "chk-1", "Fix the coupon step", status="in_progress", req_ids=["REQ-1"], settings=st)
    first = _notes(project, st)["Task CHK-1"]
    assert first["mem_type"] == "progress" and "in_progress" in first["body"] and "REQ-1" in first["body"]
    record_task(project, "chk-1", "Fix the coupon step", status="verified", test_result="passed", settings=st)
    notes = [n for n in _notes(project, st).values() if n["title"] == "Task CHK-1"]
    assert len(notes) == 1 and "verified" in notes[0]["body"] and "passed" in notes[0]["body"]


def test_a_note_written_by_a_person_is_never_overwritten_by_the_system(shop):
    from src.ingestion.agent_memory import add_memory
    from src.ingestion.living_memory import record_task

    project, _, st = shop
    add_memory(project, "Task CHK-9", "Pravin is handling this by hand.", "progress", "human", "pravin", settings=st)
    out = record_task(project, "chk-9", "Anything", status="in_progress", settings=st)
    assert out["status"] == "in_progress"  # the task itself is still recorded
    assert _notes(project, st)["Task CHK-9"]["body"] == "Pravin is handling this by hand."
    with pytest.raises(ValueError, match="may not change"):
        add_memory(project, "Task CHK-9", "x", "progress", "system", settings=st)


def test_an_abstained_question_becomes_an_open_question_and_closes_when_answered(shop):
    from src.ingestion.auto_memory import note_turn_outcome

    project, _, st = shop
    q = "Which payment gateway does the wallet module call?"
    note_turn_outcome(project, q, "abstained", "model_abstained", ["wallet gateway"], st)
    note = _notes(project, st)[f"Unanswered: {q}"]
    assert note["mem_type"] == "open_question" and note["source"] == "system" and "wallet gateway" in note["body"]
    note_turn_outcome(project, q, "grounded", "citations_verified", [], st)
    assert f"Unanswered: {q}" not in _notes(project, st)  # archived, not deleted
    assert f"Unanswered: {q}" in _notes(project, st, include_archived=True)


def test_noise_secrets_and_status_questions_are_not_noted_and_the_list_is_capped(shop):
    from src.ingestion.auto_memory import MAX_OPEN_QUESTIONS, note_turn_outcome

    project, _, st = shop
    note_turn_outcome(project, "hi", "abstained", "x", [], st)
    note_turn_outcome(project, "my key is AKIA" + "ABCDEFGHIJKLMNOP and what does it open?", "abstained", "x", [], st)
    note_turn_outcome(project, "abhi kya chal raha hai project mein?", "abstained", "x", [], st)
    assert not [t for t in _notes(project, st) if t.startswith("Unanswered")]
    for i in range(MAX_OPEN_QUESTIONS + 5):
        note_turn_outcome(project, f"Where is custom report number {i} generated?", "rejected", "no_citations", [], st)
    active = [t for t in _notes(project, st) if t.startswith("Unanswered")]
    assert len(active) == MAX_OPEN_QUESTIONS and "Unanswered: Where is custom report number 34 generated?" in active


def test_concept_approval_and_staleness_are_noted(shop):
    from src.ingestion.auto_memory import note_concept
    from src.ingestion.saved_concepts import approve_concept, propose_concept

    project, citation, st = shop
    _log_turn(st, project, citation)
    out = propose_concept(project, SESSION, 1, title="Acme plugin", settings=st)
    approve_concept(project, out["slug"], "pravin", settings=st)
    note = _notes(project, st)["Concept: Acme plugin"]
    assert "approved" in note["body"] and "pravin" in note["body"] and note["mem_type"] == "note" and note["source"] == "system"
    # check_concepts calls this when a cited span can no longer be found; it updates the SAME note, it does not add a second one
    note_concept(project, "Acme plugin", "stale", "src/a.php:1-5: the cited lines changed", st)
    stale = [n for n in _notes(project, st).values() if n["title"].startswith("Concept:")]
    assert len(stale) == 1 and "stale" in stale[0]["body"] and "Re-check it against source" in stale[0]["body"]


def test_auto_notes_can_be_switched_off(shop):
    from src.ingestion.auto_memory import note_open_question, note_task

    project, _, st = shop
    off = st.model_copy(update={"auto_memory_notes": False})
    assert note_task(project, "T-OFF", "x", "planned", settings=off) == {}
    assert note_open_question(project, "A question that should not be written down?", "abstained", "x", settings=off) == {}
    assert "Task T-OFF" not in _notes(project, st)


# ---- 2. the labelled working-memory answer ------------------------------------------------------------------------------
def test_status_questions_are_recognised_in_english_and_hinglish_and_evidence_questions_are_not():
    from src.retrieval.working_memory_answer import is_status_question

    for q in ("abhi kya chal raha hai?", "What is in progress right now?", "what's going on with checkout", "project status?",
              "kya kya baki hai", "Are there open questions?", "where are we on the coupon fix"):
        assert is_status_question(q), q
    for q in ("How does the coupon plugin extend the quote?", "Which table stores order status history?", "What does Acme_Checkout declare in di.xml?"):
        assert not is_status_question(q), q


def test_a_status_question_gets_the_notes_under_the_unverified_label(shop):
    from src.ingestion.living_memory import record_task
    from src.retrieval.working_memory_answer import LABEL, working_memory_fallback

    project, _, st = shop
    record_task(project, "chk-2", "Rework the shipping step", status="in_progress", settings=st)
    for reason in ("memory_only", "no_tools_used"):
        text = working_memory_fallback(project, "abhi kya chal raha hai?", reason, st)
        assert text and text.startswith(f"**{LABEL}**") and "Working memory se (unverified)" in text
        assert "Task CHK-2" in text and "in_progress" in text and "Last ingest: repo" in text
        assert "evidence nahi" in text and "[" + "src/" not in text  # says it is not evidence; carries no citation


def test_the_labelled_path_never_replaces_the_strict_gate_for_evidence_questions(shop):
    from src.retrieval.working_memory_answer import working_memory_fallback

    project, _, st = shop
    assert working_memory_fallback(project, "How does the coupon plugin extend the quote?", "memory_only", st) is None  # not a status question
    for reason in ("no_citations", "invalid_citations", "unsupported_claims"):  # the model searched or cited: strict rules stay
        assert working_memory_fallback(project, "abhi kya chal raha hai?", reason, st) is None
    assert working_memory_fallback(None, "abhi kya chal raha hai?", "memory_only", st) is None
    assert working_memory_fallback("no_such_project", "abhi kya chal raha hai?", "memory_only", st) is None
    off = st.model_copy(update={"allow_working_memory_answers": False})
    assert working_memory_fallback(project, "abhi kya chal raha hai?", "memory_only", off) is None


def test_the_gate_itself_is_unchanged_and_the_new_verdict_is_not_grounded():
    ok = CitationCheckReport()
    assert decide_grounding("Team is moving checkout.", ok, ["recall_memory"]) == (NEEDS_RETRY, "memory_only")
    assert decide_grounding("Done.", ok, []) == (NEEDS_RETRY, "no_tools_used")
    assert WORKING_MEMORY == "working_memory" and WORKING_MEMORY != GROUNDED
