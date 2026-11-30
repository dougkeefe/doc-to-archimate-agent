# Technical Standards — archimport

Standards for **archimport** (document-to-ArchiMate import CLI). Generated 2026-11-29 from comprehensive codebase analysis.

**Analysis Summary**
- Files analyzed: 13 modules in `archimport/` (1,698 lines), `tools/build_relationships_csv.py`, 15 test modules in `tests/` (128 tests), `docs/spec.md`
- Patterns detected: one-job-per-module pipeline, leaf `records.py` data layer, single network module, two-pass validation, deterministic IDs and byte-stable output, boundary-only broad exception handling
- Violations found: 3 functions over 50 lines, 2 cross-step imports (`load_docx → load_pdf`, `merge → config`), 1 duplicated helper (`_WS`)
- Gaps identified: 7 (no linter/formatter, no type checker, no CI, no coverage measurement, no Technical.md-enforced function-length tooling, live-model acceptance untested, docx XML parser hardening not assessed)

The source of truth for behaviour is `docs/spec.md`; `docs/implementation-plan.md` records how and why the code departs from it. A rule here never overrides the spec — if they conflict, fix the rule.

Tags: `[observed N/M]` = convention followed by N of M relevant sites (exceptions listed; flag only NEW violations). `[recommended]` = not yet in the codebase; surface as a suggestion, never as a hard violation.

---

## 1. Architecture

### 1.1 Pipeline shape

The tool is a linear pipeline. Each step is one module with one job; `archimport/__main__.py` is the only orchestrator.

```
discover → load_pdf / load_docx → chunk → extract (→ llm) → validate_chunk
        → merge → validate_model → write_xml + write_review
```

| Module | Job | May import (package-internal) |
|---|---|---|
| `records.py` | Dataclasses, allowed ArchiMate types, status constants, `LoadError` | nothing |
| `config.py` | Env vars → `Config`, `ConfigError`, `redact_url` | nothing |
| `load_pdf.py` | pdfplumber → `Block`s | `records` |
| `load_docx.py` | python-docx → `Block`s | `records` (+ `load_pdf.table_rows_to_text`, see 1.3) |
| `chunk.py` | `Block`s → `Chunk`s under `CHUNK_CHARS` | `records` |
| `store.py` | model paths and name resolution, claims ledger, Archi-edit backups | `config`, `records` |
| `llm.py` | `chat(messages, cfg) -> str` over urllib (Anthropic Messages or OpenAI chat) | `config` |
| `extract.py` | prompt, parse, shape-check, retry, cache | `llm`, `config`, `records` |
| `validate.py` | spec validation rules (both passes) | `records` |
| `merge.py` | normalize, aliases, dedupe, IDs | `records` (+ `config.ConfigError`, see 1.3) |
| `write_xml.py` | exchange-format XML | `records` |
| `write_review.py` | `review.csv`, `run.json` | `records` |
| `__main__.py` | CLI, wiring, exit codes | everything |

**A1. `archimport/records.py` imports nothing from `archimport`.** It is the leaf every step depends on; any import from it back into the package creates a cycle. `[observed 1/1]`

**A2. Only `archimport/llm.py` performs network I/O.** No other module may import `urllib.request`, `http.client`, `socket`, or a third-party HTTP client. Everything model-related goes through `llm.chat`; supporting a different provider API means changing this one file (spec, "Project layout"). `[observed 1/13 — llm.py is the only importer]`

**A3. Step modules never import `archimport.__main__`, and never import a *later* pipeline step.** Example: `validate.py` must not import `write_xml.py`; `extract.py` must not import `merge.py`. Wiring belongs in `run()` in `archimport/__main__.py`. `[observed 13/13]`

**A4. `extract.Extractor` receives the chat function by injection** (`chat: Callable[[list[dict], Config], str] = llm.chat`). New code that needs the model must accept a callable the same way so tests can pass `ScriptedChat` (see `tests/test_extract.py`) instead of patching modules. `[observed 1/1]`

