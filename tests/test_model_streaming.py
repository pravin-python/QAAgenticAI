"""Model requests are streamed so a slow answer never leaves the connection silent, and a request dropped after a long wait
is not resent identically (src/providers/model_fallback.py).

Seen live (2026-12-14): the designer's nemotron-3.5-super with thinking on answered nothing for 340 s per request, the NVIDIA
gateway closed the silent connection every time, and the same request was sent 6 times (about 34 min) before the stage failed.
"""
from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from src.providers import model_fallback as mf
from src.qa_gen.agentic import researcher as rs


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("QA_LLM_RPM", "0")
    monkeypatch.setenv("QA_LLM_RETRY_MAX_WAIT", "1")
    monkeypatch.setenv("QA_LLM_RETRY_BASE", "0.01")
    for name in ("QA_LLM_STREAM", "QA_LLM_LONG_ATTEMPT", "QA_LLM_LONG_RETRIES", "QA_LLM_RETRIES"):
        monkeypatch.delenv(name, raising=False)
    mf.reset()
    yield
    mf.reset()


def text(t: str, partial: bool = False, **kw: Any) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=t)]), partial=partial, **kw)


def request() -> LlmRequest:
    return LlmRequest(model="openai/m", config=types.GenerateContentConfig())


def collect(model: Any, req: LlmRequest, stream: bool = False) -> List[Any]:
    async def go():
        return [r async for r in model.generate_content_async(req, stream=stream)]
    return asyncio.run(go())


def thinking_flag(req: LlmRequest) -> Any:
    opts = req.config.http_options
    return (((opts.extra_body if opts else None) or {}).get("chat_template_kwargs") or {}).get("enable_thinking")


def test_a_caller_wanting_one_answer_gets_it_from_a_streamed_request_without_the_chunks(monkeypatch):
    seen: List[bool] = []

    async def parent(self, req, stream=False):
        seen.append(stream)
        yield text("Hel", partial=True)
        yield text("lo", partial=True)
        yield text("Hello", usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=3,
                                                                                         candidates_token_count=2))

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    out = collect(mf.fallback_lite_llm([], model="openai/m", api_key="x"), request())
    assert seen == [True]  # streamed, so bytes flow while the model works
    assert [r.content.parts[0].text for r in out] == ["Hello"] and not out[0].partial


def test_a_caller_that_streams_still_gets_every_chunk_and_streaming_can_be_turned_off(monkeypatch):
    seen: List[bool] = []

    async def parent(self, req, stream=False):
        seen.append(stream)
        if stream:
            yield text("Hel", partial=True)
        yield text("Hello")

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    assert len(collect(mf.fallback_lite_llm([], model="openai/m", api_key="x"), request(), stream=True)) == 2
    monkeypatch.setenv("QA_LLM_STREAM", "0")
    assert len(collect(mf.fallback_lite_llm([], model="openai/m", api_key="x"), request())) == 1
    assert seen == [True, False]


def test_a_stream_cut_off_before_its_finish_reason_is_retried_like_a_dropped_connection(monkeypatch):
    calls = {"n": 0}

    async def parent(self, req, stream=False):
        calls["n"] += 1
        yield text("partial answ", partial=True)
        if calls["n"] == 1:
            yield text("partial answ", error_message="The stream ended without a finish reason; the response may be "
                                                     "truncated.")
            return
        yield text("full answer")

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    out = collect(mf.fallback_lite_llm([], model="openai/m", api_key="x"), request())
    assert calls["n"] == 2 and [r.content.parts[0].text for r in out] == ["full answer"]


class APIConnectionError(Exception):
    """What LiteLLM raised when the gateway closed the connection ("OpenAIException - Connection error.")."""


def test_a_long_dropped_request_is_sent_again_without_thinking_and_the_model_then_keeps_thinking_off(monkeypatch):
    monkeypatch.setenv("QA_LLM_LONG_ATTEMPT", "0.05")
    flags: List[Any] = []

    async def parent(self, req, stream=False):
        flags.append(thinking_flag(req))
        if thinking_flag(req) is not False:
            await asyncio.sleep(0.06)  # the gateway waits, then drops the silent connection
            raise APIConnectionError("litellm.InternalServerError: OpenAIException - Connection error.")
        yield text("cases")

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    model = mf.fallback_lite_llm([], model="openai/m", api_key="x", extra_body={"top_k": 20})
    model._qa_thinking_switch = True  # as bound_model does for `thinking: true`
    req = request()
    assert [r.content.parts[0].text for r in collect(model, req)] == ["cases"]
    assert flags == [None, False]  # one long failure, then the lighter request: not the same one again
    assert req.config.http_options.extra_body == {"top_k": 20, "chat_template_kwargs": {"enable_thinking": False}}
    assert mf.fallback_report()["degraded"] == {"openai/m": "thinking off"}
    flags.clear()
    collect(model, request())
    assert flags == [False]  # the next request goes without thinking at once, not after another 340 s


def test_without_a_thinking_switch_a_long_dropped_request_is_resent_once_not_five_times(monkeypatch):
    monkeypatch.setenv("QA_LLM_LONG_ATTEMPT", "0.05")
    calls = {"n": 0}

    async def parent(self, req, stream=False):
        calls["n"] += 1
        await asyncio.sleep(0.06)
        raise APIConnectionError("Connection error.")
        yield  # pragma: no cover

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    with pytest.raises(APIConnectionError):
        collect(mf.fallback_lite_llm([], model="openai/m", api_key="x"), request())
    assert calls["n"] == 2  # the request and one identical retry (QA_LLM_LONG_RETRIES=1), not 1 + QA_LLM_RETRIES
    assert mf.fallback_report()["degraded"] == {}


