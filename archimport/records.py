"""Plain data records passed between pipeline steps, plus the allowed ArchiMate types."""

from __future__ import annotations

from dataclasses import dataclass, field

ELEMENT_TYPES: tuple[str, ...] = (
    # Business and strategy
    "BusinessActor", "BusinessRole", "BusinessProcess", "BusinessFunction",
    "BusinessService", "BusinessObject", "Capability", "ValueStream",
    # Application and data
    "ApplicationComponent", "ApplicationInterface", "ApplicationService", "DataObject",
    # Technology
    "Node", "Device", "SystemSoftware", "TechnologyService", "CommunicationNetwork", "Artifact",
    # Motivation (incl. security)
    "Stakeholder", "Driver", "Goal", "Requirement", "Constraint", "Principle",
)

RELATIONSHIP_TYPES: tuple[str, ...] = (
    "Composition", "Aggregation", "Assignment", "Realization", "Serving", "Access",
    "Influence", "Triggering", "Flow", "Specialization", "Association",
)

# Claim statuses written to review.csv
KEPT = "kept"
DOWNGRADED = "downgraded"
REMOVED = "removed"
CHUNK_FAILED = "chunk_failed"


@dataclass(frozen=True)
class Block:
    """A run of text from a document with one location."""

    text: str
    location: str
    kind: str = "text"  # "text" or "table"


@dataclass
class LoadedDoc:
    path: str  # filesystem path
    name: str  # display name used in provenance (e.g. "Design.docx")
    sha: str  # sha256 of file bytes
    blocks: list[Block]
    skipped_pages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Chunk:
    file: str  # display name
    file_sha: str
    index: int
    parts: tuple[tuple[str, str], ...]  # (location, text) in order

    @property
    def locations(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for loc, _ in self.parts:
            seen.setdefault(loc, None)
        return tuple(seen)

    @property
    def text(self) -> str:
        return render_parts(self.parts)


def render_parts(parts) -> str:
    return "\n\n".join(f"[{loc}]\n{text}" for loc, text in parts)


@dataclass
class Provenance:
    file: str
    location: str
    excerpt: str
    basis: str  # "extracted" | "inferred"
    rationale: str | None

    @property
    def source(self) -> str:
        return f"{self.file}#{self.location}"


@dataclass
class Claim:
    """One element or relationship as returned for one chunk, after chunk validation."""

    kind: str  # "element" | "relationship"
    type: str
    name: str
    documentation: str
    properties: dict[str, str]
    prov: Provenance
    confidence: float
    ref: str = ""  # chunk-local ref for elements
    source_ref: str = ""  # chunk-local refs for relationships
    target_ref: str = ""
    source_name: str = ""
    target_name: str = ""
    status: str = KEPT
    reasons: list[str] = field(default_factory=list)
    model_id: str = ""  # identifier in model.xml once merged


@dataclass
class Element:
    id: str
    type: str
    name: str
    norm: str
    documentation: str
    properties: dict[str, str]
    basis: str
    confidence: float
    sources: list[str]
    excerpt: str
    rationale: str | None
    claims: list[Claim]


@dataclass
class Relationship:
    id: str
    type: str
    source_id: str
    target_id: str
    name: str
    documentation: str
    properties: dict[str, str]
    basis: str
    confidence: float
    sources: list[str]
    excerpt: str
    rationale: str | None
    claims: list[Claim]


@dataclass
class Model:
    elements: dict[str, Element]  # by id
    relationships: dict[str, Relationship]  # by id


@dataclass
class ChunkFailure:
    file: str
    index: int
    locations: tuple[str, ...]
    error: str


class LoadError(Exception):
    """A document could not be read; that document fails, the run continues."""
