"""Corrections to pymupdf4llm and PyMuPDF where their Markdown says something the page does not.

# #CRITICAL: Library Contract: these replace values held by pymupdf4llm 0.0.25 and PyMuPDF's table writer
# #VERIFY: tests/test_pdf_parsers.py::TestPyMuPDF4LLMSaysWhatThePageSays fails if an upgrade undoes one

Each was found on a made-up page: a minus sign or other hyphen ending a line was deleted and the next line
joined on; a ticked box, filled dot, dagger or ">" starting a line became a list dash; a footnote number in a
table cell was joined to the amount; a cell covered by a merged one took the value beside it instead; a
rotated page with a crop box lost visible text and showed cropped-away text; and a space appeared inside a word
or amount set in two sizes or styles, as small capitals and small cents are.
"""

import functools
import html
import logging
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from typing import Any

import pymupdf
from pymupdf import table

# A private-use character that no PDF font is expected to map to. It keeps the library from removing a hyphen
HYPHEN_MARK = "\U0010fff0"
# Two more, before a span that touches the one before it: written in the same markup as that span, or in other markup
_SAME_MARK = "\U0010fff1"
_JOIN_MARK = "\U0010fff2"
# The space pymupdf4llm writes before such a span, with the markup that closes the one before and opens this one
_MARKED_SPACE = re.compile(rf"([*_`~]*) ([*_`~]*)(\[?)([{_SAME_MARK}{_JOIN_MARK}])")

# Only characters that are bullets and nothing else. Boxes and dots can be a form's answer, ">" a threshold,
# and a dagger or pilcrow a reference, so they stay as they are
_BULLETS = ("- ", "* ", "\u2022", "\uf0a7", "\uf0b7")

# Unicode's classes of right-to-left letters and digits
_RIGHT_TO_LEFT = ("R", "AL", "AN")

# Small raised text that is part of the word before it, not a note on it
_PART_OF_THE_WORD = re.compile(r"\s*(?:(?:st|nd|rd|th)(?![a-z])|[\u00ae\u00a9\u2122\u2120])", re.IGNORECASE)

_applied: list[bool] = []
_plain_cells: list[Any] = []  # PyMuPDF's own cell reader, without the brackets

logger = logging.getLogger(__name__)


def apply() -> None:
    """Put the corrections in place, once for the process."""
    if _applied:
        return
    from pymupdf4llm.helpers import pymupdf_rag  # type: ignore[import-untyped]

    read_lines = pymupdf_rag.get_raw_lines
    extract_cells = table.extract_cells

    def get_raw_lines(*args: Any, **kwargs: Any) -> Any:
        lines = read_lines(*args, **kwargs)
        _protect_hyphens(lines)
        _join_touching(args[0] if args else kwargs["textpage"], lines)
        return lines

    def bracketed_cells(textpage: Any, cell: Any, markdown: bool = False) -> Any:
        return extract_cells(_BracketedSuperscripts(textpage, cell), cell, markdown)

    pymupdf_rag.get_raw_lines = get_raw_lines
    pymupdf_rag.bullet = _BULLETS
    _plain_cells.append(extract_cells)
    table.extract_cells = bracketed_cells
    table.Table.to_markdown = _table_markdown  # type: ignore[method-assign]
    _applied.append(True)


def upright_cropped_pages(pdf_doc: pymupdf.Document) -> None:
    """Make a rotated, cropped page's two boxes its visible area, before pymupdf4llm turns it upright.

    PyMuPDF's ``remove_rotation``, which pymupdf4llm calls, drops the crop box of such a page or applies the old one
    to the turned page. Only the boxes change here, so the library still draws annotations before it turns the page,
    and the file on disk is not changed.
    """
    boxes = {}
    for number in range(len(pdf_doc)):
        with _past_damage(number):
            page = pdf_doc[number]
            if not page.rotation:
                continue
            crop, media = page.cropbox, page.mediabox
            named = pymupdf.Rect(crop.x0, media.y1 - crop.y1, crop.x1, media.y1 - crop.y0)
            cropped = max(abs(named[side] - media[side]) for side in range(4)) >= 0.01
            if not cropped and not _inherited_crop_boxes(pdf_doc, page.xref):
                continue
            visible = named & media  # a crop box may reach past the page, which shows nothing there
            if visible.is_empty:
                visible = media
            boxes[number] = "[" + " ".join(f"{value:.4f}" for value in visible) + "]"
    if not boxes:
        return
    _give_each_page_its_crop_box(pdf_doc)
    for number, box in boxes.items():
        with _past_damage(number):
            xref = pdf_doc.page_xref(number)
            pdf_doc.xref_set_key(xref, "MediaBox", box)
            pdf_doc.xref_set_key(xref, "CropBox", box)


