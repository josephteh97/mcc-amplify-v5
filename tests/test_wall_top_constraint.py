"""Walls are top-constrained to Level 1 with a beam-depth offset.

The wall top should bind to Level 1 (like columns) and drop by one beam depth so
its top sits at the beam soffit. `height` stays as a fallback for add-ins that
don't honour the top constraint yet.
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


def test_wall_top_constraint_and_offset(gen, grid_info):
    walls = [{"id": "w1", "endpoints": [[100, 100], [300, 100]]}]
    params = gen._build_wall_parameters(walls, grid_info, 5000, 800)
    w = params[0]
    assert w["top_level"] == "Level 1"
    assert w["top_offset"] == A(-800.0)          # dropped one beam depth below Level 1
    assert w["height"] == 5000                    # storey-height fallback preserved
    assert w["level"] == "Level 0"


def test_zero_clearance_offset_is_zero(gen, grid_info):
    walls = [{"id": "w1", "endpoints": [[100, 100], [300, 100]]}]
    params = gen._build_wall_parameters(walls, grid_info, 5000)   # default clearance 0.0
    assert params[0]["top_offset"] == A(0.0)
    assert params[0]["top_level"] == "Level 1"


def test_core_wall_carries_top_constraint(gen, grid_info):
    core = [{"id": "cw1", "outline": [[100, 100], [300, 100], [300, 300]]}]
    params = gen._build_core_wall_parameters(core, grid_info, 5000, 800)
    assert params[0]["top_level"] == "Level 1"
    assert params[0]["top_offset"] == A(-800.0)
