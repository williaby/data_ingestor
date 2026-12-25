"""
Tests for DocLayNetEvaluator.

Comprehensive tests to achieve 80%+ coverage for the evaluation framework.
"""

import json
from unittest.mock import Mock

import pymupdf
import pytest

from data_ingestor.core.models import Document, DocumentElement, DocumentFormat, ElementType
from data_ingestor.evaluation.doclaynet_evaluator import ELEMENT_TYPE_TO_COCO, DocLayNetEvaluator
from data_ingestor.evaluation.models import MetricType
from data_ingestor.parsers.pdf_parser import PyMuPDF4LLMParser, PyMuPDFParser


@pytest.fixture
def mock_coco_dir(tmp_path):
    """Create mock COCO directory structure."""
    coco_dir = tmp_path / "ground_truth" / "coco"
    coco_dir.mkdir(parents=True)

    # Create mock COCO data
    coco_data = {
        "categories": [
            {"id": 1, "name": "Caption"},
            {"id": 2, "name": "Text"},
            {"id": 3, "name": "Table"},
        ],
        "images": [
            {
                "id": 1,
                "file_name": "test_doc_123.png",
                "width": 1025,
                "height": 1025,
            },
            {
                "id": 2,
                "file_name": "test_doc_456.png",
                "width": 1025,
                "height": 1025,
            },
        ],
        "annotations": [
            {
                "id": 101,
                "image_id": 1,
                "category_id": 2,
                "bbox": [100, 50, 200, 30],
                "area": 6000,
            },
            {
                "id": 102,
                "image_id": 1,
                "category_id": 3,
                "bbox": [100, 100, 300, 150],
                "area": 45000,
            },
            {
                "id": 103,
                "image_id": 1,
                "category_id": 1,
                "bbox": [100, 270, 200, 20],
                "area": 4000,
            },
        ],
    }

    # Write to train, val, test splits
    for split in ["train", "val", "test"]:
        with open(coco_dir / f"{split}.json", "w") as f:
            json.dump(coco_data, f)

    return tmp_path / "ground_truth"


@pytest.fixture
def evaluator(mock_coco_dir):
    """Create DocLayNetEvaluator with mock COCO data."""
    return DocLayNetEvaluator(mock_coco_dir)


@pytest.fixture
def image_sized_pdf(tmp_path):
    """A one-page PDF the size of the annotated image, so points and pixels coincide."""
    path = tmp_path / "image_sized.pdf"
    pdf = pymupdf.open()
    pdf.new_page(width=1025, height=1025)
    pdf.save(path)
    pdf.close()
    return str(path)


@pytest.fixture
def sample_document(image_sized_pdf):
    """Create sample parsed document with mock elements."""
    # Create mock elements with required attributes for evaluator
    elem1 = Mock()
    elem1.element_type = Mock(value="narrative_text")
    elem1.metadata = Mock(coordinates=[100, 50, 300, 80])
    elem1.bbox = None

    elem2 = Mock()
    elem2.element_type = Mock(value="table")
    elem2.metadata = Mock(coordinates=[100, 100, 400, 250])
    elem2.bbox = None

    elem3 = Mock()
    elem3.element_type = Mock(value="title")
    elem3.metadata = Mock(coordinates=[100, 270, 300, 290])
    elem3.bbox = None

    doc = Mock(spec=Document)
    doc.elements = [elem1, elem2, elem3]
    doc.metadata = {"doc_id": "test_doc_123"}
    doc.source_path = image_sized_pdf

    return doc


@pytest.fixture
def sample_ground_truth():
    """Create sample ground truth layout."""
    return {
        "layout": {
            "width": 1025,
            "height": 1025,
            "annotations": [
                {
                    "id": 101,
                    "bbox": [100, 50, 200, 30],
                    "category": "Text",
                    "category_id": 2,
                    "area": 6000,
                },
                {
                    "id": 102,
                    "bbox": [100, 100, 300, 150],
                    "category": "Table",
                    "category_id": 3,
                    "area": 45000,
                },
                {
                    "id": 103,
                    "bbox": [100, 270, 200, 20],
                    "category": "Caption",
                    "category_id": 1,
                    "area": 4000,
                },
            ],
        },
    }


