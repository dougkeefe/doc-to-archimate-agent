"""Builds the prompt, calls the LLM, parses and shape-checks JSON, retries once, caches replies."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import threading
from pathlib import Path
from typing import Callable

from . import llm
from .config import Config
from .records import ELEMENT_TYPES, RELATIONSHIP_TYPES, Chunk

log = logging.getLogger(__name__)

PROMPT_VERSION = "extract_v1"
PROMPT_PATH = Path(__file__).parent / "prompts" / f"{PROMPT_VERSION}.txt"


class ShapeError(ValueError):
    """The reply is not valid JSON in the required shape."""


class ExtractError(Exception):
    def __init__(self, message: str, *, unreachable: bool = False, truncated: bool = False):
        super().__init__(message)
        self.unreachable = unreachable
        self.truncated = truncated  # reply cut off at the output limit: retry with less input


def system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def build_messages(chunk: Chunk) -> list[dict]:
    locations = "\n".join(f"- {loc}" for loc in chunk.locations)
    user = (
        f"Allowed element types: {', '.join(ELEMENT_TYPES)}\n"
        f"Allowed relationship types: {', '.join(RELATIONSHIP_TYPES)}\n\n"
        f"Block locations in this chunk (use one of these exactly for provenance.location):\n{locations}\n\n"
        f"Document: {chunk.file}\n"
        f"Chunk text:\n<<<\n{chunk.text}\n>>>"
    )
    return [{"role": "system", "content": system_prompt()}, {"role": "user", "content": user}]


# ---------------------------------------------------------------- reply parsing

_FENCE = re.compile(r"^\s*```[a-zA-Z]*\s*\n?(.*?)\n?```\s*$", re.DOTALL)


def _is_number(v) -> bool:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(float(v))  # rejects NaN/Infinity and ints too large for a float
    except OverflowError:
        return False


def _ref(v):
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    return v


def _check_common(item: dict, where: str) -> None:
    if not isinstance(item.get("type"), str) or not item["type"].strip():
        raise ShapeError(f"{where}.type must be a non-empty string")
    if "provenance" in item and item["provenance"] is not None and not isinstance(item["provenance"], dict):
        raise ShapeError(f"{where}.provenance must be an object")
    if "properties" in item and item["properties"] is not None and not isinstance(item["properties"], dict):
        raise ShapeError(f"{where}.properties must be an object")
    if not _is_number(item.get("confidence")):
        raise ShapeError(f"{where}.confidence must be a number from 0 to 1")
    for key in ("documentation", "name"):
        if key in item and item[key] is not None and not isinstance(item[key], str):
            raise ShapeError(f"{where}.{key} must be a string")


def check_shape(data) -> dict:
    """Validate the reply structure; return it with defaults filled in. Raises ShapeError."""
    if not isinstance(data, dict):
        raise ShapeError("the reply must be a JSON object with 'elements' and 'relationships' arrays")
    elements = data.get("elements", [])
    relationships = data.get("relationships", [])
    if not isinstance(elements, list) or not isinstance(relationships, list):
        raise ShapeError("'elements' and 'relationships' must be arrays")

    refs: set[str] = set()
    for i, el in enumerate(elements):
        where = f"elements[{i}]"
        if not isinstance(el, dict):
            raise ShapeError(f"{where} must be an object")
        _check_common(el, where)
        el["ref"] = _ref(el.get("ref"))
        if not isinstance(el["ref"], str) or not el["ref"].strip():
            raise ShapeError(f"{where}.ref must be a non-empty string")
        if el["ref"] in refs:
            raise ShapeError(f"{where}.ref {el['ref']!r} is used by more than one element")
        refs.add(el["ref"])
        if not isinstance(el.get("name"), str) or not el["name"].strip():
            raise ShapeError(f"{where}.name must be a non-empty string")

    for i, rel in enumerate(relationships):
        where = f"relationships[{i}]"
        if not isinstance(rel, dict):
            raise ShapeError(f"{where} must be an object")
        _check_common(rel, where)
        for end in ("source", "target"):
            rel[end] = _ref(rel.get(end))
            if not isinstance(rel[end], str) or not rel[end].strip():
                raise ShapeError(f"{where}.{end} must be the ref of an element")

    return {"elements": elements, "relationships": relationships}


def parse_reply(text: str) -> dict:
    """Parse the model's reply into the extraction shape. Raises ShapeError."""
    body = text.strip()
    m = _FENCE.match(body)
    if m:
        body = m.group(1).strip()
    if not body.startswith("{"):  # tolerate a sentence before/after the object
        start, end = body.find("{"), body.rfind("}")
        if start != -1 and end > start:
            body = body[start : end + 1]
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        raise ShapeError(f"invalid JSON: {e}") from None
    # JSON may encode lone surrogates ("\ud83d", e.g. a reply cut mid-emoji); they cannot be
    # written as UTF-8 later, so replace them now.
    as_text = json.dumps(data, ensure_ascii=False)
    clean = as_text.encode("utf-8", "replace").decode("utf-8")
    if clean != as_text:
        data = json.loads(clean)
    return check_shape(data)


# ---------------------------------------------------------------- extraction with cache


def cache_key(chunk: Chunk, model: str) -> str:
    h = hashlib.sha256()
    for part in (chunk.file_sha, chunk.text, model, PROMPT_VERSION):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


class Extractor:
    def __init__(
        self,
        cfg: Config,
        cache_dir: str | Path,
        *,
        use_cache: bool = True,
        chat: Callable[[list[dict], Config], str] = llm.chat,
    ):
        self.cfg = cfg
        self.cache_dir = Path(cache_dir)
        self.use_cache = use_cache
        self.chat = chat
        self.cache_hits = 0
        self.llm_calls = 0
        self._lock = threading.Lock()  # extract() may run on several threads at once

    def _cache_path(self, chunk: Chunk) -> Path:
        return self.cache_dir / f"{cache_key(chunk, self.cfg.model)}.json"

    def cached(self, chunk: Chunk) -> dict | None:
        if not self.use_cache:
            return None
        path = self._cache_path(chunk)
        try:
            return check_shape(json.loads(path.read_text(encoding="utf-8"))["reply"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _store(self, chunk: Chunk, reply: dict) -> None:
        path = self._cache_path(chunk)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "file": chunk.file,
            "chunk": chunk.index,
            "model": self.cfg.model,
            "prompt_version": PROMPT_VERSION,
            "reply": reply,
        }
        # Unique per thread: two identical chunks may be stored at the same time.
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    def _call(self, messages: list[dict]) -> str:
        with self._lock:
            self.llm_calls += 1
        try:
            return self.chat(messages, self.cfg)
        except llm.LLMError as e:
            raise ExtractError(str(e), unreachable=e.unreachable, truncated=e.truncated) from None

    def extract(self, chunk: Chunk) -> dict:
        """Return the parsed reply for a chunk. Raises ExtractError if it can't be obtained. Thread-safe."""
        hit = self.cached(chunk)
        if hit is not None:
            with self._lock:
                self.cache_hits += 1
            return hit

        messages = build_messages(chunk)
        reply = self._call(messages)
        try:
            parsed = parse_reply(reply)
        except ShapeError as first:
            log.info("%s chunk %d: invalid reply (%s); retrying once", chunk.file, chunk.index, first)
            retry = messages + [
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": f"Your reply could not be used: {first}. "
                    "Reply again with only the JSON object in the required shape.",
                },
            ]
            try:
                parsed = parse_reply(self._call(retry))
            except ShapeError as second:
                raise ExtractError(f"invalid reply after retry: {second}") from None

        self._store(chunk, parsed)
        return parsed
