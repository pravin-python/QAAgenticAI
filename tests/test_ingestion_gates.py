from __future__ import annotations

from pathlib import Path

from src.ingestion.brd_parser import evaluate_page_gates, parse_brd_document
from src.ingestion.secrets_gate import is_path_excluded, scan_text_for_secrets
from src.ingestion.wiki_compiler import verify_entities_against_graph
from src.retrieval.citation_verifier import verify_answer_citations


def test_secrets_gate_blocks_env_and_keys():
    excluded, reason = is_path_excluded("config/.env.production")
    assert excluded is True
    assert "excluded_pattern" in reason

    hits = scan_text_for_secrets("NVIDIA_API_KEY=nvapi-1234567890abcdefghijklmno")
    assert "nvidia_api_key" in hits


def test_brd_page_gates_detect_silent_drops_and_loops():
    layer = "Section 4.2 Payment SLA must respond in 200 ms with 99.9% uptime and $50 limit."
    good = evaluate_page_gates(1, layer, layer)
    assert good.passed is True

    dropped = evaluate_page_gates(2, "Section 4.2 Payment SLA", layer)
    assert dropped.passed is False
    assert any("char_ratio" in r or "missing_numbers" in r for r in dropped.reasons)

    loop_para = "This paragraph repeats identically many times in a broken OCR output block with more than eighty characters."
    looped = evaluate_page_gates(3, f"{loop_para}\n\n{loop_para}\n\n{loop_para}", None)
    assert looped.passed is False
    assert looped.has_loop is True


def test_brd_markdown_parser_extracts_outline_and_requirements(tmp_path: Path):
    brd = tmp_path / "sample_brd.md"
    brd.write_text(
        "# 1 Payment Module\n"
        "REQ-PAY-001 The system shall support idempotent card charges with a 15 second timeout.\n\n"
        "## 1.1 Refunds\n"
        "The system must allow partial refunds within 30 days of settlement.\n",
        encoding="utf-8",
    )
    res = parse_brd_document(
        project_id="test_proj",
        snapshot_id=1,
        source_id="src_brd_1",
        input_file=brd,
        raw_docs_dir=tmp_path / "raw_docs",
        version_label="v1",
    )
    assert res.page_count >= 1
    assert len(res.outline_nodes) >= 2
    assert any(r["req_uid"] == "REQ-PAY-001" for r in res.requirements)
    assert len(res.requirements) >= 2


def test_etf_entity_and_citation_verifiers(tmp_path: Path):
    ok, missing = verify_entities_against_graph(
        "Calls `PaymentService.charge` in `src/pay.py`.",
        {"PaymentService.charge", "src/pay.py"},
    )
    assert ok is True
    assert missing == []

    ok2, missing2 = verify_entities_against_graph(
        "Calls `GhostBillingEngine` in `src/fake.py`.",
        {"PaymentService.charge", "src/pay.py"},
    )
    assert ok2 is False
    assert "GhostBillingEngine" in missing2

    sample = tmp_path / "app.py"
    sample.write_text("line1\nline2\nline3\n", encoding="utf-8")
    good_cite = verify_answer_citations("Implemented in [app.py:1-3@abc1234].", repo_dir=tmp_path)
    assert good_cite.passed is True
    bad_cite = verify_answer_citations("Implemented in [app.py:1-99@abc1234].", repo_dir=tmp_path)
    assert bad_cite.passed is False
