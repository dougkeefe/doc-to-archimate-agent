# archimport

A command-line tool that reads PDF and Word architecture documents and writes an
ArchiMate 3.2 model in the Open Group exchange format. Every element and relationship carries
provenance (file, location, verbatim excerpt) and the status `proposed`, ready for a person to
review. See [docs/spec.md](docs/spec.md) for the full specification and
[docs/implementation-plan.md](docs/implementation-plan.md) for how it is built.

## Install

Python 3.11+:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .                         # installs the `archimport` command (+ pdfplumber, python-docx)
pip install -r requirements-dev.txt      # pytest, lxml (tests only)
```

## Use

Give it an LLM once, then import documents into a named model:

```bash
export ANTHROPIC_API_KEY=...       # or OPENAI_API_KEY=..., or LLM_BASE_URL=http://localhost:11434/v1 for a local server

archimport "OTC Integration Architecture.docx" "Order-to-Cash"
archimport "Billing Overview.pdf" "Order-to-Cash"      # adds to the same model
archimport ./more-docs/ "Order-to-Cash"                # a folder imports every .pdf and .docx in it
archimport notes.docx                                   # no name: the only model there is (or "Architecture")
```

- **Every import builds on the model.** Elements found again are merged (same type and
  normalized name), and each keeps the sources of every document that mentions it.
- **Importing a document again replaces** what it contributed before, so updating a document
  and re-importing it updates the model. If the re-import fails, the earlier import is kept.
- **The order of imports doesn't matter:** the model is rebuilt from all documents in a fixed
  order, so the same documents always give the same file.
- **Unchanged documents cost nothing:** replies are cached, so re-importing makes no LLM calls.
- **Models live in `./archimate`** (change it with `ARCHIMPORT_HOME` or `--home`):

```
archimate/
  order-to-cash.xml            # the model: open in Archi with File → Import → Open Exchange XML Model
  order-to-cash.review.csv     # every claim from every document: kept, downgraded or removed, and why
  aliases.csv                  # optional: alias,canonical name rows (e.g. CustMaster,Customer MDM)
  .order-to-cash/              # tool state: ledger.json (claims per document), run.json, cache/
```

The model file is always rebuilt from the tool's ledger. If it was changed elsewhere (for
example saved from Archi), the edited file is kept as `<name>.edited-<timestamp>.xml` and a
warning is printed; those edits are not merged back.

`python -m archimport ...` and, from the repo root, `python archimport ...` work too.

With a hosted provider, document text is sent to that provider. Check the documents are
approved for it first.

### Options

| Option | Default | Meaning |
| --- | --- | --- |
| `input` | required | A `.pdf` or `.docx` file, or a folder (scanned recursively) |
| `name` | the only model, else `Architecture` | Model to create or add to; the file name is a slug of it |
| `--home` | `./archimate` | Folder holding the models (also `ARCHIMPORT_HOME`) |
| `--aliases` | `<home>/aliases.csv` if present | CSV of `alias,canonical name` rows used when merging |
| `--dry-run` | off | Load and chunk only; print the plan. Needs no LLM settings |
| `--no-cache` | off | Ignore cached replies and call the LLM again |

### LLM settings

One of `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `LLM_BASE_URL` is needed; everything else has
a default.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | none | Use Anthropic (model `claude-sonnet-5-5`) |
| `OPENAI_API_KEY` | none | Use OpenAI (model `gpt-6.1-sol`) |
| `LLM_BASE_URL` | none | Use an OpenAI-compatible server (Ollama, LM Studio, vLLM, llama.cpp, a gateway); its only model is used unless `LLM_MODEL` is set |
| `LLM_PROVIDER` | inferred | `anthropic`, `openai` or `openai-compatible`. Inferred from the above (a base URL on `api.anthropic.com`/`api.openai.com` means that provider) |
| `LLM_MODEL` | see above | Model id |
| `LLM_API_KEY` | none | Key for any provider (overrides the provider's own variable), e.g. a gateway token |
| `CHUNK_CHARS` | hosted `600000`, local `12000` | Characters per request. Hosted models get the whole document in one request (up to ~250 pages); a reply cut off at the output limit is retried with the document in halves |
| `LLM_CONCURRENCY` | hosted `4`, local `1` | Requests at the same time. Output is the same at any setting |
| `LLM_TIMEOUT_S` | `300` | Seconds to wait (hosted replies are streamed, so this is the longest silence, not the total time) |
| `LLM_MAX_TOKENS` | `64000` | Reply size limit (Anthropic) |
| `LLM_EFFORT` | model default | `low` … `max` (Anthropic) |
| `LLM_TEMPERATURE` | `0` | OpenAI-style APIs; dropped automatically if the model rejects it. Not sent to Anthropic |
| `LLM_JSON_MODE` | `true` | OpenAI-style APIs: request JSON output when supported |

The API key is never logged or written to any output. Rate limits (429) and server errors are
retried up to four times, honouring `Retry-After`. On Anthropic, a document the model declines
is re-run on a fallback model by the API (server-side refusal fallback); `run.json` counts these
as `fallback_replies`.

Exit codes: `0` success, `1` configuration error, `2` some documents or chunks failed (the rest
are still imported), `3` nothing in this import could be processed.

### What the model contains

Elements and relationships (no views) with the properties `status` (`proposed`), `basis`,
`confidence`, `source` (every `file#location` that supports it), `excerpt` and, for inferred
claims, `rationale`. Identifiers are deterministic, so they stay the same across imports.

## Development

```bash
pytest                       # unit + end-to-end tests against a fake LLM server (no network)
pytest -m live               # also runs against the real LLM configured in the environment (costs money on hosted APIs)
xmllint --noout --schema tests/xsd/archimate3_Model.xsd archimate/<name>.xml
```

- **Sample documents.** `tests/samples/` currently holds synthetic fixtures generated by
  `python tests/make_fixtures.py`. Add real, approved documents there for acceptance runs
  (`pytest -m live`). The end-to-end tests in `tests/test_e2e.py` depend on the two synthetic
  files, so keep them.
- **Relationship rules.** `archimport/rules/relationships.csv` is generated from Archi's copy of
  the ArchiMate 3.2 relationship tables. To regenerate it:
  ```bash
  curl -sSfL -o /tmp/relationships.xml \
    https://raw.githubusercontent.com/archimatetool/archi/<commit>/com.archimatetool.model/model/relationships.xml
  python tools/build_relationships_csv.py /tmp/relationships.xml --archi-ref <commit>
  ```
- **Prompt changes.** Add `archimport/prompts/extract_v2.txt` and bump `PROMPT_VERSION` in
  `archimport/extract.py`; the cache key includes it, so old replies are not reused.
- **Another LLM API.** Only `archimport/llm.py` knows about the endpoint. It speaks the Anthropic
  Messages API and the OpenAI chat API over `urllib`, with no provider SDKs.
