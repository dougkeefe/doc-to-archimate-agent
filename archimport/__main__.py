"""CLI: archimport FILE_OR_FOLDER [MODEL NAME] — import documents into a named ArchiMate model."""

from __future__ import annotations

if __package__ in (None, ""):  # run as `python archimport ...` (the folder, not the package)
    import os as _os
    import runpy as _runpy
    import sys as _sys

    _sys.path[0] = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    _runpy.run_module("archimport", run_name="__main__", alter_sys=True)
    raise SystemExit(0)

import argparse
import dataclasses
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from . import __version__, llm, store
from .chunk import chunk_blocks
from .config import Config, ConfigError, load_config, redact_url
from .extract import PROMPT_VERSION, ExtractError, Extractor
from .load_docx import load_docx
from .load_pdf import load_pdf
from .merge import load_aliases, merge
from .records import DOWNGRADED, KEPT, REMOVED, Chunk, ChunkFailure, Claim, LoadedDoc, LoadError, Model
from .validate import load_rules, validate_chunk, validate_model
from .write_review import write_review_csv, write_run_json
from .write_xml import write_model_xml

log = logging.getLogger("archimport")

EXIT_OK, EXIT_CONFIG, EXIT_PARTIAL, EXIT_NOTHING = 0, 1, 2, 3
SUFFIXES = {".pdf": load_pdf, ".docx": load_docx}
# Stop calling the LLM after this many consecutive chunks fail because it is unreachable.
MAX_UNREACHABLE = 3
# A reply cut off at the output limit is retried with the document split in half, this many times.
MAX_HALVINGS = 3
MIN_CHUNK_CHARS = 500


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="archimport",
        description="Import a PDF or Word document (or a folder of them) into a named ArchiMate model. "
        "Each import adds to the model; importing a document again replaces what it contributed.",
        epilog="The model is written to <home>/<name>.xml (home: ./archimate, or ARCHIMPORT_HOME). "
        "Set ANTHROPIC_API_KEY, OPENAI_API_KEY, or LLM_BASE_URL for a local server.",
    )
    ap.add_argument("input", help="a .pdf or .docx file, or a folder of them")
    ap.add_argument("name", nargs="?", help='model name, e.g. "Order-to-Cash" (default: the only model in the '
                    'home folder, else "Architecture")')
    ap.add_argument("--home", help="folder that holds the models (default: ./archimate)")
    ap.add_argument("--aliases", help='CSV of name aliases: alias,canonical (default: <home>/aliases.csv if present)')
    ap.add_argument("--dry-run", action="store_true", help="load and chunk only; print the plan, call no LLM")
    ap.add_argument("--no-cache", action="store_true", help="ignore cached replies and call the LLM again")
    ap.add_argument("--version", action="version", version=f"archimport {__version__}")
    return ap.parse_args(argv)


def discover(inputs: list[str]) -> list[tuple[Path, str]]:
    """Return (path, display name) for every input document, sorted by display name.

    The display name identifies a document in the model (re-importing it replaces its earlier
    contribution), so it is the bare file name, whether the file was given directly or found in
    a folder. Only when two inputs share a name does the path relative to the folder (or, failing
    that, the absolute path) tell them apart.
    """
    found: dict[Path, str] = {}  # path -> path relative to its input folder
    for raw in inputs:
        p = Path(raw)
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                rel = f.relative_to(p)
                if (
                    f.is_file()
                    and f.suffix.lower() in SUFFIXES
                    and not f.name.startswith("~$")  # Word lock files
                    and not any(part.startswith(".") for part in rel.parts)  # hidden files and folders
                ):
                    found.setdefault(f.resolve(), rel.as_posix())
        elif p.is_file():
            if p.suffix.lower() not in SUFFIXES:
                raise ConfigError(f"unsupported file type (expected .pdf or .docx): {raw}")
            found.setdefault(p.resolve(), p.name)
        else:
            raise ConfigError(f"input not found: {raw}")

    def counts(names) -> dict[str, int]:
        c: dict[str, int] = {}
        for n in names:
            c[n] = c.get(n, 0) + 1
        return c

    by_name = counts(Path(rel).name for rel in found.values())
    by_rel = counts(found.values())
    docs = []
    for path, rel in found.items():
        name = Path(rel).name
        docs.append((path, name if by_name[name] == 1 else rel if by_rel[rel] == 1 else str(path)))
    return sorted(docs, key=lambda d: d[1])


