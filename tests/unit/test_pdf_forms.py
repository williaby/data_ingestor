"""Tests for keeping the values filled into a PDF's form fields (all data is made up)."""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pymupdf
import pytest
from docling_core.types.doc import ContentLayer, DocItemLabel, TableData

from data_ingestor.conversion import ConversionResult, add_form_values, docling_json_to_document
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ChunkingError, ConversionError, UnsupportedDocumentError
from data_ingestor.core.models import Document, DocumentFormat, ElementType, ProcessingStatus
from data_ingestor.parsers.pdf_parser import (
    MarkerParser,
    PyMuPDF4LLMParser,
    PyMuPDFParser,
    _form_value_elements,
)
from data_ingestor.pipeline.chunk_job import build_document_chunk_set
from data_ingestor.pipeline.router import DocumentRouter
from data_ingestor.utils import pdf_forms
from data_ingestor.utils.pdf_forms import FormValue, is_dynamic_xfa, read_form_values
from tests.docling_fixtures import WordTokenizer, blank_docling, build_sample_docling_json, page_prov

pytestmark = pytest.mark.unit

_Edit = Callable[[Any, int], None]  # changes a saved field: (document, the field's object number)


def _widget(page: Any, name: str, kind: int, top: float, value: Any, **settings: Any) -> int:
    widget = pymupdf.Widget()
    widget.field_name = name
    widget.field_type = kind
    widget.rect = pymupdf.Rect(72, top, 300, top + 18)
    widget.field_value = value
    for key, setting in settings.items():
        setattr(widget, key, setting)
    return int(page.add_widget(widget).xref)


def _form(
    path: Path,
    value: str = "48213.77",
    *,
    kind: int = pymupdf.PDF_WIDGET_TYPE_TEXT,
    edit: _Edit | None = None,
    **settings: Any,
) -> Path:
    """A one-page PDF with one filled field named wages."""
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "Made-up wage statement")
        xref = _widget(page, "wages", kind, 100, value, **settings)
        if edit:
            edit(document, xref)
        document.save(path)
    return path


def _set(key: str, source: str) -> _Edit:
    def edit(document: Any, xref: int) -> None:
        document.xref_set_key(xref, key, source)

    return edit


def _listed(path: Path) -> list[tuple[int, str, str]]:
    return [(value.page, value.label, value.value) for value in read_form_values(path)]


@pytest.mark.parametrize("drawn", [True, False])
def test_a_filled_field_is_listed_whether_or_not_it_is_drawn(tmp_path: Path, drawn: bool) -> None:
    path = _form(tmp_path / "form.pdf", edit=None if drawn else _set("AP", "null"))
    original = path.read_bytes()

    assert _listed(path) == [(1, "wages", "48213.77")]
    assert path.read_bytes() == original


def test_the_field_description_is_the_label(tmp_path: Path) -> None:
    path = _form(tmp_path / "form.pdf", edit=_set("TU", "(1  Wages, tips:)"))

    assert _listed(path) == [(1, "1 Wages, tips", "48213.77")]


def test_characters_beyond_the_standard_fonts_are_kept(tmp_path: Path) -> None:
    value = "Łódź Wałęsa − 1,000.00 ≤ €5 王小明"

    assert _listed(_form(tmp_path / "form.pdf", value)) == [(1, "wages", value)]


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_field_is_not_listed(tmp_path: Path, value: str) -> None:
    assert _listed(_form(tmp_path / "form.pdf", value)) == []


def test_a_value_held_by_the_parent_field_is_listed(tmp_path: Path) -> None:
    def move_to_parent(document: Any, xref: int) -> None:
        parent = document.get_new_xref()
        document.update_object(parent, f"<< /T (group) /FT /Tx /V (4471.90) /Kids [{xref} 0 R] >>")
        document.xref_set_key(xref, "Parent", f"{parent} 0 R")
        document.xref_set_key(xref, "V", "null")
        document.xref_set_key(xref, "FT", "null")

    assert _listed(_form(tmp_path / "form.pdf", edit=move_to_parent)) == [(1, "group.wages", "4471.90")]


def test_a_value_held_as_a_stream_is_listed(tmp_path: Path) -> None:
    def as_stream(document: Any, xref: int) -> None:
        stream = document.get_new_xref()
        document.update_object(stream, "<<>>")
        document.update_stream(stream, b"a long made-up statement")
        document.xref_set_key(xref, "V", f"{stream} 0 R")

    path = _form(tmp_path / "form.pdf", edit=as_stream)

    assert _listed(path) == [(1, "wages", "a long made-up statement")]


