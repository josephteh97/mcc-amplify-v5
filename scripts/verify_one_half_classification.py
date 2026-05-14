"""Standalone verification: reproduce notebook column-pair-policy-v3.ipynb Step 6
classification (1 on-grid + 1 off-grid expected) on the PRODUCTION extractor +
production joint detector + production policy, and dump every candidate that
reaches the one-half classifier.

Usage: python scripts/verify_one_half_classification.py
"""
from __future__ import annotations

import asyncio
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.services.column_pair_policy import (
    D_CS_THRESHOLD_MM,
    GridAxes,
    GridAxis,
    _bbox_intersects_joint_corridor,
    _build_candidates,
    _centroid_to_grid_intersection,
    _column_half_extents,
    _grid_label,
    _match_flagged_pairs,
    _nearest_joint_attachment,
    _OnJoint,
    _one_half_source_rect,
    _segment_tangents,
)
from backend.services.enlarged_plan_extractor import (
    FLAG_ORPHAN_ANNOTATION,
    FLAG_PAIR_HALF,
    extract_enlarged,
)
from backend.services.intelligence.grid_coords import page_xy_grids_mm
from backend.services.grid_detector import GridDetector
from backend.services.pdf_processing.processors import (
    StreamingProcessor,
    VectorProcessor,
)

PDF_DIR = Path("/home/jiezhi/Documents/FLOOR FRAMING PLANS")
PDF_00 = PDF_DIR / "TGCH-TD-S-200-L3-00.pdf"
ENLARGED_PDFS = [PDF_DIR / f"TGCH-TD-S-200-L3-0{i}.pdf" for i in (1, 2, 3, 4)]
JOINTS_PKL = Path("/home/jiezhi/Documents/mcc-debug/column pair policy/.joints_00.pkl")


async def main():
    print("Loading -00 overall plan + grid…")
    vp = VectorProcessor()
    sp = StreamingProcessor()
    vd_00 = vp.extract(str(PDF_00))
    img_00 = await sp.render_safe(str(PDF_00), dpi=300)
    grid_00 = GridDetector().detect(vd_00, img_00)

    print("Extracting enlarged plans (production extractor)…")
    enlarged_results = await asyncio.gather(
        *[extract_enlarged(p) for p in ENLARGED_PDFS]
    )
    for er in enlarged_results:
        if er.rejected:
            print(f"  {er.pdf_name}: REJECTED ({er.rejected})")
        else:
            n_orphan = sum(
                1 for c in er.columns if FLAG_ORPHAN_ANNOTATION in c.flags
            )
            n_pair_half = sum(
                1 for c in er.columns if FLAG_PAIR_HALF in c.flags
            )
            print(
                f"  {er.pdf_name}: {len(er.columns)} cols "
                f"({n_orphan} orphan, {n_pair_half} pair-half)"
            )

    print(f"Loading pickled joints from {JOINTS_PKL}…")
    with JOINTS_PKL.open("rb") as f:
        joints_pkl = pickle.load(f)
    print(f"  pickled: {len(joints_pkl)} joint(s):")
    for j in joints_pkl:
        poly = j["polyline_mm"]
        print(
            f"    {j['label_text']!r}: {len(poly)} pts, "
            f"{j['total_mm']:.0f}mm; first 3 pts="
            f"{[(round(p[0]), round(p[1])) for p in poly[:3]]}"
        )

    print("Running PRODUCTION joint detector…")
    from backend.services.construction_joint_detector import (
        detect_construction_joints,
    )

    joints_prod = await detect_construction_joints(
        enlarged_results=enlarged_results,
        overall_grid_info=grid_00,
    )
    # Normalise prod joints to dict form (same as policy entrypoint does)
    joints_prod_d = [
        j if isinstance(j, dict)
        else {
            "label_text": getattr(j, "label_text", ""),
            "polyline_mm": list(getattr(j, "polyline_mm", []) or []),
            "total_mm": float(getattr(j, "total_mm", 0.0)),
            "source_pages": list(getattr(j, "source_pages", []) or []),
        }
        for j in joints_prod
    ]
    print(f"  prod:    {len(joints_prod_d)} joint(s):")
    for j in joints_prod_d:
        poly = j["polyline_mm"]
        print(
            f"    {j['label_text']!r}: {len(poly)} pts, "
            f"{j['total_mm']:.0f}mm; first 3 pts="
            f"{[(round(p[0]), round(p[1])) for p in poly[:3]]}"
        )

    # Decide which joints to use for this run; print both runs separately so
    # we can see exactly where the divergence lives.
    runs = [("PICKLED joints", joints_pkl), ("PROD joints", joints_prod_d)]

    x_mm, y_mm = page_xy_grids_mm(grid_00)
    axes = GridAxes(
        x_mm=x_mm,
        y_mm=y_mm,
        x_labels=grid_00.get("x_labels") or [],
        y_labels=grid_00.get("y_labels") or [],
    )
    print(f"  axes: {len(x_mm)} V-lines × {len(y_mm)} H-lines")

    print("\n=== Step 4: candidate enumeration ===")
    candidates = _build_candidates(enlarged_results, grid_00)
    print(f"Total candidates: {len(candidates)}")

    print("\n=== Step 4b: flag-based pair consumption ===")
    flag_pairs, matched_flag_idx = _match_flagged_pairs(candidates, axes)
    remaining = [c for i, c in enumerate(candidates) if i not in matched_flag_idx]
    print(f"flag-based pairs: {len(flag_pairs)}; remaining: {len(remaining)}")

    for run_name, joints_00 in runs:
        print(f"\n{'=' * 60}\n=== {run_name}: {len(joints_00)} joint(s) ===\n{'=' * 60}")
        _run_one(remaining, joints_00, axes)


