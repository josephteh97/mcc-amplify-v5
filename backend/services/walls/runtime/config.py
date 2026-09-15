"""Tunable hyperparameters for the runtime wall-detection pipeline.

Everything that a user might want to tune without editing code lives here, so the
same pipeline can be re-run with different settings and the settings can be recorded
alongside the output for reproducibility.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RuntimeConfig:
    # --- tiling / inference ---
    tile_size: int = 1280  # px, square tiles fed to the UNet; must match the training tile size
    tile_overlap: int = 128  # px overlap between adjacent tiles
    infer_threshold: float = 0.95  # probability threshold -> binary wall mask (raise for fewer, more confident walls)

    # --- mask cleanup ---
    min_component_area: int = 32  # drop connected components smaller than this (px)

    # --- vectorization ---
    prune_min_length: float = 12.0  # spurs shorter than this (px) are removed
    collinear_merge_angle_deg: float = 6.0  # merge consecutive segments within this angle
    # How far from straight two arms may leave a skeleton node and still be ONE run through it.
    # Separate from `collinear_merge_angle_deg`, which it used to borrow: that value also gates
    # C1 classification, bridge collinearity and corner closure, so sweeping it moved five
    # behaviours at once and no result could be attributed. Measured at the current probe
    # window, of 2590 three-arm nodes on the T3 sheet: 51% pair through at 6 deg, 70% at 15,
    # 81% at 25. Every node that fails to pair is a place a wall can be cut in two.
    through_max_turn_deg: float = 6.0
    polyline_simplify_eps: float = 2.0  # Douglas-Peucker tolerance (px) for centerlines
    # Fit each traced run into lines and arcs rather than simplifying it into vertices
    # (`vectorize/fitting.py`). Douglas-Peucker keeps whichever vertex is farthest from the
    # chord, whether or not the wall bends there, so the skeleton's jitter reaches the
    # artifact: measured on T3, runs that ARE straight walls wander a MEAN 0.32 px off their
    # own best-fit line and DP still keeps p50 2 / p90 6 vertices for them. The fit returns
    # 89% of those as exactly one straight line. `polyline_simplify_eps` is its tolerance too.
    #
    fit_runs: bool = True
    # After the fixpoint, a trace whose interior vertices all sit within this many px of its
    # own chord is rewritten as that chord. It moves no junction -- only interior vertices,
    # which no junction speaks for -- so it cannot break a graph_regularize invariant.
    straighten_final_eps: float = 2.0

    # --- junction welding ---
    junction_weld_radius: float = 3.0  # merge segment endpoints within this many px into one node

    # --- orthogonal regularization ---
    ortho_tolerance_deg: float = 12.0  # segment within this of 0/90 is "near-orthogonal"
    # Only snap a whole axis component onto a grid axis within this many px. It was 18 until
    # 2026-09-14, which is 610 mm at 1:400 and 300 dpi. On L101 most detected vertical "grid
    # axes" are wall faces or column edges, so the snap pulled real walls onto them and the solve
    # merged them away: recall 76.2% at 0-3 px against 69.7% at 18 (376 part 2: 82.6 -> 80.9),
    # with precision flat and no gain in axis exactness. 3 px absorbs rasterization wobble only.
    ortho_snap_max_dist: float = 3.0
    ortho_classify_tol_deg: float = 1.0  # post-regularization tol for the is_orthogonal flag

    # --- phantom / duplicate suppression (inside graph regularization) ---
    # Traces measuring thinner than this are pen strokes / leaders / skeleton slivers,
    # not walls (thinnest real wall at 1:100 / 300 DPI ≈ 12 px; stroke phantoms ≈ 3–5 px).
    min_thickness_px: float = 6.0
    # A near-parallel pair whose bodies interpenetrate is a duplicate only when the
    # smaller trace is shadowed over at least this fraction of its length.
    dedup_min_shadow_frac: float = 0.6
    min_segment_length_px: float = 20.0  # traces shorter than this are dropped in-loop
    # `_reject_kinks` drops the SHORTER member of a 6-30 degree bend. This is the floor under
    # that: the member is only dropped when it is shorter than this multiple of ITS OWN
    # measured thickness. Without it the pass has no length threshold at all and will delete
    # an 800 px wall that happens to be the shorter of two -- its own docstring measured the
    # population it was designed for (shorter member median 23 px, 104 of 106 under 60 px)
    # but never enforced it.
    #
    # A ratio, because an absolute number cannot express this. Length over local thickness:
    # hand labels 3.8-6.4 (CLAUDE.md), model-mask spurs 4.17 on thin partitions and 0.85 on
    # core walls, and this pass's own population sits near 5. 4.0 is below the hand-label
    # floor, so nothing the labels would call a wall is deleted.
    kink_max_stub_thickness_mult: float = 4.0

    # --- anchors and direction preservation (cases C4, T2) ---
    # A junction whose members already meet at 90deg within this tolerance is an ANCHOR: the
    # solve asserted that squareness, and nothing may move it afterwards. Strictly below
    # ortho_classify_tol_deg so an anchor is always a recorded orthogonal. The solve emits
    # exact 0/90, so real anchors read 0.0deg off square -- this is "already exact", not a band.
    anchor_square_tol_deg: float = 0.5
    # A grid snap may translate a run but never rotate it. A component snap moves one
    # coordinate of its member junctions; a trace with only ONE end in that component is
    # rotated by it. Above this the snap is refused for that component. Also below
    # ortho_classify_tol_deg, so a snap can never flip the is_orthogonal flag. Self-scaling:
    # the permitted displacement is L*tan(0.5deg) = L/114.6, so a 2000 px diagonal tolerates
    # 17 px and a 500 px one tolerates 4.4 px.
    snap_max_rotation_deg: float = 0.5

    # --- thickness compatibility (case T3): is this one wall, or two meeting? ---
    # Two runs may only be joined when min(thickness)/max(thickness) >= this. A 100 mm
    # partition running into a 300 mm structural wall is two walls, and joining them moves
    # a connection point that belongs to neither. Measured on L101's 931 two-arm junctions:
    # ratio p25 = 0.61, p50 = 0.78, so 0.6 flags the bottom quartile (218, 23%) as steps.
    # See vectorize/compat.py for why there is no absolute-slack companion knob.
    join_thickness_ratio: float = 0.6

    # --- curved wall detection ---
    # Per-vertex turn band for arc-candidate chains: lower bound is collinear_merge_angle_deg
    # (turns below that are straight walls), upper bound is arc_max_turn_deg.
    # Per-vertex turn on a true arc is about sqrt(8*eps/R); at 45 deg that implies R ~ 26 px,
    # which is not a wall. 30 deg implies ~58 px and is still generous. This also moves case
    # C3's corner boundary with it: turns of 30-45 deg become corners rather than arc
    # candidates (18 junctions on L101, C3 621 -> 639, C4 91 -> 74).
    arc_max_turn_deg: float = 30.0    # turns sharper than this are hard corners, not arcs
    arc_max_residual_px: float = 1.5  # max RMS fit residual (px) for Kåsa acceptance
    arc_min_sweep_deg: float = 25.0   # minimum total arc sweep; shorter = straight wall
    arc_max_radius_px: float = 1500.0 # larger radius approaches a straight line
    # A curve turns at several vertices; two straight walls meeting turn at exactly one.
    # 4 vertices = 3 chain members, which is find_arc_chains' own minimum, so this is a floor
    # rather than a filter. It was tried at 5 (derived from 1 + sweep*R/sqrt(8*R*eps) = 5.2 at
    # the gate's extremes) and that rejected 4 candidates on L101 including a REAL rounded
    # corner at r=144 -- while arc_vs_lines_ratio, the test that actually encodes "two
    # straight walls are not a curve", rejected nothing. A proxy should not out-vote the
    # real test: discrimination belongs to the two-line ratio and the uniformity check.
    arc_min_vertices: int = 4
    # max/median of the per-vertex turns. Douglas-Peucker spacing on a real arc varies about
    # 1.5-2x; a corner wearing an arc's clothes concentrates 3x or more into one turn.
    arc_turn_uniformity: float = 2.5
    # The circle must BEAT a two-straight-segments fit of the same points by this factor.
    # Two segments have 4 free parameters to a circle's 3, so on straight data they always
    # fit at least as well — the circle has to halve the residual to win. Dimensionless, so
    # unlike arc_max_residual_px it holds at any run length. See arcs.fit_two_lines.
    arc_vs_lines_ratio: float = 0.5
    # A fitted arc must STAY ON THE WALL. Thickness measured along the fitted arc, as a
    # fraction of the chain members' own thickness. Two straight walls meeting at a shallow
    # dog-leg pass every geometric gate — the circle fits their vertices and with few
    # vertices the two-line hypothesis cannot even be evaluated — but the arc then bows off
    # the corner into empty space. Measured on L101: the two genuine curves score 0.80 and
    # 0.63, the false one scores 0.00 (no wall under it at all for a tenth of its length).
    arc_on_wall_min_frac: float = 0.4
    # A curve must bow further off its own chord than the wall is thick. The sagitta of a
    # fitted arc is r*(1-cos(sweep/2)); when that is smaller than the wall's thickness the
    # "curve" fits entirely inside the wall body, which is exactly what a straight wall drawn
    # with a wobble looks like and what a skeleton drifting across one produces. Measured: the
    # 90 deg fixture (r=200, sweep=90, thickness=8) bows 59 px, 7.3x its thickness; the one
    # false arc L101 produced after every other gate (r=186, sweep=34) bows 8 px against a
    # 12 px wall, 0.68x. Nothing real sits between them.
    arc_min_sagitta_thickness_mult: float = 1.5

    # --- off-plan rejection (case E4) ---
    # A wall outside the structural grid system is a legend, a key plan, a north arrow or a
    # title block, not part of the building. The gridded area grown by this many median bays
    # on every side is the plan; a run with neither endpoint inside it is dropped.
    # One bay is generous on purpose — canopies, balconies and external walls do sit outside
    # the outermost grid line, and a tight box would delete them to tidy up a plot.
    off_plan_margin_bays: float = 1.0
    # An outermost grid line standing more than this many bays clear of the rest is not part
    # of the grid — it is a title-block rule or a legend border that passed the chain-dash
    # gate. 3.0 and 4.0 trim identically on all three cached sheets (the one real case stands
    # 5.7 bays clear), so the threshold is not delicate; 4.0 is the more conservative of the
    # two. See grid/plan_bounds.py:_trim_isolated.
    off_plan_outlier_bays: float = 4.0
    # Minimum grid_detector.grid_trust before ANY run may be dropped for being off-plan.
    # An untrusted grid drops nothing; grid_trust returns 0.0 when its line-count or span
    # conditions fail, so this floor is what turns that 0.0 into "keep everything".
    # Also gates the grid SNAP in graph_regularize: below this the grid is not snapped to at all.
    grid_trust_cull_floor: float = 0.60
    # Read on real sheets before being switched on, per the rollout above: L101 219 of 10,717
    # runs (1.55% of traced length), L501 184 of 8,742 (1.40%), both a median 1.8k px outside
    # the box, and the four closest calls on L101 inspected at full resolution — a landscape
    # polygon below the plan and margin annotation beside the grid bubbles. No building wall
    # is touched on either sheet. An untrusted grid still drops nothing, which is the property
    # that matters when this meets a sheet neither of those resembles.
    reject_off_plan: bool = True
    # Blank the sheet's title-block strip out of the stitched mask before vectorizing
    # (grid/title_block.py). The strip is found from the sheet's own full-height rules, not learnt,
    # and blanking it lifted held-out F1 by 1.2-2 points on every checkpoint with recall unchanged
    # (rect21 0.875 -> 0.887, worklog §30). A sheet with no detectable title block is untouched.
    suppress_title_block: bool = True

    # --- closing gaps between facing free ends (case E2) ---
    # A run's far end must lie inside the near run's own BODY to be the same wall: more than
    # half a thickness off its centerline and the two are parallel walls across a corridor,
    # not one wall with a hole. Measured on L101's 670 facing collinear free-end pairs, the
    # ones whose mask is continuous — i.e. known to be one wall — sit at p90 = 0.38 and
    # p95 = 0.86, so half a thickness keeps 9 in 10 of the provably-correct rejoins.
    bridge_max_lateral_frac: float = 0.5
    # The gap must be EXPLAINED, not merely have something in it: mask plus door coverage,
    # measured along the gap. This is what stops one small door bridging a whole room. On
    # L101 the mask-broken pairs cover a median 39% of their gap, so a quarter uncovered is
    # well clear of them while leaving room for a detector box that undershoots an opening.
    bridge_max_uncovered_frac: float = 0.25
    # ... and an absolute cap, so a long gap cannot pass on fraction alone. At 1:100 / 300
    # dpi (1 px ~ 8.5 mm) 40 px is about 340 mm — under half a door leaf, so no bridge can
    # invent more than a third of a metre of wall nobody has evidence for.
    bridge_max_uncovered_px: float = 40.0
    # Ceiling on a gap bridged over something that is NOT wall (tiers 2 and 3 only). A 900 mm
    # door leaf in the thinnest wall we detect (100 mm, about 12 px here) is 9x its thickness;
    # 12x leaves room for the frame and for detector slack, and refuses an opening wider than
    # any leaf. Tier 1 is deliberately exempt: a continuous mask means the wall is really
    # there and rejoining it invents nothing, however long the tracer's dropout was.
    bridge_max_gap_thickness_mult: float = 12.0
    # How far from a free end to look for a partner, in multiples of the run's thickness.
    # This is also tier 1's only length limit: at the ~12 px walls on these sheets it reaches
    # 480 px, past the 400 px window in which every facing free-end pair on L101 lives, so a
    # wall the tracer dropped is rejoined however long the dropout was. It exists to bound
    # the search, not to judge the wall.
    bridge_search_thickness_mult: float = 40.0
    # Tier 3, door-frame jambs, for sheets with no door model: a short run perpendicular to
    # the wall, close to a free end, of compatible thickness. Kept deliberately tight — on
    # L101 these settings find jambs at both ends of 10 mask-broken pairs, while loosening
    # them to 2.5x / 6x / 30 deg finds 45 and starts collecting furniture and stair treads.
    jamb_search_thickness_mult: float = 1.5  # how far from the free end to look
    jamb_max_length_mult: float = 4.0  # a frame stub, not a wall
    jamb_perp_tol_deg: float = 25.0  # off perpendicular to the wall
    # Tier 4, the structural tier: the geometry IS the evidence. Tiers 1-3 each need something
    # outside the two ends — a continuous mask, a door box, a pair of jambs — and on a sheet
    # with no door model the commonest break has none of them. Measured on L101: of 271 bridge
    # candidates exactly ONE was bridged, because tier 1 wants `mask_hits == n` and the real
    # gaps are 17% covered (p50), so it is structurally unable to fire on a wall broken across
    # a doorway. The pairs it refuses sit at p50 0.0 deg collinearity and 5.2x thickness of
    # gap: two perfectly collinear, facing, thickness-compatible free ends, each inside the
    # other's body. That is one wall with a hole in it, and nothing else is shaped like it.
    #
    # The collinearity bound is held to a third of `collinear_merge_angle_deg`, because that
    # is the discriminating condition: the pairs this tier is for sit at p50 0.0 deg, and two
    # walls that merely happen to point at each other do not. The gap ceiling is the same 12x
    # as tiers 2 and 3 — a wall closes THROUGH a doorway and records the span, which is the
    # architecture's own rule, so tier 4 has no reason to stop short of a door leaf. Swept on
    # L101: 6x closes 38 breaks, 9x closes 50, 12x closes 63 and takes free ends from 663 to
    # 586 while recall against the labelled tiles rises 76.6% -> 77.2%.
    #
    # Tier 4 records the opening span like tiers 2 and 3, and unlike tier 1 it is NOT exempt
    # from the gap ceiling — it invents wall, so it pays.
    tier4_max_collinear_deg: float = 2.0
    tier4_max_gap_thickness_mult: float = 12.0

    # --- thickness ---
    thickness_sample_stride: int = 3  # sample EDT every N px along a centerline
    thickness_smooth_window: int = 5  # median-smoothing window over samples (odd)

    # --- model input normalization ---
    # Which normalization TRAINING uses; export_checkpoint stamps it into the checkpoint.
    # INFERENCE NEVER READS THIS -- load_segmenter takes the scheme off the checkpoint, so an
    # old /255 model keeps running correctly no matter what this says. The numeric mean/std are
    # NOT tunables and live in segmentation/preprocess.py; changing them needs a NEW scheme
    # name, or every already-exported checkpoint silently changes meaning.
    train_norm_scheme: str = "imagenet"

    # --- provenance ---
    model_checkpoint_id: str = "untrained"