@contextmanager
def _past_damage(number: int) -> Iterator[None]:
    """Go on when a damaged object stops work on one page's boxes; the page is then read as it is."""
    try:
        yield
    except Exception as error:  # MuPDF raises its own types, which derive from Exception only
        logger.warning("Could not read the boxes of page %d (%s)", number + 1, type(error).__name__)


def _inherited_crop_boxes(pdf_doc: pymupdf.Document, xref: int) -> list[tuple[int, str]]:
    """The crop boxes held by the page tree above a page, each with its node, the nearest first."""
    held: list[tuple[int, str]] = []
    seen: set[str] = set()
    while True:
        kind, parent = pdf_doc.xref_get_key(xref, "Parent")
        if kind != "xref" or parent in seen:
            return held
        seen.add(parent)
        xref = int(parent.split()[0])
        kind, box = pdf_doc.xref_get_key(xref, "CropBox")
        if kind != "null":
            held.append((xref, box))


def _give_each_page_its_crop_box(pdf_doc: pymupdf.Document) -> None:
    """Move crop boxes from the page tree onto the pages, so that changing a page's boxes settles them."""
    holders: set[int] = set()
    for number in range(len(pdf_doc)):
        with _past_damage(number):
            xref = pdf_doc.page_xref(number)
            held = _inherited_crop_boxes(pdf_doc, xref)
            holders.update(node for node, _ in held)
            if held and pdf_doc.xref_get_key(xref, "CropBox")[0] == "null":
                pdf_doc.xref_set_key(xref, "CropBox", held[0][1])
    for node in holders:
        pdf_doc.xref_set_key(node, "CropBox", "null")


def _protect_hyphens(lines: list[Any]) -> None:
    """Mark the hyphen that ends a line, unless it divides a word: letters of one case on both sides of the break.

    pymupdf4llm deletes every hyphen before a line break, which turns "1,250.00-" into "1,250.00" and "K-" over
    "1" into "K1".
    """
    for place, (_, spans) in enumerate(lines):
        text = "".join(span["text"] for span in spans).rstrip()
        if not text.endswith("-"):
            continue
        below = lines[place + 1][1] if place + 1 < len(lines) else []
        following = "".join(span["text"] for span in below).lstrip()
        if text[-2:-1].islower() and following[:1].islower():
            continue
        if all(two.isalpha() and two.isupper() for two in (text[-3:-1], following[:2])):
            continue
        spans[-1]["text"] = spans[-1]["text"].rstrip() + HYPHEN_MARK


def _join_touching(textpage: Any, lines: list[Any]) -> None:
    """Mark the spans that are pieces of one word or amount, for ``without_marks`` to take out the space before them.

    pymupdf4llm joins touching spans only if their sizes and styles are equal, and puts a space between all others:
    "D EFENDANT" for small capitals, "$1,234 .56" for small cents. The spans stay separate, so each keeps its link.
    """
    spaces = functools.cache(functools.partial(_spaces, textpage))  # read only if two spans touch
    for _, spans in lines:
        run = spans[0]["text"] if spans else ""  # what the span before reads together with the spans joined to it
        for left, span in pairwise(spans):
            text = span["text"]
            if _touch(left, span, run) and not _spaced(spaces(), left, span):
                span["text"] = (_SAME_MARK if _markup(left) == _markup(span) else _JOIN_MARK) + text
                run += text
            else:
                run = text


