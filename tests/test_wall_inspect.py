"""Wall inspection: the metrics and the verdict boundaries.

Every test here was mutation-checked — the line it claims to pin was broken and
the test confirmed red — because a gate that cannot fail is worse than no gate,
and this repo's whole reason for having one is that a bad wall run looked healthy
all the way into Revit.
"""
import numpy as np
import pytest

from backend.services.walls.inspect import (
    WallInspectionThresholds, inspect, mask_metrics, trace_metrics,
)

T = WallInspectionThresholds()
SHAPE = (600, 600)


def _thin_wall_mask():
    """Four orthogonal walls, 12 px thick — a plausible plan at 1:100 / 300 DPI."""
    m = np.zeros(SHAPE, np.uint8)
    for y in (100, 500):
        m[y - 6:y + 6, 100:500] = 1
    for x in (100, 500):
        m[100:500, x - 6:x + 6] = 1
    return m


def _thin_wall_segments():
    """The centerlines of `_thin_wall_mask`, as the vectorizer would emit them."""
    return [
        {"endpoints": [[100, 100], [500, 100]], "length_px": 400, "thickness_px": 12,
         "thickness_confident": True, "is_orthogonal": True},
        {"endpoints": [[100, 500], [500, 500]], "length_px": 400, "thickness_px": 12,
         "thickness_confident": True, "is_orthogonal": True},
        {"endpoints": [[100, 100], [100, 500]], "length_px": 400, "thickness_px": 12,
         "thickness_confident": True, "is_orthogonal": True},
        {"endpoints": [[500, 100], [500, 500]], "length_px": 400, "thickness_px": 12,
         "thickness_confident": True, "is_orthogonal": True},
    ]


def _white_page(mask=None, colour_rgb=None):
    """A white RGB page, optionally washed with one colour wherever `mask` is set."""
    img = np.full(SHAPE + (3,), 255, np.uint8)
    if mask is not None:
        img[mask > 0] = colour_rgb
    return img


# ── the healthy case ──────────────────────────────────────────────────────────

def test_a_clean_plan_passes():
    r = inspect(mask_metrics(_thin_wall_mask(), thresholds=T),
                trace_metrics(_thin_wall_segments(), _thin_wall_mask(), T), T)
    assert r.verdict == "pass", [f.code for f in r.findings]


# ── mask health ───────────────────────────────────────────────────────────────

def test_a_filled_room_is_too_thick_to_be_a_wall():
    """THE ONE THAT MATTERS for the domain gap: a solid block reads as a wall to
    every pixel-count metric, and only its depth says otherwise."""
    m = _thin_wall_mask()
    m[200:400, 200:400] = 1                       # 200 px deep — no wall is
    stats = mask_metrics(m, thresholds=T)
    assert stats["deepest_px"] > T.max_wall_thickness_px
    assert "mask_blobby" in {f.code for f in inspect(stats, {}, T).findings}


def test_a_thin_wall_is_never_called_blobby():
    stats = mask_metrics(_thin_wall_mask(), thresholds=T)
    assert stats["blob_share"] == 0.0
    assert stats["deepest_px"] <= T.max_wall_thickness_px


def test_colour_share_is_measured_but_never_gated():
    """It does not discriminate, so it does not judge. Measured across three
    checkpoints on one sheet: 0.258 for the best model, 0.366 for the
    final-epoch one, and 0.248 for a model whose mask is visibly blobs — LOWER
    on the garbage than on the good. It tracks how much of the plan is washed,
    which is a property of the drawing. It stays in the report as context for
    ink_share, and stops being a reason to stop the build."""
    m = _thin_wall_mask()
    on_colour = np.zeros(SHAPE, np.uint8)
    on_colour[100:506, 100:506] = 1
    stats = mask_metrics(m, _white_page(on_colour, (150, 200, 240)), T)
    assert stats["colour_share"] > 0.5, "the number is still reported"
    assert not any(f.code == "mask_on_colour" for f in inspect(stats, {}, T).findings)


def test_a_mask_that_is_not_on_linework_fails():
    """THE ONE THAT MATTERS, and the replacement for the gate above: ink_share
    is what separates a mask following walls from one following room interiors.
    0.345 for the deployed checkpoint against 0.099 for the blobby one."""
    m = _thin_wall_mask()
    blank = _white_page()                          # nothing under the mask is ink
    stats = mask_metrics(m, blank, T)
    assert stats["ink_share"] < T.min_ink_share
    assert "mask_not_on_ink" in {f.code for f in inspect(stats, {}, T).findings}


def test_a_mask_on_plain_linework_is_not_flagged_for_colour():
    ink = _white_page()
    ink[_thin_wall_mask() > 0] = (20, 20, 20)
    stats = mask_metrics(_thin_wall_mask(), ink, T)
    assert stats["ink_share"] == pytest.approx(1.0)
    assert stats["colour_share"] == 0.0


def test_an_empty_mask_is_a_failure_not_a_clean_bill():
    """A model that finds nothing is the loudest possible domain failure, and
    every ratio it would be judged on is 0/0."""
    stats = mask_metrics(np.zeros(SHAPE, np.uint8), thresholds=T)
    assert stats["mask_pixels"] == 0.0
    assert "mask_empty" in {f.code for f in inspect(stats, {}, T).findings}


