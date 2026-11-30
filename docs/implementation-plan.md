# Implementation plan: `archimport` (Document-to-ArchiMate Import Agent)

## Context

`docs/spec.md` (Nov 29, 2026) specifies a local CLI that reads text PDFs and `.docx` architecture documents, uses an OpenAI-compatible LLM to extract ArchiMate 3.2 elements and relationships, and writes `model.xml` (Open Group exchange format), `review.csv`, and `run.json`. Every claim is `proposed` and carries provenance. The repo is greenfield: there's an initial commit with `.gitkeep`, and `docs/spec.md` is still untracked. This plan builds the minimal version up to the spec's acceptance criteria.

Decisions confirmed with the user:
- **Cache is always on.** Successful LLM replies are always reused, so a rerun makes no calls. Failed chunks are never cached, so every run retries them. `--resume` stays for spec compliance: it behaves the same as a default run and also prints a resume summary (cached vs to-send). Add `--no-cache` to force fresh calls.
- **Test fixtures are synthetic for now.** Generate small `.docx`/PDF fixtures and use a fake LLM server. The user will add real approved documents to `tests/samples/` later for acceptance.
- **`relationships.csv` is generated from Archi's `relationships.xml`** (MIT) by a one-off script. Both the script and the CSV are committed.

## Environment / tooling

- The machine has Python 3.14 and `uv`. Target `requires-python >=3.11` and develop with `uv venv --python 3.11` so the minimum version is tested.
- `requirements.txt` lists only `pdfplumber` and `python-docx`. `requirements-dev.txt` adds `pytest` and `lxml` (for XSD validation).
- Add a minimal `pyproject.toml` (metadata and pytest config only, no build-system extras) so `python -m archimport` works from the repo root.
- Commit `docs/spec.md` with the first change.

## Layout (follows the spec, plus a few support files)

```
archimport/
  __init__.py
  __main__.py  config.py  records.py  load_pdf.py  load_docx.py  chunk.py
  llm.py  extract.py  validate.py  merge.py  write_xml.py  write_review.py
  rules/relationships.csv
  prompts/extract_v1.txt
tools/build_relationships_csv.py     # one-off: Archi relationships.xml -> CSV
tests/
  xsd/                              # vendored Open Group archimate3_Model.xsd (+ imports)
  samples/                          # synthetic fixtures now; real docs later
  fakes.py                          # in-process fake OpenAI-compatible HTTP server
  make_fixtures.py                  # regenerates synthetic fixtures
  test_*.py
requirements.txt  requirements-dev.txt  pyproject.toml  README.md
```

