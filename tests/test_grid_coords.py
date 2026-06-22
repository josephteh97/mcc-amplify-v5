"""Grid-coordinate helpers — piecewise-linear interp + cumulative spacing.

These feed every pixel→world mm conversion, so off-by-one / extrapolation
behaviour is load-bearing.
"""
import pytest

from backend.services.intelligence.grid_coords import cumulative_zero, interp_sorted

A = pytest.approx


def test_cumulative_zero_prefixes_zero():
    assert cumulative_zero([10, 20, 30]) == [0.0, 10.0, 30.0, 60.0]


def test_cumulative_zero_empty():
    assert cumulative_zero([]) == [0.0]


def test_interp_empty_xs_is_zero():
    assert interp_sorted(5.0, [], []) == 0.0


def test_interp_single_point():
    assert interp_sorted(99.0, [10.0], [42.0]) == 42.0


def test_interp_exact_node():
    assert interp_sorted(10.0, [0.0, 10.0, 20.0], [0.0, 100.0, 200.0]) == A(100.0)


def test_interp_midpoint():
    assert interp_sorted(5.0, [0.0, 10.0], [0.0, 100.0]) == A(50.0)


def test_interp_extrapolates_below_with_first_segment():
    assert interp_sorted(-5.0, [0.0, 10.0], [0.0, 100.0]) == A(-50.0)


def test_interp_extrapolates_above_with_last_segment():
    assert interp_sorted(15.0, [0.0, 10.0], [0.0, 100.0]) == A(150.0)


def test_interp_duplicate_x_guard_returns_y0():
    # degenerate x0 == x1 must not divide by zero
    assert interp_sorted(0.0, [0.0, 0.0], [5.0, 9.0]) == 5.0
