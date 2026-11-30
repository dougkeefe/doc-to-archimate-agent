"""Where a named model lives on disk, and the ledger each import is rebuilt from.

Layout under the home folder (``./archimate`` by default)::

    <slug>.xml               the ArchiMate model (exchange format)
    <slug>.review.csv        review rows for every document in the model
    .<slug>/ledger.json      validated claims per document (the source of truth)
    .<slug>/run.json         log of the last import
    .<slug>/cache/           cached LLM replies

Every import replaces the imported documents' entries in the ledger, then the model is rebuilt
from all entries. The model file is therefore always derived; edits made to it elsewhere (for
example in Archi) are backed up before it is rewritten, never merged back.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import ConfigError
from .records import ChunkFailure, Claim, Provenance

log = logging.getLogger(__name__)

DEFAULT_HOME = "archimate"
DEFAULT_MODEL_NAME = "Architecture"
LEDGER_VERSION = 1

Group = tuple[list[Claim], list[Claim]]  # (elements, relationships) from one chunk


@dataclass(frozen=True)
class ModelPaths:
    slug: str
    home: Path

    @property
    def xml(self) -> Path:
        return self.home / f"{self.slug}.xml"

    @property
    def review(self) -> Path:
        return self.home / f"{self.slug}.review.csv"

    @property
    def state_dir(self) -> Path:
        return self.home / f".{self.slug}"

    @property
    def ledger(self) -> Path:
        return self.state_dir / "ledger.json"

    @property
    def run_json(self) -> Path:
        return self.state_dir / "run.json"

    @property
    def cache_dir(self) -> Path:
        return self.state_dir / "cache"


def slugify(name: str) -> str:
    """'Order-to-Cash (v2)' -> 'order-to-cash-v2'. Letters in any script are kept ('Été' -> 'été')."""
    return re.sub(r"[\W_]+", "-", unicodedata.normalize("NFC", name).casefold()).strip("-")


def existing_models(home: Path) -> list[str]:
    """Slugs of the models in ``home`` (a model has a ledger)."""
    if not home.is_dir():
        return []
    return sorted(p.parent.name[1:] for p in home.glob(".*/ledger.json"))


def resolve_model(home: Path, name: str | None) -> ModelPaths:
    """The model a name refers to. Without a name: the only model in ``home``, else a new default."""
    if name is not None:
        slug = slugify(name)
        if not slug:
            raise ConfigError(f"model name {name!r} has no letters or digits")
        return ModelPaths(slug, home)
    models = existing_models(home)
    if len(models) > 1:
        raise ConfigError(f"{home} holds several models ({', '.join(models)}); name the one to import into, "
                          "e.g. archimport FILE \"Order-to-Cash\"")
    return ModelPaths(models[0] if models else slugify(DEFAULT_MODEL_NAME), home)


# ---------------------------------------------------------------- ledger


def new_ledger(model_name: str) -> dict:
    return {"version": LEDGER_VERSION, "model_name": model_name, "model_sha": None, "documents": {}}


def load_ledger(paths: ModelPaths, model_name: str) -> dict:
    """The model's ledger, or a new one. A ledger that can't be read stops the run (exit 1)."""
    try:
        data = json.loads(paths.ledger.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return new_ledger(model_name)
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read {paths.ledger}: {e}") from None
    if not isinstance(data, dict) or data.get("version") != LEDGER_VERSION or not isinstance(data.get("documents"), dict):
        raise ConfigError(f"{paths.ledger} is not a version {LEDGER_VERSION} ledger")
    return data


def save_ledger(paths: ModelPaths, ledger: dict) -> None:
    """Write atomically, like the reply cache."""
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    tmp = paths.ledger.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, paths.ledger)


def _claim_to_dict(claim: Claim) -> dict:
    return dataclasses.asdict(claim)


def _claim_from_dict(data: dict) -> Claim:
    fields = dict(data)
    prov = Provenance(**fields.pop("prov"))
    return Claim(prov=prov, **fields)


def document_entry(sha: str, groups: list[Group], removed: list[Claim], failures: list[ChunkFailure],
                   skipped_pages: list[str], imported_at: str, path: str | None = None) -> dict:
    """A ledger entry. Call it before merging: merge sets model_id and adds conflict reasons."""
    return {
        "sha": sha,
        "path": path,
        "imported_at": imported_at,
        "skipped_pages": list(skipped_pages),
        "groups": [{"elements": [_claim_to_dict(c) for c in els], "relationships": [_claim_to_dict(c) for c in rels]}
                   for els, rels in groups],
        "removed": [_claim_to_dict(c) for c in removed],
        "failures": [dataclasses.asdict(f) for f in failures],
    }


def entry_groups(entry: dict) -> list[Group]:
    """Fresh Claim objects for an entry's groups (safe to merge and mutate)."""
    return [([_claim_from_dict(c) for c in g["elements"]], [_claim_from_dict(c) for c in g["relationships"]])
            for g in entry["groups"]]


def entry_removed(entry: dict) -> list[Claim]:
    return [_claim_from_dict(c) for c in entry["removed"]]


def entry_failures(entry: dict) -> list[ChunkFailure]:
    return [ChunkFailure(f["file"], f["index"], tuple(f["locations"]), f["error"]) for f in entry["failures"]]


def snapshot(groups: list[Group]) -> list[Group]:
    return copy.deepcopy(groups)


# ---------------------------------------------------------------- the model file


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def guard_external_edit(paths: ModelPaths, ledger: dict) -> Path | None:
    """Back up the model file if it changed since we wrote it (or we never did). Returns the backup."""
    if not paths.xml.exists() or (ledger.get("model_sha") and file_sha(paths.xml) == ledger["model_sha"]):
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = paths.home / f"{paths.slug}.edited-{stamp}.xml"
    shutil.copy2(paths.xml, backup)
    log.warning("%s was changed outside archimport (e.g. saved from Archi). Those edits are not merged back; "
                "the edited file is saved as %s", paths.xml, backup)
    return backup
