from __future__ import annotations

"""
Review items 5-7: concepts must survive a line shift (content anchors), count / structured answers must not become concepts
(or must expire), a `partial` answer is labelled, and agent memory notes expire, wait for a person, link to a snapshot and dedupe.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.db.connection import get_connection
from src.ingestion.concept_hygiene import (
    classify_volatility,
    expiry_for,
    find_span_by_content,
    locate_moved_span,
    numbered_to_lines,
    partial_banner,
    span_anchor,
)
from tests.magento_fixture import build_fixture
from tests.test_saved_concepts_and_memory import SESSION, _log_turn

SPAN = "10: if ($rate > 0) {\n11:     $tax = round($net * $rate, 2);\n12: }"


def _shift(text: str, offset: int, pre: int = 0) -> str:
    """The same lines with a different numbering (as if `offset` lines were added above)."""
    return "\n".join(f"{int(l.split(':', 1)[0]) + offset}: {l.split(':', 1)[1].lstrip(' ')}" for l in text.splitlines())


# ----------------------------------------------------------------------------------------------- item 5: anchors (pure)
def test_a_span_that_moved_is_found_again_by_its_content():
    shifted = "1: <?php\n2: // two lines added above\n3: // by someone else\n" + _shift(SPAN, 3 - 10 + 10 - 10 + 0) if False else (
        "1: <?php\n2: // added\n3: // added too\n12: if ($rate > 0) {\n13:     $tax = round($net * $rate, 2);\n14: }\n15: return $tax;")
    where = locate_moved_span(SPAN, shifted, near_start=10)
    assert where == {"start": 12, "end": 14}
    assert find_span_by_content(shifted, ["return $tax;"], 1) == (15, 15)


def test_whitespace_and_blank_line_changes_do_not_make_a_span_stale_but_a_real_edit_does():
    reformatted = "5: if ($rate > 0) {\n6:\n7:\t$tax   =  round($net * $rate, 2);\n8: }"
    assert locate_moved_span(SPAN, reformatted, 10) == {"start": 5, "end": 8}
    edited = "10: if ($rate > 0) {\n11:     $tax = round($net * $rate, 3);\n12: }"
    assert locate_moved_span(SPAN, edited, 10) is None
    assert locate_moved_span(SPAN, "", 10) is None and locate_moved_span("", edited, 10) is None


def test_with_several_matches_the_one_nearest_the_old_position_wins_and_the_anchor_is_stable():
    twice = "1: a\n2: b\n3: x\n20: a\n21: b\n40: a\n41: b"
    assert find_span_by_content(twice, ["a", "b"], near_start=22) == (20, 21)
    assert find_span_by_content(twice, ["a", "b"], near_start=1) == (1, 2)
    a1, a2 = span_anchor(SPAN), span_anchor(SPAN.replace("    ", "\t"))
    assert a1["norm_sha256"] == a2["norm_sha256"] and a1["nlines"] == 3
    assert span_anchor("1: changed")["norm_sha256"] != a1["norm_sha256"]
    assert numbered_to_lines("garbage\n7:    x  y ") == [(7, "x y")]


# ----------------------------------------------------------------------------------------------- item 6: what may become a concept (pure)
@pytest.mark.parametrize("question,answer,kind", [
    ("How many custom modules are there?", "Acme and Beta modules [app/a.php:1-2@abc].", "count"),
    ("Kitne custom modules hain?", "Do modules hain.", "count"),
    ("List all plugins on the checkout", "See below.", "count"),
    ("What does the checkout do?", "There are 3 custom modules in total [x].", "count"),
    ("Which files touch tax?", "\n".join(f"- file{i}.php" for i in range(8)), "count"),
    ("Explain tax", "\n".join(f"| row {i} | v |" for i in range(7)), "structured"),
])
def test_counts_and_long_listings_are_volatile(question, answer, kind):
    v = classify_volatility(question, answer)
    assert v["volatile"] is True and v["kind"] == kind and v["reasons"]


def test_an_explanation_is_not_volatile_and_volatile_ones_get_an_expiry():
    assert classify_volatility("How does Acme checkout extend the layout processor?", "Acme registers a plugin in di.xml [x].") == {"volatile": False, "kind": None, "reasons": []}
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert expiry_for({"volatile": False}, now=now) is None
    assert expiry_for({"volatile": True, "kind": "count"}, now=now) == now + timedelta(days=14)
    assert expiry_for({"volatile": True}, settings=type("S", (), {"concept_volatile_ttl_days": 3})(), now=now) == now + timedelta(days=3)


def test_partial_label_is_visible_only_for_partial_answers():
    assert "PARTIAL ANSWER" in partial_banner("partial") and partial_banner("PARTIAL")
    assert partial_banner("grounded") == "" and partial_banner(None) == ""


# ----------------------------------------------------------------------------------------------- DB-backed
@pytest.fixture
def shop(kb_env, tmp_path):
    from src.ingestion.pipeline import ingest_repository
    from src.retrieval.tools import read_source

    source = build_fixture(tmp_path / "shop", with_composer=True)
    project = f"hy_{uuid.uuid4().hex[:8]}"
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=kb_env)
    span = read_source.__wrapped__(project, "app/code/Acme/Checkout/etc/di.xml", 1, 6)
    assert span.get("citation"), span
    return project, span["citation"], kb_env, source


def test_concept_survives_lines_added_above_but_goes_stale_when_the_cited_code_changes(shop):
    from src.ingestion.pipeline import ingest_repository
    from src.ingestion.saved_concepts import approve_concept, check_concepts, get_concept, propose_concept

    from src.retrieval.tools import read_source

    project, _, st, source = shop
    citation = read_source.__wrapped__(project, "app/code/Acme/Checkout/etc/di.xml", 3, 6)["citation"]  # lines below the ones we will add
    _log_turn(st, project, citation)
    out = propose_concept(project, SESSION, 1, title="Acme plugin", settings=st)
    assert get_concept(project, out["slug"], settings=st)["citations"][0]["norm_sha256"]  # the content anchor is stored
    approve_concept(project, out["slug"], "pravin", settings=st, accept_unsupported=True)

    di = source / "app/code/Acme/Checkout/etc/di.xml"
    original = di.read_text(encoding="utf-8")
    first_line, rest = original.split("\n", 1)
    di.write_text(first_line + "\n<!-- added above the cited lines -->\n<!-- and another -->\n" + rest, encoding="utf-8")
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=st)

    res = check_concepts(project, settings=st)
    assert res["stale"] == [], (res, get_concept(project, out["slug"], settings=st))  # the cited lines only moved
    assert "relocated" in res, (res, get_concept(project, out["slug"], settings=st)["citations"], di.read_text(encoding="utf-8")[:300])
    assert res["relocated"] and res["relocated"][0]["slug"] == out["slug"] and "di.xml" in res["relocated"][0]["moved"][0]["now_at"]
    row = get_concept(project, out["slug"], settings=st)
    assert row["status"] == "approved" and row["citations"][0]["relocated_to"]["start"] == 5

    # now the cited code itself changes: stale
    di.write_text(first_line + "\n<!-- added above the cited lines -->\n<!-- and another -->\n" + rest.replace("Acme", "Zed", 1), encoding="utf-8")
    ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=st)
    # nobody ran `concept-check`: the ingest pipeline itself already re-checked the concept against the new snapshot
    row = get_concept(project, out["slug"], settings=st)
    assert row["status"] == "stale" and "changed" in row["decision_note"]
    assert check_concepts(project, settings=st)["checked"] == 0  # nothing approved is left to check


def test_the_ingest_pipeline_runs_the_concept_check_and_the_memory_sweep(shop):
    from src.ingestion.pipeline import ingest_repository

    project, _, st, source = shop
    stats = ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=st)
    assert "check" in stats["saved_concepts"] and "archived" in stats["memory_sweep"]


def test_counts_cannot_become_concepts_unless_allowed_and_then_they_expire(shop):
    from src.ingestion.saved_concepts import approve_concept, check_concepts, get_concept, list_concepts, propose_concept

    project, citation, st, _ = shop
    _log_turn(st, project, citation, turn_no=1, question="How many custom modules are there?", answer=f"There are 3 custom modules [{citation}].")
    with pytest.raises(ValueError, match="count answer.*out of date.*--allow-volatile"):
        propose_concept(project, SESSION, 1, settings=st)
    assert list_concepts(project, settings=st) == []

    out = propose_concept(project, SESSION, 1, settings=st, allow_volatile=True)
    assert out["volatility"] == "count" and out["expires_at"]
    approve_concept(project, out["slug"], "pravin", settings=st)
    page = (st.wiki_dir / project / "concepts" / f"{out['slug']}.md").read_text(encoding="utf-8")
    assert "Short-lived" in page and "expires_at: 20" in page
    assert check_concepts(project, settings=st)["stale"] == []

    with get_connection(st.database_url) as conn:
        conn.execute("UPDATE saved_concepts SET expires_at = now() - interval '1 day' WHERE project_id = %s", (project,))
        conn.commit()
    res = check_concepts(project, settings=st)
    assert res["stale"][0]["slug"] == out["slug"] and "expired" in res["stale"][0]["reasons"][0]
    assert get_concept(project, out["slug"], settings=st)["status"] == "stale"
    assert [c["volatility"] for c in list_concepts(project, settings=st)] == ["count"]

    _log_turn(st, project, citation, turn_no=2, question="How does Acme checkout extend the layout processor?")
    ok = propose_concept(project, SESSION, 2, settings=st)  # an explanation is unaffected
    assert ok["volatility"] is None and ok["expires_at"] is None


def test_a_partial_answer_is_saved_with_a_visible_label(shop):
    from src.ingestion.saved_concepts import approve_concept, propose_concept

    project, citation, st, _ = shop
    _log_turn(st, project, citation, turn_no=1, verdict="partial")
    out = propose_concept(project, SESSION, 1, title="Acme partial", settings=st)
    assert out["verdict"] == "partial"
    approve_concept(project, out["slug"], "pravin", settings=st, accept_unsupported=True)
    page = (st.wiki_dir / project / "concepts" / f"{out['slug']}.md").read_text(encoding="utf-8")
    assert "evidence_verdict: partial" in page and "**PARTIAL ANSWER.**" in page
    _log_turn(st, project, citation, turn_no=2, verdict="grounded")
    ok = propose_concept(project, SESSION, 2, title="Acme grounded", settings=st)
    approve_concept(project, ok["slug"], "pravin", settings=st, accept_unsupported=True)
    assert "PARTIAL" not in (st.wiki_dir / project / "concepts" / f"{ok['slug']}.md").read_text(encoding="utf-8")


# ----------------------------------------------------------------------------------------------- item 7: memory
def _notes(st, project, **kw):
    from src.ingestion.agent_memory import list_memory

    return [n for n in list_memory(project, settings=st, **kw) if n["source"] != "system"]


def test_agent_notes_wait_in_a_review_queue_and_are_invisible_until_approved(shop):
    from src.ingestion.agent_memory import add_memory, memory_context, recall_memory
    from src.ingestion.memory_hygiene import approve_memory, reject_memory, review_queue

    project, _, st, _ = shop
    res = add_memory(project, "Working on tax", "Reading the tier price code.", "status", "agent", "qa_agent", "s1", settings=st)
    assert res["review_status"] == "pending" and res["expires_at"] and res["snapshot_id"]
    assert _notes(st, project) == [] and [n for n in recall_memory(project, "tax", settings=st) if n["source"] != "system"] == []
    assert "Reading the tier price code" not in memory_context(project, st)
    assert not (st.wiki_dir / project / "memory" / "working_on_tax.md").exists()  # not mirrored to the wiki either
    assert [q["slug"] for q in review_queue(project, st)] == ["working_on_tax"]

    done = approve_memory(project, "working_on_tax", "pravin", settings=st)
    assert done["review_status"] == "approved" and done["expires_in_days"] == 3
    assert [n["slug"] for n in _notes(st, project)] == ["working_on_tax"] and review_queue(project, st) == []
    assert "Reading the tier price code" in memory_context(project, st)
    assert (st.wiki_dir / project / "memory" / "working_on_tax.md").exists()
    with pytest.raises(ValueError, match="--by"):
        approve_memory(project, "working_on_tax", " ", settings=st)
    with pytest.raises(KeyError):
        approve_memory(project, "working_on_tax", "pravin", settings=st)  # nothing pending any more

    # an agent changing an approved note sends it back to the queue
    add_memory(project, "Working on tax", "Now reading the discount code instead.", "status", "agent", "qa_agent", "s1", settings=st)
    assert _notes(st, project) == [] and len(review_queue(project, st)) == 1
    rej = reject_memory(project, "working_on_tax", "pravin", "not true", settings=st)
    assert rej["review_status"] == "rejected" and review_queue(project, st) == []
    assert [n["status"] for n in _notes(st, project, include_archived=True)] == ["archived"]


def test_agent_notes_expire_by_type_and_people_notes_do_not(shop):
    from src.ingestion.agent_memory import add_memory
    from src.ingestion.memory_hygiene import agent_ttl_days, approve_memory, sweep_memory

    project, _, st, _ = shop
    assert [agent_ttl_days(t) for t in ("status", "progress", "open_question")] == [3, 7, 14]
    for kind, title in (("status", "S note"), ("progress", "P note"), ("open_question", "Q note")):
        add_memory(project, title, f"{kind} text", kind, "agent", "qa_agent", "s1", settings=st)
        approve_memory(project, title.lower().replace(" ", "_"), "pravin", settings=st)
    human = add_memory(project, "Release rule", "Always run the gate.", "decision", "human", "pravin", settings=st)
    assert human["expires_at"] is None and human["review_status"] == "approved"
    timed = add_memory(project, "Freeze", "Code freeze until Friday.", "note", "human", "pravin", settings=st, ttl_days=2)
    assert timed["expires_at"]
    with get_connection(st.database_url) as conn:
        days = {r["slug"]: (r["expires_at"] - datetime.now(timezone.utc)).total_seconds() / 86400 for r in conn.execute(
            "SELECT slug, expires_at FROM agent_memory WHERE project_id = %s AND expires_at IS NOT NULL", (project,)).fetchall()}
    assert round(days["s_note"]) == 3 and round(days["p_note"]) == 7 and round(days["q_note"]) == 14 and round(days["freeze"]) == 2

    with get_connection(st.database_url) as conn:  # the status note and the freeze are now past their time
        conn.execute("UPDATE agent_memory SET expires_at = now() - interval '1 hour' WHERE project_id = %s AND slug IN ('s_note', 'freeze')", (project,))
        conn.commit()
    assert {n["slug"] for n in _notes(st, project)} == {"p_note", "q_note", "release_rule"}  # hidden at once, before any sweep
    swept = sweep_memory(project, st)
    assert swept["expired"] == 2 and set(swept["slugs"]) == {"s_note", "freeze"}
    assert not (st.wiki_dir / project / "memory" / "s_note.md").exists() and (st.wiki_dir / project / "memory" / "release_rule.md").exists()
    assert sweep_memory(project, st)["archived"] == 0


def test_status_and_progress_notes_die_with_their_snapshot_but_questions_and_people_notes_stay(shop):
    from src.ingestion.agent_memory import add_memory
    from src.ingestion.memory_hygiene import approve_memory, sweep_memory
    from src.ingestion.pipeline import ingest_repository

    project, _, st, source = shop
    add_memory(project, "Status A", "Looking at plugins.", "status", "agent", "qa_agent", "s1", settings=st)
    add_memory(project, "Progress B", "Mapped the observers.", "progress", "agent", "qa_agent", "s1", settings=st)
    add_memory(project, "Question C", "Is the tier price cached?", "open_question", "agent", "qa_agent", "s1", settings=st)
    add_memory(project, "People D", "Checkout rewrite in progress.", "status", "human", "pravin", settings=st)
    for slug in ("status_a", "progress_b", "question_c"):
        approve_memory(project, slug, "pravin", settings=st)
    with get_connection(st.database_url) as conn:
        row = conn.execute("SELECT snapshot_id, commit_sha FROM agent_memory WHERE project_id = %s AND slug = 'status_a'", (project,)).fetchone()
    assert row["snapshot_id"] and row["commit_sha"]  # the link to the snapshot and the repository commit
    assert {n["slug"] for n in _notes(st, project)} == {"status_a", "progress_b", "question_c", "people_d"}

    (source / "NEW.txt").write_text("a new file so the new snapshot differs\n", encoding="utf-8")
    stats = ingest_repository(project, str(source), skip_embeddings=True, compile_wiki_with_llm=False, settings=st)
    assert stats["memory_sweep"]["outdated"] == 2 and set(stats["memory_sweep"]["slugs"]) == {"status_a", "progress_b"}
    assert {n["slug"] for n in _notes(st, project)} == {"question_c", "people_d"}


def test_the_same_or_a_near_identical_agent_note_updates_instead_of_duplicating(shop):
    from src.ingestion.agent_memory import add_memory

    project, _, st, _ = shop
    add_memory(project, "Checking tax", "Reading the tier price code in the pricing module.", "status", "agent", "qa_agent", "s1", settings=st)
    same = add_memory(project, "Checking tax again", "Reading the tier price code in the pricing module.", "status", "agent", "qa_agent", "s1", settings=st)
    near = add_memory(project, "Tax check 3", "Reading the tier price code in the pricing module now.", "status", "agent", "qa_agent", "s1", settings=st)
    other = add_memory(project, "Different topic", "Waiting for the staging deploy to finish.", "status", "agent", "qa_agent", "s1", settings=st)
    assert same["slug"] == near["slug"] == "checking_tax" and same["updated"] is True and other["slug"] == "different_topic"
    with get_connection(st.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM agent_memory WHERE project_id = %s AND source = 'agent'", (project,)).fetchone()["n"] == 2
    # a different type is not a duplicate, and a loop of identical notes cannot hit the per-session cap
    assert add_memory(project, "Tax q", "Reading the tier price code in the pricing module.", "open_question", "agent", "qa_agent", "s1", settings=st)["slug"] == "tax_q"
    for _ in range(30):
        add_memory(project, "Spam", "Same words again and again.", "status", "agent", "qa_agent", "s_loop", settings=st)


def test_review_can_be_switched_off_explicitly_but_notes_still_expire(shop, monkeypatch):
    from src.ingestion.agent_memory import add_memory

    project, _, st, _ = shop
    monkeypatch.setenv("MEMORY_AGENT_NOTES_NEED_REVIEW", "false")
    res = add_memory(project, "Open item", "Waiting on QA.", "open_question", "agent", "qa_agent", "s1", settings=st)
    assert res["review_status"] == "approved" and res["expires_at"] and [n["slug"] for n in _notes(st, project)] == ["open_item"]


def test_memory_tools_tell_the_agent_a_note_is_waiting_and_hide_pending_notes(shop):
    from src.retrieval.memory_tools import recall_memory, remember

    project, _, st, _ = shop
    res = remember(project, "Working on pricing", "Reading tier price code.", "status")
    assert res["review_status"] == "pending" and res["source"] == "agent"
    seen = recall_memory(project, "pricing")
    assert seen["awaiting_review"] == 1 and all("pricing" not in n["title"].lower() for n in seen["notes"])