**A5. Third-party parsers are imported lazily inside the loader function** (`import pdfplumber` in `load_pdf()`, `import docx` in `load_docx()`), so `--help`, `--version` and configuration errors (exit 1) work without them installed. `[observed 2/2 loaders]`

**A6. Package data is located relative to the module:** `PROMPT_PATH = Path(__file__).parent / "prompts" / ...` (`extract.py:21`), `RULES_PATH = Path(__file__).parent / "rules" / ...` (`validate.py:31`). Never resolve data files relative to the CWD. `[observed 2/2]`

**A7. Runtime dependencies are exactly `pdfplumber` and `python-docx`** (`requirements.txt`, `pyproject.toml [project].dependencies`). Everything else must be stdlib. Test-only tools (`pytest`, `lxml`) belong in `requirements-dev.txt` and must never be imported from `archimport/`. Adding a runtime dependency is a spec change (spec, "Stack"). `[observed 2/2 manifests]`

### 1.2 Pipeline invariants

**A8. Validation is two-pass; put each new rule in the right pass.**
- Needs the chunk text or chunk-local refs (`e1`) → `validate_chunk()` in `archimport/validate.py`.
- Needs merged, typed endpoints → `validate_model()`.
Rules in the wrong pass either can't see the data they need or run before merge collapses duplicates. `[observed 9/9 spec rules + self_relationship_after_merge]`

**A9. No claim is ever dropped silently.** Any code path that discards an element or relationship must set `claim.status = REMOVED`, append a snake_case reason to `claim.reasons`, and return the claim in a `removed` list so it reaches `review.csv`. Downgrades set `DOWNGRADED`. Chunk-level failures become `ChunkFailure` rows (`status=chunk_failed`). (Spec: "never silently discarded".) `[observed 12/12 drop sites in validate.py]`

**A10. Output is deterministic.** For identical inputs, the model file must be byte-identical across runs **and across import orders**:
- The model is always rebuilt from every ledger document in sorted display-name order (`__main__._rebuild`), never patched incrementally. Guarded by `tests/test_e2e.py::test_import_order_does_not_change_the_model`.
- IDs only from `merge.element_id(type, norm)` / `merge.relationship_id(type, src_id, tgt_id)` (sha256, `id-` + 12 hex).
- Elements and relationships written sorted by ID (`write_xml.build_tree`).
- Documents processed in sorted display-name order (`__main__.discover`).
- With `LLM_CONCURRENCY` > 1, replies are collected and validated in chunk order (`__main__._extract_all`), never in completion order. Guarded by `tests/test_e2e.py::test_concurrency_gives_identical_output`.
- No timestamps, run IDs, or absolute paths in the model file — those go in `run.json` / the ledger only.
- Merge "first wins" policies depend on that order; never iterate a `set` to choose a winner.
Guarded by `tests/test_e2e.py::test_rerun_is_identical_and_uses_cache` and `tests/test_write_xml.py::test_output_is_byte_identical_for_the_same_model`. `[observed]`

**A11. Every LLM-visible change bumps the prompt version.** Edits to the system prompt, the user-message layout in `extract.build_messages`, or the allowed-type lists require a new `archimport/prompts/extract_vN.txt` and `PROMPT_VERSION = "extract_vN"`. The cache key (`extract.cache_key`) includes `PROMPT_VERSION`; forgetting the bump silently reuses replies produced under the old prompt. `[observed — v1 only]`

**A12. Only shape-valid replies are cached** (`Extractor._store` is called after `parse_reply` succeeds), and cache reads re-run `check_shape`. Never cache an error, a retry prompt, or a partially valid reply. `[observed 1/1]`

**A13. Exit codes live only in `archimport/__main__.py`** as `EXIT_OK, EXIT_CONFIG, EXIT_PARTIAL, EXIT_NOTHING = 0, 1, 2, 3`. Step modules raise exceptions; they never call `sys.exit`. `[observed 13/13]`