def test_quick_transient_errors_keep_every_retry(monkeypatch):
    calls = {"n": 0}

    async def parent(self, req, stream=False):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise APIConnectionError("Connection error.")  # fails at once: a blip, worth the same request again
        yield text("ok")

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    model = mf.fallback_lite_llm([], model="openai/m", api_key="x")
    model._qa_thinking_switch = True
    req = request()
    assert len(collect(model, req)) == 1 and calls["n"] == 4
    assert req.config.http_options is None  # thinking left on: the failures were not long ones


def test_bound_model_gives_a_thinking_stage_the_switch_and_leaves_other_stages_alone(monkeypatch):
    monkeypatch.setattr(mf, "_STAGE_YAML_CACHE", {"designer": {"thinking": True}, "judge": {"thinking": False},
                                                  "explorer": {}})
    designer = rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x"), stage="designer")
    judge = rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x"), stage="judge")
    explorer = rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x"), stage="explorer")
    assert designer._qa_thinking_switch and not judge._qa_thinking_switch and not explorer._qa_thinking_switch
    assert judge._additional_args["extra_body"]["chat_template_kwargs"]["enable_thinking"] is False


def test_every_stage_answer_has_an_output_cap(monkeypatch):
    """Seen live: with no cap the designer's answer and its repair turn each ran to the provider's 131,072 tokens."""
    monkeypatch.delenv("QA_LLM_MAX_OUTPUT_TOKENS", raising=False)
    monkeypatch.setattr(mf, "_STAGE_YAML_CACHE", {"designer": {"max_output_tokens": 40000}, "judge": {"max_output_tokens": 0}})
    mk = lambda st: rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x"), stage=st)  # noqa: E731
    assert mk("designer")._additional_args["max_tokens"] == 40000
    assert mk("explorer")._additional_args["max_tokens"] == 65536  # the default
    assert "max_tokens" not in mk("judge")._additional_args  # 0 = the provider's own limit
    monkeypatch.setenv("QA_LLM_MAX_OUTPUT_TOKENS", "30000")
    assert mk("explorer")._additional_args["max_tokens"] == 30000
    capped = rs.bound_model(mf.fallback_lite_llm([], model="openai/m", api_key="x", max_tokens=1000), stage="designer")
    assert capped._additional_args["max_tokens"] == 1000  # a caller's own limit is kept


def test_a_turn_inside_no_thinking_goes_without_thinking_and_the_next_one_with(monkeypatch):
    flags: List[Any] = []

    async def parent(self, req, stream=False):
        flags.append(thinking_flag(req))
        yield text("ok")

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    model = mf.fallback_lite_llm([], model="openai/m", api_key="x")
    model._qa_thinking_switch = True
    with mf.no_thinking():
        collect(model, request())
    collect(model, request())
    assert flags == [False, None]
    assert mf.fallback_report()["degraded"] == {}  # only that turn: the model is not degraded


def test_a_repair_after_a_very_long_reply_asks_for_a_shorter_one():
    from src.qa_gen.agentic.researcher import CUT_OFF_CHARS, json_repair_prompt
    assert "cut off" in json_repair_prompt("Unterminated string", reply_chars=CUT_OFF_CHARS + 1)
    assert "cut off" not in json_repair_prompt("Unterminated string", reply_chars=2000)


def test_every_testgen_stage_streams_its_requests_and_gets_its_own_stage_settings(monkeypatch):
    """Each LLM stage (context, explorer, designer, judge) builds its agent on the streaming wrapper with its stage's
    providers.yaml settings; the context stage once built its model without its stage name."""
    from src.providers import registry as reg
    from src.qa_gen.agentic import designer as ds, explorer as ex, judge as jd

    monkeypatch.setattr(mf, "_STAGE_YAML_CACHE", {"context": {"thinking": True}, "explorer": {"thinking": False},
                                                  "designer": {"thinking": True}, "judge": {"thinking": False}})

    class Registry:
        def get_adk_model(self, provider_name=None, model_name=None):
            return mf.fallback_lite_llm([], model="openai/m", api_key="x")

    monkeypatch.setattr(reg, "get_provider_registry", lambda: Registry())
    seen: List[bool] = []

    async def parent(self, req, stream=False):
        seen.append(stream)
        yield text("ok", partial=True)
        yield text("ok")

    monkeypatch.setattr(LiteLlm, "generate_content_async", parent)
    agents = {"context": rs.build_researcher("p", rs.CallLog(progress=False)),
              "explorer": ex.build_explorer("p", rs.CallLog(progress=False)),
              "designer": ds.build_designer("p", rs.CallLog(progress=False)),
              "judge": jd.build_judge()}
    for stage, agent in agents.items():
        seen.clear()
        out = collect(agent.model, request())
        assert seen == [True] and [r.partial for r in out] == [False], stage
    switch = {stage: agent.model._qa_thinking_switch for stage, agent in agents.items()}
    assert switch == {"context": True, "explorer": False, "designer": True, "judge": False}
    for stage in ("explorer", "judge"):
        body = agents[stage].model._additional_args["extra_body"]
        assert body["chat_template_kwargs"]["enable_thinking"] is False, stage
