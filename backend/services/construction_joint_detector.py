"""
Construction Joint Detector — locate construction/expansion/contraction joints
across enlarged BIM plans and stitch each into a polyline on the overall (-00)
floor plan in millimetres.

Pipeline (per joint, per enlarged page):
1. Find joint-name text labels via regex over the page's vector text spans.
2. Pixel-based Hough on the rendered crop around each label → chain of leader
   segments outward from the bbox to the arrowhead tip.
3. From the arrowhead tip, seed a local-PCA "walker" that traces the coloured
   dashed joint line through L/Z/U corners with long-jump fallback across
   columns and page-edge artefacts.
4. Cross-page extension: when the walker hits a page boundary, map the endpoint
   into every other enlarged page (via grid offsets) and continue the walk
   there until the line truly terminates.
5. Stitch source polyline + per-endpoint extensions in -00 mm; dedup joints
   whose polylines overlap within JOINT_DEDUP_TOL_MM.

OCR-free port: production uses vector text spans (PyMuPDF) for label
detection — no Tesseract dependency. The leader-tracing and walker stages
operate on the rendered raster, which is already produced by
`extract_enlarged` and carried on `EnlargedExtractionResult`.
"""
from __future__ import annotations

import asyncio
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal

import cv2
import numpy as np
from loguru import logger

# pytesseract gates OCR fallback. Import is best-effort so the module still
# loads on systems without tesseract installed — the fallback just no-ops.
try:
    import pytesseract
    _PYTESSERACT_OK: bool = True
except ImportError:
    pytesseract = None  # type: ignore[assignment]
    _PYTESSERACT_OK = False

# Sparse-text page-segmentation mode WITH orientation/script detection
# (PSM 12) + English only. Required because consultant PDFs often store
# the page rotated 90° from its display orientation, so the rendered raster
# has text sideways — PSM 11 (no OSD) returns zero matches in that case.
# PSM 12 lets Tesseract auto-rotate internally while still reporting bboxes
# in the input image's coordinate space (verified). Needs osd.traineddata,
# which the standard tesseract-ocr package installs.
_OCR_CONFIG: str = "--psm 12 -l eng"

from backend.services.columns.cross_page_mapper import compute_page_offset
from backend.services.enlarged_plan_extractor import EnlargedExtractionResult
from backend.services.grid_detector import GridDetector
from backend.services.intelligence.grid_coords import (
    interp_sorted,
    page_xy_grids_mm,
)

# ── Constants ──────────────────────────────────────────────────────────────

JOINT_NAME_RE = re.compile(
    r"(?:CONSTRUCTION|EXPANSION|CONTRACTION|DEMARCATION)\s+JOINT",
    re.IGNORECASE,
)

# Label finder
LABEL_LINE_Y_TOL_PT = 2.0   # text spans within this y-band share one line

# Leader chain (raster Hough)
INK_THRESHOLD            = 200    # 0-255; pixels darker than this count as ink
HOUGH_VOTE_THRESHOLD     = 30
HOUGH_MIN_LINE_LENGTH_PX = 20
HOUGH_MAX_LINE_GAP_PX    = 8
CHAIN_CROP_MARGIN_PT     = 400.0
CHAIN_CONNECT_TOL_PX     = 60
CHAIN_MAX_STEPS          = 20
CHAIN_MAX_BEND_DEG       = 50.0
CHAIN_BEND_PENALTY       = 1.5
ARROWHEAD_TRIGGER_LEN_PX = 50     # short final stub after ≥2 chain segs ⇒ arrowhead, stop

# Dashline walker (local-PCA with corner snap + long jump)
DASHLINE_SEARCH_RADIUS_PX     = 400
DASHLINE_SATURATION_MIN       = 40     # min |max-min| RGB to count as coloured
DASHLINE_MIN_PIXELS           = 30
DASHLINE_MIN_EXTENT_PX        = 100
DASHLINE_WALK_STEP_PX         = 40
DASHLINE_WALK_WINDOW_PX       = 60
DASHLINE_WALK_MAX_STEPS       = 600    # bumped for long joints
DASHLINE_WALK_MIN_LOCAL_PTS   = 5
DASHLINE_CORNER_ANGLE_DEG     = 20.0
DASHLINE_CORNER_ASPECT_MAX    = 0.20   # eigval[0]/eigval[1]: blob-ish ⇒ corner zone
DASHLINE_MAX_CORNERS_PER_WALK = 8      # follow L/Z/U turns until pixels run out
DASHLINE_CORNER_COOLDOWN      = 2      # steps before re-checking for next corner
DASHLINE_LONG_JUMP_PX                = 500    # ~1 grid bay at 300 DPI, 1:200
DASHLINE_LONG_JUMP_BAYS              = 4
DASHLINE_LONG_JUMP_MAX_TOTAL         = 30
DASHLINE_LONG_JUMP_MAX_DEVIATION_DEG = 30.0

# Vector-path joint detector — direct alternative to the raster walker.
# Consultants typically draw construction joints as a chain of short
# coloured line segments (one per dash) instead of using a PDF dash
# pattern. Filter by stroke colour (non-grey) + per-segment length, then
# cluster colinear segments into polylines. Works without labels/leaders.
PATH_DASH_NON_GREY_MIN     = 0.20    # max(R,G,B) − min(R,G,B) ≥ this ⇒ coloured
PATH_DASH_MAX_LENGTH_PT    = 20.0    # individual dash length cap
PATH_DASH_AXIS_TOLERANCE_PT = 1.0    # how-aligned a cluster's axis coord must stay
PATH_DASH_MIN_SEGMENTS     = 3       # at least this many dashes to count as a line

