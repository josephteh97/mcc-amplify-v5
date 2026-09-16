"""Wall↔core-wall reconciliation — the core wall wins on a clash.

Ordinary walls yield to core walls (filled shear/lift-core regions): trim, split,
or drop where they overlap, and NO gap-extension (a wall yields, it is not pulled
toward a core wall). These lock that contract, mirroring the column pass but with
a polygon in place of an AABB.
"""
import pytest

from backend.services.intelligence.wall_core_wall_reconciler import (
    _line_polygon_intervals,
    _point_in_polygon,
    reconcile_walls_core_walls,
)

A = pytest.approx


def _square(cx, cy, half):
    """Axis-aligned square core-wall polygon centred at (cx, cy)."""
    return [(cx - half, cy - half), (cx + half, cy - half),
            (cx + half, cy + half), (cx - half, cy + half)]


def _walls(recipe):
    return recipe["walls"]


# ── unit: point-in-polygon + line↔polygon interval ─────────────────────────

def test_point_in_polygon_inside_and_out():
    sq = _square(1500, 0, 400)          # x,y ∈ [1100,1900] × [-400,400]
    assert _point_in_polygon(1500, 0, sq) is True
    assert _point_in_polygon(1000, 0, sq) is False
    assert _point_in_polygon(1500, 500, sq) is False


def test_line_polygon_interval_hit():
    # horizontal centreline y=0 crossing the square x∈[1100,1900]
    sq = _square(1500, 0, 400)
    ivs = _line_polygon_intervals(0, 0, 1, 0, 3000, sq)
    assert len(ivs) == 1
    assert ivs[0] == A((1100.0, 1900.0))


def test_line_polygon_interval_miss():
    # centreline y=600 runs clear of the square (y max 400) → no covered span
    sq = _square(1500, 0, 400)
    assert _line_polygon_intervals(0, 600, 1, 0, 3000, sq) == []


# ── integration: trim / split / drop / invariants ──────────────────────────

def test_through_wall_splits_with_suffix_id(make_wall):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="W")]}
    polys = [_square(1500, 0, 400)]     # x∈[1100,1900]
    actions = reconcile_walls_core_walls(recipe, polys)
    w = _walls(recipe)
    assert [p["id"] for p in w] == ["W", "W__s2"]
    assert w[0]["end_point"]["x"] == A(1100.0)
    assert w[1]["start_point"]["x"] == A(1900.0)
    assert any("wall_split_at_core_wall" in a for a in actions)


def test_overrun_trimmed_to_face(make_wall):
    recipe = {"walls": [make_wall(0, 0, 2000, 0)]}
    polys = [_square(2000, 0, 400)]     # face at x=1600, wall ends inside at 2000
    actions = reconcile_walls_core_walls(recipe, polys)
    w = _walls(recipe)
    assert len(w) == 1
    assert w[0]["start_point"]["x"] == A(0.0)
    assert w[0]["end_point"]["x"] == A(1600.0)
    assert any("wall_trim_to_core_wall" in a for a in actions)


def test_wall_inside_core_dropped(make_wall):
    recipe = {"walls": [make_wall(1200, 0, 1400, 0)]}
    polys = [_square(1300, 0, 400)]     # x∈[900,1700] fully covers it
    actions = reconcile_walls_core_walls(recipe, polys)
    assert _walls(recipe) == []
    assert any("wall_dropped_inside_core_wall" in a for a in actions)


def test_no_gap_extension_unlike_columns(make_wall):
    # A wall stopping short of a core wall is NOT pulled to the face — it yields
    # on collision only. The column pass would extend; this one must not.
    recipe = {"walls": [make_wall(0, 0, 1000, 0)]}
    polys = [_square(1800, 0, 400)]     # face at 1400, gap 400 — no overlap
    actions = reconcile_walls_core_walls(recipe, polys)
    assert _walls(recipe)[0]["end_point"]["x"] == A(1000.0)
    assert actions == []


def test_arc_wall_untouched(make_wall):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="C", kind="arc",
                                  mid_point={"x": 1500, "y": 200, "z": 0})]}
    polys = [_square(1500, 0, 400)]
    actions = reconcile_walls_core_walls(recipe, polys)
    assert len(_walls(recipe)) == 1
    assert _walls(recipe)[0]["id"] == "C"
    assert actions == []


def test_noop_when_no_core_walls(make_wall):
    recipe = {"walls": [make_wall(0, 0, 3000, 0)]}
    assert reconcile_walls_core_walls(recipe, []) == []
    assert len(_walls(recipe)) == 1


def test_idempotent(make_wall):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="W")]}
    polys = [_square(1500, 0, 400)]
    reconcile_walls_core_walls(recipe, polys)
    after_first = [dict(w) for w in _walls(recipe)]
    second = reconcile_walls_core_walls(recipe, polys)
    assert second == []                 # nothing left to fix
    assert _walls(recipe) == after_first
