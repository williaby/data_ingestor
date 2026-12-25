#!/usr/bin/env python3
"""Fuzz the reader of docling-serve output with damaged document trees.

A small valid tree has values replaced, keys removed and references redirected. The mapper may
refuse it with a DataIngestorError. Anything else is a finding: the mapper is meant to refuse bad
input with a ConversionError. (The document sync counts any exception as one failed document.)
"""

import copy
import sys
from typing import Any

import atheris

with atheris.instrument_imports():
    from docling_core.types.doc import BoundingBox, DoclingDocument, ProvenanceItem, TableCell, TableData

    from data_ingestor.conversion import docling_json_to_document
    from data_ingestor.core.exceptions import DataIngestorError


def _base_tree() -> dict[str, Any]:
    prov = ProvenanceItem(page_no=1, bbox=BoundingBox(l=0, t=0, r=1, b=1), charspan=(0, 1))
    doc = DoclingDocument(name="fuzz")
    doc.add_heading("Heading", prov=prov)
    doc.add_text(label="text", text="A paragraph.", prov=prov)
    group = doc.add_list_group()
    doc.add_list_item("An item", parent=group, prov=prov)
    cells = [
        TableCell(
            text=f"cell {row}{column}",
            start_row_offset_idx=row,
            end_row_offset_idx=row + 1,
            start_col_offset_idx=column,
            end_col_offset_idx=column + 1,
            column_header=row == 0,
        )
        for row in range(2)
        for column in range(2)
    ]
    doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=cells), prov=prov)
    doc.add_picture(prov=prov)
    return doc.export_to_dict()


BASE_TREE = _base_tree()


def _containers(node: Any) -> list[Any]:
    """Every non-empty dict and list of the tree."""
    found: list[Any] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict | list) and current:
            found.append(current)
            stack.extend(current.values() if isinstance(current, dict) else current)
    return found


def _value(fdp: "atheris.FuzzedDataProvider") -> Any:
    # Numbers stay small: a table claiming a million rows is slow by design, not a crash
    kind = fdp.ConsumeIntInRange(0, 6)
    if kind == 0:
        return None
    if kind == 1:
        return fdp.ConsumeBool()
    if kind == 2:
        return fdp.ConsumeIntInRange(-5, 50)
    if kind == 3:
        return fdp.ConsumeUnicodeNoSurrogates(20)
    if kind == 4:
        return {"$ref": f"#/texts/{fdp.ConsumeIntInRange(0, 9)}"}
    return [] if kind == 5 else {}


def TestOneInput(data: bytes) -> None:
    """Damage the tree in a few places and map it."""
    fdp = atheris.FuzzedDataProvider(data)
    tree = copy.deepcopy(BASE_TREE)
    for _ in range(fdp.ConsumeIntInRange(1, 8)):
        containers = _containers(tree)
        if not containers:
            break
        target = containers[fdp.ConsumeIntInRange(0, len(containers) - 1)]
        keys = list(target) if isinstance(target, dict) else list(range(len(target)))
        key = keys[fdp.ConsumeIntInRange(0, len(keys) - 1)]
        if fdp.ConsumeBool():
            target[key] = _value(fdp)
        else:
            del target[key]
    try:
        docling_json_to_document(tree, document_id="fuzz", filename="fuzz.pdf")
    except DataIngestorError:
        return


def main() -> None:
    """Run the fuzzer."""
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
