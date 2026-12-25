"""
Metric calculation functions for evaluation.

Provides implementations of standard metrics used in document parsing evaluation:
- Text fidelity: CER
- Structure: Section F1, Reading order, Kendall tau
- Layout: per-class F1 for layout detection
"""

from data_ingestor.evaluation.metrics.layout_metrics import calculate_layout_f1
from data_ingestor.evaluation.metrics.structure_metrics import (
    calculate_kendall_tau,
    calculate_reading_order_f1,
    calculate_section_f1,
)
from data_ingestor.evaluation.metrics.text_metrics import calculate_cer

__all__ = [
    # Text metrics
    "calculate_cer",
    "calculate_kendall_tau",
    # Layout metrics
    "calculate_layout_f1",
    "calculate_reading_order_f1",
    # Structure metrics
    "calculate_section_f1",
]
