# Project plan: the Chunk stage

Updated 2026-12-25. This replaces an earlier plan for a general multi-format ingestion product. That text is in the
git history.

## 1. Role

This repository is the Chunk stage, the last of five repositories:

```text
Ingest -> Prepare-Doc / Prepare-Audio -> Unify -> Chunk -> application (embeds, stores, searches)
```

It turns one document into chunks for retrieval over private tax and legal papers. Each chunk names its pages and
headings so that an answer can be cited. Embeddings, vector storage, search and access control belong to the
application that reads the chunks.

The upstream contract is `chunk-embed-contract.md` v1.1.0 in the `image-preprocessing-detector` repository, under
`docs/development/RAG Pipeline/`. It is read-only from here. ADR-0029 in that repository also gives Chunk the OCR
fusion and trust scoring work.

## 2. Interfaces

| Direction | Interface | State |
| --- | --- | --- |
| In | One local file, converted by a docling-serve service (`chunk FILE_PATH`) | Works |
| In | Document store HTTP API, `/api/v1/documents` (`chunk --from-llc-manager`) | Works |
| In | `DoclingDOM.json` written by Unify (`03-docling-dom/`) | Not implemented |
| Out | One `{document_id}.json` chunk set per document in a directory | Works |
| Out | `{trace_id}/04-chunks/RAGChunkSet.json` (contract section 2) | Not implemented |

The file that is written today is described in [CHUNK_SET_FORMAT.md](CHUNK_SET_FORMAT.md).

The repository also has a local PDF parsing command (`process`) and benchmark and evaluation code. They predate
this role and are not on the Chunk path. Whether they stay is not decided here.

## 3. What works today

### `chunk` on one file

- Converts the file with docling-serve's async API, with OCR requested. A conversion reported as partial or failed
  is refused and nothing is written.
- Splits along the document structure under a token cap: `chunk_max_tokens` (512), counted with the Hugging Face
  tokenizer named by `chunk_tokenizer` (`Qwen/Qwen3-Embedding-0.6B`). A table that is split repeats its header row,
  and a later part also repeats the group row (a year, "Long-term") above its first row, where the table model marked
  one. Where one row is too long for the cap, each value is written with its row and column names instead.
- Lists the values filled into a PDF's form fields after the converted text, under a heading for each page.
- Gives each chunk a page range, a heading path, a cl100k_base token count and the document's labels.
- Checks the set against the contract model, then writes it atomically.
- Always writes `consent_on_file` as false, and refuses a file labelled as a tax return. Use it on made-up
  documents only.

### `chunk --from-llc-manager`

- Lists documents in the document store, downloads each one and chunks it.
- A tax return is chunked only with consent on file. Every run lists the whole Tax Returns category and checks
  consent again. Consent is re-read before conversion and before the write.
- Withdrawn consent, or a deleted tax return, rewrites the stored set with no chunks.
- A document without page numbers, or a dynamic XFA form, is reported as unsupported. It does not fail the run.
- Prints the value for the next `--updated-since`, held back to cover any document that failed.
- Holds a lock on the output directory so that only one run writes to it. Exits 1 if any document failed.

### Packaging

`chunk.Dockerfile` builds a run-to-completion job image. A GitHub workflow builds and smoke-tests it, and from
`main` only signs it and pushes it to `ghcr.io/williaby/data-ingestor`.

## 4. What does not work, or is limited

### Contract gaps

- There is no DoclingDOM reader. `docling_json_to_document` rejects a DOM shaped as the Unify design describes it.
- There is no trust scoring or OCR fusion. `trust_score`, `ocr_engine_provenance` and `hallucination_risk` are
  always null, which contract section 3.4 allows.
- There is no audio support. `source_track` is always `document`.
- Files are not written at the contract's path.
- The contract says nothing about consent, confidentiality or withdrawal. A reader built from the contract alone
  will not remove text when consent is withdrawn.

### Input

- A document store run of more than 200 documents reads the listing in pages. If one document is deleted and
  another created between two page requests, one document can be left out without a message. A later run without
  `--updated-since` picks it up.
- DOCX, HTML and plain text give no page numbers, so they cannot be chunked.
- A dynamic XFA form cannot be chunked: its pages only say to open it in another viewer.
- A tick or selection that is only a drawn shape, with no form field, is not listed with the field values.
- A tick box unticked by a tool that leaves the old stored value behind can still be listed as selected.
- A chunk set written before form values were listed lacks them until the document is chunked again.
- A document with no extractable text (a blank scan, a page that is only a picture) is refused. In a store run it
  counts as failed every time and holds back the next `--updated-since` value.
- Scanned input is untested. The OCR model of the local docling-serve used for development fails to load. What was
  checked with it: a PDF with one text page and one scanned page came back `partial_success`, and nothing was
  written.

### Privacy and data

- When a document that is not a tax return is deleted from the store, its chunk set stays on disk with its text,
  whether or not it is confidential.
- Tax returns are recognised only by category and document type. A mislabelled return is handled as an ordinary
  document.
- The directory lock works on one host. A directory shared by several hosts needs a single scheduler.
- A `chunk --from-llc-manager` run ended by SIGKILL or a power loss can leave a downloaded original in a `chunk-*`
  directory under `TMPDIR`. Nothing removes it later.

### Quality

