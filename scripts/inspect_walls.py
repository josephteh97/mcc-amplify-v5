#!/usr/bin/env python3
"""
Wall inspection — how good is the wall detection, before anything is built from it.

Reads a job directory's `render.jpg`, `wall_mask.png` and `wall_results.json` —
all of which the pipeline already writes — and answers two questions the pipeline
never asked:

  * is the MASK trustworthy (or is the model out of its drawing family), and
  * do the emitted SEGMENTS represent that mask (or is it rubble).

Writes `wall_inspection.json` (machine-readable, the same dict the orchestrator
gate uses) and `wall_inspection.html` (the thing a person looks at: overlay,
metrics, and crops of the worst offenders).

Usage:
    python scripts/inspect_walls.py backend/data/jobs/<job_id>
    python scripts/inspect_walls.py --latest
    python scripts/inspect_walls.py --latest --strict     # warnings fail too

Exit codes:  0 = pass (or warn), 1 = fail, 2 = could not inspect.
`--strict` promotes warn to fail, for a gate that wants no surprises at all.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.walls.inspect import (  # noqa: E402
    WallInspectionThresholds, inspect, mask_metrics, trace_metrics,
)

JOBS_DIR = PROJECT_ROOT / "backend" / "data" / "jobs"
THUMB_W = 1400          # wide enough to see which wing is wrong, small enough to embed
CROP = 900              # px square around a worst-offender


def newest_job() -> Path:
    jobs = [p for p in JOBS_DIR.iterdir() if p.is_dir() and (p / "wall_mask.png").exists()]
    if not jobs:
        raise SystemExit(f"no job under {JOBS_DIR} has a wall_mask.png")
    return max(jobs, key=lambda p: (p / "wall_mask.png").stat().st_mtime)


def _downsample_mask(m: np.ndarray, factor: int) -> np.ndarray:
    """Max-pool, never `cv2.resize`. Walls are a few pixels wide; area or linear
    interpolation averages them away and the thumbnail then shows a healthier
    mask than the model produced."""
    h, w = m.shape
    hh, ww = h // factor * factor, w // factor * factor
    return m[:hh, :ww].reshape(hh // factor, factor, ww // factor, factor).max(axis=(1, 3))


def _png_data_uri(bgr: np.ndarray) -> str:
    import base64
    ok, buf = cv2.imencode(".png", bgr)
    if not ok:
        return ""
    return "data:image/png;base64," + base64.b64encode(buf).decode("ascii")


def _blend(bgr: np.ndarray, m: np.ndarray) -> np.ndarray:
    """Red wall mask over the drawing. Blends only masked pixels — a full-frame
    addWeighted would allocate two more copies of a 140-MP sheet."""
    out = bgr.copy()
    idx = m > 0
    px = out[idx].astype(np.uint16)
    px[:, 2] += 255
    out[idx] = (px // 2).astype(np.uint8)
    return out


def worst_blobs(mask: np.ndarray, thickness_px: float, k: int = 3) -> list[tuple[int, int]]:
    """Centres of the k fattest bodies in the mask — where "this is not a wall" is
    easiest to see. Returns [] when nothing is over-thick, so a healthy job gets
    no misleading "worst offender" panel."""
    from scipy.ndimage import distance_transform_edt, label

    depth = distance_transform_edt(mask > 0)
    fat = depth > thickness_px / 2.0
    if not fat.any():
        return []
    lab, n = label(fat)
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    centres = []
    for lb in np.argsort(sizes)[::-1][:k]:
        if sizes[lb] == 0:
            continue
        ys, xs = np.nonzero(lab == lb)
        centres.append((int(xs.mean()), int(ys.mean())))
    return centres


def render_html(job: Path, report: dict, render_bgr, mask, thresholds) -> str:
    h, w = mask.shape
    factor = max(1, int(np.ceil(w / THUMB_W)))
    thumb = _blend(cv2.resize(render_bgr, (w // factor, h // factor),
                              interpolation=cv2.INTER_AREA),
                   _downsample_mask(mask, factor))

    crops = []
    for cx, cy in worst_blobs(mask, thresholds.max_wall_thickness_px):
        x0, y0 = max(0, cx - CROP // 2), max(0, cy - CROP // 2)
        x1, y1 = min(w, x0 + CROP), min(h, y0 + CROP)
        pair = np.hstack([render_bgr[y0:y1, x0:x1],
                          _blend(render_bgr[y0:y1, x0:x1], mask[y0:y1, x0:x1])])
        crops.append((f"({cx}, {cy})", _png_data_uri(pair)))

    colour = {"pass": "#1a7f37", "warn": "#9a6700", "fail": "#cf222e"}[report["verdict"]]
    rows = "".join(
        f"<tr><td>{k}</td><td class=n>{v:.4f}</td></tr>"
        for block in ("mask", "traces") for k, v in report[block].items())
    finds = "".join(
        f"<li><b class='{f['severity']}'>{f['severity'].upper()}</b> "
        f"<code>{f['code']}</code> — {f['message']}<br>"
        f"<span class=n>measured {f['measured']} · limit {f['limit']}</span></li>"
        for f in report["findings"]) or "<li>Nothing flagged.</li>"
    crop_html = "".join(
        f"<figure><img src='{uri}'><figcaption>fattest body at {label} — "
        f"drawing (left) vs mask (right)</figcaption></figure>" for label, uri in crops)

    return f"""<!doctype html><meta charset=utf-8>