def _print_plan(loaded: list[tuple[LoadedDoc, list[Chunk]]], file_records: list[dict]) -> None:
    out = sys.stdout
    for doc, chunks in loaded:
        out.write(f"{doc.name}: {len(doc.blocks)} blocks, {len(chunks)} chunks\n")
        for page in doc.skipped_pages:
            out.write(f"  skipped {page} (no extractable text)\n")
        for c in chunks:
            locs = list(c.locations)
            shown = "; ".join(locs[:4]) + (f"; ... (+{len(locs) - 4})" if len(locs) > 4 else "")
            out.write(f"  chunk {c.index}: {len(c.text)} chars  [{shown}]\n")
    for rec in file_records:
        if rec["status"] == "failed":
            out.write(f"{rec['file']}: FAILED ({rec['error']})\n")


def _error_message(error: Exception) -> str:
    if isinstance(error, ExtractError):
        return str(error)
    return f"unexpected error: {type(error).__name__}: {error}"


def _extract_all(
    extractor: Extractor, chunks: list[Chunk], concurrency: int, label: Callable[[Chunk], str]
) -> list[tuple[dict | None, Exception | None]]:
    """Run extractor.extract on every chunk, up to ``concurrency`` at a time.

    Returns (reply, error) per chunk, in chunk order, so the rest of the run is deterministic.
    After MAX_UNREACHABLE unreachable errors in a row, chunks not yet started are not sent.
    """
    abort = threading.Event()
    lock = threading.Lock()
    streak = done = 0

    def work(chunk: Chunk) -> tuple[dict | None, Exception | None]:
        nonlocal streak, done
        if abort.is_set():
            return None, ExtractError("not sent: LLM endpoint unreachable")
        try:
            reply, error = extractor.extract(chunk), None
        except Exception as e:  # one bad chunk must not stop the run
            reply, error = None, e
            log.error("%s failed: %s", label(chunk), _error_message(e))
        with lock:
            done += 1
            if isinstance(error, ExtractError) and error.unreachable:
                streak += 1
                if streak >= MAX_UNREACHABLE:
                    abort.set()
            else:
                streak = 0
            if error is None:
                log.info("%s: reply received (%d/%d chunks done)", label(chunk), done, len(chunks))
        return reply, error

    if concurrency <= 1 or len(chunks) <= 1:
        return [work(c) for c in chunks]
    pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="llm")
    try:
        return list(pool.map(work, chunks))
    except BaseException:  # e.g. Ctrl-C: never start (and pay for) the queued chunks
        abort.set()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    finally:
        pool.shutdown(wait=True)


def _load_documents(inputs: list[tuple[Path, str]], chunk_chars: int) -> tuple[list[tuple[LoadedDoc, list[Chunk]]], list[dict]]:
    """Load and chunk each input. A document that can't be read fails alone (E3)."""
    file_records: list[dict] = []
    loaded: list[tuple[LoadedDoc, list[Chunk]]] = []
    for path, name in inputs:
        record = {"file": name, "path": str(path), "status": "ok", "error": None,
                  "chunks": 0, "failed_chunks": 0, "skipped_pages": []}
        file_records.append(record)
        try:
            doc = SUFFIXES[path.suffix.lower()](path, name)
        except LoadError as e:
            log.error("%s: %s", name, e)
            record.update(status="failed", error=str(e))
            continue
        chunks = chunk_blocks(doc, chunk_chars)
        record.update(chunks=len(chunks), skipped_pages=doc.skipped_pages, blocks=len(doc.blocks))
        if not chunks:
            log.error("%s: no extractable text", name)
            record.update(status="failed", error="no extractable text")
        loaded.append((doc, chunks))
    return loaded, file_records


