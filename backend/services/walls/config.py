"""Tunable hyperparameters for wall-detection inference.

Vendored from wall-detector's wall_runtime/config.py (training repo). Defaults
must match the values the checkpoint was trained/validated with — tile_size in
particular is the training tile size. `config_hash()` keys the inference cache,
so any change here correctly invalidates cached results.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass


@dataclass
class WallConfig:
    # --- tiling / inference ---
    tile_size: int = 1280       # px, square tiles fed to the UNet; must match training
    tile_overlap: int = 128     # px overlap between adjacent tiles
    infer_threshold: float = 0.95  # probability -> binary mask (raise for fewer, more confident walls)

    # --- magenta-phase suppression (see phase_filter.filter_magenta) ---
    # HSV bounds are OpenCV's (H 0-179) — calibrate per sheet family. These
    # fields join config_hash(), so toggling/retuning invalidates the cache.
    magenta_filter: bool = True
    magenta_hsv_lo: tuple[int, int, int] = (140, 40, 60)
    magenta_hsv_hi: tuple[int, int, int] = (175, 255, 255)

    # --- room-fill suppression (see phase_filter.whiten_area_fills) ---
    # DEFAULT OFF, on the measurement rather than on the theory. Pale room
    # washes appear on none of the sheets the checkpoint was trained on, so
    # whitening them looked like the obvious domain fix. Measured on job
    # d1a772db with the deployed best-F1 checkpoint it moves colour_share
    # 0.258 -> 0.252 and mask_fraction 0.027 -> 0.026, for ~30 s a job.
    #
    # The mask barely changes because the model is not firing ON the colour: it
    # fires on the fixture and furniture linework inside the rooms, which the
    # washes merely sit under. colour_share is high because most of the plan
    # area is washed — a correlation, not the cause. Worth more on a weaker
    # checkpoint (0.370 -> 0.295 on the final-epoch one), which is a reason to
    # keep it, not a reason to have it on.
    #
    # Keyed on thickness, never on hue, so phase-coloured linework (cyan =
    # existing) can never be caught by it. Joins config_hash(), so toggling or
    # retuning invalidates the cache.
    area_fill_filter: bool = False
    area_fill_min_sat: int = 40          # OpenCV S, 0-255
    area_fill_min_val: int = 150         # pale: bright enough to be a wash, not ink
    # A region needs a core deeper than half of this to be whitened. Mirrors
    # inspect.WallInspectionThresholds.max_wall_thickness_px — the same physical
    # claim ("no wall is wider than this"), and they should move together.
    area_fill_max_wall_px: float = 90.0

    # --- mask cleanup ---
    min_component_area: int = 32  # drop connected components smaller than this (px)

    # --- vectorization ---
    prune_min_length: float = 12.0        # spurs shorter than this (px) are removed
    collinear_merge_angle_deg: float = 6.0
    polyline_simplify_eps: float = 2.0    # Douglas-Peucker tolerance (px)
    # A run passes THROUGH a junction if it turns less than this; a sharper turn ends it.
    through_max_turn_deg: float = 6.0

    # --- curved wall detection (arc fitting) ---
    # When on, each traced run is fitted into straight lines AND circular arcs
    # (fitting.fit_run_segments) instead of Douglas-Peucker straightening, so a
    # curved wall survives as an arc rather than fragmenting into short chords that
    # min_segment_length_px then drops. Ported from wall_runtime; enabled once the
    # recipe/geometry_generator emit arcs (Layer 2) and the C# add-in builds
    # Arc.Create walls (Layer 3).
    fit_runs: bool = True
    arc_max_turn_deg: float = 30.0     # turns sharper than this are hard corners, not arcs
    arc_max_residual_px: float = 1.5   # max RMS fit residual (px) for Kåsa circle acceptance
    arc_min_sweep_deg: float = 25.0    # minimum total arc sweep; shorter = straight wall
    arc_max_radius_px: float = 1500.0  # larger radius approaches a straight line
    arc_min_radius_px: float = 40.0    # tighter than this is a door swing / fixture, not a curved wall
    arc_min_vertices: int = 4          # a curve turns at several vertices; a corner at one
    arc_turn_uniformity: float = 2.5   # max/median per-vertex turn; a corner concentrates the turn
    arc_vs_lines_ratio: float = 0.5    # arc RMS must beat two-line RMS by this factor
    arc_on_wall_min_frac: float = 0.4  # a fitted arc must stay on the wall over this fraction
    arc_min_sagitta_thickness_mult: float = 1.5  # arc bow must exceed this * local thickness
    # After the fixpoint, a trace whose interior vertices sit within this many px of its own
    # chord is rewritten as that chord (moves no junction). Straight walls only; arcs exempt.
    straighten_final_eps: float = 2.0

    # --- junction welding ---
    junction_weld_radius: float = 3.0

    # --- orthogonal regularization ---
    ortho_tolerance_deg: float = 12.0
    # Was 18 px (610 mm at 1:400 and 300 DPI). In wall-detector most detected vertical "grid axes" on
    # L101 are wall faces and column edges, and the 18 px snap pulled real walls onto them: recall
    # 76.2% at 0-3 px against 69.7% at 18, precision flat. 3 px absorbs rasterisation wobble only.
    ortho_snap_max_dist: float = 3.0
    ortho_classify_tol_deg: float = 1.0

    # Phantom suppression: traces measuring thinner than this are pen
    # strokes / leaders / skeleton slivers, not walls (thinnest real wall at
    # 1:100 / 300 DPI ≈ 12 px; stroke phantoms ≈ 3–5 px).
    min_thickness_px: float = 6.0
    # Parallel-duplicate suppression: a near-parallel pair whose bodies
    # interpenetrate is a duplicate only when the smaller trace is shadowed
    # over at least this fraction of its length (protects partial overlaps).
    dedup_min_shadow_frac: float = 0.6

    # Bump when the vectorize algorithm changes output for an identical
    # config — it participates in config_hash(), so cached results from the
    # old algorithm are invalidated. v2: axis-aware junction squaring;
    # v3: topology-first graph regularization (weld first, then one
    # consistency stage: chain collapse + classification + component solve);
    # v4: phantom-thickness filter + parallel-duplicate dedup in the stage;
    # v5: free-end corner closure (unjoined corner overshoots merged onto the
    # neighboring wall's end junction at the true line intersection);
    # v6: arc fitting (fit_runs) — curved runs become kind="arc" traces;
    # v7: wall-detector's vectorizer vendored under walls/runtime/ (run rejoin, bridging, mid-span
    # attach, kink rejection, grid-bounded off-plan drop). Fields shared by name with its
    # RuntimeConfig are passed through (vectorize.runtime_config); the rest use its defaults.
    vectorize_version: int = 7

    # --- thickness ---
    thickness_sample_stride: int = 3
    thickness_smooth_window: int = 5
    # EDT thickness is only trusted when the sample spread is tight; otherwise the
    # detection omits `thickness` and geometry_generator applies its 200 mm default.
    thickness_max_rel_spread: float = 0.35  # IQR / median above this -> unconfident
    min_segment_length_px: float = 20.0     # segments shorter than this are dropped

    # --- title block ---
    # Blank the sheet's title-block strip out of the stitched mask before vectorizing
    # (title_block.py). The strip is found from the sheet's own full-height rules. In
    # wall-detector, blanking it lifted held-out F1 by 1.2-2 points with recall unchanged.
    # A sheet with no detectable title block is untouched. Part of config_hash(), so turning it
    # on or off invalidates cached detections.
    suppress_title_block: bool = True

    def config_hash(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True).encode()
        return hashlib.sha256(payload).hexdigest()
