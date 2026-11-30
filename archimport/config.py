"""Reads and checks the environment variables. Never exposes the API key."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit, urlunsplit


class ConfigError(Exception):
    """A configuration problem; the CLI exits with code 1."""


PROVIDERS = ("anthropic", "openai", "openai-compatible")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Hosted providers: default endpoint and the provider's own API key variable.
DEFAULT_BASE_URLS = {"anthropic": "https://api.anthropic.com/v1", "openai": "https://api.openai.com/v1"}
PROVIDER_KEY_VARS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
DEFAULT_MODELS = {"anthropic": "claude-sonnet-5-5", "openai": "gpt-6.1-sol"}

# Defaults that depend on the provider. Hosted models have very large context windows, so a
# whole document goes in one request (fewer chunks, more context, less hallucination); local
# servers usually have small windows and handle one request at a time.
HOSTED_DEFAULTS = {"chunk_chars": 600_000, "concurrency": 4, "max_tokens": 64_000}
LOCAL_DEFAULTS = {"chunk_chars": 12_000, "concurrency": 1, "max_tokens": 16_000}

EXAMPLES = (
    "Examples:\n"
    "  Anthropic:  export ANTHROPIC_API_KEY=...   (model defaults to claude-sonnet-5-5)\n"
    "  OpenAI:     export OPENAI_API_KEY=...      (model defaults to gpt-6.1-sol)\n"
    "  Local:      export LLM_BASE_URL=http://localhost:11434/v1   (uses the server's only model, or set LLM_MODEL)"
)


@dataclass(frozen=True)
class Config:
    base_url: str
    model: str
    api_key: str = field(default="", repr=False)
    provider: str = "openai-compatible"
    temperature: float = 0.0
    temperature_set: bool = False  # LLM_TEMPERATURE given explicitly
    timeout_s: float = 300.0
    json_mode: bool = True
    chunk_chars: int = 12000
    max_tokens: int = 16000
    effort: str = ""
    concurrency: int = 1

    def __repr__(self) -> str:  # explicit, so the key can never leak through repr
        key = "***" if self.api_key else ""
        return (
            f"Config(provider={self.provider!r}, base_url={self.base_url!r}, model={self.model!r}, "
            f"api_key={key!r}, temperature={self.temperature}, timeout_s={self.timeout_s}, "
            f"json_mode={self.json_mode}, chunk_chars={self.chunk_chars}, max_tokens={self.max_tokens}, "
            f"effort={self.effort!r}, concurrency={self.concurrency})"
        )

    __str__ = __repr__


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _get(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _parse_bool(name: str, raw: str) -> bool:
    low = raw.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _parse_number(name: str, raw: str, cast, minimum, maximum=None):
    try:
        value = cast(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number, got {raw!r}")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"between {minimum} and {maximum}" if maximum is not None else f"at least {minimum}"
        raise ConfigError(f"{name} must be {bound}, got {raw!r}")
    return value


# A base URL on a hosted provider's own API host means that provider, not a local server.
_PROVIDER_HOSTS = {"api.anthropic.com": "anthropic", "api.openai.com": "openai"}


def resolve_provider(env: Mapping[str, str]) -> str:
    """LLM_PROVIDER, or inferred: a base URL means a local/OpenAI-compatible server, else a hosted key."""
    raw = _get(env, "LLM_PROVIDER").lower()
    if raw:
        if raw not in PROVIDERS:
            raise ConfigError(f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)}, got {raw!r}")
        return raw
    if base_url := _get(env, "LLM_BASE_URL"):
        try:
            host = (urlsplit(base_url).hostname or "").lower()
        except ValueError:
            host = ""
        return _PROVIDER_HOSTS.get(host, "openai-compatible")
    if _get(env, "ANTHROPIC_API_KEY"):
        return "anthropic"
    if _get(env, "OPENAI_API_KEY"):
        return "openai"
    raise ConfigError("No LLM configured. Set ANTHROPIC_API_KEY, OPENAI_API_KEY, or LLM_BASE_URL "
                      "(or LLM_PROVIDER).\n" + EXAMPLES)


def _check_url(base_url: str) -> None:
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError(f"LLM_BASE_URL must start with http:// or https://, got {redact_url(base_url)!r}")
    try:
        parts = urlsplit(base_url)
        parts.port  # raises ValueError for a non-numeric or out-of-range port
    except ValueError as e:
        raise ConfigError(f"LLM_BASE_URL is not a valid URL ({e})") from None
    if not parts.hostname:
        raise ConfigError("LLM_BASE_URL has no host name")


def _optional_settings(env: Mapping[str, str]) -> dict:
    """The optional LLM_* / CHUNK_CHARS settings that are set, parsed and checked."""
    kwargs: dict = {}
    if raw := _get(env, "LLM_TEMPERATURE"):
        kwargs["temperature"] = _parse_number("LLM_TEMPERATURE", raw, float, 0.0, 2.0)
        kwargs["temperature_set"] = True
    if raw := _get(env, "LLM_TIMEOUT_S"):
        kwargs["timeout_s"] = _parse_number("LLM_TIMEOUT_S", raw, float, 1.0)
    if raw := _get(env, "LLM_JSON_MODE"):
        kwargs["json_mode"] = _parse_bool("LLM_JSON_MODE", raw)
    if raw := _get(env, "CHUNK_CHARS"):
        kwargs["chunk_chars"] = _parse_number("CHUNK_CHARS", raw, int, 500)
    if raw := _get(env, "LLM_MAX_TOKENS"):
        kwargs["max_tokens"] = _parse_number("LLM_MAX_TOKENS", raw, int, 256)
    if raw := _get(env, "LLM_CONCURRENCY"):
        kwargs["concurrency"] = _parse_number("LLM_CONCURRENCY", raw, int, 1, 32)
    if raw := _get(env, "LLM_EFFORT").lower():
        if raw not in EFFORTS:
            raise ConfigError(f"LLM_EFFORT must be one of {', '.join(EFFORTS)}, got {raw!r}")
        kwargs["effort"] = raw
    return kwargs


def _with_defaults(provider: str, kwargs: dict) -> dict:
    defaults = LOCAL_DEFAULTS if provider == "openai-compatible" else HOSTED_DEFAULTS
    return {**defaults, **kwargs}


def load_config(env: Mapping[str, str] | None = None, *, require_llm: bool = True) -> Config:
    """Build a Config from environment variables.

    With ``require_llm=False`` (used by ``--dry-run``) the LLM variables may be missing.
    """
    env = os.environ if env is None else env
    kwargs = _optional_settings(env)

    if not require_llm:
        try:
            provider = resolve_provider(env)
        except ConfigError:
            provider = "openai-compatible"
        return Config(base_url=_get(env, "LLM_BASE_URL").rstrip("/"), model=_get(env, "LLM_MODEL"),
                      provider=provider, **_with_defaults(provider, kwargs))

    provider = resolve_provider(env)
    kwargs = _with_defaults(provider, kwargs)
    base_url = (_get(env, "LLM_BASE_URL") or DEFAULT_BASE_URLS.get(provider, "")).rstrip("/")
    model = _get(env, "LLM_MODEL") or DEFAULT_MODELS.get(provider, "")
    key_var = PROVIDER_KEY_VARS.get(provider)
    api_key = _get(env, "LLM_API_KEY") or (_get(env, key_var) if key_var else "")

    # A local server's model may be left out: the CLI then asks the server (llm.list_models).
    missing = ["LLM_BASE_URL"] if not base_url else []
    if key_var and not api_key:
        missing.append(f"{key_var} (or LLM_API_KEY)")
    if missing:
        raise ConfigError(
            f"Missing required environment variable(s) for provider {provider}: "
            + ", ".join(missing) + ".\n" + EXAMPLES
        )
    _check_url(base_url)
    return Config(base_url=base_url, model=model, api_key=api_key, provider=provider, **kwargs)


def redact_url(url: str) -> str:
    """Drop any user:password@ and query string from a URL before logging or writing it."""
    try:
        parts = urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port:
            netloc += f":{parts.port}"
    except ValueError:
        return "<invalid URL>"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
