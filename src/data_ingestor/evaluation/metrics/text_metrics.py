"""
Text fidelity metrics.

Implements metrics for comparing extracted text against ground truth:
- CER (Character Error Rate): Levenshtein distance at character level
"""

import re


def calculate_cer(prediction: str, reference: str) -> float:
    """
    Calculate Character Error Rate (CER).

    CER is the Levenshtein (edit) distance normalized by reference length.
    Lower values are better (0.0 = perfect match).

    Args:
        prediction: Predicted text
        reference: Reference (ground truth) text

    Returns:
        CER score (0.0 = perfect, higher = more errors)

    Formula:
        CER = (S + D + I) / N
        where S=substitutions, D=deletions, I=insertions, N=reference length

    Note:
        Time grows with the product of the two lengths once their common start and end
        are set aside, so compare page by page rather than whole long documents.
    """
    if not reference:
        return 1.0 if prediction else 0.0

    return _edit_distance(prediction, reference) / len(reference)


def _edit_distance(prediction: str, reference: str) -> int:
    """Levenshtein distance, holding one row of the table instead of all of it."""
    # A shared start or end needs no edits, and extracted text mostly matches.
    start = 0
    shortest = min(len(prediction), len(reference))
    while start < shortest and prediction[start] == reference[start]:
        start += 1
    end = 0
    while end < shortest - start and prediction[-1 - end] == reference[-1 - end]:
        end += 1
    prediction = prediction[start : len(prediction) - end]
    reference = reference[start : len(reference) - end]

    previous = list(range(len(reference) + 1))
    for i, predicted_char in enumerate(prediction, start=1):
        current = [i]
        for j, reference_char in enumerate(reference, start=1):
            current.append(
                min(
                    previous[j] + 1,  # deletion
                    current[j - 1] + 1,  # insertion
                    previous[j - 1] + (predicted_char != reference_char),  # substitution
                ),
            )
        previous = current

    return previous[-1]


def normalize_text(text: str) -> str:
    """
    Normalize text for comparison.

    Applies standard normalization:
    - Lowercase
    - Remove extra whitespace
    - Remove punctuation (optional)

    Args:
        text: Input text

    Returns:
        Normalized text
    """
    # Lowercase
    text = text.lower()

    # Normalize whitespace
    text = re.sub(r"\s+", " ", text)
    return text.strip()
