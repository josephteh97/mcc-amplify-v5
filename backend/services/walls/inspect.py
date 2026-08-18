"""Wall-detection inspection: is this mask trustworthy enough to build 3D from?

Two questions fail separately and nothing in the pipeline told them apart, so
this module answers them separately:

  1. **Is the mask any good?** — a UNet applied to a drawing family it was never
     trained on does not fail loudly. It floods room interiors and hatches and
     returns a mask that looks plausible at sheet zoom. Measured on job d1a772db:
     only 28.5% of the mask sat on ink. The checkpoint scored F1 0.000 on four of
     the six sheets in the training repo's own held-out split, and 0.925 on the
     one family it had seen.

     **`ink_share` is the metric that ranks checkpoints here, and it is why this
     module exists.** On that sheet the narrowly-trained cloud checkpoint scores
     ink 0.345 / orthogonal 0.921 / 2 findings, and the broadly-trained 6 Aug one
     scores ink 0.099 / orthogonal 0.658 / 4 findings — the opposite of what
     their training-set F1 numbers predict. No aggregate in either repo showed
     that; this did.

  2. **Do the segments represent the mask?** — the vectorizer can shatter a good
     mask into rubble. Same job: 3247 segments / 4037 junctions, median segment
     length 48 px (~400 mm at 1:100), 36% with no confident thickness. Every one
     of those becomes a Revit wall.

Both are computed from artefacts the pipeline already writes (`render.jpg`,
`wall_mask.png`, `wall_results.json`), so this runs post-hoc on any past job as
well as in-line before Stage 6.

Pure functions only — no file I/O, no logging side effects. `scripts/
inspect_walls.py` is the driver and `orchestrator` the in-line caller.

THRESHOLDS ARE PROVISIONAL. They are calibrated on one bad job and one training
set; they are here so the gate has a number to fail on, not because the number
is settled. `WallInspectionThresholds` is a dataclass for exactly that reason —
retune it as real jobs accumulate, and move the defaults when the evidence does.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


# ── thresholds ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class WallInspectionThresholds:
    """What counts as "wrong enough to stop". Every field is a verdict boundary."""

    # -- mask health --
    # A wall body is bounded by two drawn lines, so no interior pixel is further
    # than half a wall thickness from the mask edge. A pixel deeper than this is
    # inside a blob, not a wall — a filled room, a flooded hatch, a title block.
    max_wall_thickness_px: float = 90.0        # ~760 mm at 1:100 / 300 DPI
    max_blob_share: float = 0.15               # fail above this fraction of blob pixels

    # Colour share is REPORTED, not gated. Measured across three checkpoints on
    # one sheet it does not discriminate at all — 0.258 for the best model,
    # 0.366 for the final-epoch one, 0.248 for a model whose mask is visibly
    # garbage. It tracks how much of the plan area is washed, which is a
    # property of the drawing. `min_ink_share` is the one that ranks masks.
    min_ink_share: float = 0.20     # good 0.345 / poor 0.283 / garbage 0.099

    # A mask covering this much of the page is flooding, whatever it looks like.
    max_mask_fraction: float = 0.12

    # -- vectorization fidelity --
    # Emitted centerlines, redrawn at their own thickness, should reproduce the
    # mask they came from. A low score means the vectorizer lost or invented.
    min_trace_iou: float = 0.45

    # A run shorter than this multiple of its own thickness is a stub, not a wall.
    # WARN, not fail, and the limit is set from an outcome rather than a hunch:
    # 0.509 built in Revit with zero pre-clash issues and four benign warnings,
    # so blocking at 0.35 was crying wolf. It separates weakly in any case —
    # 0.512 best / 0.569 final-epoch / 0.735 garbage — partly because the ratio
    # is contaminated by the thickness estimate: a 150 mm wall measured at
    # 339 mm halves its ratio without being any shorter.
    stub_length_ratio: float = 4.0
    max_stub_share: float = 0.60

    # Thickness drives the Revit wall type; unconfident falls back to 200 mm.
    min_thickness_confident_share: float = 0.55

    # Architectural plans are overwhelmingly orthogonal, and this one DOES
    # discriminate: 0.921 best / 0.833 final-epoch / 0.658 garbage. A low share
    # means the skeleton is following blob boundaries rather than walls.
    min_orthogonal_share: float = 0.70


# ── results ───────────────────────────────────────────────────────────────────

@dataclass
class Finding:
    """One named thing that is wrong, with the number that says so."""
    code: str
    severity: str          # "fail" | "warn"
    measured: float
    limit: float
    message: str


@dataclass
class WallInspection:
    mask_metrics: Dict[str, float] = field(default_factory=dict)
    trace_metrics: Dict[str, float] = field(default_factory=dict)
    findings: List[Finding] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return any(f.severity == "fail" for f in self.findings)

    @property
    def verdict(self) -> str:
        if self.failed:
            return "fail"
        return "warn" if self.findings else "pass"

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "mask": self.mask_metrics,
            "traces": self.trace_metrics,
            "findings": [asdict(f) for f in self.findings],
        }


# ── mask health ───────────────────────────────────────────────────────────────

def mask_metrics(
    mask: np.ndarray,
    image_rgb: Optional[np.ndarray] = None,
    thresholds: WallInspectionThresholds = WallInspectionThresholds(),
) -> Dict[str, float]:
    """Shape-and-placement statistics for a full-plan binary wall mask.

    `image_rgb` is optional so a mask can be inspected on its own; the colour and
    ink shares are simply absent when it is not supplied, rather than guessed.
    """
    from scipy.ndimage import distance_transform_edt

    m = mask > 0
    total = float(m.size)
    on = float(m.sum())
    out: Dict[str, float] = {
        "mask_fraction": on / total if total else 0.0,
        "mask_pixels": on,
    }
    if on == 0:
        # An empty mask is its own kind of wrong, and every ratio below would be
        # 0/0. Say so with a number the caller can act on rather than a NaN.
        out.update(blob_share=0.0, deepest_px=0.0)
        return out

    # 2*EDT at a pixel is the local thickness of the body it sits in. Deeper than
    # half the widest plausible wall => that body is not a wall.
    depth = distance_transform_edt(m)
    half = thresholds.max_wall_thickness_px / 2.0
    out["blob_share"] = float((depth > half).sum()) / on
    out["deepest_px"] = float(depth.max() * 2.0)

    if image_rgb is not None:
        import cv2

        hsv = cv2.cvtColor(image_rgb, cv2.COLOR_RGB2HSV)
        sat, val = hsv[:, :, 1], hsv[:, :, 2]
        ink = val < 128
        colour = (sat > 40) & (val > 150)
        out["ink_share"] = float((m & ink).sum()) / on
        out["colour_share"] = float((m & colour).sum()) / on
        out["paper_share"] = float((m & ~ink & ~colour).sum()) / on
    return out


# ── vectorization fidelity ────────────────────────────────────────────────────

def _render_segments(segments: Sequence[dict], shape: Tuple[int, int],
                     default_thickness_px: float) -> np.ndarray:
    """Redraw emitted centerlines at their own thickness, for comparison.

    Hand-rolled thickness via `cv2.line` width rather than a polygon fill: the
    question is only "does this cover the same pixels", and a stroke of width
    `thickness_px` is exactly what the segment claims to be.
    """
    import cv2

    canvas = np.zeros(shape, dtype=np.uint8)
    for s in segments:
        (x0, y0), (x1, y1) = s["endpoints"]
        t = float(s.get("thickness_px") or default_thickness_px)
        cv2.line(canvas, (int(round(x0)), int(round(y0))), (int(round(x1)), int(round(y1))),
                 color=1, thickness=max(1, int(round(t))))
    return canvas


def trace_metrics(
    segments: Sequence[dict],
    mask: Optional[np.ndarray] = None,
    thresholds: WallInspectionThresholds = WallInspectionThresholds(),
    default_thickness_px: float = 12.0,
) -> Dict[str, float]:
    """Fragmentation, confidence and mask-fidelity statistics for emitted segments."""
    out: Dict[str, float] = {"segment_count": float(len(segments))}
    if not segments:
        return out

    lengths = np.array([float(s.get("length_px", 0.0)) for s in segments])
    thick = np.array([float(s.get("thickness_px") or default_thickness_px) for s in segments])
    out["length_px_median"] = float(np.median(lengths))
    out["length_px_p90"] = float(np.percentile(lengths, 90))
    out["thickness_px_median"] = float(np.median(thick))

    # A run shorter than a few times its own width is a stub. Scaling by the
    # segment's own thickness keeps this meaningful across drawing scales, which
    # an absolute pixel floor would not.
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(thick > 0, lengths / thick, np.inf)
    out["stub_share"] = float((ratio < thresholds.stub_length_ratio).mean())

    if any("thickness_confident" in s for s in segments):
        out["thickness_confident_share"] = float(
            np.mean([bool(s.get("thickness_confident")) for s in segments]))
    if any("is_orthogonal" in s for s in segments):
        out["orthogonal_share"] = float(np.mean([bool(s.get("is_orthogonal")) for s in segments]))

    if mask is not None:
        m = mask > 0
        drawn = _render_segments(segments, m.shape, default_thickness_px) > 0
        inter = float((m & drawn).sum())
        union = float((m | drawn).sum())
        out["trace_iou"] = inter / union if union else 0.0
        out["mask_recall"] = inter / float(m.sum()) if m.sum() else 0.0
    return out


# ── verdict ───────────────────────────────────────────────────────────────────

def _check(findings: List[Finding], metrics: Dict[str, float], key: str,
           limit: float, direction: str, severity: str, code: str, message: str) -> None:
    """Append a finding when `metrics[key]` is on the wrong side of `limit`.

    A metric that is absent is not a pass — it is simply not checked, and the
    caller sees that in the metrics block. Guessing a value here is how a gate
    reports green on an input it never looked at.
    """
    if key not in metrics:
        return
    v = metrics[key]
    bad = v > limit if direction == "max" else v < limit
    if bad:
        findings.append(Finding(code=code, severity=severity, measured=round(v, 4),
                                limit=limit, message=message))


def inspect(
    mask_stats: Dict[str, float],
    trace_stats: Dict[str, float],
    thresholds: WallInspectionThresholds = WallInspectionThresholds(),
) -> WallInspection:
    """Turn the two metric blocks into named findings and one verdict."""
    f: List[Finding] = []
    T = thresholds

    _check(f, mask_stats, "blob_share", T.max_blob_share, "max", "fail", "mask_blobby",
           "Much of the mask is too thick to be a wall — filled rooms, flooded hatch or "
           "title-block artwork have been absorbed.")
    _check(f, mask_stats, "ink_share", T.min_ink_share, "min", "fail", "mask_not_on_ink",
           "Little of the mask sits on linework, so it is following room interiors "
           "rather than walls. This is the measurement that ranks one checkpoint "
           "against another: 0.345 for the deployed model against 0.099 for one whose "
           "mask is visibly blobs. `colour_share` is reported beside it as context and "
           "is deliberately not gated — it tracks how much of the plan is washed, and "
           "scores no worse on a good mask than a bad one.")
    _check(f, mask_stats, "mask_fraction", T.max_mask_fraction, "max", "fail", "mask_flooded",
           "The mask covers an implausible share of the page.")
    if mask_stats.get("mask_pixels", 1.0) == 0.0:
        f.append(Finding("mask_empty", "fail", 0.0, 0.0,
                         "The model returned no walls at all on this drawing."))

    _check(f, trace_stats, "trace_iou", T.min_trace_iou, "min", "fail", "traces_unfaithful",
           "Redrawing the emitted segments does not reproduce the mask they came from — "
           "the vectorizer lost walls, invented them, or mismeasured thickness.")
    _check(f, trace_stats, "stub_share", T.max_stub_share, "max", "warn", "traces_fragmented",
           "Many segments are shorter than a few times their own thickness. Worth "
           "knowing — each becomes its own Revit wall — but not a reason to stop: at "
           "0.509 the model built with no pre-clash issues at all.")
    _check(f, trace_stats, "thickness_confident_share", T.min_thickness_confident_share,
           "min", "warn", "thickness_unconfident",
           "Many segments have no confident thickness and will fall back to the 200 mm default.")
    _check(f, trace_stats, "orthogonal_share", T.min_orthogonal_share, "min", "fail",
           "traces_not_orthogonal",
           "Fewer segments are orthogonal than an architectural plan should produce — "
           "the skeleton is following blob boundaries rather than walls. Promoted to a "
           "failure because it discriminates where the two original gates did not.")

    return WallInspection(mask_metrics=mask_stats, trace_metrics=trace_stats, findings=f)
