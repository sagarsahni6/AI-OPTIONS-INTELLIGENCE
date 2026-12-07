from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from app.ai.models.router import ModelProfile
from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.logging import correlation_id_ctx, get_logger
from app.monitoring.metrics import nim_inference_errors_total, nim_inference_latency_seconds

logger = get_logger(__name__)

# Conservative reference pricing estimate per 1M tokens (USD) for internal cost tracking
DEFAULT_COST_PER_1M_TOKENS_USD = Decimal("0.50")


class NIMUnavailableError(AppError):
    def __init__(self, message: str = "NVIDIA NIM service unavailable", code: str = "NIM_UNAVAILABLE") -> None:
        super().__init__(code=code, message=message, status_code=503)


@dataclass(slots=True)
class NIMCompletionResult:
    content: str
    parsed_json: dict[str, Any]
    model_id: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated_cost_usd: Decimal
    latency_ms: int
    is_mock: bool = False


class NIMCircuitBreaker:
    """Opens after consecutive failures to protect workers and trigger safe WAIT degradation."""

    def __init__(self, failure_threshold: int = 3, recovery_seconds: float = 60.0) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self.consecutive_failures = 0
        self.opened_at: float | None = None

    def is_open(self) -> bool:
        if self.opened_at is None:
            return False
        if time.monotonic() - self.opened_at >= self.recovery_seconds:
            # Half-open probe allowed
            return False
        return True

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.failure_threshold:
            self.opened_at = time.monotonic()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse strict JSON object, stripping markdown fences if emitted."""
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("AI response must be a JSON object")
    return parsed


class NvidiaNIMClient:
    """Async OpenAI-compatible NVIDIA NIM client with retries, circuit breaker, and cost telemetry."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._transport = transport
        self.circuit_breaker = NIMCircuitBreaker()

    def is_configured(self) -> bool:
        return bool(self.settings.nvidia_api_key.strip())

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.settings.nvidia_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        cid = correlation_id_ctx.get()
        if cid:
            headers["X-Correlation-ID"] = cid
        return headers

    async def list_models(self) -> list[dict[str, Any]]:
        """Discover currently active models dynamically from GET /v1/models."""
        if not self.is_configured():
            return []
        async with httpx.AsyncClient(
            base_url=self.settings.nvidia_base_url,
            timeout=float(self.settings.nvidia_request_timeout_seconds),
            transport=self._transport,
        ) as client:
            response = await client.get("/models", headers=self._headers())
            response.raise_for_status()
            payload = response.json()
        data = payload.get("data") or []
        return [item for item in data if isinstance(item, dict) and item.get("id")]

    @staticmethod
    def pick_preferred_model(available_ids: list[str]) -> str | None:
        if not available_ids:
            return None
        preferred_prefixes = (
            "meta/llama-3.3-70b-instruct",
            "meta/llama-3.1-70b-instruct",
            "qwen/qwen2.5",
            "mistralai/mistral-large",
            "meta/llama-3.1-8b-instruct",
        )
        for pref in preferred_prefixes:
            match = next((m for m in available_ids if m.startswith(pref)), None)
            if match:
                return match
        return available_ids[0]

    async def chat_completion(
        self,
        *,
        profile: ModelProfile,
        model_id: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        temperature: float = 0.1,
        max_tokens: int = 1200,
    ) -> NIMCompletionResult:
        if self.circuit_breaker.is_open():
            nim_inference_errors_total.labels(profile.value, "circuit_open").inc()
            raise NIMUnavailableError("NVIDIA NIM circuit breaker is open")

        if not self.is_configured():
            raise NIMUnavailableError("NVIDIA_API_KEY is not configured", code="NIM_NOT_CONFIGURED")

        if not model_id:
            raise NIMUnavailableError(f"No model configured for profile {profile.value}", code="MODEL_UNSET")

        body = {
            "model": model_id,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, separators=(",", ":"), default=str),
                },
            ],
        }

        max_attempts = max(1, self.settings.nvidia_max_retries)
        started = time.perf_counter()
        last_error: Exception | None = None

        for attempt in range(max_attempts):
            try:
                async with httpx.AsyncClient(
                    base_url=self.settings.nvidia_base_url,
                    timeout=float(self.settings.nvidia_request_timeout_seconds),
                    transport=self._transport,
                ) as client:
                    response = await client.post("/chat/completions", headers=self._headers(), json=body)

                if response.status_code in {429, 500, 502, 503, 504}:
                    last_error = NIMUnavailableError(
                        f"NIM HTTP {response.status_code}", code=f"HTTP_{response.status_code}"
                    )
                    if attempt < max_attempts - 1:
                        await asyncio.sleep((0.5 * (2**attempt)) + random.uniform(0.05, 0.25))  # noqa: S311
                        continue
                    self.circuit_breaker.record_failure()
                    nim_inference_errors_total.labels(profile.value, f"http_{response.status_code}").inc()
                    raise last_error

                if response.status_code == 404:
                    self.circuit_breaker.record_failure()
                    nim_inference_errors_total.labels(profile.value, "http_404").inc()
                    raise NIMUnavailableError(
                        f"NIM model '{model_id}' not found (404)",
                        code="MODEL_NOT_FOUND",
                    )

                if response.status_code >= 400:
                    self.circuit_breaker.record_failure()
                    nim_inference_errors_total.labels(profile.value, f"http_{response.status_code}").inc()
                    raise NIMUnavailableError(
                        f"NIM rejected request ({response.status_code})",
                        code=f"HTTP_{response.status_code}",
                    )

                raw_resp = response.json()
                choices = raw_resp.get("choices") or []
                if not choices:
                    raise ValueError("Empty choices in NIM response")
                content = str((choices[0].get("message") or {}).get("content") or "")
                parsed = extract_json_object(content)

                usage = raw_resp.get("usage") or {}
                prompt_tok = int(usage.get("prompt_tokens") or 0)
                comp_tok = int(usage.get("completion_tokens") or 0)
                total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
                est_cost = (Decimal(total_tok) / Decimal("1000000") * DEFAULT_COST_PER_1M_TOKENS_USD).quantize(
                    Decimal("0.0001")
                )

                elapsed = time.perf_counter() - started
                nim_inference_latency_seconds.labels(profile.value).observe(elapsed)
                self.circuit_breaker.record_success()

                return NIMCompletionResult(
                    content=content,
                    parsed_json=parsed,
                    model_id=str(raw_resp.get("model") or model_id),
                    prompt_tokens=prompt_tok,
                    completion_tokens=comp_tok,
                    total_tokens=total_tok,
                    estimated_cost_usd=est_cost,
                    latency_ms=int(elapsed * 1000),
                    is_mock=False,
                )
            except (httpx.TimeoutException, httpx.TransportError, json.JSONDecodeError, ValueError) as exc:
                last_error = exc
                if attempt < max_attempts - 1 and isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
                    await asyncio.sleep((0.5 * (2**attempt)) + random.uniform(0.05, 0.25))  # noqa: S311
                    continue
                self.circuit_breaker.record_failure()
                nim_inference_errors_total.labels(profile.value, type(exc).__name__).inc()
                raise NIMUnavailableError(f"NIM inference failed: {type(exc).__name__}") from exc

        self.circuit_breaker.record_failure()
        raise NIMUnavailableError(f"NIM inference failed after retries: {last_error}")
