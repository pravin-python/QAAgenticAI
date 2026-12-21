from pathlib import Path

import pytest

from src.qa_gen.agentic import site_context
from src.qa_gen.agentic.researcher import task_prompt


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(site_context, "site_context_path", lambda project: tmp_path / f"{project}.md")
    return tmp_path


def test_save_and_load_round_trip_keeps_long_text(store):
    text = "Shipping is free above 75 EUR.\n" * 20000  # well past the 128 KiB single-argument limit
    site_context.save_site_context("shop", text)
    assert site_context.load_site_context("shop") == text.strip()


def test_empty_text_removes_the_file(store):
    site_context.save_site_context("shop", "something")
    site_context.save_site_context("shop", "   ")
    assert site_context.load_site_context("shop") == ""
    assert not (store / "shop.md").exists()


def test_missing_project_has_no_context(store):
    assert site_context.load_site_context("unknown") == ""


def test_prompt_contains_site_context_block_after_task():
    prompt = task_prompt("Test checkout", "https://shop.example", {}, "Guests can check out without an account.")
    assert "SITE CONTEXT (written by a person" in prompt
    assert "<<<\nGuests can check out without an account.\n>>>" in prompt
    assert prompt.index("TASK (written by a person)") < prompt.index("SITE CONTEXT")


def test_prompt_unchanged_without_site_context():
    assert "SITE CONTEXT" not in task_prompt("Test checkout", None, {})
    assert "SITE CONTEXT" not in task_prompt("Test checkout", None, {}, "   ")
