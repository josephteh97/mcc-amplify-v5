"""Floor-plan ground-plane overlay — the viewer texture must align with geometry.

`_build_floor_plan_overlay` subdivides a plane at the grid lines and places every
vertex with the SAME `_px_to_world` transform the model uses. These lock that the
mesh is well-formed and that a grid-line vertex lands exactly where geometry from
that pixel lands (the alignment invariant), so plan and model can't drift apart.
"""
import pytest

from backend.services.geometry_generator import GeometryGenerator

A = pytest.approx


@pytest.fixture
def gen():
    return GeometryGenerator()


@pytest.fixture
def grid_info():
    # 3 V-lines (2 bays), 2 H-lines (1 bay); pixel_to_world needs only these keys.
    return {
        "x_lines_px":    [100, 300, 500],
        "y_lines_px":    [100, 400],
        "x_spacings_mm": [3000, 3000],
        "y_spacings_mm": [4000],
    }


def test_overlay_is_wellformed(gen, grid_info):
    W, H = 600, 500
    ov = gen._build_floor_plan_overlay(grid_info, (W, H))
    # xs = {0,100,300,500,600} (5), ys = {0,100,400,500} (4)
    assert ov["size_px"] == [W, H]
    assert len(ov["vertices"]) == 5 * 4
    assert len(ov["uvs"]) == len(ov["vertices"])
    # every UV normalized into [0,1]
    assert all(0.0 <= u <= 1.0 and 0.0 <= v <= 1.0 for u, v in ov["uvs"])
    # indices form (5-1)*(4-1) quads × 2 triangles × 3, all in range
    assert len(ov["indices"]) == (5 - 1) * (4 - 1) * 6
    assert max(ov["indices"]) < len(ov["vertices"])


def test_vertex_matches_px_to_world(gen, grid_info):
    # Grid intersection (px=300, py=100): xs index 2, ys index 1 → vertex 1*5+2 = 7.
    ov = gen._build_floor_plan_overlay(grid_info, (600, 500))
    vx, vy, vz = ov["vertices"][7]
    wx, wy = gen._px_to_world(300, 100, grid_info)
    assert (vx, vy, vz) == A((wx, wy, 0.0))
    # its UV is the normalized pixel coordinate
    assert ov["uvs"][7] == A((300 / 600, 100 / 500))


def test_none_without_grid_or_size(gen, grid_info):
    assert gen._build_floor_plan_overlay({"x_lines_px": [], "y_lines_px": []}, (600, 500)) is None
    assert gen._build_floor_plan_overlay(grid_info, None) is None
    assert gen._build_floor_plan_overlay(grid_info, (0, 500)) is None
