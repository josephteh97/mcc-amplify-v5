"""Finding the grid margin, reading its bays, and knowing when not to trust it.

The fixtures are the REAL measured coordinates of the sheet that exposed this
(`TD-A-110-L501_5TH STOREY-00.pdf`, 14043 x 9933 px at 300 DPI), because the
whole failure was that plausible-looking synthetic data would have passed:

  * the dimensioned grid is 42 numeric labels at y=1080 and 29 letter labels at
    x=12087, both on a 248 px pitch, every bay printed `8400`;
  * a LEGEND column of 1-2 char codes (NS, DB, FA, WR, MV, MA, MG, IR) sits at
    x~5640 with entries 31 px apart — this is what the detector used to return;
  * structural letters D, E, F, G are printed at x=12006-12055, 32 px from the
    real margin column, and all four labels ALSO appear in it.

Every test here was mutation-checked.
"""
import pytest

from backend.services.grid_detector import (
    RUN_ACROSS_PT, RUN_MIN_PITCH_PT, RUN_MIN_SPAN_FRAC, TRUST_CULL_FLOOR,
    dominant_label_run, grid_trust, trim_to_read_bays,
)

IMG_W, IMG_H = 14043.0, 9933.0
SCALE = 300 / 72.0
BAND = RUN_ACROSS_PT * SCALE                      # 25 px at 300 DPI
PITCH = RUN_MIN_PITCH_PT * SCALE                  # 62 px at 300 DPI
LETTERS = ["DD", "CC", "BB", "AA", "Z", "Y", "X", "W", "V", "U", "T", "S", "R", "Q",
           "P", "N", "M", "L", "K", "J", "I", "H", "G", "F", "E", "D", "C", "B", "A"]


def _numeric_row():
    """42 grid numbers along the top margin, (label, along=x, across=y)."""
    return [(str(i + 1), 1629.0 + 248 * i, 1080.0) for i in range(42)]


def _letter_column():
    """29 grid letters down the right margin, (label, along=y, across=x)."""
    return [(LETTERS[i], 1551.0 + 248 * i, 12087.0) for i in range(29)]


def _legend():
    """The list the detector used to mistake for a grid: short, and 31 px apart."""
    return [("NS", 7068.0, 5640.0), ("DB", 7252.0, 5640.0), ("FA", 7593.0, 5580.0),
            ("WR", 7637.0, 5640.0), ("MV", 7681.0, 5640.0), ("MA", 7715.0, 5580.0),
            ("MG", 7746.0, 5640.0), ("IR", 7800.0, 5640.0), ("A", 2918.0, 5640.0),
            ("C", 4373.0, 5580.0)]


def _structural_letters():
    """D, E, F, G printed 32-81 px from the real margin column — and the same
    four labels appear IN it, so a median over both lands on neither line."""
    return [("D", 2948.0, 12055.0), ("E", 4061.0, 12055.0),
            ("F", 5715.0, 12006.0), ("G", 7328.0, 12006.0)]


def _v_run(points):
    return dominant_label_run(points, BAND, IMG_W * RUN_MIN_SPAN_FRAC, PITCH)


def _h_run(points):
    return dominant_label_run(points, BAND, IMG_H * RUN_MIN_SPAN_FRAC, PITCH)


# ── finding the margin ────────────────────────────────────────────────────────

def test_the_numeric_margin_row_is_found_whole():
    """The detector used to return 12 of these 42, having clamped x to a band
    derived from the median of unrelated text."""
    run = _v_run(_numeric_row() + [("7", 4900.0, 4920.0), ("9", 5200.0, 4920.0),
                                   ("3", 7000.0, 3420.0)])
    assert [m[0] for m in run] == [str(i + 1) for i in range(42)]


def test_the_legend_never_wins_against_the_real_margin():
    """THE ONE THAT MATTERS. This is the substitution that broke the job."""
    run = _h_run(_letter_column() + _legend())
    assert [m[0] for m in run] == LETTERS
    assert {round(m[2]) for m in run} == {12087}


def test_a_legend_alone_is_refused_rather_than_used_as_a_grid():
    """With no real margin on the sheet the answer is nothing, not the best of
    a bad set — a returned legend becomes a coordinate system. Its span is 49%
    of the page, so only the pitch floor rejects it: a median gap of 54 px is
    closer than two grid bubbles could be printed."""
    assert _h_run(_legend()) == []


def test_structural_letters_beside_the_margin_do_not_join_it():
    """They are 32 px away and share four labels with it. Any cluster tolerance
    wide enough to be useful merges them; only the tight band on the MEDIAN
    across-coordinate separates them."""
    run = _h_run(_letter_column() + _structural_letters())
    assert len(run) == 29
    assert {round(m[2]) for m in run} == {12087}


def test_a_column_that_does_not_span_the_plan_is_refused():
    """The span test in isolation: pitch and dispersion are both fine here, and
    only the span says this is a list rather than a margin ringing the plan."""
    short = [(f"L{i}", 3000.0 + 200 * i, 3000.0) for i in range(5)]
    assert _h_run(short) == []
    # the same five labels, spread across the plan, ARE a margin
    spread = [(f"L{i}", 1500.0 + 1600 * i, 3000.0) for i in range(5)]
    assert len(_h_run(spread)) == 5


