"""
Layout detection metrics.

Implements metrics for evaluating layout detection quality:
- Layout F1: per-class F1 at one IoU threshold, averaged over classes

This is not mAP. Average precision ranks predictions by confidence, and the parsers give none.
"""


def calculate_layout_f1(
    predicted_boxes: list[dict],
    ground_truth_boxes: list[dict],
    iou_threshold: float = 0.5,
) -> float:
    """
    Calculate layout detection F1.

    Predictions are matched one-to-one to ground truth boxes of the same class with
    IoU (Intersection over Union) at or above the threshold.

    Args:
        predicted_boxes: List of predicted boxes with class, bbox coordinates
        ground_truth_boxes: List of ground truth boxes
        iou_threshold: IoU threshold for considering a match (default: 0.5)

    Returns:
        Mean per-class F1 over every class predicted or annotated (0.0-1.0, higher = better)
    """
    if not ground_truth_boxes:
        return 1.0 if not predicted_boxes else 0.0

    if not predicted_boxes:
        return 0.0

    # A class only the parser saw is all false positives, so it must be counted too.
    classes = {box.get("class") for box in [*ground_truth_boxes, *predicted_boxes]}

    scores = [_calculate_class_f1(predicted_boxes, ground_truth_boxes, cls, iou_threshold) for cls in classes]

    return sum(scores) / len(scores)


def _calculate_class_f1(
    predicted: list[dict],
    ground_truth: list[dict],
    target_class: str,
    iou_threshold: float,
) -> float:
    """Calculate F1 for a single class."""
    # Filter by class
    pred_cls = [p for p in predicted if p.get("class") == target_class]
    gt_cls = [g for g in ground_truth if g.get("class") == target_class]

    # Match predictions to ground truth
    matched_gt: set[int] = set()

    for pred in pred_cls:
        best_iou = 0.0
        best_gt_idx = None

        for i, gt in enumerate(gt_cls):
            if i in matched_gt:
                continue

            iou = _calculate_iou(pred.get("bbox", []), gt.get("bbox", []))
            if iou > best_iou:
                best_iou = iou
                best_gt_idx = i

        if best_iou >= iou_threshold and best_gt_idx is not None:
            matched_gt.add(best_gt_idx)

    true_positives = len(matched_gt)
    if not true_positives:
        return 0.0

    precision = true_positives / len(pred_cls)
    recall = true_positives / len(gt_cls)

    return 2 * precision * recall / (precision + recall)


def _calculate_iou(bbox1: list[float], bbox2: list[float]) -> float:
    """
    Calculate Intersection over Union (IoU) for two bounding boxes.

    Args:
        bbox1: [x1, y1, x2, y2] coordinates
        bbox2: [x1, y1, x2, y2] coordinates

    Returns:
        IoU score (0.0-1.0)
    """
    if len(bbox1) != 4 or len(bbox2) != 4:
        return 0.0

    # Extract coordinates
    x1_1, y1_1, x2_1, y2_1 = bbox1
    x1_2, y1_2, x2_2, y2_2 = bbox2

    # Calculate intersection
    x1_inter = max(x1_1, x1_2)
    y1_inter = max(y1_1, y1_2)
    x2_inter = min(x2_1, x2_2)
    y2_inter = min(y2_1, y2_2)

    if x2_inter < x1_inter or y2_inter < y1_inter:
        return 0.0

    intersection = (x2_inter - x1_inter) * (y2_inter - y1_inter)

    # Calculate union
    area1 = (x2_1 - x1_1) * (y2_1 - y1_1)
    area2 = (x2_2 - x1_2) * (y2_2 - y1_2)
    union = area1 + area2 - intersection

    if union == 0:
        return 0.0

    return intersection / union