def test_a_choice_is_listed_by_the_words_shown_for_it(tmp_path: Path) -> None:
    path = _form(
        tmp_path / "form.pdf",
        "2",
        kind=pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
        choice_values=[("1", "Single"), ("2", "Married filing jointly")],
    )

    assert _listed(path) == [(1, "wages", "Married filing jointly")]


def test_every_choice_of_a_list_is_listed(tmp_path: Path) -> None:
    path = _form(
        tmp_path / "form.pdf",
        "Schedule C",
        kind=pymupdf.PDF_WIDGET_TYPE_LISTBOX,
        choice_values=["Schedule C", "Schedule D"],
        edit=_set("V", "[(Schedule C) (Schedule D)]"),
    )

    assert _listed(path) == [(1, "wages", "Schedule C; Schedule D")]


@pytest.mark.parametrize(("ticked", "expected"), [(True, [(1, "corrected", "selected")]), (False, [])])
def test_a_ticked_box_is_listed(tmp_path: Path, ticked: bool, expected: list[tuple[int, str, str]]) -> None:
    path = tmp_path / "box.pdf"
    with pymupdf.open() as document:
        _widget(document.new_page(), "corrected", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, 100, ticked)
        document.save(path)

    assert _listed(path) == expected


def _radio_group(path: Path, *, drawn: bool) -> Path:
    """Two buttons of one group, the second chosen."""
    with pymupdf.open() as document:
        page = document.new_page()
        buttons = [_widget(page, f"b{top}", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, top, False) for top in (100, 130)]
        group = document.get_new_xref()
        kids = " ".join(f"{xref} 0 R" for xref in buttons)
        document.update_object(group, f"<< /T (filing) /FT /Btn /Ff {1 << 15} /V /Joint /Kids [{kids}] >>")
        for xref, state in zip(buttons, ("Single", "Joint"), strict=True):
            for key in ("T", "FT", "V", "Ff"):
                document.xref_set_key(xref, key, "null")
            document.xref_set_key(xref, "Parent", f"{group} 0 R")
            if drawn:
                document.xref_set_key(xref, "AP", f"<< /N << /{state} null /Off null >> >>")
            else:
                document.xref_set_key(xref, "AP", "null")
        document.save(path)
    return path


@pytest.mark.parametrize("drawn", [True, False])
def test_a_radio_group_is_listed_once_with_the_choice(tmp_path: Path, drawn: bool) -> None:
    path = _radio_group(tmp_path / "radio.pdf", drawn=drawn)

    assert _listed(path) == [(1, "filing", "selected (Joint)")]


@pytest.mark.parametrize(
    "edit",
    [
        _set("F", "2"),  # hidden
        _set("F", "36"),  # printed, not shown on screen
        _set("Rect", "[0 0 0 0]"),
        _set("Rect", "[2000 2000 2300 2018]"),
    ],
    ids=["hidden", "no-view", "no-size", "off-page"],
)
def test_a_field_a_viewer_does_not_show_is_not_listed(tmp_path: Path, edit: _Edit) -> None:
    assert _listed(_form(tmp_path / "form.pdf", edit=edit)) == []


def test_an_off_layer_stays_off_whatever_else_it_holds(tmp_path: Path) -> None:
    def add_to_layer(document: Any, xref: int) -> None:
        layer = document.add_ocg("made-up layer", on=False)
        document.xref_set_key(layer, "OCGs", "[]")
        document.xref_set_key(xref, "OC", f"{layer} 0 R")

    assert _listed(_form(tmp_path / "form.pdf", edit=add_to_layer)) == []


@pytest.mark.parametrize("on", [True, False])
def test_a_field_on_a_layer_that_is_off_is_not_listed(tmp_path: Path, on: bool) -> None:
    def add_to_layer(document: Any, xref: int) -> None:
        layer = document.add_ocg("made-up layer", on=on)
        document.xref_set_key(xref, "OC", f"{layer} 0 R")

    listed = _listed(_form(tmp_path / "form.pdf", edit=add_to_layer))

    assert listed == ([(1, "wages", "48213.77")] if on else [])


def test_a_password_is_not_listed(tmp_path: Path) -> None:
    assert _listed(_form(tmp_path / "form.pdf", "made-up", field_flags=1 << 13)) == []


