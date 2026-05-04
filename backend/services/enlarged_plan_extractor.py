"""
Enlarged-Plan Extractor (v5 only — the *one* feature v5 adds over v4)
======================================================================
For an enlarged-quadrant PDF (suffix -01..04 of the structural set), extract
labelled column geometry: each column's type code (e.g. "C2"), shape
(square / rectangular / round / steel) and orientation-resolved dimensions —
all in this page's local grid-mm frame. The cross-page mapper then projects
these onto the canonical -00 columns by grid-coordinate matching.

Per-page pipeline
-----------------
1. Render PDF (300 DPI, security-checked via v4's StreamingProcessor).
2. Pull vector text spans + paths via v4's VectorProcessor.
3. Run v4's GridDetector → page-local pixel→grid-mm scale.
   Reject if affine residual > 1 px or grid is not text-derived.
4. Run v4's column-detect.pt YOLO → column bboxes in pixel space.
5. Classify each text span:
     - type-code: ^(H-)?[A-Z]{1,3}\\d+$
     - rect dim:  ^\\d{3,4}\\s*[xX]\\s*\\d{3,4}$
     - dia dim:   ^[ØøD]\\s*\\d{3,4}$  |  ^\\d{3,4}\\s*(?:DIA|dia|Ø|ø)$
6. Pair (type, dim) tuples within 50 mm of each other (real-world mm).
7. Pair each (type, dim) tuple to the nearest YOLO column whose bbox centre
   lies within 2.0 × bbox-diagonal of the tuple midpoint (pixel space).
8. Decide shape from the dim text (NOT bbox aspect — detector is single-class):
     "AxA" → square, "AxB" → rectangular, Ø/D prefix → round,
     H- label prefix → steel (rectangular geometry).
9. Resolve W×H vs H×W for rectangulars: try both orderings of (dim_x, dim_y)
   against the YOLO bbox aspect; the one matching within ASPECT_TOL = 0.15
   wins. Neither fits → flag orientation_ambiguous and skip dim assignment.
   Strict-mode: never coerce — wrong dimensions on a structural column is
   unacceptable.
"""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from loguru import logger

from backend.services.grid_detector import GridDetector
from backend.services.pdf_processing.processors import (
    StreamingProcessor,
    VectorProcessor,
)
from backend.services.yolo_runner import load_yolo, run_yolo

# ── Spec-defined constants (do not "tune") ──────────────────────────────────
ASPECT_TOL: float = 0.15            # rectangular orientation fit tolerance
# The spec's "50 mm" between type-code and dim means *paper-mm* — the
# physical distance between the two glyphs on the printed sheet. At 1:400
# drawing scale, 50 real-world mm collapses to ~0.125 paper-mm (a fraction
# of a pixel), which is unusable. Convert to PDF points (1 pt = 25.4/72 mm
# of paper).
TYPE_DIM_PAIR_TOL_MM_PAPER: float = 50.0
TYPE_DIM_PAIR_TOL_PT: float = TYPE_DIM_PAIR_TOL_MM_PAPER / (25.4 / 72.0)  # ≈ 141.73
COLUMN_RADIUS_MULT: float = 2.0      # text→column search radius = mult × bbox-diag
AFFINE_RESIDUAL_MAX_PX: float = 1.0  # spec: reject the page if fit > 1 px

_TYPE_RE = re.compile(r"^(H-)?[A-Z]{1,3}\d+$")
_RECT_RE = re.compile(r"^(\d{3,4})\s*[xX]\s*(\d{3,4})$")
_DIA_RE_LEAD = re.compile(r"^[ØøD]\s*(\d{3,4})$")
_DIA_RE_TAIL = re.compile(r"^(\d{3,4})\s*(?:DIA|dia|Ø|ø)$")


