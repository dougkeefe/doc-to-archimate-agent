# Document-to-ArchiMate Import Agent: Minimal Spec

Nov 29, 2026 · @Doug

## Purpose and scope

A local command-line tool that reads PDF and Word architecture documents and writes an ArchiMate 3.2 model in the Open Group exchange format, with a provenance link on every element and relationship. Everything it writes has status `proposed`; a person reviews it afterwards.

**In scope**

- Inputs: `.pdf` (text-based) and `.docx`
- Extracting ArchiMate elements and relationships from text and tables
- Recording provenance for each claim: file, location (page, heading, or table), and a short supporting excerpt
- Merging duplicates across documents
- Building one named model up over several imports (each import adds documents; re-importing a document replaces its contribution)
- Writing one ArchiMate exchange XML file per model plus a review file

**Non-goals for this version**

- Scanned or image-only PDFs (no OCR), legacy `.doc`, Visio, images inside documents
- A review interface, approval workflow, or Git integration
- Merging edits made to the model file in another tool (Archi) back into the model; such a file is backed up, not merged
- Baseline, transition, and target states (a later version)
- Calling any remote service other than the configured LLM endpoint

**Data handling.** The text of every document is sent to the configured LLM. With a hosted provider (Anthropic or OpenAI) that means it leaves the machine, so check that the documents are approved for that provider before running. A local server keeps everything on the machine.

## Stack

Python 3.11+, two third-party packages, no framework. The LLM is called over plain HTTP (no provider SDKs). The expected setup is a hosted foundation model: Anthropic's Messages API or OpenAI's chat API. Any server that speaks the OpenAI-compatible chat API also works, which covers local model servers (Ollama, LM Studio, vLLM, llama.cpp server) and internal gateways. Switching provider or model is a config change.

| Package | Purpose | License |
| --- | --- | --- |
| `pdfplumber` | PDF text and tables, with page numbers | MIT |
| `python-docx` | Word paragraphs, heading levels, and tables | MIT |
| Standard library only | HTTP (`urllib`), JSON, XML (`xml.etree`), CLI (`argparse`), hashing | n/a |

**LLM configuration (environment variables)**

`LLM_PROVIDER` picks the API. If it isn't set, it is inferred: `LLM_BASE_URL` set means `openai-compatible` (unless its host is `api.anthropic.com` or `api.openai.com`, which mean that provider); otherwise `ANTHROPIC_API_KEY` means `anthropic`, and `OPENAI_API_KEY` means `openai`.

| Variable | anthropic | openai | openai-compatible |
| --- | --- | --- | --- |
| `LLM_BASE_URL` | `https://api.anthropic.com/v1` (override for a proxy) | `https://api.openai.com/v1` | required, e.g. `http://localhost:11434/v1` |
| API key | `ANTHROPIC_API_KEY` or `LLM_API_KEY` (required) | `OPENAI_API_KEY` or `LLM_API_KEY` (required) | `LLM_API_KEY` (optional, e.g. for a gateway) |
| `LLM_MODEL` | default `claude-sonnet-5-5` | default `gpt-6.1-sol` | default: the server's only model (from `GET /models`) |
| `CHUNK_CHARS` | `600000` (whole document per request) | `600000` | `12000` |
| `LLM_CONCURRENCY` | `4` | `4` | `1` |

So one variable (a key or a base URL) is all a user sets. The other optional variables:

| Optional variable | Default | Meaning |
| --- | --- | --- |
| `LLM_TIMEOUT_S` | `300` | seconds to wait; hosted replies are streamed, so this bounds silence, not total time |
| `LLM_MAX_TOKENS` | `64000` | reply size limit (Anthropic only, where it is required) |
| `LLM_EFFORT` | model default | `low`, `medium`, `high`, `xhigh` or `max` (Anthropic only) |
| `LLM_TEMPERATURE` | `0` | OpenAI-style APIs only; dropped automatically if the model rejects it. Anthropic's current API doesn't accept it |
| `LLM_JSON_MODE` | `true` | OpenAI-style APIs only: sends `response_format: json_object` when the server supports it |
| `ARCHIMPORT_HOME` | `./archimate` | folder holding the models |