<title>Wall inspection — {job.name}</title>
<style>
 body{{font:14px/1.55 system-ui,sans-serif;margin:0 auto;padding:2rem;max-width:1500px;
      color:#1f2328;background:#fff}}
 h1{{font-size:1.4rem;margin:0 0 .2rem}} h2{{font-size:1.05rem;margin:2rem 0 .6rem}}
 .verdict{{display:inline-block;padding:.25rem .8rem;border-radius:999px;color:#fff;
          background:{colour};font-weight:600;letter-spacing:.04em}}
 table{{border-collapse:collapse;margin:.5rem 0}} td{{padding:.25rem .9rem .25rem 0}}
 tr:nth-child(odd){{background:#f6f8fa}} .n{{font-variant-numeric:tabular-nums;color:#57606a}}
 img{{max-width:100%;border:1px solid #d0d7de;border-radius:6px}}
 figure{{margin:1rem 0}} figcaption{{color:#57606a;font-size:.85rem;margin-top:.3rem}}
 ul{{padding-left:1.1rem}} li{{margin:.5rem 0}}
 .fail{{color:#cf222e}} .warn{{color:#9a6700}} code{{background:#eff1f3;padding:.1rem .3rem;
      border-radius:4px}}
 .caveat{{color:#57606a;font-size:.85rem;border-left:3px solid #d0d7de;padding-left:.8rem}}
</style>
<h1>Wall inspection <span class=verdict>{report['verdict']}</span></h1>
<p class=n>job {job.name} · {w}×{h} px</p>
<h2>What is wrong</h2><ul>{finds}</ul>
<h2>The whole sheet</h2><img src="{_png_data_uri(thumb)}">
{('<h2>Where it is worst</h2>' + crop_html) if crops else ''}
<h2>Measurements</h2><table>{rows}</table>
<p class=caveat>Thresholds are provisional — calibrated on one bad job and one training
set, present so the gate has a number to fail on rather than because the number is
settled. They live in <code>WallInspectionThresholds</code>; retune as real jobs
accumulate.</p>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", nargs="?", type=Path, help="job directory")
    ap.add_argument("--latest", action="store_true", help="inspect the newest job instead")
    ap.add_argument("--strict", action="store_true", help="treat warnings as failures")
    ap.add_argument("--quiet", action="store_true", help="write the files, print only the verdict")
    args = ap.parse_args()

    if not args.job and not args.latest:
        ap.error("give a job directory or --latest")
    job = newest_job() if args.latest else args.job
    mask_p, res_p, render_p = job / "wall_mask.png", job / "wall_results.json", job / "render.jpg"
    for p in (mask_p, res_p):
        if not p.exists():
            print(f"ERROR: {p} not found — this job has no wall artefacts", file=sys.stderr)
            return 2

    mask = cv2.imread(str(mask_p), cv2.IMREAD_GRAYSCALE)
    render_bgr = cv2.imread(str(render_p)) if render_p.exists() else None
    segments = json.loads(res_p.read_text()).get("segments", [])
    thresholds = WallInspectionThresholds()

    rgb = cv2.cvtColor(render_bgr, cv2.COLOR_BGR2RGB) if render_bgr is not None else None
    report = inspect(mask_metrics(mask, rgb, thresholds),
                     trace_metrics(segments, mask, thresholds), thresholds).to_dict()

    (job / "wall_inspection.json").write_text(json.dumps(report, indent=2) + "\n")
    if render_bgr is not None:
        (job / "wall_inspection.html").write_text(
            render_html(job, report, render_bgr, mask, thresholds))

    if not args.quiet:
        print(f"\n  verdict: {report['verdict'].upper()}   ({job.name})\n")
        for block in ("mask", "traces"):
            for k, v in report[block].items():
                print(f"    {k:32s} {v:12.4f}")
            print()
        for f in report["findings"]:
            print(f"  {f['severity'].upper():4s} {f['code']}: {f['message']}")
            print(f"       measured {f['measured']}, limit {f['limit']}")
    else:
        print(report["verdict"])
    print(f"\n  wrote {job / 'wall_inspection.json'}")
    if render_bgr is not None:
        print(f"  wrote {job / 'wall_inspection.html'}")

    if report["verdict"] == "fail" or (args.strict and report["verdict"] == "warn"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
