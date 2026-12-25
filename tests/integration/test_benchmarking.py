"""Integration tests for benchmarking framework with real data."""

import json
import shutil
from pathlib import Path

import pymupdf
import pytest
import yaml
from click.testing import CliRunner

from data_ingestor.benchmarking.orchestrator import BenchmarkOrchestrator
from data_ingestor.benchmarking.reporter import BenchmarkReporter
from data_ingestor.benchmarking.runner import BenchmarkRunner
from data_ingestor.cli.main import cli
from data_ingestor.parsers.pdf_parser import MarkerParser


@pytest.mark.integration
@pytest.mark.requires_doclaynet
class TestBenchmarkRunner:
    """Integration tests for BenchmarkRunner."""

    def test_runner_initialization_default(self) -> None:
        """Test BenchmarkRunner initialization with defaults."""
        runner = BenchmarkRunner()

        assert runner.settings is not None

    def test_runner_has_router_configured(self) -> None:
        """Test runner has parsers available for router configuration."""
        runner = BenchmarkRunner()

        # Settings used to build a router per benchmark run
        assert runner.settings is not None

        # Available parsers can be registered on a per-run router
        assert runner.available_parsers is not None
        assert "pymupdf" in runner.available_parsers


@pytest.mark.integration
class TestBenchmarkOrchestrator:
    """Integration tests for BenchmarkOrchestrator."""

    def test_orchestrator_initialization_defaults(self) -> None:
        """Test BenchmarkOrchestrator initialization with defaults."""
        # Skip if config file doesn't exist
        config_path = Path("data/benchmarks/config.yaml")
        if not config_path.exists():
            pytest.skip("Benchmark config.yaml not found")

        orchestrator = BenchmarkOrchestrator()

        assert orchestrator.config is not None

    def test_orchestrator_initialization_custom_params(self, tmp_path: Path) -> None:
        """Test orchestrator with custom parameters."""
        # Skip if config file doesn't exist
        config_path = Path("data/benchmarks/config.yaml")
        if not config_path.exists():
            pytest.skip("Benchmark config.yaml not found")

        output_dir = tmp_path / "benchmark_results"

        orchestrator = BenchmarkOrchestrator(
            datasets=["doclaynet"],
            parsers=["pymupdf"],
            output_dir=str(output_dir),
        )

        assert "doclaynet" in orchestrator.config.datasets
        assert "pymupdf" in orchestrator.config.parsers

    def test_orchestrator_creates_output_directory(self, tmp_path: Path) -> None:
        """Test orchestrator creates output directory."""
        config_path = Path("data/benchmarks/config.yaml")
        if not config_path.exists():
            pytest.skip("Benchmark config.yaml not found")

        output_dir = tmp_path / "new_benchmark_dir"
        assert not output_dir.exists()

        orchestrator = BenchmarkOrchestrator(
            datasets=["doclaynet"],
            output_dir=str(output_dir),
        )

        # Output directory should be created in config
        assert orchestrator.config.output_dir.exists()


