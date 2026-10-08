"""Walls are top-constrained to Level 1, with a beam-depth offset only when a
column runs along the wall.

Every wall binds its top to Level 1 (like columns). A wall whose centreline
carries a column — i.e. a beam sits above it — additionally drops by one beam
depth so its top lands at the beam soffit. Walls with no column on their line
keep a flush Level 1 top. `height` stays as a fallback for add-ins that don't
honour the top constraint yet.
"""
import pytest

from backend.services.geometry_generator import GeometryGenerator

A = pytest.approx


@pytest.fixture
def gen():
    return GeometryGenerator()


@pytest.fixture
def grid_info():
    return {
        "x_lines_px":    [100, 300, 500],
        "y_lines_px":    [100, 400],
        "x_spacings_mm": [3000, 3000],
        "y_spacings_mm": [4000],
    }


def _footprint_on_wall(gen, grid_info, wall):
    """A column footprint sitting on the wall's start point (world mm)."""
    s0 = wall["endpoints"][0]
    cx, cy = gen._px_to_world(s0[0], s0[1], grid_info)
    return [(cx, cy, 400.0)]           # 800 mm column → half-size 400


def test_wall_next_to_column_gets_beam_offset(gen, grid_info):
    wall = {"id": "w1", "endpoints": [[100, 100], [300, 100]]}
    params = gen._build_wall_parameters(
        [wall], grid_info, 5000, 800,
        column_footprints=_footprint_on_wall(gen, grid_info, wall))
    w = params[0]
    assert w["top_level"] == "Level 1"
    assert w["top_offset"] == A(-800.0)          # dropped one beam depth below Level 1
    assert w["height"] == 5000                    # storey-height fallback preserved
    assert w["level"] == "Level 0"


def test_wall_away_from_column_stays_flush(gen, grid_info):
    wall = {"id": "w1", "endpoints": [[100, 100], [300, 100]]}
    # Column far off the wall line → no beam above → no drop.
    far = [(9_000_000.0, 9_000_000.0, 400.0)]
    params = gen._build_wall_parameters(
        [wall], grid_info, 5000, 800, column_footprints=far)
    w = params[0]
    assert w["top_level"] == "Level 1"            # still top-bound to Level 1
    assert w["top_offset"] == A(0.0)              # but flush — no beam clearance
    assert w["height"] == 5000


def test_no_columns_means_no_drop(gen, grid_info):
    wall = {"id": "w1", "endpoints": [[100, 100], [300, 100]]}
    params = gen._build_wall_parameters([wall], grid_info, 5000, 800)  # no footprints
    assert params[0]["top_offset"] == A(0.0)
    assert params[0]["top_level"] == "Level 1"


def test_core_wall_carries_top_constraint(gen, grid_info):
    core = [{"id": "cw1", "outline": [[100, 100], [300, 100], [300, 300]]}]
    params = gen._build_core_wall_parameters(core, grid_info, 5000, 800)
    assert params[0]["top_level"] == "Level 1"
    assert params[0]["top_offset"] == A(-800.0)


def test_beam_clearance_off_by_default(gen):
    # Default scheme: walls rise to the same Level 1 top as the columns (no drop).
    assert gen.enable_beam_clearance is False


def test_profile_can_toggle_beam_clearance(gen):
    gen.apply_profile({"wall_beam_clearance": True})
    assert gen.enable_beam_clearance is True
    gen.apply_profile({"wall_beam_clearance": False})
    assert gen.enable_beam_clearance is False
