"""
Unit tests for structure and reading order metrics.

Tests section F1, reading order F1, and Kendall's tau with comprehensive
coverage of all functions, branches, and edge cases.
"""

from typing import ClassVar

import pytest

from data_ingestor.evaluation.metrics.structure_metrics import (
    calculate_kendall_tau,
    calculate_reading_order_f1,
    calculate_section_f1,
)


class TestCalculateSectionF1:
    """Test section F1 score calculation."""

    def test_perfect_match(self):
        """Test with perfect section matches."""
        sections = [
            ("Introduction", 1),
            ("Methods", 1),
            ("Results", 1),
        ]
        score = calculate_section_f1(sections, sections)
        assert score == 1.0

    def test_partial_match(self):
        """Test with partial section matches."""
        pred = [("Introduction", 1), ("Methods", 1)]
        gt = [("Introduction", 1), ("Results", 1)]
        score = calculate_section_f1(pred, gt)
        # 1 match out of 2 predicted, 1 match out of 2 ground truth
        # Precision = 1/2, Recall = 1/2, F1 = 0.5
        assert score == 0.5

    def test_no_matches(self):
        """Test with no section matches."""
        pred = [("Introduction", 1)]
        gt = [("Results", 1)]
        score = calculate_section_f1(pred, gt)
        assert score == 0.0

    def test_empty_ground_truth(self):
        """Test with empty ground truth."""
        pred = [("Introduction", 1)]
        gt = []
        score = calculate_section_f1(pred, gt)
        assert score == 0.0

    def test_empty_prediction(self):
        """Test with empty prediction."""
        pred = []
        gt = [("Introduction", 1)]
        score = calculate_section_f1(pred, gt)
        assert score == 0.0

    def test_both_empty(self):
        """Test with both empty."""
        score = calculate_section_f1([], [])
        assert score == 1.0

    def test_case_insensitive_matching(self):
        """Test that matching is case insensitive."""
        pred = [("INTRODUCTION", 1)]
        gt = [("introduction", 1)]
        score = calculate_section_f1(pred, gt)
        assert score == 1.0

    def test_whitespace_normalization(self):
        """Test whitespace normalization in section text."""
        pred = [(" Introduction ", 1)]
        gt = [("Introduction", 1)]
        score = calculate_section_f1(pred, gt)
        assert score == 1.0

    def test_different_levels_no_match(self):
        """Test that sections with different levels don't match."""
        pred = [("Introduction", 1)]
        gt = [("Introduction", 2)]
        score = calculate_section_f1(pred, gt)
        assert score == 0.0

    def test_hierarchical_sections(self):
        """Test with hierarchical sections at multiple levels."""
        pred = [
            ("Chapter 1", 1),
            ("Section 1.1", 2),
            ("Section 1.2", 2),
            ("Chapter 2", 1),
        ]
        gt = [
            ("Chapter 1", 1),
            ("Section 1.1", 2),
            ("Chapter 2", 1),
        ]
        score = calculate_section_f1(pred, gt)
        # 3 matches out of 4 predicted, 3 matches out of 3 ground truth
        # Precision = 3/4 = 0.75, Recall = 3/3 = 1.0
        # F1 = 2 * 0.75 * 1.0 / (0.75 + 1.0) = 0.857
        expected = 2 * (3 / 4) * 1.0 / ((3 / 4) + 1.0)
        assert abs(score - expected) < 0.01

    def test_multiple_same_level_sections(self):
        """Test multiple sections at the same level."""
        pred = [("Intro", 1), ("Methods", 1), ("Results", 1)]
        gt = [("Intro", 1), ("Methods", 1), ("Discussion", 1)]
        score = calculate_section_f1(pred, gt)
        # 2 matches, Precision = 2/3, Recall = 2/3, F1 = 2/3
        assert abs(score - 2 / 3) < 0.01