The tool reads these at startup, fails fast with a clear message if a required one is missing, and never logs the API key. Rate limits (HTTP 429) and server errors (5xx, including Anthropic's 529) are retried up to four times, waiting as long as the server's `Retry-After` header says, or backing off exponentially when there is no header.

## Usage

One command: a file (or folder) and the model to import it into.

```bash
export ANTHROPIC_API_KEY=...            # or OPENAI_API_KEY=..., or LLM_BASE_URL=... for a local server

archimport "OTC Integration Architecture.docx" "Order-to-Cash"
archimport "Billing Overview.pdf" "Order-to-Cash"       # adds to the same model
```

| Argument / option | Default | Meaning |
| --- | --- | --- |
| `input` (positional) | required | A `.pdf` or `.docx` file, or a folder scanned for them |
| `name` (positional) | the only model in the home folder, else `Architecture` | The model to create or add to; its file is `<home>/<slug>.xml`. Several models and no name: exit `1` |
| `--home` | `./archimate` (or `ARCHIMPORT_HOME`) | Folder holding the models |
| `--aliases` | `<home>/aliases.csv` if present | CSV of name aliases ("CustMaster" = "Customer MDM") used when merging |
| `--dry-run` | off | Load and chunk only; print the plan without calling the LLM |
| `--no-cache` | off | Ignore cached replies |

`python -m archimport` and `python archimport` (from the repo root) are equivalent.

A document is identified by its file name. Importing a file whose name is already in the model replaces that document's earlier contribution; if the new import of it has failures, the earlier contribution is kept.

Exit codes: `0` success, `1` configuration error, `2` some documents failed (the rest are still imported), `3` nothing in this import could be processed.

## Pipeline

Six steps: steps 1-3 for each imported document, then 4-6 once over every document in the model (earlier imports come from the model's ledger, see Outputs).

1. **Load.** Turn each file into a list of text blocks, each with a location.
   - PDF (`pdfplumber`): one block per page of text, plus one block per detected table, rendered as pipe-separated rows. Location = `page N` (and `table K` for tables).
   - Word (`python-docx`): paragraphs grouped under their heading path, plus one block per table. Location = heading path (`3 Application Architecture > 3.2 Events`) or `table K`.
   - A PDF page with no extractable text is logged as skipped (likely a scan), not guessed at.
2. **Chunk.** Pack blocks into chunks of at most `CHUNK_CHARS`, never splitting a block unless it alone exceeds the limit. Each chunk keeps the locations of the blocks it contains. With a hosted model the default limit (600,000 characters) means a whole document goes in one request: more context, fewer cross-chunk gaps, less hallucination. If a reply is cut off at the output limit, the document is re-chunked at half the size and extracted again (up to three times).
3. **Extract.** Send each chunk to the LLM with the extraction prompt (up to `LLM_CONCURRENCY` chunks at a time; results are always processed in document order, so the output doesn't depend on it) and parse the JSON reply (see Extraction contract). If the reply isn't valid JSON, retry once with the parser error appended; if it still fails, log the chunk as failed and move on. Replies are cached on disk by a hash of (file content, chunk text, model, prompt version), so re-imports don't pay twice.
4. **Merge.** Combine results across chunks and all documents in the model, in sorted file-name order so the import order never changes the output. Elements merge when they have the same ArchiMate type and the same normalized name (case, whitespace, and punctuation folded, then the alias list applied). Provenance from every source is kept. Relationships merge on (type, source, target).
5. **Validate.** Apply the rules in Validation rules. Failures drop or downgrade a claim and are always written to the review file, never silently discarded.
6. **Write.** Replace the imported documents' entries in the ledger, then write the exchange XML and the review file for the whole model.

## Extraction contract

Each chunk is sent with a fixed system prompt (versioned in `prompts/extract_v1.txt`), the list of allowed types, the chunk's block locations, and the chunk text. The model must return exactly this JSON shape:

```json
{
  "elements": [
    {
      "ref": "e1",
      "type": "ApplicationComponent",
      "name": "Order Service",
      "documentation": "Handles order capture and publishes order events.",
      "properties": { "owner": "Order Platform Team" },
      "provenance": {
        "location": "3 Application Architecture > 3.2 Events",
        "excerpt": "Order Service publishes OrderPlaced to the orders topic",
        "basis": "extracted",
        "rationale": null
      },
      "confidence": 0.92
    }
  ],
  "relationships": [
    {
      "type": "Flow",
      "source": "e1",
      "target": "e2",
      "name": "OrderPlaced events",
      "properties": { "protocol": "Kafka" },
      "provenance": { "location": "...", "excerpt": "...", "basis": "extracted", "rationale": null },
      "confidence": 0.88
    }
  ]
}
```

**Prompt rules** (stated in the system prompt and enforced in validation):

- Use only facts stated in the chunk. No outside knowledge about what systems "usually" do.
- Use only the allowed ArchiMate types listed below. Anything that doesn't fit is left out.
- `excerpt` is copied word for word from the chunk, 300 characters at most.
- `location` is one of the block locations supplied with the chunk.
- `basis` is `extracted` when the chunk states the fact directly, `inferred` when the model reasoned to it; `inferred` requires a one-sentence `rationale`.
- `confidence` is 0 to 1. When in doubt, omit the claim.
- Return empty arrays when the chunk has nothing to extract.

**Allowed types (version 1)**

| Category | Types |
| --- | --- |
| Business and strategy | BusinessActor, BusinessRole, BusinessProcess, BusinessFunction, BusinessService, BusinessObject, Capability, ValueStream |
| Application and data | ApplicationComponent, ApplicationInterface, ApplicationService, DataObject |
| Technology | Node, Device, SystemSoftware, TechnologyService, CommunicationNetwork, Artifact |
| Motivation (incl. security) | Stakeholder, Driver, Goal, Requirement, Constraint, Principle |
| Relationships | Composition, Aggregation, Assignment, Realization, Serving, Access, Influence, Triggering, Flow, Specialization, Association |

## Validation rules

Every rule either passes the claim through, downgrades it, or removes it from the model. Downgraded and removed claims are always listed in the review file with the reason.

| Rule | Check | On failure |
| --- | --- | --- |
| Valid reply | The reply parses and matches the JSON shape | Retry once with the error; then mark the chunk failed |
| Allowed type | Element and relationship types are in the allowed list | Remove; reason `type_not_allowed` |
| Provenance present | `location` and `excerpt` are non-empty | Remove; reason `no_provenance` |
| Excerpt found | The excerpt appears in the chunk text (after normalizing whitespace and quote characters) | Keep, but set `basis` to `inferred`, cap confidence at 0.5; reason `excerpt_not_found` |
| Known location | `location` is one of the chunk's block locations | Replace with the chunk's first location; reason `location_corrected` |
| Inferred has rationale | Every `inferred` claim has a `rationale` | Remove; reason `no_rationale` |
| Endpoints exist | A relationship's source and target resolve to elements | Remove; reason `dangling_relationship` |
| Permitted relationship | The (source type, relationship, target type) triple is allowed by ArchiMate 3.2 | Remove from the model; reason `relationship_not_permitted` |
| Confidence range | 0 to 1 | Clamp |

The permitted-relationship check reads a small data file, `archimport/rules/relationships.csv`, built once from the relationship tables in the ArchiMate 3.2 specification (Appendix B). Association is permitted between any two elements.

## Outputs

Each model lives in the home folder (`./archimate` by default):

| File | Contents |
| --- | --- |
| `<slug>.xml` | The ArchiMate model in the [Open Group exchange format](https://www.opengroup.org/xsd/archimate/): elements and relationships only, no diagrams (any importing tool can draw views) |
| `<slug>.review.csv` | One row per claim from every document in the model: kept, downgraded, or removed, with the reason, basis, confidence, file, location, and excerpt; plus failed chunks |
| `.<slug>/ledger.json` | The validated claims of each document (before merging): what every import rebuilds the model from |
| `.<slug>/run.json` | Log of the last import: files, chunks, failures, skipped pages, provider and model, prompt version, duration |
| `.<slug>/cache/` | Cached LLM replies |

The model file is always derived from the ledger. If it changed since the tool last wrote it (for example saved from Archi), it is copied to `<slug>.edited-<timestamp>.xml` with a warning before being rewritten.

**Provenance in the exchange file.** Each element and relationship carries these ArchiMate properties, declared once under `propertyDefinitions`:

| Property | Example |
| --- | --- |
| `status` | `proposed` |
| `basis` | `extracted` or `inferred` |
| `confidence` | `0.92` |
| `source` | `OTC Integration Architecture.docx#3.2 Events` (semicolon-separated when merged from several) |
| `excerpt` | the supporting text from the first source |
| `rationale` | only for inferred claims |

A trimmed example:

```xml
<model xmlns="http://www.opengroup.org/xsd/archimate/3.0/"
       xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
       identifier="id-model">
  <name xml:lang="en">Order-to-Cash</name>
  <elements>
    <element identifier="id-3f9a1c2e7b10" xsi:type="ApplicationComponent">
      <name xml:lang="en">Order Service</name>
      <properties>
        <property propertyDefinitionRef="pd-status"><value xml:lang="en">proposed</value></property>
        <property propertyDefinitionRef="pd-source"><value xml:lang="en">OTC Integration Architecture.docx#3.2 Events</value></property>
      </properties>
    </element>
  </elements>
  <relationships>
    <relationship identifier="id-8d21e04a5c33" xsi:type="Flow"
                  source="id-3f9a1c2e7b10" target="id-b7c0e9f14a28"/>
  </relationships>
  <propertyDefinitions>
    <propertyDefinition identifier="pd-status" type="string"><name xml:lang="en">status</name></propertyDefinition>
    <propertyDefinition identifier="pd-source" type="string"><name xml:lang="en">source</name></propertyDefinition>
  </propertyDefinitions>
</model>
```

Identifiers are deterministic (a hash of type and normalized name, or of type, source, and target for relationships), so rerunning on the same documents produces the same IDs.

## Project layout

About ten small modules, one job each:

```
archimport/
  __main__.py        # CLI (argparse), wires the pipeline together
  store.py           # model location, name resolution, the claims ledger, edit backups
  config.py          # reads and checks the environment variables
  load_pdf.py        # pdfplumber -> text blocks with page/table locations
  load_docx.py       # python-docx -> text blocks with heading-path/table locations
  chunk.py           # packs blocks into chunks under CHUNK_CHARS
  llm.py             # one function: chat(messages) -> str; Anthropic Messages or OpenAI-compatible chat via urllib
  extract.py         # builds the prompt, calls llm, parses JSON, retries once, caches replies
  merge.py           # name normalization, alias list, de-duplication
  validate.py        # the rules above
  write_xml.py       # exchange-format XML via xml.etree
  write_review.py    # review.csv and run.json
  rules/relationships.csv
  prompts/extract_v1.txt
tests/
  samples/           # a few real, approved PDF and Word files
  test_*.py          # pytest (dev dependency only)
requirements.txt     # pdfplumber, python-docx
```

`llm.py` is the only place that knows about the model endpoint, so supporting another provider's API means changing one file.

## Acceptance criteria

The minimal version is done when all of these pass on a sample set of real documents:

- [ ] Runs locally with Python 3.11+ and only `pdfplumber` and `python-docx` installed
- [ ] Switching between Anthropic, OpenAI and an OpenAI-compatible local server needs no code change, only environment variables
- [ ] Missing required environment variables stop the run with a clear message and exit code `1`
- [ ] Text PDFs and `.docx` files load with correct page or heading-path locations; tables come through as rows
- [ ] Pages with no extractable text are logged as skipped
- [ ] Every element and relationship in `model.xml` has `status`, `basis`, `confidence`, and `source` properties
- [ ] Every excerpt marked `extracted` is found in the source text
- [ ] No element or relationship uses a type outside the allowed list, and every relationship triple is permitted by ArchiMate 3.2
- [ ] `model.xml` validates against the Open Group exchange-format XSD (checked in tests with \`xmllint\` or \`lxml\` as a dev-only dependency) and imports into Archi with properties intact
- [ ] Every removed or downgraded claim appears in `review.csv` with a reason
- [ ] A rerun on unchanged documents produces identical identifiers and makes no LLM calls (cache hit)
- [ ] Importing a second document into a model keeps everything from the first; importing documents in a different order produces a byte-identical model
- [ ] Re-importing a changed document replaces its earlier contribution; a failed re-import keeps it
- [ ] The only required input is `archimport <file> [name]` plus one LLM key or base URL
- [ ] One failing document doesn't stop the others; the run ends with exit code `2`

## Open questions

- [ ] Which provider and model will be used first (for example `claude-sonnet-5-5` vs. `claude-opus-5-5`, or an OpenAI model)? Extraction quality and cost vary a lot; a quick comparison on 3 to 5 documents is worth doing before tuning prompts.
- [ ] Are the documents approved for sending to a hosted provider, or must some stay on a local model?
- [ ] If a local model is used: is a context window of at least 16k tokens available? If not, lower `CHUNK_CHARS`.
- [ ] Are any of the PDFs scanned? If so, OCR becomes a version 2 item.
- [ ] Should baseline, transition, and target states come in version 2, or is a single current-state model enough to start?
- [ ] Should edits made to the model in Archi be merged back on the next import (today the edited file is backed up)?
- [ ] Which document-level metadata (owner, approval date, version) should be copied onto elements as properties?
