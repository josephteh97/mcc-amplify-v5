"""Column admittance rule: flagged columns are ADMITTED (surfaced for review),
never rejected.

Guards the policy reversal — off-grid / isolated / duplicate columns used to be
dropped; now every column is admitted and its CrossElementValidator flags ride
through on the decision so downstream review can surface them.
"""
from backend.services.intelligence.admittance.rules import column_rules
from backend.services.intelligence.admittance.scoring import ADMIT
from backend.services.intelligence.cross_element_validator import (
    OFF_GRID, ISOLATED, IOU_OVERLAP,
)


def _judge(flags):
    return column_rules.judge({"validation_flags": flags}, [], None)


def test_off_grid_column_is_admitted_not_rejected():
    d = _judge([OFF_GRID])
    assert d.action == ADMIT
    assert d.signals.get("flags") == [OFF_GRID]


def test_isolated_column_is_admitted_and_flag_carried():
    d = _judge([ISOLATED])
    assert d.action == ADMIT
    assert d.signals.get("flags") == [ISOLATED]


def test_duplicate_overlap_column_is_admitted():
    d = _judge([IOU_OVERLAP])
    assert d.action == ADMIT


def test_clean_column_is_admitted():
    d = _judge([])
    assert d.action == ADMIT
    assert d.reason == "clean"
