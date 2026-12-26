"""Read the values filled into a PDF's form fields.

A converter that reads the pages can miss them: docling-serve reads a field's drawing, which a filled form
may not have or may not have brought up to date, and Marker reads no field drawings at all.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pymupdf
from pymupdf import mupdf

from data_ingestor.core.exceptions import ConversionError

__all__ = ["FormValue", "is_dynamic_xfa", "read_form_values"]

logger = logging.getLogger(__name__)

_HEADER_BYTES = 1024  # a PDF's header may follow some leading bytes
_NAMED_HEADER_BYTES = 1 << 20  # a file named .pdf is searched further
_UNSEEN = 2 | 32  # the annotation flags Hidden and NoView
_PASSWORD = 1 << 13
_RADIO = 1 << 15
_PUSHBUTTON = 1 << 16
_PLAIN_ON_STATES = ("Yes", "On", "1")
_BAD_BYTE = re.compile("[\udc80-\udcff]")  # a byte of a name that is not UTF-8, as MuPDF hands it over
_PAGE_SIZE = (0, 0, 612, 792)  # what viewers take for a page that does not say how large it is


@dataclass(frozen=True)
class FormValue:
    """What one filled field holds."""

    page: int  # from 1
    label: str  # the field's description, or else its name
    value: str
    box: tuple[float, float, float, float]  # left, top, right, bottom on the page as shown, from its top left


def read_form_values(path: Path) -> list[FormValue]:
    """The values of a PDF's filled form fields, page by page and top to bottom.

    Fields a viewer does not show (hidden, not for viewing, on a layer that is off, of no size or off the
    page) are left out, and so are passwords. The file is only read.

    # #CRITICAL: Data Integrity: typed values are often the content that matters most on a form
    # #CRITICAL: Confidentiality: what a viewer does not show must not be listed
    # #VERIFY: tests/unit/test_pdf_forms.py

    Args:
        path: The file to read

    Returns:
        The values; empty for a file that is not a PDF, cannot be opened or has no filled field

    Raises:
        ConversionError: If the PDF opens but a field that holds a value cannot be read
    """
    document = _open(path)
    if document is None:
        return []
    with document:
        try:
            # Pages are laid out in a second copy: loading one adds drawings to some fields, which would change
            # what is still to be read
            with pymupdf.open(path, filetype="pdf") as layout:
                return _read(document, layout)
        except Exception as exc:
            msg = f"cannot read the form values of {path.name}: {type(exc).__name__}"
            # No cause: the message may quote the document
            raise ConversionError(msg) from None


def is_dynamic_xfa(path: Path) -> bool:
    """True for a form that a viewer lays out from XML, whose PDF pages only hold a notice saying so."""
    document = _open(path)
    if document is None:
        return False
    with document:
        try:
            return bool(document.xref_get_key(document.pdf_catalog(), "NeedsRendering") == ("bool", "true"))
        except Exception:
            return False  # too damaged to say: the converter reports what it makes of the file


def _open(path: Path) -> Any:
    """The PDF, or None for a file that is not one or that the converter has to report as unreadable."""
    try:
        limit = _NAMED_HEADER_BYTES if path.suffix.lower() == ".pdf" else _HEADER_BYTES
        with path.open("rb") as handle:
            if b"%PDF-" not in handle.read(limit):
                return None
        document = pymupdf.open(path, filetype="pdf")
    except Exception:
        return None
    if document.needs_pass:
        document.close()
        return None
    return document


def _read(document: Any, layout: Any) -> list[FormValue]:
    pdf = mupdf.pdf_specifics(document.this)
    listed_groups: set[int] = set()  # radio groups with no drawing to say which button is chosen
    values: list[FormValue] = []
    for number in range(document.page_count):
        values += _page_values(pdf, layout, number, listed_groups)
    return values


def _page_values(pdf: Any, layout: Any, number: int, listed_groups: set[int]) -> list[FormValue]:
    """The values of one page's fields, top to bottom."""
    try:
        page_object = mupdf.pdf_lookup_page_obj(pdf, number)
    except Exception:
        # A page tree that counts more pages than it holds: converters read the pages that are there
        logger.warning("Page %d of the PDF could not be looked up for form fields", number + 1)
        return []
    annots = mupdf.pdf_dict_gets(page_object, "Annots")
    # Loaded once, and only for a field that may show: loading lays out every field that has no drawing
    page = cache(lambda: layout[number])
    found: list[FormValue] = []
    for index in range(mupdf.pdf_array_len(annots)):
        widget = mupdf.pdf_array_get(annots, index)
        try:
            listed = _listed(pdf, widget, page_object, page, listed_groups)
        except Exception:
            # #CRITICAL: Data Integrity: a broken field that holds nothing must not fail a document that
            # converts well, and one that holds a value must not be dropped without saying so
            # #VERIFY: tests/unit/test_pdf_forms.py::test_a_broken_field_fails_only_if_it_holds_a_value
            if _holds_value(widget):
                raise
            continue
        if listed is not None:
            label, value, box = listed
            found.append(FormValue(number + 1, label, value, box))
    return sorted(found, key=lambda item: (item.box[1], item.box[0]))


