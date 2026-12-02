"""Credential isolation and shared provider circuits for OpenAI-compatible text APIs."""

from __future__ import annotations

import hashlib
import os
import threading
import time

from fastapi import HTTPException
from redis import Redis, RedisError

from app.ai import control
from app.core.config import AIProvider, settings


class AIUnavailable(HTTPException):
    def __init__(self):
        super().__init__(503, "AI execution is temporarily unavailable; progress is preserved")
        self.request_sent = False
        self.diagnostic_code = "ai_unavailable"


class AIRouteRejected(HTTPException):
    """An explicit missing-route response, unlike an unknown timeout outcome."""

    def __init__(self, provider: str, model: str):
        super().__init__(404, "AI model route is unavailable; trying another approved route")
        self.request_sent = True
        self.ai_provider = provider
        self.ai_model = model


def environment_registry() -> dict[str, AIProvider]:
    providers = {
        "vsellm": AIProvider(
            id="vsellm",
            base_url=settings.VSELLM_BASE_URL,
            api_key_env="VSELLM_API_KEY",
            timeout_seconds=settings.AI_REQUEST_TIMEOUT_SECONDS,
        )
    }
    providers.update({item.id: item for item in settings.AI_PROVIDERS})
    return providers


def registry() -> dict[str, AIProvider]:
    data = control.snapshot()
    if data is None:
        return {}
    result = environment_registry()
    for row in data["providers"]:
        item = AIProvider.model_validate(row["config"])
        item._managed = True
        item._sealed_key = row.get("sealed_key")
        result[item.id] = item
    return result


def credential(provider: AIProvider) -> str:
    if provider._managed:
        if provider._sealed_key:
            from app.services.integration_secrets import unseal

            try:
                sealed = unseal(provider._sealed_key)
                if sealed["id"] == provider.id and sealed["endpoint"] == str(provider.base_url):
                    return sealed["key"]
            except Exception:
                pass
            return ""
        if provider.api_key_env:
            baseline = environment_registry().get(provider.id)
            if (
                not baseline
                or baseline.base_url != provider.base_url
                or baseline.api_key_env != provider.api_key_env
            ):
                return ""
    if not provider.api_key_env:
        return "local-no-key" if provider.local else ""
    value = getattr(settings, provider.api_key_env, None)
    if hasattr(value, "get_secret_value"):
        return value.get_secret_value()
    return os.getenv(provider.api_key_env, "")


def configured(provider: AIProvider) -> bool:
    return (
        provider.enabled
        and (not control.policy()["local_only"] or provider.local)
        and bool(credential(provider))
    )


def client_options(provider: AIProvider) -> dict:
    options = {"default_headers": {"OpenAI-Project": provider.project}} if provider.project else {}
    if provider._managed:
        from app.ai.managed_http import client

        options["http_client"] = client(provider)
    return options


_circuits: dict[str, float] = {}
_lock = threading.Lock()


def _key(provider: AIProvider) -> str:
    digest = hashlib.sha256(str(provider.base_url).encode()).hexdigest()[:24]
    return f"lernium:ai:circuit:{provider.id}:{digest}"


def _redis():
    return Redis.from_url(settings.REDIS_URL, socket_connect_timeout=0.1, socket_timeout=0.1)


def available(provider: AIProvider) -> bool:
    if not configured(provider):
        return False
    key = _key(provider)
    with _lock:
        if _circuits.get(key, 0) > time.time():
            return False
    if settings.ENV != "test":
        try:
            return not bool(_redis().exists(key))
        except RedisError:
            pass  # A Redis outage must not disable the inference gateway.
    return True


def mark_unavailable(provider: AIProvider) -> None:
    ttl = settings.AI_PROVIDER_COOLDOWN_SECONDS
    key = _key(provider)
    with _lock:
        _circuits[key] = time.time() + ttl
    if settings.ENV != "test":
        try:
            _redis().set(key, "1", ex=ttl)
        except RedisError:
            pass


def route_id(provider: str, model: str) -> str:
    return f"{provider}::{model}"
