"""Pluggable LLM layer. Set LLM_PROVIDER in .env to one of:

groq (default, free key) | ollama (local, offline) | gemini (free key) | openai | anthropic | extractive (no LLM)

All providers get the same prompt and run at temperature 0 so answers can be replayed.
If the chosen provider fails (no key, no network, Ollama not running), the pipeline falls back
to LLM_FALLBACK_PROVIDER (default: extractive, which quotes the best supporting sentences).
"""
from __future__ import annotations

import logging

import requests

from app.config import settings

log = logging.getLogger("llm")


class LLMError(RuntimeError):
    pass


class Provider:
    name = "base"
    model = ""

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model}" if self.model else self.name

    def available(self) -> tuple[bool, str]:
        return True, "ok"

    def generate(self, system: str, user: str, max_tokens: int = 700, json_mode: bool = False) -> str:
        raise NotImplementedError


class GroqProvider(Provider):
    name = "groq"

    def __init__(self) -> None:
        self.model = settings.groq_model
        self._client = None

    def available(self):
        return (bool(settings.groq_api_key), "ok" if settings.groq_api_key else "GROQ_API_KEY is not set in .env")

    def generate(self, system, user, max_tokens=700, json_mode=False):
        if not settings.groq_api_key:
            raise LLMError("GROQ_API_KEY is not set")
        from openai import OpenAI

        if self._client is None:
            self._client = OpenAI(api_key=settings.groq_api_key, base_url="https://api.groq.com/openai/v1",
                                  timeout=settings.llm_timeout_s, max_retries=2)
        kwargs = dict(model=self.model, temperature=0, seed=42, max_tokens=max_tokens,
                      messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if "gpt-oss" in self.model:
            kwargs["extra_body"] = {"reasoning_effort": "low", "include_reasoning": False}
            kwargs["max_tokens"] = max_tokens + 600  # reasoning tokens count towards the limit
        try:
            r = self._client.chat.completions.create(**kwargs)
        except Exception as e:
            if "extra_body" in kwargs and "reasoning" in str(e).lower():
                kwargs.pop("extra_body")
                r = self._client.chat.completions.create(**kwargs)
            else:
                raise LLMError(f"Groq call failed: {e}") from e
        return (r.choices[0].message.content or "").strip()


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self) -> None:
        self.model = settings.ollama_model

    def available(self):
        try:
            r = requests.get(f"{settings.ollama_base_url}/api/tags", timeout=2)
            names = [m["name"] for m in r.json().get("models", [])]
            if not any(n == self.model or n.split(":")[0] == self.model.split(":")[0] for n in names):
                return False, f"Ollama is running but model {self.model} is not pulled (run: ollama pull {self.model})"
            return True, "ok"
        except Exception:
            return False, f"Ollama is not running at {settings.ollama_base_url}"

    def generate(self, system, user, max_tokens=700, json_mode=False):
        body = {
            "model": self.model,
            "stream": False,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "options": {"temperature": 0, "seed": 42, "num_ctx": 8192, "num_predict": max_tokens},
            "keep_alive": "30m",
        }
        if json_mode:
            body["format"] = "json"
        try:
            r = requests.post(f"{settings.ollama_base_url}/api/chat", json=body, timeout=settings.llm_timeout_s * 3)
            r.raise_for_status()
            return r.json()["message"]["content"].strip()
        except Exception as e:
            raise LLMError(f"Ollama call failed: {e}") from e


class GeminiProvider(Provider):
    name = "gemini"

    def __init__(self) -> None:
        self.model = settings.gemini_model

    def available(self):
        return (bool(settings.gemini_api_key), "ok" if settings.gemini_api_key else "GEMINI_API_KEY is not set in .env")

    def generate(self, system, user, max_tokens=700, json_mode=False):
        if not settings.gemini_api_key:
            raise LLMError("GEMINI_API_KEY is not set")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        cfg = {"temperature": 0, "maxOutputTokens": max_tokens + 1024, "seed": 42}
        if json_mode:
            cfg["responseMimeType"] = "application/json"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": cfg,
        }
        try:
            r = requests.post(url, json=body, headers={"x-goog-api-key": settings.gemini_api_key},
                              timeout=settings.llm_timeout_s)
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts).strip()
        except Exception as e:
            raise LLMError(f"Gemini call failed: {e}") from e


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self) -> None:
        self.model = settings.openai_model

    def available(self):
        return (bool(settings.openai_api_key), "ok" if settings.openai_api_key else "OPENAI_API_KEY is not set in .env")

    def generate(self, system, user, max_tokens=700, json_mode=False):
        from openai import OpenAI

        try:
            client = OpenAI(api_key=settings.openai_api_key, timeout=settings.llm_timeout_s)
            kw = dict(model=self.model, temperature=0, seed=42, max_tokens=max_tokens,
                      messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
            if json_mode:
                kw["response_format"] = {"type": "json_object"}
            r = client.chat.completions.create(**kw)
            return (r.choices[0].message.content or "").strip()
        except Exception as e:
            raise LLMError(f"OpenAI call failed: {e}") from e


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(self) -> None:
        self.model = settings.anthropic_model

    def available(self):
        return (bool(settings.anthropic_api_key),
                "ok" if settings.anthropic_api_key else "ANTHROPIC_API_KEY is not set in .env")

    def generate(self, system, user, max_tokens=700, json_mode=False):
        import anthropic

        try:
            client = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=settings.llm_timeout_s)
            r = client.messages.create(model=self.model, max_tokens=max_tokens, system=system,
                                       messages=[{"role": "user", "content": user}])
            return "".join(b.text for b in r.content if getattr(b, "type", "") == "text").strip()
        except Exception as e:
            raise LLMError(f"Anthropic call failed: {e}") from e


class ExtractiveProvider(Provider):
    """No LLM: the pipeline builds the answer from the best supporting sentences (see qa.generator)."""

    name = "extractive"

    def generate(self, system, user, max_tokens=700, json_mode=False):
        raise LLMError("extractive provider does not generate text")


PROVIDERS = {
    "groq": GroqProvider, "ollama": OllamaProvider, "gemini": GeminiProvider,
    "openai": OpenAIProvider, "anthropic": AnthropicProvider, "extractive": ExtractiveProvider,
}


def get_provider(name: str | None = None) -> Provider:
    name = (name or settings.llm_provider).lower()
    if name not in PROVIDERS:
        log.warning("Unknown LLM_PROVIDER %s; using extractive.", name)
        name = "extractive"
    return PROVIDERS[name]()