# Fallback label when the path-based detector finds a joint but the page has
# no text label (the legend entry that names a joint sometimes only appears
# on one of several enlarged pages — others get the default).
DEFAULT_JOINT_LABEL: str = "Construction Joint"

# A polyline is just a sequence of (x, y) points; aliased for the joint-
# detector's internal helpers so the nested types don't repeat verbatim.
_Polyline = list[tuple[float, float]]

# Cross-page extension
EXTENSION_INNER_MARGIN_PT = 20    # mapped point must land this far inside neighbour
EXTENSION_MAX_HOPS        = 6

# Stitch + dedup
JOINT_DEDUP_TOL_MM = 200.0
# Minimum joint length. Short stub polylines (e.g. 2-pt corner fragments of
# a few metres) are mostly stray vector-path noise — they're geometrically
# closer to nearby columns than the real long joint spine and cause the
# column-pair-policy attachment to pick the wrong tangent direction.
JOINT_MIN_TOTAL_MM = 5000.0


# ── Public output ─────────────────────────────────────────────────────────

@dataclass
class ConstructionJoint:
    """A construction joint stitched onto the -00 overall plan in millimetres
    (image-y-down convention, same as `pixel_to_world` output)."""
    label_text:   str                          # "Expansion Joint" / "Construction Joint" / …
    polyline_mm:  list[tuple[float, float]]    # in -00 mm coords
    total_mm:     float
    source_pages: list[str] = field(default_factory=list)


# ── Helpers: label finder (vector text → regex) ───────────────────────────

def _find_joint_labels(
    vector_data:    dict,
    pdf_to_imgpx_x: float,
    pdf_to_imgpx_y: float,
) -> list[dict]:
    """Group text spans by same-line y-band, regex-match JOINT_NAME_RE, and
    return per-label info with bbox in PDF points + image pixels."""
    spans = [
        s for s in (vector_data.get("text") or [])
        if (s.get("text") or "").strip() and s.get("bbox")
    ]
    spans.sort(key=lambda s: (s["bbox"][1], s["bbox"][0]))   # (y, x)

    lines: list[dict] = []
    for s in spans:
        y_mid = (s["bbox"][1] + s["bbox"][3]) / 2
        if lines and abs(y_mid - lines[-1]["y_mid"]) <= LABEL_LINE_Y_TOL_PT:
            lines[-1]["spans"].append(s)
        else:
            lines.append({"y_mid": y_mid, "spans": [s]})

    out: list[dict] = []
    for line in lines:
        joined = " ".join(s["text"] for s in line["spans"])
        m = JOINT_NAME_RE.search(joined)
        if not m:
            continue
        # Find which spans cover the matched substring (spans are joined with
        # one space; cumulative end-indices let us pick the right ones).
        ends, pos = [], 0
        for s in line["spans"]:
            pos += len(s["text"]) + 1
            ends.append(pos - 1)
        match_spans = [
            s for s, end in zip(line["spans"], ends)
            if (end - len(s["text"]) - 1) < m.end() and end > m.start()
        ]
        if not match_spans:
            continue
        l_pt = min(s["bbox"][0] for s in match_spans)
        t_pt = min(s["bbox"][1] for s in match_spans)
        r_pt = max(s["bbox"][2] for s in match_spans)
        b_pt = max(s["bbox"][3] for s in match_spans)
        out.append({
            "text":    m.group(0),
            "bbox_pt": (l_pt, t_pt, r_pt, b_pt),
            "bbox_px": (
                l_pt * pdf_to_imgpx_x, t_pt * pdf_to_imgpx_y,
                r_pt * pdf_to_imgpx_x, b_pt * pdf_to_imgpx_y,
            ),
        })
    if not out:
        # Diagnostic — when the vector-text path matches nothing, dump
        # near-miss samples at DEBUG for triage. No WARNING here: the OCR
        # fallback may still rescue the page; the caller logs WARNING only
        # if BOTH paths return zero.
        keywords = ("joint", "construction", "expansion", "contraction",
                    "demarcation", " jt", "jt.")
        line_hits = [
            l for l in (" ".join(s["text"] for s in line["spans"])
                        for line in lines)
            if any(k in l.lower() for k in keywords)
        ]
        span_hits = [
            (s.get("text") or "").strip() for s in spans
            if any(k in (s.get("text") or "").lower() for k in keywords)
        ]
        logger.debug(
            f"_find_joint_labels (vector): 0 matches "
            f"(spans={len(spans)}, lines={len(lines)}, "
            f"line-keyword-hits={len(line_hits)}, "
            f"per-span-keyword-hits={len(span_hits)}); "
            f"line-samples={line_hits[:10]}; span-samples={span_hits[:20]}"
        )
    return out


