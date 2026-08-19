"""Wall↔wall reconciliation — collinear overlaps merge, near-miss corners weld.

The two Revit complaints this exists to remove, on job 4ab002dd: "Highlighted
walls overlap" (18 elements) and "Can't keep elements joined" (28). These lock
the contract that removes them without inventing wall where none was claimed.
"""
import copy

import pytest

from backend.services.intelligence.wall_wall_reconciler import (
    _angle_gap,
    _corner_of,
    reconcile_walls_walls,
)

A = pytest.approx


def _walls(recipe):
    return recipe["walls"]


# ── unit: the two bits of arithmetic that are easy to get wrong ────────────

def test_angle_gap_wraps_at_180():
    # 179.5 and 0.5 are 1 degree apart, not 179 — a mod-180 angle wraps, and
    # without this two collinear walls drawn in opposite senses never pair up.
    assert _angle_gap(179.5, 0.5) == A(1.0)
    assert _angle_gap(0.5, 179.5) == A(1.0)
    assert _angle_gap(10.0, 100.0) == A(90.0)


def test_corner_of_parallel_walls_is_none(make_wall):
    # Parallel centrelines have no intersection to weld to; the caller must fall
    # back to the midpoint rather than divide by a near-zero determinant.
    assert _corner_of(make_wall(0, 0, 1000, 0), make_wall(0, 500, 1000, 500)) is None


def test_corner_of_returns_the_true_crossing(make_wall):
    # Two walls that stop short of each other still cross at (1000, 0) as lines.
    assert _corner_of(make_wall(0, 0, 900, 0), make_wall(1000, 100, 1000, 900)) == A((1000.0, 0.0))


# ── merge: only on a real overlap, and the survivor spans the union ────────

def test_overlapping_collinear_walls_merge_to_the_union(make_wall):
    recipe = {"walls": [make_wall(0, 0, 2000, 0, wid="A"),
                        make_wall(1500, 0, 3000, 0, wid="B")]}
    actions = reconcile_walls_walls(recipe)
    w = _walls(recipe)
    assert len(w) == 1
    # Union, not intersection and not either input: 0 -> 3000.
    assert w[0]["start_point"]["x"] == A(0.0)
    assert w[0]["end_point"]["x"] == A(3000.0)
    assert any("wall_merge_collinear" in a for a in actions)


def test_a_gap_between_collinear_walls_is_never_bridged(make_wall):
    # They do not overlap, so there is no evidence of wall in between. Merging
    # here would invent 500 mm of wall — which is what "merge only on a genuine
    # overlap" exists to refuse. Welding may still close it; merging may not.
    recipe = {"walls": [make_wall(0, 0, 1000, 0, wid="A"),
                        make_wall(1500, 0, 3000, 0, wid="B")]}
    reconcile_walls_walls(recipe, weld_mm=1.0)
    assert len(_walls(recipe)) == 2


def test_a_corridors_two_sides_do_not_merge(make_wall):
    # Parallel, same angle, overlapping along their length — and 1200 mm apart.
    # Only the perpendicular-offset test separates them from one wall traced twice.
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="N"),
                        make_wall(0, 1200, 3000, 1200, wid="S")]}
    reconcile_walls_walls(recipe)
    assert len(_walls(recipe)) == 2


def test_perpendicular_walls_do_not_merge(make_wall):
    recipe = {"walls": [make_wall(0, 0, 3000, 0, wid="A"),
                        make_wall(1500, -1500, 1500, 1500, wid="B")]}
    reconcile_walls_walls(recipe, weld_mm=1.0)
    assert len(_walls(recipe)) == 2


def test_a_wall_traced_three_times_becomes_one(make_wall):
    # The overlap graph is a chain: A-B overlap, B-C overlap, A-C do not. The
    # cluster is still one contiguous wall and must not come out as two.
    recipe = {"walls": [make_wall(0, 0, 1200, 0, wid="A"),
                        make_wall(1000, 0, 2200, 0, wid="B"),
                        make_wall(2000, 0, 3000, 0, wid="C")]}
    reconcile_walls_walls(recipe)
    w = _walls(recipe)
    assert len(w) == 1
    assert (w[0]["start_point"]["x"], w[0]["end_point"]["x"]) == A((0.0, 3000.0))


def test_the_survivor_keeps_the_longest_walls_id_and_the_thickest_body(make_wall):
    recipe = {"walls": [make_wall(0, 0, 800, 0, wid="short", thickness=100.0),
                        make_wall(600, 0, 3000, 0, wid="long", thickness=250.0)]}
    reconcile_walls_walls(recipe)
    w = _walls(recipe)
    assert w[0]["id"] == "long"
    assert w[0]["thickness"] == A(250.0)


def test_an_opening_on_an_absorbed_wall_is_rehosted(make_wall):
    # Otherwise the recipe carries a host_wall_id naming a wall that no longer
    # exists, and the door dangles in Revit.
    recipe = {
        "walls": [make_wall(0, 0, 800, 0, wid="short"),
                  make_wall(600, 0, 3000, 0, wid="long")],
        "doors": [{"id": "d1", "host_wall_id": "short"}],
    }
    reconcile_walls_walls(recipe)
    assert recipe["doors"][0]["host_wall_id"] == "long"


def test_walls_drawn_in_opposite_senses_still_merge(make_wall):
    # Same physical wall, one traced right-to-left. Without direction
    # canonicalisation their angles are 0 and 180 and their offsets have
    # opposite signs, so nothing pairs.
    recipe = {"walls": [make_wall(0, 0, 2000, 0, wid="A"),
                        make_wall(3000, 0, 1500, 0, wid="B")]}
    reconcile_walls_walls(recipe)
    w = _walls(recipe)
    assert len(w) == 1
    assert (w[0]["start_point"]["x"], w[0]["end_point"]["x"]) == A((0.0, 3000.0))