**A14. Outputs are still written when a run partially fails.** The model file, review CSV, ledger and `run.json` are written for exit codes 0, 2 and 3 so the reviewer can see what happened; only `--dry-run` and exit 1 write nothing. `[observed]`

**A15. The ledger stores claims from before the merge.** `store.document_entry` must receive `store.snapshot(groups)` taken right after `validate_chunk`: `merge._absorb` sets `model_id` and appends `property_conflict:*` reasons, which would otherwise pile up on every rebuild. A document re-imported with failures keeps its previous entry (`__main__._update_ledger`). Guarded by `tests/test_store.py::test_snapshot_is_independent_of_later_merging` and `tests/test_e2e.py::test_failed_reimport_keeps_the_previous_import`.

### 1.3 Known architecture exceptions

- `archimport/load_docx.py` imports `table_rows_to_text` from `load_pdf.py`. Acceptable (shared rendering keeps table output identical across formats), but if a third loader appears, move it to a shared helper module.
- `archimport/merge.py` imports `ConfigError` from `config.py` to report a bad `--aliases` file as exit 1. Acceptable; do not add further `config` imports to step modules.
- `run()` in `archimport/__main__.py` is 153 lines (see N6).

---

## 2. Naming & Style

No linter or formatter is configured (no ruff/black/flake8/mypy config in `pyproject.toml`), so these rules are enforced by review only. See Gaps.

**N1. Every module starts with a docstring, then `from __future__ import annotations`.** `[observed 12/13]` Known exception: `archimport/__init__.py` (no annotations).

**N2. Python 3.11 compatibility.** No 3.12+ syntax (`type X = ...`, PEP 695 generics `def f[T]()`, f-string nesting with the same quote type). The dev venv is pinned with `uv venv --python 3.11`. `[observed]`

**N3. Every function has a return annotation; parameters are annotated except obvious callbacks.** Use `X | None`, not `Optional[X]`; built-in generics (`list[str]`, `dict[str, str]`). `[observed 73/78 functions]` Known exceptions: nested closures `flush()`/`path_str()` in `load_docx._blocks`, `keep()` in `load_pdf._outside`, `responder()` helpers in tests.

**N4. Constants.** Public, cross-module constants are `UPPER_SNAKE` (`PROMPT_VERSION`, `EXCERPT_MAX`, `ELEMENT_TYPES`, `MAX_UNREACHABLE`). Module-private constants and compiled regexes are `_UPPER_SNAKE` (`_WS`, `_FENCE`, `_HEADING`, `_W`, `_MAX_STYLE_DEPTH`). No unexplained numeric literals in logic: `300` is `EXCERPT_MAX`, `0.5` is `DOWNGRADE_CONFIDENCE_CAP`. `[observed 26/26]`

**N5. Records are dataclasses in `archimport/records.py`; immutable ones are frozen** (`Block`, `Chunk`, `Config` in `config.py`). Mutable records (`Claim`, `Element`, `Relationship`) are mutated only by `validate.py` and `merge.py`. Don't pass raw dicts between steps except the LLM reply (`dict` from `parse_reply`). `[observed]`

**N6. Functions stay under 50 lines.** `[observed 85/88]` Known exceptions: `validate._build_claim` (62), `validate.validate_chunk` (53). Don't grow these further; extract helpers when touching them.

**N7. Reason codes are snake_case string literals matching the spec's validation table**: `type_not_allowed`, `no_provenance`, `excerpt_not_found`, `location_corrected`, `no_rationale`, `dangling_relationship`, `relationship_not_permitted`. Extensions beyond the spec — `confidence_clamped`, `property_conflict:<key>`, `self_relationship_after_merge` — must be documented in `docs/implementation-plan.md` when added. `[observed 10/10]`

**N8. Location strings use exactly these formats** (they are user-visible in `source`, `review.csv`, and the prompt):
- PDF text: `page N`; PDF table: `page N, table K` (K numbered across the whole document)
- Word text: heading path joined with ` > ` (`3 Application Architecture > 3.2 Events`); before any heading: `(preamble)` (`load_docx.PREAMBLE`)
- Word table: `table K`
- Provenance source: `<display name>#<location>`, merged sources joined with `;`
`[observed]`

