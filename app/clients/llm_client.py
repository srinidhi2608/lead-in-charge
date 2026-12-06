"""Pluggable LLM client, used ONLY for structured JSON extraction from standup notes.

Guardrail (CLAUDE.md #3): the provider comes only from ``llm.*`` in the YAML. Any provider other
than ``ollama`` is refused unless ``llm.allow_external_api`` is true, checked three times: when the
config loads (``app/config.py``), when the client is built (:func:`create_llm_client`) and before
every request (:meth:`BaseLLMClient.complete_json`). With ``llm.redact_emails`` an external call
sees ``MEMBER_n`` tokens instead of email addresses; tokens are mapped back locally.

Adapters: ``ollama`` (``/api/chat``), ``openai`` and ``openai_compatible`` (``/v1/chat/completions``),
``azure_openai`` (``/openai/deployments/{d}/chat/completions``), ``gemini``
(``/v1beta/models/{m}:generateContent``) and ``anthropic`` (``/v1/messages``). Every one asks for
JSON output; replies are still parsed defensively (code fences, prose around the object).
All HTTP goes through an injectable ``httpx.Client`` that trusts ``default_ssl_context()``.
"""

from __future__ import annotations

import json
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.clients._http import request_with_retry
from app.clients.tls import default_ssl_context, is_tls_verification_error, tls_failure_hint
from app.config import LOCAL_LLM_PROVIDERS, PROVIDER_KEY_ENV, AppConfig, LLMConfig, Secrets

logger = logging.getLogger(__name__)

DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "anthropic": "https://api.anthropic.com",
}
ANTHROPIC_VERSION = "2023-06-01"
MAX_ATTEMPTS = 2  # transport retries per request; LLM calls are slow, the reconciler adds one corrective retry


class LLMError(Exception):
    """Base error for LLM calls. Messages never contain API keys."""


class ExternalLLMNotAllowedError(LLMError):
    """A non-Ollama provider without ``llm.allow_external_api: true`` (the guardrail)."""


class LLMConfigurationError(LLMError):
    """Local misconfiguration, e.g. no API key for the configured provider."""


class LLMUnavailableError(LLMError):
    """The provider could not be reached or refused the request (network, TLS, auth, HTTP >= 400)."""


class LLMResponseError(LLMError):
    """The provider answered, but not with a usable JSON object."""


def assert_provider_allowed(llm: LLMConfig) -> None:
    """Refuse any non-local provider unless ``llm.allow_external_api`` is exactly true."""
    if llm.provider not in LOCAL_LLM_PROVIDERS and llm.allow_external_api is not True:
        raise ExternalLLMNotAllowedError(
            f"Refusing to call llm.provider '{llm.provider}': it sends standup data to an external API. "
            "Set llm.allow_external_api: true to permit this explicitly, or use provider 'ollama'."
        )


# =========================================================================== email redaction

_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_TOKEN_PATTERN = re.compile(r"\bMEMBER_\d+\b")


class EmailRedactor:
    """Replaces email addresses with stable ``MEMBER_n`` tokens and maps them back."""

    def __init__(self, known_emails: Iterable[str] = ()) -> None:
        self._to_token: dict[str, str] = {}
        self._to_email: dict[str, str] = {}
        for email in known_emails:
            self.token_for(email)

    def token_for(self, email: str) -> str:
        key = email.strip().lower()
        token = self._to_token.get(key)
        if token is None:
            token = f"MEMBER_{len(self._to_token) + 1}"
            self._to_token[key] = token
            self._to_email[token] = key
        return token

    def redact(self, text: str) -> str:
        return _EMAIL_PATTERN.sub(lambda m: self.token_for(m.group(0)), text)

    def restore(self, value: Any) -> Any:
        """Map tokens back to emails in strings, recursively through lists and dicts."""
        if isinstance(value, str):
            return _TOKEN_PATTERN.sub(lambda m: self._to_email.get(m.group(0), m.group(0)), value)
        if isinstance(value, list):
            return [self.restore(v) for v in value]
        if isinstance(value, dict):
            return {k: self.restore(v) for k, v in value.items()}
        return value

    @property
    def mapping(self) -> dict[str, str]:
        return dict(self._to_email)


# =========================================================================== JSON extraction