# ── weld: the corner Revit could not join ──────────────────────────────────

def test_a_corner_that_missed_is_welded_to_the_true_intersection(make_wall):
    # Horizontal stops 40 mm short; vertical starts 40 mm high. Both should land
    # on (1000, 0) — where the two centrelines actually cross.
    recipe = {"walls": [make_wall(0, 0, 960, 0, wid="H"),
                        make_wall(1000, 40, 1000, 2000, wid="V")]}
    actions = reconcile_walls_walls(recipe)
    h, v = _walls(recipe)
    assert (h["end_point"]["x"], h["end_point"]["y"]) == A((1000.0, 0.0))
    assert (v["start_point"]["x"], v["start_point"]["y"]) == A((1000.0, 0.0))
    assert any("wall_weld_corner" in a for a in actions)


def test_ends_further_apart_than_the_reach_are_left_alone(make_wall):
    # A doorway is a gap on purpose. Welding it would close an opening.
    recipe = {"walls": [make_wall(0, 0, 1000, 0, wid="A"),
                        make_wall(1900, 0, 3000, 0, wid="B")]}
    reconcile_walls_walls(recipe, weld_mm=100.0)
    w = _walls(recipe)
    assert w[0]["end_point"]["x"] == A(1000.0)
    assert w[1]["start_point"]["x"] == A(1900.0)


def test_a_parallel_butt_gap_welds_to_the_midpoint(make_wall):
    # Collinear ends 60 mm apart have no intersection to go to, so the fallback
    # has to be the midpoint — 1030, not 1000 or 1060.
    recipe = {"walls": [make_wall(0, 0, 1000, 0, wid="A"),
                        make_wall(1060, 0, 3000, 0, wid="B")]}
    reconcile_walls_walls(recipe, weld_mm=100.0)
    w = _walls(recipe)
    assert w[0]["end_point"]["x"] == A(1030.0)
    assert w[1]["start_point"]["x"] == A(1030.0)


# ── invariants ─────────────────────────────────────────────────────────────

def test_a_second_pass_changes_nothing(make_wall):
    recipe = {"walls": [make_wall(0, 0, 2000, 0, wid="A"),
                        make_wall(1500, 0, 3000, 0, wid="B"),
                        make_wall(3040, 60, 3040, 2000, wid="V")]}
    reconcile_walls_walls(recipe)
    once = copy.deepcopy(recipe)
    assert reconcile_walls_walls(recipe) == []
    assert recipe == once


def test_a_three_way_corner_lands_on_one_point_in_a_single_call(make_wall):
    # Welding two ends at a time never converges here, and no two-wall fixture
    # can show it — it took the real job (4003 walls, still changing on a second
    # call) to surface. The pair that welds first lands on a point the third end
    # is not on; the next round drags it to the third; the round after drags it
    # back. The pairwise version was still moving this fixture after eight passes.
    recipe = {"walls": [make_wall(0, 0, 1000, 0, wid="A"),
                        make_wall(1080, 0, 3000, 0, wid="B"),
                        make_wall(990, 40, 990, 2000, wid="C")]}
    reconcile_walls_walls(recipe)
    w = {x["id"]: x for x in _walls(recipe)}
    corner = (w["A"]["end_point"]["x"], w["A"]["end_point"]["y"])
    assert (w["B"]["start_point"]["x"], w["B"]["start_point"]["y"]) == A(corner)
    assert (w["C"]["start_point"]["x"], w["C"]["start_point"]["y"]) == A(corner)
    assert reconcile_walls_walls(recipe) == [], "still moving on a second call"


def test_a_chain_of_ends_is_not_collapsed_into_one_corner(make_wall):
    # Proximity is transitive. Four ends each 90 mm from the next chain into one
    # cluster spanning 270 mm — nearly three times the reach. That is a row of
    # separate walls, not a corner, and welding it would drag all four onto a
    # point none of them was anywhere near.
    # Four parallel fins, 90 mm apart, all starting on y=0. Their four start
    # points chain 0-90-180-270 and land in ONE cluster 270 mm wide. Thin enough
    # (100 mm) that the offset test keeps them from merging, so only the weld is
    # under test here.
    recipe = {"walls": [make_wall(0, 0, 0, 2000, wid="A", thickness=100.0),
                        make_wall(90, 0, 90, 2000, wid="B", thickness=100.0),
                        make_wall(180, 0, 180, 2000, wid="C", thickness=100.0),
                        make_wall(270, 0, 270, 2000, wid="D", thickness=100.0)]}
    reconcile_walls_walls(recipe, weld_mm=100.0)
    xs = sorted(w["start_point"]["x"] for w in _walls(recipe))
    assert xs == A([0.0, 90.0, 180.0, 270.0])


def test_a_single_wall_is_untouched(make_wall):
    recipe = {"walls": [make_wall(0, 0, 2000, 0)]}
    before = copy.deepcopy(recipe)
    assert reconcile_walls_walls(recipe) == []
    assert recipe == before


def test_a_degenerate_wall_survives_rather_than_crashing(make_wall):
    # Zero-length walls have no direction; they must pass through untouched.
    recipe = {"walls": [make_wall(500, 500, 500, 500, wid="dot"),
                        make_wall(0, 0, 2000, 0, wid="A")]}
    reconcile_walls_walls(recipe)
    assert {w["id"] for w in _walls(recipe)} == {"dot", "A"}