**N9. ArchiMate type names are the exact XSD names** (PascalCase, e.g. `ApplicationComponent`, `Flow`) and come only from `records.ELEMENT_TYPES` / `records.RELATIONSHIP_TYPES`. Never hard-code a type list elsewhere. `[observed]`

**N10. Text file I/O always passes an explicit encoding:** `encoding="utf-8"` (user-supplied alias CSVs use `"utf-8-sig"` to strip Excel BOMs); CSV files are opened with `newline=""`. `[observed 8/8]`

**N11. One whitespace-normalizer per purpose.** `_WS = re.compile(r"\s+")` is currently duplicated in `merge.py:14` and `validate.py:47`. Don't add a third copy; new code should import from one place. `[observed duplication — known exception]`

---

## 3. Error Handling & Logging

### 3.1 Exception taxonomy

| Exception | Defined in | Raised when | Caught in | Outcome |
|---|---|---|---|---|
| `ConfigError` | `config.py` | bad/missing env var, bad input path, bad `--aliases` | `__main__.run` | exit 1, message on stderr |
| `LoadError` | `records.py` | unreadable/unparseable document | `__main__.run` load loop | file `status=failed`, run continues |
| `LLMError(unreachable=)` | `llm.py` | HTTP/transport failure, redirect, bad response | `Extractor._call` → `ExtractError` | chunk failure |
| `ShapeError(ValueError)` | `extract.py` | reply not JSON / wrong shape | `Extractor.extract` | one retry, then `ExtractError` |
| `ExtractError(unreachable=)` | `extract.py` | no usable reply after retry | `__main__.run` chunk loop | `ChunkFailure`, run continues |

**E1. New failure modes reuse this taxonomy.** Don't introduce a new exception type unless it needs a distinct outcome; map it onto the table above. `[observed 5/5 types]`

**E2. `except Exception` is allowed only at isolation boundaries**, each with a comment saying what it isolates:
- `load_pdf.py:73` and `load_docx.py:71,76` — third-party parser errors → `LoadError` (one bad document fails alone)
- `__main__.py:169` — per-chunk loop (one bad chunk or reply fails alone)
Anywhere else, catch the specific exceptions. Never use bare `except:` (it swallows `KeyboardInterrupt`). `[observed 4/4]`

**E3. "One failing document doesn't stop the others" is enforced at the loader.** Any parsing work on document content (iterating paragraphs, tables, styles) must run inside the loader's `try` that converts to `LoadError`. `load_docx._blocks` exists for this. Regression: `tests/test_review_fixes.py::test_malformed_table_fails_only_that_document`. `[observed]`

**E4. Chain exceptions on purpose:** `raise LoadError(...) from e` when the cause helps debugging (loaders); `raise ... from None` for user-facing config/LLM errors so the CLI prints one clean line. `[observed]`

**E5. LLM retry policy is fixed in `llm._send` / `llm.chat`:** up to `MAX_RETRIES` (4) retries on 429 / 5xx (incl. 529), waiting for `Retry-After` (capped at `MAX_RETRY_WAIT_S`) or backing off exponentially; one retry on transport errors; no retry on other 4xx. A streamed reply that ends in a transient `error` event (`overloaded_error`, `api_error`, `rate_limit_error`, `server_error`) is sent again with the same `MAX_RETRIES` budget (`llm._retry_stream`). A cut-off reply (`truncated`) is not retried here: `__main__._extract_documents` halves the document's actual size and re-chunks it. An optional parameter a server rejects with a 400 (`response_format`, `temperature`, Anthropic `fallbacks`) is dropped and remembered per (base URL, model) in `_UNSUPPORTED`. Timeouts raise `LLMError(unreachable=False)`; connection failures `unreachable=True`. After `MAX_UNREACHABLE` (3) consecutive unreachable chunks, `run()` stops sending and records the rest as `not sent: LLM endpoint unreachable`. Don't add retries elsewhere — they multiply. `[observed]`