- A split table repeats a group row only if the table model marked it, it is alone in its row and in the first
  column, it is a short label with no currency sign and no number but a year or a form, schedule, part or section
  number, and it leaves room for the rows. It is not repeated where a table is written one value per line. A total,
  a net or balance line, a row the model marked as a heading, a row of words only and any other row with a single
  text end the group, so no group row is repeated after one until the next marked one.
- A later group row replaces the earlier ones, so a later subgroup is repeated without its parent group. A group row
  that the model did not mark, read as two or more texts of which one has a number, does not end the group above it,
  so a later part can show the wrong group.
- There is no reference (golden) set for the chunker, so a change in chunk quality cannot be measured.
- `chunk_tokenizer_revision` is unset by default, so a new tokenizer release can move chunk boundaries.

### The `process` command

- Marker, the first-choice parser when installed, drops running headers and footers. In its CPU mode a made-up
  letter also lost a sideways margin stamp and fine print, with no warning.
- Marker's CPU mode fails on a PDF with a blank page, or a page with no text it can use (a drawn line is enough).
  PyMuPDF4LLM then takes over. It does not read scanned words, so the result needs review, or the run fails when no
  page has text.
- Without Marker (the default install), `process` outputs invisible text in a PDF text layer. Searchable scans need
  this. It also means text under a black box comes through, with no warning. Hidden lines that PyMuPDF4LLM leaves out
  are added at the end of their page and mark the result as needing review. With Marker installed, hidden lines and
  blacked-out text on made-up pages were dropped with no warning, while a searchable scan kept its text. This does
  not hold when Marker fails on a file, as above: PyMuPDF4LLM then takes over and outputs that text.
- A scanned page that carries only a digital stamp counts as having text and is not flagged.
- A result marked as needing review still exits 0.
- A Marker LLM endpoint that is not on this machine drops Marker without any message.
- When a local LLM server is down or rejects requests, Marker finishes without those corrections and the fallback
  model is not tried. The result carries a warning, and reports `llm_enhanced` as false when no request was answered.
  It still exits 0 and is not marked as needing review.

### Benchmarks

- They have not been run on the real DocLayNet data. With `pymupdf4llm` or `marker` no layout quality is
  measured.

## 5. Roadmap, in priority order

1. **Agree consent, confidentiality, entity and withdrawal fields with the contract owner.** A reader that follows
   only the contract can keep serving a withdrawn tax return. A proposal is in
   [CHUNK_SET_FORMAT.md](CHUNK_SET_FORMAT.md).
2. **Run OCR end to end on made-up scans against the deployed docling-serve.** Scanned papers are normal input and
   that path is untested.
3. **Give a document with no text a defined outcome.** One blank document keeps the job failing. Take care: an OCR
   fault can look the same.
4. **Read `DoclingDOM.json`, after the gaps in section 6 are agreed.** It is the specified input of this stage.
5. **Write `{trace_id}/04-chunks/RAGChunkSet.json`.** Applications that follow the contract look there. Upstream
   plans Google Cloud Storage for it.
6. **Build a made-up golden set for the chunker.** Without it, a change to the chunker or to docling-core cannot be
   judged.
7. **Pin `chunk_tokenizer_revision`.** This stops silent changes to chunk boundaries.
8. **Bring pull request 71 (pipeline overview page) up to date before merging it.** Parts of it describe code that
   has changed, and it edits some of the same documents.

## 6. Blocked on other repositories

The DoclingDOM model is defined in section 5.3 of the Unify design
(`docs/superpowers/specs/2026-05-05-foundry-unify-design.md` in the upstream repository).

| Missing from that design | What cannot be built |
| --- | --- |
| OCR confidence and page quality scores, and a trust score formula | `trust_score` and `hallucination_risk` |
| `start_ms`, `end_ms`, `speaker_id` and `confidence` | Audio chunks and `audio_fields` |
| Heading level and table cell structure on `LayoutElement` | Heading paths and table-aware splitting from a DOM |
| A definition of `BoundingBox` | Any use of element positions |

The Prepare-Audio to Unify contract does put the timing fields on text items and the speaker on section items. The
gap is in the DOM design.

## 7. Decisions waiting on the owner

1. The contract changes in roadmap item 1, and what `page_range` should hold for a source without pages or for
   audio.
2. Should the stored text of a deleted document that is not a tax return be removed? Today it is kept, and a test
   requires that.
3. Should `process` exit non-zero when a result needs review?
4. Should Marker stay the first-choice PDF parser, given the failures in section 4?
5. Should invisible PDF text stay in the output of `process`?
6. `pillow` is held at 10.4.0 because every release has advisory GHSA-rr9w-vmjp-9cg9 and the dependency review
   gate rejects a change to such a package. Exempt the advisory, or wait for a fix?
7. The release workflow is set up to publish to PyPI as `data-ingestor`. A different project already uses that name
   there.
8. `CODEOWNERS` names the account `Byron`, while the repository belongs to `williaby`. Confirm which is right.
9. Older open pull requests need a keep or close decision. One of them, 30, adds a REST API, which is out of
   scope.

## 8. Out of scope

- Embeddings, vector stores, search, chat, answer generation and a retrieval API.
- Source connectors other than the document store API.
- Multimodal retrieval.
- New OCR engines, handwriting or CJK recognition, and transcription. These belong to the upstream stages.
