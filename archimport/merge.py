"""Name normalization, alias list, de-duplication across chunks and documents."""

from __future__ import annotations

import csv
import hashlib
import re
import unicodedata
from pathlib import Path

from .config import ConfigError
from .records import Claim, Element, Model, Relationship

_WS = re.compile(r"\s+")


def normalize(name: str) -> str:
    """Fold case, whitespace and punctuation: 'Order-Service ' -> 'order service'."""
    s = unicodedata.normalize("NFKC", name).casefold()
    s = "".join(" " if unicodedata.category(ch)[0] in "PS" else ch for ch in s)
    return _WS.sub(" ", s).strip()


def load_aliases(path: str | Path) -> dict[str, str]:
    """Read a two-column CSV (alias, canonical name). A header row is optional."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
    except OSError as e:
        raise ConfigError(f"cannot read aliases file {path}: {e}") from e
    aliases: dict[str, str] = {}
    for i, row in enumerate(rows, start=1):
        cells = [c.strip() for c in row]
        if not any(cells) or cells[0].startswith("#"):
            continue
        if len(cells) < 2 or not cells[0] or not cells[1]:
            raise ConfigError(f"aliases file {path}, line {i}: expected 'alias,canonical name'")
        if i == 1 and normalize(cells[0]) == "alias":
            continue
        aliases[normalize(cells[0])] = normalize(cells[1])
    return aliases


def canonical(name: str, aliases: dict[str, str]) -> str:
    norm = normalize(name)
    return aliases.get(norm, norm)


def _hash_id(*parts: str) -> str:
    return "id-" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def element_id(type_: str, norm_name: str) -> str:
    return _hash_id(type_, norm_name)


def relationship_id(type_: str, source_id: str, target_id: str) -> str:
    return _hash_id(type_, source_id, target_id)


def _representative(claims: list[Claim]) -> Claim:
    """The claim whose excerpt/rationale represents the merged item: first extracted, else first."""
    return next((c for c in claims if c.prov.basis == "extracted"), claims[0])


def _absorb(target, claim: Claim) -> None:
    """Fold one claim into a merged Element/Relationship."""
    target.claims.append(claim)
    claim.model_id = target.id
    if claim.prov.source not in target.sources:
        target.sources.append(claim.prov.source)
    target.confidence = max(target.confidence, claim.confidence)
    if not target.documentation and claim.documentation:
        target.documentation = claim.documentation
    for key, value in claim.properties.items():
        if key not in target.properties:
            target.properties[key] = value
        elif target.properties[key] != value:
            claim.reasons.append(f"property_conflict:{key}")
    rep = _representative(target.claims)
    target.basis = rep.prov.basis
    target.excerpt = rep.prov.excerpt
    target.rationale = rep.prov.rationale if rep.prov.basis == "inferred" else None


def merge(
    chunk_results: list[tuple[list[Claim], list[Claim]]],
    aliases: dict[str, str] | None = None,
) -> Model:
    """Combine (elements, relationships) per chunk, in document order, into one model."""
    aliases = aliases or {}
    elements: dict[str, Element] = {}
    relationships: dict[str, Relationship] = {}

    for chunk_elements, chunk_relationships in chunk_results:
        ref_to_id: dict[str, str] = {}
        for claim in chunk_elements:
            norm = canonical(claim.name, aliases)
            eid = element_id(claim.type, norm)
            ref_to_id[claim.ref] = eid
            if eid not in elements:
                elements[eid] = Element(
                    id=eid, type=claim.type, name=claim.name, norm=norm, documentation="",
                    properties={}, basis=claim.prov.basis, confidence=0.0, sources=[],
                    excerpt="", rationale=None, claims=[],
                )
            _absorb(elements[eid], claim)

        for claim in chunk_relationships:
            src, tgt = ref_to_id[claim.source_ref], ref_to_id[claim.target_ref]
            claim.source_name = elements[src].name
            claim.target_name = elements[tgt].name
            rid = relationship_id(claim.type, src, tgt)
            if rid not in relationships:
                relationships[rid] = Relationship(
                    id=rid, type=claim.type, source_id=src, target_id=tgt, name=claim.name,
                    documentation="", properties={}, basis=claim.prov.basis, confidence=0.0,
                    sources=[], excerpt="", rationale=None, claims=[],
                )
            rel = relationships[rid]
            if not rel.name and claim.name:
                rel.name = claim.name
            _absorb(rel, claim)

    return Model(elements=elements, relationships=relationships)
