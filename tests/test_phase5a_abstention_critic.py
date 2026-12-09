from __future__ import annotations

"""
Phase 5A items 1 and 2, offline: locked factual temperature, the abstention path ('No evidence found') measured with the
eval harness gate simulation, the documented production profile for STRICT_SUPPORT, and the fresh-context critic gate.
No model, no database. A live model run is NOT covered here.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from src.eval.harness import load_items, score_unanswerable_gate, simulate_gate
from src.providers.temperature import FACTUAL_TEMPERATURE, factual_complete, factual_generate_config
from src.retrieval.evidence import EvidenceLedger, clear_ledger, start_ledger
from src.retrieval.grounding import (
    ABSTAIN_TEXT,
    CLARIFICATION,
    GROUNDED,
    decide_grounding,
    grounding_locked,
    is_abstention,
)
from src.retrieval.support_check import (
    build_critic_prompt,
    check_support,
    critic_judge,
    llm_judge,
    support_policy,
    strict_support_enabled,
)

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "docs" / "eval" / "golden_questions.example.jsonl"


# ----------------------------------------------------------------------------- temperature
def test_factual_temperature_is_a_locked_zero():
    assert FACTUAL_TEMPERATURE == 0.0
    cfg = factual_generate_config()
    assert cfg is not None and cfg.temperature == 0.0


def test_factual_complete_forces_zero_even_when_the_client_default_is_higher():
    calls = []

    class Client:
        default_temperature = 0.1

        def complete(self, prompt, system_prompt=None, temperature=None, max_tokens=None):
            calls.append({"temperature": temperature, "system_prompt": system_prompt, "max_tokens": max_tokens})
            return "ok"

    assert factual_complete(Client(), "p", system_prompt="s", max_tokens=5) == "ok"
    assert calls == [{"temperature": 0.0, "system_prompt": "s", "max_tokens": 5}]
    with pytest.raises(TypeError):  # a caller cannot pass its own temperature
        factual_complete(Client(), "p", temperature=0.7)  # type: ignore[call-arg]


def test_every_factual_agent_is_built_at_temperature_zero(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-dummy-test")
    from qa_agent.agent import build_qa_agent
    from qa_agent.team.orchestrator import build_coordinator_agent
    from qa_agent.team.specialists import (
        build_ba_agent,
        build_qa_troubleshooter_agent,
        build_synthesizer_agent,
        build_tech_lead_agent,
    )
    from qa_agent.team.teacher import build_teacher_agent

    single = build_qa_agent(project_id="demo", provider_name="nvidia")
    agents = [
        single,
        build_ba_agent("demo", "nvidia"),
        build_tech_lead_agent("demo", "nvidia"),
        build_qa_troubleshooter_agent("demo", "nvidia"),
        build_synthesizer_agent("demo", "nvidia"),
        build_teacher_agent("demo", "nvidia"),
        build_coordinator_agent(single_agent=single, project_id="demo", provider_name="nvidia"),
    ]
    for a in agents:
        assert a.generate_content_config is not None and a.generate_content_config.temperature == 0.0, a.name


def test_rewrite_hyde_judge_and_critic_use_the_locked_helper():
    import inspect

    import importlib

    hybrid_search = importlib.import_module("src.retrieval.hybrid_search")
    support_check = importlib.import_module("src.retrieval.support_check")

    for fn in (hybrid_search.maybe_rewrite_hinglish_query, hybrid_search.maybe_generate_hyde_snippet, support_check.llm_judge, support_check.critic_judge):
        assert "factual_complete" in inspect.getsource(fn), fn.__name__


# ----------------------------------------------------------------------------- abstention path (item 1)
def test_golden_file_has_at_least_ten_new_unanswerable_questions():
    items = load_items(GOLDEN)
    unanswerable = [i for i in items if not i.answerable]
    assert len(unanswerable) >= 12  # the 2 that existed plus the 10 added in Phase 5A
    assert len({i.id for i in items}) == len(items)
    assert {"nothing_found", "near_miss", "out_of_date"} <= {i.category for i in unanswerable}


def test_every_unanswerable_question_ends_as_no_evidence_found_offline():
    report = score_unanswerable_gate(load_items(GOLDEN))
    assert report["unanswerable"] >= 12
    assert report["no_evidence_returns"] == report["unanswerable"], report["leaked_ids"]
    assert report["abstention_recall"]["rate"] == 1.0 and report["leaked_ids"] == []


@pytest.mark.parametrize(
    "draft,tools",
    [
        ("The service handles it in src/core.py and returns 200.", ["search"]),  # confident, uncited
        ("It lives in [src/core.py:1-50@abc1234567].", ["search"]),  # cites a span nobody retrieved
        ("From memory: it is 30 days.", []),  # no tool at all
        ("See [wiki:modules/core.md].", ["search"]),  # wiki is not evidence
    ],
)
def test_gate_replaces_unsupported_drafts_with_the_abstention_text(draft, tools):
    res = simulate_gate(draft, tools)
    assert res["answer"].startswith(ABSTAIN_TEXT) and not res["grounded"]


def test_gate_keeps_a_verified_answer_and_an_explicit_abstention():
    ledger = EvidenceLedger()
    ledger.add_code("src/pay.py", 10, 40, "abc1234567")
    ok = simulate_gate("Charges go through charge [src/pay.py:10-40@abc1234567].", ["search"], ledger)
    assert ok["verdict"] == GROUNDED and ok["valid_citations"]
    refused = simulate_gate(ABSTAIN_TEXT, ["search"])
    assert refused["abstained"] and refused["answer"] == ABSTAIN_TEXT


def test_hard_lock_cannot_be_switched_off_in_the_production_profile():
    assert grounding_locked(SimpleNamespace(strict_grounding=True, answer_profile="default")) is True
    assert grounding_locked(SimpleNamespace(strict_grounding=False, answer_profile="default")) is False  # debugging switch stays
    assert grounding_locked(SimpleNamespace(strict_grounding=False, answer_profile="production")) is True
    assert is_abstention("No evidence found in the knowledge base.") is True
    assert is_abstention("No verified evidence found.") is True


def test_clarification_is_allowed_only_when_crag_asked_for_it():
    from src.retrieval.citation_verifier import CitationCheckReport

    report = CitationCheckReport()
    ledger = start_ledger()
    try:
        text = "Clarification needed: which module do you mean?"
        assert decide_grounding(text, report, ["search"])[0] != CLARIFICATION  # CRAG did not ask: it is just an uncited answer
        ledger.note_retrieval({"status": "low_confidence", "action": "clarify"})
        assert decide_grounding(text, report, ["search"]) == (CLARIFICATION, "crag_clarification")
        ledger.note_retrieval({"status": "low_confidence", "action": "abstain"})
        assert decide_grounding(text, report, ["search"])[0] != CLARIFICATION
    finally:
        clear_ledger()


# ----------------------------------------------------------------------------- strict support profile (item 1)
def test_defaults_keep_strict_support_off_and_the_profile_is_explicit():
    from src.config import AppSettings

    s = AppSettings(_env_file=None)
    assert s.strict_support is False and s.answer_profile == "default" and s.critic_gate is False
    assert s.enable_crag is False and s.enable_cag_tier is False and s.source_data_sandbox is True
    off = support_policy(s)
    assert off["strict"] is False and off["critic"] is False and off["judge"] is False and strict_support_enabled(s) is False
    prod = support_policy(AppSettings(_env_file=None, ANSWER_PROFILE="production"))
    assert prod["strict"] and prod["judge"] and prod["critic"] and prod["critic_fail_closed"] and prod["critic_scope"] == "all"
    assert support_policy(AppSettings(_env_file=None, STRICT_SUPPORT="true"))["strict"] is True


# ----------------------------------------------------------------------------- critic gate (item 2)
SPAN = "def charge(order):\n    total = order.subtotal + order.tax\n    return gateway.create_charge(total)\n"


def test_critic_prompt_contains_only_the_claim_and_the_fenced_span():
    claim = "charge adds subtotal and tax"
    prompt = build_critic_prompt(claim, SPAN)
    assert claim in prompt and "order.subtotal + order.tax" in prompt
    assert "<source_data" in prompt and "</source_data>" in prompt  # the span is fenced as data
    # nothing else of the generator can be in it: it is built from the two arguments only
    assert build_critic_prompt("x", "y").count("CLAIM:") == 1
    import inspect

    assert list(inspect.signature(build_critic_prompt).parameters) == ["claim", "span"]


def test_critic_is_an_independent_call_at_temperature_zero(monkeypatch):
    seen = {}

    class Client:
        def complete(self, prompt, system_prompt=None, temperature=None, max_tokens=None):
            seen.update(prompt=prompt, system=system_prompt, temperature=temperature)
            return "UNSUPPORTED"

    class Registry:
        def get_llm_client(self, provider_name=None, model_name=None):
            seen["provider"], seen["model"] = provider_name, model_name
            return Client()

    settings = SimpleNamespace(critic_provider="other", critic_model="strong-model")
    critic = critic_judge(settings, Registry())
    assert critic("a claim", SPAN) is False
    assert seen["temperature"] == 0.0 and seen["provider"] == "other" and seen["model"] == "strong-model"
    assert "no question, no" in seen["system"]  # told it sees nothing else
    assert "earlier answer" in seen["system"]

    # Fallback llm_judge also runs at 0.0 and fences the span in <source_data>
    judge_seen = {}

    class JClient:
        def complete(self, prompt, system_prompt=None, temperature=None, max_tokens=None):
            judge_seen.update(prompt=prompt, temperature=temperature)
            return "SUPPORTED"

    j = llm_judge(settings, SimpleNamespace(get_llm_client=lambda: JClient()))
    assert j("a claim", SPAN) is True
    assert judge_seen["temperature"] == 0.0 and "<source_data" in judge_seen["prompt"] and "</source_data>" in judge_seen["prompt"]


def _answer(claim_words: str) -> str:
    return f"{claim_words} [src/pay.py:1-3@abc1234567]."


def _reader(_c):
    return SPAN


def test_critic_in_scope_all_can_only_downgrade_an_accepted_pair():
    answer = _answer("The charge function adds the order subtotal and tax and calls the gateway create_charge")
    base = check_support(answer, _reader)
    assert base["passed"] and base["critic_pairs"] == 0
    seen = []
    veto = lambda claim, span: seen.append((claim, span)) is None and False  # noqa: E731  (always UNSUPPORTED)
    gated = check_support(answer, _reader, critic=veto, critic_scope="all")
    assert not gated["passed"] and gated["critic_overrides"] == 1 and gated["unsupported"][0]["decided_by"] == "critic"
    assert len(seen) == 1 and set(seen[0]) == {seen[0][0], SPAN}  # it was shown exactly (claim, span)
    # the critic never rescues a clearly unsupported pair
    bad = check_support(_answer("Refunds are processed within ninety days through the mainframe settlement queue"), _reader, critic=lambda c, s: True, critic_scope="all")
    assert not bad["passed"] and bad["unsupported"][0]["decided_by"] == "checker"


def test_critic_scope_disputed_leaves_clear_pairs_alone_and_decides_the_dispute_band():
    clear = _answer("The charge function adds the order subtotal and tax and calls the gateway create_charge")
    calls = []
    res = check_support(clear, _reader, critic=lambda c, s: calls.append(1) or False, critic_scope="disputed")
    assert res["passed"] and calls == []  # a clearly supported pair is not sent to the critic
    disputed = _answer("The charge function adds subtotal and a surcharge percentage")  # some terms missing: dispute band
    res = check_support(disputed, _reader, critic=lambda c, s: True, critic_scope="disputed")
    assert res["critic_pairs"] == 1 and res["passed"]
    res = check_support(disputed, _reader, critic=lambda c, s: False, critic_scope="disputed")
    assert res["critic_pairs"] == 1 and not res["passed"] and res["unsupported"][0]["decided_by"] == "critic"


def test_unavailable_critic_is_fail_closed_only_when_asked():
    answer = _answer("The charge function adds the order subtotal and tax and calls the gateway create_charge")
    soft = check_support(answer, _reader, critic=lambda c, s: None, critic_scope="all", critic_fail_closed=False)
    assert soft["passed"] and soft["critic_unavailable"] == 1
    hard = check_support(answer, _reader, critic=lambda c, s: None, critic_scope="all", critic_fail_closed=True)
    assert not hard["passed"] and hard["unsupported"][0]["decided_by"] == "critic_unavailable"


def test_run_support_check_production_profile_fails_closed_without_a_critic(monkeypatch):
    from src.retrieval import support_check

    monkeypatch.setattr(support_check, "default_span_reader", lambda project_id: _reader)
    monkeypatch.setattr(support_check, "embedding_similarity", lambda registry=None: None)
    monkeypatch.setattr(support_check, "critic_judge", lambda settings, registry=None: None)
    monkeypatch.setattr(support_check, "llm_judge", lambda settings, registry=None: None)
    settings = SimpleNamespace(
        answer_profile="production", strict_support=False, use_llm_support_judge=False, critic_gate=False, critic_scope="disputed",
        critic_fail_closed=False, support_use_embeddings=False, support_min_overlap=0.5, support_dispute_band=0.2, support_sim_high=0.75, support_sim_low=0.35,
    )
    answer = _answer("The charge function adds the order subtotal and tax and calls the gateway create_charge")
    res = support_check.run_support_check(answer, "p", settings)
    assert res["passed"] is False and res["policy"] == "production" and res["critic_unavailable"] >= 1
    # the default profile is unchanged: same inputs pass
    settings.answer_profile = "default"
    assert support_check.run_support_check(answer, "p", settings)["passed"] is True


def test_strict_support_path_in_the_agent_turns_an_unsupported_answer_into_an_abstention(monkeypatch):
    """The real ask_agent_async with a scripted runner: STRICT_SUPPORT via the production profile, claim not in the cited span."""
    import asyncio

    import google.adk.runners as adk_runners

    from qa_agent import agent as agent_mod
    from src.retrieval import support_check
    from src.retrieval.evidence import get_ledger

    class Runner:
        def __init__(self, **kwargs):
            pass

        async def run_async(self, user_id, session_id, new_message):
            ledger = get_ledger()
            ledger.note_search("charge")
            ledger.add_code("src/pay.py", 1, 3, "abc1234567890")
            yield SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(function_call=SimpleNamespace(name="search"), text=None)]), is_final_response=lambda: False)
            text = "Refunds are processed within ninety days through the mainframe settlement queue [src/pay.py:1-3@abc1234567]."
            yield SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(function_call=None, text=text)]), is_final_response=lambda: True)

    monkeypatch.setattr(adk_runners, "Runner", Runner)
    monkeypatch.setattr(agent_mod, "build_qa_agent", lambda **kw: object())
    monkeypatch.setattr(support_check, "default_span_reader", lambda project_id: _reader)
    monkeypatch.setattr(support_check, "embedding_similarity", lambda registry=None: None)
    monkeypatch.setattr(support_check, "critic_judge", lambda settings, registry=None: (lambda c, s: False))
    monkeypatch.setattr(support_check, "llm_judge", lambda settings, registry=None: None)
    fake = SimpleNamespace(
        answer_profile="production", strict_support=False, strict_grounding=False, enable_support_check=False, use_llm_support_judge=False,
        critic_gate=False, critic_scope="disputed", critic_fail_closed=False, support_use_embeddings=False, support_min_overlap=0.5,
        support_dispute_band=0.2, support_sim_high=0.75, support_sim_low=0.35, enable_query_cache=False, enable_fast_model_shadow=False,
        raw_dir=Path("."), active_llm_provider="x", active_llm_model="y", database_url="", default_project_slug="p",
    )
    monkeypatch.setattr(agent_mod, "get_settings", lambda: fake)
    res = asyncio.run(agent_mod.ask_agent_async("When are refunds processed?", project_id="p"))
    assert is_abstention(res["answer"]) and res["grounded"] is False
    assert "do not support" in res["answer"] or res["answer"].startswith(ABSTAIN_TEXT)  # names the cause when evidence was retrieved
    assert res["verdict_reason"] == "unsupported_claims"  # the lock held although STRICT_GROUNDING=false: production profile
