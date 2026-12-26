# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

> **Reference**: Global standards apply from `~/.claude/CLAUDE.md`. Only project-specific configurations documented below.

## Claude Code Supervisor Role (CRITICAL)

**Claude Code acts as the SUPERVISOR for all development tasks and MUST:**

1. **Always Use TodoWrite Tool**: Create and maintain TODO lists for ALL tasks to track progress
2. **Assign Tasks to Agents**: Each TODO item should be assigned to a specialized agent via MCP Server
3. **Review Agent Work**: Validate all agent outputs before proceeding to next steps
4. **Use Temporary Reference Files**: Create `.tmp-` prefixed files in `tmp_cleanup/` folder to store detailed context that might be lost during compaction
5. **Maintain Continuity**: Use reference files to preserve TODO details across conversation compactions

### Agent Assignment Patterns

```bash
# Always assign TODO items to appropriate agents:
- Parser implementation → Code Review Agent (via mcp__zen__codereview)
- Benchmarking tasks → Analysis Agent (via mcp__zen__analyze)
- Security tasks → Security Agent (via mcp__zen__secaudit)
- Testing → Test Engineer Agent (via mcp__zen__testgen)
- Documentation → Documentation Agent (via mcp__zen__docgen)
- Debugging → Debug Agent (via mcp__zen__debug)
- Refactoring → Refactor Agent (via mcp__zen__refactor)
```

### Temporary Reference Files (Anti-Compaction Strategy)

**ALWAYS create temporary reference files when:**
- TODO list contains >5 items
- Complex implementation details need preservation
- Multi-step workflows span multiple conversation turns (e.g., benchmarking, evaluation)
- Agent assignments and progress need tracking

**Naming Convention**: `tmp_cleanup/.tmp-{task-type}-{timestamp}.md`

**Examples**:
- `tmp_cleanup/.tmp-phase1b-baseline-20251105.md`
- `tmp_cleanup/.tmp-intelligent-ocr-implementation-20251105.md`
- `tmp_cleanup/.tmp-docling-integration-20251105.md`

### Supervisor Workflow Patterns (MANDATORY)

**Every development task MUST follow this pattern:**

1. **Create TODO List**: Use TodoWrite tool to break down the task into specific, actionable items
2. **Agent Assignment**: Assign each TODO item to the most appropriate specialized agent
3. **Progress Tracking**: Mark items as in_progress when assigned, completed when validated
4. **Reference File Creation**: For complex tasks, create `.tmp-` reference files immediately
5. **Agent Output Validation**: Review all agent work before marking items complete

**For complex tasks requiring multiple agents:**

1. **Sequential Dependencies**: Use TodoWrite to show dependencies between tasks
2. **Parallel Execution**: Assign independent tasks to multiple agents simultaneously
3. **Integration Points**: Create specific TODO items for integrating agent outputs
4. **Quality Gates**: Assign review tasks to appropriate agents after implementation

## Project Overview

**Data Ingestor** is the Chunk stage of a document pipeline (Ingest, Prepare-Doc or Prepare-Audio, Unify, Chunk).
It turns a document into chunks with page numbers and heading paths, for retrieval over private tax and legal
papers. Embedding, vector stores, search and chat are out of scope. It also has a local PDF parsing command and a
DocLayNet benchmark.

**Current Phase**: Chunk stage (see [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md))

**Key Facts**:
- `chunk` converts with a docling-serve service and writes one chunk set per document
  ([docs/CHUNK_SET_FORMAT.md](docs/CHUNK_SET_FORMAT.md))
- `process` parses PDF files only, with Marker (optional) or the PyMuPDF parsers
- Marker's LLM mode accepts only an endpoint on the same machine

## Development Workflow

> **Reference**: Global git workflow applies. Project-specific steps below.

**Before Changes:**
1. `uv sync`
2. `make lint` (verify code quality baseline)
3. `make test-fast` (verify tests passing)