def _find_joint_labels_ocr(
    image:          np.ndarray,
    pdf_to_imgpx_x: float,
    pdf_to_imgpx_y: float,
) -> list[dict]:
    """OCR-based fallback for joint label detection. Real consultant drawings
    embed the joint text inside PDF Form XObjects, so PyMuPDF's `get_text()`
    returns nothing for them. Tesseract on the rendered raster recovers the
    labels at the cost of one image pass per page.

    Returns the same label-dict shape as `_find_joint_labels`: each entry has
    `text`, `bbox_pt` (PDF points), `bbox_px` (image pixels).
    """
    if not _PYTESSERACT_OK:
        logger.warning(
            "_find_joint_labels_ocr: pytesseract not installed — install "
            "the python wrapper (pip install pytesseract) and the tesseract "
            "binary (apt install tesseract-ocr / brew install tesseract / "
            "equivalent) to enable joint-label OCR fallback"
        )
        return []
    gray = (cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.ndim == 3
            else image.astype(np.uint8))
    data = pytesseract.image_to_data(
        gray, config=_OCR_CONFIG, output_type=pytesseract.Output.DICT,
    )

    # Group OCR words by (block, paragraph, line) so multi-word labels like
    # "EXPANSION JOINT" reassemble; tesseract's own line clustering handles
    # the small y-offsets and font kerning that defeat the vector-text
    # y-band approach.
    lines_by_key: dict[tuple[int, int, int], list[dict]] = defaultdict(list)
    for i, txt in enumerate(data["text"]):
        if not txt.strip():
            continue
        k = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines_by_key[k].append({
            "text":   txt,
            "left":   int(data["left"][i]),
            "top":    int(data["top"][i]),
            "right":  int(data["left"][i]) + int(data["width"][i]),
            "bottom": int(data["top"][i])  + int(data["height"][i]),
        })

    out: list[dict] = []
    for words in lines_by_key.values():
        joined = " ".join(w["text"] for w in words)
        m = JOINT_NAME_RE.search(joined)
        if not m:
            continue
        # Use the line's full bbox in pixels; convert to PDF points via the
        # inverse of the render scale used by the caller.
        l_px = min(w["left"]   for w in words)
        t_px = min(w["top"]    for w in words)
        r_px = max(w["right"]  for w in words)
        b_px = max(w["bottom"] for w in words)
        out.append({
            "text":    m.group(0),
            "bbox_pt": (
                l_px / pdf_to_imgpx_x, t_px / pdf_to_imgpx_y,
                r_px / pdf_to_imgpx_x, b_px / pdf_to_imgpx_y,
            ),
            "bbox_px": (float(l_px), float(t_px), float(r_px), float(b_px)),
        })
    logger.info(
        f"_find_joint_labels_ocr: {len(out)} label(s) via tesseract"
    )
    return out


# ── Helpers: leader-chain (Hough on rendered crop) ────────────────────────

def _hough_lines_color_invariant(
    crop_rgb:      np.ndarray,
    mask_rect_px:  tuple[int, int, int, int] | None = None,
) -> list[tuple[int, int, int, int]]:
    """`crop.min(axis=2)` gives ink for any colour; coloured strokes are dark
    in at least one channel. Mask out the OCR text rectangle to avoid letter
    strokes polluting the Hough vote."""
    if crop_rgb.ndim == 3:
        ink = crop_rgb.min(axis=2).astype(np.uint8)
    else:
        ink = crop_rgb.astype(np.uint8).copy()
    if mask_rect_px is not None:
        ml, mt, mr, mb = mask_rect_px
        ml = max(0, ml); mt = max(0, mt)
        mr = min(ink.shape[1], mr); mb = min(ink.shape[0], mb)
        if mr > ml and mb > mt:
            ink[mt:mb, ml:mr] = 255
    binary = (ink < INK_THRESHOLD).astype(np.uint8) * 255
    lines = cv2.HoughLinesP(
        binary, rho=1, theta=np.pi / 180,
        threshold=HOUGH_VOTE_THRESHOLD,
        minLineLength=HOUGH_MIN_LINE_LENGTH_PX,
        maxLineGap=HOUGH_MAX_LINE_GAP_PX,
    )
    return [] if lines is None else [tuple(int(v) for v in ln[0]) for ln in lines]


def _line_intersection(
    p1: tuple[float, float], p2: tuple[float, float],
    p3: tuple[float, float], p4: tuple[float, float],
) -> tuple[float, float] | None:
    (x1, y1), (x2, y2) = p1, p2
    (x3, y3), (x4, y4) = p3, p4
    denom = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(denom) < 1e-6:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / denom
    return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))


def _chain_leader(
    all_segs_px: list[tuple[int, int, int, int]],
    start_x: float, start_y: float,
    bbox_cx: float, bbox_cy: float,
) -> list[tuple[int, int, int, int]]:
    chain: list[tuple[int, int, int, int]] = []
    visited: set[tuple[int, int, int, int]] = set()
    fx, fy = start_x, start_y
    frontier_dist = math.hypot(fx - bbox_cx, fy - bbox_cy)
    prev_udx, prev_udy = None, None
    for _ in range(CHAIN_MAX_STEPS):
        best = None
        best_score = float("inf")
        for sg in all_segs_px:
            x1, y1, x2, y2 = sg
            key = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
            if key in visited:
                continue
            d1 = math.hypot(x1 - fx, y1 - fy)
            d2 = math.hypot(x2 - fx, y2 - fy)
            if d1 <= d2:
                near_d, near_xy, far_xy = d1, (x1, y1), (x2, y2)
            else:
                near_d, near_xy, far_xy = d2, (x2, y2), (x1, y1)
            if near_d > CHAIN_CONNECT_TOL_PX:
                continue
            far_dist = math.hypot(far_xy[0] - bbox_cx, far_xy[1] - bbox_cy)
            if far_dist <= frontier_dist:
                continue
            seg_dx = far_xy[0] - near_xy[0]
            seg_dy = far_xy[1] - near_xy[1]
            seg_len = math.hypot(seg_dx, seg_dy)
            if seg_len == 0:
                continue
            udx, udy = seg_dx / seg_len, seg_dy / seg_len
            if prev_udx is not None:
                cos_bend = max(-1.0, min(1.0, prev_udx * udx + prev_udy * udy))
                bend_deg = math.degrees(math.acos(cos_bend))
                if bend_deg > CHAIN_MAX_BEND_DEG:
                    continue
                score = near_d + bend_deg * CHAIN_BEND_PENALTY
            else:
                score = near_d
            if score < best_score:
                best = (*near_xy, *far_xy, far_dist, udx, udy, seg_len)
                best_score = score
        if best is None:
            break
        nx, ny, fx_new, fy_new, far_dist, udx, udy, seg_len = best
        # Arrowhead-stop: short stub after ≥2 chain segs is the arrowhead.
        if len(chain) >= 2 and seg_len < ARROWHEAD_TRIGGER_LEN_PX:
            break
        chain.append((nx, ny, fx_new, fy_new))
        visited.add((min(nx, fx_new), min(ny, fy_new),
                     max(nx, fx_new), max(ny, fy_new)))
        fx, fy = fx_new, fy_new
        frontier_dist = far_dist
        prev_udx, prev_udy = udx, udy
    return chain


