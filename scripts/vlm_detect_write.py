#!/usr/bin/env python3
"""
VLM interactive detection — STEP 2 of 2: map per-tile boxes → the detections file.

Takes boxes noted in TILE-LOCAL pixels (what you read off each tile image),
adds each tile's offset to put them in full-render pixels, dedups the overlap
seams (per-type NMS), and writes vlm_detections.json — the file the pipeline
loads when DETECTION_BACKEND=vlm and VLM_SOURCE=interactive.

Boxes JSON format (either or both keys):
    {
      "tiles":  { "0": [ {"type":"column","bbox":[x1,y1,x2,y2]}, ... ],
                   "3": [ {"type":"wall","bbox":[...],"endpoints":[[x,y],[x,y]]} ] },
      "global": [ {"type":"slab","bbox":[x1,y1,x2,y2]} ]        # already full-render px
    }
bbox is [x1,y1,x2,y2]; tile boxes are tile-local, global boxes are full-render.
Optional per-box: confidence, endpoints, thickness, outline, structural, id.

Usage:
    python scripts/vlm_detect_write.py --index vlm_prep/<name>/tiles_index.json \
        --boxes my_boxes.json --out backend/data/jobs/<job_id>/vlm_detections.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.services.vlm.detector import nms_merge, _norm_type, _sanitize_box  # noqa: E402


def _shift_points(pts, dx, dy):
    return [[p[0] + dx, p[1] + dy] for p in pts]


def _emit(raw: dict, dx: int, dy: int, W: int, H: int, idx: int):
    etype = _norm_type(raw.get("type"))
    bbox = raw.get("bbox")
    if not etype or bbox is None:
        return None
    gbox = [bbox[0] + dx, bbox[1] + dy, bbox[2] + dx, bbox[3] + dy]
    box = _sanitize_box(gbox, W, H)
    if box is None:
        return None
    det = {"id": raw.get("id") or f"{etype}_{idx}", "type": etype, "bbox": box,
           "confidence": float(raw.get("confidence", 1.0))}
    for key in ("endpoints", "outline"):
        if raw.get(key):
            det[key] = _shift_points(raw[key], dx, dy)
    if raw.get("thickness") is not None:
        det["thickness"] = raw["thickness"]
    if raw.get("structural") is not None:
        det["structural"] = bool(raw["structural"])
    return det


def main() -> int:
    ap = argparse.ArgumentParser(description="Map per-tile boxes to vlm_detections.json")
    ap.add_argument("--index", required=True, help="tiles_index.json from vlm_detect_prep.py")
    ap.add_argument("--boxes", required=True, help="your boxes JSON (tile-local + optional global)")
    ap.add_argument("--out", required=True, help="output vlm_detections.json")
    ap.add_argument("--iou", type=float, default=0.45, help="NMS IoU threshold for seam dedup")
    args = ap.parse_args()

    index = json.loads(Path(args.index).read_text())
    W, H = index["image_size"]
    offsets = {t["index"]: (t["x0"], t["y0"]) for t in index["tiles"]}
    boxes = json.loads(Path(args.boxes).read_text())

    dets, idx = [], 0
    for tkey, raws in (boxes.get("tiles") or {}).items():
        dx, dy = offsets.get(int(tkey), (0, 0))
        for raw in raws:
            d = _emit(raw, dx, dy, W, H, idx)
            if d:
                dets.append(d); idx += 1
    for raw in (boxes.get("global") or []):
        d = _emit(raw, 0, 0, W, H, idx)
        if d:
            dets.append(d); idx += 1

    merged = nms_merge(dets, iou_thr=args.iou)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"image_size": [W, H], "detections": merged}, indent=2))

    by_type: dict[str, int] = {}
    for d in merged:
        by_type[d["type"]] = by_type.get(d["type"], 0) + 1
    print(f"wrote {len(merged)} detections ({len(dets)} before NMS) -> {out}")
    print("by type:", by_type)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
