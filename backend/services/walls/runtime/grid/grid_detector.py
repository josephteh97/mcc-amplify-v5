"""Image-based structural-grid detector.

Adapted from the PDF detector at /home/jiezhi/Documents/test-grid-detector/grid_detector.py.
The load-bearing, raster-only core is reused verbatim in spirit:

  * ``chain_dash_score`` — the alternating long-dash/short-dot bimodal run-length test that
    separates real grid centerlines from solid page borders and dimension dashes.
  * ``find_peaks`` — greedy 1D clustering used to merge near-duplicate line positions.

What is REPLACED: the reference seeds line candidates from the PDF text layer (bubble
labels) and renders the page with PyMuPDF. We have no PDF and no text layer, so candidates
come from **image projection profiles** (columns/rows with enough ink to span the drawing),
and each candidate is confirmed by the same hard chain-dash gate. There is no soft fallback:
a column/row that fails the chain-dash test never becomes a grid axis.

In construction the structural grid *is* the coordinate system, so these axes are the anchor
that orthogonal wall regularization snaps to. Output is in the input image's pixel frame.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

import cv2
import numpy as np
from scipy.ndimage import maximum_filter1d

# --- chain-dash constants (ported from the reference detector) ---
CHAIN_DASH_MIN_RUNS = 12  # solid line = 1 run; border ticks = few; centerline = many
CHAIN_DASH_MIN_BIMOD = 2.0  # min long-median/short-median ratio (uniform dashes ~1.0)
CHAIN_DASH_MAX_BIMOD = 12.0  # above this, one giant run dwarfs the rest — not chain-dash
CHAIN_DASH_FLOOR = 0.40  # score below this fails the gate

# --- image-candidate constants ---
BIN_THRESHOLD = 235  # ink/grid <= this; keeps light-gray centerlines (do not lower)
MIN_SPAN_FRAC = 0.25  # a grid line must span at least this fraction of the perpendicular dim
PROFILE_DILATE = 3  # max-filter window over the ink profile (keeps thin-line peaks)
PEAK_TOL_PX = 4  # merge candidate positions within this many px into one axis
STRIP_HALF_WIDTH = 2  # half-width (px) of the band sampled along a candidate line

# --- grid trust (E4: is this grid solid enough to reject geometry outside it?) ---
# A legend column, a key plan or a drawing-notes block can all present as a run of
# parallel lines. Culling walls against one of those deletes the building. These are the
# conditions under which the detected axes may be used to reject anything at all.
TRUST_MIN_LINES = 4  # per axis; below this the word "grid" means nothing
TRUST_MIN_SPAN = 0.35  # each axis must cover this fraction of the image; a grid rings the plan
CHAIN_DASH_TRUST_TARGET = 0.60  # "clearly a centerline", against CHAIN_DASH_FLOOR's "could be"


# ─────────────────────────────────────────────────────────────────────────────
# Reused raster-only core
# ─────────────────────────────────────────────────────────────────────────────
def find_peaks(vals: Sequence[float], tol: float, min_count: int = 1):
    """Greedy 1D peak finder — merge dense centers in a 1D distribution.

    Walks values in ascending order; for each unclaimed value gathers everything within
    ``tol``, recentres on the cluster mean, re-gathers, and claims members exclusively.
    Returns ``[(center, member_indices), ...]`` for clusters with >= ``min_count`` members.
    """
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    used = [False] * len(vals)
    peaks = []
    for idx in order:
        if used[idx]:
            continue
        c0 = vals[idx]
        members = [i for i in range(len(vals)) if not used[i] and abs(vals[i] - c0) <= tol]
        if len(members) < min_count:
            continue
        new_c = sum(vals[i] for i in members) / len(members)
        members = [i for i in range(len(vals)) if not used[i] and abs(vals[i] - new_c) <= tol]
        if len(members) >= min_count:
            for m in members:
                used[m] = True
            peaks.append((new_c, members))
    return peaks


def chain_dash_score(strip_1d: Sequence[int]) -> float:
    """Score how chain-dashed (centerline) a 1D binary signal is, in [0, 1].

    Three hard checks reject everything that is not a chain-dash centerline: enough dark
    runs (rejects solid lines and tick marks), bimodal run lengths (rejects uniform dashes
    and one-giant-run), and alternation (rejects clustered glyph runs). See the reference
    detector for the full rationale.
    """
    arr = np.asarray(strip_1d, dtype=np.uint8)
    if arr.size == 0:
        return 0.0
    edges = np.flatnonzero(np.diff(np.r_[0, arr, 0]))
    run_lens = np.diff(edges)
    run_vals = arr[edges[:-1]]
    dark_runs = run_lens[run_vals != 0]

    if dark_runs.size < CHAIN_DASH_MIN_RUNS:
        return 0.0

    sorted_runs = np.sort(dark_runs)
    half = sorted_runs.size // 2
    short_med = max(float(np.median(sorted_runs[:half])), 1.0)
    long_med = float(np.median(sorted_runs[half:]))
    bimodality = long_med / short_med
    if bimodality < CHAIN_DASH_MIN_BIMOD or bimodality > CHAIN_DASH_MAX_BIMOD:
        return 0.0

    labels = (dark_runs > np.median(dark_runs)).astype(np.int8)
    transitions = int(np.count_nonzero(np.diff(labels)))
    alt_score = transitions / max(labels.size - 1, 1)

    bimod_score = min(
        (bimodality - CHAIN_DASH_MIN_BIMOD) / (CHAIN_DASH_MAX_BIMOD - CHAIN_DASH_MIN_BIMOD),
        1.0,
    )
    return 0.5 * bimod_score + 0.5 * alt_score


# ─────────────────────────────────────────────────────────────────────────────
# Image-based candidate generation (replaces PDF text-layer seeding)
# ─────────────────────────────────────────────────────────────────────────────
def _binarize(image: np.ndarray) -> np.ndarray:
    """Return a uint8 {0,1} ink mask. Ink/grid pixels are <= BIN_THRESHOLD.

    Auto-inverts dark-background images so "ink" semantics stay direction-stable, matching
    the reference detector's behaviour.
    """
    gray = image
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    gray = gray.astype(np.uint8)
    if float(np.median(gray)) < 128:  # dark background -> invert so background is bright
        gray = 255 - gray
    ink = (gray <= BIN_THRESHOLD).astype(np.uint8)
    return ink


def _envelope(profile: np.ndarray, window: int) -> np.ndarray:
    """Max-filter the profile so a thin (1px) or slightly-off line keeps its peak height
    while still registering across the couple of columns it may smear over."""
    if window <= 1:
        return profile
    return maximum_filter1d(profile, size=window, mode="nearest")


def _candidate_positions(profile: np.ndarray, span: int) -> List[float]:
    """Positions whose ink profile spans enough of the drawing, clustered into axes."""
    thresh = MIN_SPAN_FRAC * span
    above = [int(i) for i, v in enumerate(profile) if v >= thresh]
    if not above:
        return []
    return [c for c, _ in find_peaks(above, PEAK_TOL_PX, min_count=1)]


def _confirm_vertical(ink: np.ndarray, x: float) -> float:
    h, w = ink.shape
    xi = int(round(x))
    lo, hi = max(0, xi - STRIP_HALF_WIDTH), min(w, xi + STRIP_HALF_WIDTH + 1)
    strip = ink[:, lo:hi].max(axis=1)  # 1D along y
    return chain_dash_score(strip)


def _confirm_horizontal(ink: np.ndarray, y: float) -> float:
    h, w = ink.shape
    yi = int(round(y))
    lo, hi = max(0, yi - STRIP_HALF_WIDTH), min(h, yi + STRIP_HALF_WIDTH + 1)
    strip = ink[lo:hi, :].max(axis=0)  # 1D along x
    return chain_dash_score(strip)


def grid_trust(
    v_lines: Sequence[float], h_lines: Sequence[float],
    v_scores: Sequence[float], h_scores: Sequence[float],
    img_w: float, img_h: float,
) -> Tuple[float, str]:
    """Confidence that these axes are a structural grid, from evidence already computed.

    Three factors, each answering "could this be a legend rather than a grid":

      * **quality** — the median ``chain_dash_score`` of the confirmed lines. A real
        centerline alternates long dash / short dot; a legend rule does not.
      * **line count** — a legend column can be long, but four lines per axis is the floor
        below which there is no grid.
      * **span** — the grid rings the plan. mcc-amplify-v5's job ``d1bf265f`` mistook a
        legend covering 7% of the page height for a grid; the real one covered 70%.

    Product, not a mean — the factors are conjunctive, and averaging lets two good ones
    carry the one saying "legend". Ported with its reasoning from v5's ``grid_trust``,
    substituting chain-dash quality for v5's completeness factor (which reads printed bay
    dimensions we do not OCR).

    The count and span factors are ALSO hard conditions: below either threshold this
    returns 0.0 outright rather than a small number. Clamped factors saturate at exactly
    their threshold, so a product alone would let one strong factor carry a three-line
    "grid" over a cull floor. Since every accepted line already scored at least
    ``CHAIN_DASH_FLOOR``, quality can never fall below 0.40/0.60 = 0.67 on its own — which
    means **the two hard conditions are what actually decide whether culling is allowed**,
    and the returned number is reported evidence rather than a second, independent gate.

    Returns ``(confidence, label)``; the label vocabulary is v5's: High / Medium / Low /
    Fallback.
    """
    nv, nh = len(v_lines), len(h_lines)
    if nv < TRUST_MIN_LINES or nh < TRUST_MIN_LINES:
        return 0.0, "Fallback"

    span_x = (max(v_lines) - min(v_lines)) / max(img_w, 1.0)
    span_y = (max(h_lines) - min(h_lines)) / max(img_h, 1.0)
    if span_x < TRUST_MIN_SPAN or span_y < TRUST_MIN_SPAN:
        return 0.0, "Fallback"

    scores = sorted(list(v_scores) + list(h_scores))
    if not scores:
        return 0.0, "Fallback"
    n = len(scores)
    med = scores[n // 2] if n % 2 else (scores[n // 2 - 1] + scores[n // 2]) / 2.0

    quality = min(1.0, med / CHAIN_DASH_TRUST_TARGET)
    count = min(1.0, min(nv, nh) / TRUST_MIN_LINES)
    span = min(1.0, min(span_x, span_y) / TRUST_MIN_SPAN)

    conf = quality * count * span
    label = ("High" if conf >= 0.85 else
             "Medium" if conf >= 0.60 else
             "Low" if conf > 0.0 else "Fallback")
    return round(conf, 3), label


def detect_grid_axes(image: np.ndarray) -> Dict[str, object]:
    """Detect orthogonal structural-grid axes from a floor-plan image.

    Returns ``{"v_lines": [x, ...], "h_lines": [y, ...]}`` in the image pixel frame, plus
    the evidence behind them: ``v_scores`` / ``h_scores`` (the confirming chain-dash score
    of each line, index-aligned), ``trust`` / ``trust_label`` (see ``grid_trust``) and
    ``image_size_px``. Only candidates that pass the hard chain-dash gate are returned; if
    none pass on an axis, that axis list is empty (regularization simply becomes a no-op
    there). There is no soft fallback that accepts a non-chain-dash line.

    The extra keys are additive: ``io/serialize.py`` writes only ``v_lines``/``h_lines``
    into the JSON contract, so neither renderer sees them.
    """
    ink = _binarize(image)
    h, w = ink.shape

    col_profile = _envelope(ink.sum(axis=0).astype(float), PROFILE_DILATE)
    row_profile = _envelope(ink.sum(axis=1).astype(float), PROFILE_DILATE)

    # The score is kept, not just compared to the floor: it is the only evidence we have
    # about how grid-like these lines are, and E4 needs it to decide whether it may cull.
    v_conf = sorted((x, _confirm_vertical(ink, x)) for x in _candidate_positions(col_profile, span=h))
    h_conf = sorted((y, _confirm_horizontal(ink, y)) for y in _candidate_positions(row_profile, span=w))
    v_lines = [x for x, s in v_conf if s >= CHAIN_DASH_FLOOR]
    v_scores = [s for _, s in v_conf if s >= CHAIN_DASH_FLOOR]
    h_lines = [y for y, s in h_conf if s >= CHAIN_DASH_FLOOR]
    h_scores = [s for _, s in h_conf if s >= CHAIN_DASH_FLOOR]

    trust, trust_label = grid_trust(v_lines, h_lines, v_scores, h_scores, float(w), float(h))
    return {
        "v_lines": v_lines, "h_lines": h_lines,
        "v_scores": v_scores, "h_scores": h_scores,
        "trust": trust, "trust_label": trust_label,
        "image_size_px": (int(w), int(h)),
    }