def test_fields_are_found_without_a_form_index(tmp_path: Path) -> None:
    """Viewers show such fields, so their values count."""

    def drop_index(document: Any, _xref: int) -> None:
        document.xref_set_key(document.pdf_catalog(), "AcroForm", "null")

    assert _listed(_form(tmp_path / "form.pdf", edit=drop_index)) == [(1, "wages", "48213.77")]


def test_fields_are_ordered_by_page_and_then_from_the_top(tmp_path: Path) -> None:
    path = tmp_path / "two.pdf"
    with pymupdf.open() as document:
        first = document.new_page()
        _widget(first, "lower", pymupdf.PDF_WIDGET_TYPE_TEXT, 300, "2")
        _widget(first, "upper", pymupdf.PDF_WIDGET_TYPE_TEXT, 100, "1")
        _widget(document.new_page(), "later", pymupdf.PDF_WIDGET_TYPE_TEXT, 100, "3")
        document.save(path)

    values = read_form_values(path)

    assert [(value.page, value.label) for value in values] == [(1, "upper"), (1, "lower"), (2, "later")]
    assert values[0].box == pytest.approx((72, 100, 300, 118))


def test_a_cropped_and_turned_page_keeps_the_fields_it_shows(tmp_path: Path) -> None:
    path = tmp_path / "turned.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=600, height=800)
        _widget(page, "shown", pymupdf.PDF_WIDGET_TYPE_TEXT, 100, "1")
        _widget(page, "cut off", pymupdf.PDF_WIDGET_TYPE_TEXT, 10, "2")
        page.set_cropbox(pymupdf.Rect(50, 50, 550, 750))
        page.set_rotation(90)
        document.save(path)

    values = read_form_values(path)

    assert [value.label for value in values] == ["shown"]
    assert values[0].box == pytest.approx((632, 22, 650, 250))


def test_bytes_before_the_header_of_a_pdf_are_allowed(tmp_path: Path) -> None:
    path = _form(tmp_path / "form.pdf")
    path.write_bytes(b" " * 5000 + path.read_bytes())

    assert _listed(path) == [(1, "wages", "48213.77")]