def test_a_long_dense_text_column_is_refused_on_pitch_alone():
    """The pitch floor in isolation — a schedule or notes column that DOES run
    the height of the sheet, at even spacing, so span and dispersion both pass.
    Grid lines are never printed 30 px (7 pt) apart: their bubbles would
    overlap."""
    dense = [(f"L{i}", 1500.0 + 30 * i, 3000.0) for i in range(120)]
    alongs = [d[1] for d in dense]
    assert (max(alongs) - min(alongs)) > IMG_H * RUN_MIN_SPAN_FRAC, "span passes"
    assert _h_run(dense) == []


def test_a_non_uniform_grid_is_kept_whole():
    """Deliberately no regular-pitch test: real structural bays are unequal and
    a lattice check would shred them."""
    uneven = [("A", 1000.0, 900.0), ("B", 3600.0, 900.0), ("C", 5100.0, 900.0),
              ("D", 9800.0, 900.0), ("E", 11200.0, 900.0)]
    assert [m[0] for m in _v_run(uneven)] == ["A", "B", "C", "D", "E"]


def test_no_points_and_too_few_points_are_both_empty():
    assert dominant_label_run([], BAND, 100.0, PITCH) == []
    assert _v_run([("1", 1000.0, 900.0), ("2", 9000.0, 900.0)]) == []


# ── reading the bays ──────────────────────────────────────────────────────────

def test_a_fully_dimensioned_grid_is_returned_untouched():
    lines = [1629.0 + 248 * i for i in range(42)]
    labels = [str(i + 1) for i in range(42)]
    out_l, out_lab, out_sp, dropped = trim_to_read_bays(lines, labels, [8400.0] * 41)
    assert dropped == 0 and out_l == lines and out_lab == labels
    assert out_sp == [8400.0] * 41


def test_lines_beyond_an_undimensioned_bay_are_dropped_not_filled():
    """THE OTHER ONE THAT MATTERS. The constant that used to be substituted here
    turned a 31 px gap into 8400 mm — an 8x scale error that then extrapolated a
    wall 490 m off the bottom of the plan."""
    lines = [0.0, 100.0, 200.0, 300.0, 400.0]
    out_l, out_lab, out_sp, dropped = trim_to_read_bays(
        lines, list("ABCDE"), [8400.0, None, 8400.0, 8400.0])
    assert out_lab == ["C", "D", "E"]             # the longest all-read stretch
    assert out_sp == [8400.0, 8400.0]
    assert dropped == 2
    assert None not in out_sp


def test_the_longest_read_stretch_wins():
    out_l, out_lab, out_sp, dropped = trim_to_read_bays(
        [0.0, 1.0, 2.0, 3.0, 4.0, 5.0], list("ABCDEF"),
        [100.0, None, 100.0, 100.0, None])
    assert out_lab == ["C", "D", "E"]
    assert dropped == 3


def test_a_grid_with_nothing_dimensioned_keeps_no_bays():
    out_l, out_lab, out_sp, dropped = trim_to_read_bays(
        [0.0, 1.0, 2.0], list("ABC"), [None, None])
    assert out_sp == [] and dropped == 3 - 1


# ── knowing when not to trust it ──────────────────────────────────────────────

def test_the_real_grid_is_trusted():
    conf, label = grid_trust([1629.0 + 248 * i for i in range(42)],
                             [1551.0 + 248 * i for i in range(29)], 0, IMG_W, IMG_H)
    assert conf >= TRUST_CULL_FLOOR and label == "High"


def test_the_grid_this_job_actually_used_is_not_trusted():
    """12 V-lines packed into 2700 px and a 10-entry legend column. It scored
    'Unknown (0%)' at the time and was culled against anyway."""
    conf, label = grid_trust([5845.0 + 248 * i for i in range(12)],
                             [2918.0, 4030.0, 4373.0, 7068.0, 7252.0,
                              7593.0, 7637.0, 7681.0, 7715.0, 7746.0],
                             0, IMG_W, IMG_H)
    assert conf < TRUST_CULL_FLOOR


def test_dropping_undimensioned_lines_costs_confidence():
    lines_x = [1629.0 + 248 * i for i in range(42)]
    lines_y = [1551.0 + 248 * i for i in range(29)]
    whole, _ = grid_trust(lines_x, lines_y, 0, IMG_W, IMG_H)
    partial, _ = grid_trust(lines_x, lines_y, 71, IMG_W, IMG_H)
    assert partial < whole


def test_a_degenerate_grid_is_the_fallback_label():
    assert grid_trust([1.0], [1.0, 2.0], 0, IMG_W, IMG_H) == (0.0, "Fallback")


def test_the_factors_are_conjunctive_not_averaged():
    """A grid that is complete and numerous but covers a tenth of the sheet is a
    legend; averaging lets the two good factors carry the one that says so."""
    tiny = [1000.0 + 10 * i for i in range(40)]
    conf, _ = grid_trust(tiny, tiny, 0, IMG_W, IMG_H)
    assert conf < TRUST_CULL_FLOOR
