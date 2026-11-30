"""CLI: python -m archimport INPUTS... --out DIR --model-name NAME."""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from . import __version__, llm
from .chunk import chunk_blocks
from .config import ConfigError, load_config, redact_url
from .extract import PROMPT_VERSION, ExtractError, Extractor
from .load_docx import load_docx
from .load_pdf import load_pdf
from .merge import load_aliases, merge
from .records import DOWNGRADED, KEPT, REMOVED, Chunk, ChunkFailure, Claim, LoadedDoc, LoadError
from .validate import load_rules, validate_chunk, validate_model
from .write_review import write_review_csv, write_run_json
from .write_xml import write_model_xml

log = logging.getLogger("archimport")

EXIT_OK, EXIT_CONFIG, EXIT_PARTIAL, EXIT_NOTHING = 0, 1, 2, 3
SUFFIXES = {".pdf": load_pdf, ".docx": load_docx}
# Stop calling the LLM after this many consecutive chunks fail because it is unreachable.
MAX_UNREACHABLE = 3


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="python -m archimport",
        description="Extract a proposed ArchiMate 3.2 model from PDF and Word architecture documents.",
    )
    ap.add_argument("inputs", nargs="+", help="files or folders; folders are scanned for .pdf and .docx")
    ap.add_argument("--out", default="./out", help="output folder (default: ./out)")
    ap.add_argument("--model-name", default="Imported model", help="name written into the exchange file")
    ap.add_argument("--aliases", help='CSV of name aliases: alias,canonical ("CustMaster","Customer MDM")')
    ap.add_argument("--dry-run", action="store_true", help="load and chunk only; print the chunk plan")
    ap.add_argument(
        "--resume",
        action="store_true",
        help="reuse cached replies and only send chunks not yet in the cache (cached replies are "
        "always reused; this flag also prints a resume summary)",
    )
    ap.add_argument("--no-cache", action="store_true", help="ignore cached replies and call the LLM for every chunk")
    ap.add_argument("--version", action="version", version=f"archimport {__version__}")
    return ap.parse_args(argv)


def discover(inputs: list[str]) -> list[tuple[Path, str]]:
    """Return (path, display name) for every input document, sorted by display name."""
    found: dict[Path, str] = {}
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

    # Keep display names unique (two folders may both contain "design.docx")
    counts: dict[str, int] = {}
    for name in found.values():
        counts[name] = counts.get(name, 0) + 1
    docs = [(path, name if counts[name] == 1 else str(path)) for path, name in found.items()]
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