def _build_chain_path(
    chain: list[tuple[int, int, int, int]],
) -> list[tuple[float, float]]:
    """Convert chain of (near, far) segs into a single polyline by snapping
    consecutive segments at their line intersection (instead of duplicated
    endpoints) so the path stays smooth."""
    path: list[tuple[float, float]] = [(chain[0][0], chain[0][1])]
    for i in range(len(chain) - 1):
        p1 = (chain[i][0],   chain[i][1])
        p2 = (chain[i][2],   chain[i][3])
        p3 = (chain[i + 1][0], chain[i + 1][1])
        p4 = (chain[i + 1][2], chain[i + 1][3])
        inter = _line_intersection(p1, p2, p3, p4)
        path.append(inter if inter is not None else p2)
    path.append((chain[-1][2], chain[-1][3]))
    return path


def _trace_arrow_tip_for_label(
    plan_image: np.ndarray,
    label:      dict,
    sx:         float,
    sy:         float,
) -> tuple[int, int] | None:
    """Pixel-based leader chain → arrow tip in image pixel coords. None if
    no chain was found."""
    bl_px, bt_px, br_px, bb_px = label["bbox_px"]
    bbox_cx = (bl_px + br_px) / 2
    bbox_cy = (bt_px + bb_px) / 2

    margin_px_x = int(CHAIN_CROP_MARGIN_PT * sx)
    margin_px_y = int(CHAIN_CROP_MARGIN_PT * sy)
    H, W = plan_image.shape[:2]
    cx0 = max(0, int(bl_px) - margin_px_x)
    cy0 = max(0, int(bt_px) - margin_px_y)
    cx1 = min(W, int(br_px) + margin_px_x)
    cy1 = min(H, int(bb_px) + margin_px_y)
    crop = plan_image[cy0:cy1, cx0:cx1]
    mask_rect = (
        int(bl_px) - cx0, int(bt_px) - cy0,
        int(br_px) - cx0, int(bb_px) - cy0,
    )
    local_segs = _hough_lines_color_invariant(crop, mask_rect_px=mask_rect)
    all_segs_px = [
        (x1 + cx0, y1 + cy0, x2 + cx0, y2 + cy0) for x1, y1, x2, y2 in local_segs
    ]

    edge_starts = [
        (br_px,           (bt_px + bb_px) / 2),
        (bl_px,           (bt_px + bb_px) / 2),
        ((bl_px + br_px) / 2, bt_px),
        ((bl_px + br_px) / 2, bb_px),
    ]
    best_chain: list = []
    for sx0_px, sy0_px in edge_starts:
        chain = _chain_leader(all_segs_px, sx0_px, sy0_px, bbox_cx, bbox_cy)
        if len(chain) > len(best_chain):
            best_chain = chain
    if not best_chain:
        return None
    path = _build_chain_path(best_chain)
    tip_x, tip_y = path[-1]
    return int(tip_x), int(tip_y)


# ── Helpers: dashline walker ──────────────────────────────────────────────

def _pca_line_fit(pts: np.ndarray) -> tuple[np.ndarray, np.ndarray, float]:
    """`aspect = smaller / larger eigenvalue` — near 0 for clean lines, near 1
    for blobs / corner zones where pixels distribute along two axes."""
    centroid = pts.mean(axis=0)
    centered = pts - centroid
    cov = (centered.T @ centered) / len(centered)
    eigvals, eigvecs = np.linalg.eigh(cov)
    direction = eigvecs[:, -1]
    aspect = float(eigvals[0] / max(eigvals[1], 1e-9))
    return centroid, direction, aspect


def _coloured_pts_in_bbox(
    plan: np.ndarray, bx0: int, by0: int, bx1: int, by1: int, sat_min: int,
) -> np.ndarray:
    crop = plan[by0:by1, bx0:bx1].astype(int)
    sat = crop.max(axis=2) - crop.min(axis=2)
    ys, xs = np.where(sat >= sat_min)
    return np.column_stack([xs + bx0, ys + by0]).astype(float)


def _local_pca_at(
    plan: np.ndarray, probe_x: float, probe_y: float,
) -> tuple[np.ndarray, np.ndarray, float] | None:
    H, W = plan.shape[:2]
    w = DASHLINE_WALK_WINDOW_PX
    x0 = max(0, int(probe_x - w)); x1 = min(W, int(probe_x + w))
    y0 = max(0, int(probe_y - w)); y1 = min(H, int(probe_y + w))
    pts = _coloured_pts_in_bbox(plan, x0, y0, x1, y1, DASHLINE_SATURATION_MIN)
    if len(pts) < DASHLINE_WALK_MIN_LOCAL_PTS:
        return None
    d = np.hypot(pts[:, 0] - probe_x, pts[:, 1] - probe_y)
    pts = pts[d <= w]
    if len(pts) < DASHLINE_WALK_MIN_LOCAL_PTS:
        return None
    return _pca_line_fit(pts)