@pytest.mark.integration
class TestBenchmarkReporter:
    """Integration tests for BenchmarkReporter with real data."""

    def test_reporter_initialization(self) -> None:
        """Test reporter initialization with proper results structure."""
        # Create proper results structure
        results = {
            "metadata": {
                "timestamp": "2025-11-05T12:00:00Z",
                "datasets": ["doclaynet"],
                "parsers": ["pymupdf"],
            },
            "datasets": {
                "doclaynet": {
                    "pymupdf": {
                        "total_files": 5,
                        "successful": 5,
                        "failed": 0,
                    },
                },
            },
            "overall": {
                "total_files": 5,
                "successful": 5,
            },
        }

        reporter = BenchmarkReporter(results)

        assert reporter.results == results
        assert reporter.metadata == results["metadata"]
        assert reporter.datasets == results["datasets"]

    def test_reporter_generates_html_from_real_results(self, tmp_path: Path) -> None:
        """Test HTML report generation with real benchmark data."""
        # Create proper results structure
        results = {
            "metadata": {
                "timestamp": "2025-11-05T12:00:00Z",
                "benchmark_id": "test-benchmark-001",
            },
            "datasets": {
                "doclaynet": {
                    "pymupdf": {
                        "total_files": 5,
                        "successful": 5,
                    },
                },
            },
            "overall": {},
        }

        reporter = BenchmarkReporter(results)

        # Generate HTML report
        output_file = tmp_path / "benchmark_report.html"
        reporter.generate_html(str(output_file))

        # Verify HTML file was created
        assert output_file.exists()
        assert output_file.stat().st_size > 0

        # Verify HTML contains expected content
        html_content = output_file.read_text()
        assert "benchmark" in html_content.lower()
        assert "2025-11-05" in html_content

    def test_reporter_generates_json_report(self, tmp_path: Path) -> None:
        """Test JSON report generation."""
        results = {
            "metadata": {"timestamp": "2025-11-05T12:00:00Z"},
            "datasets": {},
            "overall": {},
        }

        reporter = BenchmarkReporter(results)

        # Generate JSON report
        output_file = tmp_path / "benchmark_report.json"
        reporter.generate_json(str(output_file))

        # Verify JSON file
        assert output_file.exists()

        # Load and verify content
        with open(output_file) as f:
            report_data = json.load(f)

        assert isinstance(report_data, dict)
        assert "metadata" in report_data

    def test_reporter_generates_csv_report(self, tmp_path: Path) -> None:
        """Test CSV report generation."""
        results = {
            "metadata": {
                "timestamp": "2025-11-05T12:00:00Z",
            },
            "datasets": {
                "doclaynet": {
                    "parsers": {
                        "pymupdf": {
                            "aggregated": {
                                "total_documents": 5,
                                "successful_documents": 5,
                                "failed_documents": 0,
                                "success_rate": 1.0,
                                "avg_processing_time": 0.5,
                            },
                        },
                    },
                },
            },
            "overall": {},
        }

        reporter = BenchmarkReporter(results)

        # Generate CSV report
        output_file = tmp_path / "benchmark_report.csv"
        reporter.generate_csv(str(output_file))

        # Verify CSV file
        assert output_file.exists()
        assert output_file.stat().st_size > 0

        # Verify CSV contains data
        csv_content = output_file.read_text()
        assert len(csv_content) > 0

    def test_reporter_handles_empty_results(self, tmp_path: Path) -> None:
        """Test reporter handles empty results gracefully."""
        results = {
            "metadata": {},
            "datasets": {},
            "overall": {},
        }

        reporter = BenchmarkReporter(results)

        output_file = tmp_path / "empty_report.html"
        reporter.generate_html(str(output_file))

        # Should create file even with no results
        assert output_file.exists()


@pytest.mark.integration
class TestBenchmarkingEdgeCases:
    """Test benchmarking edge cases with real scenarios."""

    def test_reporter_with_minimal_structure(self, tmp_path: Path) -> None:
        """Test reporter with minimal results structure."""
        # Minimal valid structure
        results = {
            "metadata": {},
            "datasets": {},
            "overall": {},
        }

        reporter = BenchmarkReporter(results)
        output_file = tmp_path / "minimal_report.json"
        reporter.generate_json(str(output_file))

        assert output_file.exists()


# DocLayNet annotates 1025 x 1025 px renderings of the pages in its PDF/ folder.
_PAGE, _IMAGE = (612, 792), 1025


def _write_doclaynet(root: Path, pages: int = 3) -> None:
    """A small dataset in the published DocLayNet layout: COCO/ annotations and PDF/ pages."""
    (root / "PDF").mkdir(parents=True)
    (root / "COCO").mkdir()
    images, annotations = [], []
    scale_x, scale_y = _IMAGE / _PAGE[0], _IMAGE / _PAGE[1]

    for number in range(pages):
        pdf = pymupdf.open()
        page = pdf.new_page(width=_PAGE[0], height=_PAGE[1])
        page.insert_textbox(pymupdf.Rect(72, 100, 540, 300), f"A sentence on page {number}. " * 20, fontsize=10)
        x0, y0, x1, y1 = page.get_text("dict")["blocks"][0]["bbox"]
        pdf.save(root / "PDF" / f"page{number}.pdf")
        pdf.close()

        images.append({"id": number, "file_name": f"page{number}.png", "width": _IMAGE, "height": _IMAGE})
        bbox = [x0 * scale_x, y0 * scale_y, (x1 - x0) * scale_x, (y1 - y0) * scale_y]
        annotations.append({"id": number + 1, "image_id": number, "category_id": 1, "bbox": bbox})

    coco = {"images": images, "annotations": annotations, "categories": [{"id": 1, "name": "Text"}]}
    (root / "COCO" / "test.json").write_text(json.dumps(coco))