def _listed(
    pdf: Any,
    widget: Any,
    page_object: Any,
    page: Callable[[], Any],
    listed_groups: set[int],
) -> tuple[str, str, tuple[float, float, float, float]] | None:
    """The label, value and place to list for an annotation, or None if it gives nothing to list."""
    if mupdf.pdf_to_name(mupdf.pdf_dict_gets(widget, "Subtype")) != "Widget" or _hidden(pdf, widget):
        return None
    box = _shown_box(widget, page_object, page())
    if box is None:
        return None
    held = _held(widget, listed_groups)
    return None if held is None else (*held, box)


def _holds_value(widget: Any) -> bool:
    """True unless a widget and the fields above it are plainly empty."""
    node, seen = widget, set()
    # The chain of parents may loop, so each is looked at once. One written inline has no number, and cannot
    while mupdf.pdf_is_dict(node) and mupdf.pdf_to_num(node) not in seen:
        value = mupdf.pdf_dict_gets(node, "V")
        empty = mupdf.pdf_is_null(value) or mupdf.pdf_to_name(value) == "Off"
        if not empty and (not mupdf.pdf_is_string(value) or mupdf.pdf_to_text_string(value)):
            return True
        if mupdf.pdf_to_num(node):
            seen.add(mupdf.pdf_to_num(node))
        node = mupdf.pdf_dict_gets(node, "Parent")
    return False


def _hidden(pdf: Any, widget: Any) -> bool:
    """True for a widget whose flags or layer keep a viewer from showing it."""
    if mupdf.pdf_to_int(mupdf.pdf_dict_gets(widget, "F")) & _UNSEEN:
        return True
    layer = mupdf.pdf_dict_gets(widget, "OC")
    members = mupdf.pdf_dict_gets(layer, "OCGs")
    if (
        mupdf.pdf_to_name(mupdf.pdf_dict_gets(layer, "Type")) == "OCMD"
        and mupdf.pdf_is_array(members)
        and not mupdf.pdf_array_len(members)
        and mupdf.pdf_is_null(mupdf.pdf_dict_gets(layer, "VE"))
    ):
        return False  # a membership of no layers has no effect, though MuPDF calls it hidden
    # Both the default state of the layers and what they say about viewing: either one can hide
    return mupdf.pdf_is_dict(layer) and any(
        mupdf.pdf_is_ocg_hidden(pdf, mupdf.PdfResourceStack(), usage, layer) for usage in ("View", "")
    )


def _shown_box(widget: Any, page_object: Any, page: Any) -> tuple[float, float, float, float] | None:
    """Where a widget is on the page as shown, or None if it has no size or lies off the page."""
    rect = mupdf.pdf_to_rect(mupdf.pdf_dict_gets(widget, "Rect"))
    media = mupdf.pdf_to_rect(mupdf.pdf_dict_gets_inheritable(page_object, "MediaBox"))
    if mupdf.fz_is_empty_rect(media):
        media = mupdf.FzRect(*_PAGE_SIZE)
    crop = mupdf.pdf_dict_gets_inheritable(page_object, "CropBox")
    area = mupdf.pdf_to_rect(crop) if mupdf.pdf_is_array(crop) else media
    left, bottom = max(area.x0, media.x0), max(area.y0, media.y0)
    right, top = min(area.x1, media.x1), min(area.y1, media.y1)
    if max(rect.x0, left) >= min(rect.x1, right) or max(rect.y0, bottom) >= min(rect.y1, top):
        return None
    shown = pymupdf.Rect(rect.x0 - left, top - rect.y1, rect.x1 - left, top - rect.y0) * page.rotation_matrix
    return (shown.x0, shown.y0, shown.x1, shown.y1)


