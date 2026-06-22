"""Column placement scoring — colour bucket thresholds + the 5-term score.

Bucket strings are the cross-language contract with the frontend; the
boundaries (0.80 / 0.98) drive glTF colour and the review queue.
"""
import pytest

from backend.services.columns.flags import FLAG_DIM_FALLBACK, FLAG_REVIEW_REQUIRED
from backend.services.columns.scoring import (
    PC_BUCKET_GREY,
    PC_BUCKET_RED,
    PC_BUCKET_YELLOW,
    placement_bucket,
    placement_confidence,
)

A = pytest.approx


@pytest.mark.parametrize("pc,bucket", [
    (None, PC_BUCKET_GREY),
    ("not-a-number", PC_BUCKET_GREY),
    (0.0, PC_BUCKET_RED),
    (0.799, PC_BUCKET_RED),
    (0.80, PC_BUCKET_YELLOW),     # boundary: < RED_MAX is red, == is yellow
    (0.97, PC_BUCKET_YELLOW),
    (0.98, PC_BUCKET_GREY),       # boundary: < YELLOW_MAX is yellow, == is grey
    (1.0, PC_BUCKET_GREY),
])
def test_placement_bucket(pc, bucket):
    assert placement_bucket(pc) == bucket


def test_confidence_clean_column_is_one():
    col = {"confidence": 1.0, "type_mark": "C1", "flags": []}
    assert placement_confidence(col, nearest_mm=0.0) == A(1.0)


def test_confidence_worst_case_is_zero():
    col = {"confidence": 0.0, "type_mark": "",
           "flags": [FLAG_REVIEW_REQUIRED, FLAG_DIM_FALLBACK]}
    assert placement_confidence(col, nearest_mm=None) == A(0.0)


def test_confidence_missing_yolo_uses_neutral_prior():
    # no confidence (→0.5 prior), no label, no anchor; snap + dim present
    # .35*0.5 + .20*1 + .20*0 + .15*1 + .10*0 = 0.525
    col = {"flags": []}
    assert placement_confidence(col, nearest_mm=None) == A(0.525)


def test_confidence_anchor_fades_linearly_over_a_bay():
    col = {"confidence": 0.0, "type_mark": "", "flags": [FLAG_REVIEW_REQUIRED, FLAG_DIM_FALLBACK]}
    # only the anchor term is live: .20 * (1 - nearest/bay)
    assert placement_confidence(col, nearest_mm=4200.0, bay_mm=8400.0) == A(0.10)
    assert placement_confidence(col, nearest_mm=8400.0, bay_mm=8400.0) == A(0.0)
