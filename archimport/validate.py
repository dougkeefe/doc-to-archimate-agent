"""Validation rules from the spec.

Two passes:
- ``validate_chunk`` runs right after extraction, because several rules need the chunk text
  and the chunk-local element refs (allowed type, provenance, excerpt, location, rationale,
  confidence, endpoints).
- ``validate_model`` runs after merge, because the permitted-relationship check needs the
  resolved element types.

Every claim that is downgraded or removed keeps its reason(s) for review.csv.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from .records import (
    DOWNGRADED,
    ELEMENT_TYPES,
    RELATIONSHIP_TYPES,
    REMOVED,
    Chunk,
    Claim,
    Model,
    Provenance,
)

RULES_PATH = Path(__file__).parent / "rules" / "relationships.csv"

EXCERPT_MAX = 300
DOWNGRADE_CONFIDENCE_CAP = 0.5
SYSTEM_RATIONALE = "Excerpt not found verbatim in the source text; downgraded to inferred by validation."

_ELEMENT_TYPES = set(ELEMENT_TYPES)
_RELATIONSHIP_TYPES = set(RELATIONSHIP_TYPES)

_QUOTES = str.maketrans(
    {
        "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "`": "'",
        "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
        "«": '"', "»": '"',
    }
)
_WS = re.compile(r"\s+")


def normalize_text(s: str) -> str:
    """Fold quote characters and whitespace, for excerpt matching."""
    return _WS.sub(" ", s.translate(_QUOTES)).strip()


def _norm_loc(s: str) -> str:
    return _WS.sub(" ", s).strip().casefold()


def load_rules(path: str | Path = RULES_PATH) -> frozenset[tuple[str, str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        lines = [line for line in f if not line.startswith("#")]
    reader = csv.DictReader(lines)
    return frozenset((r["source_type"], r["relationship"], r["target_type"]) for r in reader)


def is_permitted(rules, source_type: str, rel_type: str, target_type: str) -> bool:
    if rel_type == "Association":
        return True
    return (source_type, rel_type, target_type) in rules


def _str(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def _properties(raw) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        key = str(k).strip()
        if not key or v is None:
            continue
        value = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        value = value.strip()
        if value:
            out[key] = value
    return out


class _ChunkText:
    def __init__(self, chunk: Chunk):
        self.chunk = chunk
        self.parts = [(loc, normalize_text(text)) for loc, text in chunk.parts]
        self.locations = {_norm_loc(loc): loc for loc in chunk.locations}

    def find(self, excerpt: str) -> str | None:
        """Return the location of the block containing the excerpt, or None."""
        needle = normalize_text(excerpt)
        if not needle:
            return None
        for loc, text in self.parts:
            if needle in text:
                return loc
        # Excerpt spanning two adjacent pieces of the same chunk
        joined = normalize_text(" ".join(text for _, text in self.parts))
        if needle in joined:
            return self.parts[0][0]
        return None

    def known(self, location: str) -> str | None:
        return self.locations.get(_norm_loc(location))


def _build_claim(kind: str, item: dict, chunk: Chunk, ctx: _ChunkText) -> Claim:
    """Apply the per-claim rules (everything except type and endpoints)."""
    prov_raw = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
    basis = _str(prov_raw.get("basis")).lower()
    claim = Claim(
        kind=kind,
        type=item["type"].strip(),
        name=_str(item.get("name")),
        documentation=_str(item.get("documentation")),
        properties=_properties(item.get("properties")),
        prov=Provenance(
            file=chunk.file,
            location=_str(prov_raw.get("location")),
            excerpt=_str(prov_raw.get("excerpt")),
            basis=basis if basis in ("extracted", "inferred") else "extracted",
            rationale=_str(prov_raw.get("rationale")) or None,
        ),
        confidence=float(item["confidence"]),
    )

    # Provenance present
    if not claim.prov.location or not claim.prov.excerpt:
        claim.status = REMOVED
        claim.reasons.append("no_provenance")
        return claim

    # Confidence range
    if not 0.0 <= claim.confidence <= 1.0:
        claim.confidence = min(1.0, max(0.0, claim.confidence))
        claim.reasons.append("confidence_clamped")

    # Decided on the model's own answer, before validation downgrades anything: a claim the
    # model itself called inferred must come with the model's rationale.
    model_inferred_without_rationale = claim.prov.basis == "inferred" and not claim.prov.rationale

    # Excerpt found
    found_at = ctx.find(claim.prov.excerpt)
    if found_at is None:
        claim.status = DOWNGRADED
        claim.reasons.append("excerpt_not_found")
        if claim.prov.basis == "extracted":  # downgraded by us, so we supply the rationale
            claim.prov.rationale = SYSTEM_RATIONALE
        claim.prov.basis = "inferred"
        claim.confidence = min(claim.confidence, DOWNGRADE_CONFIDENCE_CAP)

    # Known location
    known = ctx.known(claim.prov.location)
    if known is None:
        claim.prov.location = found_at or chunk.locations[0]
        claim.reasons.append("location_corrected")
    else:
        claim.prov.location = known

    # Inferred has rationale
    if model_inferred_without_rationale:
        claim.status = REMOVED
        claim.reasons.append("no_rationale")
        return claim

    if len(claim.prov.excerpt) > EXCERPT_MAX:  # plain cut, so the excerpt stays verbatim
        claim.prov.excerpt = claim.prov.excerpt[:EXCERPT_MAX].rstrip()
    return claim


def validate_chunk(raw: dict, chunk: Chunk) -> tuple[list[Claim], list[Claim], list[Claim]]:
    """Apply chunk-level rules to a parsed reply.

    Returns ``(elements, relationships, removed)``. Kept claims may be downgraded; removed
    claims carry their reasons.
    """
    ctx = _ChunkText(chunk)
    elements: list[Claim] = []
    relationships: list[Claim] = []
    removed: list[Claim] = []
    names_by_ref: dict[str, str] = {}
    kept_refs: dict[str, str] = {}  # ref -> ref, plus normalized name -> ref

    for item in raw.get("elements", []):
        claim = _build_claim("element", item, chunk, ctx)
        claim.ref = item["ref"].strip()
        names_by_ref[claim.ref] = claim.name
        if claim.status != REMOVED and claim.type not in _ELEMENT_TYPES:
            claim.status = REMOVED
            claim.reasons.insert(0, "type_not_allowed")
        if claim.status == REMOVED:
            removed.append(claim)
            continue
        elements.append(claim)
        kept_refs[claim.ref] = claim.ref
        kept_refs.setdefault("name:" + _norm_loc(claim.name), claim.ref)

    def resolve(ref: str) -> str | None:
        ref = ref.strip()
        return kept_refs.get(ref) or kept_refs.get("name:" + _norm_loc(ref))

    for item in raw.get("relationships", []):
        claim = _build_claim("relationship", item, chunk, ctx)
        claim.source_ref = item["source"].strip()
        claim.target_ref = item["target"].strip()
        claim.source_name = names_by_ref.get(claim.source_ref, claim.source_ref)
        claim.target_name = names_by_ref.get(claim.target_ref, claim.target_ref)
        if claim.status != REMOVED and claim.type not in _RELATIONSHIP_TYPES:
            claim.status = REMOVED
            claim.reasons.insert(0, "type_not_allowed")
        if claim.status != REMOVED:
            src, tgt = resolve(claim.source_ref), resolve(claim.target_ref)
            if src is None or tgt is None:
                claim.status = REMOVED
                claim.reasons.append("dangling_relationship")
            else:
                claim.source_ref, claim.target_ref = src, tgt
        if claim.status == REMOVED:
            removed.append(claim)
            continue
        relationships.append(claim)

    return elements, relationships, removed


def validate_model(model: Model, rules) -> list[Claim]:
    """Remove relationships whose triple isn't permitted, whose endpoints vanished, or that
    became a loop on one element only because merging folded two endpoints together."""
    removed: list[Claim] = []
    for rel_id in sorted(model.relationships):
        rel = model.relationships[rel_id]
        src = model.elements.get(rel.source_id)
        tgt = model.elements.get(rel.target_id)
        if src is None or tgt is None:
            reason = "dangling_relationship"
        elif rel.source_id == rel.target_id and any(c.source_ref != c.target_ref for c in rel.claims):
            reason = "self_relationship_after_merge"
        elif not is_permitted(rules, src.type, rel.type, tgt.type):
            reason = "relationship_not_permitted"
        else:
            continue
        del model.relationships[rel_id]
        for claim in rel.claims:
            claim.status = REMOVED
            claim.reasons.append(reason)
            claim.model_id = ""
            removed.append(claim)
    return removed