def _held(widget: Any, listed_groups: set[int]) -> tuple[str, str] | None:
    """The label and value to list for a widget, or None if it holds nothing to list."""
    kind = mupdf.pdf_to_name(mupdf.pdf_dict_gets_inheritable(widget, "FT"))
    flags = mupdf.pdf_to_int(mupdf.pdf_dict_gets_inheritable(widget, "Ff"))
    if kind == "Sig" or (kind == "Tx" and flags & _PASSWORD):
        return None
    labelled = widget
    if kind == "Btn":
        ticked = None if flags & _PUSHBUTTON else _ticked(widget, flags, listed_groups)
        if ticked is None:
            return None
        labelled, value = ticked
    else:
        value = "; ".join(filter(None, _texts(widget, kind)))
    value = _clean(value)
    return (_label(labelled), value) if value else None


def _ticked(widget: Any, flags: int, listed_groups: set[int]) -> tuple[Any, str] | None:
    """For a ticked button, what to take its label from and what to say of it; None if it is not ticked."""
    # #CRITICAL: Data Integrity: where a button of the field is drawn ticked, the drawings say which are
    # chosen, as buttons can share a name for it. With none drawn so, the field's value is all there is
    # #VERIFY: tests/unit/test_pdf_forms.py::test_the_drawing_says_which_button_is_ticked
    if any(_drawn_state(button) for button in _buttons(widget)):
        labelled, state = widget, _drawn_state(widget)
    else:
        labelled, state = _stored_tick(widget, flags, listed_groups)
    if not state:
        return None
    # A box with one state is just ticked. Where the field has several, the state says which choice it is
    several = len({name for button in _buttons(widget) for name in _on_states(button)}) > 1
    chosen = _option(widget, state)
    plain = chosen in _PLAIN_ON_STATES and not flags & _RADIO and not several
    return labelled, "selected" if plain else f"selected ({chosen})"


def _stored_tick(widget: Any, flags: int, listed_groups: set[int]) -> tuple[Any, str]:
    """What the field's value says of a button: what to label it by, and its ticked state or ""."""
    state = mupdf.pdf_field_value(widget)
    states = _on_states(widget)
    if state in ("", "Off") or (states and state not in states):
        return widget, ""  # not ticked, or another button of the group is
    if not flags & _RADIO:
        return widget, "" if _marked_unticked(widget) else state
    # With no button drawn ticked, a radio field is listed once
    parent = mupdf.pdf_dict_gets(widget, "Parent")
    field = parent if mupdf.pdf_is_dict(parent) and not _own_field(widget) else widget
    number = mupdf.pdf_to_num(field)  # 0 if written inline, which leaves nothing to know it again by
    if number in listed_groups:
        return widget, ""
    if number:
        listed_groups.add(number)
    # A button's own tooltip names the choice only if no other button of the field has this state. Else the
    # field is all that can be named without guessing
    alone = sum(state in _on_states(button) for button in _buttons(widget)) == 1
    return widget if states and alone else field, state


def _marked_unticked(widget: Any) -> bool:
    """True where a box with a list of export values is shown unticked, though its value says otherwise."""
    # #CRITICAL: Data Integrity: unticking such a box, Chrome's viewer marks it /Off and leaves the value
    # naming it. Without /Opt it clears the value, and a value set alone is then all that says it is ticked
    # #VERIFY: tests/unit/test_pdf_forms.py::test_a_box_shown_unticked_is_not_listed_from_a_value_left_behind
    if mupdf.pdf_is_null(mupdf.pdf_dict_gets_inheritable(widget, "Opt")):
        return False
    trailer = mupdf.pdf_trailer(mupdf.pdf_get_bound_document(widget))
    if mupdf.pdf_to_bool(mupdf.pdf_dict_getp(trailer, "Root/AcroForm/NeedAppearances")):
        return False  # a viewer draws the boxes again from their values
    return all(
        _on_states(button) and mupdf.pdf_to_name(mupdf.pdf_dict_gets(button, "AS")) == "Off"
        for button in _buttons(widget)
    )


def _own_field(widget: Any) -> bool:
    """True for a widget that is a field by itself, not one of the buttons of its parent's field."""
    if not mupdf.pdf_is_string(mupdf.pdf_dict_gets(widget, "T")):
        return False
    # Some writers name each button. With no value of its own under a parent that holds one, it is still a button
    parent = mupdf.pdf_dict_gets(widget, "Parent")
    return not mupdf.pdf_is_null(mupdf.pdf_dict_gets(widget, "V")) or mupdf.pdf_is_null(
        mupdf.pdf_dict_gets_inheritable(parent, "V"),
    )