def _spaced(spaces: dict[tuple[int, int], list[Any]], left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Whether a run of white space lies between two spans of a line."""
    on_the_line = spaces.get((right["block"], right["line"]), [])
    return any(_between(space, left["bbox"], right["bbox"]) for space in on_the_line)


def _spaces(textpage: Any) -> dict[tuple[int, int], list[Any]]:
    """Where each line's runs of white space are. The library drops a span that holds nothing else.

    Blocks and lines are numbered as ``get_raw_lines`` numbers them.
    """
    blocks = [
        block
        for block in textpage.extractDICT()["blocks"]
        if block["type"] == 0 and not pymupdf.Rect(block["bbox"]).is_empty
    ]
    return {
        (number, place): [pymupdf.Rect(span["bbox"]) for span in line["spans"] if not span["text"].strip()]
        for number, block in enumerate(blocks)
        for place, line in enumerate(block["lines"])
    }


def _between(space: Any, left: Any, right: Any) -> bool:
    return bool(space.x0 >= left.x1 - 0.5 and space.x1 <= right.x0 + 0.5 and space.y0 < left.y1 and space.y1 > left.y0)


def _touch(left: dict[str, Any], right: dict[str, Any], run: str) -> bool:
    """Whether two neighbouring spans are one run of text on the page, with no space between them.

    # #CRITICAL: Data Integrity: joining what the page shows apart makes a wrong value
    # #VERIFY: tests/test_pdf_parsers.py::TestPyMuPDF4LLMSaysWhatThePageSays

    Only pieces MuPDF read as one line are joined: a form entry added after the page's text is usually in another.
    Raised and lowered text is not on the baseline. Digits are joined to a number only if set as it is, so that
    "$500" and a small note "1" do not read as "$5001", nor "$500." and a note "2" as "$500.2". Right-to-left text
    is left alone: its spans are read from right to left, so a space at their shared edge is at neither end looked at.
    So is an edge the font gives no character for ("\ufffd"), as that glyph may be the space.
    A span the library turns into a list dash is not joined to what follows: "*" and "500" would read "-500".
    """
    before, after = left["text"][-1:], right["text"][:1]
    size = min(left["size"], right["size"])
    # Set alike: font, size and how the glyphs are drawn (fake bold and outlines keep the first two)
    alike = (
        left["font"] == right["font"]
        and abs(left["size"] - right["size"]) <= 0.01 * size
        and left["char_flags"] == right["char_flags"]
    )
    return bool(
        (left["block"], left["line"]) == (right["block"], right["line"])
        and not (left["flags"] | right["flags"]) & pymupdf.TEXT_FONT_SUPERSCRIPT
        and abs(right["origin"][1] - left["origin"][1]) <= 0.05 * size
        and abs(right["bbox"].x0 - left["bbox"].x1) <= 0.1 * size  # the gap the library itself allows
        and not (before.isspace() or after.isspace())
        and (alike or not (run.rstrip(".,)]%")[-1:].isdigit() and after.isdigit()))
        and not any(unicodedata.bidirectional(char) in _RIGHT_TO_LEFT for char in left["text"] + right["text"])
        and "\ufffd" not in (left["text"][-1:], after)
        and not (left["char_flags"] ^ right["char_flags"]) & pymupdf.mupdf.FZ_STEXT_STRIKEOUT
        and left["color"] == right["color"]  # white text stays apart from what is shown
        and left["text"] not in _BULLETS  # its dash would join the item: "-500" reads as a negative amount
        and left["text"].strip() != "*",
    )


def _markup(span: dict[str, Any]) -> tuple[bool, ...]:
    """What pymupdf4llm wraps a span in: monospace, bold, italic and strikeout."""
    flags, char_flags = span["flags"], span["char_flags"]
    return (
        bool(flags & pymupdf.TEXT_FONT_MONOSPACED),
        bool(flags & pymupdf.TEXT_FONT_BOLD or char_flags & pymupdf.mupdf.FZ_STEXT_BOLD),
        bool(flags & pymupdf.TEXT_FONT_ITALIC),
        bool(char_flags & pymupdf.mupdf.FZ_STEXT_STRIKEOUT),
    )


def _close_up(found: re.Match[str]) -> str:
    """The markup left where a marked space was."""
    closing, opening, link, mark = found.groups()
    # The same markup goes on, so nothing closes and opens again
    if mark == _SAME_MARK and opening and closing.endswith(opening[::-1]):
        return closing[: -len(opening)] + link
    return closing + opening + link


def without_marks(markdown: str) -> str:
    """The Markdown of a page without the marks put into its lines, and without the spaces they mark."""
    closed_up = _MARKED_SPACE.sub(_close_up, markdown)
    return closed_up.replace(_SAME_MARK, "").replace(_JOIN_MARK, "").replace(HYPHEN_MARK, "")


def note_start(text: str) -> int:
    """Where the note starts in small raised text: after what ends the word before it, as "th" does in "15th"."""
    part = _PART_OF_THE_WORD.match(text)
    return part.end() if part else 0


def is_raised_small(span: dict[str, Any], left: float, before: tuple[float, float] | None) -> bool:
    """Whether a raised span is smaller than the text it touches on its left, as a footnote mark is.

    MuPDF also calls a span raised when it only sits higher than the first text of its line, as a value centred
    beside a label of two lines does; brackets there would read as a negative amount. ``before`` is the size and
    right edge of the text before the span, and ``left`` the span's own left edge.
    """
    if before is None or not span.get("flags", 0) & pymupdf.TEXT_FONT_SUPERSCRIPT:
        return False
    size, right = before
    own = span.get("size", 0.0)
    return bool(own < 0.9 * size and -0.5 * own < left - right < 0.25 * own)


def _bracket_note(span: dict[str, Any]) -> None:
    """Put brackets round the note in a span's characters, leaving what ends the word before it."""
    chars = span["chars"]
    start = note_start("".join(char["c"] for char in chars))
    note = chars[start:]
    if any(char["c"].strip() for char in note):
        span["chars"] = [*chars[:start], {**note[0], "c": "["}, *note, {**note[-1], "c": "]"}]


class _BracketedSuperscripts:
    """A text page whose footnote marks in one cell are in brackets."""

    def __init__(self, textpage: Any, cell: Any) -> None:
        self._textpage = textpage
        self._cell = pymupdf.Rect(cell)

    def extractRAWDICT(self) -> Any:  # NOSONAR - the name PyMuPDF calls
        data = self._textpage.extractRAWDICT()
        for block in data["blocks"]:
            for line in block.get("lines", []):
                self._mark_line(line["spans"])
        return data

    def _mark_line(self, spans: list[Any]) -> None:
        before: tuple[float, float] | None = None  # size and right edge of the text before the span
        for span in spans:
            inside = [char for char in span["chars"] if char["c"].strip() and self._holds(char["bbox"])]
            if not inside:
                continue
            right = inside[-1]["bbox"][2]
            if before is not None and is_raised_small(span, inside[0]["bbox"][0], before):
                _bracket_note(span)
                before = (before[0], right)  # a mark that follows is measured against the same text
            else:
                before = (span["size"], right)

    def _holds(self, box: Any) -> bool:
        char = pymupdf.Rect(box)
        return bool(abs(char & self._cell) > 0.5 * abs(char))


def _covered_cells(boxes: list[list[Any]], texts: list[list[Any]]) -> None:
    """Give each place covered by a merged cell the text of that cell, and of no other.

    PyMuPDF copies the text to the left first, so a cell spanning two rows gave its second row the value of the
    column beside it.
    """
    placed = [
        (box, text) for row, line in zip(boxes, texts, strict=True) for box, text in zip(row, line, strict=False) if box
    ]
    columns = len(boxes[0]) if boxes else 0
    lefts = [min((row[n][0] for row in boxes if row[n]), default=None) for n in range(columns)]
    for row, line in zip(boxes, texts, strict=True):
        top = max((box[1] for box in row if box), default=None)
        for n, box in enumerate(row):
            left = lefts[n]
            if box or top is None or left is None:
                continue
            x, y = left + 1, top + 1
            line[n] = next((text for (x0, y0, x1, y1), text in placed if x0 <= x < x1 and y0 <= y < y1), None)


def _bare(text: str) -> str:
    return "".join(char for char in text if char not in "[]" and not char.isspace())


def _header_names(found: Any, first_row: list[Any]) -> list[str]:
    """A table's column names, with the footnote marks of a first row that is its header."""
    names = list(found.header.names)
    if not found.header.external:  # these are read apart from the cells, so a footnote mark is joined there
        for n, box in enumerate(first_row[: len(names)]):
            marked = table.extract_cells(found.textpage, box).strip() if box else ""
            if "[" in marked and _bare(marked) == _bare(names[n] or ""):  # the same text, marks apart
                names[n] = marked
    return [(name or f"Col{n + 1}").replace("\n", "<br>") for n, name in enumerate(names)]


def _table_markdown(self: Any, clean: bool = False, fill_empty: bool = True) -> str:
    """``pymupdf.table.Table.to_markdown``, filling covered cells by where they are."""
    boxes = [list(row.cells) for row in self.rows]
    texts = [[table.extract_cells(self.textpage, box, markdown=True) if box else None for box in row] for row in boxes]
    if fill_empty:
        _covered_cells(boxes, texts)

    def written(text: str) -> str:
        return html.escape(text.replace("-", "&#45;")) if clean else text

    output = "|" + "".join(f"{written(name)}|" for name in _header_names(self, boxes[0])) + "\n"
    output += "|" + "|".join("---" for _ in range(self.col_count)) + "|\n"
    for row in texts[0 if self.header.external else 1 :]:
        output += "|" + "".join(f"{written(cell or '')}|" for cell in row) + "\n"
    return output + "\n"
