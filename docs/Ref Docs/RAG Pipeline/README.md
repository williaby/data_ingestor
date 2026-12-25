# Old reference copies

The files in this folder describe an earlier pipeline design. They are kept for reference only.

`rag_chunk.schema.json` does not describe what this repository writes, and it contradicts the chunk contract: its
`page_range` starts at zero, it forbids extra fields, and it requires fields such as `source_fused_document_id` and
`trust_metrics` that the contract does not have. Do not validate against it.

Use instead:

- the schema of the file that is written:
  [`src/data_ingestor/export/schemas/rag_chunk_set.schema.json`](../../../src/data_ingestor/export/schemas/rag_chunk_set.schema.json)
- the format description: [`docs/CHUNK_SET_FORMAT.md`](../../CHUNK_SET_FORMAT.md)
- the contract: `chunk-embed-contract.md` in the `image-preprocessing-detector` repository