@pytest.mark.parametrize("content", [b"Made-up text file", b"%PDF-1.4 not really a pdf", b""])
def test_a_file_that_is_no_readable_pdf_has_no_values(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "file.pdf"
    path.write_bytes(content)

    assert read_form_values(path) == []
    assert not is_dynamic_xfa(path)


def test_a_missing_or_locked_file_has_no_values(tmp_path: Path) -> None:
    locked = tmp_path / "locked.pdf"
    with pymupdf.open(_form(tmp_path / "form.pdf")) as document:
        document.save(locked, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="made-up", owner_pw="made-up")

    assert read_form_values(locked) == []
    assert read_form_values(tmp_path / "absent.pdf") == []


def test_fields_that_cannot_be_read_are_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Carrying on would lose the values without saying so."""

    def fail(_document: object) -> list[FormValue]:
        raise RuntimeError

    monkeypatch.setattr(pdf_forms, "_read", fail)
    path = _form(tmp_path / "form.pdf")

    with pytest.raises(ConversionError, match="cannot read the form values of form.pdf"):
        read_form_values(path)


def _value(page: int, label: str, value: str) -> FormValue:
    return FormValue(page=page, label=label, value=value, box=(72, 100, 300, 118))


def test_form_values_are_listed_after_the_converted_text() -> None:
    converted = build_sample_docling_json()
    values = [_value(1, "wages", "48213.77"), _value(3, "tax withheld", "6119.02")]

    before = docling_json_to_document(converted, document_id="made-up", filename="a.pdf").elements
    after = docling_json_to_document(add_form_values(converted, values), document_id="made-up", filename="a.pdf")

    assert [element.content for element in after.elements[: len(before)]] == [element.content for element in before]
    assert [(element.content, element.page_number) for element in after.elements[len(before) :]] == [
        ("Form field values (page 1)", 1),
        ("wages: 48213.77", 1),
        ("Form field values (page 3)", 3),
        ("tax withheld: 6119.02", 3),
    ]


def test_no_form_values_leave_the_conversion_as_it_is() -> None:
    converted = build_sample_docling_json()

    assert add_form_values(converted, []) is converted


def test_adding_values_to_an_invalid_conversion_is_an_error() -> None:
    values = [_value(1, "wages", "48213.77")]

    with pytest.raises(ConversionError, match="not a valid Docling document"):
        add_form_values({"texts": "made-up"}, values)


def _serve(monkeypatch: pytest.MonkeyPatch, calls: list[Path], tree: dict[str, Any] | None = None) -> None:
    """Make docling-serve return the tree (a sample one by default) and use an offline tokenizer."""

    class FakeClient:
        @classmethod
        def from_settings(cls, _settings: object) -> "FakeClient":
            return cls()

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def convert(self, path: Path) -> ConversionResult:
            calls.append(path)
            return ConversionResult(tree or build_sample_docling_json(), "success", path.name)

    monkeypatch.setattr("data_ingestor.conversion.DoclingServeClient", FakeClient)
    monkeypatch.setattr(
        "data_ingestor.chunking.hybrid_chunker.load_tokenizer",
        lambda *_args, **_kwargs: WordTokenizer(max_tokens=64),
    )


def _build(path: Path) -> dict[str, Any]:
    fields = {
        "sha256": "a" * 64,
        "entity_id": "11111111-1111-1111-1111-111111111111",
        "is_confidential": True,
        "consent_on_file": False,
    }
    return build_document_chunk_set(
        Settings(),
        path,
        document_id="0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8",
        document_fields=fields,
    )


def test_the_chunk_set_holds_the_form_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _form(tmp_path / "form.pdf", edit=_set("AP", "null"))
    _serve(monkeypatch, [])

    chunks = _build(path)["chunks"]

    (chunk,) = [chunk for chunk in chunks if "48213.77" in chunk["text"]]
    assert "Form field values (page 1)" in chunk["text"]
    assert "wages: 48213.77" in chunk["text"]
    assert chunk["page_range"] == [1, 1]


def test_a_dynamic_xfa_form_is_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def ask_to_render(document: Any, _xref: int) -> None:
        document.xref_set_key(document.pdf_catalog(), "NeedsRendering", "true")

    path = _form(tmp_path / "xfa.pdf", edit=ask_to_render)
    calls: list[Path] = []
    _serve(monkeypatch, calls)

    with pytest.raises(UnsupportedDocumentError, match="dynamic XFA"):
        _build(path)

    assert calls == []


def test_form_value_elements(tmp_path: Path) -> None:
    """Marker reads no field drawings, so its result gets the values as elements."""
    elements = _form_value_elements(_form(tmp_path / "form.pdf"))

    assert [(element.element_type, element.content, element.page_number) for element in elements] == [
        (ElementType.HEADING, "Form field values (page 1)", 1),
        (ElementType.PARAGRAPH, "wages: 48213.77", 1),
    ]
    assert all(element.metadata.extra == {"from_form_fields": True} for element in elements)


def _footer_only() -> dict[str, Any]:
    document = blank_docling(pages=1)
    document.add_text(
        label=DocItemLabel.PAGE_FOOTER,
        text="MADE-UP 000123",
        prov=page_prov(1),
        content_layer=ContentLayer.FURNITURE,
    )
    return document.export_to_dict()


def _empty_table() -> dict[str, Any]:
    document = blank_docling(pages=1)
    document.add_table(data=TableData(num_rows=0, num_cols=0, table_cells=[]), prov=page_prov(1))
    return document.export_to_dict()


@pytest.mark.parametrize(
    "tree",
    [blank_docling(pages=1).export_to_dict(), _footer_only(), _empty_table()],
    ids=["nothing", "footer-only", "empty-table"],
)
def test_form_values_never_stand_in_for_a_conversion_without_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tree: dict[str, Any],
) -> None:
    """A scan that OCR could not read must still be refused, not stored as a list of its fields."""
    _serve(monkeypatch, [], tree)
    path = _form(tmp_path / "form.pdf")

    with pytest.raises(ChunkingError, match="no indexable text"):
        _build(path)


def test_a_page_count_beyond_the_pages_does_not_fail_the_document(tmp_path: Path) -> None:
    path = tmp_path / "count.pdf"
    with pymupdf.open(_form(tmp_path / "form.pdf")) as document:
        pages = int(document.xref_get_key(document.pdf_catalog(), "Pages")[1].split()[0])
        document.xref_set_key(pages, "Count", "3")
        document.save(path)

    assert _listed(path) == [(1, "wages", "48213.77")]


@pytest.mark.parametrize("levels", [2, 80], ids=["near", "far"])
def test_a_value_held_above_a_loop_of_parents_is_not_dropped_quietly(tmp_path: Path, levels: int) -> None:
    def hang_from_a_loop(document: Any, xref: int) -> None:
        chain = [document.get_new_xref() for _ in range(levels)]
        for number, above in zip(chain, [*chain[1:], chain[0]], strict=True):
            held = " /FT /Tx /V (4471.90)" if number == chain[-1] else ""
            document.update_object(number, f"<< /T (level) /Parent {above} 0 R{held} >>")
        document.xref_set_key(xref, "Parent", f"{chain[0]} 0 R")
        document.xref_set_key(xref, "V", "null")

    path = _form(tmp_path / "loop.pdf", edit=hang_from_a_loop)

    with pytest.raises(ConversionError, match="cannot read the form values"):
        read_form_values(path)


def test_a_membership_of_no_layers_hides_nothing(tmp_path: Path) -> None:
    def add_to_nothing(document: Any, xref: int) -> None:
        document.add_ocg("made-up layer")
        membership = document.get_new_xref()
        document.update_object(membership, "<< /Type /OCMD /OCGs [] >>")
        document.xref_set_key(xref, "OC", f"{membership} 0 R")

    assert _listed(_form(tmp_path / "form.pdf", edit=add_to_nothing)) == [(1, "wages", "48213.77")]


@pytest.mark.parametrize("value", ["", "48213.77"], ids=["empty", "filled"])
def test_a_broken_field_fails_only_if_it_holds_a_value(tmp_path: Path, value: str) -> None:
    def make_its_own_parent(document: Any, xref: int) -> None:
        document.xref_set_key(xref, "Parent", f"{xref} 0 R")

    path = _form(tmp_path / "loop.pdf", value, edit=make_its_own_parent)

    if value:
        with pytest.raises(ConversionError, match="cannot read the form values"):
            read_form_values(path)
    else:
        assert read_form_values(path) == []


_INLINE = (("over65", 700), ("blind", 660))  # names and heights of two buttons


def _boxes(path: Path, keys: list[dict[str, str]], **group: str) -> Path:
    """Buttons of one field without names of their own or drawings; keys are set on each."""
    with pymupdf.open() as document:
        page = document.new_page()
        buttons = [
            _widget(page, f"b{i}", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, 100 + 30 * i, False) for i in range(len(keys))
        ]
        parent = document.get_new_xref()
        kids = " ".join(f"{xref} 0 R" for xref in buttons)
        entries = " ".join(f"/{key} {value}" for key, value in group.items())
        document.update_object(parent, f"<< /T (status) /FT /Btn {entries} /Kids [{kids}] >>")
        for xref, own in zip(buttons, keys, strict=True):
            for key in ("T", "FT", "V", "Ff", "AP", "AS"):
                document.xref_set_key(xref, key, "null")
            document.xref_set_key(xref, "Parent", f"{parent} 0 R")
            for key, source in own.items():
                document.xref_set_key(xref, key, source)
        document.save(path)
    return path


@pytest.mark.parametrize(
    ("group", "ticked"),
    [("/2", 1), ("/Off", 1), ("null", 1)],
    ids=["value-agrees", "value-off", "no-value"],
)
def test_the_drawing_says_which_button_is_ticked(tmp_path: Path, group: str, ticked: int) -> None:
    """Buttons may share the name of the ticked state, so the value alone cannot tell them apart."""
    keys = [{"AS": "/Off", "TU": f"(choice {i})"} for i in range(3)]
    keys[ticked]["AS"] = "/2"
    path = _boxes(tmp_path / "boxes.pdf", keys, V=group)

    assert _listed(path) == [(1, f"choice {ticked}", "selected (2)")]


def test_a_ticked_box_of_several_choices_says_which(tmp_path: Path) -> None:
    keys = [{"AS": "/Off", "AP": f"<< /N << /{i} null /Off null >> >>"} for i in (1, 2)]
    keys[0]["AS"] = "/1"
    path = _boxes(tmp_path / "choices.pdf", keys, V="/1")

    assert _listed(path) == [(1, "status", "selected (1)")]


def test_a_value_with_no_button_drawn_ticked_is_listed(tmp_path: Path) -> None:
    path = _boxes(tmp_path / "data-only.pdf", [{"AS": "/Off"}], V="/Yes")

    assert _listed(path) == [(1, "status", "selected")]


@pytest.mark.parametrize(
    "layer",
    [
        "<< /Type /OCMD /OCGs [{on} 0 R] /P /AllOff >>",
        "<< /Type /OCG /Name (view off) /Usage << /View << /ViewState /OFF >> >> >>",
    ],
    ids=["membership", "view-state"],
)
def test_a_field_a_layer_hides_in_another_way_is_not_listed(tmp_path: Path, layer: str) -> None:
    def add_layer(document: Any, xref: int) -> None:
        on = document.add_ocg("made-up layer", on=True)
        hiding = document.get_new_xref()
        document.update_object(hiding, layer.format(on=on))
        if "/OCG /Name" in layer:
            document.xref_set_key(document.pdf_catalog(), "OCProperties/OCGs", f"[{on} 0 R {hiding} 0 R]")
        document.xref_set_key(xref, "OC", f"{hiding} 0 R")

    assert _listed(_form(tmp_path / "form.pdf", edit=add_layer)) == []


def test_a_parents_description_does_not_replace_the_names_under_it(tmp_path: Path) -> None:
    path = tmp_path / "dependents.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        fields = [
            _widget(page, name, pymupdf.PDF_WIDGET_TYPE_TEXT, top, "x") for name, top in (("name", 100), ("id", 130))
        ]
        parent = document.get_new_xref()
        kids = " ".join(f"{xref} 0 R" for xref in fields)
        document.update_object(parent, f"<< /T (dependent) /TU (Dependents) /Kids [{kids}] >>")
        for xref in fields:
            document.xref_set_key(xref, "Parent", f"{parent} 0 R")
        document.save(path)

    assert [value.label for value in read_form_values(path)] == ["dependent.name", "dependent.id"]


def test_the_selected_place_tells_apart_choices_with_one_export_value(tmp_path: Path) -> None:
    def select_first(document: Any, xref: int) -> None:
        document.xref_set_key(xref, "Opt", "[[(1)(Single)][(1)(Married)]]")
        document.xref_set_key(xref, "I", "[0]")

    path = _form(
        tmp_path / "form.pdf",
        "1",
        kind=pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
        choice_values=["1"],
        edit=select_first,
    )

    assert _listed(path) == [(1, "wages", "Single")]


def test_each_selected_choice_keeps_its_own_words(tmp_path: Path) -> None:
    def select_both(document: Any, xref: int) -> None:
        document.xref_set_key(xref, "Opt", "[[(x)(First)][(x)(Second)]]")
        document.xref_set_key(xref, "V", "[(x)(x)]")
        document.xref_set_key(xref, "I", "[0 1]")

    path = _form(
        tmp_path / "form.pdf",
        "x",
        kind=pymupdf.PDF_WIDGET_TYPE_LISTBOX,
        choice_values=["x"],
        edit=select_both,
    )

    assert _listed(path) == [(1, "wages", "First; Second")]


def test_a_radio_field_is_listed_once_when_only_some_buttons_have_drawings(tmp_path: Path) -> None:
    keys = [{}, {"AP": "<< /N << /Joint null /Off null >> >>", "AS": "/Off"}]
    path = _boxes(tmp_path / "mixed.pdf", keys, V="/Joint", Ff=str(1 << 15))

    assert _listed(path) == [(1, "status", "selected (Joint)")]


def test_named_radio_fields_under_one_section_are_all_listed(tmp_path: Path) -> None:
    keys = [{"T": f"({name})", "Ff": str(1 << 15), "V": "/Yes"} for name in ("a", "b")]
    path = _boxes(tmp_path / "named.pdf", keys)

    assert [value.label for value in read_form_values(path)] == ["status.a", "status.b"]


@pytest.mark.parametrize(
    "drawings",
    ["/AP << /N << /Yes null /Off null >> >> /AS /Off", ""],
    ids=["drawn", "not-drawn"],
)
def test_radio_fields_written_inline_are_all_listed(tmp_path: Path, drawings: str) -> None:
    """Fields with no object numbers of their own must not be taken for one another."""
    keys = f"/Type /Annot /Subtype /Widget /FT /Btn /Ff 32768 /V /Joint {drawings.replace('Yes', 'Joint')}"
    path = tmp_path / "inline.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        first, second = (f"<< {keys} /T ({name}) /Rect [72 {top} 90 {top + 18}] >>" for name, top in _INLINE)
        document.xref_set_key(page.xref, "Annots", f"[{first} {second}]")
        document.save(path)

    assert [value.label for value in read_form_values(path)] == [name for name, _ in _INLINE]


def test_radio_buttons_whose_fields_are_written_inline_are_all_listed(tmp_path: Path) -> None:
    keys = [{"Parent": f"<< /T ({name}) /FT /Btn /Ff 32768 /V /Yes >>"} for name, _ in _INLINE]
    path = _boxes(tmp_path / "parents.pdf", keys)

    assert [value.label for value in read_form_values(path)] == [name for name, _ in _INLINE]


@pytest.mark.parametrize(
    ("states", "listed"),
    [(("Yes", "Yes"), "Filing status"), (("S", "Yes"), "Married")],
    ids=["shared", "its-own"],
)
def test_a_button_is_named_only_if_it_alone_has_the_chosen_state(
    tmp_path: Path,
    states: tuple[str, str],
    listed: str,
) -> None:
    """With no button drawn ticked, two that share a state cannot be told apart."""
    keys = [
        {"TU": f"({who})", "AP": f"<< /N << /{state} null /Off null >> >>", "AS": "/Off"}
        for who, state in zip(("Single", "Married"), states, strict=True)
    ]
    path = _boxes(tmp_path / "shared.pdf", keys, V="/Yes", Ff=str(1 << 15), TU="(Filing status)")

    assert _listed(path) == [(1, listed, "selected (Yes)")]


def test_named_buttons_of_one_radio_field_are_listed_once(tmp_path: Path) -> None:
    """Some writers name each button, though the field and its value are the parent's."""
    keys = [{"T": f"({who})"} for who in ("Single", "Married")]
    path = _boxes(tmp_path / "kids.pdf", keys, V="/Married", Ff=str(1 << 15))

    assert _listed(path) == [(1, "status", "selected (Married)")]


def test_a_named_button_drawn_unticked_beside_the_ticked_one_is_not_listed(tmp_path: Path) -> None:
    keys = [
        {"T": f"({who})", "AP": "<< /N << /Yes null /Off null >> >>", "AS": state}
        for who, state in (("Single", "/Off"), ("Married", "/Yes"))
    ]
    path = _boxes(tmp_path / "kids.pdf", keys, V="/Yes", Ff=str(1 << 15))

    assert _listed(path) == [(1, "status.Married", "selected (Yes)")]


def test_a_dropdown_with_nothing_chosen_does_not_list_its_placeholder(tmp_path: Path) -> None:
    def clear(document: Any, xref: int) -> None:
        document.xref_set_key(xref, "Opt", "[[() (None of the above)] [(2) (Married)]]")
        document.xref_set_key(xref, "V", "null")

    path = _form(
        tmp_path / "form.pdf",
        "2",
        kind=pymupdf.PDF_WIDGET_TYPE_COMBOBOX,
        choice_values=["2"],
        edit=clear,
    )

    assert _listed(path) == []


@pytest.mark.parametrize(
    ("options", "value", "places", "listed"),
    [
        ("[[(x)(First)][(x)(Second)][(y)(Third)]]", "[(x)(y)]", "[0]", "First; Third"),
        ("[[(x)(First)] (x)]", "(x)", "null", "First"),
        ("[[(x)(First)][(x)(x)][(y)(Third)]]", "[(x)(y)]", "[1]", "x; Third"),
    ],
    ids=["places-incomplete", "value-listed-twice", "listed-word-is-its-value"],
)
def test_a_choice_keeps_its_words_in_an_irregular_list(
    tmp_path: Path,
    options: str,
    value: str,
    places: str,
    listed: str,
) -> None:
    def choose(document: Any, xref: int) -> None:
        for key, source in (("Opt", options), ("V", value), ("I", places)):
            document.xref_set_key(xref, key, source)

    path = _form(tmp_path / "form.pdf", "x", kind=pymupdf.PDF_WIDGET_TYPE_LISTBOX, choice_values=["x"], edit=choose)

    assert _listed(path) == [(1, "wages", listed)]


@pytest.mark.parametrize(
    ("options", "redraw", "listed"),
    [
        ({"Opt": "[(Yes)]"}, "false", []),
        ({"Opt": "[(Yes)]"}, "true", [(1, "status", "selected")]),
        ({}, "false", [(1, "status", "selected (0)")]),
    ],
    ids=["shown-unticked", "to-be-drawn-again", "value-alone"],
)
def test_a_box_shown_unticked_is_not_listed_from_a_value_left_behind(
    tmp_path: Path,
    options: dict[str, str],
    redraw: str,
    listed: list[tuple[int, str, str]],
) -> None:
    keys = [{"AP": "<< /N << /0 null /Off null >> >>", "AS": "/Off"}]
    path = tmp_path / "unticked.pdf"
    with pymupdf.open(_boxes(tmp_path / "box.pdf", keys, V="/0", **options)) as document:
        document.xref_set_key(document.pdf_catalog(), "AcroForm/NeedAppearances", redraw)
        document.save(path)

    assert _listed(path) == listed


def test_a_state_name_that_is_not_utf_8_is_read_as_latin_text(tmp_path: Path) -> None:
    path = _boxes(tmp_path / "latin.pdf", [{"AS": "/M#E4nnlich"}], V="/M#E4nnlich")

    assert _listed(path) == [(1, "status", "selected (Männlich)")]


def test_a_page_that_gives_no_size_keeps_its_fields(tmp_path: Path) -> None:
    path = tmp_path / "nosize.pdf"
    with pymupdf.open(_form(tmp_path / "form.pdf")) as document:
        document.xref_set_key(document[0].xref, "MediaBox", "null")
        document.save(path)

    assert _listed(path) == [(1, "wages", "48213.77")]


def _marker(monkeypatch: pytest.MonkeyPatch, markdown: str) -> MarkerParser:
    """A MarkerParser whose conversion gives the markdown, with stand-ins for the marker modules."""
    names = ("marker", "marker.config", "marker.config.parser", "marker.converters", "marker.converters.pdf")
    modules = {name: MagicMock() for name in (*names, "marker.models", "marker.settings", "surya", "surya.settings")}
    modules["surya.settings"].settings.SURYA_INFERENCE_URL = None
    modules["surya.settings"].settings.SURYA_INFERENCE_HOST = "127.0.0.1"
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delenv("MARKER_USE_LLM", raising=False)
    parser = MarkerParser()
    parser._marker_available = True
    output = MagicMock(markdown=markdown, images={}, metadata={})
    monkeypatch.setattr(parser, "_process_without_llm", lambda *_args, **_kwargs: output)
    return parser


@pytest.mark.parametrize("parser", [PyMuPDFParser, PyMuPDF4LLMParser])
def test_every_pdf_parser_adds_the_form_values(tmp_path: Path, parser: type[PyMuPDFParser]) -> None:
    """MuPDF reads what a field draws, so a value with no drawing is only in the list."""
    path = _form(tmp_path / "form.pdf", edit=_set("AP", "null"))
    source = Document(source_path=str(path), format=DocumentFormat.PDF)

    result = parser().parse(source)

    assert result.success is True, result.error_message
    contents = [element.content for element in result.elements]
    assert contents[-2:] == ["Form field values (page 1)", "wages: 48213.77"]
    assert any("Made-up wage statement" in content for content in contents[:-2])


def test_marker_keeps_its_result_and_adds_the_form_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = Document(source_path=str(_form(tmp_path / "form.pdf")), format=DocumentFormat.PDF)

    result = _marker(monkeypatch, "Made-up wage statement").parse(source)

    assert [element.content for element in result.elements] == [
        "Made-up wage statement",
        "Form field values (page 1)",
        "wages: 48213.77",
    ]


def test_marker_that_read_nothing_adds_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The router then tries a parser that may read the pages."""
    source = Document(source_path=str(_form(tmp_path / "form.pdf")), format=DocumentFormat.PDF)

    result = _marker(monkeypatch, "").parse(source)

    assert result.success is True, result.error_message
    assert result.elements == []


def test_marker_keeps_its_result_when_a_field_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_path: Path) -> list[FormValue]:
        raise ConversionError("cannot read the form values")

    monkeypatch.setattr("data_ingestor.parsers.pdf_parser.read_form_values", fail)
    source = Document(source_path=str(_form(tmp_path / "form.pdf")), format=DocumentFormat.PDF)

    result = _marker(monkeypatch, "Made-up wage statement").parse(source)

    assert [element.content for element in result.elements] == ["Made-up wage statement"]
    assert result.metadata["form_values_unread"] is True
    assert "typed values may be missing" in result.warnings[-1]


def test_the_router_flags_a_result_with_unread_form_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_path: Path) -> list[FormValue]:
        raise ConversionError("cannot read the form values")

    monkeypatch.setattr("data_ingestor.parsers.pdf_parser.read_form_values", fail)
    router = DocumentRouter()
    router.parser_registry.register(_marker(monkeypatch, "Made-up wage statement"), [DocumentFormat.PDF])

    document, _result = router.process_document(source_path=_form(tmp_path / "form.pdf"))

    assert document.status == ProcessingStatus.REQUIRES_REVIEW