class TestDocLayNetEvaluatorInitialization:
    """Test DocLayNetEvaluator initialization."""

    def test_initialization_with_coco_dir(self, mock_coco_dir):
        """Test initialization with valid COCO directory."""
        evaluator = DocLayNetEvaluator(mock_coco_dir)

        assert evaluator.dataset_name == "doclaynet"
        assert evaluator.ground_truth_dir == mock_coco_dir
        assert len(evaluator._coco_data) == 3  # train, val, test
        assert "train" in evaluator._coco_data
        assert "val" in evaluator._coco_data
        assert "test" in evaluator._coco_data

    def test_initialization_without_coco_dir(self, tmp_path):
        """Test initialization when COCO directory doesn't exist."""
        gt_dir = tmp_path / "ground_truth"
        gt_dir.mkdir(parents=True)

        evaluator = DocLayNetEvaluator(gt_dir)

        assert evaluator.dataset_name == "doclaynet"
        assert len(evaluator._coco_data) == 0

    def test_coco_data_structure(self, evaluator):
        """Test COCO data structure after loading."""
        for split in ["train", "val", "test"]:
            assert split in evaluator._coco_data
            assert "filename_map" in evaluator._coco_data[split]
            assert "image_annotations" in evaluator._coco_data[split]
            assert "category_map" in evaluator._coco_data[split]
            assert "images_count" in evaluator._coco_data[split]
            assert "annotations_count" in evaluator._coco_data[split]


class TestDocLayNetEvaluatorEvaluateDocument:
    """Test evaluate_document method."""

    def test_evaluate_document_success(self, evaluator, sample_document, sample_ground_truth):
        """Test successful document evaluation."""
        result = evaluator.evaluate_document(sample_document, sample_ground_truth)

        assert result.success is True
        assert result.document_id == "test_doc_123"
        assert result.dataset == "doclaynet"
        assert len(result.metrics) > 0

        # Boxes exist, so layout is scored
        assert MetricType.LAYOUT_F1 in [m.name for m in result.metrics]

    def test_evaluate_document_without_bboxes(self, evaluator, sample_ground_truth):
        """Test evaluation when document has no bounding boxes."""
        # Create document without bounding boxes
        elem = Mock()
        elem.element_type = Mock(value="narrative_text")
        elem.metadata = Mock(coordinates=None)
        elem.bbox = None

        document = Mock(spec=Document)
        document.elements = [elem]
        document.metadata = {"doc_id": "test_doc_no_bbox"}

        result = evaluator.evaluate_document(document, sample_ground_truth)

        # Without boxes neither layout nor reading order can be measured
        assert result.success is True
        assert result.metrics == []

    def test_evaluate_document_missing_layout(self, evaluator, sample_document):
        """Test evaluation with missing layout in ground truth."""
        invalid_gt = {"no_layout": {}}

        result = evaluator.evaluate_document(sample_document, invalid_gt)

        assert result.success is False
        assert "layout annotations missing" in result.error.lower()

    def test_evaluate_document_validation_error(self, evaluator, sample_ground_truth):
        """Test evaluation with None predicted document."""
        with pytest.raises(ValueError, match="Predicted document is None"):
            evaluator.evaluate_document(None, sample_ground_truth)