def _walk_dashline(
    plan: np.ndarray, start_x: float, start_y: float,
    hint_dir: tuple[float, float] | np.ndarray,
) -> list[tuple[float, float]]:
    """Walk along a coloured dashline. Standard probe is step*0.7 ahead;
    on miss, retry at 1..LONG_JUMP_BAYS bay-widths ahead — handles dashes
    obscured by columns and page-edge artefacts. Corner detection on angle
    change OR PCA aspect (blob-ish ⇒ corner zone), snapping outgoing
    direction to perpendicular and probing from the corner-zone centroid."""
    cur_pt = np.array([float(start_x), float(start_y)])
    cur_dir = np.asarray(hint_dir, dtype=float)
    cur_dir = cur_dir / np.linalg.norm(cur_dir)
    path: list[tuple[float, float]] = [(float(cur_pt[0]), float(cur_pt[1]))]
    step = DASHLINE_WALK_STEP_PX
    n_corners = 0
    cooldown = 0
    n_long_jumps = 0
    for _ in range(DASHLINE_WALK_MAX_STEPS):
        probe = cur_pt + (step * 0.7) * cur_dir
        res = _local_pca_at(plan, probe[0], probe[1])
        if res is None and n_long_jumps < DASHLINE_LONG_JUMP_MAX_TOTAL:
            for bay_mult in range(1, DASHLINE_LONG_JUMP_BAYS + 1):
                jump_probe = cur_pt + (bay_mult * DASHLINE_LONG_JUMP_PX) * cur_dir
                res_try = _local_pca_at(plan, jump_probe[0], jump_probe[1])
                if res_try is None:
                    continue
                centroid_j, dir_check, _ = res_try
                if float(dir_check @ cur_dir) < 0:
                    dir_check = -dir_check
                cos_c = float(np.clip(dir_check @ cur_dir, -1.0, 1.0))
                if math.degrees(math.acos(cos_c)) > DASHLINE_LONG_JUMP_MAX_DEVIATION_DEG:
                    continue
                delta = jump_probe - centroid_j
                along = float(delta @ dir_check)
                cur_pt = centroid_j + along * dir_check
                path.append((float(cur_pt[0]), float(cur_pt[1])))
                res = res_try
                n_long_jumps += 1
                cooldown = 0
                break
        if res is None:
            break
        centroid, new_dir, aspect = res
        if float(new_dir @ cur_dir) < 0:
            new_dir = -new_dir
        cos_change = float(np.clip(new_dir @ cur_dir, -1.0, 1.0))
        angle_change_deg = math.degrees(math.acos(cos_change))
        is_corner = (
            cooldown == 0
            and (angle_change_deg > DASHLINE_CORNER_ANGLE_DEG
                 or aspect > DASHLINE_CORNER_ASPECT_MAX)
        )
        if is_corner:
            if n_corners >= DASHLINE_MAX_CORNERS_PER_WALK:
                break
            perp = np.array([-cur_dir[1], cur_dir[0]])
            snapped_dir = perp if float(new_dir @ perp) >= 0 else -perp
            arm_probe = centroid + step * snapped_dir
            arm_res = _local_pca_at(plan, arm_probe[0], arm_probe[1])
            if arm_res is None:
                break
            arm_centroid, _, _ = arm_res
            p_from = (float(cur_pt[0]), float(cur_pt[1]))
            p_to   = (p_from[0] + cur_dir[0], p_from[1] + cur_dir[1])
            q_from = (float(arm_centroid[0]), float(arm_centroid[1]))
            q_to   = (q_from[0] + snapped_dir[0], q_from[1] + snapped_dir[1])
            corner = _line_intersection(p_from, p_to, q_from, q_to)
            if corner is None:
                break
            forward = (corner[0] - cur_pt[0]) * cur_dir[0] + (corner[1] - cur_pt[1]) * cur_dir[1]
            if forward < 0:
                break
            path.append(corner)
            cur_pt = np.array(corner)
            cur_dir = snapped_dir
            n_corners += 1
            cooldown = DASHLINE_CORNER_COOLDOWN
            continue
        if cooldown > 0:
            cooldown -= 1
        delta = cur_pt - centroid
        along = float(delta @ new_dir)
        snapped = centroid + along * new_dir
        next_pt = snapped + step * new_dir
        if float((next_pt - cur_pt) @ cur_dir) < step * 0.2:
            break
        path.append((float(next_pt[0]), float(next_pt[1])))
        cur_pt = next_pt
        cur_dir = new_dir
    return path


def _detect_dashline_at_tip(
    plan: np.ndarray, tip_x: int, tip_y: int,
) -> list[tuple[float, float]] | None:
    H, W = plan.shape[:2]
    cx0 = max(0, tip_x - DASHLINE_SEARCH_RADIUS_PX)
    cx1 = min(W, tip_x + DASHLINE_SEARCH_RADIUS_PX)
    cy0 = max(0, tip_y - DASHLINE_SEARCH_RADIUS_PX)
    cy1 = min(H, tip_y + DASHLINE_SEARCH_RADIUS_PX)
    seed_pts = _coloured_pts_in_bbox(plan, cx0, cy0, cx1, cy1, DASHLINE_SATURATION_MIN)
    d_to_tip = np.hypot(seed_pts[:, 0] - tip_x, seed_pts[:, 1] - tip_y)
    seed_pts = seed_pts[d_to_tip <= DASHLINE_SEARCH_RADIUS_PX]
    if len(seed_pts) < DASHLINE_MIN_PIXELS:
        return None
    _, seed_dir, _ = _pca_line_fit(seed_pts)
    forward  = _walk_dashline(plan, tip_x, tip_y,  seed_dir)
    backward = _walk_dashline(plan, tip_x, tip_y, -seed_dir)
    polyline = list(reversed(backward[1:])) + forward
    if len(polyline) < 2:
        return None
    total_len = sum(
        math.hypot(polyline[i + 1][0] - polyline[i][0],
                   polyline[i + 1][1] - polyline[i][1])
        for i in range(len(polyline) - 1)
    )
    if total_len < DASHLINE_MIN_EXTENT_PX:
        return None
    return polyline