class TestCalculateReadingOrderF1:
    """Test reading order F1 score calculation."""

    def test_perfect_order(self):
        """Test with perfect reading order."""
        order = ["elem1", "elem2", "elem3", "elem4"]
        score = calculate_reading_order_f1(order, order)
        assert score == 1.0

    def test_partial_order_match(self):
        """Test with partial order match."""
        pred = ["elem1", "elem2", "elem3"]
        gt = ["elem1", "elem3", "elem2"]  # elem2 and elem3 swapped
        score = calculate_reading_order_f1(pred, gt)
        # Common elements: elem1, elem2, elem3
        # pred_subseq: [elem1, elem2, elem3]
        # gt_subseq: [elem1, elem3, elem2]
        # Matches: only elem1 at position 0
        assert 0.0 < score < 1.0

    def test_no_common_elements(self):
        """Test with no common elements."""
        pred = ["elem1", "elem2"]
        gt = ["elem3", "elem4"]
        score = calculate_reading_order_f1(pred, gt)
        assert score == 0.0

    def test_empty_ground_truth(self):
        """Test with empty ground truth."""
        pred = ["elem1"]
        gt = []
        score = calculate_reading_order_f1(pred, gt)
        assert score == 0.0

    def test_empty_prediction(self):
        """Test with empty prediction."""
        pred = []
        gt = ["elem1"]
        score = calculate_reading_order_f1(pred, gt)
        assert score == 0.0

    def test_both_empty(self):
        """Test with both empty."""
        score = calculate_reading_order_f1([], [])
        assert score == 1.0

    def test_subset_in_correct_order(self):
        """Test when prediction is subset in correct order."""
        pred = ["elem1", "elem3"]
        gt = ["elem1", "elem2", "elem3", "elem4"]
        score = calculate_reading_order_f1(pred, gt)
        # LCS 2: precision 2/2, recall 2/4
        assert score == pytest.approx(2 / 3)

    def test_extra_elements_correct_order(self):
        """Test when prediction has extra elements but correct order."""
        pred = ["elem0", "elem1", "elem2", "elem3", "elem5"]
        gt = ["elem1", "elem2", "elem3"]
        score = calculate_reading_order_f1(pred, gt)
        # LCS 3: precision 3/5, recall 3/3
        assert score == pytest.approx(0.75)

    def test_reversed_order(self):
        """Test with completely reversed order."""
        pred = ["elem3", "elem2", "elem1"]
        gt = ["elem1", "elem2", "elem3"]
        score = calculate_reading_order_f1(pred, gt)
        # All common but completely wrong order
        assert 0.0 <= score < 0.5

    def test_partial_reversal(self):
        """Test with partial reversal."""
        pred = ["elem1", "elem3", "elem2", "elem4"]
        gt = ["elem1", "elem2", "elem3", "elem4"]
        score = calculate_reading_order_f1(pred, gt)
        # Most elements present, some out of order
        assert 0.0 < score < 1.0


