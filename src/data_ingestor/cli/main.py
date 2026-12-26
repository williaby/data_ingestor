"""Command-line interface for document processing."""

import logging
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from data_ingestor.benchmarking import BenchmarkOrchestrator, BenchmarkReporter
from data_ingestor.chunking import ByTitleChunker, TokenChunker
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ConversionError
from data_ingestor.core.models import DocumentFormat, ProcessingStatus
from data_ingestor.export.exporter import DocumentExporter, OutputFormat
from data_ingestor.parsers.pdf_parser import MarkerParser, PyMuPDF4LLMParser, PyMuPDFParser
from data_ingestor.pipeline.router import DocumentRouter
from data_ingestor.utils.stop_signals import ending_on_stop_signals


def setup_logging(debug: bool = False) -> Console:
    """Set up logging configuration and return console instance.

    Args:
        debug: Enable debug logging

    Returns:
        Console instance for this CLI invocation
    """
    # Create console per invocation for thread-safety
    console = Console()
    level = logging.DEBUG if debug else logging.INFO

    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True)],
    )

    return console


@click.group()
@click.option("--debug", is_flag=True, help="Enable debug logging")
@click.pass_context
def cli(ctx: click.Context, debug: bool) -> None:
    """Data Ingestor - RAG Data Ingestion Pipeline.

    Process documents (PDF, DOCX, Web, Video) into RAG-ready chunks.
    """
    console = setup_logging(debug)
    ctx.ensure_object(dict)
    ctx.obj["debug"] = debug
    ctx.obj["settings"] = Settings()
    ctx.obj["console"] = console


