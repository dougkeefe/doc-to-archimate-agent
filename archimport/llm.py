"""The only module that knows about the model endpoint: OpenAI-compatible chat over urllib."""

from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
import urllib.request

from .config import Config, redact_url

log = logging.getLogger(__name__)

# Base URLs whose server rejected response_format; we stop sending it for the rest of the run.
_NO_JSON_MODE: set[str] = set()

# Counts every HTTP request made, for run.json.
stats = {"requests": 0}


class LLMError(Exception):
    """The model endpoint failed. ``unreachable`` is True for connection-level failures."""

    def __init__(self, message: str, *, unreachable: bool = False):
        super().__init__(message)
        self.unreachable = unreachable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: they would resend the Authorization header to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status


_opener = urllib.request.build_opener(_NoRedirect)


def _post(url: str, payload: dict, cfg: Config) -> tuple[int, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    stats["requests"] += 1
    try:
        with _opener.open(req, timeout=cfg.timeout_s) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")


def chat(messages: list[dict], cfg: Config) -> str:
    """Send chat messages and return the assistant's text content."""
    url = f"{cfg.base_url}/chat/completions"
    payload: dict = {"model": cfg.model, "messages": messages, "temperature": cfg.temperature}
    use_json_mode = cfg.json_mode and cfg.base_url not in _NO_JSON_MODE

    attempts_left = 2  # one retry for transient failures
    while True:
        body = dict(payload)
        if use_json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            status, text = _post(url, body, cfg)
        except (OSError, http.client.HTTPException) as e:  # URLError, timeouts, resets
            reason = getattr(e, "reason", e)
            timed_out = isinstance(reason, TimeoutError)  # slow server: up, just not answering in time
            attempts_left -= 1
            if attempts_left > 0:
                log.warning("LLM request failed (%s); retrying once", reason)
                time.sleep(2)
                continue
            what = "timed out waiting for" if timed_out else "cannot reach"
            raise LLMError(f"{what} LLM endpoint {redact_url(url)}: {reason}", unreachable=not timed_out) from None

        if status == 400 and use_json_mode and "response_format" in text:
            log.warning("LLM server does not support response_format; continuing without JSON mode")
            _NO_JSON_MODE.add(cfg.base_url)
            use_json_mode = False
            continue
        if status == 429 or status >= 500:
            attempts_left -= 1
            if attempts_left > 0:
                log.warning("LLM server returned HTTP %d; retrying once", status)
                time.sleep(5 if status == 429 else 2)
                continue
        if 300 <= status < 400:
            raise LLMError(f"LLM server returned a redirect (HTTP {status}); redirects are not followed. "
                           "Check LLM_BASE_URL.")
        if status != 200:
            raise LLMError(f"LLM server returned HTTP {status}: {text[:300]}")

        try:
            data = json.loads(text)
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError(f"unexpected response from LLM server: {text[:300]}") from None
        if not isinstance(content, str):
            raise LLMError("LLM server returned no text content")
        return content
