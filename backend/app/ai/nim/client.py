from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from weakref import WeakKeyDictionary

import httpx

from app.ai.models.router import ModelProfile
from app.ai.providers.provider_client import MultiProviderLLMClient, get_shared_http_client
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


def _supports_disable_thinking(model_id: str) -> bool:
    mid = (model_id or "").lower()
    return (
        mid.startswith(("nvidia/nemotron-3", "moonshotai/kimi", "z-ai/glm", "minimaxai/minimax", "qwen/qwen"))
        or "reasoning" in mid
    )


def _supports_enable_thinking_flag(model_id: str) -> bool:
    mid = (model_id or "").lower()
    return mid.startswith(("nvidia/nemotron-3", "moonshotai/kimi", "z-ai/glm", "qwen/qwen")) or "reasoning" in mid


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse strict JSON object, stripping reasoning <think> blocks, markdown fences, or prose."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    elif not cleaned.startswith("{"):
        start_idx = cleaned.find("{")
        end_idx = cleaned.rfind("}")
        if start_idx != -1 and end_idx > start_idx:
            cleaned = cleaned[start_idx : end_idx + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("AI response must be a JSON object")
    return parsed


_SHARED_CIRCUIT_BREAKER = NIMCircuitBreaker()
_SHARED_MODEL_BREAKERS: dict[str, NIMCircuitBreaker] = {}
_LOOP_NIM_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()
_MODEL_HEALTH: dict[str, dict[str, Any]] = {}

DEPRECATED_OR_UNRELIABLE_NIM_MODELS: frozenset[str] = frozenset(
    {
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "minimaxai/minimax-m3.1-flash",
        "z-ai/glm-5.3-flash",
        "moonshotai/kimi-k3.1-pro",
        "nvidia/nemotron-3.5-decision-8b",
    }
)


def record_model_telemetry(model_id: str, *, latency_ms: int, success: bool) -> None:
    """Maintain rolling EMA latency and failure rate per model for adaptive routing."""
    key = (model_id or "").strip()
    if not key:
        return
    entry = _MODEL_HEALTH.setdefault(
        key,
        {"calls": 0, "failures": 0, "ema_latency_ms": float(max(100, latency_ms)), "last_error_ts": None},
    )
    entry["calls"] = int(entry["calls"]) + 1
    if not success:
        entry["failures"] = int(entry["failures"]) + 1
        entry["last_error_ts"] = time.monotonic()
    elif latency_ms > 0:
        prev = float(entry["ema_latency_ms"])
        entry["ema_latency_ms"] = round((prev * 0.7) + (float(latency_ms) * 0.3), 1)


def get_model_health_snapshot() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for mid, st in _MODEL_HEALTH.items():
        calls = max(1, int(st["calls"]))
        err_rate = round(float(st["failures"]) / calls * 100.0, 1)
        br = _SHARED_MODEL_BREAKERS.get(mid)
        out[mid] = {
            "calls": int(st["calls"]),
            "failures": int(st["failures"]),
            "error_rate_pct": err_rate,
            "ema_latency_ms": float(st["ema_latency_ms"]),
            "breaker_open": bool(br.is_open()) if br else False,
        }
    return out


def _get_live_nim_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _LOOP_NIM_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(10)
        _LOOP_NIM_SEMAPHORES[loop] = sem
    return sem


class NvidiaNIMClient:
    """Async OpenAI-compatible NVIDIA NIM client with retries, circuit breaker, and cost telemetry."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._transport = transport
        self.circuit_breaker = NIMCircuitBreaker() if transport is not None else _SHARED_CIRCUIT_BREAKER

    def _get_breaker(self, model_id: str) -> NIMCircuitBreaker:
        if self._transport is not None:
            return self.circuit_breaker
        key = (model_id or "default").strip()
        breaker = _SHARED_MODEL_BREAKERS.get(key)
        if breaker is None:
            breaker = NIMCircuitBreaker(failure_threshold=5, recovery_seconds=20.0)
            _SHARED_MODEL_BREAKERS[key] = breaker
        return breaker

    def open_breaker_models(self) -> list[str]:
        if self._transport is not None:
            return ["test"] if self.circuit_breaker.is_open() else []
        return [mid for mid, br in _SHARED_MODEL_BREAKERS.items() if br.is_open()]

    def is_any_breaker_open(self) -> bool:
        if self._transport is not None:
            return self.circuit_breaker.is_open()
        return any(br.is_open() for br in _SHARED_MODEL_BREAKERS.values()) or self.circuit_breaker.is_open()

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
        client, should_close = get_shared_http_client(
            base_url=self.settings.nvidia_base_url,
            timeout_seconds=float(self.settings.nvidia_request_timeout_seconds),
            transport=self._transport,
        )
        try:
            response = await client.get("/models", headers=self._headers())
            response.raise_for_status()
            payload = response.json()
        finally:
            if should_close:
                await client.aclose()
        data = payload.get("data") or []
        return [item for item in data if isinstance(item, dict) and item.get("id")]

    async def embed_texts(
        self,
        texts: list[str],
        *,
        model_id: str | None = None,
        timeout_seconds: float = 8.0,
    ) -> list[list[float]] | None:
        """Fetch dense embeddings from NVIDIA NIM (returns None cleanly if unconfigured or errored)."""
        if not texts or not self.is_configured():
            return None
        embed_model = (model_id or self.settings.nim_embedding_model).strip()
        if not embed_model:
            return None
        client, should_close = get_shared_http_client(
            base_url=self.settings.nvidia_base_url,
            timeout_seconds=timeout_seconds,
            transport=self._transport,
        )
        try:
            resp = await client.post(
                "/embeddings",
                headers=self._headers(),
                json={
                    "model": embed_model,
                    "input": [t[:1500] for t in texts[:32]],
                    "input_type": "passage",
                    "encoding_format": "float",
                    "truncate": "END",
                },
            )
            if resp.status_code >= 400:
                return None
            payload = resp.json()
            data = payload.get("data") or []
            vectors = [item.get("embedding") for item in data if isinstance(item, dict)]
            if len(vectors) != len(texts) or any(not isinstance(v, list) for v in vectors):
                return None
            return [[float(x) for x in v] for v in vectors if isinstance(v, list)]
        except Exception as exc:
            logger.debug("nim_embeddings_skipped", error=str(exc))
            return None
        finally:
            if should_close:
                await client.aclose()

    @staticmethod
    def pick_preferred_model(available_ids: list[str]) -> str | None:
        if not available_ids:
            return None
        preferred_prefixes = (
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "qwen/qwen4-35b-a3b",
            "nvidia/nemotron-3.5-lightning-30b-a3b",
            "nvidia/nemotron-3.5-bolt-e4b",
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

    @staticmethod
    def pick_model_for_profile(
        available_ids: list[str],
        profile: ModelProfile,
        *,
        exclude: set[str] | None = None,
    ) -> str | None:
        """Select optimal distinct model ID per profile from the live catalog."""
        if not available_ids:
            return None
        excluded = exclude or set()
        pools: dict[ModelProfile, tuple[str, ...]] = {
            ModelProfile.PRIMARY_REASONING: (
                "nvidia/nemotron-3.5-super-vl-120b-a12b",
                "qwen/qwen4-35b-a3b",
                "nvidia/nemotron-3-ultra-550b-a55b",
                "meta/llama-3.3-70b-instruct",
                "qwen/qwen2.5-72b-instruct",
                "meta/llama-3.1-70b-instruct",
                "nvidia/nemotron-3.5-lightning-30b-a3b",
            ),
            ModelProfile.INDEPENDENT_REVIEWER: (
                "nvidia/nemotron-3-ultra-550b-a55b",
                "qwen/qwen4-35b-a3b",
                "nvidia/nemotron-3.5-super-vl-120b-a12b",
                "meta/llama-3.3-70b-instruct",
                "nvidia/nemotron-3.5-lightning-30b-a3b",
                "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            ),
            ModelProfile.FAST_ANALYTICAL: (
                "nvidia/nemotron-3.5-bolt-e4b",
                "qwen/qwen4-35b-a3b",
                "nvidia/nemotron-3.5-lightning-30b-a3b",
                "nvidia/nemotron-3.5-super-vl-120b-a12b",
                "meta/llama-3.1-8b-instruct",
                "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
            ),
            ModelProfile.FALLBACK: (
                "nvidia/nemotron-3.5-lightning-30b-a3b",
                "nvidia/nemotron-3.5-bolt-e4b",
                "qwen/qwen4-35b-a3b",
                "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
                "minimaxai/minimax-m3.1-flash",
                "meta/llama-3.1-8b-instruct",
            ),
        }
        prefs = pools.get(profile, ())
        for pref in prefs:
            match = next((m for m in available_ids if m.startswith(pref) and m not in excluded), None)
            if match:
                return match
        for pref in prefs:
            match = next((m for m in available_ids if m.startswith(pref)), None)
            if match:
                return match
        non_excluded = next((m for m in available_ids if m not in excluded), None)
        return non_excluded or NvidiaNIMClient.pick_preferred_model(available_ids)

    async def chat_completion(
        self,
        *,
        profile: ModelProfile,
        model_id: str,
        system_prompt: str,
        user_payload: dict[str, Any],
        temperature: float = 0.1,
        max_tokens: int = 2000,
        timeout_seconds: float | None = None,
        provider: str = "nvidia_nim",
        enable_thinking: bool = False,
    ) -> NIMCompletionResult:
        breaker = self._get_breaker(model_id)
        if breaker.is_open():
            nim_inference_errors_total.labels(profile.value, "circuit_open").inc()
            raise NIMUnavailableError(f"NVIDIA NIM circuit breaker is open ({model_id})")

        prov_norm = (provider or "nvidia_nim").strip().lower()
        if prov_norm != "nvidia_nim":
            mp = MultiProviderLLMClient(self.settings, transport=self._transport)
            if not mp.is_provider_configured(prov_norm):
                raise NIMUnavailableError(f"{prov_norm} API key is not configured", code="PROVIDER_NOT_CONFIGURED")
            eff_to = float(timeout_seconds or self.settings.nvidia_request_timeout_seconds)
            try:
                content, p_tok, c_tok, lat_ms = await mp.complete_json(
                    provider=prov_norm,
                    model_id=model_id,
                    system_prompt=system_prompt,
                    user_payload=user_payload,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout_seconds=eff_to,
                )
                parsed = extract_json_object(content)
                total_tok = p_tok + c_tok
                est_cost = (Decimal(total_tok) / Decimal("1000000") * DEFAULT_COST_PER_1M_TOKENS_USD).quantize(
                    Decimal("0.0001")
                )
                breaker.record_success()
                record_model_telemetry(model_id, latency_ms=lat_ms, success=True)
                return NIMCompletionResult(
                    content=content,
                    parsed_json=parsed,
                    model_id=model_id,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=total_tok,
                    estimated_cost_usd=est_cost,
                    latency_ms=lat_ms,
                    is_mock=False,
                )
            except Exception as exc:
                breaker.record_failure()
                record_model_telemetry(model_id, latency_ms=0, success=False)
                raise NIMUnavailableError(f"{prov_norm} inference failed: {exc}") from exc

        if not self.is_configured():
            raise NIMUnavailableError("NVIDIA_API_KEY is not configured", code="NIM_NOT_CONFIGURED")

        if not model_id:
            raise NIMUnavailableError(f"No model configured for profile {profile.value}", code="MODEL_UNSET")

        body: dict[str, Any] = {
            "model": model_id,
            "temperature": temperature,
            "max_tokens": max(2400, int(max_tokens)),
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, separators=(",", ":"), default=str),
                },
            ],
        }
        if enable_thinking and _supports_enable_thinking_flag(model_id):
            body["chat_template_kwargs"] = {"enable_thinking": True}
        elif not enable_thinking and _supports_disable_thinking(model_id):
            body["chat_template_kwargs"] = {"enable_thinking": False}

        max_attempts = max(2, self.settings.nvidia_max_retries)
        eff_timeout = float(timeout_seconds or self.settings.nvidia_request_timeout_seconds)
        started = time.perf_counter()
        last_error: Exception | None = None
        sem = _get_live_nim_semaphore() if self._transport is None else None
        client, should_close = get_shared_http_client(
            base_url=self.settings.nvidia_base_url,
            timeout_seconds=eff_timeout,
            transport=self._transport,
        )

        try:
            for attempt in range(max_attempts):
                try:
                    if sem is not None:
                        async with sem:
                            response = await client.post(
                                "/chat/completions",
                                headers=self._headers(),
                                json=body,
                                timeout=eff_timeout,
                            )
                    else:
                        response = await client.post(
                            "/chat/completions",
                            headers=self._headers(),
                            json=body,
                            timeout=eff_timeout,
                        )

                    if response.status_code == 400 and attempt < max_attempts - 1:
                        if "chat_template_kwargs" in body:
                            body.pop("chat_template_kwargs", None)
                            continue
                        if "response_format" in body:
                            body.pop("response_format", None)
                            continue

                    if response.status_code in {429, 500, 502, 503, 504}:
                        last_error = NIMUnavailableError(
                            f"NIM HTTP {response.status_code}", code=f"HTTP_{response.status_code}"
                        )
                        if attempt < self.settings.nvidia_max_retries - 1:
                            delay = (0.7 * (2**attempt)) + random.uniform(0.1, 0.35)  # noqa: S311
                            retry_hdr = response.headers.get("Retry-After")
                            if response.status_code == 429 and retry_hdr:
                                try:
                                    delay = max(delay, min(4.0, float(retry_hdr)))
                                except ValueError:
                                    pass
                            await asyncio.sleep(delay)
                            continue
                        breaker.record_failure()
                        record_model_telemetry(model_id, latency_ms=0, success=False)
                        nim_inference_errors_total.labels(profile.value, f"http_{response.status_code}").inc()
                        raise last_error

                    if response.status_code == 404:
                        breaker.record_failure()
                        record_model_telemetry(model_id, latency_ms=0, success=False)
                        nim_inference_errors_total.labels(profile.value, "http_404").inc()
                        raise NIMUnavailableError(
                            f"NIM model '{model_id}' not found (404)",
                            code="MODEL_NOT_FOUND",
                        )

                    if response.status_code >= 400:
                        breaker.record_failure()
                        record_model_telemetry(model_id, latency_ms=0, success=False)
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
                    lat_ms = int(elapsed * 1000)
                    nim_inference_latency_seconds.labels(profile.value).observe(elapsed)
                    breaker.record_success()
                    record_model_telemetry(model_id, latency_ms=lat_ms, success=True)

                    return NIMCompletionResult(
                        content=content,
                        parsed_json=parsed,
                        model_id=str(raw_resp.get("model") or model_id),
                        prompt_tokens=prompt_tok,
                        completion_tokens=comp_tok,
                        total_tokens=total_tok,
                        estimated_cost_usd=est_cost,
                        latency_ms=lat_ms,
                        is_mock=False,
                    )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = exc
                    if attempt < self.settings.nvidia_max_retries - 1:
                        await asyncio.sleep((0.7 * (2**attempt)) + random.uniform(0.1, 0.35))  # noqa: S311
                        continue
                    breaker.record_failure()
                    record_model_telemetry(model_id, latency_ms=0, success=False)
                    nim_inference_errors_total.labels(profile.value, type(exc).__name__).inc()
                    raise NIMUnavailableError(f"NIM inference failed: {type(exc).__name__}") from exc
                except (json.JSONDecodeError, ValueError) as exc:
                    last_error = exc
                    if attempt < max_attempts - 1:
                        body.pop("chat_template_kwargs", None)
                        continue
                    record_model_telemetry(model_id, latency_ms=0, success=False)
                    nim_inference_errors_total.labels(profile.value, type(exc).__name__).inc()
                    raise NIMUnavailableError(f"NIM inference failed: {type(exc).__name__}") from exc
        finally:
            if should_close:
                await client.aclose()

        breaker.record_failure()
        record_model_telemetry(model_id, latency_ms=0, success=False)
        raise NIMUnavailableError(f"NIM inference failed after retries: {last_error}")