@dataclass
class LabelledColumn:
    bbox_px:         tuple[float, float, float, float]
    center_px:       tuple[float, float]
    center_mm_local: tuple[float, float]
    label:           str | None = None
    shape:           str | None = None      # square | rectangular | round | steel
    dim_x_mm:        float | None = None
    dim_y_mm:        float | None = None
    diameter_mm:     float | None = None
    flags:           list[str] = field(default_factory=list)


@dataclass
class EnlargedExtractionResult:
    columns:            list[LabelledColumn]
    grid_info:          dict
    affine_residual_px: float
    rejected:           str | None = None
    pdf_name:           str = ""


# ── Helpers ─────────────────────────────────────────────────────────────────

def _classify_text(s: str) -> tuple[str, dict] | None:
    """Return ('type'|'rect'|'dia', payload-dict) or None."""
    s = (s or "").strip()
    if not s:
        return None
    if _TYPE_RE.match(s):
        return "type", {"label": s}
    m = _RECT_RE.match(s)
    if m:
        return "rect", {"x": int(m.group(1)), "y": int(m.group(2))}
    m = _DIA_RE_LEAD.match(s) or _DIA_RE_TAIL.match(s)
    if m:
        return "dia", {"d": int(m.group(1))}
    return None


def _affine_residual_px(grid_info: dict) -> float:
    """Max absolute residual of a linear `pos = a·idx + b` fit across both
    axes' grid-line pixel positions. The enlarged plans are uniform zooms of
    the overall plan, so a single linear scale is the right model — anything
    >1 px implies the bubble detection or the page rendering is off."""
    def _max_resid(positions: list[float]) -> float:
        if len(positions) < 2:
            return 0.0
        xs = np.arange(len(positions), dtype=float)
        ys = np.asarray(positions, dtype=float)
        a, b = np.polyfit(xs, ys, 1)
        return float(np.max(np.abs(ys - (a * xs + b))))

    return max(
        _max_resid(grid_info.get("x_lines_px", [])),
        _max_resid(grid_info.get("y_lines_px", [])),
    )


def _resolve_orientation(
    label: str,
    ax: float, ay: float,
    bbox_w_px: float, bbox_h_px: float,
) -> tuple[str | None, float | None, float | None, str | None]:
    """Decide shape + (dim_x, dim_y) for a rect-style annotation.

    Returns (shape, dim_x_mm, dim_y_mm, flag).
    `flag` is None on success or "orientation_ambiguous" on failure.
    """
    if ax == ay:
        return "square", float(ax), float(ay), None

    shape = "steel" if label.startswith("H-") else "rectangular"
    if bbox_h_px <= 0 or bbox_w_px <= 0:
        return shape, None, None, "orientation_ambiguous"

    bbox_aspect = bbox_w_px / bbox_h_px
    ann_xy      = ax / ay        # if dim_x maps along page-X
    ann_yx      = ay / ax        # if dim_x maps along page-Y (swap)
    diff_xy     = abs(bbox_aspect - ann_xy)
    diff_yx     = abs(bbox_aspect - ann_yx)

    fit_xy = diff_xy <= ASPECT_TOL
    fit_yx = diff_yx <= ASPECT_TOL
    if fit_xy and not fit_yx:
        return shape, float(ax), float(ay), None
    if fit_yx and not fit_xy:
        return shape, float(ay), float(ax), None
    if fit_xy and fit_yx:
        # Both fit (column ≈ square in pixel space) — take the smaller diff.
        if diff_xy <= diff_yx:
            return shape, float(ax), float(ay), None
        return shape, float(ay), float(ax), None
    return shape, None, None, "orientation_ambiguous"


# ── Main entry point ────────────────────────────────────────────────────────

