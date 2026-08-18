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


# ── GridDetector._interp_world: the transform every element's mm goes through ──

def _interp(pos, lines, spacings):
    """The method under test, without constructing a GridDetector (its __init__
    does real work and none of it is involved here)."""
    from backend.services.grid_detector import GridDetector
    return GridDetector.__new__(GridDetector)._interp_world(pos, lines, spacings)


LINES = [100.0, 200.0, 300.0]        # grid lines at 0, 5000, 10000 mm
SPACINGS = [5000.0, 5000.0]


def test_a_position_on_a_grid_line_lands_on_it():
    assert _interp(100.0, LINES, SPACINGS) == A(0.0)
    assert _interp(200.0, LINES, SPACINGS) == A(5000.0)
    assert _interp(300.0, LINES, SPACINGS) == A(10000.0)


def test_a_position_inside_a_bay_interpolates():
    assert _interp(150.0, LINES, SPACINGS) == A(2500.0)
    assert _interp(250.0, LINES, SPACINGS) == A(7500.0)


def test_past_the_last_grid_line_extrapolates_instead_of_collapsing():
    """THE ONE THAT MATTERS. The previous implementation guarded its
    extrapolation with `idx < len(lines) - 1`, false exactly here, so EVERY
    position beyond the last line returned the same coordinate. On job d1a772db
    that stacked 283 distinct walls onto x = 92400."""
    assert _interp(400.0, LINES, SPACINGS) == A(15000.0)
    assert _interp(1000.0, LINES, SPACINGS) == A(45000.0)
    assert _interp(400.0, LINES, SPACINGS) != _interp(1000.0, LINES, SPACINGS)


def test_before_the_first_grid_line_extrapolates_the_same_way():
    """The two ends must agree. They did not: this one extrapolated without
    bound while the far end clamped."""
    assert _interp(50.0, LINES, SPACINGS) == A(-2500.0)
    assert _interp(0.0, LINES, SPACINGS) == A(-5000.0)


def test_the_transform_is_monotonic_across_the_whole_axis():
    """What makes it a coordinate transform at all: no two distinct pixel
    positions may share a world coordinate, inside the grid or outside it."""
    out = [_interp(float(px), LINES, SPACINGS) for px in range(0, 600, 10)]
    assert all(b > a for a, b in zip(out, out[1:]))


def test_no_grid_lines_is_zero_rather_than_a_crash():
    assert _interp(5.0, [], []) == 0.0


def test_more_lines_than_spacings_holds_the_last_coordinate():
    """Malformed grid_info must not invent bays out of nothing."""
    assert _interp(300.0, LINES, [5000.0]) == A(5000.0)
    assert _interp(1000.0, LINES, [5000.0]) == A(5000.0)
