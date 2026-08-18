"""Keeping title-block and legend detections out of the model.

Mutation-checked. The failure this guards is not a crash — it is a Revit model
whose extent is two and a half times the building, which reads as "the walls do
not line up with the drawing".
"""
import pytest

from backend.services.walls.off_plan import PlanBounds, partition_off_plan, plan_bounds

GRID = {"x_lines_px": [1000.0, 2000.0, 3000.0], "y_lines_px": [500.0, 1500.0, 2500.0],
        "grid_trusted": True}


def _wall(x0, y0, x1, y1):
    return {"id": "w", "endpoints": [[x0, y0], [x1, y1]]}


def test_the_box_is_the_grid_grown_by_one_median_bay():
    b = plan_bounds(GRID)
    assert (b.x0, b.x1) == (0.0, 4000.0)          # 1000 px bays
    assert (b.y0, b.y1) == (-500.0, 3500.0)


def test_the_margin_is_generous_because_buildings_overhang_their_grid():
    """A tight box would delete canopies and external walls to tidy up a plot."""
    b = plan_bounds(GRID)
    just_outside_the_grid = _wall(3200.0, 1000.0, 3300.0, 1000.0)
    kept, dropped = partition_off_plan([just_outside_the_grid], b)
    assert kept and not dropped


def test_a_title_block_detection_is_dropped():
    """THE ONE THAT MATTERS. Job d1a772db put 981 of 3220 walls out here."""
    kept, dropped = partition_off_plan([_wall(12000.0, 1000.0, 12100.0, 1000.0)],
                                       plan_bounds(GRID))
    assert not kept and len(dropped) == 1


def test_a_wall_running_off_the_edge_is_kept_by_its_inside_end():
    """Judging by the midpoint would delete a real wall for reaching too far —
    which is why either endpoint counts, not the centre."""
    kept, _ = partition_off_plan([_wall(2000.0, 1000.0, 20000.0, 1000.0)],
                                 plan_bounds(GRID))
    assert len(kept) == 1


def test_too_few_grid_lines_drops_nothing():
    """No bay means no margin to measure, and a guess there deletes real walls.
    Failing to the pipeline's previous behaviour is the safe direction."""
    for grid in ({"x_lines_px": [1000.0], "y_lines_px": [500.0, 1500.0]},
                 {"x_lines_px": [], "y_lines_px": []},
                 {}):
        assert plan_bounds(grid) is None
    kept, dropped = partition_off_plan([_wall(99999.0, 99999.0, 99999.0, 99999.0)], None)
    assert len(kept) == 1 and not dropped


def test_a_detection_with_no_position_is_kept():
    """Absence of evidence is not evidence of being off-plan."""
    kept, dropped = partition_off_plan([{"id": "w"}], plan_bounds(GRID))
    assert len(kept) == 1 and not dropped


def test_unsorted_grid_lines_still_give_the_right_box():
    shuffled = {"x_lines_px": [3000.0, 1000.0, 2000.0], "y_lines_px": [2500.0, 500.0, 1500.0],
                "grid_trusted": True}
    assert plan_bounds(shuffled) == plan_bounds(GRID)


def test_the_bounds_box_is_inclusive_on_its_edge():
    b = PlanBounds(0.0, 0.0, 10.0, 10.0)
    assert b.contains(0.0, 0.0) and b.contains(10.0, 10.0)
    assert not b.contains(10.001, 5.0)


@pytest.mark.parametrize("margin,expected_x1", [(0.0, 3000.0), (2.0, 5000.0)])
def test_the_margin_is_tunable(margin, expected_x1):
    assert plan_bounds(GRID, margin_bays=margin).x1 == expected_x1


# ── an untrusted grid may delete nothing ──────────────────────────────────────

def test_an_untrusted_grid_culls_nothing():
    """THE ONE THAT MATTERS. Job d1bf265f derived a grid from a legend column,
    scored it 0.555, and used it to delete 221 of 238 columns and 1587 of 3342
    walls. Bounds are refused before any of that arithmetic runs."""
    assert plan_bounds(dict(GRID, grid_trusted=False)) is None
    far = _wall(99999.0, 99999.0, 99999.0, 99999.0)
    kept, dropped = partition_off_plan([far], plan_bounds(dict(GRID, grid_trusted=False)))
    assert len(kept) == 1 and not dropped


def test_a_grid_that_never_declared_trust_culls_nothing():
    """Absent counts as untrusted. A caller that has not been taught about trust
    keeps everything rather than culling on a default it never chose."""
    no_key = {k: v for k, v in GRID.items() if k != "grid_trusted"}
    assert plan_bounds(no_key) is None


def test_a_trusted_grid_still_culls():
    assert plan_bounds(GRID) is not None
