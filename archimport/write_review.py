"""review.csv (one row per claim) and run.json (run log)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .records import CHUNK_FAILED, ChunkFailure, Claim

REVIEW_COLUMNS = (
    "status", "reason", "kind", "type", "name", "source_name", "target_name",
    "basis", "confidence", "file", "location", "excerpt", "model_id",
)


def claim_row(claim: Claim) -> dict[str, str]:
    return {
        "status": claim.status,
        "reason": ";".join(claim.reasons),
        "kind": claim.kind,
        "type": claim.type,
        "name": claim.name,
        "source_name": claim.source_name if claim.kind == "relationship" else "",
        "target_name": claim.target_name if claim.kind == "relationship" else "",
        "basis": claim.prov.basis,
        "confidence": f"{claim.confidence:.2f}",
        "file": claim.prov.file,
        "location": claim.prov.location,
        "excerpt": claim.prov.excerpt,
        "model_id": claim.model_id,
    }


def failure_row(failure: ChunkFailure) -> dict[str, str]:
    row = dict.fromkeys(REVIEW_COLUMNS, "")
    row.update(
        status=CHUNK_FAILED,
        reason=failure.error,
        kind="chunk",
        name=f"chunk {failure.index}",
        file=failure.file,
        location="; ".join(failure.locations),
    )
    return row


def write_review_csv(claims: list[Claim], failures: list[ChunkFailure], path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        for failure in failures:
            writer.writerow(failure_row(failure))
        for claim in claims:
            writer.writerow(claim_row(claim))


def write_run_json(run: dict, path: str | Path) -> None:
    Path(path).write_text(json.dumps(run, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