class TestDocLayNetEvaluatorBoxConversion:
    """Test bounding box conversion methods."""

    def test_elements_to_boxes(self, evaluator, sample_document):
        """Test converting document elements to boxes."""
        boxes = evaluator._elements_to_boxes(sample_document)

        assert len(boxes) == 3
        assert all("bbox" in box for box in boxes)
        assert all("class" in box for box in boxes)
        assert all("id" in box for box in boxes)
        assert all("confidence" in box for box in boxes)

    def test_elements_to_boxes_no_coords(self, evaluator):
        """Test elements without coordinates."""
        elem = Mock()
        elem.element_type = Mock(value="narrative_text")
        elem.metadata = Mock(coordinates=None)
        elem.bbox = None

        document = Mock(spec=Document)
        document.elements = [elem]

        boxes = evaluator._elements_to_boxes(document)

        # Should return empty list for elements without coords
        assert len(boxes) == 0

    def test_elements_to_boxes_with_legacy_bbox(self, evaluator):
        """Test elements with legacy bbox field."""
        elem = Mock()
        elem.element_type = Mock(value="narrative_text")
        elem.metadata = Mock(coordinates=None)
        elem.bbox = [10, 20, 100, 50]

        document = Mock(spec=Document)
        document.elements = [elem]

        boxes = evaluator._elements_to_boxes(document)

        assert len(boxes) == 1
        assert boxes[0]["bbox"] == [10, 20, 100, 50]

    def test_annotations_to_boxes(self, evaluator, sample_ground_truth):
        """Test converting COCO annotations to boxes."""
        layout = sample_ground_truth["layout"]
        boxes = evaluator._annotations_to_boxes(layout)

        assert len(boxes) == 3

        # First box
        assert boxes[0]["id"] == "101"
        assert boxes[0]["class"] == "Text"
        assert boxes[0]["bbox"] == [100, 50, 300, 80]  # [x, y, x+w, y+h]

        # Second box
        assert boxes[1]["bbox"] == [100, 100, 400, 250]

    def test_annotations_to_boxes_empty(self, evaluator):
        """Test empty annotations."""
        boxes = evaluator._annotations_to_boxes({"annotations": []})

        assert len(boxes) == 0

    def test_annotations_to_boxes_invalid_bbox(self, evaluator):
        """Test annotations with invalid bbox."""
        layout = {
            "annotations": [
                {"id": 1, "bbox": [100, 50], "category": "Text"},  # Invalid: only 2 values
                {"id": 2, "bbox": [10, 20, 30, 40], "category": "Table"},  # Valid
            ],
        }

        boxes = evaluator._annotations_to_boxes(layout)

        # Should skip invalid bbox
        assert len(boxes) == 1
        assert boxes[0]["id"] == "2"


class TestDocLayNetEvaluatorReadingOrder:
    """Test reading order extraction."""

    def test_extract_ground_truth_order_with_reading_order(self, evaluator):
        """Test extracting ground truth reading order when explicit order exists."""
        layout = {
            "annotations": [
                {"id": 1, "reading_order": 2, "bbox": [0, 100, 10, 10]},
                {"id": 2, "reading_order": 1, "bbox": [0, 50, 10, 10]},
                {"id": 3, "reading_order": 3, "bbox": [0, 150, 10, 10]},
            ],
        }

        order = evaluator._extract_ground_truth_order(layout)

        # Should be sorted by reading_order
        assert order == ["2", "1", "3"]

    def test_extract_ground_truth_order_without_reading_order(self, evaluator):
        """Position is not reading order, so there is no order to compare against."""
        layout = {
            "annotations": [
                {"id": 1, "bbox": [0, 300, 100, 20]},
                {"id": 2, "bbox": [0, 100, 100, 20]},
            ],
        }

        assert evaluator._extract_ground_truth_order(layout) == []

    def test_extract_ground_truth_order_empty(self, evaluator):
        """Test empty annotations."""
        order = evaluator._extract_ground_truth_order({"annotations": []})

        assert len(order) == 0


class TestDocLayNetEvaluatorGroundTruthLoading:
    """Test ground truth loading from COCO data."""

    def test_load_ground_truth_success(self, evaluator):
        """Test successful ground truth loading."""
        gt = evaluator.load_ground_truth("test_doc_123")

        assert gt is not None
        assert "layout" in gt
        assert "annotations" in gt["layout"]
        assert len(gt["layout"]["annotations"]) == 3

    def test_load_ground_truth_not_found(self, evaluator):
        """Test loading ground truth for non-existent document."""
        gt = evaluator.load_ground_truth("nonexistent_doc")

        assert gt is None

    def test_load_ground_truth_no_coco_data(self, tmp_path):
        """Test loading when COCO data not available."""
        gt_dir = tmp_path / "ground_truth"
        gt_dir.mkdir(parents=True)

        evaluator = DocLayNetEvaluator(gt_dir)
        gt = evaluator.load_ground_truth("test_doc")

        assert gt is None

    def test_load_ground_truth_annotation_format(self, evaluator):
        """Test ground truth annotation format conversion."""
        gt = evaluator.load_ground_truth("test_doc_123")

        assert gt is not None

        ann = gt["layout"]["annotations"][0]
        assert "id" in ann
        assert "bbox" in ann
        assert "category" in ann
        assert "category_id" in ann
        assert "area" in ann