@cli.command()
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--output", "-o", type=click.Path(), help="Output file path (for 'both' format, creates .json and .md)")
@click.option(
    "--format",
    "-f",
    type=click.Choice(["json", "markdown", "both", "text"]),
    default="json",
    help="Output format (both exports JSON and Markdown)",
)
@click.option("--chunk-size", type=int, default=1000, help="Chunk size in tokens")
@click.option(
    "--chunk-overlap",
    type=int,
    default=None,
    help="Chunk overlap in tokens  [default: 200, or a fifth of a smaller --chunk-size]",
)
@click.option(
    "--chunking-strategy",
    type=click.Choice(["basic", "by_title"]),
    default="basic",
    help="Chunking strategy (basic: token-based, by_title: section-aware)",
)
@click.option("--combine-under", type=int, help="Combine sections under N characters (by_title only)")
@click.option("--include-chunks", is_flag=True, help="Include chunks in markdown output")
@click.pass_context
def process(
    ctx: click.Context,
    file_path: str,
    output: str | None,
    format: str,
    chunk_size: int,
    chunk_overlap: int | None,
    chunking_strategy: str,
    combine_under: int | None,
    include_chunks: bool,
) -> None:
    """Process a single document.

    Examples:
        # Export as JSON
        data-ingestor process document.pdf --output output.json

        # Export as Markdown
        data-ingestor process document.pdf --format markdown --output output.md

        # Export both JSON and Markdown
        data-ingestor process document.pdf --format both --output document
    """
    settings: Settings = ctx.obj["settings"]
    console: Console = ctx.obj["console"]
    exporter = DocumentExporter()

    try:
        # Initialize router
        router = DocumentRouter(settings)

        # Register PDF parsers (in priority order: Marker → PyMuPDF4LLM → PyMuPDF)
        # Skip Marker parser in test environment to avoid slow PyTorch loading
        skip_marker = os.getenv("SKIP_MARKER_PARSER", "").lower() in ("1", "true", "yes")

        if not skip_marker:
            try:
                marker_parser = MarkerParser(settings.get_parser_config("marker"))
                # Marker has priority 10 (highest quality, optional)
                router.parser_registry.register(marker_parser, [DocumentFormat.PDF])
            except Exception:
                # Marker is optional, gracefully skip if unavailable
                pass

        pymupdf4llm_parser = PyMuPDF4LLMParser(settings.get_parser_config("pymupdf4llm"))
        pymupdf_parser = PyMuPDFParser(settings.get_parser_config("pymupdf"))

        # PyMuPDF4LLM has priority 100 (LLM-optimized, reliable)
        router.parser_registry.register(pymupdf4llm_parser, [DocumentFormat.PDF])
        # PyMuPDF has priority 100 (fast fallback)
        router.parser_registry.register(pymupdf_parser, [DocumentFormat.PDF])

        console.print("[bold blue]Processing document:[/bold blue]", Text(str(file_path)))

        # Process document
        document, result = router.process_document(source_path=file_path)

        if not result.success:
            console.print("[bold red]Error:[/bold red]", Text(str(result.error_message)))
            sys.exit(1)

        if document.status is ProcessingStatus.REQUIRES_REVIEW:
            console.print(f"[bold yellow]![/bold yellow] Parsed with {result.parser_name}, but needs review")
        else:
            console.print(f"[bold green]✓[/bold green] Parsed with {result.parser_name}")
        console.print(f"[dim]Processing time: {result.processing_time:.2f}s[/dim]")
        console.print(f"[dim]Elements extracted: {len(document.elements)}[/dim]")
        for warning in result.warnings:
            console.print(f"[yellow]Warning:[/yellow] {escape(warning)}")

        # Chunk document
        if document.elements:
            console.print("\n[bold blue]Chunking document...[/bold blue]")

            # Select chunking strategy
            chunker: ByTitleChunker | TokenChunker
            if chunking_strategy == "by_title":
                chunker = ByTitleChunker(
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    combine_text_under_n_chars=combine_under,
                )
                console.print("[dim]Using by_title strategy (section-aware)[/dim]")
            else:
                chunker = TokenChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
                console.print("[dim]Using basic strategy (token-based)[/dim]")

            chunks = chunker.chunk_document(document)
            document.chunks = chunks

            console.print(f"[bold green]✓[/bold green] Created {len(chunks)} chunks")

            # Display chunk statistics
            if chunks:
                total_tokens = sum(c.token_count or 0 for c in chunks)
                avg_tokens = total_tokens / len(chunks) if chunks else 0
                console.print(f"[dim]Total tokens: {total_tokens}[/dim]")
                console.print(f"[dim]Average tokens per chunk: {avg_tokens:.0f}[/dim]")

        # Output results
        if output:
            output_format = OutputFormat(format)

            exporter.export(document, output_format, output, include_chunks=include_chunks)

            if format == "both":
                json_path, markdown_path = exporter.both_paths(output)
                console.print("\n[bold green]✓[/bold green] JSON output saved to", Text(str(json_path)))
                console.print("[bold green]✓[/bold green] Markdown output saved to", Text(str(markdown_path)))
            elif format == "markdown" and include_chunks:
                console.print("\n[bold green]✓[/bold green] Markdown output saved to", Text(str(output)))
            else:
                console.print("\n[bold green]✓[/bold green] Output saved to", Text(str(output)))
        else:
            # Display preview
            _display_preview(document, console)

    except Exception as e:
        console.print("[bold red]Error:[/bold red]", Text(str(e)))
        if ctx.obj["debug"]:
            console.print_exception()
        sys.exit(1)