# ── Path-based joint detector (alternative to raster walker) ──────────────

@dataclass
class _DashSeg:
    """One coloured short line segment from the vector data, classified by
    dominant axis (V = vertical line, H = horizontal line)."""
    axis:     Literal["V", "H"]
    axis_pos: float   # constant-coord of the line in PDF pt
    ortho_lo: float   # min along the varying axis
    ortho_hi: float   # max along the varying axis


def _find_joints_via_dashed_paths(
    vector_data: dict,
    scale:       float,
) -> list[_Polyline]:
    """Detect construction-joint polylines directly from the PDF's vector
    paths. Skips the label/leader/raster-walker chain entirely.

    Consultants typically draw a joint as a chain of short coloured line
    segments — each dash is its own path with `dashes=[]` (solid) but a
    distinct non-grey stroke colour. We collect those segments, cluster
    them by colinearity (constant X or constant Y in PDF points), and
    emit one polyline per cluster.

    Returns polylines in IMAGE-PIXEL space (rotation-aware via GridDetector
    `_to_image_coords`) so they can flow into the same stitching /
    cross-page extension pipeline downstream.
    """
    page_rect = vector_data.get("page_rect") or [0.0, 0.0, 3370.0, 2384.0]
    disp_w_pt = max(page_rect[2] - page_rect[0], 1.0)
    disp_h_pt = max(page_rect[3] - page_rect[1], 1.0)
    rotation  = int(vector_data.get("page_rotation", 0))

    segs: list[_DashSeg] = []
    for path in vector_data.get("paths", []):
        color = path.get("color")
        # Defensive against PyMuPDF returning non-RGB colour tuples
        # (greyscale = 1 element, CMYK = 4); we only filter RGB triples.
        if not color or len(color) < 3:
            continue
        if max(color[:3]) - min(color[:3]) < PATH_DASH_NON_GREY_MIN:
            continue
        for it in path.get("items", []):
            if it[0] != "l":
                continue
            x1, y1 = float(it[1].x), float(it[1].y)
            x2, y2 = float(it[2].x), float(it[2].y)
            length = math.hypot(x2 - x1, y2 - y1)
            if length <= 0 or length > PATH_DASH_MAX_LENGTH_PT:
                continue
            dx, dy = abs(x2 - x1), abs(y2 - y1)
            if dx <= dy:
                segs.append(_DashSeg(
                    axis="V",
                    axis_pos=(x1 + x2) / 2.0,
                    ortho_lo=min(y1, y2), ortho_hi=max(y1, y2),
                ))
            else:
                segs.append(_DashSeg(
                    axis="H",
                    axis_pos=(y1 + y2) / 2.0,
                    ortho_lo=min(x1, x2), ortho_hi=max(x1, x2),
                ))

    if not segs:
        return []

    def _cluster(direction: Literal["V", "H"]) -> list[_Polyline]:
        same_axis = sorted(
            (s for s in segs if s.axis == direction),
            key=lambda s: s.axis_pos,
        )
        if not same_axis:
            return []
        clusters: list[list[_DashSeg]] = [[same_axis[0]]]
        for s in same_axis[1:]:
            if abs(s.axis_pos - clusters[-1][-1].axis_pos) <= PATH_DASH_AXIS_TOLERANCE_PT:
                clusters[-1].append(s)
            else:
                clusters.append([s])
        out: list[_Polyline] = []
        for cluster in clusters:
            if len(cluster) < PATH_DASH_MIN_SEGMENTS:
                continue
            axis_pos  = sum(s.axis_pos for s in cluster) / len(cluster)
            ortho_min = min(s.ortho_lo for s in cluster)
            ortho_max = max(s.ortho_hi for s in cluster)
            if direction == "V":
                out.append([(axis_pos, ortho_min), (axis_pos, ortho_max)])
            else:
                out.append([(ortho_min, axis_pos), (ortho_max, axis_pos)])
        return out

    polylines_pt = _cluster("V") + _cluster("H")

    return [
        [GridDetector._to_image_coords([x, y, x, y], disp_w_pt, disp_h_pt, scale, rotation)
         for x, y in poly]
        for poly in polylines_pt
    ]


# ── Helpers: cross-page extension ─────────────────────────────────────────

def _pixel_to_mm_local(pt_px: tuple[float, float], page: "_PageState") -> tuple[float, float]:
    return (
        interp_sorted(pt_px[0], page.grid["x_lines_px"], page.x_mm),
        interp_sorted(pt_px[1], page.grid["y_lines_px"], page.y_mm),
    )


def _mm_local_to_pixel(mm_xy: tuple[float, float], page: "_PageState") -> tuple[float, float]:
    return (
        interp_sorted(mm_xy[0], page.x_mm, page.grid["x_lines_px"]),
        interp_sorted(mm_xy[1], page.y_mm, page.grid["y_lines_px"]),
    )


def _convert_pixel_across_pages(
    pt_A_px: tuple[float, float],
    page_A:  "_PageState",
    page_B:  "_PageState",
) -> tuple[float, float]:
    a_mm = _pixel_to_mm_local(pt_A_px, page_A)
    overall_mm = (a_mm[0] + page_A.offset_to_00[0], a_mm[1] + page_A.offset_to_00[1])
    b_mm = (overall_mm[0] - page_B.offset_to_00[0], overall_mm[1] - page_B.offset_to_00[1])
    return _mm_local_to_pixel(b_mm, page_B)