class TestDocLayNetEvaluatorBaselineTargets:
    """Test baseline targets."""

    def test_get_baseline_targets(self, evaluator):
        """Test baseline targets retrieval."""
        targets = evaluator.get_baseline_targets()

        assert MetricType.READING_ORDER_F1 in targets
        assert MetricType.KENDALL_TAU in targets
        # The planned 0.70 was an mAP target, which layout F1 cannot be compared with.
        assert MetricType.LAYOUT_F1 not in targets

        assert targets[MetricType.READING_ORDER_F1] == 0.85
        assert targets[MetricType.KENDALL_TAU] == 0.80


class TestDocLayNetEvaluatorIntegration:
    """Integration tests for full evaluation workflow."""

    def test_full_evaluation_workflow(self, evaluator, sample_document):
        """Test complete evaluation workflow from load to result."""
        # Load ground truth
        gt = evaluator.load_ground_truth("test_doc_123")
        assert gt is not None

        # Evaluate document
        result = evaluator.evaluate_document(sample_document, gt)

        # Verify result
        assert result.success is True
        assert result.document_id == "test_doc_123"
        assert len(result.metrics) > 0

        # Check result dict conversion
        result_dict = result.to_dict()
        assert "document_id" in result_dict
        assert "metrics" in result_dict
        assert "success" in result_dict

    def test_batch_evaluation(self, evaluator, sample_document):
        """Test batch evaluation of multiple documents."""
        # Create batch of documents (test_doc_123 has annotations, test_doc_456 doesn't)
        documents = [
            (sample_document, "test_doc_123"),
        ]

        results = []
        for doc, doc_id in documents:
            doc.metadata["doc_id"] = doc_id
            gt = evaluator.load_ground_truth(doc_id)
            if gt:
                result = evaluator.evaluate_document(doc, gt)
                results.append(result)

        # Only test_doc_123 should have ground truth annotations
        assert len(results) == 1
        assert all(r.success for r in results)

    def test_evaluation_with_baseline_comparison(self, evaluator, sample_document):
        """Test evaluation with baseline comparison."""
        gt = evaluator.load_ground_truth("test_doc_123")
        result = evaluator.evaluate_document(sample_document, gt)

        targets = evaluator.get_baseline_targets()

        # Compare metrics against targets
        for metric in result.metrics:
            if metric.name in targets:
                target = targets[metric.name]
                # Just verify comparison works (actual values depend on test data)
                comparison = metric.value >= target
                assert isinstance(comparison, bool)


class TestReversedReadingOrder:
    """A reversed page must pull the average down, not vanish from it."""

    @staticmethod
    def _document(doc_id, boxes, source_path):
        elements = []
        for box in boxes:
            element = Mock()
            element.element_type = Mock(value="narrative_text")
            element.metadata = Mock(coordinates=box)
            element.bbox = None
            elements.append(element)
        doc = Mock(spec=Document)
        doc.elements = elements
        doc.metadata = {"doc_id": doc_id}
        doc.source_path = source_path
        return doc

    def test_reversed_page_counts_in_the_mean(self, evaluator, image_sized_pdf):
        """One correct page (tau 1) and one reversed page (tau -1) average to 0."""
        boxes = [[0, 0, 100, 20], [0, 100, 100, 120], [0, 200, 100, 220]]
        ground_truth = {
            "layout": {
                "width": 1025,
                "height": 1025,
                "annotations": [
                    {"id": i, "bbox": [0, i * 100, 100, 20], "category": "Text", "reading_order": i} for i in range(3)
                ],
            },
        }

        results = [
            evaluator.evaluate_document(self._document("forward", boxes, image_sized_pdf), ground_truth),
            evaluator.evaluate_document(self._document("reversed", boxes[::-1], image_sized_pdf), ground_truth),
        ]
        aggregated = evaluator.aggregate_results(results)

        assert [r.error for r in results] == [None, None]
        assert results[1].get_metric_value(MetricType.KENDALL_TAU) == -1.0
        assert aggregated.mean_metrics[MetricType.KENDALL_TAU] == 0.0


