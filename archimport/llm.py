"""The only module that knows about the model endpoint, over urllib (no SDKs).

Two wire formats:

- ``anthropic``: the Anthropic Messages API (``POST /messages``).
- ``openai`` and ``openai-compatible``: the OpenAI chat API (``POST /chat/completions``), which
  OpenAI and most local servers and gateways (Ollama, LM Studio, vLLM, llama.cpp) expose.
"""

from __future__ import annotations

import email.utils
import http.client
import json
import logging
import math
import random
import threading
import time
import urllib.error
import urllib.request

from .config import Config, redact_url

log = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2026-10-21"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# 429 and 5xx (incl. Anthropic's 529 "overloaded") are retried this many times.
MAX_RETRIES = 4
MAX_RETRY_WAIT_S = 120.0

_lock = threading.Lock()

# Optional request parameters a server rejected, keyed by (base_url, model, parameter). We stop
# sending them for the rest of the run instead of failing every chunk.
_UNSUPPORTED: set[tuple[str, str, str]] = set()

# Counts for run.json: every HTTP request made, and replies served by a fallback model.
stats = {"requests": 0, "fallback_replies": 0}

_warned_temperature = False
_sleep = time.sleep  # tests replace this


class LLMError(Exception):
    """The model endpoint failed. ``unreachable`` is True for connection-level failures."""

    def __init__(self, message: str, *, unreachable: bool = False):
        super().__init__(message)
        self.unreachable = unreachable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: they would resend the API key to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status


_opener = urllib.request.build_opener(_NoRedirect)


def _count(name: str) -> None:
    with _lock:
        stats[name] += 1


def _unsupported(cfg: Config, param: str) -> bool:
    with _lock:
        return (cfg.base_url, cfg.model, param) in _UNSUPPORTED


def _mark_unsupported(cfg: Config, param: str) -> None:
    with _lock:
        _UNSUPPORTED.add((cfg.base_url, cfg.model, param))


def _post(url: str, payload: dict, headers: dict, cfg: Config) -> tuple[int, dict, str]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    _count("requests")
    try:
        with _opener.open(req, timeout=cfg.timeout_s) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read().decode("utf-8", errors="replace")


def _retry_after(headers: dict) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP date), if present."""
    raw = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        return max(0.0, seconds) if math.isfinite(seconds) else None
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


def _error_text(text: str) -> str:
    """The message from a JSON error body ({"error": {"message": ...}} or {"error": "..."}), shortened."""
    try:
        err = json.loads(text).get("error")
        if isinstance(err, dict) and err.get("message"):
            kind = f"{err['type']}: " if err.get("type") else ""
            return f"{kind}{err['message']}"[:300]
        if isinstance(err, str) and err:
            return err[:300]
    except (ValueError, AttributeError):
        pass
    return text[:300]


def _send(url: str, body: dict, headers: dict, cfg: Config) -> tuple[int, str]:
    """POST with retries for transient failures. Returns (status, text) for anything else."""
    connect_retries = 1  # an unreachable (often local) server should be detected quickly
    retries = 0
    while True:
        try:
            status, resp_headers, text = _post(url, body, headers, cfg)
        except (OSError, http.client.HTTPException) as e:  # URLError, timeouts, resets
            reason = getattr(e, "reason", e)
            timed_out = isinstance(reason, TimeoutError)  # slow server: up, just not answering in time
            if connect_retries > 0:
                connect_retries -= 1
                log.warning("LLM request failed (%s); retrying once", reason)
                _sleep(2)
                continue
            what = "timed out waiting for" if timed_out else "cannot reach"
            raise LLMError(f"{what} LLM endpoint {redact_url(url)}: {reason}", unreachable=not timed_out) from None

        if (status == 429 or status >= 500) and retries < MAX_RETRIES:
            retries += 1
            wait = _retry_after(resp_headers)
            if wait is None:
                wait = 2.0 ** retries + random.uniform(0, 1)
            wait = min(wait, MAX_RETRY_WAIT_S)
            log.warning("LLM server returned HTTP %d; retry %d/%d in %.0fs", status, retries, MAX_RETRIES, wait)
            _sleep(wait)
            continue
        if 300 <= status < 400:
            raise LLMError(f"LLM server returned a redirect (HTTP {status}); redirects are not followed. "
                           "Check LLM_BASE_URL.")
        return status, text


def _http_error(status: int, text: str) -> LLMError:
    hint = " (check the API key)" if status in (401, 403) else ""
    return LLMError(f"LLM server returned HTTP {status}{hint}: {_error_text(text)}")


def _rejects(status: int, text: str, param: str) -> bool:
    """True if a 400 response complains about an optional parameter we sent."""
    return status == 400 and param in text


def chat(messages: list[dict], cfg: Config) -> str:
    """Send chat messages (OpenAI-style roles) and return the assistant's text content."""
    if cfg.provider == "anthropic":
        return _chat_anthropic(messages, cfg)
    return _chat_openai(messages, cfg)


