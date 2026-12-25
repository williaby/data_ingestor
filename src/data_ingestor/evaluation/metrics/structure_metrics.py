"""
Structure and reading order metrics.

Implements metrics for evaluating document structure preservation:
- Section F1: Heading detection and hierarchy
- Reading order F1: Correct sequence of elements
- Kendall tau: Rank correlation for element ordering
"""


def calculate_section_f1(
    predicted_sections: list[tuple[str, int]],
    ground_truth_sections: list[tuple[str, int]],
) -> float:
    """
    Calculate Section F1 score.

    Measures how well section headings are detected and their hierarchy preserved.

    Args:
        predicted_sections: List of (heading_text, level) tuples
        ground_truth_sections: List of (heading_text, level) tuples

    Returns:
        F1 score (0.0-1.0, higher = better)

    # TODO(Phase 1.5): Implement fuzzy matching for heading text
    # TODO(Phase 1.5): Consider both text and hierarchy in scoring
    """
    if not ground_truth_sections:
        return 1.0 if not predicted_sections else 0.0

    if not predicted_sections:
        return 0.0

    # Simple exact match implementation (Phase 1)
    # Phase 1.5 will add fuzzy matching and hierarchy weighting

    # Each true heading can be found once; repeats of it are false positives.
    unmatched = list(ground_truth_sections)
    for pred in predicted_sections:
        found = next((gt for gt in unmatched if _sections_match(pred, gt)), None)
        if found is not None:
            unmatched.remove(found)
    matches = len(ground_truth_sections) - len(unmatched)

    precision = matches / len(predicted_sections) if predicted_sections else 0.0
    recall = matches / len(ground_truth_sections) if ground_truth_sections else 0.0

    if precision + recall == 0:
        return 0.0

    return 2 * precision * recall / (precision + recall)


def _sections_match(
    pred: tuple[str, int],
    gt: tuple[str, int],
    text_threshold: float = 0.8,
) -> bool:
    """Check if two sections match (text and level)."""
    pred_text, pred_level = pred
    gt_text, gt_level = gt

    # Exact level match required
    if pred_level != gt_level:
        return False

    # Fuzzy text match (simple normalized comparison for now)
    pred_norm = pred_text.lower().strip()
    gt_norm = gt_text.lower().strip()

    # TODO(Phase 1.5): Use proper string similarity (Levenshtein ratio)
    return pred_norm == gt_norm


def calculate_reading_order_f1(
    predicted_order: list[str],
    ground_truth_order: list[str],
) -> float:
    """
    Calculate Reading Order F1 score.

    Aligns the two sequences by their longest common subsequence (LCS):
    precision = LCS / len(predicted), recall = LCS / len(truth). Missing and extra
    elements therefore cost, and one misplaced element costs one element.

    A run of the same id counts as one step (the lines of one region). Coming back
    to a region later is kept, and costs precision.

    Args:
        predicted_order: List of element IDs in predicted order
        ground_truth_order: List of element IDs in correct order

    Returns:
        F1 score (0.0-1.0, higher = better)
    """
    if not ground_truth_order:
        return 1.0 if not predicted_order else 0.0

    if not predicted_order:
        return 0.0

    predicted = _collapse_runs(predicted_order)
    truth = _collapse_runs(ground_truth_order)
    common = _lcs_length(predicted, truth)

    if not common:
        return 0.0

    precision = common / len(predicted)
    recall = common / len(truth)

    return 2 * precision * recall / (precision + recall)


def _collapse_runs(ids: list[str]) -> list[str]:
    """Drop each id that repeats the one just before it."""
    return [item for i, item in enumerate(ids) if i == 0 or item != ids[i - 1]]


def _lcs_length(first: list[str], second: list[str]) -> int:
    """Length of the longest common subsequence, keeping only one row of the table."""
    previous = [0] * (len(second) + 1)
    for item in first:
        current = [0]
        for j, other in enumerate(second):
            current.append(previous[j] + 1 if item == other else max(previous[j + 1], current[j]))
        previous = current
    return previous[-1]


def calculate_kendall_tau(
    predicted_order: list[str],
    ground_truth_order: list[str],
) -> float:
    """
    Calculate Kendall's tau rank correlation coefficient.

    Measures correlation between two rankings. Values range from -1 to 1.
    Each element is ranked where it first appears.

    Args:
        predicted_order: List of element IDs in predicted order
        ground_truth_order: List of element IDs in correct order

    Returns:
        Kendall's tau (-1.0 to 1.0, higher = better); 0.0 with fewer than two common elements
    """
    # Find common elements
    common = set(predicted_order) & set(ground_truth_order)

    if len(common) < 2:
        return 0.0

    # Create rankings for common elements
    pred_ranks = {elem: predicted_order.index(elem) for elem in common}
    gt_ranks = {elem: ground_truth_order.index(elem) for elem in common}

    # Calculate concordant and discordant pairs
    concordant = 0
    discordant = 0

    common_list = list(common)
    for i in range(len(common_list)):
        for j in range(i + 1, len(common_list)):
            elem1, elem2 = common_list[i], common_list[j]

            # Compare relative orders
            pred_order_correct = (pred_ranks[elem1] < pred_ranks[elem2]) == (gt_ranks[elem1] < gt_ranks[elem2])

            if pred_order_correct:
                concordant += 1
            else:
                discordant += 1

    total_pairs = concordant + discordant
    if total_pairs == 0:
        return 0.0

    return (concordant - discordant) / total_pairs
