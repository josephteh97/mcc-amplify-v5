"""Wall↔column reconciliation — column wins on clash, sub-threshold gaps close.

One unified interval-subtraction mechanism must yield trim / split / drop /
gap-close, never touch columns, and be idempotent. These lock that contract.
"""
import copy

import pytest

from backend.services.intelligence.wall_column_reconciler import (
    _line_box_interval,
    _subtract_intervals,
    reconcile_walls_columns,
)

A = pytest.approx


def _walls(recipe):
    return recipe["walls"]


# ── unit: slab-method line↔box interval ────────────────────────────────────

def test_line_box_interval_hit():
    # horizontal line y=0 through box x[1800,2200], y[-200,200]
    assert _line_box_interval(0, 0, 1, 0, 2000, 0, 200, 200) == A((1800.0, 2200.0))


def test_line_box_interval_miss_parallel():
    # line at y=500 runs parallel and outside the y-slab → no penetration
    assert _line_box_interval(0, 500, 1, 0, 2000, 0, 200, 200) is None


def test_line_box_interval_miss_x_slab():
    # vertical line x=500 outside the box x-slab [1800,2200]
    assert _line_box_interval(500, 0, 0, 1, 2000, 1000, 200, 200) is None


# ── unit: interval subtraction ─────────────────────────────────────────────

def test_subtract_middle_splits():
    assert _subtract_intervals(0, 3000, [(1300, 1700)], 100) == [(0, 1300), (1700, 3000)]


def test_subtract_drops_short_slivers():
    # the [0,50] remainder is below min_len 100 → emitted as nothing
    assert _subtract_intervals(0, 1000, [(50, 1000)], 100) == []


def test_subtract_merges_overlapping_covers():
    assert _subtract_intervals(0, 1000, [(100, 400), (300, 600)], 50) == [(0, 100), (600, 1000)]


# ── integration: the four cases + invariants ───────────────────────────────

def test_overrun_trimmed_to_face(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 2000, 0)]}
    cols = [col_rect(2000, 0, 400, 400)]          # near face at x=1800
    actions = reconcile_walls_columns(recipe, cols)
    w = _walls(recipe)
    assert len(w) == 1
    assert w[0]["start_point"]["x"] == A(0.0)
    assert w[0]["end_point"]["x"] == A(1800.0)
    assert any("wall_trim_to_column" in a for a in actions)


def test_through_wall_splits_with_suffix_id(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="W")]}
    cols = [col_rect(1500, 0, 400, 400)]          # AABB x[1300,1700]
    actions = reconcile_walls_columns(recipe, cols)
    w = _walls(recipe)
    assert len(w) == 2
    assert [p["id"] for p in w] == ["W", "W__s2"]
    assert w[0]["end_point"]["x"] == A(1300.0)
    assert w[1]["start_point"]["x"] == A(1700.0)
    assert any("wall_split_at_column" in a for a in actions)


def test_subthreshold_gap_closes_to_face(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 1700, 0)]}
    cols = [col_rect(2000, 0, 400, 400)]          # near face 1800, gap 100 ≤ 300
    actions = reconcile_walls_columns(recipe, cols)
    w = _walls(recipe)
    assert len(w) == 1
    assert w[0]["end_point"]["x"] == A(1800.0)   # extended onto the face
    assert any("wall_gap_closed" in a for a in actions)


def test_gap_beyond_reach_left_alone(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 1700, 0)]}
    cols = [col_rect(2300, 0, 400, 400)]          # near face 2100, gap 400 > 300
    actions = reconcile_walls_columns(recipe, cols)
    assert _walls(recipe)[0]["end_point"]["x"] == A(1700.0)
    assert actions == []


def test_wall_inside_column_dropped(make_wall, col_rect):
    recipe = {"walls": [make_wall(1400, 0, 1600, 0)]}
    cols = [col_rect(1500, 0, 600, 600)]          # AABB x[1200,1800] covers it
    actions = reconcile_walls_columns(recipe, cols)
    assert _walls(recipe) == []
    assert any("wall_dropped_inside_column" in a for a in actions)


def test_body_graze_centreline_outside_left_alone(make_wall, col_rect):
    # centreline y=250 sits outside the column y[-200,200]; the wall *body*
    # overlaps but the pass is centreline-vs-AABB only → intentionally untouched.
    recipe = {"walls": [make_wall(0, 250, 3000, 250)]}
    cols = [col_rect(1500, 0, 400, 400)]
    actions = reconcile_walls_columns(recipe, cols)
    assert len(_walls(recipe)) == 1
    assert actions == []