`records.py` (not in the spec's list; named to avoid shadowing the stdlib `types` module) holds plain dataclasses: `Block(text, location, kind)`, `Chunk(index, text, locations, file, file_sha)`, `Claim` (element or relationship plus provenance, confidence, status, reasons), and the merged `Element`, `Relationship` and `Model`.

## Module-by-module

1. **`config.py`**: `load_config(env=os.environ) -> Config` (frozen dataclass). Requires `LLM_BASE_URL` and `LLM_MODEL`. Parses the optional variables with the spec defaults (`LLM_TEMPERATURE=0`, `LLM_TIMEOUT_S=120`, `LLM_JSON_MODE=true`, `CHUNK_CHARS=12000`). Raises `ConfigError` with a clear message. `__repr__` masks `api_key`. `--dry-run` does not require the LLM variables, because no calls are made.

2. **`load_pdf.py`**: for each page, `page.extract_tables()` yields one block per table: rows joined with ` | `, location `page N, table K`. Table K is numbered across the whole document so the label is unique. Page text comes from `extract_text()` with table regions removed via `page.filter(...)` on the table bboxes, so table text isn't duplicated. Location is `page N`. A page with no text and no tables is added to the `skipped_pages` list and reported in `run.json`. Unreadable or encrypted files raise `LoadError`.

3. **`load_docx.py`**: walk `document.element.body` in order so paragraphs and tables interleave correctly. Detect headings from the style name `Heading N` (plus `Title`) and keep a heading stack. Location is the heading path joined with ` > `, using the heading text as written (e.g. `3 Application Architecture > 3.2 Events`). Paragraphs under the same path are grouped into one block. Tables become pipe-row blocks with location `table K`; the heading path is kept as context in the block text but not in the location, to match the spec. Text before the first heading gets location `(preamble)`.

4. **`chunk.py`**: `chunk_blocks(blocks, max_chars) -> list[Chunk]` packs blocks greedily in order. A block over the limit is split on paragraph and then line boundaries, falling back to a hard cut, and each piece keeps the block's location. Chunk text puts each block under a `[location]` header so the model can cite locations.

5. **`llm.py`**: the single function `chat(messages, cfg) -> str`. It POSTs `{base}/chat/completions` with `urllib.request`, sends a bearer token only if a key is set, and adds `response_format: {"type":"json_object"}` when JSON mode is on. If the server returns 400 and the body mentions `response_format`, it retries once without that field and remembers the choice for the rest of the run. It retries once with backoff on 429, 5xx, and timeouts. It raises `LLMError`, and its messages never include the key.

6. **`extract.py`**:
   - `PROMPT_VERSION = "extract_v1"`. The system prompt is read from `prompts/extract_v1.txt` and states the spec's rules. The user message holds the allowed element and relationship types, the chunk's location list, and the chunk text.
   - Cache directory `<out>/.cache/`, key `sha256(file_sha | chunk_text | model | prompt_version)`. Only replies that parse and match the shape are stored. A fresh run reads the cache unless `--no-cache` is set.
   - Parse the reply: strip code fences, `json.loads`, then check the shape by hand (required keys and types, no jsonschema dependency). If parsing fails, send one retry with the parser or shape error appended as a user message. If that also fails, the chunk is marked failed and recorded in `run.json` and in `review.csv` as a chunk-level row.

7. **`validate.py`**: two passes, because some rules need the chunk text and others need merged, typed endpoints.
   - `validate_chunk(raw, chunk) -> (elements, relationships, review_rows)` applies these rules: allowed type (`type_not_allowed`), provenance present (`no_provenance`), excerpt found after normalizing whitespace and quotes (otherwise `inferred`, confidence capped at 0.5, `excerpt_not_found`), known location (`location_corrected`), inferred has rationale (`no_rationale`), confidence clamped, and endpoints exist within the chunk's `ref`s (`dangling_relationship`).
     - Rule order: run `excerpt_not_found` before `no_rationale`. When a downgrade turns a claim into `inferred`, fill in a system rationale ("excerpt not found verbatim in source") so the claim is downgraded, not removed. Without this, every downgrade would lead straight to removal.
   - `validate_model(model, rel_rules)` applies permitted relationship (`relationship_not_permitted`) to the merged, typed triples. Association is always allowed. Removing an element is the only way a relationship can lose an endpoint at this stage; if that happens, the relationship gets `dangling_relationship`.
   - The relationship table is loaded from `rules/relationships.csv` (`source_type,relationship,target_type`).

8. **`merge.py`**:
   - `normalize(name)`: NFKC, casefold, punctuation removed, whitespace collapsed.
   - The alias CSV (`alias,canonical`) is normalized on both sides and applied after `normalize`.
   - Elements merge on `(type, norm_name)`. Chunk-local refs (`e1`) are rewritten to global keys before relationships merge on `(type, src_key, tgt_key)`.
   - Merge policy:
     - Display name is the first occurrence's name.
     - `basis` is `extracted` if any source was extracted.
     - `confidence` is the highest across sources.
     - `documentation` is the first non-empty value.
     - `properties`: first value wins, and conflicts are noted in the review file.
     - `source` is all `file#location` values, deduplicated in first-seen order and joined with `;`.
     - `excerpt` and `rationale` come from the first source.
   - Documents are processed in sorted path order, so "first" is deterministic.
   - IDs: `id-` + the first 12 hex characters of `sha256(type|norm_name)` for elements, and of `sha256(type|src_id|tgt_id)` for relationships. The `id-` prefix keeps them valid `xs:ID` values.

9. **`write_xml.py`**: builds the document with `xml.etree.ElementTree` using the default namespace `http://www.opengroup.org/xsd/archimate/3.0/` and `xsi:type`. Child order follows the XSD: `name`, `documentation`, `properties`, `elements`, `relationships`, `propertyDefinitions`. Every name, documentation, and value carries `xml:lang="en"`.
   - Property definitions: `pd-status`, `pd-basis`, `pd-confidence`, `pd-source`, `pd-excerpt`, `pd-rationale`.
   - Free-form LLM `properties` (e.g. `owner`, `protocol`) get their own definitions, `pd-<slug>`, so they survive import into Archi.
   - Elements and relationships are sorted by ID so the output is byte-stable. Written with `ET.indent`.

10. **`write_review.py`**:
    - `review.csv` columns: `status` (kept/downgraded/removed/chunk_failed), `reason`, `kind` (element/relationship), `type`, `name`, `source_name`, `target_name`, `basis`, `confidence`, `file`, `location`, `excerpt`, `model_id`.
    - `run.json`: files (ok/failed and why), number of chunks, cache hits, LLM calls, failed chunks, skipped pages, `model_name`, LLM model, `prompt_version`, start, end, duration. It never contains the API key.

11. **`__main__.py`**: argparse with `inputs...`, `--out`, `--model-name`, `--aliases`, `--dry-run`, `--resume`, and `--no-cache`. Folders are scanned recursively for `.pdf` and `.docx`, skipping `~$` lock files.
    - Each document runs inside its own try/except, so one failure doesn't stop the run.
    - `--dry-run` prints the chunk plan (file, chunk index, characters, locations) and exits 0.
    - Exit codes:
      - 1: `ConfigError` or bad arguments.
      - 2: at least one document failed outright or had chunks that failed.
      - 3: no document produced any chunk that went through. Outputs are still written so the review is possible.
      - 0: otherwise.
    - Logging goes to stderr through `logging`.

12. **`tools/build_relationships_csv.py`**: parses Archi's `com.archimatetool.model/model/relationships.xml`. The script takes the path or URL as an argument, and the Archi tag or commit is recorded in the CSV header comment. It maps the letter codes to relationship names (`a`=Access, `c`=Composition, `f`=Flow, `g`=Aggregation, `i`=Assignment, `n`=Influence, `o`=Association, `r`=Realization, `s`=Specialization, `t`=Triggering, `v`=Serving) and keeps only the allowed element types. The output CSV is committed. Fetching the file is a one-time manual step, and the tool never does it at runtime.

## Testing (pytest; `tests/`)

- **Fixtures:** `make_fixtures.py` builds a `.docx` with headings, paragraphs, and a table via python-docx. The text PDF fixture is generated once on macOS (`textutil`/`cupsfilter` or a minimal hand-written PDF) and committed, together with a blank page to exercise the skipped-page path.
- **`fakes.py`:** an `http.server` running in a thread that serves `/v1/chat/completions` with scripted replies (valid, invalid-then-valid, always invalid, 400 on `response_format`) and counts calls.
- **Unit tests:**
  - config: missing variables give exit 1; the key never shows up in repr or logs.
  - Loaders: locations, table rows, skipped pages.
  - Chunk boundaries and splitting of oversized blocks.
  - Each validation rule, including the downgrade path.
  - normalize, aliases, and the merge policy.
  - ID determinism.
  - The relationships CSV contains known triples (e.g. ApplicationComponent-Serving-BusinessProcess is allowed, Node-Composition-BusinessActor is not).
- **End-to-end tests:**
  - Run the CLI against the fake server: `model.xml` validates against the vendored XSD via lxml, every element has all four required properties, the review rows exist, and the exit codes are correct.
  - Run a second time and check `model.xml` is identical and the fake server got 0 calls.
  - One corrupt `.docx` gives exit 2 and the other outputs are still written.
- **Opt-in live test** (`LLM_BASE_URL` set, `-m live`): runs on `tests/samples/` against a real local server.

## Build order (each step is reviewable on its own)

1. Scaffold: pyproject, requirements, `records.py`, `config.py`, commit `docs/spec.md`.
2. Loaders and chunker, with fixtures and `--dry-run` working end to end.
3. `llm.py`, `extract.py`, the prompt file, the cache, and the fake server.
4. `validate.py`, the relationships CSV and its build script, and `merge.py`.
5. Writers, vendored XSD, and end-to-end tests.
6. README (usage, env vars, how to add real samples and regenerate the CSV).

## Verification

- `uv venv --python 3.11 && uv pip install -r requirements.txt -r requirements-dev.txt && pytest`
- `python -m archimport tests/samples --dry-run` prints the chunk plan without any LLM variables set.
- Running with no environment variables prints the error message and exits 1.
- Full run against the fake server, then `xmllint --noout --schema tests/xsd/archimate3_Model.xsd out/model.xml`.
- Rerun, then compare `diff` of the two `model.xml` files and check `run.json` shows `llm_calls: 0`.
- Manual check: import `out/model.xml` into Archi (File → Import → Open Exchange XML Model) and confirm the properties are present.
- Real-document acceptance waits until the user adds samples and chooses a model server. That also answers the spec's open questions about the model and the 16k context window.

## Addendum: hosted providers (Anthropic, OpenAI) and parallel chunks

The first version assumed a local OpenAI-compatible server. The expected setup is now a hosted
foundation model, with local servers kept as an option. Still stdlib HTTP only, no SDKs.

- **`config.py`**: `LLM_PROVIDER` (`anthropic` | `openai` | `openai-compatible`), inferred when
  unset (`LLM_BASE_URL` → `openai-compatible`, else `ANTHROPIC_API_KEY` → `anthropic`, else
  `OPENAI_API_KEY` → `openai`). Hosted providers get a default base URL and read their own key
  variable. Anthropic's model defaults to `claude-sonnet-5-5`. New `LLM_MAX_TOKENS`,
  `LLM_EFFORT` and `LLM_CONCURRENCY`; the `LLM_TIMEOUT_S` default rises to 300.
- **`llm.py`**: `chat()` routes by provider.
  - Anthropic: `POST /messages` with `anthropic-version: 2026-10-21`, a separate `system`,
    top-level `cache_control` for the fixed system prompt, and server-side refusal fallbacks
    (`fallbacks: "default"`). No `temperature`, since this API version rejects it.
    `stop_reason` `refusal` and `max_tokens` are reported as errors.
  - OpenAI-style: as before, but an optional parameter the server rejects (`response_format`,
    `temperature`) is dropped and remembered.
  - Both: 429 and 5xx are retried up to four times, honouring `Retry-After`.
  - Structured outputs aren't used, because the free-form `properties` map can't be expressed
    with `additionalProperties: false`.
- **`__main__.py`**: chunks are extracted on a thread pool of `LLM_CONCURRENCY` workers.
  Results are processed in chunk order, so `model.xml` is byte-identical at any concurrency.
  The unreachable-endpoint stop uses a shared counter and event.
- **Tests**: the fake server also serves `/v1/messages`. New tests cover provider inference,
  the Anthropic request and reply handling, retries, and identical output at concurrency 1 and 4.

## Addendum: `archimport <file> [name]`, incremental models, whole-document requests

Running the tool used to need flags and environment variables, and every run wrote a fresh
model. Now:

- **CLI.** `archimport INPUT [NAME]` (a console script from `pip install -e .`; also
  `python -m archimport` and `python archimport`). Options left: `--home`, `--aliases`
  (default `<home>/aliases.csv`), `--dry-run`, `--no-cache`. `--out`, `--model-name` and
  `--resume` are gone.
- **`store.py`.** Models live in `./archimate`: `<slug>.xml`, `<slug>.review.csv`, and
  `.<slug>/{ledger.json, run.json, cache/}`. If no name is given, the tool uses the only model,
  or creates "Architecture" if there is none.
- **Ledger.** Each document's validated claims are stored *before* merging. Every import:
  1. replaces the entries of the imported documents;
  2. rebuilds the model from all entries in sorted file-name order (`merge` and
     `validate_model` are unchanged);
  3. writes the model and review files.

  A re-import with failures keeps the previous entry. Documents are identified by their bare
  file name (`discover` falls back to relative paths only when names clash).
- **Archi edits.** If the model file's sha256 differs from the one stored in the ledger, the
  file is copied to `<slug>.edited-<timestamp>.xml` before it is rewritten.
- **Defaults.**
  - Hosted providers: `CHUNK_CHARS=600000` (whole document per request), `LLM_CONCURRENCY=4`,
    `LLM_MAX_TOKENS=64000`.
  - Local servers: `12000`, `1`, `16000`.
  - OpenAI defaults to `gpt-6.1-sol`. A local server with no `LLM_MODEL` uses its only model
    (`llm.list_models`, `GET /models`).
- **Streaming.** Anthropic and OpenAI replies are streamed (SSE parsed over urllib), so long
  whole-document replies aren't bound by a total timeout. A reply cut off at the output limit
  (`LLMError.truncated`) makes `run()` re-chunk that document at half size, up to 3 times.