_FENCE = re.compile(r"^```[A-Za-z0-9_-]*[ \t]*\n?(.*?)\n?```$", re.DOTALL)


def _balanced_end(text: str, start: int) -> int | None:
    depth, in_string, escaped = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def extract_json_object(text: Any) -> dict[str, Any]:
    """The reply as a JSON object: whole text, fenced block, or the first balanced ``{…}``."""
    if not isinstance(text, str) or not text.strip():
        raise LLMResponseError("the model returned an empty reply")
    candidate = text.strip()
    fenced = _FENCE.match(candidate)
    if fenced:
        candidate = fenced.group(1).strip()
    try:
        value = json.loads(candidate)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    start = candidate.find("{")
    while start != -1:
        end = _balanced_end(candidate, start)
        if end is not None:
            try:
                value = json.loads(candidate[start : end + 1])
                if isinstance(value, dict):
                    return value
            except ValueError:
                pass
        start = candidate.find("{", start + 1)
    raise LLMResponseError("the reply did not contain a JSON object")


# =========================================================================== clients


class BaseLLMClient(ABC):
    """``complete_json(system, user)`` → dict. One instance per configured provider."""

    def __init__(
        self,
        llm: LLMConfig,
        *,
        base_url: str,
        api_key: str | None = None,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        assert_provider_allowed(llm)
        self.config = llm  # re-checked before every request
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=llm.timeout_seconds, verify=default_ssl_context())
        self._sleep = sleep

    @property
    def provider(self) -> str:
        return self.config.provider

    @property
    def model(self) -> str:
        return self.config.model

    @property
    def mode(self) -> str:
        return "local" if self.config.provider in LOCAL_LLM_PROVIDERS else "external"

    @property
    def redacts(self) -> bool:
        return self.mode == "external" and self.config.redact_emails

    def describe(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "mode": self.mode, "redact_emails": self.redacts}

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> BaseLLMClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def complete_json(self, system: str, user: str, *, redactor: EmailRedactor | None = None) -> dict[str, Any]:
        """Send one extraction prompt; return the reply's JSON object (emails restored)."""
        assert_provider_allowed(self.config)
        if self.redacts:
            redactor = redactor or EmailRedactor()
            system, user = redactor.redact(system), redactor.redact(user)
            return redactor.restore(extract_json_object(self._complete(system, user)))
        return extract_json_object(self._complete(system, user))

    @abstractmethod
    def _complete(self, system: str, user: str) -> str:
        """Provider call; returns the model's raw text reply."""

    # ------------------------------------------------------------------ transport

    def _post(
        self, url: str, body: Mapping[str, Any], *, headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        host = urlsplit(url).hostname or url
        try:
            response = request_with_retry(
                self._http, "POST", url, json=body, params=params,
                headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})},
                timeout=self.config.timeout_seconds, max_attempts=MAX_ATTEMPTS, sleep=self._sleep,
            )
        except httpx.HTTPError as exc:
            if is_tls_verification_error(exc):
                raise LLMUnavailableError(tls_failure_hint(host, exc)) from exc
            raise LLMUnavailableError(
                f"Could not reach the {self.provider} LLM at {host} ({type(exc).__name__}). "
                + ("Is Ollama running and OLLAMA_BASE_URL correct?" if self.provider == "ollama" else "")
            ) from exc
        if response.status_code in (401, 403):
            raise LLMUnavailableError(
                f"The {self.provider} API rejected the credentials (HTTP {response.status_code}); check .env."
            )
        if response.status_code >= 400:
            raise LLMUnavailableError(
                f"The {self.provider} API returned HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise LLMUnavailableError(f"The {self.provider} API returned a non-JSON HTTP body") from exc
        if not isinstance(data, dict):
            raise LLMUnavailableError(f"Unexpected {self.provider} API response shape")
        return data

    @staticmethod
    def _text(value: Any, what: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise LLMResponseError(f"the model reply had no text ({what})")
        return value


class OllamaClient(BaseLLMClient):
    def _complete(self, system: str, user: str) -> str:
        data = self._post(f"{self.base_url}/api/chat", {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": False,
            "format": "json",
            "options": {"temperature": self.config.temperature, "num_predict": self.config.max_output_tokens},
        })
        return self._text((data.get("message") or {}).get("content"), "message.content")


def _chat_completion_text(data: Mapping[str, Any]) -> Any:
    choices = data.get("choices") or [{}]
    return ((choices[0] or {}).get("message") or {}).get("content")


class OpenAIClient(BaseLLMClient):
    """OpenAI and any OpenAI-compatible gateway (``openai_compatible``)."""

    def _complete(self, system: str, user: str) -> str:
        url = self.base_url + ("/chat/completions" if self.base_url.endswith("/v1") else "/v1/chat/completions")
        # OpenAI's own API takes max_completion_tokens; compatible gateways mostly still take max_tokens.
        limit_key = "max_completion_tokens" if self.provider == "openai" else "max_tokens"
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": self.config.temperature,
            "response_format": {"type": "json_object"},
            limit_key: self.config.max_output_tokens,
        }
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        return self._text(_chat_completion_text(self._post(url, body, headers=headers)), "choices[0].message.content")


class AzureOpenAIClient(BaseLLMClient):
    def _complete(self, system: str, user: str) -> str:
        azure = self.config.azure
        if azure is None:  # also refused by LLMConfig validation
            raise LLMConfigurationError("llm.azure.deployment is required for provider 'azure_openai'")
        url = f"{self.base_url}/openai/deployments/{quote(azure.deployment, safe='')}/chat/completions"
        body = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_output_tokens,
            "response_format": {"type": "json_object"},
        }
        data = self._post(
            url, body, headers={"api-key": self._api_key or ""}, params={"api-version": azure.api_version}
        )
        return self._text(_chat_completion_text(data), "choices[0].message.content")