async def extract_enlarged(
    pdf_path: str | Path,
    yolo_model=None,
    render_dpi: int = 300,
) -> EnlargedExtractionResult:
    """Run the full extractor on a single enlarged-quadrant PDF.

    Pass a pre-loaded `yolo_model` (column-detect.pt) to amortise model load
    across the four enlarged pages — orchestrator does this.
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(pdf_path)

    vec_proc    = VectorProcessor()
    stream_proc = StreamingProcessor()

    vector_data, image_data = await asyncio.gather(
        asyncio.to_thread(vec_proc.extract, str(pdf_path)),
        stream_proc.render_safe(str(pdf_path), dpi=render_dpi),
    )

    # ── Grid affine ─────────────────────────────────────────────────────────
    grid_detector = GridDetector()
    grid_info     = grid_detector.detect(vector_data, image_data)

    if grid_info.get("source") != "text_labels" or not grid_info.get("has_grid"):
        msg = f"grid not text-derived (source={grid_info.get('source')})"
        logger.warning(f"  {pdf_path.name}: rejected — {msg}")
        return EnlargedExtractionResult(
            columns=[], grid_info=grid_info,
            affine_residual_px=float("inf"),
            rejected=msg, pdf_name=pdf_path.name,
        )

    residual = _affine_residual_px(grid_info)
    if residual > AFFINE_RESIDUAL_MAX_PX:
        msg = f"affine residual {residual:.2f} px > {AFFINE_RESIDUAL_MAX_PX} px"
        logger.warning(f"  {pdf_path.name}: rejected — {msg}")
        return EnlargedExtractionResult(
            columns=[], grid_info=grid_info,
            affine_residual_px=residual,
            rejected=msg, pdf_name=pdf_path.name,
        )

    # ── YOLO column detect ──────────────────────────────────────────────────
    if yolo_model is None:
        yolo_model = load_yolo()
    col_dets = run_yolo(yolo_model, image_data, "column")

    # ── Classify + locate each text span (pixel + mm space) ─────────────────
    page_rect = vector_data.get("page_rect", [0, 0, 0, 0])
    disp_w_pt = max(page_rect[2] - page_rect[0], 1.0)
    disp_h_pt = max(page_rect[3] - page_rect[1], 1.0)
    rotation  = int(vector_data.get("page_rotation", 0))
    dpi       = float(image_data.get("dpi", render_dpi))
    scale     = dpi / 72.0

    texts: list[dict] = []
    for t in vector_data.get("text", []):
        cls = _classify_text(t.get("text", ""))
        if cls is None:
            continue
        bbox = t.get("bbox")
        if not bbox or len(bbox) < 4:
            continue
        # PDF-point centre — used for paper-space pairing of type↔dim.
        cx_pt = (bbox[0] + bbox[2]) / 2.0
        cy_pt = (bbox[1] + bbox[3]) / 2.0
        # Image-pixel centre — used for column-bbox proximity (rotation-aware).
        px, py = GridDetector._to_image_coords(
            bbox, disp_w_pt, disp_h_pt, scale, rotation,
        )
        kind, payload = cls
        texts.append({
            "kind": kind, "payload": payload, "raw": t["text"],
            "cx_pt": float(cx_pt), "cy_pt": float(cy_pt),
            "px": float(px), "py": float(py),
        })

    types = [t for t in texts if t["kind"] == "type"]
    dims  = [t for t in texts if t["kind"] in ("rect", "dia")]

    # ── Pair (type, dim) tuples within 50 paper-mm (PDF-pt space) ───────────
    used_dim_idx: set[int] = set()
    pairs: list[dict] = []
    for tt in types:
        best_idx, best_d = -1, math.inf
        for i, dd in enumerate(dims):
            if i in used_dim_idx:
                continue
            d = math.hypot(tt["cx_pt"] - dd["cx_pt"], tt["cy_pt"] - dd["cy_pt"])
            if d < best_d and d <= TYPE_DIM_PAIR_TOL_PT:
                best_idx, best_d = i, d
        # The pair's pixel anchor is the *type-code* position (next to the
        # column), not the midpoint — the dim text typically sits a glyph or
        # two further out, and pulling the anchor to the midpoint can push
        # the pair past the 2×bbox-diagonal column-search radius.
        if best_idx >= 0:
            dd = dims[best_idx]
            used_dim_idx.add(best_idx)
            pairs.append({
                "label":       tt["payload"]["label"],
                "dim_kind":    dd["kind"],
                "dim_payload": dd["payload"],
                "anchor_px":   tt["px"],
                "anchor_py":   tt["py"],
            })
        else:
            pairs.append({
                "label":       tt["payload"]["label"],
                "dim_kind":    None,
                "dim_payload": None,
                "anchor_px":   tt["px"],
                "anchor_py":   tt["py"],
            })

    # ── Map each YOLO column → nearest pair within 2× bbox diagonal ─────────
    # Build all valid (column, pair, distance) candidates and assign in
    # nearest-first order. Local greedy in detection order can give a far
    # text-code a column whose nearer text-code was already consumed by an
    # earlier-iterated column (e.g. row of identical C2/H-C2 columns where
    # an out-of-place "SB2" beam tag steals one).
    cols_meta: list[dict] = []
    for det in col_dets:
        x1, y1, x2, y2 = det["bbox"]
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        bw, bh = x2 - x1, y2 - y1
        diag   = math.hypot(bw, bh)
        cx_mm, cy_mm = grid_detector.pixel_to_world(cx, cy, grid_info)
        cols_meta.append({
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "cx": cx, "cy": cy, "bw": bw, "bh": bh,
            "radius": COLUMN_RADIUS_MULT * diag,
            "cx_mm": cx_mm, "cy_mm": cy_mm,
        })

    candidates: list[tuple[float, int, int]] = []
    for ci, m in enumerate(cols_meta):
        for pi, p in enumerate(pairs):
            d = math.hypot(p["anchor_px"] - m["cx"], p["anchor_py"] - m["cy"])
            if d <= m["radius"]:
                candidates.append((d, ci, pi))
    candidates.sort()

    col_pair: dict[int, int] = {}
    used_cols: set[int] = set()
    used_pairs: set[int] = set()
    for d, ci, pi in candidates:
        if ci in used_cols or pi in used_pairs:
            continue
        used_cols.add(ci)
        used_pairs.add(pi)
        col_pair[ci] = pi

    out: list[LabelledColumn] = []
    for ci, m in enumerate(cols_meta):
        col = LabelledColumn(
            bbox_px=(float(m["x1"]), float(m["y1"]), float(m["x2"]), float(m["y2"])),
            center_px=(float(m["cx"]), float(m["cy"])),
            center_mm_local=(float(m["cx_mm"]), float(m["cy_mm"])),
        )
        pi = col_pair.get(ci)
        if pi is None:
            out.append(col)
            continue
        p = pairs[pi]
        col.label = p["label"]
        if p["dim_kind"] == "dia":
            col.shape       = "round"
            col.diameter_mm = float(p["dim_payload"]["d"])
        elif p["dim_kind"] == "rect":
            shape, dx, dy, flag = _resolve_orientation(
                p["label"],
                float(p["dim_payload"]["x"]),
                float(p["dim_payload"]["y"]),
                m["bw"], m["bh"],
            )
            col.shape    = shape
            col.dim_x_mm = dx
            col.dim_y_mm = dy
            if flag:
                col.flags.append(flag)
        out.append(col)

    n_label = sum(1 for c in out if c.label)
    n_dim   = sum(1 for c in out if c.dim_x_mm or c.diameter_mm)
    logger.info(
        f"  {pdf_path.name}: "
        f"{len(col_dets)} columns, {len(types)} type-codes, "
        f"{len(dims)} dim-codes, {n_label} labelled, {n_dim} dim'd "
        f"(grid residual {residual:.2f} px)"
    )
    return EnlargedExtractionResult(
        columns=out, grid_info=grid_info,
        affine_residual_px=residual, rejected=None,
        pdf_name=pdf_path.name,
    )
