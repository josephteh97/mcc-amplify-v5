"""
Grid Line Detector — PyMuPDF text extraction (v26, 2026-03-20)

Detection logic
===============
Grid label text is read directly from the PDF vector layer using text items
already extracted by VectorProcessor (vector_data["text"]).  No image
processing, no deep-learning model, no Hough circles.

  - V-lines  (vertical,   numbered):  integer labels 1 … N in the top/bottom margins
  - H-lines  (horizontal, lettered):  1-2 char alpha labels A … DD in the left/right margins

Label + position pairing (v26 approach)
-----------------------------------------
Each grid label is paired with its pixel coordinate **at detection time**, not
in a separate second pass.  For every unique label string found in the margin:

    position = median pixel coordinate of all occurrences of that label

No separate clustering step.  No label-to-position matching pass.
The label and its coordinate are inseparable from the moment of detection.

This approach is robust to:
  - Labels that appear in only one margin (common for double-letter labels
    like AA, BB that only print on one side of the drawing).
  - Small positional variations between left/right (or top/bottom) copies.
  - Any label naming convention — labels are treated as opaque strings.

Sorting for gap computation is by numeric pixel coordinate only, never by
label string.  This avoids any alphabetical ordering bugs for sequences like
…Y, Z, AA, BB… where naïve string sort would misplace Z after AA.

Coordinate transform (rotation-aware)
--------------------------------------
PyMuPDF returns text bbox coordinates in the page's natural (pre-rotation) space.
The rendered image pixel space is derived from the display rectangle.

  rotation=90  (stored portrait, displayed landscape — most engineering drawings):
      image_x = (page_w_pt − cy_pdf) × scale
      image_y = cx_pdf × scale

  rotation=0  (no rotation):
      image_x = cx_pdf × scale
      image_y = cy_pdf × scale

  rotation=180:
      image_x = (page_w_pt − cx_pdf) × scale
      image_y = (page_h_pt − cy_pdf) × scale

  rotation=270:
      image_x = cy_pdf × scale
      image_y = (page_h_pt − cx_pdf) × scale

where (cx_pdf, cy_pdf) = bbox centre in natural PDF coords,
      page_w_pt        = page.rect.width  (display width in points),
      scale            = dpi / 72.

Spacing detection (modal-based, v26)
--------------------------------------
Structural drawings commonly print both individual bay annotations (e.g. 8400)
AND cumulative annotations (e.g. 16800, 25200) in the same margin region.
All candidate dimension values are collected per gap, then the value closest to
the **modal annotation** across all gaps is selected.  This robustly prefers
individual bay dimensions without any hard-coded threshold.

Output interface (unchanged from previous version)
---------------------------------------------------
  x_lines_px     — V-line pixel X positions, left→right
  y_lines_px     — H-line pixel Y positions, top→bottom
  x_labels       — numeric label strings ("1", "2", …)
  y_labels       — alpha   label strings ("A", "B", …, "AA", "BB", …)
  x_spacings_mm  — dimension-annotation spacing per V-bay (mm)
  y_spacings_mm  — dimension-annotation spacing per H-bay (mm)
  origin_px      — (x_lines_px[0], y_lines_px[0])
  px_per_mm_x    — pixels-per-mm along X axis
  px_per_mm_y    — pixels-per-mm along Y axis
  pixels_per_mm  — average of both axes
  page_rotation  — int (0 / 90 / 180 / 270)
  has_grid       — True
  source         — "text_labels"
  scale_string   — "grid-derived"
"""

import re
from collections import Counter
from typing import Dict, List, Optional, Tuple

import numpy as np
from loguru import logger

from backend.services.intelligence.grid_coords import cumulative_zero, interp_sorted


class GridDimensionMissingError(ValueError):
    """Raised when grid lines are found but dimension annotations are missing."""


# ── Constants ──────────────────────────────────────────────────────────────────
DEFAULT_BAY_MM  = 6000   # fallback-grid only; never used to fill a real bay
_DIM_RE         = re.compile(r'^\s*(\d{3,5})\s*$')
_H_LABEL_RE     = re.compile(r'^[A-Za-z]{1,2}$')


# ── Main class ─────────────────────────────────────────────────────────────────

