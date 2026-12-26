# Data Ingestor

[![Python 3.11 | 3.12](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Contributor Covenant](https://img.shields.io/badge/Contributor%20Covenant-2.1-4baaaa.svg)](https://github.com/williaby/.github/blob/main/CODE_OF_CONDUCT.md)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/williaby/data_ingestor/badge)](https://scorecard.dev/viewer/?uri=github.com/williaby/data_ingestor)

Data Ingestor is the Chunk stage of a document pipeline (Ingest, Prepare-Doc or Prepare-Audio, Unify, Chunk). It
turns a document into chunks with page numbers and heading paths, for retrieval over private tax and legal papers.
It does not embed, store vectors, search or answer questions. The application that reads the chunks does that.

- [Chunk set file format](docs/CHUNK_SET_FORMAT.md)
- [Project plan](docs/PROJECT_PLAN.md): what works, what does not, and what comes next

## Commands

| Command | What it does |
| --- | --- |
| `chunk` | Converts with docling-serve, chunks, and writes one `{document_id}.json` chunk set per document |
| `process` | Parses a PDF on this machine and exports JSON, Markdown or text. PDF only |
| `health` | Checks the local PDF parsers |
| `benchmark`, `benchmark-report` | Runs and reports the DocLayNet benchmark |

`chunk` needs a source with page numbers. DOCX, HTML and plain text have none and cannot be chunked.

## Installation

Python 3.11 or 3.12, [uv](https://docs.astral.sh/uv/) and the `libmagic` system library.

```bash
git clone https://github.com/williaby/data_ingestor.git
cd data_ingestor

# Chunk stage and the PyMuPDF parsers
uv sync

# Adds the Marker PDF parser for `process` (downloads model weights on first use)
uv sync --extra advanced-pdf
export TORCH_DEVICE=cpu   # optional: Marker's CPU mode, also on a machine with a GPU
```

## Chunk documents

You need a running docling-serve (developed against 1.43.0). The first run downloads the chunk tokenizer from
Hugging Face and the `cl100k_base` vocabulary; see `TIKTOKEN_CACHE_DIR` in `.env.example` for offline hosts.

```bash
# One file. Use made-up documents only: this form has no consent record.
uv run data-ingestor chunk sample.pdf --document-id <uuid> --entity-id <uuid> --output-dir ./chunks

# The documents listed by the document store API
uv run data-ingestor chunk --from-llc-manager --updated-since 2026-01-01 --output-dir ./chunks
```

The single-file form always writes `consent_on_file` false, refuses a tax-return category or document type, and
marks the document confidential unless `--not-confidential` is given. A conversion that docling-serve reports as
partial is not written.

Values filled into a PDF's form fields are listed as `label: value` under `Form field values (page N)`, after the
converted text, so a value the converter also read appears twice. The list leaves out passwords and fields a viewer does
not show; the converted text itself is not filtered. A dynamic XFA form is not chunked. A chunk set written by an
earlier version lacks these values until the document is chunked again, so run once without `--updated-since`.

With `--from-llc-manager`:

- Set `DATA_INGESTOR_LLC_MANAGER_URL` (https, or http to the same machine) and an API key in
  `DATA_INGESTOR_LLC_MANAGER_API_KEY` or `DATA_INGESTOR_LLC_MANAGER_API_KEY_FILE`.
- Every run that reads its listings also checks consent on every tax return, whatever `--updated-since` says, and
  rewrites the chunk set of a withdrawn or deleted tax return without text.
- Exit status 1 means a document failed, or the run could not do its work (for example a missing setting, a listing
  that could not be read, or a busy output directory). A document with no page numbers, or a dynamic XFA form, is
  listed as unsupported, not failed.
- Only one run can use an output directory at a time; a second one exits 1. The lock does not reach across hosts,
  so schedule a single job for a directory that hosts share. The lock file (`.chunk.lock`) is open to its owner
  only, so run every job on a directory as the same user.
- A run that reads its listings ends with `Next --updated-since: <value>`, also after failed documents. Pass that
  value next time. It is 5 minutes before the newest `updated_at` listed, or before the oldest failed document's if
  that is earlier, because the store can commit a row after a later one was listed. When nothing was listed, or a
  failed document's time is unknown, it is no later than the value you passed, or `none` if you passed none.

## Settings

Environment variables, or a `.env` file. All start with `DATA_INGESTOR_`.

| Variable (after the prefix) | Default | Meaning |
| --- | --- | --- |
| `DOCLING_SERVE_URL` | `http://localhost:5001` | docling-serve base URL |
| `DOCLING_SERVE_API_KEY` | unset | Key for docling-serve, if it needs one |
| `DOCLING_SERVE_TIMEOUT` | `300` | Seconds for one conversion, from upload to result |
| `CHUNK_TOKENIZER` | `Qwen/Qwen3-Embedding-0.6B` | Hugging Face tokenizer that sizes chunks |
| `CHUNK_TOKENIZER_REVISION` | unset | Pin it to keep chunk boundaries stable |
| `CHUNK_MAX_TOKENS` | `512` | Token cap per chunk |
| `CHUNKS_DIR` | `/data/chunks` | Output directory when `--output-dir` is not given |
| `CHUNKS_FILE_MODE` | `644` | Mode of the written files |
| `LLC_MANAGER_URL` | unset | Document store base URL |
| `LLC_MANAGER_API_KEY`, `..._API_KEY_FILE` | unset | Document store key; set one of the two |
| `LLC_MANAGER_TIMEOUT` | `60` | Seconds per document store request |
| `MAX_FILE_SIZE_MB` | `500` | Largest file `process` accepts |

The chunk files hold document text. Restrict who can read the output directory.

## Parse a PDF locally

```bash
uv run data-ingestor process document.pdf --output output.json
uv run data-ingestor process document.pdf --format markdown --output output.md
uv run data-ingestor process document.pdf --format both --output document
uv run data-ingestor process document.pdf --chunking-strategy by_title --combine-under 500 --output output.json
uv run data-ingestor health
```

Parsers are tried in priority order (lower number first) until one succeeds.

| Parser | Priority | Installed by | Notes |
| --- | --- | --- | --- |
| Marker | 10 | `--extra advanced-pdf` | Layout models. Drops running headers and footers |
| PyMuPDF4LLM | 100 | default | Markdown from the text layer |
| PyMuPDF | 100 | default | Text blocks with positions |

A result that needs review (for example, pages with no extracted text) is reported with a warning and still exits 0.

Whichever parser succeeds, filled PDF form values are also listed as `chunk` lists them: Marker reads no field
drawings, and a drawing can be missing or show an earlier value.

Marker's optional LLM mode needs `MARKER_USE_LLM=true`, a server on the same machine in `MARKER_LLM_BASE_URL`, and
`OPENROUTER_API_KEY` set to that server's key (any value if it needs none). Set these in the environment: they are
not read from `.env`. With any other host Marker is not used, so document text does not leave the machine. `process`
and `health` then run the PyMuPDF parsers without saying why.

With a CUDA GPU, Marker also sends page images to a local OCR server of its own (Surya). It is used only when it is
on this machine and no proxy setting applies to it, so behind a proxy put `localhost` and `127.0.0.1` in `NO_PROXY`
(in the environment: a line in `.env` does not set it). Otherwise Marker reads pages with its in-process OCR and says
so in a warning.

## Python API

```python
from data_ingestor.core.config import Settings
from data_ingestor.core.models import DocumentFormat
from data_ingestor.parsers.pdf_parser import PyMuPDFParser
from data_ingestor.pipeline.router import DocumentRouter
from data_ingestor.chunking import TokenChunker, ByTitleChunker, ChunkingStrategy
from data_ingestor.export import DocumentExporter, OutputFormat

# Initialize and process
settings = Settings()
router = DocumentRouter(settings)
# get_parser_config applies MAX_FILE_SIZE_MB, which the router checks
parser = PyMuPDFParser(settings.get_parser_config("pymupdf"))
router.parser_registry.register(parser, [DocumentFormat.PDF])

document, result = router.process_document(source_path="document.pdf")
print(f"Extracted {len(document.elements)} elements")

# Option 1: Token-based chunking (basic strategy)
token_chunker = TokenChunker(chunk_size=1000, chunk_overlap=200)
chunks = token_chunker.chunk_document(document)
print(f"Created {len(chunks)} chunks")

# Option 2: Section-aware chunking (by_title strategy)
section_chunker = ByTitleChunker(
    chunk_size=1000,
    chunk_overlap=200,
    combine_text_under_n_chars=500,  # Combine small sections
    respect_page_boundaries=False,    # Optional page boundary respect
)
chunks = section_chunker.chunk_document(document)
document.chunks = chunks

# Export in different formats
exporter = DocumentExporter()

# Export as JSON
json_data = exporter.to_json(document)

# Export as Markdown with YAML front matter
markdown = exporter.to_markdown(document, include_chunks=True)

# Export both formats
json_data, markdown = exporter.export(document, OutputFormat.BOTH)
```

## Container image

`chunk.Dockerfile` builds the job image for the `chunk` command. It runs as a non-root user, and its smoke test
runs it with a read-only root filesystem. The Build Chunk Image workflow runs on each push to `main` that changes
the image inputs: it pushes `ghcr.io/williaby/data-ingestor` by digest, smoke-tests the pulled image, signs it with
cosign, and only then adds the tags. Pin a deployment to the digest the workflow summary prints (the `sha-` tag is
a lookup aid). The job needs a reachable docling-serve and a chunk directory mounted at `/data/chunks` that UID
65532 can write. It downloads the chunk tokenizer and the `cl100k_base` vocabulary when they are not cached. To keep
them between runs, or to run without those downloads, mount a cache that an earlier run filled, set `HF_HOME` and
`TIKTOKEN_CACHE_DIR` to directories in it, and set `HF_HUB_OFFLINE=1` on a host that cannot reach Hugging Face.

`docker compose build` (see `make dev`) builds a separate local image, `data-ingestor:dev`, from the general
`Dockerfile`. It is not the published image.

## License

MIT, see [LICENSES/MIT.txt](LICENSES/MIT.txt).
