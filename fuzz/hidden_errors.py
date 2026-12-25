"""Let the fuzzer see the errors that the code under test caught.

PyMuPDFParser.parse and the router turn every exception into a failed result or a
DataIngestorError, so a bug in our own code would otherwise pass for a refused file.
"""

import contextlib
import logging
import sys
from collections.abc import Iterator

from data_ingestor.core.exceptions import DataIngestorError

# The loggers of the modules that catch; both log from inside their except blocks
LOGGERS = ("data_ingestor.parsers.pdf_parser", "data_ingestor.pipeline.router")


def is_refusal(error: BaseException) -> bool:
    """Whether an exception is one of the ways a damaged or foreign file is refused."""
    return (
        isinstance(error, DataIngestorError)
        or type(error).__module__.partition(".")[0] == "pymupdf"
        or type(error) in (ValueError, RuntimeError)  # not a subclass, such as a ValidationError
        or (type(error) is IndexError and "not in document" in str(error))  # a damaged page tree
    )


class _Unexpected(logging.Handler):
    """Keeps each logged exception that no bad file explains."""

    def __init__(self) -> None:
        super().__init__()
        self.errors: list[BaseException] = []

    def emit(self, record: logging.LogRecord) -> None:
        error = sys.exc_info()[1]
        if error is not None and not is_refusal(error):
            self.errors.append(error)


@contextlib.contextmanager
def surfaced_errors() -> Iterator[None]:
    """Raise, on leaving, the first unexpected exception the parser or the router caught."""
    handler = _Unexpected()
    loggers = [logging.getLogger(name) for name in LOGGERS]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
    if handler.errors:
        raise handler.errors[0]