class TestElementTypeMapping:
    """Every class a parser emits must land on a DocLayNet category."""

    def test_keys_are_element_types(self):
        """A key that is not an ElementType value can never match a parsed element."""
        assert set(ELEMENT_TYPE_TO_COCO) <= set(ElementType)

    @pytest.mark.parametrize(
        ("element_type", "category"),
        [
            (ElementType.PARAGRAPH, "Text"),
            (ElementType.NARRATIVE_TEXT, "Text"),
            (ElementType.HEADING, "Section-header"),
            (ElementType.TITLE, "Title"),
            (ElementType.FIGURE_CAPTION, "Caption"),
            (ElementType.CAPTION, "Caption"),
            (ElementType.HEADER, "Page-header"),
            (ElementType.FOOTER, "Page-footer"),
            (ElementType.LIST, "List-item"),
            (ElementType.LIST_ITEM, "List-item"),
            (ElementType.IMAGE, "Picture"),
            (ElementType.TABLE, "Table"),
            (ElementType.FORMULA, "Formula"),
            (ElementType.FOOTNOTE, "Footnote"),
        ],
    )
    def test_element_type_maps_to_category(self, element_type, category):
        """Each ElementType with a DocLayNet counterpart is mapped to it."""
        assert ELEMENT_TYPE_TO_COCO[element_type] == category

    def test_all_types_the_pymupdf_parsers_emit_are_mapped(self, tmp_path):
        """PyMuPDF and PyMuPDF4LLM emit title, heading and paragraph."""
        path = tmp_path / "page.pdf"
        pdf = pymupdf.open()
        page = pdf.new_page()
        page.insert_text((72, 80), "A Large Title", fontsize=24)
        page.insert_text((72, 140), "A Section Heading", fontsize=15)
        for line in range(6):
            page.insert_text((72, 200 + 14 * line), "Ordinary body text that ends with a full stop.", fontsize=10)
        pdf.save(path)
        pdf.close()

        emitted = set()
        for parser in (PyMuPDFParser(), PyMuPDF4LLMParser()):
            result = parser.parse(Document(source_path=str(path), format=DocumentFormat.PDF))
            assert result.success, result.error_message
            emitted |= {element.element_type for element in result.elements}

        assert {ElementType.TITLE, ElementType.HEADING, ElementType.PARAGRAPH} <= emitted
        assert emitted <= set(ELEMENT_TYPE_TO_COCO)


# DocLayNet pages are rendered to square 1025 x 1025 px images; a US Letter PDF page is 612 x 792 points.
_IMAGE_SIZE = 1025
_PARAGRAPH = " ".join(["Body text of one paragraph that wraps over several lines."] * 6)


def _layout_pdf(path, rotation=0):
    """Write a Letter page with a title, a section heading and a wrapped paragraph."""
    pdf = pymupdf.open()
    page = pdf.new_page(width=612, height=792)
    page.insert_text((72, 90), "A Large Title", fontsize=24)
    page.insert_text((72, 160), "A Section Heading", fontsize=15)
    page.insert_textbox(pymupdf.Rect(72, 220, 540, 420), _PARAGRAPH, fontsize=10)
    page.set_rotation(rotation)
    pdf.save(path)
    pdf.close()


def _coco_ground_truth(tmp_path, pdf_path, to_visible=lambda box: box, page_size=(612, 792)):
    """Annotate MuPDF's own block boxes in image pixels, as COCO [x, y, width, height]."""
    with pymupdf.open(pdf_path) as pdf:
        blocks = [block["bbox"] for block in pdf[0].get_text("dict")["blocks"]]
    assert len(blocks) == 3
    scale_x, scale_y = _IMAGE_SIZE / page_size[0], _IMAGE_SIZE / page_size[1]
    annotations = []
    for order, (block, category) in enumerate(zip(blocks, [1, 2, 3], strict=True)):
        x0, y0, x1, y1 = to_visible(block)
        bbox = [x0 * scale_x, y0 * scale_y, (x1 - x0) * scale_x, (y1 - y0) * scale_y]
        annotations.append(
            {"id": order + 1, "image_id": 1, "category_id": category, "bbox": bbox, "reading_order": order},
        )
    coco_dir = tmp_path / "ground_truth" / "coco"
    coco_dir.mkdir(parents=True)
    coco = {
        "categories": [{"id": 1, "name": "Title"}, {"id": 2, "name": "Section-header"}, {"id": 3, "name": "Text"}],
        "images": [{"id": 1, "file_name": "page.png", "width": _IMAGE_SIZE, "height": _IMAGE_SIZE}],
        "annotations": annotations,
    }
    (coco_dir / "train.json").write_text(json.dumps(coco))
    return DocLayNetEvaluator(tmp_path / "ground_truth")