def _uuid_option(_ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    """Click callback: accept a UUID and return it in canonical lowercase form."""
    if value is None:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        msg = f"{param.human_readable_name} must be a UUID"
        raise click.BadParameter(msg) from exc


def _date_option(_ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    """Click callback: accept a YYYY-MM-DD date."""
    if value is None:
        return None
    try:
        parsed: date | None = date.fromisoformat(value)
    except ValueError:
        parsed = None
    # Python 3.11 also accepts week dates and basic forms, so require the canonical spelling.
    if parsed is None or parsed.isoformat() != value:
        msg = f"{param.human_readable_name} must be a date as YYYY-MM-DD"
        raise click.BadParameter(msg)
    return value


def _updated_since_option(_ctx: click.Context, param: click.Parameter, value: str | None) -> datetime | None:
    """Click callback: accept an ISO 8601 date or date and time; no zone means UTC."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        msg = f"{param.human_readable_name} must be an ISO 8601 date or date and time"
        raise click.BadParameter(msg) from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


_SINGLE_FILE_OPTIONS = (
    "document_id",
    "trace_id",
    "entity_id",
    "document_type",
    "category",
    "confidential",
    "title",
    "document_date",
)


@cli.command()
@click.argument("file_path", required=False, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--document-id", callback=_uuid_option, help="Document UUID from the document store")
@click.option(
    "--trace-id",
    callback=_uuid_option,
    help="Pipeline trace UUID (derived from the document ID when omitted)",
)
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for the chunk set (default: DATA_INGESTOR_CHUNKS_DIR, else /data/chunks)",
)
@click.option(
    "--entity-id",
    callback=_uuid_option,
    help="Owning entity UUID, carried onto every chunk",
)
@click.option("--document-type", help="Document type, carried onto every chunk")
@click.option("--category", help="Document category, carried onto every chunk")
@click.option(
    "--confidential/--not-confidential",
    default=None,
    help="Access flag carried onto every chunk (default: confidential)",
)
@click.option("--title", help="Document title, carried onto every chunk")
@click.option(
    "--document-date",
    callback=_date_option,
    help="Document date (YYYY-MM-DD), carried onto every chunk",
)
@click.option(
    "--from-llc-manager",
    is_flag=True,
    help="Chunk the documents listed by the document store API instead of one file",
)
@click.option(
    "--updated-since",
    callback=_updated_since_option,
    help="With --from-llc-manager: only documents updated at or after this ISO 8601 time",
)
@click.pass_context
def chunk(
    ctx: click.Context,
    file_path: Path | None,
    document_id: str | None,
    trace_id: str | None,
    output_dir: Path | None,
    entity_id: str | None,
    document_type: str | None,
    category: str | None,
    confidential: bool | None,
    title: str | None,
    document_date: str | None,
    from_llc_manager: bool,
    updated_since: datetime | None,
) -> None:
    """Convert one file with docling-serve, chunk it, and write its chunk set.

    This is the Chunk stage only: it writes ``{document-id}.json`` and stops. It
    does not embed, store vectors, or search. Use made-up documents with the
    single-file form: it does not read the document store manifest, so it always
    writes ``consent_on_file`` false and refuses a tax-return category or
    document type (as the labels are spelled in ``is_tax_return``) before
    converting anything. A conversion docling-serve reports as partial is not
    written.

    With ``--from-llc-manager`` it instead lists documents from the document
    store API (DATA_INGESTOR_LLC_MANAGER_URL and an API key from
    DATA_INGESTOR_LLC_MANAGER_API_KEY or DATA_INGESTOR_LLC_MANAGER_API_KEY_FILE),
    downloads each file, and chunks it. Every run also checks consent on every
    tax return, whatever ``--updated-since`` says, and rewrites a withdrawn
    document's chunk set without text. It exits 1 if any document failed, and
    prints the value to pass as --updated-since next time. A document that can
    never be chunked is listed as unsupported, which is not a failure.

    Example:
        data-ingestor chunk sample.pdf --document-id 0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8
        --entity-id 11111111-1111-4111-8111-111111111111 --output-dir ./chunks

        data-ingestor chunk --from-llc-manager --updated-since 2026-01-01 --output-dir ./chunks
    """
    settings: Settings = ctx.obj["settings"]
    console: Console = ctx.obj["console"]
    target_dir = output_dir or Path(settings.chunks_dir)
    if from_llc_manager:
        given = {name: value for name, value in ctx.params.items() if name in _SINGLE_FILE_OPTIONS}
        if file_path is not None or any(value is not None for value in given.values()):
            msg = "--from-llc-manager takes its documents from the API, so it cannot be combined with FILE_PATH or a per-file option"
            raise click.UsageError(msg)
        with ending_on_stop_signals():
            _chunk_from_llc_manager(settings, console, target_dir, updated_since)
        return
    if updated_since is not None:
        msg = "--updated-since needs --from-llc-manager"
        raise click.UsageError(msg)
    if file_path is None:
        msg = "Missing argument 'FILE_PATH'."
        raise click.UsageError(msg)
    if document_id is None or entity_id is None:
        missing = "--document-id" if document_id is None else "--entity-id"
        msg = f"Missing option '{missing}'."
        raise click.UsageError(msg)
    job = _FileJob(
        file_path=file_path,
        document_id=document_id,
        trace_id=trace_id,
        labels={
            "entity_id": entity_id,
            "document_type": document_type,
            "category": category,
            "is_confidential": True if confidential is None else confidential,
            "title": title,
            "document_date": document_date,
        },
    )
    with ending_on_stop_signals():
        _chunk_one_file(settings, console, target_dir, job)


@dataclass(frozen=True)
class _FileJob:
    """One local file to chunk, with the labels given on the command line."""

    file_path: Path
    document_id: str
    trace_id: str | None
    labels: dict[str, Any]


def _chunk_one_file(settings: Settings, console: Console, output_dir: Path, job: _FileJob) -> None:
    """Chunk one local file with the labels given on the command line."""
    from pydantic import ValidationError

    from data_ingestor.core.exceptions import ChunkingError
    from data_ingestor.export import ChunkDirectoryBusyError, chunk_directory_lock, is_tax_return, write_chunk_set
    from data_ingestor.pipeline.chunk_job import build_document_chunk_set, file_sha256
    from data_ingestor.pipeline.documents_sync import failure_reason

    if is_tax_return(job.labels):
        # #CRITICAL: Security: a file labelled as a tax return is never converted here, since this
        # command has no consent record; an unlabelled or differently labelled file is not detected
        # #VERIFY: tests/unit/test_chunk_set.py::test_cli_chunk_refuses_tax_return
        console.print("[bold red]Error:[/bold red] tax returns are chunked only with consent on file")
        sys.exit(1)
    try:
        document_fields = {
            "sha256": file_sha256(job.file_path),
            **job.labels,
            # No document store record is read here, so consent is never on file.
            "consent_on_file": False,
        }
        console.print(f"[bold blue]Converting:[/bold blue] {job.file_path.name}")
        chunk_set = build_document_chunk_set(
            settings,
            job.file_path,
            document_id=job.document_id,
            document_fields=document_fields,
            trace_id=job.trace_id,
        )
        # Locked for the write only: this command reads nothing from the directory, and holding it
        # while the file converts would turn away a document store run.
        with chunk_directory_lock(output_dir):
            target = write_chunk_set(chunk_set, output_dir, file_mode=int(settings.chunks_file_mode, 8))
    except (ConversionError, ChunkingError, ChunkDirectoryBusyError, OSError, ValueError) as exc:
        # pydantic's ValidationError is a ValueError whose text repeats the rejected input
        reason = failure_reason(exc) if isinstance(exc, ValidationError) else str(exc)
        # escaped: a path with square brackets would be read as markup, and can fail to print
        console.print(f"[bold red]Error:[/bold red] {escape(reason)}")
        sys.exit(1)
    except Exception as exc:
        # A converter or chunker library error can quote document text, so only its type is shown.
        console.print(f"[bold red]Error:[/bold red] {failure_reason(exc)}")
        sys.exit(1)

    console.print(f"[bold green]Wrote {chunk_set['total_chunks']} chunks:[/bold green] {escape(str(target))}")


def _chunk_from_llc_manager(
    settings: Settings,
    console: Console,
    output_dir: Path,
    updated_since: datetime | None,
) -> None:
    """Chunk the documents the document store lists, then report by document ID."""
    from data_ingestor.core.exceptions import ConfigurationError, DocumentSourceError
    from data_ingestor.export import ChunkDirectoryBusyError
    from data_ingestor.pipeline.documents_sync import failure_reason, sync_documents
    from data_ingestor.sources import DocumentsApiClient

    try:
        client = DocumentsApiClient.from_settings(settings)
    except ConfigurationError as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}", soft_wrap=True)
        sys.exit(1)
    except OSError as exc:
        # the TLS trust store (SSL_CERT_FILE and the like) is read here
        reason = escape(failure_reason(exc))
        console.print(f"[bold red]Error:[/bold red] cannot set up the documents API client: {reason}", soft_wrap=True)
        sys.exit(1)

    try:
        with client:
            report = sync_documents(client, settings, output_dir, updated_since=updated_since)
    except (DocumentSourceError, ChunkDirectoryBusyError) as exc:
        console.print(f"[bold red]Error:[/bold red] {escape(str(exc))}", soft_wrap=True)
        sys.exit(1)
    except OSError as exc:
        # Per-document file errors are in the report; this is the directory or its lock.
        console.print(
            f"[bold red]Error:[/bold red] cannot use the chunk directory (check who owns it and its .chunk.lock): "
            f"{escape(failure_reason(exc))}",
            soft_wrap=True,
        )
        sys.exit(1)

    for document_id, reason in report.unsupported:
        console.print(f"[bold yellow]Unsupported[/bold yellow] {document_id}: {escape(reason)}", soft_wrap=True)
    for document_id, reason in report.failed:
        console.print(f"[bold red]Failed[/bold red] {document_id}: {escape(reason)}", soft_wrap=True)
    newest = report.newest_updated_at.isoformat() if report.newest_updated_at else "none"
    console.print(
        f"Chunked {len(report.chunked)}, withdrawn {len(report.withdrawn)}, "
        f"skipped {len(report.skipped)}, unchanged {len(report.unchanged)}, "
        f"unsupported {len(report.unsupported)}, failed {len(report.failed)}",
        soft_wrap=True,
    )
    console.print(f"Newest updated_at listed: {newest}", soft_wrap=True)
    # Safe to pass as it stands, after a failed run too: it already overlaps the newest value by the
    # margin a late commit needs, and it does not pass a failed document.
    mark = report.next_updated_since
    advice = mark.isoformat() if mark else "none (run without --updated-since)"
    console.print(f"Next --updated-since: {advice}", soft_wrap=True)
    if not report.ok:
        sys.exit(1)


@cli.command()
@click.pass_context
def health(ctx: click.Context) -> None:
    """Check health of all parsers."""
    settings: Settings = ctx.obj["settings"]
    console: Console = ctx.obj["console"]

    router = DocumentRouter(settings)

    # Register all PDF parsers
    # Skip Marker parser in test environment to avoid slow PyTorch loading
    skip_marker = os.getenv("SKIP_MARKER_PARSER", "").lower() in ("1", "true", "yes")

    if not skip_marker:
        try:
            marker_parser = MarkerParser(settings.get_parser_config("marker"))
            router.parser_registry.register(marker_parser, [DocumentFormat.PDF])
        except Exception:
            # Marker is optional, gracefully skip if unavailable
            pass

    pymupdf4llm_parser = PyMuPDF4LLMParser(settings.get_parser_config("pymupdf4llm"))
    pymupdf_parser = PyMuPDFParser(settings.get_parser_config("pymupdf"))

    router.parser_registry.register(pymupdf4llm_parser, [DocumentFormat.PDF])
    router.parser_registry.register(pymupdf_parser, [DocumentFormat.PDF])

    # Get health status
    health_status = router.parser_registry.health_check()

    # Display results
    table = Table(title="Parser Health Status")
    table.add_column("Format", style="cyan")
    table.add_column("Parser", style="magenta")
    table.add_column("Status", style="green")

    for format_name, parsers in health_status.items():
        for parser in parsers:
            status = "✓ Healthy" if parser["healthy"] else "✗ Unhealthy"
            status_style = "green" if parser["healthy"] else "red"
            error = parser.get("error", "")

            table.add_row(
                format_name,
                parser["name"],
                f"[{status_style}]{status}[/{status_style}]",
            )

            if error:
                console.print(f"  [red]Error:[/red] {error}")

    console.print(table)


@cli.command()
@click.option(
    "--datasets",
    "-d",
    multiple=True,
    help="Datasets to benchmark (doclaynet only in Phase 1b). Default: doclaynet",
)
@click.option(
    "--parsers",
    "-p",
    multiple=True,
    help="Parsers to test (pymupdf, pymupdf4llm). Default: all",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output JSON file: a path, or a name inside --output-dir (default: timestamp-based)",
)
@click.option(
    "--output-dir",
    type=click.Path(),
    default="results",
    help="Output directory for results",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Dataset config YAML (default: data/benchmarks/config.yaml, see config.example.yaml beside it)",
)
@click.pass_context
def benchmark(
    ctx: click.Context,
    datasets: tuple[str, ...],
    parsers: tuple[str, ...],
    output: str | None,
    output_dir: str,
    config_path: Path | None,
) -> None:
    """Run comprehensive benchmark on DocLayNet dataset (Phase 1b baseline).

    Examples:
        # Run benchmark on DocLayNet
        data-ingestor benchmark

        # Benchmark with specific dataset
        data-ingestor benchmark -d doclaynet

        # Test specific parsers
        data-ingestor benchmark -p pymupdf -p pymupdf4llm

        # Name the output file
        data-ingestor benchmark -d doclaynet -p pymupdf -o baseline.json

        # Use another dataset config
        data-ingestor benchmark --config my-config.yaml
    """
    console: Console = ctx.obj["console"]

    try:
        console.print("\n[bold blue]🚀 Starting Benchmark Run[/bold blue]\n")

        # Convert tuples to lists
        dataset_list = list(datasets) if datasets else None
        parser_list = list(parsers) if parsers else None

        # Initialize orchestrator
        orchestrator = BenchmarkOrchestrator(
            datasets=dataset_list,
            parsers=parser_list,
            output_dir=output_dir,
            config_path=config_path,
        )

        console.print(f"[cyan]Datasets:[/cyan] {', '.join(orchestrator.config.datasets)}")
        console.print(f"[cyan]Parsers:[/cyan] {', '.join(orchestrator.config.parsers)}\n")

        # Find out now, not after the run, that the results have nowhere to go
        if output:
            target = orchestrator.output_path(output)
            if target.is_dir():
                raise ValueError(f"--output names a directory, not a file: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)

        # Run benchmark
        with console.status("[bold green]Running benchmarks..."):
            results = orchestrator.run()

        # Save results
        saved_path = orchestrator.save_results(results, output or None)

        # One parser's successes must not hide another that measured nothing
        overall = results.get("overall", {})
        failures = _parsers_without_a_success(results)
        if not failures and not overall.get("total_successful"):
            failures = ["No document succeeded."]
        if failures:
            for failure in failures:
                console.print(f"\n[bold red]Error:[/bold red] {escape(failure)}")
            console.print(f"[cyan]Per-document errors saved to:[/cyan] {saved_path}")
            sys.exit(1)

        _print_benchmark_summary(console, results, saved_path)

    except Exception as e:
        console.print("\n[bold red]Error:[/bold red]", Text(str(e)))
        if ctx.obj["debug"]:
            console.print_exception()
        sys.exit(1)


def _print_benchmark_summary(console: Console, results: dict[str, Any], saved_path: Path) -> None:
    """Print what a benchmark run that succeeded measured and where it saved it."""
    overall = results.get("overall", {})
    console.print("\n[bold green]✓ Benchmark Complete[/bold green]\n")

    console.print(f"[cyan]Total Documents:[/cyan] {overall.get('total_documents', 0)}")
    console.print(f"[cyan]Success Rate:[/cyan] {overall.get('success_rate', 0):.1%}")
    throughput = overall.get("throughput_docs_per_hour", 0)
    console.print(f"[cyan]Run throughput (parse + scoring):[/cyan] {throughput:.1f} docs/hr")
    console.print(f"[cyan]Total Time:[/cyan] {overall.get('total_time', 0) / 60:.1f} minutes")
    console.print(f"\n[cyan]Results saved to:[/cyan] {saved_path}")

    for dataset_name, parser_name, parser in _parser_runs(results):
        if not parser.get("aggregated", {}).get("mean_metrics"):
            console.print(
                f"[yellow]No accuracy metric for {escape(parser_name)} on {escape(dataset_name)}: "
                "only its parse time and success rate were measured.[/yellow]",
            )

    console.print("\n[dim]Generate reports with:[/dim]")
    console.print(f"[dim]  data-ingestor benchmark-report {saved_path}[/dim]")


def _parser_runs(results: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """Each dataset and parser of a benchmark run, with what that parser did on it."""
    return [
        (dataset_name, parser_name, parser)
        for dataset_name, dataset in results.get("datasets", {}).items()
        for parser_name, parser in dataset.get("parsers", {}).items()
    ]


def _parsers_without_a_success(results: dict[str, Any]) -> list[str]:
    """One message, with its first document error, for each parser that succeeded on no document."""
    messages = []
    for dataset_name, parser_name, parser in _parser_runs(results):
        if parser.get("aggregated", {}).get("successful_documents"):
            continue
        error = next((document["error"] for document in parser.get("results", []) if document.get("error")), "")
        messages.append(f"No document succeeded for {parser_name} on {dataset_name}. {error}".rstrip())
    return messages


@cli.command()
@click.argument("results_file", type=click.Path(exists=True))
@click.option(
    "--format",
    "-f",
    type=click.Choice(["html", "json", "csv", "all"]),
    default="html",
    help="Report format",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output file path (auto-generated if not specified)",
)
@click.pass_context
def benchmark_report(
    ctx: click.Context,
    results_file: str,
    format: str,
    output: str | None,
) -> None:
    """Generate reports from benchmark results.

    Examples:
        # Generate HTML report
        data-ingestor benchmark-report results/baseline.json

        # Generate all formats
        data-ingestor benchmark-report results/baseline.json --format all

        # Custom output location
        data-ingestor benchmark-report results/baseline.json -o reports/my_report.html
    """
    console: Console = ctx.obj["console"]

    try:
        console.print("\n[bold blue]📊 Generating Report[/bold blue]\n")
        console.print(f"[cyan]Input:[/cyan] {results_file}")
        console.print(f"[cyan]Format:[/cyan] {format}\n")

        # Load results
        import json

        with open(results_file) as f:
            results = json.load(f)

        # Initialize reporter
        reporter = BenchmarkReporter(results)

        # Determine output paths
        results_path = Path(results_file)
        base_name = results_path.stem

        generated_files = []

        if format in ["html", "all"]:
            html_output = output if output and format == "html" else f"reports/{base_name}.html"
            html_path = reporter.generate_html(html_output)
            generated_files.append(("HTML", html_path))

        if format in ["json", "all"]:
            json_output = output if output and format == "json" else f"reports/{base_name}_report.json"
            json_path = reporter.generate_json(json_output)
            generated_files.append(("JSON", json_path))

        if format in ["csv", "all"]:
            csv_output = output if output and format == "csv" else f"reports/{base_name}_metrics.csv"
            csv_path = reporter.generate_csv(csv_output)
            generated_files.append(("CSV", csv_path))

        # Display results
        console.print("[bold green]✓ Reports Generated[/bold green]\n")

        for format_name, file_path in generated_files:
            console.print(f"[cyan]{format_name}:[/cyan]", Text(str(file_path)))

        if "html" in [f[0] for f in generated_files]:
            html_file = next(f[1] for f in generated_files if f[0] == "HTML")
            console.print(f"\n[dim]Open in browser:[/dim] file://{Path(html_file).absolute()}")

    except Exception as e:
        console.print("\n[bold red]Error:[/bold red]", Text(str(e)))
        if ctx.obj["debug"]:
            console.print_exception()
        sys.exit(1)


def _display_preview(document: Any, console: Console) -> None:
    """Display document preview in console.

    Args:
        document: Document to display
        console: Console instance for output
    """
    console.print("\n[bold]Document Preview:[/bold]\n")

    # Show first few elements
    for i, element in enumerate(document.elements[:10]):
        element_type = element.element_type.value
        content = element.content[:100] + "..." if len(element.content) > 100 else element.content

        # Text, not markup: square brackets, a final backslash or ":smile:" in a document print as they are
        console.print(f"[cyan]{element_type}[/cyan]:", Text(content))

    if len(document.elements) > 10:
        console.print(f"\n[dim]... and {len(document.elements) - 10} more elements[/dim]")

    # Show chunk preview
    if document.chunks:
        console.print("\n[bold]Chunk Preview:[/bold]\n")
        for i, chunk in enumerate(document.chunks[:3]):
            content = chunk.content[:150] + "..." if len(chunk.content) > 150 else chunk.content
            console.print(f"[yellow]Chunk {i + 1}[/yellow] ({chunk.token_count} tokens):")
            console.print(Text(f"  {content}\n"))

        if len(document.chunks) > 3:
            console.print(f"[dim]... and {len(document.chunks) - 3} more chunks[/dim]")


if __name__ == "__main__":
    cli()