def test_vertical_wall_splits(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 0, 3000, wid="V")]}
    cols = [col_rect(0, 1500, 400, 400)]          # AABB y[1300,1700]
    reconcile_walls_columns(recipe, cols)
    w = _walls(recipe)
    assert len(w) == 2
    assert w[0]["end_point"]["y"] == A(1300.0)
    assert w[1]["start_point"]["y"] == A(1700.0)
    assert w[1]["id"] == "V__s2"


def test_idempotent_second_pass_is_noop(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="W")]}
    cols = [col_rect(1500, 0, 400, 400)]
    reconcile_walls_columns(recipe, cols)
    after_first = copy.deepcopy(recipe["walls"])
    actions2 = reconcile_walls_columns(recipe, cols)
    assert actions2 == []
    assert recipe["walls"] == after_first


def test_nongeometry_fields_preserved_on_split(make_wall, col_rect):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, thickness=250, wid="W",
                                  height=3200, function="exterior")]}
    reconcile_walls_columns(recipe, [col_rect(1500, 0, 400, 400)])
    for piece in recipe["walls"]:
        assert piece["thickness"] == 250
        assert piece["height"] == 3200
        assert piece["function"] == "exterior"


def test_columns_recipe_never_modified(make_wall, col_rect):
    recipe = {
        "walls": [make_wall(0, 0, 3000, 0)],
        "columns": [{"location": {"x": 1500, "y": 0, "z": 0}, "width": 400, "depth": 400}],
    }
    before = copy.deepcopy(recipe["columns"])
    reconcile_walls_columns(recipe, [col_rect(1500, 0, 400, 400)])
    assert recipe["columns"] == before


def test_degenerate_wall_left_alone(make_wall, col_rect):
    recipe = {"walls": [make_wall(100, 100, 100, 100)]}
    actions = reconcile_walls_columns(recipe, [col_rect(100, 100, 400, 400)])
    assert len(_walls(recipe)) == 1
    assert actions == []


def test_empty_inputs():
    assert reconcile_walls_columns({"walls": []}, [(0, 0, 200, 200)]) == []
    assert reconcile_walls_columns({"walls": [{"start_point": {"x": 0, "y": 0},
                                               "end_point": {"x": 10, "y": 0}}]}, []) == []


# ── opening host_wall_id remap on split ────────────────────────────────────

def test_opening_rehosted_to_correct_split_piece(make_wall, col_rect):
    recipe = {
        "walls": [make_wall(0, 0, 3000, 0, wid="W")],
        "doors": [{"id": "d_near", "host_wall_id": "W", "location": {"x": 500, "y": 0}}],
        "windows": [{"id": "w_far", "host_wall_id": "W", "location": {"x": 2500, "y": 0}}],
    }
    actions = reconcile_walls_columns(recipe, [col_rect(1500, 0, 400, 400)])  # split [1300,1700]
    assert recipe["doors"][0]["host_wall_id"] == "W"        # piece 0 keeps the id
    assert recipe["windows"][0]["host_wall_id"] == "W__s2"  # piece 1 gets the new id
    assert any("opening_rehosted" in a and "w_far" in a for a in actions)


def test_opening_not_rehosted_when_wall_only_trimmed(make_wall, col_rect):
    recipe = {
        "walls": [make_wall(0, 0, 2000, 0, wid="W")],
        "doors": [{"id": "d", "host_wall_id": "W", "location": {"x": 500, "y": 0}}],
    }
    reconcile_walls_columns(recipe, [col_rect(2000, 0, 400, 400)])  # trim → 1 survivor
    assert recipe["doors"][0]["host_wall_id"] == "W"


def test_opening_on_other_wall_untouched(make_wall, col_rect):
    recipe = {
        "walls": [make_wall(0, 0, 3000, 0, wid="W")],
        "doors": [{"id": "d", "host_wall_id": "OTHER", "location": {"x": 2500, "y": 0}}],
    }
    reconcile_walls_columns(recipe, [col_rect(1500, 0, 400, 400)])
    assert recipe["doors"][0]["host_wall_id"] == "OTHER"