# ── vectorization fidelity ────────────────────────────────────────────────────

def test_stubs_are_measured_against_their_own_thickness():
    """An absolute pixel floor would call a 40 px stub fine on a thick wall and a
    40 px run rubble on a thin one. The ratio is what carries across scales."""
    stubs = [{"endpoints": [[10 * i, 10], [10 * i, 40]], "length_px": 30, "thickness_px": 20,
              "thickness_confident": True, "is_orthogonal": True} for i in range(1, 12)]
    stats = trace_metrics(stubs, thresholds=T)
    assert stats["stub_share"] == 1.0
    assert "traces_fragmented" in {f.code for f in inspect({}, stats, T).findings}
    # The same 30 px run against a 2 px wall is a real wall, not a stub.
    thin = [dict(s, thickness_px=2) for s in stubs]
    assert trace_metrics(thin, thresholds=T)["stub_share"] == 0.0


def test_segments_that_do_not_redraw_the_mask_are_flagged():
    """The vectorizer's own numbers can look fine while it has lost the walls —
    only redrawing them against the mask catches that."""
    m = _thin_wall_mask()
    elsewhere = [{"endpoints": [[20, 20], [20, 400]], "length_px": 380, "thickness_px": 12,
                  "thickness_confident": True, "is_orthogonal": True}]
    stats = trace_metrics(elsewhere, m, T)
    assert stats["trace_iou"] < T.min_trace_iou
    assert "traces_unfaithful" in {f.code for f in inspect({}, stats, T).findings}


def test_faithful_segments_score_high_against_their_mask():
    stats = trace_metrics(_thin_wall_segments(), _thin_wall_mask(), T)
    assert stats["trace_iou"] >= T.min_trace_iou
    assert stats["mask_recall"] > 0.9


def test_unconfident_thickness_warns_but_does_not_stop_the_build():
    """Thickness falls back to a 200 mm default — worth saying, not worth blocking."""
    segs = [dict(s, thickness_confident=False) for s in _thin_wall_segments()]
    r = inspect({}, trace_metrics(segs, thresholds=T), T)
    assert r.verdict == "warn"
    assert {f.code for f in r.findings} == {"thickness_unconfident"}


def test_fragmentation_warns_where_it_used_to_stop_the_build():
    """Recalibrated against the only ground truth there is — what Revit did.
    A stub share of 0.509 built with ZERO pre-clash issues and four benign
    warnings, so failing at 0.35 was crying wolf. It also barely separates:
    0.512 best / 0.569 final-epoch / 0.735 garbage."""
    stubs = [{"endpoints": [[10 * i, 10], [10 * i, 40]], "length_px": 30,
              "thickness_px": 20, "is_orthogonal": True} for i in range(1, 12)]
    r = inspect({}, trace_metrics(stubs, thresholds=T), T)
    assert "traces_fragmented" in {f.code for f in r.findings}
    assert r.verdict == "warn", "worth knowing, not worth blocking"


def test_a_skeleton_following_blobs_rather_than_walls_fails():
    """Promoted from warn: orthogonality DOES discriminate — 0.921 for the
    deployed checkpoint, 0.658 for the one producing blobs."""
    skew = [dict(s, is_orthogonal=False) for s in _thin_wall_segments()]
    r = inspect({}, trace_metrics(skew, thresholds=T), T)
    assert "traces_not_orthogonal" in {f.code for f in r.findings}
    assert r.failed


# ── the gate's own contract ───────────────────────────────────────────────────

def test_a_metric_that_was_never_measured_is_not_reported_as_passing():
    """THE ONE THAT MATTERS for the gate. Inspecting a mask with no render gives
    no colour_share; substituting a default there is how a gate reports green on
    an input it never looked at."""
    r = inspect({"mask_fraction": 0.01, "mask_pixels": 1.0}, {}, T)
    assert r.verdict == "pass"
    assert not r.findings                          # not "colour_share ok" — unmeasured

def test_any_failure_outranks_every_warning():
    r = inspect({"mask_fraction": 1.0, "mask_pixels": 1.0},
                {"thickness_confident_share": 0.0}, T)
    assert r.failed and r.verdict == "fail"


# ── tiling: the padding colour the model was trained on ───────────────────────

def test_edge_tiles_are_padded_white_like_the_training_tiler():
    """Mutation-checked. The training tiler pads with 255; padding with zeros
    shows the model a black band it has never seen. Reachable only when a
    drawing is SMALLER than one tile — `_starts` shifts the last full-size tile
    back to `length - tile` otherwise — so this is a small-drawing fix, not the
    explanation for a bad sheet-sized run."""
    from backend.services.walls.tiling import tile_image

    img = np.full((100, 100, 3), 30, np.uint8)          # a small, dark drawing
    tiles, grid = tile_image(img, tile_size=256, overlap=32)
    t = tiles[0].image
    assert t.shape == (256, 256, 3)
    assert (t[:100, :100] == 30).all()                   # content untouched
    assert (t[100:, :] == 255).all() and (t[:, 100:] == 255).all()
    assert (tiles[0].valid_h, tiles[0].valid_w) == (100, 100)
