"""Tests for the Gemini-action resolver (engine._resolve_geometry): it turns
normalized pen-mark positions into apply-ready world-mm add/move actions. The
resolver itself calls no network — only interpret() does — but engine.py imports
the Gemini client module, so skip cleanly if that dependency is absent."""
import pytest

pytest.importorskip("google.genai", reason="google-genai not installed")

from backend.services.corrections.apply import apply_corrections  # noqa: E402
from backend.services.corrections.engine import _resolve_geometry  # noqa: E402


def _recipe():
    # uv unit square -> a 6000 x 6000 mm world square (Y-flipped like the real overlay).
    fp = {
        "uvs": [[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]],
        "vertices": [[0.0, 6000.0, 0.0], [6000.0, 6000.0, 0.0],
                     [0.0, 0.0, 0.0], [6000.0, 0.0, 0.0]],
        "indices": [0, 2, 1, 1, 2, 3],
        "size_px": [6000, 6000],
    }
    return {"floor_plan": fp, "columns": [], "walls": [], "structural_framing": [], "slabs": []}


def test_resolve_add_all_types_then_apply():
    recipe = _recipe()
    actions = _resolve_geometry(recipe, [
        {"op": "add", "type": "column", "at": [0.5, 0.5]},
        {"op": "add", "type": "wall", "from": [0.1, 0.1], "to": [0.9, 0.1], "thickness_mm": 150},
        {"op": "add", "type": "structural_framing", "from": [0.1, 0.5], "to": [0.9, 0.5]},
        {"op": "add", "type": "slab", "boundary": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]},
    ])
    assert all("element" in a for a in actions)
    apply_corrections(recipe, actions)
    assert len(recipe["columns"]) == 1
    assert len(recipe["walls"]) == 1 and recipe["walls"][0]["thickness"] == 150.0
    assert len(recipe["structural_framing"]) == 1
    assert len(recipe["slabs"]) == 1 and len(recipe["slabs"][0]["boundary_points"]) == 4


def test_resolve_move_point_and_line():
    recipe = _recipe()
    recipe["columns"].append({"id": "column_0", "location": {"x": 0, "y": 0, "z": 0}})
    recipe["walls"].append({"id": "wall_0", "start_point": {"x": 0, "y": 0, "z": 0},
                            "end_point": {"x": 1, "y": 0, "z": 0}})
    [mv_col] = _resolve_geometry(recipe, [{"op": "move", "type": "column", "index": 0, "to": [0.5, 0.5]}])
    assert "location" in mv_col["changes"]
    [mv_wall] = _resolve_geometry(recipe, [
        {"op": "move", "type": "wall", "index": 0, "from": [0.1, 0.2], "to": [0.8, 0.2]}])
    assert "start_point" in mv_wall["changes"] and "end_point" in mv_wall["changes"]
    apply_corrections(recipe, [mv_col, mv_wall])
    assert recipe["columns"][0]["location"]["x"] == pytest.approx(3000.0)


def test_resolve_passes_through_edits_and_drops_unplaceable():
    recipe = _recipe()
    # delete/set_dims/reclassify pass through unchanged
    passthrough = _resolve_geometry(recipe, [
        {"op": "delete", "type": "column", "index": 2},
        {"op": "set_dims", "type": "wall", "index": 0, "changes": {"thickness": 250}},
    ])
    assert len(passthrough) == 2
    # an add with no floor_plan mapping / missing position is dropped, not applied
    no_fp = {"columns": []}
    assert _resolve_geometry(no_fp, [{"op": "add", "type": "column", "at": [0.5, 0.5]}]) == []
    assert _resolve_geometry(recipe, [{"op": "add", "type": "wall", "from": [0.1, 0.1]}]) == []
