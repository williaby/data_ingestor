"""The chunk contract checks: what build_chunk_set may and may not produce."""

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest

from data_ingestor.core.exceptions import ChunkingError
from data_ingestor.core.models import Chunk
from data_ingestor.export import build_chunk_set, build_withdrawn_chunk_set, validate_chunk_set
from data_ingestor.export.contract import SCHEMA_PATH, chunk_set_json_schema

DOC_ID = "11111111-1111-4111-8111-111111111111"
DOC_FIELDS = {
    "entity_id": "22222222-2222-4222-8222-222222222222",
    "is_confidential": True,
    "consent_on_file": False,
    "sha256": "a" * 64,
}
DOC_TEXT = "Ordinary income of 125,000 dollars"

ChunkSet = dict[str, Any]


def _chunk(content: str, page: int) -> Chunk:
    return Chunk(
        content=content,
        elements=[],
        metadata={"section_hierarchy": ["Income"]},
        chunk_id=f"c{page}",
        start_page=page,
        end_page=page,
    )


def _valid() -> ChunkSet:
    return build_chunk_set(
        DOC_ID,
        [_chunk(DOC_TEXT, 1), _chunk("Second page", 2)],
        "hybrid",
        document_fields=DOC_FIELDS,
    )


def _scored(entry: dict[str, Any]) -> None:
    entry.update(trust_score=0.9, ocr_engine_provenance="engine", hallucination_risk=0.0)


def _as_audio(chunk_set: ChunkSet) -> None:
    chunk_set["source_track"] = "audio"
    for entry in chunk_set["chunks"]:
        entry["source_track"] = "audio"
        entry["audio_fields"] = {"start_ms": 0, "end_ms": 10, "speaker_id": "A", "confidence": 0.5}


# Each breaks one rule of chunk-embed-contract.md sections 3.1 to 3.4. The second value says whether
# the JSON Schema can express the rule; rules that compare values cannot.
CASED_ID = "a1111111-1111-4111-8111-111111111111"

BROKEN: list[tuple[str, Callable[[ChunkSet], object], bool]] = [
    ("missing score key", lambda s: s["chunks"][0].pop("trust_score"), True),
    ("partly scored", lambda s: s["chunks"][0].update(trust_score=0.5), True),
    (
        "score out of range",
        lambda s: [_scored(c) for c in s["chunks"]] and s["chunks"][0].update(trust_score=2.0),
        True,
    ),
    ("page zero", lambda s: s["chunks"][0].update(page_range=[0, 1]), True),
    ("one page number", lambda s: s["chunks"][0].update(page_range=[1]), True),
    ("page as text", lambda s: s["chunks"][0].update(page_range=["1", "1"]), True),
    ("unknown strategy", lambda s: s.update(chunk_strategy="sliding"), True),
    ("wrong version", lambda s: s.update(schema_version="1.0"), True),
    ("bad chunk id", lambda s: s["chunks"][0].update(chunk_id="c1"), False),
    ("audio without timing", lambda s: s["chunks"][0].update(source_track="audio"), True),
    ("timing on a document chunk", lambda s: s["chunks"][0].update(audio_fields={}), True),
    ("pages reversed", lambda s: s["chunks"][0].update(page_range=[2, 1]), False),
    ("wrong total", lambda s: s.update(total_chunks=5), False),
    ("duplicate chunk id", lambda s: s["chunks"][1].update(chunk_id=s["chunks"][0]["chunk_id"]), False),
    (
        "chunk ids that differ only in letter case",
        lambda s: [c.update(chunk_id=i) for c, i in zip(s["chunks"], (CASED_ID, CASED_ID.upper()), strict=True)],
        False,
    ),
    ("other document", lambda s: s["chunks"][0].update(document_id=DOC_FIELDS["entity_id"]), False),
    ("half the set scored", lambda s: _scored(s["chunks"][0]), False),
]


def test_a_built_set_and_a_withdrawn_set_pass() -> None:
    validate_chunk_set(_valid())
    validate_chunk_set(build_withdrawn_chunk_set(DOC_ID, DOC_FIELDS))


def test_a_fully_scored_set_and_an_audio_set_pass() -> None:
    scored = _valid()
    for entry in scored["chunks"]:
        _scored(entry)
    validate_chunk_set(scored)
    audio = _valid()
    _as_audio(audio)
    validate_chunk_set(audio)


def test_the_letter_case_of_a_uuid_does_not_matter() -> None:
    # DOC_ID is all digits, so this needs an ID with letters to spell two ways
    chunk_set = build_chunk_set(CASED_ID, [_chunk(DOC_TEXT, 1)], "hybrid", document_fields=DOC_FIELDS)
    chunk_set["chunks"][0]["document_id"] = CASED_ID.upper()
    chunk_set["trace_id"] = chunk_set["trace_id"].upper()
    validate_chunk_set(chunk_set)


@pytest.mark.parametrize(("name", "breaker", "_in_schema"), BROKEN, ids=[b[0] for b in BROKEN])
def test_a_broken_set_is_refused(name: str, breaker: Callable[[ChunkSet], object], _in_schema: bool) -> None:
    chunk_set = _valid()
    breaker(chunk_set)
    with pytest.raises(ChunkingError, match="chunk contract"):
        validate_chunk_set(chunk_set)


def test_the_error_never_quotes_document_text() -> None:
    chunk_set = _valid()
    chunk_set["chunks"][0]["page_range"] = DOC_TEXT
    chunk_set["chunks"][0]["section_hierarchy"] = DOC_TEXT
    chunk_set["chunks"][0][DOC_TEXT] = DOC_TEXT
    chunk_set["chunks"][1]["text"] = [DOC_TEXT]
    with pytest.raises(ChunkingError) as caught:
        validate_chunk_set(chunk_set)
    assert DOC_TEXT not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "page_range" in str(caught.value)


def test_build_chunk_set_applies_the_checks() -> None:
    chunks = [_chunk(DOC_TEXT, 1)]
    with pytest.raises(ChunkingError, match="chunk_strategy"):
        build_chunk_set(DOC_ID, chunks, "sliding", document_fields=DOC_FIELDS)


def test_the_published_schema_is_current() -> None:
    assert (
        SCHEMA_PATH.read_text(encoding="utf-8") == chunk_set_json_schema()
    ), "regenerate it with contract.write_schema()"


@pytest.mark.parametrize(("name", "breaker", "in_schema"), BROKEN, ids=[b[0] for b in BROKEN])
def test_the_published_schema_refuses_what_it_can_express(
    name: str,
    breaker: Callable[[ChunkSet], object],
    in_schema: bool,
) -> None:
    jsonschema = pytest.importorskip("jsonschema")  # installed with docling-core
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
    chunk_set = _valid()
    assert validator.is_valid(chunk_set)
    broken = copy.deepcopy(chunk_set)
    breaker(broken)
    assert validator.is_valid(broken) is not in_schema
