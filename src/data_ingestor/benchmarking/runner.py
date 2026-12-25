"""
Benchmark runner.

Parses documents one at a time, evaluates each against its ground truth,
and collects the results.
"""

import logging
import time
from pathlib import Path

from tqdm import tqdm

from data_ingestor.core.base import BaseParser
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ParserError
from data_ingestor.core.models import Document, DocumentFormat
from data_ingestor.evaluation.base import BaseEvaluator
from data_ingestor.evaluation.models import EvaluationResult, MetricScore
from data_ingestor.parsers.pdf_parser import MarkerParser, PyMuPDF4LLMParser, PyMuPDFParser
from data_ingestor.pipeline.router import DocumentRouter

logger = logging.getLogger(__name__)


class BenchmarkRunner:
    """
    Runs one parser over a set of documents, sequentially.

    There is no worker pool and no per-document timeout.

    Example:
        >>> runner = BenchmarkRunner()
        >>> results = runner.run_batch(
        ...     document_files=pdf_files,
        ...     parser_name="pymupdf",
        ...     evaluator=doclaynet_evaluator,
        ... )
    """

    def __init__(self) -> None:
        """Initialize benchmark runner."""
        self.settings = Settings()

        # Store available parsers (don't register yet - will register per benchmark)
        self.available_parsers = {
            "marker": MarkerParser,
            "pymupdf4llm": PyMuPDF4LLMParser,
            "pymupdf": PyMuPDFParser,
        }

    def run_batch(
        self,
        document_files: list[Path],
        parser_name: str,
        evaluator: BaseEvaluator,
    ) -> list[EvaluationResult]:
        """
        Process a batch of documents with one parser.

        Args:
            document_files: List of document file paths
            parser_name: Parser to use (e.g., "pymupdf", "pymupdf4llm", "marker")
            evaluator: Evaluator instance for this dataset

        Returns:
            List of EvaluationResult objects
        """
        # Create fresh router with ONLY the specified parser
        # #CRITICAL: Each benchmark run must use isolated parser to ensure accurate results
        router = DocumentRouter(self.settings)

        # Register only the requested parser
        parser = self.create_parser(parser_name)
        router.parser_registry.register(parser, [DocumentFormat.PDF])
        logger.info(f"Registered {type(parser).__name__} for PDF processing")

        logger.info(f"Processing {len(document_files)} documents...")

        results = []

        for doc_file in tqdm(document_files, desc=f"  {parser_name}"):
            result = self._process_document(
                doc_file,
                parser_name,
                evaluator,
                router,
            )
            results.append(result)

        logger.info(f"Completed processing {len(results)} documents")
        return results

    def create_parser(self, parser_name: str) -> BaseParser:
        """
        Build the named parser from the settings.

        Args:
            parser_name: "pymupdf", "pymupdf4llm" or "marker"

        Returns:
            The parser

        Raises:
            ValueError: If the name is unknown
            RuntimeError: If the parser cannot be initialized or is not available
        """
        if parser_name not in self.available_parsers:
            raise ValueError(
                f"Unknown parser: {parser_name}. Available: {', '.join(self.available_parsers.keys())}",
            )

        try:
            parser = self.available_parsers[parser_name](self.settings.get_parser_config(parser_name))
        except Exception as e:
            raise RuntimeError(f"Failed to initialize {parser_name}: {e}") from e
        # MarkerParser builds without marker-pdf installed and only then turns every document down
        if not parser.health_check():
            raise RuntimeError(f"{parser_name} is not available: check that it is installed (see the log)")
        return parser

    def _process_document(
        self,
        doc_file: Path,
        parser_name: str,
        evaluator: BaseEvaluator,
        router: DocumentRouter,
    ) -> EvaluationResult:
        """
        Process single document with error handling.

        Args:
            doc_file: Document file path
            parser_name: Parser name
            evaluator: Evaluator instance
            router: DocumentRouter with registered parser

        Returns:
            EvaluationResult
        """
        doc_id = doc_file.stem

        try:
            # Parse document
            # #CRITICAL: Document parsing may fail, or hang (nothing times it out)
            # #VERIFY: Errors are caught and logged
            document, parse_result = router.process_document(
                source_path=doc_file,
                source_url=None,
                metadata={"doc_id": doc_id, "parser": parser_name},
                # Two identical pages each have ground truth; a "duplicate" result has no text to score.
                skip_duplicate_check=True,
            )

            if not document or not parse_result.success:
                raise RuntimeError(
                    f"Parsing failed: {parse_result.error_message}",
                )

            # Load ground truth
            evaluation_start = time.time()
            ground_truth = evaluator.load_ground_truth(doc_id)
            if not ground_truth:
                raise ValueError(f"Ground truth not found for {doc_id}")

            # Evaluate
            result = evaluator.evaluate_document(document, ground_truth)
            result.evaluation_time = time.time() - evaluation_start
            result.processing_time = parse_result.processing_time

            return result

        except ParserError as e:
            logger.error(f"Error processing {doc_id}: {e}")
            result = self._failure(doc_id, evaluator, e)
            # It failed on the page or read nothing: a miss, or failing would score better than trying
            parser_class = self.available_parsers[parser_name].__name__
            scoring_start = time.time()
            result.metrics = self._scores_for_nothing(doc_file, doc_id, parser_class, evaluator)
            result.evaluation_time = time.time() - scoring_start
            return result

        except Exception as e:
            logger.error(f"Error processing {doc_id}: {e}")
            return self._failure(doc_id, evaluator, e)

    @staticmethod
    def _failure(doc_id: str, evaluator: BaseEvaluator, error: Exception) -> EvaluationResult:
        """The result of a document that could not be processed."""
        return EvaluationResult(document_id=doc_id, dataset=evaluator.dataset_name, success=False, error=str(error))

    @staticmethod
    def _scores_for_nothing(
        doc_file: Path,
        doc_id: str,
        parser_name: str,
        evaluator: BaseEvaluator,
    ) -> list[MetricScore]:
        """Scores of a page nothing was read from, so that it does not just drop out of the averages.

        The evaluator decides what an empty result can be scored on.

        # #VERIFY: tests/unit/test_benchmarking_extended.py::TestBenchmarkPagesWithNothingExtracted
        """
        try:
            ground_truth = evaluator.load_ground_truth(doc_id)
            if not ground_truth:
                return []
            nothing = Document(
                source_path=str(doc_file),
                format=DocumentFormat.PDF,
                parser_used=parser_name,
                metadata={"doc_id": doc_id},
            )
            return evaluator.evaluate_document(nothing, ground_truth).metrics
        except Exception as e:
            logger.error(f"Could not score the empty result of {doc_id}: {e}")
            return []