class TestCalculateKendallTau:
    """Test Kendall's tau rank correlation."""

    def test_perfect_correlation(self):
        """Test with perfect correlation."""
        order = ["a", "b", "c", "d", "e"]
        tau = calculate_kendall_tau(order, order)
        assert tau == 1.0

    def test_perfect_anticorrelation(self):
        """Test with perfect anticorrelation (reversed)."""
        pred = ["a", "b", "c", "d", "e"]
        gt = ["e", "d", "c", "b", "a"]
        tau = calculate_kendall_tau(pred, gt)
        assert tau == -1.0

    def test_no_common_elements(self):
        """Test with no common elements."""
        pred = ["a", "b", "c"]
        gt = ["x", "y", "z"]
        tau = calculate_kendall_tau(pred, gt)
        assert tau == 0.0

    def test_single_common_element(self):
        """Test with single common element."""
        pred = ["a", "b", "c"]
        gt = ["x", "a", "z"]
        tau = calculate_kendall_tau(pred, gt)
        assert tau == 0.0  # Need at least 2 elements for comparison

    def test_partial_agreement(self):
        """Test with partial agreement."""
        pred = ["a", "b", "c", "d"]
        gt = ["a", "c", "b", "d"]
        tau = calculate_kendall_tau(pred, gt)
        # Some concordant, some discordant pairs
        assert -1.0 < tau < 1.0

    def test_subset_perfect_order(self):
        """Test with subset in perfect order."""
        pred = ["a", "b", "x", "c", "d"]
        gt = ["a", "b", "c", "d", "y"]
        tau = calculate_kendall_tau(pred, gt)
        # Common elements: a, b, c, d
        # All in same relative order
        assert tau == 1.0

    def test_two_elements_same_order(self):
        """Test with two elements in same order."""
        pred = ["a", "b"]
        gt = ["a", "b"]
        tau = calculate_kendall_tau(pred, gt)
        assert tau == 1.0

    def test_two_elements_reversed(self):
        """Test with two elements reversed."""
        pred = ["a", "b"]
        gt = ["b", "a"]
        tau = calculate_kendall_tau(pred, gt)
        assert tau == -1.0

    def test_empty_lists(self):
        """Test with empty lists."""
        tau = calculate_kendall_tau([], [])
        assert tau == 0.0

    def test_three_elements_one_swap(self):
        """Test with three elements and one swap."""
        pred = ["a", "b", "c"]
        gt = ["a", "c", "b"]
        tau = calculate_kendall_tau(pred, gt)
        # Pairs: (a,b), (a,c), (b,c)
        # (a,b): both a<b - concordant
        # (a,c): both a<c - concordant
        # (b,c): pred b<c, gt c<b - discordant
        # tau = (2-1)/3 = 1/3
        assert abs(tau - 1 / 3) < 0.01

    def test_alternating_elements(self):
        """Test with alternating common elements."""
        pred = ["a", "x", "b", "y", "c", "z"]
        gt = ["a", "b", "c", "p", "q", "r"]
        tau = calculate_kendall_tau(pred, gt)
        # Common: a, b, c (all in correct order)
        assert tau == 1.0

    def test_complex_ranking(self):
        """Test complex ranking scenario."""
        pred = ["a", "c", "e", "b", "d"]
        gt = ["a", "b", "c", "d", "e"]
        tau = calculate_kendall_tau(pred, gt)
        # Some pairs concordant, some discordant
        assert -1.0 < tau < 1.0


class TestReadingOrderSequenceAlignment:
    """F1 is LCS length over each full sequence: precision LCS/len(pred), recall LCS/len(truth)."""

    ten: ClassVar = [str(i) for i in range(10)]

    def test_missing_elements_cost_recall(self):
        """One of ten found: precision 1, recall 0.1, F1 = 0.2 / 1.1 = 2/11."""
        assert calculate_reading_order_f1(["0"], self.ten) == pytest.approx(2 / 11)

    def test_one_moved_element_costs_one_element(self):
        """First element moved to the end: LCS 9 of 10, not a collapse to 0."""
        assert calculate_reading_order_f1([*self.ten[1:], "0"], self.ten) == pytest.approx(0.9)

    def test_lines_of_one_region_are_one_step(self):
        """Several elements mapped to one annotation, in a run, are not errors."""
        assert calculate_reading_order_f1(["0", "0", "0", "1", "1", "2"], ["0", "1", "2"]) == 1.0

    def test_returning_to_a_region_costs_precision(self):
        """Alternating between two columns: LCS 2, precision 2/4, recall 2/2, F1 = 2/3."""
        assert calculate_reading_order_f1(["0", "1", "0", "1"], ["0", "1"]) == pytest.approx(2 / 3)

    def test_kendall_tau_ranks_a_region_where_it_first_appears(self):
        """A later return to 'a' does not move it behind 'b'."""
        assert calculate_kendall_tau(["a", "b", "a"], ["a", "b"]) == 1.0


def test_section_f1_counts_each_truth_once():
    """One heading predicted three times: precision 1/3, recall 1, F1 = 1/2 (it used to be 1.5)."""
    heading = ("Introduction", 1)

    assert calculate_section_f1([heading] * 3, [heading]) == pytest.approx(0.5)