def _extract_documents(extractor: Extractor, loaded: list[tuple[LoadedDoc, list[Chunk]]], cfg: Config,
                       records: dict[str, dict]) -> dict[str, tuple[list[Chunk], list]]:
    """Extract every chunk of every document; redo a document in halves if a reply was cut off.

    Returns, per document name, its final chunks and their (reply, error) results.
    """
    pending = {doc.name: (doc, chunks, cfg.chunk_chars) for doc, chunks in loaded if chunks}
    done: dict[str, tuple[list[Chunk], list]] = {}

    def label_of(chunk: Chunk) -> str:
        return f"{chunk.file} chunk {chunk.index + 1}/{records[chunk.file]['chunks']}"

    for attempt in range(MAX_HALVINGS + 1):
        all_chunks = [c for _, chunks, _ in pending.values() for c in chunks]
        replies = dict(zip(map(id, all_chunks), _extract_all(extractor, all_chunks, cfg.concurrency, label_of)))
        retry = {}
        for name, (doc, chunks, size) in pending.items():
            results = [replies[id(c)] for c in chunks]
            truncated = any(isinstance(e, ExtractError) and e.truncated for _, e in results)
            # Halve what was actually sent: halving the configured limit could leave the
            # document in one identical chunk and pay for the same cut-off reply again.
            size = min(size, max(len(c.text) for c in chunks)) // 2
            if truncated and attempt < MAX_HALVINGS and size >= MIN_CHUNK_CHARS:
                log.warning("%s: a reply was cut off at the output limit; retrying in smaller parts", name)
                retry[name] = (doc, chunk_blocks(doc, size), size)
                records[name]["chunks"] = len(retry[name][1])
            else:
                done[name] = (chunks, results)
        if not retry:
            break
        pending = retry
    return done


def _validate_document(chunks: list[Chunk], results: list, label: Callable[[Chunk], str]
                       ) -> tuple[list[store.Group], list[Claim], list[ChunkFailure]]:
    """Chunk-level validation of one document's replies: (groups, removed claims, failures)."""
    groups: list[store.Group] = []
    removed: list[Claim] = []
    failures: list[ChunkFailure] = []
    for chunk, (raw, error) in zip(chunks, results):
        if error is None:
            try:
                elements, relationships, dropped = validate_chunk(raw, chunk)
            except Exception as e:  # one bad reply must not stop the run
                error = e
                log.error("%s failed: %s", label(chunk), _error_message(e))
        if error is not None:
            failures.append(ChunkFailure(chunk.file, chunk.index, chunk.locations, _error_message(error)))
            continue
        log.info("%s: %d elements, %d relationships, %d removed", label(chunk), len(elements), len(relationships),
                 len(dropped))
        groups.append((elements, relationships))
        removed.extend(dropped)
    return groups, removed, failures


