# llm_providers.py
"""
Pluggable LLM backends for the headline analyser.

Two providers ship in the box:

  * ``ollama``             - local Ollama server (default), /api/chat
  * ``openai_compatible``  - any OpenAI-style /chat/completions endpoint
                             (OpenAI, OpenRouter, LM Studio, vLLM, llama.cpp, ...)

Select with LLM_PROVIDER. A provider only knows how to (a) check that its endpoint
is reachable and (b) turn a system + user prompt into raw text. Parsing, caching,
concurrency and the rules-based fallback live in llm_engine.py.
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List

import aiohttp

import trading_config as cfg

logger = logging.getLogger("squawkbox.llm.providers")

PROVIDER_OLLAMA = "ollama"
PROVIDER_OPENAI = "openai_compatible"
KNOWN_PROVIDERS = (PROVIDER_OLLAMA, PROVIDER_OPENAI)


class ProviderError(Exception):
    """The endpoint could not be reached or returned an unusable HTTP response."""


@dataclass
class ProviderHealth:
    ok: bool
    detail: str = ""
    models: List[str] = field(default_factory=list)


class LLMProvider(ABC):
    name: str = ""

    def __init__(self, base_url: str, model: str, api_key: str = ""):
        self.base_url = (base_url or "").rstrip("/")
        self.model = model
        self.api_key = api_key

    @abstractmethod
    async def health(self, session: aiohttp.ClientSession) -> ProviderHealth:
        """Probe the endpoint (short timeout). Never raises."""

    @abstractmethod
    async def complete(self, session: aiohttp.ClientSession, system: str, user: str) -> str:
        """Return the raw model text. Raises ProviderError when the endpoint fails."""

    def describe(self) -> dict:
        return {"provider": self.name, "base_url": self.base_url, "model": self.model}


class OllamaProvider(LLMProvider):
    name = PROVIDER_OLLAMA

    async def health(self, session) -> ProviderHealth:
        try:
            async with session.get(f"{self.base_url}/api/tags", timeout=aiohttp.ClientTimeout(total=3)) as resp:
                if resp.status != 200:
                    return ProviderHealth(False, f"HTTP {resp.status} from {self.base_url}/api/tags")
                data = await resp.json()
        except Exception as e:
            return ProviderHealth(False, f"cannot reach Ollama at {self.base_url}: {e}")
        models = [m.get("name", "") for m in data.get("models", [])]
        base = self.model.split(":")[0]
        if any(base in m for m in models):
            return ProviderHealth(True, f"model '{self.model}' ready", models)
        return ProviderHealth(
            False, f"Ollama is running but model '{self.model}' is not pulled (run: ollama pull {self.model})", models
        )

    async def complete(self, session, system: str, user: str) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "options": {
                "temperature": 0.0,
                "num_predict": 4096,   # large enough for <think> reasoning blocks
                "top_p": 0.9,
            },
        }
        try:
            async with session.post(f"{self.base_url}/api/chat", json=payload) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise ProviderError(f"Ollama HTTP {resp.status}: {text[:200]}")
                data = await resp.json()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Ollama call failed: {type(e).__name__}: {e}") from e
        return (data.get("message") or {}).get("content", "") or ""


class OpenAICompatibleProvider(LLMProvider):
    name = PROVIDER_OPENAI

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def health(self, session) -> ProviderHealth:
        if not self.base_url:
            return ProviderHealth(False, "LLM_BASE_URL is not set")
        try:
            async with session.get(
                f"{self.base_url}/models", headers=self._headers(), timeout=aiohttp.ClientTimeout(total=5)
            ) as resp:
                if resp.status in (401, 403):
                    return ProviderHealth(False, f"HTTP {resp.status}: check LLM_API_KEY")
                if resp.status != 200:
                    return ProviderHealth(False, f"HTTP {resp.status} from {self.base_url}/models")
                data = await resp.json()
        except Exception as e:
            return ProviderHealth(False, f"cannot reach {self.base_url}: {e}")
        models = [m.get("id", "") for m in (data.get("data") or []) if isinstance(m, dict)]
        if models and self.model not in models:
            # Not fatal: many gateways serve aliases that /models does not list.
            logger.warning(f"Model '{self.model}' not listed by {self.base_url}/models")
            return ProviderHealth(True, f"endpoint reachable (model '{self.model}' not listed)", models)
        return ProviderHealth(True, f"model '{self.model}' ready", models)

    async def complete(self, session, system: str, user: str) -> str:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.0,
            "max_tokens": cfg.LLM_MAX_TOKENS,
            "stream": False,
        }
        try:
            async with session.post(
                f"{self.base_url}/chat/completions", json=payload, headers=self._headers()
            ) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise ProviderError(f"HTTP {resp.status} from chat/completions: {text[:200]}")
                data = await resp.json()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"chat/completions call failed: {type(e).__name__}: {e}") from e
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError(f"unexpected chat/completions response shape: {str(data)[:200]}") from e


def create_provider() -> LLMProvider:
    """Build the provider selected by LLM_PROVIDER (default: ollama)."""
    name = cfg.LLM_PROVIDER
    if name == PROVIDER_OPENAI:
        return OpenAICompatibleProvider(cfg.LLM_BASE_URL, cfg.LLM_MODEL, cfg.LLM_API_KEY)
    if name != PROVIDER_OLLAMA:
        logger.warning(f"Unknown LLM_PROVIDER '{name}' (expected one of {KNOWN_PROVIDERS}); using ollama")
    return OllamaProvider(cfg.OLLAMA_BASE_URL, cfg.OLLAMA_MODEL)