def _run_one(remaining, joints_00, axes):
    import math

    print("\n=== Step 5: joint-corridor filter ===")
    joint_tangents = [_segment_tangents(j["polyline_mm"]) for j in joints_00]
    on_joint: list[_OnJoint] = []
    for c in remaining:
        if not _bbox_intersects_joint_corridor(
            c.bbox_mm_00, joints_00, joint_tangents
        ):
            continue
        _, ji, si, foot = _nearest_joint_attachment(
            c.cx_mm_00, c.cy_mm_00, joints_00
        )
        on_joint.append(
            _OnJoint(
                page=c.page,
                col=c.col,
                cx_mm_00=c.cx_mm_00,
                cy_mm_00=c.cy_mm_00,
                bbox_mm_00=c.bbox_mm_00,
                joint_idx=ji,
                joint_seg_idx=si,
                joint_foot_mm=foot,
                joint_label=joints_00[ji]["label_text"],
                tangent=joint_tangents[ji][si],
            )
        )
    print(f"on-joint candidates: {len(on_joint)}")
    for c in on_joint:
        is_orphan = FLAG_ORPHAN_ANNOTATION in c.col.flags
        is_pair_half = FLAG_PAIR_HALF in c.col.flags
        print(
            f"  {c.page} {c.col.label!r} dim=({c.col.dim_x_mm},{c.col.dim_y_mm}) "
            f"centre=({c.cx_mm_00:.0f},{c.cy_mm_00:.0f}) "
            f"foot=({c.joint_foot_mm[0]:.0f},{c.joint_foot_mm[1]:.0f}) "
            f"tan=({c.tangent[0]:+.2f},{c.tangent[1]:+.2f}) "
            f"orphan={is_orphan} pair_half={is_pair_half}"
        )

    print("\n=== Step 6: one-half classification ===")
    one_halves = [c for c in on_joint if FLAG_PAIR_HALF not in c.col.flags]
    print(f"one-halves: {len(one_halves)}")

    n_on, n_off = 0, 0
    for c in one_halves:
        is_orphan = FLAG_ORPHAN_ANNOTATION in c.col.flags
        rect = _one_half_source_rect(c)
        test = _centroid_to_grid_intersection(rect, axes)
        cx_src, cy_src = test.centre_mm
        Ix, Iy = test.intersection_mm
        ix, iy = test.intersection_idx
        d_CI = math.hypot(Ix - cx_src, Iy - cy_src)
        ratio = d_CI / test.d_CS_mm if test.d_CS_mm > 0 else float("inf")
        verdict = "ON-GRID" if test.d_CS_mm < D_CS_THRESHOLD_MM else "OFF-GRID"
        if verdict == "ON-GRID":
            n_on += 1
        else:
            n_off += 1
        src_label = "estimate" if is_orphan else "bbox"
        v_label = _grid_label(axes.x_labels, ix)
        h_label = _grid_label(axes.y_labels, iy)
        print(
            f"  {c.page} {c.col.label!r} [{src_label}] on {c.joint_label!r}: "
            f"dims=({c.col.dim_x_mm},{c.col.dim_y_mm}) "
            f"src=({cx_src:.0f},{cy_src:.0f}) "
            f"intersection {v_label}/{h_label} "
            f"d_CI={d_CI:.0f}mm d_CS={test.d_CS_mm:.0f}mm "
            f"({test.side_axis.value}) ratio={ratio:.2f} → {verdict}"
        )

    print(f"\n*** RESULT: {n_on} on-grid + {n_off} off-grid ***")
    print(f"(notebook expects: 1 on-grid + 1 off-grid)")


if __name__ == "__main__":
    asyncio.run(main())
