from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

import httpx

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.logging import correlation_id_ctx, get_logger

logger = get_logger(__name__)

_SHARED_HTTP_CLIENTS: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, float], httpx.AsyncClient]] = (
    WeakKeyDictionary()
)


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    provider: str
    base_url: str
    api_key: str
    is_anthropic: bool = False


def resolve_provider_config(provider: str, settings: Settings | None = None) -> ProviderConfig:
    """Resolve base URL and API key for supported LLM providers."""
    cfg = settings or get_settings()
    p = (provider or "nvidia_nim").strip().lower()
    if p == "gemini":
        return ProviderConfig(
            provider="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key=cfg.gemini_api_key.strip(),
        )
    if p == "openai":
        return ProviderConfig(
            provider="openai",
            base_url="https://api.openai.com/v1",
            api_key=cfg.openai_api_key.strip(),
        )
    if p == "openrouter":
        return ProviderConfig(
            provider="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_key=cfg.openrouter_api_key.strip(),
        )
    if p == "anthropic":
        return ProviderConfig(
            provider="anthropic",
            base_url="https://api.anthropic.com/v1",
            api_key=cfg.anthropic_api_key.strip(),
            is_anthropic=True,
        )
    return ProviderConfig(
        provider="nvidia_nim",
        base_url=cfg.nvidia_base_url.rstrip("/"),
        api_key=cfg.nvidia_api_key.strip(),
    )


def get_shared_http_client(
    *,
    base_url: str,
    timeout_seconds: float = 30.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[httpx.AsyncClient, bool]:
    """Return a persistent loop-bound HTTP/2 keep-alive AsyncClient, or an isolated client for mock transports."""
    if transport is not None:
        client = httpx.AsyncClient(base_url=base_url, timeout=timeout_seconds, transport=transport)
        return client, True

    loop = asyncio.get_running_loop()
    per_loop = _SHARED_HTTP_CLIENTS.get(loop)
    if per_loop is None:
        per_loop = {}
        _SHARED_HTTP_CLIENTS[loop] = per_loop

    # Bucket timeout slightly to reuse TCP/TLS connections across slightly different timeouts
    bucket_timeout = float(max(10, int(round(timeout_seconds / 5.0) * 5)))
    key = (base_url.rstrip("/"), bucket_timeout)
    existing = per_loop.get(key)
    if existing is not None and not existing.is_closed:
        return existing, False

    limits = httpx.Limits(max_connections=40, max_keepalive_connections=20, keepalive_expiry=90.0)
    try:
        client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds, connect=8.0),
            limits=limits,
            http2=True,
        )
    except Exception:
        client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds, connect=8.0),
            limits=limits,
        )
    per_loop[key] = client
    return client, False


async def close_shared_llm_clients() -> None:
    """Close all loop-bound persistent LLM HTTP clients on application shutdown."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    per_loop = _SHARED_HTTP_CLIENTS.pop(loop, None)
    if not per_loop:
        return
    for cli in per_loop.values():
        if not cli.is_closed:
            try:
                await cli.aclose()
            except Exception as exc:
                logger.debug("llm_http_client_close_ignored", error=str(exc))


class MultiProviderLLMError(AppError):
    def __init__(self, message: str, code: str = "LLM_PROVIDER_ERROR") -> None:
        super().__init__(code=code, message=message, status_code=503)


class MultiProviderLLMClient:
    """Pooled async client for OpenAI-compatible providers (NVIDIA NIM, Gemini, OpenAI, OpenRouter) + Anthropic."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._transport = transport

    def is_provider_configured(self, provider: str) -> bool:
        return bool(resolve_provider_config(provider, self.settings).api_key)

    async def complete_json(
        self,
        *,
        provider: str,
        model_id: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        temperature: float = 0.1,
        max_tokens: int = 2400,
        timeout_seconds: float = 35.0,
    ) -> tuple[str, int, int, int]:
        """Execute JSON completion against non-NIM providers (Gemini/OpenAI/OpenRouter/Anthropic)."""
        pcfg = resolve_provider_config(provider, self.settings)
        if not pcfg.api_key:
            raise MultiProviderLLMError(f"{pcfg.provider} API key not configured", code="PROVIDER_NOT_CONFIGURED")

        cid = correlation_id_ctx.get()
        client, should_close = get_shared_http_client(
            base_url=pcfg.base_url,
            timeout_seconds=timeout_seconds,
            transport=self._transport,
        )
        started = time.perf_counter()
        try:
            user_text = json.dumps(user_payload, separators=(",", ":"), default=str)
            if pcfg.is_anthropic:
                headers = {
                    "x-api-key": pcfg.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                }
                if cid:
                    headers["X-Correlation-ID"] = cid
                body: dict[str, Any] = {
                    "model": model_id,
                    "max_tokens": max(1024, int(max_tokens)),
                    "temperature": temperature,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": user_text}],
                }
            if pcfg.is_anthropic:
                resp = await client.post("/messages", headers=headers, json=body)
                if resp.status_code >= 400:
                    raise MultiProviderLLMError(
                        f"{pcfg.provider} HTTP {resp.status_code}",
                        code=f"HTTP_{resp.status_code}",
                    )
                data = resp.json()
                blocks = data.get("content") or []
                content = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))
                usage = data.get("usage") or {}
                p_tok = int(usage.get("input_tokens") or 0)
                c_tok = int(usage.get("output_tokens") or 0)
            else:
                headers = {
                    "Authorization": f"Bearer {pcfg.api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
                if cid:
                    headers["X-Correlation-ID"] = cid
                body = {
                    "model": model_id,
                    "temperature": temperature,
                    "max_tokens": max(1024, int(max_tokens)),
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_text},
                    ],
                }
                resp = await client.post("/chat/completions", headers=headers, json=body)
                if resp.status_code >= 400:
                    raise MultiProviderLLMError(
                        f"{pcfg.provider} HTTP {resp.status_code}",
                        code=f"HTTP_{resp.status_code}",
                    )
                data = resp.json()
                choices = data.get("choices") or []
                content = str((choices[0].get("message") or {}).get("content") or "") if choices else ""
                usage = data.get("usage") or {}
                p_tok = int(usage.get("prompt_tokens") or 0)
                c_tok = int(usage.get("completion_tokens") or 0)
            lat_ms = int((time.perf_counter() - started) * 1000)
            return content, p_tok, c_tok, lat_ms
        finally:
            if should_close:
                await client.aclose()
