"""
DocLayNet dataset evaluator.

Evaluates layout detection across 11 document element classes, and reading order when the
annotations carry one (DocLayNet's own do not).

Metrics:
- Layout F1: per-class F1 at IoU 0.5, averaged over classes
- Reading Order F1: Sequence correctness
- Kendall tau: Rank correlation for element ordering
"""

import json
import logging
from pathlib import Path

import pymupdf

from data_ingestor.core.models import Document, ElementType
from data_ingestor.evaluation.base import BaseEvaluator
from data_ingestor.evaluation.metrics import (
    calculate_kendall_tau,
    calculate_layout_f1,
    calculate_reading_order_f1,
)
from data_ingestor.evaluation.metrics.layout_metrics import _calculate_iou
from data_ingestor.evaluation.models import EvaluationResult, MetricScore, MetricType

logger = logging.getLogger(__name__)

# Mapping from internal element types to DocLayNet COCO categories
# #CRITICAL: This mapping must cover all element types produced by parsers
# #VERIFY: All 11 DocLayNet categories are represented
ELEMENT_TYPE_TO_COCO = {
    ElementType.PARAGRAPH: "Text",
    ElementType.NARRATIVE_TEXT: "Text",
    ElementType.LIST: "List-item",
    ElementType.LIST_ITEM: "List-item",
    ElementType.TABLE: "Table",
    ElementType.TITLE: "Title",
    ElementType.HEADING: "Section-header",
    ElementType.CAPTION: "Caption",
    ElementType.FIGURE_CAPTION: "Caption",
    ElementType.FOOTNOTE: "Footnote",
    ElementType.FORMULA: "Formula",
    ElementType.HEADER: "Page-header",
    ElementType.FOOTER: "Page-footer",
    ElementType.IMAGE: "Picture",
}


# DocLayNet's annotation files, one per split.
SPLITS = ("train", "val", "test")

# Parsers that report where their text is. For them a page with nothing extracted is a miss,
# while for the others layout is simply not measured.
PARSERS_WITH_BOXES = frozenset({"PyMuPDFParser"})