def _buttons(widget: Any) -> list[Any]:
    """The widgets of a button's field: the widget alone if it is a field by itself, else all of its parent's."""
    kids = mupdf.pdf_dict_gets(mupdf.pdf_dict_gets(widget, "Parent"), "Kids")
    if _own_field(widget) or not mupdf.pdf_array_len(kids):
        return [widget]
    return [mupdf.pdf_array_get(kids, i) for i in range(mupdf.pdf_array_len(kids))]


def _drawn_state(widget: Any) -> str:
    """The name of the ticked state a button is drawn in, or "" if it is not drawn ticked."""
    state = mupdf.pdf_to_name(mupdf.pdf_dict_gets(widget, "AS"))
    states = _on_states(widget)
    return "" if state == "Off" or (states and state not in states) else state


def _label(field: Any) -> str:
    """The field's description, or else its full name."""
    tooltip = mupdf.pdf_dict_gets(field, "TU")
    # A widget with no name of its own is described by its field. A named one is not: its parent's
    # description would stand for every field under it
    if not mupdf.pdf_is_string(tooltip) and not mupdf.pdf_is_string(mupdf.pdf_dict_gets(field, "T")):
        tooltip = mupdf.pdf_dict_gets(mupdf.pdf_dict_gets(field, "Parent"), "TU")
    text = mupdf.pdf_to_text_string(tooltip) or mupdf.pdf_load_field_name(field)
    return " ".join(_clean(text).split()).rstrip(" :") or "field"


def _texts(widget: Any, kind: str) -> list[str]:
    """A text or choice field's values, worded as the viewer words a choice (its label, not its export value)."""
    raw = mupdf.pdf_dict_gets_inheritable(widget, "V")
    if mupdf.pdf_is_array(raw):
        texts = [mupdf.pdf_to_text_string(mupdf.pdf_array_get(raw, i)) for i in range(mupdf.pdf_array_len(raw))]
    else:
        texts = [mupdf.pdf_field_value(widget)]
    if kind != "Ch":
        return texts
    if mupdf.pdf_is_null(raw):
        return []  # nothing chosen: not the words of a placeholder that exports nothing
    options = mupdf.pdf_dict_gets_inheritable(widget, "Opt")
    choices = [_choice(mupdf.pdf_array_get(options, i)) for i in range(mupdf.pdf_array_len(options))]
    # Where two choices export the same value, the places listed as selected say which are meant
    selected = mupdf.pdf_dict_gets_inheritable(widget, "I")
    places = [mupdf.pdf_to_int(mupdf.pdf_array_get(selected, i)) for i in range(mupdf.pdf_array_len(selected))]
    picked = [choices[place] for place in places if 0 <= place < len(choices)]
    if sorted(export for export, _ in picked) == sorted(texts):
        return [label for _, label in picked]
    # The places do not account for the values: each takes the words listed for it, a listed place first
    labels = {export: label for export, label in choices if label != export}
    labels.update(picked)
    return [labels.get(text, text) for text in texts]


def _choice(option: Any) -> tuple[str, str]:
    """A choice's export value and the words shown for it."""
    if mupdf.pdf_is_array(option) and mupdf.pdf_array_len(option) == 2:
        export = mupdf.pdf_to_text_string(mupdf.pdf_array_get(option, 0))
        return export, mupdf.pdf_to_text_string(mupdf.pdf_array_get(option, 1)) or export
    text = mupdf.pdf_to_text_string(option)
    return text, text


def _on_states(widget: Any) -> list[str]:
    """The names a button's drawings give to being chosen."""
    normal = mupdf.pdf_dict_gets(mupdf.pdf_dict_gets(widget, "AP"), "N")
    if not mupdf.pdf_is_dict(normal) or mupdf.pdf_is_stream(normal):
        return []
    names = [mupdf.pdf_to_name(mupdf.pdf_dict_get_key(normal, i)) for i in range(mupdf.pdf_dict_len(normal))]
    return [name for name in names if name != "Off"]


def _option(widget: Any, chosen: str) -> str:
    """A button's export value; where there is a list of them, the state names are places in it."""
    options = mupdf.pdf_dict_gets_inheritable(widget, "Opt")
    if chosen.isdecimal() and int(chosen) < mupdf.pdf_array_len(options):
        return str(mupdf.pdf_to_text_string(mupdf.pdf_array_get(options, int(chosen))))
    return chosen


def _clean(text: str) -> str:
    text = _BAD_BYTE.sub(lambda bad: bytes([ord(bad[0]) - 0xDC00]).decode("cp1252", "replace"), text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return text.encode("utf-8", "replace").decode("utf-8").strip()
