# Chunk set file format

This describes the file that `data-ingestor chunk` writes today. It follows `chunk-embed-contract.md` v1.1 (in the
`image-preprocessing-detector` repository, under `docs/development/RAG Pipeline/`) and adds fields of its own. The
code is in [`export/chunk_set.py`](../src/data_ingestor/export/chunk_set.py) and
[`export/contract.py`](../src/data_ingestor/export/contract.py).

The last section is a proposal. It is not agreed with the contract owner.

## 1. Path and naming

- One file per document: `{output directory}/{document_id}.json`.
- `document_id` is the document's UUID, lowercase with hyphens.
- The output directory is `--output-dir`, else the `DATA_INGESTOR_CHUNKS_DIR` setting (default `/data/chunks`).
- UTF-8 JSON, indented by two spaces, with a final newline.
- The file mode is `DATA_INGESTOR_CHUNKS_FILE_MODE` (default `644`). Restrict who can read the documents with the
  permissions of the directory.

A file is written under a temporary name (`.{document_id}.*.tmp`) and then renamed over the old one, so a reader
never sees half a file. The directory also holds `.chunk.lock`, which only writers use. Read only files named
`{UUID}.json`.

Chunk replaces files. It never deletes a chunk set.

The contract instead names `gs://rag-pipeline-{env}/{trace_id}/04-chunks/RAGChunkSet.json`. That path is not
written yet.

## 2. Fields on the set

| Field | Type | Value |
| --- | --- | --- |
| `schema_version` | string | `"1.1"` |
| `document_id` | UUID string | From the document store, or `--document-id` |
| `trace_id` | UUID string | `--trace-id`, else derived from `document_id` (the same on every run) |
| `source_track` | string | Always `"document"`; audio is not supported |
| `chunk_strategy` | string | Always `"hybrid"` in files this command writes |
| `total_chunks` | integer | Number of entries in `chunks` |
| `chunks` | array | See section 3 |

The set also has the eight document fields in section 4.

## 3. Fields on each chunk

| Field | Type | Value |
| --- | --- | --- |
| `chunk_id` | UUID string | Derived from `document_id`, the chunk's position and its text |
| `document_id` | UUID string | Same as on the set |
| `trace_id` | UUID string | Same as on the set |
| `text` | string | Chunk text, starting with its headings unless they are too long for the token cap |
| `page_range` | `[start, end]` | Pages, counted from 1. A part of a split item carries the whole item's pages |
| `section_hierarchy` | array of strings | Heading path, outermost first. Empty if none, or too long for the cap |
| `trust_score` | number or null | Always null: not scored |
| `ocr_engine_provenance` | string or null | Always null: not scored |
| `hallucination_risk` | number or null | Always null: not scored |
| `chunk_strategy` | string | Always `"hybrid"` |
| `token_count` | integer | Tokens of `text` in `cl100k_base`. The cap uses the chunk tokenizer, so this can exceed it |
| `source_track` | string | Always `"document"` |

Each chunk also has the eight document fields in section 4, with the same values as the set.

Null in the three score fields means "not scored". It never means zero or one (contract section 3.4). The
contract's `audio_fields` is never written.

## 4. Document fields, beyond contract v1.1

The contract does not name these. They are on the set and on every chunk.

| Field | Type | Value |
| --- | --- | --- |
| `entity_id` | string | UUID of the entity that owns the document |
| `document_type` | string or null | Document type from the store, or `--document-type` |
| `category` | string or null | Document category from the store, or `--category` |
| `is_confidential` | boolean | Access label. The single-file command defaults to `true` |
| `consent_on_file` | boolean | True only when the store record says exactly `true`. Always false for single files |
| `title` | string or null | Document title |
| `document_date` | `YYYY-MM-DD` or null | Document date |
| `sha256` | string | SHA-256 of the converted file (see section 5 for sets with no chunks) |