# ── grid label runs ───────────────────────────────────────────────────────────
# A grid margin is a LONG row or column of labels standing at ONE coordinate and
# running most of the length of the plan. A legend is a short list; scattered
# room text is neither. Finding it geometrically is what separates them — and the
# alternative, a blacklist of the offending strings (NS, FA, DB, MG, MA, WR, UP,
# DN, IR on the sheet that exposed this), would not travel to the next drawing.
#
# Before this, `BX0`/`BX1` were the MEDIAN x of every 1-2 character alphabetic
# text in each half of the page. On job d1bf265f that put both margins in the
# middle of the drawing — 5563 and 8360, against real margins at 780 and 12087 —
# and every V-line was then filtered to that band (12 of 42 survived) while the
# H-lines came from a legend column whose entries sit 31 px apart.
#
# Deliberately NOT a regular-pitch test. An even lattice does describe the sheet
# that exposed this (248 px throughout), but a real structural grid has unequal
# bays and would be shredded by it. Both tests below hold for any grid.

RUN_MIN_MEMBERS   = 4     # below this a "run" is a coincidence, not a margin
RUN_ACROSS_PT     = 6.0   # margin band half-width in POINTS (x scale at the call site)
RUN_MIN_SPAN_FRAC = 0.25  # a margin runs this much of the page; a legend does not
RUN_MIN_PITCH_PT  = 15.0  # grid lines are never printed this close — their bubbles
                          # would overlap. ~5 mm on paper.
RUN_MAX_PITCH_RATIO = 10.0  # widest bay / narrowest, within one margin