def _find_continuation_in_neighbours(
    endpoint_px:   tuple[float, float],
    hint_dir_unit: tuple[float, float],
    src_pdf:       str,
    visited:       set[str],
    pages:         dict[str, "_PageState"],
) -> dict | None:
    """Try every OTHER enlarged page; return best continuation by walker
    length, or None."""
    src = pages[src_pdf]
    best: dict | None = None
    for other_name, other in pages.items():
        if other_name == src_pdf or other_name in visited:
            continue
        if other.grid is None or other.offset_to_00 is None:
            continue
        B_px = _convert_pixel_across_pages(endpoint_px, src, other)
        H_B, W_B = other.image.shape[:2]
        margin_x = EXTENSION_INNER_MARGIN_PT * other.sx
        margin_y = EXTENSION_INNER_MARGIN_PT * other.sy
        if not (margin_x <= B_px[0] <= W_B - margin_x
                and margin_y <= B_px[1] <= H_B - margin_y):
            continue
        ext = _walk_dashline(other.image, B_px[0], B_px[1], hint_dir_unit)
        if len(ext) < 2:
            continue
        ext_len = sum(
            math.hypot(ext[i + 1][0] - ext[i][0], ext[i + 1][1] - ext[i][1])
            for i in range(len(ext) - 1)
        )
        if ext_len < DASHLINE_MIN_EXTENT_PX:
            continue
        if best is None or ext_len > best["ext_len"]:
            best = {"pdf": other_name, "polyline": ext, "ext_len": ext_len}
    return best


# ── Helpers: stitch + dedup ───────────────────────────────────────────────

def _polylines_overlap(
    a_mm: list[tuple[float, float]],
    b_mm: list[tuple[float, float]],
    tol_mm: float,
) -> bool:
    """True if every sample of the shorter polyline lies within `tol_mm` of
    the longer one."""
    short, long = (a_mm, b_mm) if len(a_mm) <= len(b_mm) else (b_mm, a_mm)
    for p in short:
        d_min = min(math.hypot(p[0] - q[0], p[1] - q[1]) for q in long)
        if d_min > tol_mm:
            return False
    return True


# ── Page state (per enlarged page) ────────────────────────────────────────

@dataclass
class _PageState:
    name:           str
    image:          np.ndarray
    vector_data:    dict
    grid:           dict
    sx:             float   # px per PDF point, X axis
    sy:             float   # px per PDF point, Y axis
    offset_to_00:   tuple[float, float] | None   # add to local mm → -00 mm
    x_mm:           list[float] = field(default_factory=list)   # cached cumulative V-grid in local mm
    y_mm:           list[float] = field(default_factory=list)   # cached cumulative H-grid in local mm


# ── Public entrypoint ─────────────────────────────────────────────────────

async def detect_construction_joints(
    enlarged_results:    list[EnlargedExtractionResult],
    overall_grid_info:   dict,
) -> list[ConstructionJoint]:
    """Detect construction-joint polylines on the overall (-00) plan in mm.

    Each enlarged page must carry its rendered image and vector_data on the
    EnlargedExtractionResult (populated by `extract_enlarged`). The overall
    grid info anchors the cross-page mapping.
    """
    return await asyncio.to_thread(
        _detect_sync, enlarged_results, overall_grid_info,
    )