def _update_ledger(ledger: dict, loaded: list[tuple[LoadedDoc, list[Chunk]]],
                   extracted: dict[str, tuple[list[Chunk], list]], records: dict[str, dict]
                   ) -> tuple[int, list[ChunkFailure]]:
    """Replace each imported document's ledger entry. Returns (chunks that succeeded, failures).

    A document re-imported with failures keeps its previous entry: a broken re-import must not
    wipe out content that was imported successfully before.
    """
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ok, all_failures = 0, []
    for doc, _ in loaded:
        if doc.name not in extracted:
            continue
        chunks, results = extracted[doc.name]
        groups, removed, failures = _validate_document(chunks, results, lambda c: f"{c.file} chunk {c.index + 1}")
        rec = records[doc.name]
        previous = ledger["documents"].get(doc.name)
        rec["failed_chunks"] = len(failures)
        ok += len(groups)
        all_failures.extend(failures)
        if failures:
            rec["status"] = "partial" if groups else "failed"
            rec["error"] = None if groups else "all chunks failed"
            if previous:
                log.warning("%s: import had failures; keeping the previous import of this document", doc.name)
                rec["kept_previous_import"] = True
                continue
        if previous and previous.get("path") not in (None, rec["path"]) and previous["sha"] != doc.sha:
            log.warning("%s (%s) replaces the different document of the same name imported from %s",
                        doc.name, rec["path"], previous["path"])
        ledger["documents"][doc.name] = store.document_entry(
            doc.sha, store.snapshot(groups), removed, failures, doc.skipped_pages, now, path=rec["path"])
    return ok, all_failures


def _rebuild(ledger: dict, aliases: dict[str, str]) -> tuple[Model, list[Claim], list[ChunkFailure]]:
    """The model from every document in the ledger, in sorted name order (deterministic, A10)."""
    names = sorted(ledger["documents"])
    entries = [ledger["documents"][n] for n in names]
    groups = [g for e in entries for g in store.entry_groups(e)]
    model = merge(groups, aliases)
    model_removed = validate_model(model, load_rules())

    claims: list[Claim] = [c for els, rels in groups for c in (*els, *rels)]
    for e in entries:
        claims.extend(store.entry_removed(e))
    seen = {id(c) for c in claims}
    claims.extend(c for c in model_removed if id(c) not in seen)
    failures = [f for e in entries for f in store.entry_failures(e)]
    return model, claims, failures


def _setup(args: argparse.Namespace, env: Mapping[str, str]) -> tuple[Config, store.ModelPaths, dict, list]:
    """Config, model location, aliases and inputs. Raises ConfigError (exit 1)."""
    cfg = load_config(env, require_llm=not args.dry_run)
    home = Path(args.home or env.get("ARCHIMPORT_HOME") or store.DEFAULT_HOME)
    paths = store.resolve_model(home, args.name)
    alias_path = args.aliases or (home / "aliases.csv" if (home / "aliases.csv").is_file() else None)
    aliases = load_aliases(alias_path) if alias_path else {}
    inputs = discover([args.input])
    if not args.dry_run and not cfg.model:
        cfg = dataclasses.replace(cfg, model=_server_model(cfg))
    return cfg, paths, aliases, inputs


def _server_model(cfg: Config) -> str:
    """The model to use on a local server when LLM_MODEL isn't set: its only model."""
    try:
        models = llm.list_models(cfg)
    except llm.LLMError as e:
        raise ConfigError(f"LLM_MODEL is not set and the server's models could not be listed: {e}") from None
    if len(models) != 1:
        offered = ", ".join(models) if models else "none"
        raise ConfigError(f"LLM_MODEL is not set and the server offers {len(models)} models ({offered}); "
                          "set LLM_MODEL to one of them")
    log.info("using the server's model %s", models[0])
    return models[0]


