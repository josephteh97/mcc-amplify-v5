"""Pure-core tests for the add-by-circle placement helpers
(backend/services/corrections/placement.py)."""
import pytest

from backend.services.corrections.placement import (
    DEFAULT_COLUMN_SIZE_MM,
    new_column_element,
    normalize_uv,
    uv_to_world,
)


def _square_floor_plan():
    """A single quad: uv unit square -> a 6000 x 200 mm world rectangle with the
    Revit Y-flip (image top = higher world y). Triangles match the generator's
    (a, d, b, b, d, e) winding for a 2x2 vertex grid (nx = 2)."""
    return {
        "uvs":      [[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]],
        "vertices": [[0.0, 200.0, 0.0], [6000.0, 200.0, 0.0],
                     [0.0, 0.0, 0.0], [6000.0, 0.0, 0.0]],
        "indices":  [0, 2, 1, 1, 2, 3],
        "size_px":  [6000, 200],
    }


def test_uv_to_world_corners():
    fp = _square_floor_plan()
    assert uv_to_world(fp, 0.0, 0.0) == pytest.approx((0.0, 200.0))
    assert uv_to_world(fp, 1.0, 0.0) == pytest.approx((6000.0, 200.0))
    assert uv_to_world(fp, 0.0, 1.0) == pytest.approx((0.0, 0.0))
    assert uv_to_world(fp, 1.0, 1.0) == pytest.approx((6000.0, 0.0))


def test_uv_to_world_interior_point():
    # (0.25, 0.1) lies in the first triangle; barycentric -> (1500, 180).
    assert uv_to_world(_square_floor_plan(), 0.25, 0.1) == pytest.approx((1500.0, 180.0))


def test_uv_to_world_clamps_out_of_bounds():
    # A point past the edge clamps back onto the mesh rather than returning None.
    assert uv_to_world(_square_floor_plan(), 1.4, -0.3) == pytest.approx((6000.0, 200.0))


def test_uv_to_world_missing_plan_returns_none():
    assert uv_to_world(None, 0.5, 0.5) is None
    assert uv_to_world({}, 0.5, 0.5) is None
    assert uv_to_world({"uvs": [], "vertices": [], "indices": []}, 0.5, 0.5) is None


def test_normalize_uv_accepts_both_conventions():
    assert normalize_uv(0.25, 0.75) == pytest.approx((0.25, 0.75))   # fractions
    assert normalize_uv(250, 750) == pytest.approx((0.25, 0.75))     # 0..1000 boxes
    assert normalize_uv(-5, 5000) == pytest.approx((0.0, 1.0))       # clamped


def test_new_column_element_schema_and_defaults():
    recipe = {"columns": []}
    el = new_column_element(recipe, 1500.0, 180.0)
    assert el["id"] == "column_0"
    assert el["location"] == {"x": 1500.0, "y": 180.0, "z": 0.0}
    assert el["width"] == DEFAULT_COLUMN_SIZE_MM == el["depth"]
    assert el["placement_confidence"] == 1.0          # user-placed -> grey/trusted
    assert "user_added" in el["flags"]
    # Revit-rebuild block mirrors the geometry fields.
    assert el["Parameters"]["Location"] == {"X": 1500.0, "Y": 180.0, "Z": 0.0}
    assert el["Properties"]["Width"] == DEFAULT_COLUMN_SIZE_MM
    assert el["Parameters"]["Symbol"] == "800x800mm"


def test_new_column_element_id_increments_and_custom_size():
    recipe = {"columns": [{"id": "column_0"}]}
    el = new_column_element(recipe, 0.0, 0.0, width=600.0)
    assert el["id"] == "column_1"
    assert el["width"] == el["depth"] == 600.0
    assert el["type_name"] == "600x600mm"