`document_type`, `category`, `title` and `document_date` can be null when the single-file command is run without
the matching option. `document_date` is also null when the store record has none. In a set with no chunks,
`entity_id` and `sha256` can be null too.

`consent_on_file` matters for tax returns only. A tax return is a document whose category is `Tax Returns` (or
`Tax Return`) or whose document type is `tax return` or `tax election`, ignoring case and reading `-` and `_` as
spaces. Chunk never writes text of a tax return without consent. Other documents are chunked whatever this field
says.

## 5. A set with no chunks: remove the document

A set with `total_chunks` 0 and `chunks` `[]` is how Chunk says that the text it wrote before must go. A normal
conversion never produces one: a conversion that yields no chunks is refused and the old file stays.

| Why it was written | `consent_on_file` | Other document fields |
| --- | --- | --- |
| Consent was withdrawn for a tax return | false | From the current record |
| A tax return was deleted from the store | false | From the old file |
| The old text is out of date (see below) | As in the record | From the current record |

A deleted document whose old file is not valid JSON is handled as a deleted tax return, because nothing says it was
not one. The new set then has null document fields and `is_confidential` true.

The third case is when the file, entity or confidentiality flag has changed, or the old file is not valid JSON,
whether or not the document can be chunked again. In such a set `sha256` can be of a file that was never converted.
The empty set is written as soon as a run sees this, before the new text is converted, so a reader can see it for a
document that is chunked again later in the same run. It stays if the conversion fails, or if the document can no
longer be chunked because it has no page numbers (for example a PDF replaced by a Word file) or is a dynamic XFA form.

**A reader must** remove everything it has indexed or cached for that `document_id`: text, vectors and metadata.
Decide this from the empty chunk list, not from `consent_on_file`. It can be true on an empty set, and it is false
on many sets that have chunks.

## 6. Reading a set that has chunks

- **Replace, do not merge.** Drop everything held for the `document_id` and load the file. Chunk text, the number of
  chunks and the IDs can all change when a document or the chunker changes.
- **Do not skip a chunk because its `chunk_id` is known.** The ID covers the document, position and text only.
  `entity_id`, `is_confidential`, `category`, `title` and the other document fields can change while it stays the
  same.
- **Apply access control yourself.** `entity_id` and `is_confidential` are labels. Chunk does not enforce them.

## 7. What a reader is not told

- A document that is not a tax return and is deleted from the store keeps its chunk set, unchanged, with its text.
- A run that fails for a document can leave its older text in place, with `sha256` showing which version of the
  file it came from.
- A run that reads its listings leaves no listed document's text under labels that no longer apply, with one
  exception: where the stored set cannot be rewritten (a file system error) and the document then fails, the set
  keeps its old text and labels, and the run reports that the set could not be brought up to date. Before any
  conversion, a run removes the text if `entity_id`, `is_confidential` or the file's hash changed, and applies the other
  current labels. Withdrawn consent is applied the same way. If the store record has no `sha256`, a replaced file is
  noticed only when that document is downloaded, just before its own conversion.
- A run looks at the documents updated since `--updated-since` (all of them without it) and at tax returns. It does
  not look at any other stored set, so a change older than the mark needs a run without `--updated-since`.
- If a listing fails because a record is invalid (on every run until it is fixed), stored tax returns are still
  checked one by one, and other documents stay as they were, under their old labels. On any other listing failure
  (HTTP error, timeout, rejected key, a total that does not match) the run stops and every stored set, tax returns
  included, stays as it was.
- A record that changes while its file converts is applied to the stored file by the same run, and the text just
  converted is not written. The run reports the document as failed, and the next run converts it again. Withdrawn
  consent and deletion found at that point are not failures: they are reported as withdrawn or skipped, and the
  document is not converted again.
- Consent withdrawal and tax return deletion reach the directory only when `chunk --from-llc-manager` next runs.

## 8. Checking a file