def _parse(pdf_path):
    document = Document(source_path=str(pdf_path), format=DocumentFormat.PDF, metadata={"doc_id": "page"})
    parsed = PyMuPDFParser().parse(document)
    assert parsed.success, parsed.error_message
    document.elements = parsed.elements
    return document


class TestPdfPointsAgainstImagePixels:
    """Predicted boxes are PDF points; DocLayNet boxes are pixels of a resized page image."""

    def test_perfect_parse_of_a_real_page_scores_one(self, tmp_path):
        """Ground truth built from the page's own blocks must score 1.0 on every metric."""
        pdf_path = tmp_path / "page.pdf"
        _layout_pdf(pdf_path)
        evaluator = _coco_ground_truth(tmp_path, pdf_path)
        document = _parse(pdf_path)
        assert len(document.elements) > 3  # the paragraph gives one element per line

        result = evaluator.evaluate_document(document, evaluator.load_ground_truth("page"))

        assert result.error is None
        assert {m.name: m.value for m in result.metrics} == {
            MetricType.LAYOUT_F1: 1.0,
            MetricType.READING_ORDER_F1: 1.0,
            MetricType.KENDALL_TAU: 1.0,
        }

    def test_rotated_page_is_compared_as_displayed(self, tmp_path):
        """PyMuPDF reports text boxes unrotated; the annotated image shows the page rotated."""
        pdf_path = tmp_path / "page.pdf"
        _layout_pdf(pdf_path, rotation=90)
        # A quarter turn clockwise of a 612 x 792 page: (x, y) becomes (792 - y, x).
        evaluator = _coco_ground_truth(
            tmp_path,
            pdf_path,
            to_visible=lambda b: (792 - b[3], b[0], 792 - b[1], b[2]),
            page_size=(792, 612),
        )

        result = evaluator.evaluate_document(_parse(pdf_path), evaluator.load_ground_truth("page"))

        assert result.error is None
        assert result.get_metric_value(MetricType.LAYOUT_F1) == 1.0

    def test_region_with_mixed_line_labels_is_counted_once_per_class(self, tmp_path):
        """A capitals line inside a paragraph adds one wrong heading, not a second paragraph."""
        pdf_path = tmp_path / "page.pdf"
        pdf = pymupdf.open()
        page = pdf.new_page(width=612, height=792)
        page.insert_textbox(pymupdf.Rect(72, 72, 500, 300), "The agency is\nNASA\nand work goes on.", fontsize=11)
        ((x0, y0, x1, y1),) = [block["bbox"] for block in page.get_text("dict")["blocks"]]
        pdf.save(pdf_path)
        pdf.close()
        document = _parse(pdf_path)
        assert [e.element_type for e in document.elements] == [
            ElementType.PARAGRAPH,
            ElementType.HEADING,
            ElementType.PARAGRAPH,
        ]
        scale_x, scale_y = _IMAGE_SIZE / 612, _IMAGE_SIZE / 792
        bbox = [x0 * scale_x, y0 * scale_y, (x1 - x0) * scale_x, (y1 - y0) * scale_y]
        layout = {"width": _IMAGE_SIZE, "height": _IMAGE_SIZE}
        layout["annotations"] = [{"id": 1, "category": "Text", "bbox": bbox}]

        result = DocLayNetEvaluator(tmp_path).evaluate_document(document, {"layout": layout})

        assert result.get_metric(MetricType.LAYOUT_F1).metadata["pred_boxes"] == 2
        # Text is found exactly (1.0); the extra Section-header claim is wrong (0.0).
        assert result.get_metric_value(MetricType.LAYOUT_F1) == 0.5

    def test_boxes_are_scaled_per_axis(self, evaluator, tmp_path):
        """On a 612 x 792 page, x scales by 1025/612 and y by 1025/792."""
        pdf_path = tmp_path / "letter.pdf"
        _layout_pdf(pdf_path)
        document = Document(source_path=str(pdf_path), format=DocumentFormat.PDF)

        scaled = evaluator._to_image_space(
            [{"id": "a", "class": "Text", "bbox": [61.2, 79.2, 306, 396]}],
            document,
            {"width": 1025, "height": 1025},
        )

        assert scaled[0]["bbox"] == pytest.approx([102.5, 102.5, 512.5, 512.5], abs=1e-3)

    @pytest.mark.parametrize(
        ("pages", "image_size", "message"),
        [
            (0, {"width": 1025, "height": 1025}, "page size unknown"),
            (1, {}, "image size unknown"),
            (2, {"width": 1025, "height": 1025}, "single pages"),
        ],
    )
    def test_unknown_geometry_is_an_error_not_a_zero(self, evaluator, tmp_path, pages, image_size, message):
        """Without both sizes, or with more than one page, there is no score to report."""
        pdf_path = tmp_path / "page.pdf"
        if pages:
            pdf = pymupdf.open()
            for _ in range(pages):
                pdf.new_page()
            pdf.save(pdf_path)
            pdf.close()
        element = DocumentElement(element_type=ElementType.PARAGRAPH, content="x", bbox=(0, 0, 10, 10), page_number=1)
        source_path = str(pdf_path) if pages else None
        document = Document(source_path=source_path, format=DocumentFormat.PDF, elements=[element])
        ground_truth = {"layout": {**image_size, "annotations": [{"id": 1, "bbox": [0, 0, 10, 10]}]}}

        result = evaluator.evaluate_document(document, ground_truth)

        assert result.success is False
        assert message in result.error
        assert result.metrics == []