def _detect_sync(
    enlarged_results:    list[EnlargedExtractionResult],
    overall_grid_info:   dict,
) -> list[ConstructionJoint]:
    # ── Build per-page state ──────────────────────────────────────────────
    pages: dict[str, _PageState] = {}
    for er in enlarged_results:
        if er.rejected or er.rendered_image is None or er.vector_data is None:
            continue
        page_rect = er.vector_data.get("page_rect") or [0.0, 0.0, 0.0, 0.0]
        pdf_w = max(page_rect[2] - page_rect[0], 1.0)
        pdf_h = max(page_rect[3] - page_rect[1], 1.0)
        sx = er.rendered_image.shape[1] / pdf_w
        sy = er.rendered_image.shape[0] / pdf_h
        x_mm, y_mm = page_xy_grids_mm(er.grid_info)
        pages[er.pdf_name] = _PageState(
            name=er.pdf_name,
            image=er.rendered_image,
            vector_data=er.vector_data,
            grid=er.grid_info,
            sx=sx, sy=sy,
            offset_to_00=compute_page_offset(overall_grid_info, er.grid_info),
            x_mm=x_mm, y_mm=y_mm,
        )

    if not pages:
        logger.info("ConstructionJointDetector: no usable enlarged pages")
        return []

    # ── Per-page: labels → leader tip → dashline polyline ─────────────────
    # Two detection paths run side-by-side:
    #   (a) label → arrow → walker — works when joints are explicitly
    #       called out from a labelled text block and drawn in colour.
    #   (b) direct vector-path scan — picks up joints that are drawn as a
    #       chain of short coloured segments, no label/arrow required.
    # Both contribute to `sources`; downstream dedup merges overlapping
    # polylines, so running both costs only the time of (b).
    sources: list[dict] = []
    for name, page in pages.items():
        # (a) Label-based path
        labels = _find_joint_labels(page.vector_data, page.sx, page.sy)
        source = "vector"
        if not labels:
            labels = _find_joint_labels_ocr(page.image, page.sx, page.sy)
            source = "ocr"
        n_label_polys = 0
        for label in labels:
            tip = _trace_arrow_tip_for_label(page.image, label, page.sx, page.sy)
            if tip is None:
                continue
            polyline = _detect_dashline_at_tip(page.image, tip[0], tip[1])
            if polyline is None:
                continue
            sources.append({
                "src_pdf":      name,
                "label_text":   label["text"],
                "src_polyline": polyline,
            })
            n_label_polys += 1

        # (b) Direct vector-path scan — does not need any label.
        # `page.sx` is image-px-per-display-pt; the renderer uses
        # isotropic scale so sx == sy and either works for `scale`.
        path_polys = _find_joints_via_dashed_paths(page.vector_data, page.sx)
        for poly in path_polys:
            sources.append({
                "src_pdf":      name,
                "label_text":   labels[0]["text"] if labels else DEFAULT_JOINT_LABEL,
                "src_polyline": poly,
            })

        if not labels and not path_polys:
            logger.warning(
                f"  {name}: no joints via labels (vector/OCR) OR coloured "
                f"vector-path scan — page contributes no joints"
            )
        logger.debug(
            f"  {name}: {len(labels)} label(s) via {source} → "
            f"{n_label_polys} polyline(s); +{len(path_polys)} via vector-path scan"
        )

    # ── Cross-page extension at each polyline endpoint ────────────────────
    extended: list[dict] = []
    for src in sources:
        src_polyline = src["src_polyline"]
        if len(src_polyline) < 2:
            continue
        chains_per_endpoint: dict[int, list[dict]] = {0: [], -1: []}
        for endpoint_idx in (0, -1):
            anchor   = src_polyline[endpoint_idx]
            neighbor = src_polyline[1] if endpoint_idx == 0 else src_polyline[-2]
            hint_vec = (anchor[0] - neighbor[0], anchor[1] - neighbor[1])
            norm = math.hypot(*hint_vec)
            if norm == 0:
                continue
            hint = (hint_vec[0] / norm, hint_vec[1] / norm)
            cur_pdf = src["src_pdf"]
            cur_endpoint = anchor
            cur_hint = hint
            visited = {cur_pdf}
            for _ in range(EXTENSION_MAX_HOPS):
                found = _find_continuation_in_neighbours(
                    cur_endpoint, cur_hint, cur_pdf, visited, pages,
                )
                if found is None:
                    break
                chains_per_endpoint[endpoint_idx].append(found)
                visited.add(found["pdf"])
                new_poly = found["polyline"]
                cur_endpoint = new_poly[-1]
                if len(new_poly) >= 2:
                    prev_pt = new_poly[-2]
                    step_vec = (cur_endpoint[0] - prev_pt[0],
                                cur_endpoint[1] - prev_pt[1])
                    n2 = math.hypot(*step_vec)
                    if n2 > 0:
                        cur_hint = (step_vec[0] / n2, step_vec[1] / n2)
                cur_pdf = found["pdf"]
        extended.append({**src, "chains_per_endpoint": chains_per_endpoint})

    # ── Stitch to -00 mm + dedup ─────────────────────────────────────────
    joints: list[ConstructionJoint] = []
    for entry in extended:
        src_pdf = entry["src_pdf"]
        src_page = pages[src_pdf]
        src_in_00 = [
            _local_to_overall_mm(pt, src_page) for pt in entry["src_polyline"]
        ]
        start_mm: list[tuple[float, float]] = []
        source_pages: set[str] = {src_pdf}
        for ex in entry["chains_per_endpoint"][0]:
            ex_page = pages[ex["pdf"]]
            start_mm.extend(_local_to_overall_mm(pt, ex_page) for pt in ex["polyline"])
            source_pages.add(ex["pdf"])
        start_mm.reverse()
        end_mm: list[tuple[float, float]] = []
        for ex in entry["chains_per_endpoint"][-1]:
            ex_page = pages[ex["pdf"]]
            end_mm.extend(_local_to_overall_mm(pt, ex_page) for pt in ex["polyline"])
            source_pages.add(ex["pdf"])
        poly_00_mm = start_mm + src_in_00 + end_mm
        if len(poly_00_mm) < 2:
            continue
        total_mm = sum(
            math.hypot(poly_00_mm[i + 1][0] - poly_00_mm[i][0],
                       poly_00_mm[i + 1][1] - poly_00_mm[i][1])
            for i in range(len(poly_00_mm) - 1)
        )
        candidate = ConstructionJoint(
            label_text=entry["label_text"],
            polyline_mm=poly_00_mm,
            total_mm=total_mm,
            source_pages=sorted(source_pages),
        )
        dup_idx = next(
            (i for i, j in enumerate(joints)
             if j.label_text == candidate.label_text
             and _polylines_overlap(candidate.polyline_mm, j.polyline_mm, JOINT_DEDUP_TOL_MM)),
            None,
        )
        if dup_idx is None:
            joints.append(candidate)
        else:
            existing = joints[dup_idx]
            if candidate.total_mm > existing.total_mm:
                existing.polyline_mm = candidate.polyline_mm
                existing.total_mm    = candidate.total_mm
            existing.source_pages = sorted(set(existing.source_pages) | set(candidate.source_pages))

    n_dropped = sum(1 for j in joints if j.total_mm < JOINT_MIN_TOTAL_MM)
    joints = [j for j in joints if j.total_mm >= JOINT_MIN_TOTAL_MM]
    logger.info(
        f"ConstructionJointDetector: {len(joints)} unique joint(s) on -00 "
        f"({n_dropped} stub(s) <{JOINT_MIN_TOTAL_MM:.0f}mm dropped; "
        f"{len(sources)} source polyline(s) across {len(pages)} enlarged page(s))"
    )
    return joints


def _local_to_overall_mm(
    pt_px: tuple[float, float], page: _PageState,
) -> tuple[float, float]:
    local_mm = _pixel_to_mm_local(pt_px, page)
    if page.offset_to_00 is None:
        return local_mm
    return (local_mm[0] + page.offset_to_00[0],
            local_mm[1] + page.offset_to_00[1])