The JSON Schema is
[`export/schemas/rag_chunk_set.schema.json`](../src/data_ingestor/export/schemas/rag_chunk_set.schema.json). It does
not list the fields of section 4, and it allows extra fields. It cannot express the rules that compare values:
`total_chunks` equals the number of chunks, `chunk_id` values are unique, each chunk's IDs and source track match
the set's, a page range does not end before it starts, and a set does not mix scored and unscored chunks.
`validate_chunk_set` checks those too:

```bash
uv run python -c "import json, sys; from data_ingestor.export.contract import validate_chunk_set; \
validate_chunk_set(json.load(open(sys.argv[1])))" path/to/chunk-set.json
```

## 9. Example

Made up. It is the output of the chunker and writer for a one-page document, with the two `page_range` numbers
joined onto one line.

```json
{
  "schema_version": "1.1",
  "document_id": "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8",
  "trace_id": "42c01810-6bab-5c65-b31e-1905510bec04",
  "source_track": "document",
  "chunk_strategy": "hybrid",
  "total_chunks": 1,
  "entity_id": "11111111-1111-4111-8111-111111111111",
  "document_type": "engagement letter",
  "category": "Legal",
  "is_confidential": true,
  "consent_on_file": false,
  "title": "Made-up engagement letter",
  "document_date": "2026-01-15",
  "sha256": "da53422a4618735f8ae72abdb21c16d340849b1a510ef20768b131171f8f7122",
  "chunks": [
    {
      "chunk_id": "35277e72-c85c-5a21-91ea-f36a7559941c",
      "document_id": "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8",
      "trace_id": "42c01810-6bab-5c65-b31e-1905510bec04",
      "text": "Scope of work\nWe will prepare the made-up annual summary.",
      "page_range": [1, 1],
      "section_hierarchy": [
        "Scope of work"
      ],
      "trust_score": null,
      "ocr_engine_provenance": null,
      "chunk_strategy": "hybrid",
      "token_count": 13,
      "source_track": "document",
      "hallucination_risk": null,
      "entity_id": "11111111-1111-4111-8111-111111111111",
      "document_type": "engagement letter",
      "category": "Legal",
      "is_confidential": true,
      "consent_on_file": false,
      "title": "Made-up engagement letter",
      "document_date": "2026-01-15",
      "sha256": "da53422a4618735f8ae72abdb21c16d340849b1a510ef20768b131171f8f7122"
    }
  ]
}
```

## PROPOSAL: contract version 1.2

**Status: proposal only.** Nothing in this section is agreed. Until it is, Chunk keeps writing `schema_version`
`"1.1"` with the extra fields above, which the 1.1 schema accepts.

Contract v1.1 says nothing about consent, confidentiality, ownership or removal. An application built from it alone
would keep serving text that must be removed. Proposed for version 1.2:

1. **Required fields** on the set and on every chunk: `entity_id` (UUID), `is_confidential` (boolean),
   `consent_on_file` (boolean), `sha256` (string). Required but nullable: `document_type`, `category`, `title`,
   `document_date`. In a set with no chunks, `entity_id` and `sha256` may be null.
2. **Removal.** A set with `total_chunks` 0 tells the application to remove everything it holds for the
   `document_id`. It is applied even if other fields are missing.
3. **Replacement.** A new set for a `document_id` replaces everything held for it.
4. **Access.** Applications must store `entity_id` and `is_confidential` as filterable metadata and restrict
   retrieval by them.
5. **Error handling** (contract section 7). Do not index a chunk that lacks `entity_id`, `is_confidential` or
   `consent_on_file`.

Open questions for the contract owner:

- **Page ranges.** Should `page_range` be nullable, with null allowed only for sources without pages (Word, HTML,
  plain text, audio)? Today such documents cannot be chunked.
- **Location.** The contract path is keyed by `trace_id`. A removal must reach every place where text for the
  document was written. Either key the path by `document_id`, or require Chunk to overwrite every earlier path.
- **Deletion.** How does an application learn that a document other than a tax return was deleted: from an empty
  set written by Chunk, or from the document store?