@pytest.mark.integration
class TestBenchmarkCommandEndToEnd:
    """The 'benchmark' command on a generated dataset, from config file to report."""

    @staticmethod
    def _run(tmp_path: Path, *extra: str):
        config = tmp_path / "config.yaml"
        config.write_text(f"datasets:\n  doclaynet:\n    path: {tmp_path / 'DocLayNet'}\n")
        arguments = ["benchmark", "--config", str(config), "--output-dir", str(tmp_path / "out"), "-o", "r.json"]
        result = CliRunner().invoke(cli, [*arguments, *extra])
        # Rich wraps long paths; join the lines so they can be searched.
        return result, result.output.replace("\n", "")

    def test_published_layout_scores_and_reports(self, tmp_path: Path) -> None:
        """Three annotated pages give a layout score for PyMuPDF and a CSV report."""
        _write_doclaynet(tmp_path / "DocLayNet")

        result, _ = self._run(tmp_path, "-p", "pymupdf4llm", "-p", "pymupdf")

        assert result.exit_code == 0, result.output
        saved = json.loads((tmp_path / "out" / "r.json").read_text())
        parsers = saved["datasets"]["doclaynet"]["parsers"]
        assert parsers["pymupdf"]["aggregated"]["successful_documents"] == 3
        assert parsers["pymupdf"]["aggregated"]["mean_metrics"] == {"layout_f1": 1.0}
        assert parsers["pymupdf4llm"]["aggregated"]["mean_metrics"] == {}
        assert "No accuracy metric for pymupdf4llm" in result.output.replace("\n", "")
        assert "No accuracy metric for pymupdf " not in result.output.replace("\n", "")

        report = tmp_path / "metrics.csv"
        result = CliRunner().invoke(
            cli,
            ["benchmark-report", str(tmp_path / "out" / "r.json"), "--format", "csv", "-o", str(report)],
        )
        assert result.exit_code == 0, result.output
        assert "mean_layout_f1" in report.read_text()

    @pytest.mark.parametrize("missing", ["DocLayNet", "DocLayNet/COCO", "DocLayNet/PDF"])
    def test_missing_input_fails_and_names_the_path(self, tmp_path: Path, missing: str) -> None:
        """A run with nothing to measure must not report success."""
        _write_doclaynet(tmp_path / "DocLayNet")
        shutil.rmtree(tmp_path / missing)

        result, output = self._run(tmp_path)

        assert result.exit_code == 1
        assert str(tmp_path / missing) in output
        assert "Benchmark Complete" not in output

    def test_no_successful_document_fails(self, tmp_path: Path) -> None:
        """Every page failing (here: no ground truth for it) exits 1 and says why."""
        _write_doclaynet(tmp_path / "DocLayNet")
        for pdf in (tmp_path / "DocLayNet" / "PDF").iterdir():
            pdf.rename(pdf.with_name(f"other-{pdf.name}"))

        result, output = self._run(tmp_path, "-p", "pymupdf")

        assert result.exit_code == 1
        assert "No document succeeded" in output
        assert "Ground truth not found for other-page0" in output
        # The per-document errors are kept for inspection.
        assert (tmp_path / "out" / "r.json").exists()

    def test_one_parser_succeeding_does_not_hide_another_that_never_did(self, tmp_path: Path) -> None:
        """Two-page PDFs can be parsed but not scored against one-page annotations."""
        _write_doclaynet(tmp_path / "DocLayNet")
        for path in (tmp_path / "DocLayNet" / "PDF").iterdir():
            with pymupdf.open(path) as pdf:
                pdf.new_page()
                pdf.saveIncr()

        result, output = self._run(tmp_path, "-p", "pymupdf4llm", "-p", "pymupdf")

        assert result.exit_code == 1, result.output
        assert "No document succeeded for pymupdf on doclaynet" in output
        assert "annotates single pages" in output
        assert "Benchmark Complete" not in output
        assert (tmp_path / "out" / "r.json").exists()

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            (["-p", "pymupdf", "-p", "pymupdf4llmm"], "Unknown parser: pymupdf4llmm"),
            (["-d", "doclaynet", "-d", "pubtables"], "Cannot benchmark pubtables"),
            (["-o", "."], "names a directory"),
            (["-p", "pymupdf", "-p", "marker"], "marker is not available"),
        ],
    )
    def test_a_run_that_cannot_finish_as_asked_never_starts(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        extra: list[str],
        message: str,
    ) -> None:
        _write_doclaynet(tmp_path / "DocLayNet")
        parsed = []
        monkeypatch.setattr(BenchmarkRunner, "run_batch", lambda *args, **kwargs: parsed.append(args))
        monkeypatch.setattr(MarkerParser, "health_check", lambda _: False)
        monkeypatch.chdir(tmp_path)

        result, output = self._run(tmp_path, *extra)

        assert result.exit_code == 1, result.output
        assert message in output
        assert parsed == []

    def test_missing_config_file_is_named(self, tmp_path: Path) -> None:
        """--config pointing nowhere fails on that path."""
        result = CliRunner().invoke(cli, ["benchmark", "--config", str(tmp_path / "nowhere.yaml")])

        assert result.exit_code == 2
        assert "nowhere.yaml" in result.output

    def test_example_config_is_loadable(self) -> None:
        """The committed example parses and names the published folders."""
        example = Path(__file__).parents[2] / "data" / "benchmarks" / "config.example.yaml"

        dataset = yaml.safe_load(example.read_text())["datasets"]["doclaynet"]

        assert (dataset["annotations"], dataset["documents"]) == ("COCO", "PDF")