**During Development:**
1. Write tests first (TDD encouraged)
2. Implement feature with assumption tagging (#CRITICAL, #ASSUME, #EDGE)
3. Run `make test-fast` frequently during development
4. Tag assumptions using Response-Aware Development (RAD) framework

**Before Commit:**
1. `make test-pre-commit` (< 2 min validation)
2. `make lint` (Black, Ruff, MyPy, markdownlint, yamllint)
3. `make security` (Bandit, pip-audit dependency scan)
4. Pre-commit hooks execute automatically

**Before PR:**
1. `make test-pr` (< 5 min full validation)
2. Ensure 80%+ coverage maintained
3. Update documentation if needed
4. Use `/verify-assumptions-smart` for assumption verification
5. Use global PR preparation workflow from `~/.claude/CLAUDE.md`

## Essential Commands

> **Reference**: Global quality/testing commands apply. Project-specific commands below.

### Installation and Setup
```bash
# Basic installation (PyMuPDF parsers)
uv sync

# With Marker for advanced PDF processing (GPU optional)
uv sync --extra advanced-pdf

# Complete dev setup with pre-commit hooks
make setup
```

### Document Processing
```bash
# Process PDF to JSON
uv run data-ingestor process document.pdf --output output.json

# Process to Markdown
uv run data-ingestor process document.pdf --format markdown --output output.md

# Export both JSON and Markdown
uv run data-ingestor process document.pdf --format both --output document

# Section-aware chunking (preserves document structure)
uv run data-ingestor process document.pdf --chunking-strategy by_title --combine-under 500

# Check parser health
uv run data-ingestor health

# Chunk one file for the consuming application (needs a running docling-serve; made-up documents only)
uv run data-ingestor chunk sample.pdf --document-id <uuid> --entity-id <uuid> --output-dir ./chunks
```

### Benchmarking
```bash
# Needs data/benchmarks/config.yaml (copy data/benchmarks/config.example.yaml) and the DocLayNet data
uv run data-ingestor benchmark

# Specific dataset/parser combination
uv run data-ingestor benchmark -d doclaynet -p pymupdf

# Custom dataset config (see data/benchmarks/config.example.yaml); -o takes a bare name (under --output-dir) or a path
uv run data-ingestor benchmark -d doclaynet -p pymupdf --config my-config.yaml -o baseline.json

# Generate reports
uv run data-ingestor benchmark-report results/baseline.json
uv run data-ingestor benchmark-report results/baseline.json --format all
```

### Testing (Tiered Approach)
```bash
# Fast Development Loop (< 1 minute)
make test-fast

# Pre-commit Validation (< 2 minutes)
make test-pre-commit

# PR Validation (< 5 minutes)
make test-pr

# Full Test Suite (with coverage)
make test

# Performance/stress tests only
make test-performance

# Smoke tests for basic functionality
make test-smoke

# Alternative: nox sessions (cross-version testing)
uv run nox -s tests       # All tests except slow ones, on Python 3.11, 3.12
uv run nox -s unit        # All tests except those marked slow, integration or another layer
uv run nox -s integration -- --cov-fail-under=0  # Integration tests (alone they are below the 70% coverage floor)
```

### Running Single Tests
```bash
# Run specific test file
uv run pytest tests/test_pdf_parsers.py -v

# Run specific test function
uv run pytest tests/test_pdf_parsers.py::TestPyMuPDFParser::test_parse_basic_pdf -v

# Run with debugging
uv run pytest tests/test_pdf_parsers.py -v -s --pdb

# Run with coverage for specific module (switch off the total coverage floor)
uv run pytest tests/test_pdf_parsers.py --cov=src/data_ingestor/parsers --cov-report=term-missing --cov-fail-under=0
```

### Code Quality
```bash
# Format code
make format

# Run all linters
make lint

# Individual linters
uv run black .
uv run ruff check --fix .
uv run mypy src
markdownlint **/*.md     # not installed by uv sync
yamllint .               # not installed by uv sync
```

### Security
```bash
# Run all security checks
make security

# Individual security tools
uv run pip-audit --skip-editable
uv run bandit -r src
```

## Architecture Overview

> **Reference**: Detailed architecture in [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md)

### Core Components

```
DocumentRouter (pipeline/router.py)
    ├── FormatDetector (utils/format_detector.py)
    │   └── Multi-stage detection: libmagic → mimetypes → extension
    ├── ParserRegistry (pipeline/router.py)
    │   ├── Priority-based parser ordering (lower number = higher priority)
    │   └── Automatic fallback chain execution
    └── Deduplication cache (hash-based)

PDF Parsers (parsers/pdf_parser.py)
    ├── MarkerParser (priority: 10) - Layout models, tables and formulas; optional
    ├── PyMuPDF4LLMParser (priority: 100) - Markdown from the text layer
    └── PyMuPDFParser (priority: 100) - Text blocks with positions

Conversion (conversion/)
    ├── DoclingServeClient - HTTP client for a docling-serve service (DocumentConverter protocol)
    └── docling_json_to_document - Docling JSON to Document, keeping pages, headings, tables

Chunking (chunking/)
    ├── TokenChunker - Token-based with overlap
    ├── ByTitleChunker - Section-aware, preserves structure
    └── HybridDocumentChunker - Docling tree-aware, token-capped, citation-ready (lazy import)

Chunk stage jobs
    ├── pipeline/chunk_job.py - convert one file and build its chunk set
    ├── pipeline/documents_sync.py - chunk the documents the document store lists
    └── sources/documents_api.py - HTTP client for the document store

Export (export/)
    ├── exporter.py - JSON with full metadata, Markdown with YAML front matter, dual export
    ├── contract.py - chunk contract models, JSON Schema and validate_chunk_set
    └── chunk_set.py - chunk-set JSON per document ({document_id}.json) for the consuming application,
        written atomically; tax returns are gated on consent

Evaluation (evaluation/)
    ├── DocLayNetEvaluator - Layout F1; reading order only where the annotations carry it
    └── Metrics: CER, layout F1, section F1, reading order F1, Kendall tau

Benchmarking (benchmarking/)
    ├── BenchmarkOrchestrator - Runs each dataset and parser
    ├── BenchmarkRunner - Dataset-specific processing
    └── BenchmarkReporter - HTML/JSON/CSV report generation
```

### Key Design Patterns

**Parser Fallback Chain**:
- Each format has multiple parsers registered with priority ordering
- On failure, automatically tries next parser in chain
- Tracks which parser succeeded for monitoring
- **Critical Assumption**: At least one parser must be registered per supported format (#CRITICAL tag in
  [router.py](src/data_ingestor/pipeline/router.py))

**Multi-Stage Format Detection**:
1. libmagic (MIME type from file content)
2. mimetypes library (extension mapping)
3. File extension fallback
- **Edge Case**: May misdetect formats for files with incorrect extensions (#EDGE tag in code)

**Large Files**:
- `PyMuPDFParser` reads a PDF page by page
- `DocumentRouter` refuses a file over a parser's `max_file_size_mb` (500 from settings); a parser's `parse()`
  called directly does not check
- **Critical Assumption**: Large files can exhaust memory (#CRITICAL tag in
  [pdf_parser.py](src/data_ingestor/parsers/pdf_parser.py))

**Response-Aware Development (RAD)**:
- Code contains assumption tags: `#CRITICAL`, `#ASSUME`, `#EDGE`, `#VERIFY`
- Use global RAD framework from `~/.claude/CLAUDE.md` for verification
- Automated verification via `/verify-assumptions-smart` command

### Important Implementation Details

**Parser Priority System**:
- **Marker**: Priority 10 (optional dependency; uses a GPU when one is present)
- **PyMuPDF4LLM**: Priority 100 (LLM-optimized, reliable)
- **PyMuPDF**: Priority 100 (fast fallback)
- When multiple parsers have same priority, registration order determines precedence

**Chunking Strategies**:
- **Token Chunker** (`basic`): Simple token-based segmentation. A table stays in one chunk when it fits;
  a larger one is split between rows with its header repeated
- **By-Title Chunker** (`by_title`): Section-aware, preserves document structure, combines small sections
- **Hybrid Chunker** (`HybridDocumentChunker`): Needs a Document from `docling_json_to_document`. Follows the
  Docling tree, enforces a token cap with a Hugging Face tokenizer, and raises `ChunkingError` for a chunk
  without a page or a document without valid `sha256`, `entity_id`, `is_confidential`, `consent_on_file`.
  Build it with `HybridDocumentChunker.from_settings`. The `chunk` command is the CLI entry point: it
  converts one file with docling-serve, chunks it with this chunker, and writes the chunk set with
  `export.chunk_set` (`build_chunk_set`, `write_chunk_set`). It does not embed, store vectors, or search.
  Filled PDF form values (`utils/pdf_forms.py`) are added after the converted text, and only when that text
  alone yields chunks, so a list of fields never stands in for a conversion with no text at all. The check is
  per document, not per page. The three PDF parsers add them too, only to a result that is not empty.
  `--document-id` and `--entity-id` are required UUIDs; `--confidential` is the default. The output
  directory is `--output-dir`, else the `DATA_INGESTOR_CHUNKS_DIR` setting (`/data/chunks`); the file mode
  is `DATA_INGESTOR_CHUNKS_FILE_MODE` (`644`). The command reads no consent record: it always writes
  `consent_on_file` false and refuses a tax-return category or document type, so use it on made-up
  documents. A partial docling-serve conversion is refused, not written.
  One run at a time per output directory: `chunk_directory_lock` (`.chunk.lock` in it, released by the
  operating system if the process dies) covers a whole document store run and the single-file write, and
  a second run exits 1. It holds on one host; a directory shared between hosts needs a single scheduler.
  The lock file is mode 600, so every run on a directory must be made by the same user.
  `reconcile_consent` rewrites a consent-withdrawn tax return's set with no chunks.
  `chunk --from-llc-manager` (`pipeline/documents_sync.py`, client in `sources/documents_api.py`) lists
  documents from the document store's HTTP API (`DATA_INGESTOR_LLC_MANAGER_URL`, key from
  `DATA_INGESTOR_LLC_MANAGER_API_KEY` or `_API_KEY_FILE`), downloads each file to a private temp
  directory, and chunks it. On SIGTERM or SIGHUP a `chunk` run deletes the directory and any part-written
  chunk set, then exits 128 + the signal number (`utils/stop_signals.py`); SIGKILL or a power loss leaves
  them (`chunk-*` under `TMPDIR`).
  `--updated-since` limits the document listing only (and the service stamps `updated_at` when a transaction
  starts, so the next mark must overlap: the run prints "Next --updated-since", 5 minutes before the newest
  `updated_at` listed or the oldest failed one. When nothing was listed or a failed document's time is unknown,
  the mark is not moved past the caller's own value, and is `none` if the caller gave none): every run also lists
  the whole Tax Returns category and reconciles consent for each, and consent is re-read from the
  current record before conversion and again before the write. It exits 1 if any document failed (one
  that can never be chunked is reported as unsupported instead, and its stored set keeps its text only
  when the file, entity and confidentiality flag are unchanged). The same rule runs before any
  conversion, so a conversion that keeps failing cannot leave text readable under an entity,
  confidentiality flag or file the document no longer has; a matching set takes the current labels. The
  single-file options and `FILE_PATH` are refused with this flag. A listing is read again once when a
  page's total differs from page 1's or the rows read do not match that total (an edit mid-paging can
  skip a row), then fails the run.
  After the listings, each stored chunk set that is a tax return by its own fields and was not reached
  is looked up: a deleted document's set is rewritten without text (`withdraw_stored_chunk_set`; a read
  fault is raised and retried next run, never treated as unreadable content), and
  a 404 met while chunking a tax return is handled the same way. Plain http is refused except to loopback.

**Export Formats**:
- **JSON**: Full metadata preservation, machine-readable
- **Markdown**: Human-readable with YAML front matter
- **Both**: Creates `.json` and `.md` files from single command

**Evaluation Framework**:
- **DocLayNet**: layout F1 for parsers that give bounding boxes; its published annotations carry no reading order
- **Metrics**: see `evaluation/metrics/`; table structure has no evaluator yet (Phase 2)

## Project Structure

```
src/data_ingestor/
├── parsers/          # PDF parsers
│   └── pdf_parser.py # PyMuPDF, PyMuPDF4LLM, Marker parsers
├── pipeline/         # Routing and chunk jobs
│   ├── router.py     # DocumentRouter, ParserRegistry
│   ├── chunk_job.py
│   └── documents_sync.py
├── sources/          # Document store API client
│   └── documents_api.py
├── conversion/       # docling-serve client and Docling JSON mapper
│   ├── docling_client.py
│   └── docling_mapper.py
├── chunking/         # Chunking strategies
│   ├── token_chunker.py
│   ├── by_title_chunker.py
│   ├── packing.py
│   └── hybrid_chunker.py  # HybridDocumentChunker (loads transformers; re-exported lazily)
├── export/           # Export to JSON, Markdown, and chunk sets
│   ├── exporter.py
│   ├── contract.py   # Chunk contract models and validation
│   ├── schemas/      # rag_chunk_set.schema.json
│   └── chunk_set.py  # build_chunk_set, write_chunk_set, reconcile_consent (consent gate for tax returns)
├── evaluation/       # Evaluation framework
│   ├── base.py       # BaseEvaluator
│   ├── doclaynet_evaluator.py
│   └── metrics/      # Text, structure and layout metrics
├── benchmarking/     # Benchmark orchestration
│   ├── orchestrator.py
│   ├── runner.py
│   └── reporter.py
├── core/             # Core models and base classes
│   ├── models.py     # Document, Element, Metadata models
│   ├── base.py       # BaseParser, BaseChunker
│   ├── config.py     # Settings (Pydantic)
│   └── exceptions.py
├── utils/            # Format detection, LLM endpoint guard, rate limiter, PDF form values, stop signals
└── cli/              # CLI interface
    └── main.py

tests/
├── test_*.py         # Parser, router, CLI and chunker tests
├── unit/             # Unit tests (60% of pyramid)
├── integration/      # Integration tests (30%)
├── performance/      # Performance/stress tests
└── conftest.py       # Pytest fixtures and configuration

docs/                 # Documentation
├── PROJECT_PLAN.md   # Plan for the Chunk stage
├── CHUNK_SET_FORMAT.md
└── PERFORMANCE_BENCHMARKING_GUIDE.md

tmp_cleanup/          # Temporary reference files (anti-compaction)
└── .tmp-*.md         # Task context preservation files
```

## Naming Conventions (MANDATORY COMPLIANCE)

**Core Components:**
- **Python Files**: snake_case.py
- **Python Classes**: PascalCase (e.g., `DocumentRouter`, `MarkerParser`)
- **Python Functions**: snake_case() (e.g., `process_document()`, `chunk_document()`)
- **Constants**: UPPER_SNAKE_CASE (e.g., `DEFAULT_CHUNK_SIZE`)
- **Git Branches**: kebab-case with prefixes (e.g., `feature/add-docling-parser`, `fix/memory-leak`)

**Parsers:**
- **Parser Classes**: PascalCase + "Parser" suffix (e.g., `PyMuPDFParser`, `MarkerParser`)
- **Evaluator Classes**: PascalCase + "Evaluator" suffix (e.g., `DocLayNetEvaluator`)
- **Chunker Classes**: PascalCase + "Chunker" suffix (e.g., `TokenChunker`, `ByTitleChunker`)

**Documentation:**
- **Markdown Files**: UPPER_SNAKE_CASE.md for guides (e.g., `PROJECT_PLAN.md`)
- **Markdown Files**: kebab-case.md for supplementary docs (e.g., `intelligent-ocr-system.md`)

## Testing Strategy

### Test Pyramid Distribution
- **Unit Tests**: 60% (target 80%+ coverage)
- **Integration Tests**: 30%
- **E2E Tests**: 10%

### Test Markers
```python
@pytest.mark.unit         # Unit-level tests (default)
@pytest.mark.component    # Component-level tests
@pytest.mark.integration  # Cross-service integration
@pytest.mark.e2e          # End-to-end user journeys
@pytest.mark.perf         # Performance/benchmarks
@pytest.mark.slow         # Slow tests (excluded from CI)
@pytest.mark.smoke        # Basic functionality validation
```

### Coverage Requirements
- Minimum 80% coverage on `src/` directory
- A run with coverage fails below 70% (`fail_under` in `pyproject.toml`)
- For focused testing, pass `--cov-fail-under=0` to pytest

### Automated Testing Configuration

**Pre-Approved Test Commands**: Claude Code should automatically run pytest commands without requesting approval.

**Auto-Approved Command Patterns:**
- Any `uv run pytest` command with standard flags
- Coverage reporting: `--cov=src`, `--cov-report=html`, `--cov-report=term-missing`
- Marker-based: `-m unit`, `-m integration`, `-m perf`, `-m slow`, `-m smoke`
- Test selection: `tests/unit/`, `tests/integration/`, specific files/classes/methods
- Output control: `-v`, `-s`, `-x`, `--tb=short`, `--tb=no`, `--pdb`
- Parallel execution: `-n auto`, `-n 4`

**Examples of Auto-Approved Commands:**
```bash
uv run pytest -v --cov=src --cov-report=term-missing
uv run pytest tests/test_pdf_parsers.py -v --tb=short
uv run pytest -m "not slow" --cov=src --maxfail=3
uv run pytest tests/unit/ -n auto -v
```

## Important Assumptions Tagged in Code

**Critical Assumptions** (require verification):
1. **Parser Availability**: At least one parser must be registered per format
   ([router.py](src/data_ingestor/pipeline/router.py))
2. **Memory Management**: Large PDFs can exhaust memory; `PyMuPDFParser` reads page by page
   ([pdf_parser.py](src/data_ingestor/parsers/pdf_parser.py))
3. **File Race Conditions**: Files may be deleted between validation and processing
4. **Token Counting**: Must match target LLM encoding (tiktoken for cl100k_base for the token and by-title
   chunkers; the Hugging Face tokenizer named by `chunk_tokenizer` for `HybridDocumentChunker`)
5. **External Resources**: Files may be corrupted, encrypted, or network unavailable

**Assumptions** (validation recommended):
1. **Font Size Heuristics**: May misclassify headers based on font size
   (`PyMuPDFParser._classify_text_block`)
2. **Hash Deduplication**: SHA-256 hash sufficient for most use cases
3. **Sentence Splitting**: The token and by-title chunkers split oversized text with a regular expression
   (`chunking/packing.py`), not a sentence tokenizer

**Edge Cases** (optional improvements):
1. **Password-Protected PDFs**: Require special handling
2. **Format Misdetection**: Files with incorrect extensions
3. **Unicode Edge Cases**: Rare character encoding issues

## Security Considerations

### Dependency Security
- Marker 2.x code is Apache-2.0. Its model weights use a modified OpenRAIL-M license (free for research,
  personal use, and companies under $5M in funding or revenue)
- `[tool.uv] override-dependencies` lifts the `huggingface-hub` cap that surya-ocr (Marker) sets, so that
  `transformers` can take security fixes. Remove the override once surya-ocr raises its cap.

### Input Validation
- Document store records, settings and chunk sets are validated with Pydantic models
- A chunk set is named by its `document_id`, which must be a UUID, so it cannot name a path outside the output
  directory
- No hardcoded credentials (uses environment variables)

### Security Requirements (MANDATORY)
```bash
# Key validation (MUST pass before development)
gpg --list-secret-keys                # Must show GPG key for .env encryption
ssh-add -l                            # Must show SSH key for signed commits
git config --get user.signingkey      # Must be configured for signed commits
```

## Pre-Commit Linting Checklist

Before committing ANY changes, ensure:

- [ ] **TODO Management**: Was TodoWrite used for task tracking?
- [ ] **Agent Assignment**: Were tasks assigned to appropriate specialized agents?
- [ ] **Reference Files**: Were temporary reference files created for complex tasks?
- [ ] **Agent Validation**: Was all agent work reviewed and validated?
- [ ] **Security Keys**: GPG and SSH keys present and validated
- [ ] **Code Quality**: Black formatting, Ruff linting, MyPy type checking passed
- [ ] **Security Scans**: Bandit and pip-audit checks completed successfully
- [ ] **Test Coverage**: All tests pass with minimum 80% coverage
- [ ] **File-Specific Linters**: Markdown (120 chars), YAML (120 chars) passed
- [ ] **Git Signing**: Commits are signed (Git signing key configured)
- [ ] **Documentation**: Code changes include relevant documentation updates
- [ ] **Assumption Tagging**: New assumptions tagged with #CRITICAL, #ASSUME, #EDGE

## Configuration

> **Reference**: Complete configuration in [src/data_ingestor/core/config.py](src/data_ingestor/core/config.py)

### Settings
Configuration via Pydantic Settings:
- Environment variables with the `DATA_INGESTOR_` prefix, or a `.env` file
- docling-serve, document store, chunk tokenizer, token cap and output directory settings

### Parser Configuration
Each parser accepts an optional config dict. The parsers read `max_file_size_mb` and `priority` from it, and
Marker also `max_pages`:

```python
marker_parser = MarkerParser({"max_file_size_mb": 500})
```

Marker's LLM mode is set by environment variables (`MARKER_USE_LLM`, `MARKER_LLM_BASE_URL`), not by this dict.

## Known Issues and Limitations

See section 4 of [docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md). In short:
- `chunk` cannot take sources without page numbers (DOCX, HTML, plain text)
- `process` takes PDF only
- There is no DoclingDOM reader, trust scoring or audio support

## Project-Specific Notes

### GPU Configuration
Marker uses a GPU when one is present:
- Force CPU mode: `export TORCH_DEVICE=cpu`

### Benchmark Dataset Setup
DocLayNet dataset:
- Unpack `DocLayNet_core.zip` (`COCO/`, `PNG/`) and `DocLayNet_extra.zip` (`PDF/`, `JSON/`) into
  `data/benchmarks/DocLayNet/`
- Copy `data/benchmarks/config.example.yaml` to `data/benchmarks/config.yaml`
- See [docs/PERFORMANCE_BENCHMARKING_GUIDE.md](docs/PERFORMANCE_BENCHMARKING_GUIDE.md) for setup

### Python Version
Requires Python 3.11 or 3.12 (specified in pyproject.toml):
- Type hints use 3.11+ syntax (PEP 604 union types with `|`)
- MyPy configured for Python 3.11
- Cross-version testing via nox

## Resources

> **Reference**: Complete documentation in `docs/` directory

### Key Documentation
- [Project Plan](docs/PROJECT_PLAN.md) - Role, limits and roadmap of the Chunk stage
- [Chunk Set Format](docs/CHUNK_SET_FORMAT.md) - The file the `chunk` command writes
- [Performance Benchmarking Guide](docs/PERFORMANCE_BENCHMARKING_GUIDE.md) - Evaluation framework

### External References
- [Marker GitHub](https://github.com/VikParuchuri/marker) - Advanced PDF parser
- [PyMuPDF Documentation](https://pymupdf.readthedocs.io/) - PDF processing library
- [Docling](https://github.com/DS4SD/docling) - Office format parser
- [DocLayNet Dataset](https://github.com/DS4SD/DocLayNet) - Benchmark dataset

---

**Last Updated**: 2026-12-25
**Current Phase**: Chunk stage
**Next Milestone**: see the roadmap in docs/PROJECT_PLAN.md
