from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Optional

from src.providers.usage_tracker import estimate_tokens, record_model_usage


class BaseLLMClient(ABC):
    """Lightweight direct LLM client for query rewriting, contextual prefixes, and wiki compilation."""

    provider_name: str
    model_name: str
    usage_db_url: Optional[str] = None

    @abstractmethod
    def complete(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: int = 2048,
    ) -> str:
        """Generate a text completion."""


class OpenAICompatibleLLMClient(BaseLLMClient):
    """Works with NVIDIA NIM, OpenAI GPT, Ollama, OpenRouter, vLLM, etc."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        api_base: str,
        api_key: str,
        default_temperature: float = 0.1,
        default_max_tokens: int = 4096,
        usage_db_url: Optional[str] = None,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.api_base = api_base
        self.api_key = api_key or "not-needed"
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens
        self.usage_db_url = usage_db_url

    def complete(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        from openai import OpenAI

        client = OpenAI(base_url=self.api_base, api_key=self.api_key)
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        t0 = time.perf_counter()
        try:
            resp = client.chat.completions.create(
                model=self.model_name,
                messages=messages,
                temperature=self.default_temperature if temperature is None else temperature,
                max_tokens=self.default_max_tokens if max_tokens is None else max_tokens,
            )
            text = (resp.choices[0].message.content or "").strip()
            usage = getattr(resp, "usage", None)
            if usage is not None:
                in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
                out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
                tot_tok = getattr(usage, "total_tokens", None)
                estimated = in_tok == 0 and out_tok == 0
                if estimated:
                    in_tok = estimate_tokens([system_prompt, prompt])
                    out_tok = estimate_tokens([text])
            else:
                in_tok = estimate_tokens([system_prompt, prompt])
                out_tok = estimate_tokens([text])
                tot_tok = None
                estimated = True
            record_model_usage(
                provider=self.provider_name,
                model_name=self.model_name,
                role="llm",
                operation="chat_completion",
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                tokens_estimated=estimated,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                database_url=self.usage_db_url,
            )
            return text
        except Exception as exc:
            record_model_usage(
                provider=self.provider_name,
                model_name=self.model_name,
                role="llm",
                operation="chat_completion",
                input_tokens=estimate_tokens([system_prompt, prompt]),
                tokens_estimated=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                status="error",
                error_message=str(exc),
                database_url=self.usage_db_url,
            )
            raise


class GeminiLLMClient(BaseLLMClient):
    """Direct Google Gemini client using the official google-genai SDK."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        api_key: str,
        default_temperature: float = 0.1,
        default_max_tokens: int = 4096,
        usage_db_url: Optional[str] = None,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.api_key = api_key
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens
        self.usage_db_url = usage_db_url

    def complete(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.api_key)
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=self.default_temperature if temperature is None else temperature,
            max_output_tokens=self.default_max_tokens if max_tokens is None else max_tokens,
        )
        t0 = time.perf_counter()
        try:
            resp = client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=config,
            )
            text = (resp.text or "").strip()
            meta = getattr(resp, "usage_metadata", None)
            if meta is not None:
                in_tok = int(getattr(meta, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(meta, "candidates_token_count", 0) or 0)
                tot_tok = getattr(meta, "total_token_count", None)
                estimated = in_tok == 0 and out_tok == 0
                if estimated:
                    in_tok = estimate_tokens([system_prompt, prompt])
                    out_tok = estimate_tokens([text])
            else:
                in_tok = estimate_tokens([system_prompt, prompt])
                out_tok = estimate_tokens([text])
                tot_tok = None
                estimated = True
            record_model_usage(
                provider=self.provider_name,
                model_name=self.model_name,
                role="llm",
                operation="generate_content",
                input_tokens=in_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                tokens_estimated=estimated,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                database_url=self.usage_db_url,
            )
            return text
        except Exception as exc:
            record_model_usage(
                provider=self.provider_name,
                model_name=self.model_name,
                role="llm",
                operation="generate_content",
                input_tokens=estimate_tokens([system_prompt, prompt]),
                tokens_estimated=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                status="error",
                error_message=str(exc),
                database_url=self.usage_db_url,
            )
            raise