# ---------------------------------------------------------------- OpenAI / OpenAI-compatible


def _chat_openai(messages: list[dict], cfg: Config) -> str:
    url = f"{cfg.base_url}/chat/completions"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"

    while True:
        body: dict = {"model": cfg.model, "messages": messages}
        # Optional parameters: dropped (and remembered) if the server rejects them. OpenAI's
        # reasoning models, for example, accept only the default temperature.
        if not _unsupported(cfg, "temperature"):
            body["temperature"] = cfg.temperature
        if cfg.json_mode and not _unsupported(cfg, "response_format"):
            body["response_format"] = {"type": "json_object"}

        status, text = _send(url, body, headers, cfg)
        retried = False
        for param in ("response_format", "temperature"):
            if param in body and _rejects(status, text, param):
                log.warning("LLM server does not accept %s for %s; continuing without it", param, cfg.model)
                _mark_unsupported(cfg, param)
                retried = True
                break
        if retried:
            continue
        if status != 200:
            raise _http_error(status, text)

        try:
            data = json.loads(text)
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError(f"unexpected response from LLM server: {text[:300]}") from None
        if not isinstance(content, str):
            raise LLMError("LLM server returned no text content")
        return content


# ---------------------------------------------------------------- Anthropic Messages API


def _anthropic_request(messages: list[dict], cfg: Config) -> tuple[dict, dict]:
    """Headers and body for POST /messages. OpenAI-style system messages become ``system``."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-api-key": cfg.api_key,
        "anthropic-version": ANTHROPIC_VERSION,
    }
    body: dict = {
        "model": cfg.model,
        "max_tokens": cfg.max_tokens,
        "messages": [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"],
        # The system prompt is the same for every chunk, so cache it.
        "cache_control": {"type": "ephemeral"},
    }
    if system := "\n\n".join(m["content"] for m in messages if m["role"] == "system"):
        body["system"] = system
    if cfg.effort:
        body["output_config"] = {"effort": cfg.effort}
    # If the model declines a chunk, let the API re-run it on a fallback model.
    if not _unsupported(cfg, "fallbacks"):
        body["fallbacks"] = "default"
        headers["anthropic-beta"] = FALLBACK_BETA
    return headers, body


def _anthropic_text(text: str, cfg: Config) -> str:
    """The reply text from a Messages API response; refusals and cut-off replies are errors."""
    try:
        data = json.loads(text)
        stop = data.get("stop_reason")
        parts = [b["text"] for b in data["content"] if isinstance(b, dict) and b.get("type") == "text"]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LLMError(f"unexpected response from LLM server: {text[:300]}") from None

    if stop == "refusal":
        details = data.get("stop_details") or {}
        category = details.get("category") if isinstance(details, dict) else None
        raise LLMError(f"the model declined this chunk (refusal{f': {category}' if category else ''})")
    if stop == "max_tokens":
        raise LLMError(f"reply cut off at LLM_MAX_TOKENS={cfg.max_tokens}; raise LLM_MAX_TOKENS or lower CHUNK_CHARS")

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    if any(isinstance(i, dict) and i.get("type") == "fallback_message" for i in usage.get("iterations") or []):
        _count("fallback_replies")
        log.info("reply served by fallback model %s", data.get("model"))

    if not parts or not all(isinstance(p, str) for p in parts):
        raise LLMError("LLM server returned no text content")
    return "".join(parts)


def _chat_anthropic(messages: list[dict], cfg: Config) -> str:
    global _warned_temperature
    if cfg.temperature_set and not _warned_temperature:
        _warned_temperature = True
        log.warning("LLM_TEMPERATURE is ignored for Anthropic models (the Messages API no longer accepts it)")

    url = f"{cfg.base_url}/messages"
    while True:
        headers, body = _anthropic_request(messages, cfg)
        status, text = _send(url, body, headers, cfg)
        if "fallbacks" in body and _rejects(status, text, "fallback"):
            log.warning("%s does not support refusal fallbacks; continuing without them", cfg.model)
            _mark_unsupported(cfg, "fallbacks")
            continue
        if status != 200:
            raise _http_error(status, text)
        return _anthropic_text(text, cfg)
