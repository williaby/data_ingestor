"""
Unit tests for text fidelity metrics.

Tests CER and text normalization with comprehensive
coverage of all functions, branches, and edge cases.
"""

import tracemalloc

import pytest

from data_ingestor.evaluation.metrics.text_metrics import (
    calculate_cer,
    normalize_text,
)


class TestCalculateCER:
    """Test Character Error Rate calculation."""

    def test_identical_strings(self):
        """Test CER with identical strings."""
        text = "hello world"
        cer = calculate_cer(text, text)
        assert cer == 0.0

    def test_completely_different(self):
        """Test CER with completely different strings."""
        pred = "abc"
        ref = "xyz"
        cer = calculate_cer(pred, ref)
        assert cer == 1.0  # All substitutions

    def test_empty_reference(self):
        """Test CER with empty reference."""
        pred = "hello"
        ref = ""
        cer = calculate_cer(pred, ref)
        assert cer == 1.0

    def test_empty_prediction(self):
        """Test CER with empty prediction."""
        pred = ""
        ref = "hello"
        cer = calculate_cer(pred, ref)
        # Edit distance = 5, reference length = 5, CER = 1.0
        assert cer == 1.0

    def test_both_empty(self):
        """Test CER with both empty."""
        cer = calculate_cer("", "")
        assert cer == 0.0

    def test_single_substitution(self):
        """Test CER with single substitution."""
        pred = "hello"
        ref = "hella"
        cer = calculate_cer(pred, ref)
        # 1 substitution out of 5 characters
        assert cer == 0.2

    def test_single_insertion(self):
        """Test CER with single insertion."""
        pred = "helllo"
        ref = "hello"
        cer = calculate_cer(pred, ref)
        # 1 insertion out of 5 reference characters
        assert cer == 0.2

    def test_single_deletion(self):
        """Test CER with single deletion."""
        pred = "helo"
        ref = "hello"
        cer = calculate_cer(pred, ref)
        # 1 deletion out of 5 reference characters
        assert cer == 0.2

    def test_multiple_operations(self):
        """Test CER with multiple edit operations."""
        pred = "kitten"
        ref = "sitting"
        cer = calculate_cer(pred, ref)
        # Levenshtein distance = 3, reference length = 7
        assert abs(cer - 3 / 7) < 0.01

    def test_long_strings(self):
        """Test CER with longer strings."""
        pred = "The quick brown fox jumps over the lazy dog"
        ref = "The quick brown fox jumped over the lazy dog"
        cer = calculate_cer(pred, ref)
        # Very small CER (just s vs ed difference)
        assert 0.0 < cer < 0.1

    def test_case_sensitive(self):
        """Test that CER is case sensitive."""
        pred = "Hello"
        ref = "hello"
        cer = calculate_cer(pred, ref)
        # 1 substitution (H vs h)
        assert cer == 0.2


class TestCEREfficiency:
    """CER must be usable on page-sized text."""

    def test_shared_start_and_end_do_not_change_the_distance(self):
        """One substitution inside 17 reference characters: CER 1/17."""
        assert calculate_cer("prefix-axc-suffix", "prefix-abc-suffix") == pytest.approx(1 / 17)

    def test_repeated_characters_at_both_ends(self):
        """'aaaa' against 'aaaaaa': two deletions of six, however the ends are matched."""
        assert calculate_cer("aaaa", "aaaaaa") == pytest.approx(1 / 3)

    def test_memory_grows_with_one_text_not_their_product(self):
        """The full table for two 1,000-character texts took megabytes; one row does not."""
        tracemalloc.start()
        calculate_cer("ab" * 500, "ba" * 500)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()

        assert peak < 1_000_000


class TestNormalizeText:
    """Test text normalization function."""

    def test_lowercase_conversion(self):
        """Test that text is converted to lowercase."""
        text = "HELLO World"
        normalized = normalize_text(text)
        assert normalized == "hello world"

    def test_whitespace_normalization(self):
        """Test whitespace normalization."""
        text = "hello    world\t\n  test"
        normalized = normalize_text(text)
        assert normalized == "hello world test"

    def test_leading_trailing_whitespace(self):
        """Test removal of leading/trailing whitespace."""
        text = "  hello world  "
        normalized = normalize_text(text)
        assert normalized == "hello world"

    def test_empty_string(self):
        """Test normalization of empty string."""
        normalized = normalize_text("")
        assert normalized == ""

    def test_whitespace_only(self):
        """Test normalization of whitespace-only string."""
        text = "   \t\n  "
        normalized = normalize_text(text)
        assert normalized == ""

    def test_already_normalized(self):
        """Test text that's already normalized."""
        text = "hello world"
        normalized = normalize_text(text)
        assert normalized == "hello world"

    def test_special_characters_preserved(self):
        """Test that special characters are preserved."""
        text = "hello, world! how are you?"
        normalized = normalize_text(text)
        assert normalized == "hello, world! how are you?"

    def test_numbers_preserved(self):
        """Test that numbers are preserved."""
        text = "Hello 123 World 456"
        normalized = normalize_text(text)
        assert normalized == "hello 123 world 456"

    def test_mixed_content(self):
        """Test normalization of mixed content."""
        text = "  The QUICK   Brown\tFOX  "
        normalized = normalize_text(text)
        assert normalized == "the quick brown fox"