class DocLayNetEvaluator(BaseEvaluator):
    """
    Evaluator for DocLayNet dataset (layout and reading order).

    DocLayNet provides human-annotated layout labels for 11 element classes
    across diverse document types (financial reports, manuals, patents, papers).

    Layout classes:
    1. Caption      7. Picture
    2. Footnote     8. Section-header
    3. Formula      9. Table
    4. List-item   10. Text
    5. Page-footer 11. Title
    6. Page-header
    """

    def __init__(self, ground_truth_dir: Path, coco_dir: Path | None = None) -> None:
        """
        Initialize DocLayNet evaluator.

        Args:
            ground_truth_dir: Path to DocLayNet ground truth annotations (JSON)
            coco_dir: Directory holding train.json, val.json and test.json
                (default: ground_truth_dir/coco)
        """
        super().__init__("doclaynet", ground_truth_dir)

        # Cache for COCO JSON data (loaded once for efficiency)
        # #ASSUME: COCO files are in coco_dir
        # #VERIFY: All three splits (train, val, test) are available
        self._coco_data = {}
        self._coco_dir = Path(coco_dir) if coco_dir else self.ground_truth_dir / "coco"

        if not self._coco_dir.exists():
            logger.warning(f"COCO directory not found: {self._coco_dir}")
        else:
            self._load_coco_data()

    def evaluate_document(
        self,
        predicted: Document,
        ground_truth: dict,
    ) -> EvaluationResult:
        """
        Evaluate a document against DocLayNet ground truth.

        Args:
            predicted: Parsed document from our pipeline
            ground_truth: Dict with 'layout' annotations (COCO format)

        Returns:
            EvaluationResult with layout and reading order metrics
        """
        # Validate inputs
        self.validate_document(predicted, ground_truth)

        doc_id = predicted.metadata.get("doc_id", "unknown")
        result = EvaluationResult(
            document_id=doc_id,
            dataset=self.dataset_name,
        )

        try:
            # Extract layout annotations
            gt_layout = ground_truth.get("layout", {})
            if not gt_layout:
                raise ValueError("Ground truth layout annotations missing")

            # Convert document elements to layout boxes, in the annotated image's pixels
            pred_boxes = self._elements_to_boxes(predicted)
            if pred_boxes:
                pred_boxes = self._to_image_space(pred_boxes, predicted, gt_layout)
            gt_boxes = self._annotations_to_boxes(gt_layout)
            locates_text = bool(pred_boxes) or (not predicted.elements and predicted.parser_used in PARSERS_WITH_BOXES)

            # Calculate layout detection F1 (only if parser provides bounding boxes)
            # #ASSUME: Parsers without layout detection don't provide bounding boxes
            # #VERIFY: PyMuPDF4LLM will have 0 predicted boxes
            if locates_text:
                layout_f1 = calculate_layout_f1(pred_boxes, gt_boxes, iou_threshold=0.5)

                result.metrics.append(
                    MetricScore(
                        name=MetricType.LAYOUT_F1,
                        value=layout_f1,
                        metadata={
                            "iou_threshold": 0.5,
                            "pred_boxes": len(pred_boxes),
                            "gt_boxes": len(gt_boxes),
                        },
                    ),
                )
            else:
                logger.info(
                    f"Skipping layout F1 for {doc_id}: Parser does not provide bounding boxes",
                )

            # Reading order needs a parser that locates its text and an annotated order.
            gt_order = self._extract_ground_truth_order(gt_layout)

            if locates_text and gt_order:
                pred_order = self._predicted_order(pred_boxes, gt_boxes, iou_threshold=0.3)
                result.metrics.append(
                    MetricScore(
                        name=MetricType.READING_ORDER_F1,
                        value=calculate_reading_order_f1(pred_order, gt_order),
                        metadata={
                            "pred_elements": len(pred_order),
                            "gt_elements": len(gt_order),
                        },
                    ),
                )
                # A rank correlation needs at least one pair.
                if len(set(pred_order) & set(gt_order)) >= 2:
                    result.metrics.append(
                        MetricScore(
                            name=MetricType.KENDALL_TAU,
                            value=calculate_kendall_tau(pred_order, gt_order),
                        ),
                    )

        except Exception as e:
            result.success = False
            result.error = str(e)
            result.metrics = []  # part of a scoring says nothing, and every score kept is averaged

        return result

    def _elements_to_boxes(self, document: Document) -> list[dict]:
        """
        Convert document elements to one bounding box per detected region.

        Elements of one class with the same page and box are one region: PyMuPDF emits
        an element per text line, each carrying its whole block's box, and the lines of a
        block can be labelled differently (text, a capitals line, text again).

        Args:
            document: Parsed document

        Returns:
            List of boxes with class and bbox coordinates, in the parser's coordinate space
        """
        boxes = []
        seen_regions = set()

        for i, element in enumerate(document.elements):
            # Extract bounding box from metadata
            # #ASSUME: Elements have bounding box coordinates in metadata or legacy bbox field
            # #VERIFY: Bounding box format is [x1, y1, x2, y2]
            # #CRITICAL: ElementMetadata is Pydantic model, use attribute access not .get()
            bbox = element.metadata.coordinates or element.bbox

            if bbox:
                # Map internal element type to COCO category
                element_type = element.element_type.value
                coco_category = ELEMENT_TYPE_TO_COCO.get(element_type, element_type)

                page_number = element.page_number or element.metadata.page_number
                region = (page_number, tuple(bbox), coco_category)
                if region in seen_regions:
                    continue
                seen_regions.add(region)

                boxes.append(
                    {
                        "id": f"{element_type}_{i}",
                        "class": coco_category,  # Use COCO category for matching
                        "bbox": bbox,
                        "confidence": 1.0,  # Default confidence
                    },
                )

        return boxes

    def _to_image_space(
        self,
        boxes: list[dict],
        document: Document,
        gt_layout: dict,
    ) -> list[dict]:
        """
        Scale boxes from PDF points to the pixels of the annotated page image.

        DocLayNet annotates PNG renderings resized to 1025 x 1025, so each axis has its
        own scale. PyMuPDF reports text boxes on the unrotated page, hence the rotation.

        Args:
            boxes: Predicted boxes in PDF points, top-left origin
            document: Parsed document, whose source PDF gives the page size
            gt_layout: Ground truth layout with the image 'width' and 'height'

        Returns:
            Copies of the boxes with bbox in image pixels

        Raises:
            ValueError: If either size is unknown, or the PDF has more than one page
        """
        image_width, image_height = gt_layout.get("width"), gt_layout.get("height")
        if not image_width or not image_height:
            raise ValueError("Ground truth image size unknown: cannot compare PDF points with image pixels")

        path = document.source_path
        if not path or not Path(path).is_file():
            raise ValueError(f"PDF page size unknown: no readable source file ({path})")

        with pymupdf.open(path) as pdf:
            if pdf.page_count != 1:
                raise ValueError(f"DocLayNet annotates single pages, but {path} has {pdf.page_count}")
            page = pdf[0]
            scale_x = image_width / page.rect.width
            scale_y = image_height / page.rect.height
            rotation = page.rotation_matrix

        scaled = []
        for box in boxes:
            rect = pymupdf.Rect(box["bbox"]) * rotation
            bbox = [rect.x0 * scale_x, rect.y0 * scale_y, rect.x1 * scale_x, rect.y1 * scale_y]
            scaled.append({**box, "bbox": bbox})

        return scaled

    def _annotations_to_boxes(self, layout: dict) -> list[dict]:
        """
        Convert COCO-format annotations to boxes.

        Args:
            layout: COCO-format layout annotations

        Returns:
            List of boxes
        """
        boxes = []

        annotations = layout.get("annotations", [])
        for ann in annotations:
            bbox = ann.get("bbox", [])
            category = ann.get("category", "unknown")

            if len(bbox) == 4:
                # Convert [x, y, width, height] to [x1, y1, x2, y2]
                x, y, w, h = bbox
                boxes.append(
                    {
                        "id": str(ann.get("id", len(boxes))),
                        "class": category,
                        "bbox": [x, y, x + w, y + h],
                    },
                )

        return boxes

    def _predicted_order(
        self,
        pred_boxes: list[dict],
        gt_boxes: list[dict],
        iou_threshold: float = 0.3,
    ) -> list[str]:
        """
        Name each predicted region, in the parser's order, by the annotation it overlaps.

        Args:
            pred_boxes: Predicted boxes in image pixels
            gt_boxes: Ground truth boxes in image pixels, as [x1, y1, x2, y2]
            iou_threshold: Minimum IoU for considering a match

        Returns:
            Annotation ids; a region matching none keeps a unique id, so it counts against precision
        """
        order = []

        for i, pred in enumerate(pred_boxes):
            best = max(gt_boxes, key=lambda gt: _calculate_iou(pred["bbox"], gt["bbox"]), default=None)
            matched = best is not None and _calculate_iou(pred["bbox"], best["bbox"]) >= iou_threshold
            order.append(best["id"] if matched else f"unmatched_{i}")

        return order

    def _extract_ground_truth_order(self, layout: dict) -> list[str]:
        """
        Extract ground truth reading order.

        Args:
            layout: Layout annotations with reading order

        Returns:
            Annotation ids in reading order, or nothing unless every annotation has a 'reading_order'.
            Sorting by position instead would mark a correct two-column reading as wrong.
        """
        annotations = layout.get("annotations", [])

        if not all("reading_order" in ann for ann in annotations):
            return []

        ordered = sorted(annotations, key=lambda a: a["reading_order"])

        return [str(ann.get("id", i)) for i, ann in enumerate(ordered)]

    def get_baseline_targets(self) -> dict[str, float]:
        """Get DocLayNet baseline targets from Phase 1.5 config.

        There is no layout target: the planned one was for mAP, which layout F1 is not.
        """
        return {
            MetricType.READING_ORDER_F1: 0.85,
            MetricType.KENDALL_TAU: 0.80,
        }

    def _load_coco_data(self) -> None:
        """
        Load COCO JSON files and build mapping structures.

        Loads train.json, val.json, test.json and creates:
        - filename → image_id mapping
        - image_id → annotations mapping
        - category_id → category_name mapping
        """
        logger.info("Loading DocLayNet COCO annotations...")

        for split in SPLITS:
            coco_file = self._coco_dir / f"{split}.json"

            if not coco_file.exists():
                logger.warning(f"COCO file not found: {coco_file}")
                continue

            with open(coco_file) as f:
                coco_data = json.load(f)

            # Build filename → image mapping
            filename_map = {}
            for img in coco_data.get("images", []):
                filename_map[img["file_name"]] = img

            # Build image_id → annotations mapping
            image_annotations = {}
            for ann in coco_data.get("annotations", []):
                image_id = ann["image_id"]
                if image_id not in image_annotations:
                    image_annotations[image_id] = []
                image_annotations[image_id].append(ann)

            # Build category_id → category_name mapping
            category_map = {}
            for cat in coco_data.get("categories", []):
                category_map[cat["id"]] = cat["name"]

            self._coco_data[split] = {
                "filename_map": filename_map,
                "image_annotations": image_annotations,
                "category_map": category_map,
                "images_count": len(filename_map),
                "annotations_count": len(coco_data.get("annotations", [])),
            }

            logger.info(
                f"Loaded {split}.json: "
                f"{self._coco_data[split]['images_count']} images, "
                f"{self._coco_data[split]['annotations_count']} annotations",
            )

    def load_ground_truth(self, document_id: str) -> dict | None:
        """
        Load ground truth for a DocLayNet document from COCO annotations.

        Converts PDF document ID to PNG filename, finds matching image in COCO,
        extracts annotations, and returns in expected format.

        Args:
            document_id: Document identifier (PDF filename without extension)

        Returns:
            Dict with 'layout' key containing 'annotations', or None if not found
        """
        if not self._coco_data:
            logger.error("COCO data not loaded")
            return None

        # Convert PDF doc_id to PNG filename
        # #ASSUME: PNG filename matches PDF filename (both use same hash)
        # #VERIFY: Document exists in one of the COCO splits
        png_filename = f"{document_id}.png"

        # Search all splits for this document
        for split in SPLITS:
            if split not in self._coco_data:
                continue

            split_data = self._coco_data[split]
            filename_map = split_data["filename_map"]

            if png_filename not in filename_map:
                continue

            # Found the image!
            image = filename_map[png_filename]
            image_id = image["id"]

            # Get annotations for this image
            annotations = split_data["image_annotations"].get(image_id, [])
            category_map = split_data["category_map"]

            if not annotations:
                logger.warning(
                    f"No annotations found for {document_id} (image_id={image_id})",
                )
                return None

            # Convert to expected format
            formatted_annotations = []
            for ann in annotations:
                order = {"reading_order": ann["reading_order"]} if "reading_order" in ann else {}
                formatted_annotations.append(
                    {
                        "id": ann["id"],
                        "bbox": ann["bbox"],  # [x, y, width, height]
                        "category": category_map.get(
                            ann["category_id"],
                            "unknown",
                        ),
                        "category_id": ann["category_id"],
                        "area": ann.get("area", 0),
                        **order,  # DocLayNet itself has none; other COCO sets may
                    },
                )

            logger.debug(
                f"Found {len(formatted_annotations)} annotations for {document_id} in {split}.json",
            )

            # The image size is what predicted PDF coordinates are scaled to.
            return {
                "layout": {
                    "width": image.get("width"),
                    "height": image.get("height"),
                    "annotations": formatted_annotations,
                },
            }

        # Not found in any split
        logger.error(f"Document {document_id} not found in any COCO split")
        return None