def run(args: argparse.Namespace, env: Mapping[str, str] | None = None) -> int:
    started = time.monotonic()
    started_at = datetime.now(timezone.utc)

    try:
        cfg = load_config(env, require_llm=not args.dry_run)
        aliases = load_aliases(args.aliases) if args.aliases else {}
        inputs = discover(args.inputs)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_CONFIG

    if not inputs:
        log.error("no .pdf or .docx files found in %s", ", ".join(args.inputs))

    # 1-2. Load and chunk
    file_records: list[dict] = []
    loaded: list[tuple[LoadedDoc, list[Chunk]]] = []
    for path, name in inputs:
        loader = SUFFIXES[path.suffix.lower()]
        record = {"file": name, "path": str(path), "status": "ok", "error": None,
                  "chunks": 0, "failed_chunks": 0, "skipped_pages": []}
        file_records.append(record)
        try:
            doc = loader(path, name)
        except LoadError as e:
            log.error("%s: %s", name, e)
            record.update(status="failed", error=str(e))
            continue
        chunks = chunk_blocks(doc, cfg.chunk_chars)
        record.update(chunks=len(chunks), skipped_pages=doc.skipped_pages, blocks=len(doc.blocks))
        if not chunks:
            log.error("%s: no extractable text", name)
            record.update(status="failed", error="no extractable text")
        loaded.append((doc, chunks))

    if args.dry_run:
        _print_plan(loaded, file_records)
        if not any(chunks for _, chunks in loaded):
            return EXIT_NOTHING
        return EXIT_PARTIAL if any(r["status"] == "failed" for r in file_records) else EXIT_OK

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    extractor = Extractor(cfg, out_dir / ".cache", use_cache=not args.no_cache)
    all_chunks = [c for _, chunks in loaded for c in chunks]

    if args.resume:
        cached = sum(1 for c in all_chunks if extractor.cached(c) is not None)
        print(f"resume: {cached} of {len(all_chunks)} chunks cached; {len(all_chunks) - cached} to send")

    # 3 + chunk-level part of 5. Extract and validate each chunk
    rules = load_rules()
    chunk_results: list[tuple[list[Claim], list[Claim]]] = []
    removed: list[Claim] = []
    failures: list[ChunkFailure] = []
    ok_chunks = 0
    records_by_name = {r["file"]: r for r in file_records}
    llm_requests_before = llm.stats["requests"]
    fallback_before = llm.stats["fallback_replies"]

    def label_of(chunk: Chunk) -> str:
        return f"{chunk.file} chunk {chunk.index + 1}/{records_by_name[chunk.file]['chunks']}"

    replies = _extract_all(extractor, all_chunks, cfg.concurrency, label_of)
    for chunk, (raw, error) in zip(all_chunks, replies):
        if error is None:
            try:
                elements, relationships, dropped = validate_chunk(raw, chunk)
            except Exception as e:  # one bad reply must not stop the run
                error = e
                log.error("%s failed: %s", label_of(chunk), _error_message(e))
        if error is not None:
            failures.append(ChunkFailure(chunk.file, chunk.index, chunk.locations, _error_message(error)))
            records_by_name[chunk.file]["failed_chunks"] += 1
            continue
        ok_chunks += 1
        log.info("%s: %d elements, %d relationships, %d removed", label_of(chunk), len(elements), len(relationships), len(dropped))
        chunk_results.append((elements, relationships))
        removed.extend(dropped)

    # 4. Merge, model-level part of 5. Validate
    model = merge(chunk_results, aliases)
    removed.extend(validate_model(model, rules))

    # Review rows in document order: every claim, kept or not
    claims: list[Claim] = []
    for elements, relationships in chunk_results:
        claims.extend(elements)
        claims.extend(relationships)
    kept_ids = {id(c) for c in claims}
    claims.extend(c for c in removed if id(c) not in kept_ids)

    for rec in file_records:
        if rec["status"] == "ok" and rec["failed_chunks"]:
            rec["status"] = "partial" if rec["failed_chunks"] < rec["chunks"] else "failed"
            if rec["status"] == "failed":
                rec["error"] = "all chunks failed"

    if ok_chunks == 0:
        exit_code = EXIT_NOTHING
    elif failures or any(r["status"] != "ok" for r in file_records):
        exit_code = EXIT_PARTIAL
    else:
        exit_code = EXIT_OK

    # 6. Write
    write_model_xml(model, out_dir / "model.xml", args.model_name)
    write_review_csv(claims, failures, out_dir / "review.csv")
    counts = {s: sum(1 for c in claims if c.status == s) for s in (KEPT, DOWNGRADED, REMOVED)}
    run_log = {
        "tool_version": __version__,
        "model_name": args.model_name,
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
            "chunks": len(all_chunks),
            "chunks_ok": ok_chunks,
            "chunks_failed": len(failures),
            "cache_hits": extractor.cache_hits,
            "llm_calls": extractor.llm_calls,
            "http_requests": llm.stats["requests"] - llm_requests_before,
            "fallback_replies": llm.stats["fallback_replies"] - fallback_before,
            "skipped_pages": sum(len(r["skipped_pages"]) for r in file_records),
            "elements": len(model.elements),
            "relationships": len(model.relationships),
            "claims_kept": counts[KEPT],
            "claims_downgraded": counts[DOWNGRADED],
            "claims_removed": counts[REMOVED],
        },
        "failed_chunks": [
            {"file": f.file, "chunk": f.index, "locations": list(f.locations), "error": f.error} for f in failures
        ],
    }
    write_run_json(run_log, out_dir / "run.json")

    log.info(
        "wrote %s: %d elements, %d relationships (%d claims kept, %d downgraded, %d removed; %d chunk(s) failed)",
        out_dir, len(model.elements), len(model.relationships),
        counts[KEPT], counts[DOWNGRADED], counts[REMOVED], len(failures),
    )
    return exit_code


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    return run(args, env)


if __name__ == "__main__":
    sys.exit(main())
