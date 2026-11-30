"""Reads and checks the environment variables. Never exposes the API key."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit, urlunsplit


class ConfigError(Exception):
    """A configuration problem; the CLI exits with code 1."""


@dataclass(frozen=True)
class Config:
    base_url: str
    model: str
    api_key: str = field(default="", repr=False)
    temperature: float = 0.0
    timeout_s: float = 120.0
    json_mode: bool = True
    chunk_chars: int = 12000

    def __repr__(self) -> str:  # explicit, so the key can never leak through repr
        key = "***" if self.api_key else ""
        return (
            f"Config(base_url={self.base_url!r}, model={self.model!r}, api_key={key!r}, "
            f"temperature={self.temperature}, timeout_s={self.timeout_s}, "
            f"json_mode={self.json_mode}, chunk_chars={self.chunk_chars})"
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


def load_config(env: Mapping[str, str] | None = None, *, require_llm: bool = True) -> Config:
    """Build a Config from environment variables.

    With ``require_llm=False`` (used by ``--dry-run``) the LLM variables may be missing.
    """
    env = os.environ if env is None else env

    base_url = _get(env, "LLM_BASE_URL").rstrip("/")
    model = _get(env, "LLM_MODEL")
    if require_llm:
        missing = [n for n, v in (("LLM_BASE_URL", base_url), ("LLM_MODEL", model)) if not v]
        if missing:
            raise ConfigError(
                "Missing required environment variable(s): "
                + ", ".join(missing)
                + ". Example: export LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=llama3.1:70b"
            )
        if not base_url.startswith(("http://", "https://")):
            raise ConfigError(f"LLM_BASE_URL must start with http:// or https://, got {redact_url(base_url)!r}")
        try:
            parts = urlsplit(base_url)
            parts.port  # raises ValueError for a non-numeric or out-of-range port
        except ValueError as e:
            raise ConfigError(f"LLM_BASE_URL is not a valid URL ({e})") from None
        if not parts.hostname:
            raise ConfigError("LLM_BASE_URL has no host name")

    kwargs = {}
    if raw := _get(env, "LLM_TEMPERATURE"):
        kwargs["temperature"] = _parse_number("LLM_TEMPERATURE", raw, float, 0.0, 2.0)
    if raw := _get(env, "LLM_TIMEOUT_S"):
        kwargs["timeout_s"] = _parse_number("LLM_TIMEOUT_S", raw, float, 1.0)
    if raw := _get(env, "LLM_JSON_MODE"):
        kwargs["json_mode"] = _parse_bool("LLM_JSON_MODE", raw)
    if raw := _get(env, "CHUNK_CHARS"):
        kwargs["chunk_chars"] = _parse_number("CHUNK_CHARS", raw, int, 500)

    return Config(base_url=base_url, model=model, api_key=_get(env, "LLM_API_KEY"), **kwargs)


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
