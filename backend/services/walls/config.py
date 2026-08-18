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

    # --- junction welding ---
    junction_weld_radius: float = 3.0

    # --- orthogonal regularization ---
    ortho_tolerance_deg: float = 12.0
    ortho_snap_max_dist: float = 18.0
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
    # neighboring wall's end junction at the true line intersection).
    vectorize_version: int = 5

    # --- thickness ---
    thickness_sample_stride: int = 3
    thickness_smooth_window: int = 5
    # EDT thickness is only trusted when the sample spread is tight; otherwise the
    # detection omits `thickness` and geometry_generator applies its 200 mm default.
    thickness_max_rel_spread: float = 0.35  # IQR / median above this -> unconfident
    min_segment_length_px: float = 20.0     # segments shorter than this are dropped

    def config_hash(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True).encode()
        return hashlib.sha256(payload).hexdigest()
