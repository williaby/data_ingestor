# Performance Benchmarking Guide

Updated 2026-12-25. This describes what runs today. Only the DocLayNet benchmark exists, and it measures the local
PDF parsers used by `process`, not the `chunk` command.

An earlier version of this guide also planned ReadOC and PubTables benchmarks, parallel workers, more metrics, CI
regression gates and helper scripts. No benchmark or gate for these was built; only the CER and section F1
functions exist, and no benchmark calls them. The text is in the git history.

## Set up the data

1. Unpack `DocLayNet_core.zip` (`COCO/`, `PNG/`) and `DocLayNet_extra.zip` (`PDF/`, `JSON/`) into one folder.
2. Copy `data/benchmarks/config.example.yaml` to `data/benchmarks/config.yaml` and set `path` to that folder.

The config keys are:

| Key | Meaning |
| --- | --- |
| `path` | The dataset folder. A relative path is resolved from the directory the command runs in |
| `annotations` | Folder of COCO files (`train.json`, `val.json`, `test.json`) |
| `documents` | Folder of single-page PDFs, one per annotated image, with the same file name stem |
| `sample_size` | Optional. Leave out to run every document |
| `sample_strategy` | Optional: `random` or `sequential` |
| `sample_seed` | Optional seed for `random` |

## Run

```bash
# Both default parsers, pymupdf and pymupdf4llm
uv run data-ingestor benchmark -o baseline.json

# One parser, another config file, another output directory
uv run data-ingestor benchmark -d doclaynet -p pymupdf --config my-config.yaml --output-dir my-results

# Reports from a results file: html (default), json, csv or all. They are written to reports/
uv run data-ingestor benchmark-report results/baseline.json --format all
```

| Option | Meaning | Default |
| --- | --- | --- |
| `-d`, `--datasets` | Dataset to run; only `doclaynet` | Every dataset in the config |
| `-p`, `--parsers` | `pymupdf`, `pymupdf4llm` or `marker`; repeatable | `pymupdf` and `pymupdf4llm` |
| `-o`, `--output` | A path (`./name.json` too), or a name inside the output directory | `benchmark_{timestamp}.json` |
| `--output-dir` | Output directory | `results` |
| `--config` | Dataset config file | `data/benchmarks/config.yaml` |

`marker` needs `uv sync --extra advanced-pdf`.

Documents are parsed one at a time. The command exits 1 if the annotations or documents are missing, if a
dataset named with `-d` cannot run, or if any parser succeeded on no document.

## What is measured

| Metric | Reported when | Meaning |
| --- | --- | --- |
| `layout_f1` | The parser gives boxes (`pymupdf`) | Per-class F1 at IoU 0.5 in image pixels, averaged |
| `reading_order_f1` | Every annotation has a `reading_order` | Longest-common-subsequence F1 of the region order |
| `kendall_tau` | As above, with two or more regions matched | Rank correlation, -1 to 1 |

- DocLayNet itself has no reading order, so its runs report `layout_f1` only.
- `layout_f1` is not mAP: the parsers give no confidence scores to rank by.
- `pymupdf4llm` and `marker` give no boxes, so only their parse time and success rate are recorded. The command says
  so.
- Parse time covers the parser alone and is averaged over successful documents.
- A page the parser fails on or reads nothing from, such as a picture with no text layer, is a failed document
  that scores 0 in `layout_f1` for a parser with boxes.
- No benchmark scores text. `calculate_cer` in `evaluation/metrics/text_metrics.py` is available for that.

The commands above were checked on a one-page made-up dataset. No results from the real DocLayNet data exist.