def run(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> int:
    started, started_at = time.monotonic(), datetime.now(timezone.utc)
    env = os.environ if env is None else env
    try:
        cfg, paths, aliases, inputs = _setup(args, env)
        ledger = store.load_ledger(paths, args.name or store.DEFAULT_MODEL_NAME)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_CONFIG
    if not inputs:
        log.error("no .pdf or .docx files found in %s", args.input)

    loaded, file_records = _load_documents(inputs, cfg.chunk_chars)
    if args.dry_run:
        print(f"model: {ledger['model_name']} ({paths.xml}; {len(ledger['documents'])} document(s) so far)")
        _print_plan(loaded, file_records)
        if not any(chunks for _, chunks in loaded):
            return EXIT_NOTHING
        return EXIT_PARTIAL if any(r["status"] == "failed" for r in file_records) else EXIT_OK

    paths.home.mkdir(parents=True, exist_ok=True)
    store.guard_external_edit(paths, ledger)
    extractor = Extractor(cfg, paths.cache_dir, use_cache=not args.no_cache)
    records = {r["file"]: r for r in file_records}
    requests_before, fallback_before = llm.stats["requests"], llm.stats["fallback_replies"]

    extracted = _extract_documents(extractor, loaded, cfg, records)
    ok_chunks, new_failures = _update_ledger(ledger, loaded, extracted, records)
    model, claims, failures = _rebuild(ledger, aliases)
    # Failures of a re-import whose previous version was kept aren't in the ledger (E10)
    failures += [f for f in new_failures if records[f.file].get("kept_previous_import")]

    exit_code = _exit_code(ok_chunks, file_records)
    write_model_xml(model, paths.xml, ledger["model_name"])
    write_review_csv(claims, failures, paths.review)
    ledger["model_sha"] = store.file_sha(paths.xml)
    store.save_ledger(paths, ledger)
    run_log = _run_log(cfg, ledger, paths, file_records, model, claims, extractor, exit_code, started, started_at,
                       llm.stats["requests"] - requests_before, llm.stats["fallback_replies"] - fallback_before)
    run_log["failed_chunks"] = [{"file": f.file, "chunk": f.index, "locations": list(f.locations), "error": f.error}
                                for f in new_failures]
    write_run_json(run_log, paths.run_json)
    log.info("wrote %s: %d documents, %d elements, %d relationships (%d failed chunk(s) in this import)",
             paths.xml, len(ledger["documents"]), len(model.elements), len(model.relationships),
             len(new_failures))
    return exit_code


def _exit_code(ok_chunks: int, file_records: list[dict]) -> int:
    if ok_chunks == 0:
        return EXIT_NOTHING
    return EXIT_PARTIAL if any(r["status"] != "ok" for r in file_records) else EXIT_OK


def _run_log(cfg: Config, ledger: dict, paths: store.ModelPaths, file_records: list[dict], model: Model,
             claims: list[Claim], extractor: Extractor, exit_code: int, started: float, started_at: datetime,
             http_requests: int, fallback_replies: int) -> dict:
    counts = {s: sum(1 for c in claims if c.status == s) for s in (KEPT, DOWNGRADED, REMOVED)}
    return {
        "tool_version": __version__,
        "model_name": ledger["model_name"],
        "model_file": str(paths.xml),
        "documents_in_model": sorted(ledger["documents"]),
        "llm_provider": cfg.provider,
        "llm_model": cfg.model,
        "llm_base_url": redact_url(cfg.base_url),
        "prompt_version": PROMPT_VERSION,
        "chunk_chars": cfg.chunk_chars,
        "concurrency": cfg.concurrency,
        "started_at": started_at.isoformat(timespec="seconds"),
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duration_s": round(time.monotonic() - started, 2),
        "exit_code": exit_code,
        "files": file_records,
        "totals": {
            "files": len(file_records),
            "files_failed": sum(1 for r in file_records if r["status"] == "failed"),
            "chunks": sum(r["chunks"] for r in file_records),
            "chunks_failed": sum(r["failed_chunks"] for r in file_records),
            "cache_hits": extractor.cache_hits,
            "llm_calls": extractor.llm_calls,
            "http_requests": http_requests,
            "fallback_replies": fallback_replies,
            "skipped_pages": sum(len(r["skipped_pages"]) for r in file_records),
            "elements": len(model.elements),
            "relationships": len(model.relationships),
            "claims_kept": counts[KEPT],
            "claims_downgraded": counts[DOWNGRADED],
            "claims_removed": counts[REMOVED],
        },
    }


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    return run(args, env)


if __name__ == "__main__":
    sys.exit(main())