class GeminiClient(BaseLLMClient):
    def _complete(self, system: str, user: str) -> str:
        model = self.model.removeprefix("models/")
        url = f"{self.base_url}/v1beta/models/{quote(model, safe='')}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": self.config.temperature,
                "maxOutputTokens": self.config.max_output_tokens,
                "responseMimeType": "application/json",
            },
        }
        # The key goes in a header, never in the query string.
        data = self._post(url, body, headers={"x-goog-api-key": self._api_key or ""})
        candidates = data.get("candidates") or [{}]
        parts = ((candidates[0] or {}).get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, Mapping))
        return self._text(text, "candidates[0].content.parts")


class AnthropicClient(BaseLLMClient):
    def _complete(self, system: str, user: str) -> str:
        body = {
            "model": self.model,
            "max_tokens": self.config.max_output_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "temperature": self.config.temperature,
        }
        data = self._post(
            f"{self.base_url}/v1/messages", body,
            headers={"x-api-key": self._api_key or "", "anthropic-version": ANTHROPIC_VERSION},
        )
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, Mapping) and b.get("type") == "text")
        return self._text(text, "content[].text")


_ADAPTERS: dict[str, type[BaseLLMClient]] = {
    "ollama": OllamaClient,
    "openai": OpenAIClient,
    "openai_compatible": OpenAIClient,
    "azure_openai": AzureOpenAIClient,
    "gemini": GeminiClient,
    "anthropic": AnthropicClient,
}


def create_llm_client(
    cfg: AppConfig | LLMConfig,
    secrets: Secrets,
    http_client: httpx.Client | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> BaseLLMClient:
    """Build the client for ``llm.provider``. Refuses external providers unless explicitly allowed."""
    llm = cfg.llm if isinstance(cfg, AppConfig) else cfg
    assert_provider_allowed(llm)
    provider = llm.provider
    adapter = _ADAPTERS.get(provider)
    if adapter is None:
        raise LLMConfigurationError(f"Unsupported llm.provider '{provider}'")
    if provider == "ollama":
        base_url = llm.base_url or secrets.ollama_base_url or ""
        api_key = None
    else:
        base_url = llm.base_url or DEFAULT_BASE_URLS.get(provider, "")
        secret = secrets.llm_api_key_for(provider)
        api_key = secret.get_secret_value() if secret else None
        if not api_key and provider != "openai_compatible":
            raise LLMConfigurationError(
                f"No API key for llm.provider '{provider}': set LLM_API_KEY or {PROVIDER_KEY_ENV[provider]} in .env."
            )
    if not base_url:
        raise LLMConfigurationError(f"llm.base_url is required for provider '{provider}'")
    return adapter(llm, base_url=base_url, api_key=api_key, http_client=http_client, sleep=sleep)
