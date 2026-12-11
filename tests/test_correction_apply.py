"""Unit tests for the pure correction apply layer (backend/services/corrections/apply.py)."""
import pytest

from backend.services.corrections.apply import (
    apply_correction,
    apply_corrections,
    CorrectionError,
)


def _recipe():
    return {
        "columns": [
            {"id": "column_0", "type": "column", "width": 800, "depth": 800,
             "location": {"x": 0, "y": 0, "z": 0}, "Properties": {"Width": 800, "Depth": 800}},
            {"id": "column_1", "type": "column", "width": 400, "depth": 400},
        ],
        "walls": [
            {"id": "wall_0", "type": "wall", "thickness": 200, "height": 2800,
             "start_point": {"x": 0, "y": 0, "z": 0}, "end_point": {"x": 1000, "y": 0, "z": 0}},
        ],
        "structural_framing": [],
    }


def test_delete_removes_element_and_snapshots():
    r = _recipe()
    res = apply_correction(r, {"op": "delete", "type": "column", "index": 0})
    assert len(r["columns"]) == 1
    assert r["columns"][0]["id"] == "column_1"
    assert res["snapshot"]["id"] == "column_0"
    assert res["op"] == "delete"


def test_set_dims_updates_and_mirrors_column_properties():
    r = _recipe()
    apply_correction(r, {"op": "set_dims", "type": "column", "index": 0,
                         "changes": {"width": 600, "depth": 500}})
    col = r["columns"][0]
    assert col["width"] == 600 and col["depth"] == 500
    assert col["Properties"]["Width"] == 600 and col["Properties"]["Depth"] == 500


def test_set_dims_rejects_non_dimension_field():
    r = _recipe()
    with pytest.raises(CorrectionError):
        apply_correction(r, {"op": "set_dims", "type": "column", "index": 0,
                             "changes": {"id": "hacked"}})


def test_move_updates_position():
    r = _recipe()
    apply_correction(r, {"op": "move", "type": "wall", "index": 0,
                         "changes": {"end_point": {"x": 2000, "y": 0, "z": 0}}})
    assert r["walls"][0]["end_point"]["x"] == 2000


def test_add_appends_with_id():
    r = _recipe()
    res = apply_correction(r, {"op": "add", "type": "column",
                               "element": {"width": 300, "depth": 300}})
    assert len(r["columns"]) == 3
    assert r["columns"][2]["id"] == "column_2"
    assert res["snapshot"] is None


def test_reclassify_wall_to_framing_remaps_and_moves_array():
    r = _recipe()
    res = apply_correction(r, {"op": "reclassify", "type": "wall", "index": 0,
                               "new_type": "structural_framing"})
    assert len(r["walls"]) == 0
    assert len(r["structural_framing"]) == 1
    beam = r["structural_framing"][0]
    assert beam["type"] == "structural_framing"
    assert beam["reclassified_from"] == "wall"
    assert beam["width"] == 200          # thickness -> width
    assert beam["depth"] == 2800         # height -> depth
    assert beam["start_point"]["x"] == 0  # geometry preserved
    assert res["op"] == "reclassify"


def test_reclassify_point_to_line_is_refused():
    r = _recipe()
    with pytest.raises(CorrectionError) as e:
        apply_correction(r, {"op": "reclassify", "type": "column", "index": 0,
                             "new_type": "wall"})
    assert "geometry differs" in str(e.value)


def test_bad_index_raises():
    r = _recipe()
    with pytest.raises(CorrectionError):
        apply_correction(r, {"op": "delete", "type": "column", "index": 99})


def test_unknown_type_raises():
    r = _recipe()
    with pytest.raises(CorrectionError):
        apply_correction(r, {"op": "delete", "type": "doorframe", "index": 0})


def test_unknown_op_raises():
    r = _recipe()
    with pytest.raises(CorrectionError):
        apply_correction(r, {"op": "teleport", "type": "column", "index": 0})


def test_apply_corrections_is_atomic_on_failure():
    r = _recipe()
    before_cols = len(r["columns"])
    # first action valid, second invalid -> whole batch must roll back
    with pytest.raises(CorrectionError):
        apply_corrections(r, [
            {"op": "delete", "type": "column", "index": 0},
            {"op": "delete", "type": "column", "index": 99},
        ])
    assert len(r["columns"]) == before_cols  # rolled back
    assert r["columns"][0]["id"] == "column_0"