**E6. Validate untrusted numbers for finiteness.** Any number from env vars or LLM replies must pass `math.isfinite` (see `config._parse_number`, `extract._is_number`); NaN passes every `<`/`>` comparison and huge ints overflow `float()`. `[observed 2/2]`

### 3.2 Logging and output

**E7. Modules log through `log = logging.getLogger(__name__)`.** `[observed 3/4]` Known exception: `__main__.py` uses `logging.getLogger("archimport")` (as `__main__`'s name would be `__main__`). Only `main()` configures logging (`basicConfig` to stderr).

**E8. Log levels:** `info` = progress (per-chunk counts, final summary); `warning` = degraded but continuing (skipped page, retry, JSON-mode fallback); `error` = a document or chunk failed. `[observed]`

**E9. `print` is reserved for CLI output** in `__main__.py`: the `--dry-run` plan on stdout, configuration errors on stderr. Step modules never print. `[observed 2/2 prints, both in __main__.py]`

**E10. Every failure is recorded in three places:** a log line, `run.json` (`files[].status/error`, `failed_chunks[]`), and `review.csv` (`chunk_failed` rows) when chunk-level. A failure visible only in logs is a bug. `[observed]`

---

## 4. Testing

**T1. Layout:** tests live in `tests/`, one file per module, `tests/test_<module>.py` (e.g. `test_validate.py`, `test_write_xml.py`), plus `test_e2e.py` (CLI end to end), `test_review_fixes.py` (regressions from review) and `test_live.py` (opt-in). `[observed 13/13 modules have a test file or e2e coverage]`

**T2. Run with `.venv/bin/python -m pytest -q`** (Python 3.11 venv). `pyproject.toml` sets `pythonpath = ["."]`, `testpaths = ["tests"]` and `addopts = "-m 'not live'"`. Current baseline: 209 passed, 1 deselected.

**T3. The default suite never touches the network or a real model.** Use `tests/fakes.py::FakeLLM` (an in-process fake server for both the OpenAI chat and Anthropic Messages APIs) for HTTP-level tests, or inject a `ScriptedChat` callable into `Extractor` for extraction logic. Tests that need a real server are marked `@pytest.mark.live` and skip without `LLM_BASE_URL`/`LLM_MODEL`. `[observed]`

**T4. No real sleeping.** The autouse fixture `sleeps` in `tests/conftest.py` replaces `archimport.llm._sleep` (recording the waits), clears `llm._UNSUPPORTED` and resets `llm._warned_temperature`. New module-level state must be reset there too. `[observed]`

**T5. Every validation rule has a unit test in `tests/test_validate.py`** that asserts the exact `status` and `reasons` list. Adding a rule or reason code requires a test asserting it. `[observed 10/10 reason codes]`

**T6. XML output is always schema-checked.** Tests that produce `model.xml` validate it with `lxml` against `tests/xsd/archimate3_Model.xsd` (vendored; `xs:import` rewritten to local `xml.xsd`, see `tests/xsd/README.md`). `[observed: test_e2e.py, test_write_xml.py, test_live.py]`

**T7. Every bug fix ships with a regression test** that fails without the fix. Pattern: `tests/test_review_fixes.py` (e.g. the redirect test was verified to fail when the `_NoRedirect` opener is removed). `[observed 11/11 review fixes]`

**T8. Fixtures:** sample documents in `tests/samples/` are generated by `python tests/make_fixtures.py` (hand-written PDF, python-docx .docx). `tests/test_e2e.py` depends on their exact text and on `fakes.DOCX_REPLY`/`PDF_REPLY`; change them together. Real approved documents may be added alongside but must not replace these two. Tests write only to `tmp_path`, never into `tests/samples/`. `[observed]`

**T9. Test the contract, not the implementation.** E2E assertions check spec acceptance criteria directly: every element has `status/basis/confidence/source`; every `extracted` excerpt appears verbatim in the source text; rerun makes 0 LLM calls; the API key appears in no output file (`test_api_key_not_written`). Keep one test per acceptance criterion in `docs/spec.md`. `[observed 11/12 criteria]` Known gap: "imports into Archi with properties intact" is manual.

---

## 5. Security & Domain Rules

### 5.1 Secrets and endpoints

**S1. The API key lives only in `Config.api_key`** (`field(repr=False)`, custom `__repr__` masks it) and is used only in `llm.py` to build the request headers (`Authorization: Bearer` for OpenAI-style APIs, `x-api-key` for Anthropic). Hosted keys are never sent to a base URL inferred as `openai-compatible`. It must never appear in a log message, exception message, `run.json`, `review.csv`, `model.xml`, or a cache file. Guarded by `tests/test_config.py::test_api_key_never_in_repr` and `tests/test_e2e.py::test_api_key_not_written`. `[observed]`

**S2. Never follow HTTP redirects to the LLM endpoint.** `llm._opener` uses `_NoRedirect`; urllib's default handler would resend the API key (`Authorization` or `x-api-key`) to the redirect target. A 3xx becomes an `LLMError` telling the user to fix `LLM_BASE_URL`. Don't replace `_opener.open` with `urllib.request.urlopen`. `[observed]`

**S3. Any URL that is logged or written passes through `config.redact_url`** (drops `user:pass@` and query strings). Applies to `run.json` `llm_base_url` and every `LLMError` message. `[observed 3/3]`

**S4. The only remote service contacted is `LLM_BASE_URL`** (spec non-goal). No telemetry, no schema downloads at runtime (`relationships.csv` and the XSD are fetched manually and committed), no fetching of URLs found in documents or replies. `[observed]`

### 5.2 Untrusted input

Both the documents and the model's replies are untrusted. A document can contain text written to steer the model (prompt injection); the defence is that model output is treated as *claims to verify*, never as instructions.

**S5. LLM output is data.** It passes `extract.check_shape` and then `validate.validate_chunk` before use. It is never passed to `eval`/`exec`/`subprocess`, used as a filesystem path, used as a URL, or used to choose which code runs. Its only effects are claims in the model, which are all `status=proposed`. `[observed]`

**S6. Excerpts are verified, not trusted.** `basis=extracted` survives only if the excerpt is found verbatim (after whitespace/quote folding) in the chunk text; otherwise the claim is downgraded to `inferred` with confidence ≤ `DOWNGRADE_CONFIDENCE_CAP`. Truncation to `EXCERPT_MAX` is a plain cut so the excerpt stays verbatim. `[observed]`

**S7. Sanitize text crossing into output formats.** Reply strings with lone surrogates are replaced in `parse_reply` (they can't be encoded to UTF-8); XML-illegal control characters are stripped by `write_xml._clean`. XML is built only with `xml.etree.ElementTree` (automatic escaping) — never by string concatenation or f-strings. CSV is written only via `csv.DictWriter`. `[observed]`

**S8. Bound loops over document structure.** Document-controlled recursion/iteration must have a limit: style inheritance is capped by `_MAX_STYLE_DEPTH` (circular `basedOn` chains hung the loader before). Apply the same to any future walk over document-defined graphs. `[observed 1/1]`

**S9. Cache and ledger writes are atomic** (`store.save_ledger` uses the same pattern): write `<key>.<pid>.<thread id>.tmp` (unique, since chunks may be stored in parallel) then `os.replace` (`Extractor._store`). Cache files live under `<out>/.cache/` and contain replies only — no config, no key. `[observed]`

### 5.3 ArchiMate domain rules

**D1. Allowed types come only from `records.py`.** Adding a type is a spec change: update `ELEMENT_TYPES`/`RELATIONSHIP_TYPES`, regenerate `relationships.csv`, bump `PROMPT_VERSION` (A11), update `tests/test_relationships_csv.py`. `[observed]`

**D2. `archimport/rules/relationships.csv` is generated, never hand-edited.** Regenerate with `python tools/build_relationships_csv.py <relationships.xml> --archi-ref <commit>`; the header records the Archi commit (currently `9826e95b764aa1072ddb54b0e5b36835ec5a9bef`, ArchiMate 3.2). Association is permitted between any two elements in code (`validate.is_permitted`), not via the CSV. `[observed]`

**D3. Exchange-file structure follows the XSD sequence:** model `name` → `elements` → `relationships` → `propertyDefinitions`; each concept `name` → `documentation` → `properties`. Every `properties` block is non-empty (it always holds `status`). Property definition IDs are `pd-<name>` for provenance props and `pd-x-<slug>-<hash6>` for document-supplied ones; document properties named like a provenance prop are renamed `"<key> (document)"`. `[observed]`

**D4. Every element and relationship in `model.xml` carries `status=proposed`, `basis`, `confidence` (2 dp), `source`, `excerpt`, and `rationale` iff `basis=inferred`.** (Spec acceptance criterion.) `[observed]`

**D5. Merge policy** (`merge._absorb`): display name = first occurrence; `basis` = `extracted` if any source extracted, and then `excerpt` comes from the first *extracted* claim (so every extracted excerpt is verifiable); `confidence` = max; `documentation` = first non-empty; `properties` = first value wins, conflicts recorded as `property_conflict:<key>`. Changing any of these changes output for existing users — document it in `docs/implementation-plan.md`. `[observed]`

---

## Gaps vs Best Practices

| Area | Current State | Recommended | Priority |
|---|---|---|---|
| Linting / formatting | None configured; style enforced only by review | Add `ruff` (lint + format) config in `pyproject.toml` as a dev dependency; then drop overlapping style rules from §2 | Medium |
| Type checking | Annotations present (73/78 functions) but unchecked | Add `mypy --strict archimport` (or pyright) in dev deps | Medium |
| CI | No `.github/workflows/`; tests run only locally | GitHub Actions running `pytest` on Python 3.11 and latest | High |
| Function length | `__main__.run` 153 lines, `_build_claim` 62, `validate_chunk` 53 | Split `run()` into load / extract / write phases | Low |
| Coverage | No coverage measurement | Add `pytest-cov` (dev) and track per-module coverage | Low |
| Live-model acceptance | `tests/test_live.py` exists but never run; samples are synthetic | Run `pytest -m live` against the chosen local model with real approved documents (spec open questions) | High |
| Word XML parsing | python-docx/lxml parser settings for entity expansion not assessed | Verify behaviour on a docx containing DTD/entity payloads before accepting external documents | Medium |

---

## Appendix: File Reference

| File | Why it matters |
|---|---|
| `docs/spec.md` | Requirements; validation table; acceptance criteria |
| `docs/implementation-plan.md` | Decisions and departures from the spec |
| `archimport/__main__.py` | Orchestration, exit codes, `run.json` assembly |
| `archimport/records.py` | Shared dataclasses, allowed types, statuses |
| `archimport/config.py` | Env parsing, `ConfigError`, `redact_url` |
| `archimport/llm.py` | Only network code; retry and redirect policy |
| `archimport/extract.py` | Prompt, reply parsing, cache key, retry-once |
| `archimport/validate.py` | Both validation passes, relationship rules loader |
| `archimport/merge.py` | Normalization, aliases, IDs, merge policy |
| `archimport/write_xml.py` | Exchange-format writer |
| `archimport/prompts/extract_v1.txt` | Versioned system prompt |
| `archimport/rules/relationships.csv` | Generated permitted-triple table |
| `tools/build_relationships_csv.py` | Generator for the table |
| `tests/fakes.py` | Fake LLM server and scripted sample replies |
| `tests/xsd/archimate3_Model.xsd` | Vendored schema used in tests |

*Generated by candid-init. Run `/candid-validate-standards` to check rule quality.*