class TestReadingOrderIsOnlyReportedWhenMeasured:
    """No reading order in the ground truth, or no boxes from the parser, means no score."""

    reading_order = (MetricType.READING_ORDER_F1, MetricType.KENDALL_TAU)

    def test_no_score_without_an_annotated_reading_order(self, evaluator, sample_document, sample_ground_truth):
        """DocLayNet has no reading order, and sorting by y is wrong on two-column pages."""
        result = evaluator.evaluate_document(sample_document, sample_ground_truth)

        assert result.success is True
        assert [result.get_metric(name) for name in self.reading_order] == [None, None]

    def test_no_score_for_a_parser_without_boxes(self, tmp_path):
        """PyMuPDF4LLM elements cannot be located, so nothing is recorded instead of 0."""
        pdf_path = tmp_path / "page.pdf"
        _layout_pdf(pdf_path)
        evaluator = _coco_ground_truth(tmp_path, pdf_path)
        document = Document(source_path=str(pdf_path), format=DocumentFormat.PDF, parser_used="PyMuPDF4LLMParser")
        parsed = PyMuPDF4LLMParser().parse(document)
        assert parsed.success, parsed.error_message
        assert parsed.elements
        document.elements = parsed.elements

        result = evaluator.evaluate_document(document, evaluator.load_ground_truth("page"))

        assert result.success is True
        assert result.metrics == []

    def test_unmatched_regions_cost_precision(self, evaluator, image_sized_pdf):
        """One annotation found, one stray region: precision 1/2, recall 1/1, F1 = 2/3."""
        boxes = [(0, 0, 100, 20), (500, 500, 600, 520)]
        document = Document(
            source_path=image_sized_pdf,
            format=DocumentFormat.PDF,
            elements=[DocumentElement(element_type=ElementType.PARAGRAPH, content="x", bbox=box) for box in boxes],
        )
        ground_truth = {
            "layout": {
                "width": 1025,
                "height": 1025,
                "annotations": [{"id": 1, "bbox": [0, 0, 100, 20], "category": "Text", "reading_order": 0}],
            },
        }

        result = evaluator.evaluate_document(document, ground_truth)

        assert result.get_metric_value(MetricType.READING_ORDER_F1) == pytest.approx(2 / 3)
        # A single common region has no pair to correlate.
        assert result.get_metric(MetricType.KENDALL_TAU) is None

    def test_page_with_nothing_extracted_is_a_miss_for_a_parser_with_boxes(self, evaluator, image_sized_pdf):
        """PyMuPDF finding no text must pull the mean down, not drop the page from it."""
        document = Document(source_path=image_sized_pdf, format=DocumentFormat.PDF, parser_used="PyMuPDFParser")
        ground_truth = {
            "layout": {
                "width": 1025,
                "height": 1025,
                "annotations": [{"id": 1, "bbox": [0, 0, 100, 20], "category": "Text", "reading_order": 0}],
            },
        }

        result = evaluator.evaluate_document(document, ground_truth)

        assert {m.name: m.value for m in result.metrics} == {
            MetricType.LAYOUT_F1: 0.0,
            MetricType.READING_ORDER_F1: 0.0,
        }
