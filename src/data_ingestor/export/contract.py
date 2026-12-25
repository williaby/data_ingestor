"""The chunk contract as code: what a RAGChunkSet must look like before it is written.

The rules come from ``chunk-embed-contract.md`` version 1.1 in image-preprocessing-detector, sections
3.1 to 3.4. ``schemas/rag_chunk_set.schema.json`` is generated from these models, for consumers that
do not use Python. Regenerate it with
``python -c "from data_ingestor.export.contract import write_schema; write_schema()"``.

Extra fields are allowed, because this stage adds document-level fields (``CARRIED_FIELDS`` in
``chunk_set.py``) that the contract does not name.
"""

import json
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from data_ingestor.core.exceptions import ChunkingError

SCHEMA_PATH = Path(__file__).parent / "schemas" / "rag_chunk_set.schema.json"

# The three fields that are all scored or all null, for every chunk of a set (section 3.4)
SCORING_FIELDS = ("trust_score", "ocr_engine_provenance", "hallucination_risk")


def _hyphenated_uuid(value: str) -> str:
    try:
        valid = str(uuid.UUID(value)) == value.lower()
    except ValueError:
        valid = False
    if not valid:
        msg = "must be a hyphenated UUID"
        raise ValueError(msg)
    return value.lower()  # so that the checks across fields compare UUIDs, not spellings


UuidText = Annotated[str, AfterValidator(_hyphenated_uuid), Field(json_schema_extra={"format": "uuid"})]
UnitInterval = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
PageNumber = Annotated[int, Field(ge=1)]
ChunkStrategy = Literal["by_title", "token", "semantic", "hybrid"]
SourceTrack = Literal["document", "audio"]


class AudioFields(BaseModel):
    """Timing and speaker of an audio chunk (section 3.3)."""

    model_config = ConfigDict(strict=True, extra="allow")

    start_ms: Annotated[int, Field(ge=0)]
    end_ms: Annotated[int, Field(ge=0)]
    speaker_id: str
    confidence: UnitInterval

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> Self:
        if self.end_ms < self.start_ms:
            msg = "end_ms is before start_ms"
            raise ValueError(msg)
        return self


class RAGChunk(BaseModel):
    """One chunk (section 3.2)."""

    model_config = ConfigDict(
        strict=True,
        extra="allow",
        json_schema_extra={
            "allOf": [
                {
                    "if": {"properties": {"source_track": {"const": "audio"}}},
                    "then": {"required": ["audio_fields"], "properties": {"audio_fields": {"type": "object"}}},
                    "else": {"properties": {"audio_fields": {"type": "null"}}},
                },
                {
                    "oneOf": [
                        {"properties": {name: {"type": "null"} for name in SCORING_FIELDS}},
                        {"properties": {name: {"not": {"type": "null"}} for name in SCORING_FIELDS}},
                    ],
                },
            ],
        },
    )

    chunk_id: UuidText
    document_id: UuidText
    trace_id: UuidText
    text: str
    page_range: Annotated[list[PageNumber], Field(min_length=2, max_length=2)]
    section_hierarchy: list[str]
    # Required but nullable: a missing key is an error, null means "not scored"
    trust_score: UnitInterval | None
    ocr_engine_provenance: str | None
    hallucination_risk: UnitInterval | None
    chunk_strategy: ChunkStrategy
    token_count: Annotated[int, Field(ge=0)]
    source_track: SourceTrack
    audio_fields: AudioFields | None = None

    @property
    def scored(self) -> bool:
        """True when the chunk carries scores rather than nulls."""
        return self.trust_score is not None

    @model_validator(mode="after")
    def _check_rules_across_fields(self) -> Self:
        if self.page_range[0] > self.page_range[1]:
            msg = "page_range ends before it starts"
            raise ValueError(msg)
        if len({getattr(self, name) is None for name in SCORING_FIELDS}) > 1:
            msg = f"{', '.join(SCORING_FIELDS)} must be all null or all set"
            raise ValueError(msg)
        if (self.audio_fields is not None) != (self.source_track == "audio"):
            msg = "audio_fields must be present exactly when source_track is audio"
            raise ValueError(msg)
        return self


class RAGChunkSet(BaseModel):
    """A document's chunk set (section 3.1)."""

    model_config = ConfigDict(strict=True, extra="allow", title="RAGChunkSet")

    schema_version: Literal["1.1"]
    document_id: UuidText
    trace_id: UuidText
    source_track: SourceTrack
    chunk_strategy: ChunkStrategy
    total_chunks: Annotated[int, Field(ge=0)]
    chunks: list[RAGChunk]

    @model_validator(mode="after")
    def _chunks_agree_with_the_set(self) -> Self:
        if self.total_chunks != len(self.chunks):
            msg = "total_chunks is not the number of chunks"
            raise ValueError(msg)
        if len({chunk.chunk_id for chunk in self.chunks}) != len(self.chunks):
            msg = "chunk_id values are not unique"
            raise ValueError(msg)
        for name in ("document_id", "trace_id", "source_track"):
            if any(getattr(chunk, name) != getattr(self, name) for chunk in self.chunks):
                msg = f"a chunk's {name} differs from the set's"
                raise ValueError(msg)
        if len({chunk.scored for chunk in self.chunks}) > 1:
            msg = "the set mixes scored and unscored chunks"
            raise ValueError(msg)
        return self


def validate_chunk_set(chunk_set: Mapping[str, Any]) -> None:
    """Refuse a chunk set that breaks the contract.

    # #CRITICAL: Confidentiality: the error names fields and rules only. Pydantic's own message quotes
    # the offending value, which can be document text, so it is neither forwarded nor chained.
    # #VERIFY: tests/unit/test_chunk_contract.py::test_the_error_never_quotes_document_text

    Raises:
        ChunkingError: If a required field is missing or has the wrong type, or a rule across fields
            is broken
    """
    problems: list[str] = []
    try:
        RAGChunkSet.model_validate(dict(chunk_set))
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            where = ".".join(str(part) for part in error["loc"] if part in _KNOWN_FIELDS or isinstance(part, int))
            # Only our own rules carry a safe message; for the rest the error type says enough
            what = error["msg"].removeprefix("Value error, ") if error["type"] == "value_error" else error["type"]
            problems.append(f"{where or 'set'}: {what}")
    if problems:
        shown = "; ".join(problems[:5])
        more = f"; and {len(problems) - 5} more" if len(problems) > 5 else ""
        msg = f"The chunk set breaks the chunk contract: {shown}{more}"
        raise ChunkingError(msg)


_KNOWN_FIELDS = {*RAGChunkSet.model_fields, *RAGChunk.model_fields, *AudioFields.model_fields}


def chunk_set_json_schema() -> str:
    """Return the JSON Schema of a chunk set, as stored in ``SCHEMA_PATH``.

    Rules that compare values (``total_chunks``, unique IDs, matching IDs, page order) cannot be
    written in JSON Schema and are only checked by ``validate_chunk_set``.
    """
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", **RAGChunkSet.model_json_schema()}
    return json.dumps(schema, indent=2) + "\n"


def write_schema() -> None:
    """Regenerate ``SCHEMA_PATH`` after changing the models."""
    SCHEMA_PATH.write_text(chunk_set_json_schema(), encoding="utf-8", newline="\n")
