"""The fuzz harnesses must reach the code they claim to test.

CI runs them under atheris, where a harness that calls a renamed API and swallows the error
looks exactly like a harness that finds nothing. Here a stand-in for atheris drives each one.
"""

import contextlib
import importlib.util
import random
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from data_ingestor.core.exceptions import DataIngestorError

pytestmark = pytest.mark.unit

FUZZ_DIR = Path(__file__).resolve().parents[2] / "fuzz"
RUNS = 40


class SeededProvider:
    """The part of atheris.FuzzedDataProvider the harnesses use, driven by a seeded generator."""

    def __init__(self, data: bytes) -> None:
        self._random = random.Random(data)  # noqa: S311 - reproducible inputs, not secrets
        self._size = len(data)

    def ConsumeIntInRange(self, low: int, high: int) -> int:
        return self._random.randint(low, high)

    def ConsumeBool(self) -> bool:
        return self._random.random() < 0.5

    def ConsumeBytes(self, count: int) -> bytes:
        return self._random.randbytes(count)

    def ConsumeUnicodeNoSurrogates(self, count: int) -> str:
        return "".join(self._random.choice("abc XYZ.|-\n\té€0123") for _ in range(count))

    def remaining_bytes(self) -> int:
        return self._size


def _load(name: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(FUZZ_DIR))  # a harness is run as a script and imports its neighbours
    stub = types.ModuleType("atheris")
    stub.instrument_imports = contextlib.nullcontext  # type: ignore[attr-defined]
    stub.FuzzedDataProvider = SeededProvider  # type: ignore[attr-defined]
    stub.Setup = stub.Fuzz = lambda *args: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "atheris", stub)
    spec = importlib.util.spec_from_file_location(name, FUZZ_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _count_results(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> list[Any]:
    """Record what each successful call of ``owner.name`` returned."""
    results: list[Any] = []
    original = getattr(owner, name)

    def recording(*args: Any, **kwargs: Any) -> Any:
        results.append(original(*args, **kwargs))
        return results[-1]

    monkeypatch.setattr(owner, name, recording)
    return results


def _drive(module: Any) -> None:
    for seed in range(RUNS):
        module.TestOneInput(seed.to_bytes(2, "big") * 32)


def test_every_harness_is_checked_here_and_built_by_clusterfuzzlite() -> None:
    harnesses = sorted(path.name for path in FUZZ_DIR.glob("fuzz_*.py"))
    build = (FUZZ_DIR.parent / ".clusterfuzzlite" / "build.sh").read_text()

    assert harnesses == ["fuzz_chunker.py", "fuzz_docling_mapper.py", "fuzz_document_router.py", "fuzz_pdf_parser.py"]
    assert all(f"compile_python_fuzzer fuzz/{name}" in build for name in harnesses)


def test_chunker_harness_chunks_documents_with_both_chunkers(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load("fuzz_chunker", monkeypatch)
    by_token = _count_results(monkeypatch, module.TokenChunker, "chunk_document")
    by_title = _count_results(monkeypatch, module.ByTitleChunker, "chunk_document")

    _drive(module)

    assert any(by_token)
    assert any(by_title)


def test_pdf_harness_extracts_text(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load("fuzz_pdf_parser", monkeypatch)
    results = _count_results(monkeypatch, module.PyMuPDFParser, "parse")

    _drive(module)

    assert any(result.elements for result in results)


def test_router_harness_parses_and_sees_the_duplicate(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load("fuzz_document_router", monkeypatch)
    routed = _count_results(monkeypatch, module.DocumentRouter, "process_document")
    # Arbitrary bytes are rarely a PDF: give the router a real one so the parser is reached
    base = _load("fuzz_pdf_parser", monkeypatch).BASE_PDF
    monkeypatch.setattr(SeededProvider, "ConsumeBytes", lambda self, count: base)
    monkeypatch.setattr(SeededProvider, "ConsumeIntInRange", lambda self, low, high: low)

    _drive(module)

    assert {result.parser_name for _, result in routed} == {"PyMuPDFParser", "cache"}


@pytest.mark.parametrize("name", ["fuzz_pdf_parser", "fuzz_document_router"])
def test_pdf_harnesses_report_an_error_the_code_caught(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The parser turns every exception into a failed result, which must not hide a bug from the fuzzer."""
    module = _load(name, monkeypatch)
    base = _load("fuzz_pdf_parser", monkeypatch).BASE_PDF
    monkeypatch.setattr(SeededProvider, "ConsumeBytes", lambda self, count: base)
    monkeypatch.setattr(SeededProvider, "ConsumeIntInRange", lambda self, low, high: low)

    def planted(self: Any, text: str, font_size: float) -> None:
        msg = "planted bug"
        raise TypeError(msg)

    monkeypatch.setattr(module.PyMuPDFParser, "_classify_text_block", planted)

    with pytest.raises(TypeError, match="planted bug"):
        _drive(module)


@pytest.mark.parametrize("name", ["fuzz_pdf_parser", "fuzz_document_router"])
def test_pdf_harnesses_do_not_start_when_no_parse_succeeds(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ValueError counts as a refused file, so a bug that raised it every time would stay unseen."""
    module = _load(name, monkeypatch)
    module.main()  # starts while the parser works

    def planted(self: Any, text: str, font_size: float) -> None:
        msg = "planted bug"
        raise ValueError(msg)

    monkeypatch.setattr(module.PyMuPDFParser, "_classify_text_block", planted)

    with pytest.raises((AssertionError, DataIngestorError)):
        module.main()


def test_router_harness_reaches_the_parser_with_a_real_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load("fuzz_document_router", monkeypatch)
    routed = _count_results(monkeypatch, module.DocumentRouter, "process_document")
    monkeypatch.setattr(SeededProvider, "ConsumeIntInRange", lambda self, low, high: low)  # .pdf, undamaged
    monkeypatch.setattr(SeededProvider, "ConsumeBytes", lambda self, count: b"")

    _drive(module)

    assert any(result.elements for _, result in routed)


def test_router_harness_falls_back_from_a_parser_that_cannot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load("fuzz_document_router", monkeypatch)
    routed = _count_results(monkeypatch, module.DocumentRouter, "process_document")
    first_choices = _count_results(monkeypatch, module.FirstChoice, "parse")
    base = _load("fuzz_pdf_parser", monkeypatch).BASE_PDF
    monkeypatch.setattr(SeededProvider, "ConsumeBytes", lambda self, count: base)
    # The first extension is .pdf; the other choice is what the first parser does
    monkeypatch.setattr(SeededProvider, "ConsumeIntInRange", lambda self, low, high: low if high > 3 else high)

    _drive(module)

    assert first_choices
    assert "PyMuPDFParser" in {result.parser_name for _, result in routed}


def test_mapper_harness_maps_some_damaged_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load("fuzz_docling_mapper", monkeypatch)
    results = _count_results(monkeypatch, module, "docling_json_to_document")

    _drive(module)

    assert any(document.elements for document in results)