def _median_of(vals: List[float]) -> float:
    s = sorted(vals)
    return s[len(s) // 2]


def _cluster_sorted(values: List[float], tol: float) -> List[List[int]]:
    """Indices of `values` grouped where consecutive sorted values differ by <= tol."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    groups: List[List[int]] = []
    for i in order:
        if groups and values[i] - values[groups[-1][-1]] <= tol:
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def dominant_label_run(
    points: List[Tuple[str, float, float]],
    across_band: float,
    min_span: float,
    min_pitch: float,
    min_members: int = RUN_MIN_MEMBERS,
) -> List[Tuple[str, float, float]]:
    """The longest label run standing at one coordinate and spanning the plan.

    `points` are `(label, along, across)` — `along` runs down the margin,
    `across` is perpendicular to it. Returns [] when nothing qualifies, which
    the caller must treat as "no margin found" rather than substituting a guess.

    Two tests, both assumption-free about bay sizes:

      * **one coordinate.** Members are kept within `across_band` of the cluster's
        MEDIAN across-coordinate, not merely inside the cluster. The sheet that
        exposed this prints structural letters D, E, F, G at x=12006-12055 beside
        the dimensioned grid's A..DD at x=12087; any workable cluster tolerance
        merges them, and a label appearing in BOTH (D, E, F, G all do) would then
        take the MEDIAN of its two positions — a coordinate on neither line. The
        band is set in POINTS, not as a page fraction, because it is a drafting
        tolerance: those two columns are 32 px apart at 300 DPI, and 6 pt (25 px)
        separates them while still absorbing the ~2 px jitter measured within the
        real column.
      * **it spans the plan, its lines are far enough apart to be drawn, and its
        bays are within an order of magnitude of each other.** The real column
        runs 1551..8496 of a 9933 px page on a 248 px pitch. The legend mistaken
        for it has entries 31 px apart — closer than two grid bubbles could be
        printed — and, once the tight band splits it, a surviving subset whose
        bays range 44 px to 4150 px, a spread of 94x.

    None of these says bays must be EQUAL. A deliberate omission: real structural
    grids are unequally bayed and a regular-pitch test would shred them. The
    dispersion bound is 10x, generous enough for a 3 m bay beside a 30 m atrium
    span and still an order of magnitude tighter than a list of unrelated codes.

    Scoring is by member count among those that pass, so the legend's 24 labels
    lose to the margin's 29 on the first test and to nothing at all on the second.
    """
    if not points:
        return []
    band = max(1.0, across_band)
    best: List[Tuple[str, float, float]] = []
    for g in _cluster_sorted([p[2] for p in points], band * 4.0):
        if len(g) < min_members:
            continue
        members = [points[i] for i in g]
        mid = _median_of([m[2] for m in members])
        members = [m for m in members if abs(m[2] - mid) <= band]
        if len(members) < min_members or len(members) <= len(best):
            continue
        alongs = sorted(m[1] for m in members)
        if (alongs[-1] - alongs[0]) < min_span:
            continue
        gaps = [b - a for a, b in zip(alongs, alongs[1:])]
        if gaps and _median_of(gaps) < min_pitch:
            continue
        if gaps and min(gaps) > 0 and max(gaps) / min(gaps) > RUN_MAX_PITCH_RATIO:
            continue
        best = members
    return sorted(best, key=lambda m: m[1])


# ── how much the grid can be trusted ──────────────────────────────────────────
# `grid_confidence` was set only on the fallback path, so a text-derived grid
# reported 0.0 by DEFAULT and the UI showed "Unknown (0%)" while the pipeline
# built a model from it regardless. Job d1bf265f culled 221 of 238 columns and
# 1587 of 3342 walls against a grid taken from a legend column, at confidence
# 0.00, with nothing anywhere able to act on that number.

TRUST_MIN_LINES   = 4     # fewer lines than this on an axis is not a grid
TRUST_MIN_SPAN    = 0.35  # a grid rings the plan; this much of the page, per axis
TRUST_CULL_FLOOR  = 0.60  # below this, nothing may be deleted for being off-grid


def grid_trust(
    x_lines: List[float], y_lines: List[float],
    dropped: int, img_w: float, img_h: float,
) -> Tuple[float, str]:
    """Confidence in the grid, from evidence the detector already has.

    Three factors, each the answer to "could this be a legend rather than a grid":

      * **completeness** — the share of detected lines that kept a printed bay.
        Anything dropped by `trim_to_read_bays` was undimensioned.
      * **line count** — a legend column can be long, but four lines per axis is
        the floor below which the word grid means nothing.
      * **span** — the grid rings the plan. The legend mistaken for one on
        d1bf265f covered 7% of the page height; the real margin covered 70%.

    Returns `(confidence, label)`. The label vocabulary is the frontend's
    (`Layout.jsx`): High / Medium / Low / Fallback.
    """
    nx, ny = len(x_lines), len(y_lines)
    if nx < 2 or ny < 2:
        return 0.0, "Fallback"

    kept = nx + ny
    completeness = kept / (kept + max(0, dropped))
    count = min(1.0, min(nx, ny) / TRUST_MIN_LINES)
    span = min(1.0, min((max(x_lines) - min(x_lines)) / max(img_w, 1.0),
                        (max(y_lines) - min(y_lines)) / max(img_h, 1.0)) / TRUST_MIN_SPAN)

    # Product, not a mean: these are conjunctive. A grid that is complete and
    # numerous but covers a tenth of the sheet is a legend, and averaging lets
    # two good factors carry the one that says so.
    conf = completeness * count * span
    label = ("High" if conf >= 0.85 else
             "Medium" if conf >= TRUST_CULL_FLOOR else
             "Low" if conf > 0.0 else "Fallback")
    return round(conf, 3), label


def trim_to_read_bays(
    lines: List[float], labels: List[str], spacings: List[Optional[float]],
) -> Tuple[List[float], List[str], List[float], int]:
    """Keep the longest stretch of grid whose every bay carries a printed size.

    A line beyond an unread bay has no knowable world position — the distance to
    it is exactly the number the drawing does not print. Dropping those lines is
    the only way to emit a grid in which every coordinate came off the sheet.

    Returns `(lines, labels, spacings, dropped)`. With nothing unread this is the
    input unchanged and `dropped == 0`, which is the case on every sheet where
    the dimension bands are found — the drawing that prompted this prints one
    figure per bay, 69 of them, for 41 + 28 bays.
    """
    if len(lines) < 2 or not spacings:
        return lines, labels, [v for v in spacings if v is not None], 0
    best_start, best_len, start = 0, 0, 0
    for i, v in enumerate(spacings + [None]):        # sentinel closes the last run
        if v is None:
            if i - start > best_len:
                best_start, best_len = start, i - start
            start = i + 1
    if best_len == len(spacings):
        return lines, labels, [float(v) for v in spacings], 0
    a, b = best_start, best_start + best_len
    return (lines[a:b + 1], labels[a:b + 1],
            [float(v) for v in spacings[a:b]], len(lines) - (best_len + 1))


class GridDetector:

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def detect(self, vector_data: Dict, image_data: Dict) -> Dict:
        dpi   = float(image_data.get("dpi", 150))
        img_w = int(image_data["width"])
        img_h = int(image_data["height"])
        scale = dpi / 72.0          # pixels per point

        page_rect = vector_data.get("page_rect")
        if page_rect:
            page_x0   = float(page_rect[0])
            page_y0   = float(page_rect[1])
            disp_w_pt = max(float(page_rect[2]) - page_x0, 1.0)
            disp_h_pt = max(float(page_rect[3]) - page_y0, 1.0)
        else:
            page_x0, page_y0, disp_w_pt, disp_h_pt = self._estimate_page_bounds(
                vector_data.get("paths", [])
            )

        page_rotation = int(vector_data.get("page_rotation", 0))
        texts         = vector_data.get("text", [])

        logger.info(
            f"Grid detection (text-based v26): page {disp_w_pt:.0f}×{disp_h_pt:.0f} pt, "
            f"rotation={page_rotation}°"
        )

        # ── Detect V-lines (numbered) and H-lines (lettered) from text labels ─
        x_lines_px, x_labels, y_lines_px, y_labels = self._extract_lines_from_text(
            texts, img_w, img_h, scale, disp_w_pt, disp_h_pt, page_rotation
        )

        if len(x_lines_px) < 2 or len(y_lines_px) < 2:
            logger.warning("Too few grid lines detected — using fallback grid.")
            return self._fallback_grid(img_w, img_h)

        # Sort V-lines left→right, H-lines top→bottom (by pixel coordinate only)
        x_lines_px, x_labels = self._sort_lines(x_lines_px, x_labels, numeric=True)
        y_lines_px, y_labels = self._sort_lines(y_lines_px, y_labels, numeric=False)

        logger.info(f"FINAL X labels (V-lines, numbered, left→right): {x_labels}")
        logger.info(f"FINAL Y labels (H-lines, lettered, top→bottom): {y_labels}")

        # ── Spacings from dimension annotations ─────────────────────────────────
        x_spacings_mm = self._detect_spacings(
            x_lines_px, "x", texts, scale, disp_w_pt, disp_h_pt, page_rotation
        )
        y_spacings_mm = self._detect_spacings(
            y_lines_px, "y", texts, scale, disp_w_pt, disp_h_pt, page_rotation
        )

        x_lines_px, x_labels, x_spacings_mm, x_dropped = trim_to_read_bays(
            x_lines_px, x_labels, x_spacings_mm)
        y_lines_px, y_labels, y_spacings_mm, y_dropped = trim_to_read_bays(
            y_lines_px, y_labels, y_spacings_mm)
        for axis, dropped in (("x", x_dropped), ("y", y_dropped)):
            if dropped:
                logger.warning(
                    f"{axis}-axis: dropped {dropped} grid line(s) beyond an undimensioned "
                    f"bay — their world position is not printed on the drawing"
                )
        if len(x_lines_px) < 2 or len(y_lines_px) < 2:
            logger.warning("Too few dimensioned grid lines survive — falling back")
            return self._fallback_grid(img_w, img_h)

        confidence, conf_label = grid_trust(
            x_lines_px, y_lines_px, x_dropped + y_dropped, img_w, img_h)
        logger.info(f"Grid trust: {conf_label} ({confidence:.2f})"
                    f"{'' if confidence >= TRUST_CULL_FLOOR else '  — nothing will be culled for being off-grid'}")

        px_per_mm_x = self._compute_px_per_mm(x_lines_px, x_spacings_mm)
        px_per_mm_y = self._compute_px_per_mm(y_lines_px, y_spacings_mm)

        return {
            "x_lines_px":      x_lines_px,
            "y_lines_px":      y_lines_px,
            "x_labels":        x_labels,
            "y_labels":        y_labels,
            "x_spacings_mm":   x_spacings_mm,
            "y_spacings_mm":   y_spacings_mm,
            "undimensioned_lines_dropped": x_dropped + y_dropped,
            "origin_px":       (x_lines_px[0], y_lines_px[0]),
            # TEMPORARY, AND FOR SIZES ONLY — wall thickness, opening width and
            # height. A POSITION never comes from a ratio: it is read off the
            # printed bays via `pixel_to_world`, because a ratio is a measurement
            # and a bay is a figure the drawing states. `tests/
            # test_px_per_mm_is_sizes_only.py` holds that line.
            "px_per_mm_x":     px_per_mm_x,
            "px_per_mm_y":     px_per_mm_y,
            "pixels_per_mm":   (px_per_mm_x + px_per_mm_y) / 2.0,
            "page_rotation":   page_rotation,
            "has_grid":        True,
            "source":          "text_labels",
            "scale_string":    "grid-derived",
            "grid_confidence":       confidence,
            "grid_confidence_label": conf_label,
            # The cull gates on this boolean, never on the label string — a
            # string comparison is how `blockOnFallback` came to guard only the
            # one path that already refused to build.
            "grid_trusted":          confidence >= TRUST_CULL_FLOOR,
        }

    def pixel_to_world(self, px: float, py: float, grid_info: Dict) -> Tuple[float, float]:
        x_lines = grid_info.get("x_lines_px", [])
        y_lines = grid_info.get("y_lines_px", [])
        x_sp    = grid_info.get("x_spacings_mm", [])
        y_sp    = grid_info.get("y_spacings_mm", [])
        x_mm    = self._interp_world(px, x_lines, x_sp)
        y_mm    = self._interp_world(py, y_lines, y_sp)
        return x_mm, y_mm

    def align_pixels_to_columns(self, grid_info: Dict, column_detections: List[Dict]) -> Dict:
        """Grid lines are fixed. This method intentionally does nothing."""
        return grid_info

    # ------------------------------------------------------------------
    # Coordinate transform (rotation-aware)
    # ------------------------------------------------------------------

    @staticmethod
    def _to_image_coords(
        bbox: List[float],
        disp_w_pt: float,
        disp_h_pt: float,
        scale: float,
        rotation: int,
    ) -> Tuple[float, float]:
        """
        Convert a PDF text bbox centre to image-pixel (image_x, image_y).

        bbox       — [x0, y0, x1, y1] in natural (pre-rotation) PDF points
        disp_w_pt  — page.rect.width  (display width in points)
        disp_h_pt  — page.rect.height (display height in points)
        scale      — dpi / 72  (pixels per point)
        rotation   — page rotation in degrees (0, 90, 180, 270)
        """
        cx = (bbox[0] + bbox[2]) / 2.0
        cy = (bbox[1] + bbox[3]) / 2.0
        if rotation == 90:
            return (disp_w_pt - cy) * scale, cx * scale
        if rotation == 270:
            return cy * scale, (disp_h_pt - cx) * scale
        if rotation == 180:
            return (disp_w_pt - cx) * scale, (disp_h_pt - cy) * scale
        # rotation == 0
        return cx * scale, cy * scale

    # ------------------------------------------------------------------
    # Text-based grid line extraction  (v26 — pair at detection time)
    # ------------------------------------------------------------------

    def _extract_lines_from_text(
        self,
        texts: List[Dict],
        img_w: int,
        img_h: int,
        scale: float,
        disp_w_pt: float,
        disp_h_pt: float,
        rotation: int,
    ) -> Tuple[List[float], List[str], List[float], List[str]]:
        """
        v26 algorithm: pair each grid label with its pixel position at the
        moment of detection.

        For every unique label string found in the margin:
            position = median pixel coordinate of all occurrences of that label
                       (left margin + right margin for H-labels;
                        top margin  + bottom margin for V-labels)

        No separate clustering step.  No label-to-position matching pass.
        Ordering for gap computation is by pixel coordinate only — never by
        label string — so sequences like …Z, AA, BB… are always handled
        correctly regardless of alphabetical ordering.

        Returns
        -------
        (v_positions, v_labels, h_positions, h_labels)
        """
        def to_px(t):
            bbox = t.get("bbox")
            if not bbox or len(bbox) < 4:
                return None
            return self._to_image_coords(bbox, disp_w_pt, disp_h_pt, scale, rotation)

        def _median(vals):
            s = sorted(vals)
            return s[len(s) // 2]

        # ── Steps 1-2: find each margin as a label RUN, then read the lines off it ──
        # One pass per axis. `dominant_label_run` returns the labels standing at
        # one coordinate and spanning the plan, which IS the margin — so there is
        # no longer a BX0/BX1 estimate for anything downstream to inherit.
        across_band = RUN_ACROSS_PT * scale

        h_raw: List[Tuple[str, float, float]] = []   # (label, along=y, across=x)
        v_raw: List[Tuple[str, float, float]] = []   # (label, along=x, across=y)
        for t in texts:
            raw = t.get("text", "").strip()
            if not raw:
                continue
            coords = to_px(t)
            if coords is None:
                continue
            ix, iy = coords
            if not (0 < ix < img_w and 0 < iy < img_h):
                continue
            if _H_LABEL_RE.match(raw):
                h_raw.append((raw, iy, ix))
            else:
                try:
                    val = int(raw)
                except ValueError:
                    continue
                if 1 <= val <= 99:
                    v_raw.append((raw, ix, iy))

        min_pitch = RUN_MIN_PITCH_PT * scale
        h_run = dominant_label_run(h_raw, across_band, img_h * RUN_MIN_SPAN_FRAC, min_pitch)
        v_run = dominant_label_run(v_raw, across_band, img_w * RUN_MIN_SPAN_FRAC, min_pitch)

        # A label may be printed more than once along its own margin; its position
        # is the median of those occurrences. Ordering is by pixel coordinate and
        # never by label string, so sequences like Z, AA, BB stay correct.
        def _pairs(run: List[Tuple[str, float, float]]):
            by_label: Dict[str, List[float]] = {}
            for lbl, along, _ in run:
                by_label.setdefault(lbl, []).append(along)
            pairs = sorted(((_median(v), k) for k, v in by_label.items()), key=lambda q: q[0])
            return [q[0] for q in pairs], [q[1] for q in pairs]

        v_positions, v_labels = _pairs(v_run)
        h_positions, h_labels = _pairs(h_run)

        # Only ONE margin is used, deliberately. The previous code merged a
        # label's left- and right-margin occurrences by taking their median,
        # which is right when both are the same grid line and catastrophic when
        # they are not: this sheet prints D, E, F, G in BOTH the structural
        # column and the dimensioned grid's, and the median of those two lands
        # on neither. A margin that labels its lines once labels them correctly.
        if h_run:
            logger.info(
                f"H-margin: {len(h_positions)} line(s) at x≈{_median([a for _, _, a in h_run]):.0f}, "
                f"spanning y {min(p for p, _ in zip(h_positions, h_labels)):.0f}"
                f"..{max(h_positions):.0f}"
            )
        else:
            logger.warning("No H-margin label run found — this axis has no lines")
        if v_run:
            logger.info(
                f"V-margin: {len(v_positions)} line(s) at y≈{_median([a for _, _, a in v_run]):.0f}, "
                f"spanning x {min(v_positions):.0f}..{max(v_positions):.0f}"
            )
        else:
            logger.warning("No V-margin label run found — this axis has no lines")

        logger.info(f"Final: {len(v_positions)} V-lines, {len(h_positions)} H-lines")
        logger.info(
            f"H-lines paired (label → image_y px): "
            f"{[(lbl, round(iy)) for lbl, iy in zip(h_labels, h_positions)]}"
        )

        # Warn about duplicate labels (may indicate duplicate text in PDF)
        for label_list, axis_name in [(v_labels, "V"), (h_labels, "H")]:
            seen: set = set()
            for lbl in label_list:
                if lbl in seen:
                    logger.warning(
                        f"Duplicate {axis_name}-line label '{lbl}' detected — "
                        f"check PDF for repeated text"
                    )
                seen.add(lbl)

        return v_positions, v_labels, h_positions, h_labels

    # ------------------------------------------------------------------
    # Sort and validate
    # ------------------------------------------------------------------

    @staticmethod
    def _sort_lines(
        positions: List[float],
        labels: List[str],
        numeric: bool,
    ) -> Tuple[List[float], List[str]]:
        """Sort grid lines by pixel position (ascending).  For numeric labels,
        also try re-sorting by label integer value if that keeps positions sorted."""
        pairs      = sorted(zip(positions, labels), key=lambda p: p[0])
        positions  = [p[0] for p in pairs]
        labels     = [p[1] for p in pairs]

        if numeric and all(l.isdigit() for l in labels):
            by_label   = sorted(zip(labels, positions), key=lambda p: int(p[0]))
            sorted_lbl = [p[0] for p in by_label]
            sorted_px  = [p[1] for p in by_label]
            if sorted_px == sorted(sorted_px):
                positions, labels = sorted_px, sorted_lbl

        return positions, labels

    # ------------------------------------------------------------------
    # Spacing detection  (v26 — modal-based, robust to cumulative annotations)
    # ------------------------------------------------------------------

    def _detect_spacings(
        self,
        line_positions: List[float],
        axis: str,                  # "x" → V-line bays, "y" → H-line bays
        texts: List[Dict],
        scale: float,
        disp_w_pt: float,
        disp_h_pt: float,
        rotation: int,
    ) -> List[Optional[float]]:
        """
        Find dimension annotation text (3-5 digit integers, e.g. "8400") whose
        image-space centre falls in each bay, and record it as the bay spacing.

        Structural drawings often print both individual bay annotations (e.g. 8400)
        AND cumulative annotations (e.g. 16800, 25200) in the same margin region.
        To avoid picking cumulative values over individual ones, ALL candidate
        dimension values are collected per gap, then the value **closest to the
        modal annotation** across all bays is selected.  The modal value is the
        most commonly occurring annotation, which is the individual bay dimension
        for uniform grids.

        A bay with no printed annotation is returned as **None**. It is neither
        inferred from a px/mm ratio nor filled with a constant: a ratio is a
        measurement, and this is held to figures the drawing prints. `trim_to_read_bays`
        decides what to do with the Nones.
        """
        n_gaps = max(0, len(line_positions) - 1)
        if n_gaps == 0:
            return []

        # Collect ALL candidate dimension values per gap (may be multiple)
        gap_candidates: List[List[float]] = [[] for _ in range(n_gaps)]

        for t in texts:
            raw = t.get("text", "").strip()
            m   = _DIM_RE.match(raw)
            if not m:
                continue
            dim_mm = int(m.group(1))
            if dim_mm < 300 or dim_mm > 30_000:
                continue
            bbox = t.get("bbox")
            if not bbox or len(bbox) < 4:
                continue

            ix, iy = self._to_image_coords(bbox, disp_w_pt, disp_h_pt, scale, rotation)
            text_pos_px = ix if axis == "x" else iy

            for i in range(n_gaps):
                gap_px  = abs(line_positions[i + 1] - line_positions[i])
                mid_px  = (line_positions[i] + line_positions[i + 1]) / 2.0
                half_px = max(gap_px / 2.0, 1.0)
                if abs(text_pos_px - mid_px) < half_px:
                    gap_candidates[i].append(float(dim_mm))
                    break

        # Determine the modal annotation value and median gap pixel size.
        # For a uniform grid the modal value is the individual bay dimension.
        # For each gap we compute an *expected* mm value proportional to its
        # pixel width relative to the median gap pixel width.  Candidates that
        # deviate from the expected value by more than PLAUS_TOL are considered
        # cumulative or spurious annotations and are discarded; the gap then
        # falls through to the pixel-ratio inference step below.
        PLAUS_TOL = 0.30   # 30% tolerance — rejects 2× cumulative annotations

        all_values = [v for cands in gap_candidates for v in cands]
        spacings: List[Optional[float]] = [None] * n_gaps

        if all_values:
            counts   = Counter(all_values)
            modal_mm = float(counts.most_common(1)[0][0])

            gap_pxs       = [abs(line_positions[i + 1] - line_positions[i])
                             for i in range(n_gaps)]
            median_gap_px = sorted(gap_pxs)[len(gap_pxs) // 2]

            logger.debug(
                f"{axis}-axis: modal annotation = {modal_mm:.0f} mm, "
                f"median gap = {median_gap_px:.1f} px "
                f"(from {len(all_values)} candidates across {n_gaps} gaps)"
            )

            for i, cands in enumerate(gap_candidates):
                if not cands:
                    continue
                # Expected mm for this specific gap (handles non-uniform grids)
                expected_mm = modal_mm * gap_pxs[i] / max(median_gap_px, 1.0)
                plausible   = [v for v in cands
                               if abs(v - expected_mm) / max(expected_mm, 1.0) <= PLAUS_TOL]
                if plausible:
                    spacings[i] = min(plausible, key=lambda v: abs(v - expected_mm))
                else:
                    logger.debug(
                        f"{axis}-axis gap {i}: annotation(s) {cands} rejected as "
                        f"implausible (expected ≈{expected_mm:.0f} mm) — will infer"
                    )

        # NOTHING IS SUBSTITUTED FOR AN UNREAD BAY. A bay whose dimension is not
        # printed has no known width, and the constant that used to be filled in
        # here (FALLBACK_BAY_MM = 8400) turned a 31 px gap in a legend column
        # into 8400 mm — an 8x scale error that then extrapolated a wall 490 m
        # off the bottom of a plan whose true depth is 61 m. `trim_to_read_bays`
        # is what the caller does with the Nones.
        missing = [i for i, v in enumerate(spacings) if v is None]
        if missing:
            logger.warning(
                f"{len(missing)}/{n_gaps} {axis}-axis bay(s) carry no printed "
                f"dimension — they will not be given one"
            )
        return [None if v is None else float(v) for v in spacings]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _compute_px_per_mm(
        self, line_positions: List[float], spacings_mm: List[float]
    ) -> float:
        if len(line_positions) < 2 or not spacings_mm:
            return 150.0 / 25.4
        ratios = [
            abs(line_positions[i + 1] - line_positions[i]) / sp
            for i, sp in enumerate(spacings_mm) if sp > 0
        ]
        return float(np.mean(ratios)) if ratios else (150.0 / 25.4)

    def _interp_world(
        self, pos: float, lines: List[float], spacings: List[float]
    ) -> float:
        """Pixel position -> page-local mm, by piecewise-linear grid interpolation.

        Delegates to `grid_coords.interp_sorted`, which was already the tested
        implementation of this contract. The copy that lived here was a second,
        divergent one and it was ASYMMETRIC at the two ends:

          * left of the first grid line it extrapolated without bound, so a
            detection in the sheet margin landed metres outside the building —
            measured on job d1a772db, walls at **x = -121542 mm** on a plan
            92 m wide;
          * right of the LAST grid line its extrapolation term was guarded by
            `idx < len(lines) - 1`, which is false exactly there, so every
            position beyond the last line collapsed onto it. 283 walls in that
            job were pinned at precisely x = 92400 — distinct walls stacked onto
            one line, which is not a rounding error but a loss of geometry.

        Together those put 30.5% of that job's walls outside the gridded area,
        which is what "the walls do not line up with the drawing" looked like
        from Revit. Interpolation is monotonic across the whole axis now, so the
        transform is at least invertible; keeping non-building detections out of
        the model is a separate job and belongs to the caller.
        """
        if not lines:
            return 0.0
        world = cumulative_zero(list(spacings or []))
        if len(world) < len(lines):
            # Fewer spacings than lines: hold the last known coordinate rather
            # than invent bays, and let interp_sorted's duplicate-x guard handle
            # the flat tail.
            world = world + [world[-1]] * (len(lines) - len(world))
        return interp_sorted(pos, list(lines), world[:len(lines)])

    def _estimate_page_bounds(self, paths: List[Dict]):
        xs0, ys0, xs1, ys1 = [], [], [], []
        for p in paths:
            r = p.get("rect")
            if r is None:
                continue
            try:
                if hasattr(r, 'x0'):
                    x0, y0, x1, y1 = float(r.x0), float(r.y0), float(r.x1), float(r.y1)
                else:
                    x0, y0, x1, y1 = float(r[0]), float(r[1]), float(r[2]), float(r[3])
                xs0.append(x0); ys0.append(y0)
                xs1.append(x1); ys1.append(y1)
            except Exception:
                continue
        if not xs0:
            return 0.0, 0.0, 3370.0, 2384.0
        return min(xs0), min(ys0), max(xs1) - min(xs0), max(ys1) - min(ys0)

    @staticmethod
    def _make_alpha_defaults(n: int) -> List[str]:
        """A, B, …, Z, AA, BB, CC, DD, … (double-same-letter after Z)."""
        result = []
        for i in range(n):
            if i < 26:
                result.append(chr(65 + i))
            else:
                c = chr(65 + (i - 26))
                result.append(c + c)
        return result

    # ------------------------------------------------------------------
    # Fallback
    # ------------------------------------------------------------------

    def _fallback_grid(self, img_w: int, img_h: int) -> Dict:
        """Uniform fallback grid using fixed defaults (no interactive prompt — web server context)."""
        n_x, n_y = 42, 30

        logger.warning(f"Using fallback grid: {n_x} V × {n_y} H lines")

        x_lines = [round(img_w * i / (n_x - 1)) for i in range(n_x)]
        y_lines = [round(img_h * i / (n_y - 1)) for i in range(n_y)]
        sp_x    = [float(DEFAULT_BAY_MM)] * (n_x - 1)
        sp_y    = [float(DEFAULT_BAY_MM)] * (n_y - 1)

        return {
            "x_lines_px":            x_lines,
            "y_lines_px":            y_lines,
            "x_labels":              [str(i + 1) for i in range(n_x)],
            "y_labels":              self._make_alpha_defaults(n_y),
            "x_spacings_mm":         sp_x,
            "y_spacings_mm":         sp_y,
            "origin_px":             (x_lines[0], y_lines[0]),
            "px_per_mm_x":           img_w / ((n_x - 1) * DEFAULT_BAY_MM),
            "px_per_mm_y":           img_h / ((n_y - 1) * DEFAULT_BAY_MM),
            "pixels_per_mm":         (img_w / ((n_x - 1) * DEFAULT_BAY_MM) +
                                      img_h / ((n_y - 1) * DEFAULT_BAY_MM)) / 2.0,
            "page_rotation":         0,
            "has_grid":              False,
            "source":                "fallback",
            "scale_string":          "fallback-grid",
            "grid_confidence":       0.0,
            "grid_confidence_label": "Fallback",
            "grid_trusted":          False,
        }

