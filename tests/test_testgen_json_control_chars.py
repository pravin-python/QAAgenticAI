from __future__ import annotations

from src.qa_gen.agentic.researcher import extract_json, parse_output


def test_raw_newline_and_tab_inside_a_string_are_accepted():
    # Seen live: the researcher's answer had a raw control character in a text value; strict JSON refused the whole reply.
    reply = '```\n{"requirements": [{"id": "R1", "text": "opens the form\nand shows the input\tat once", "source": "task"}]}\n```'
    data = extract_json(reply)
    assert data["requirements"][0]["text"] == "opens the form\nand shows the input\tat once"


def test_control_char_together_with_a_missing_comma_is_still_repaired():
    reply = '{"requirements": [{"id": "R1", "text": "a\nb"} {"id": "R2", "text": "c"}]}'
    assert [r["id"] for r in extract_json(reply)["requirements"]] == ["R1", "R2"]


def test_control_char_in_a_cut_off_reply():
    reply = '{"requirements": [{"id": "R1", "text": "a\nb"}, {"id": "R2", "text": "cut'
    assert extract_json(reply)["requirements"][0]["text"] == "a\nb"


def test_parse_output_with_control_char():
    out = parse_output('{"requirements": [{"id": "R1", "text": "x\ny", "source": "task", "status": "unclear", "unclear_reason": "q"}]}')
    assert out.requirements[0].text == "x\ny"
