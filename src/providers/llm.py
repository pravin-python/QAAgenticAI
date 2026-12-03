from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional


class BaseLLMClient(ABC):
    """Lightweight direct LLM client for query rewriting, contextual prefixes, and wiki compilation."""

    provider_name: str
    model_name: str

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
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.api_base = api_base
        self.api_key = api_key or "not-needed"
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens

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

        resp = client.chat.completions.create(
            model=self.model_name,
            messages=messages,
            temperature=self.default_temperature if temperature is None else temperature,
            max_tokens=self.default_max_tokens if max_tokens is None else max_tokens,
        )
        return (resp.choices[0].message.content or "").strip()


class GeminiLLMClient(BaseLLMClient):
    """Direct Google Gemini client using the official google-genai SDK."""

    def __init__(
        self,
        provider_name: str,
        model_name: str,
        api_key: str,
        default_temperature: float = 0.1,
        default_max_tokens: int = 4096,
    ) -> None:
        self.provider_name = provider_name
        self.model_name = model_name
        self.api_key = api_key
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens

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
        resp = client.models.generate_content(
            model=self.model_name,
            contents=prompt,
            config=config,
        )
        return (resp.text or "").strip()
