"""VLM detection backend — see package docstring.

Output contract (identical to the YOLO/UNet agents, so everything downstream
in the orchestrator is untouched):

    {"id": str, "type": str, "bbox": [x1,y1,x2,y2], "center": [cx,cy],
     "confidence": float}

all in the pixel space of ``ctx.image``; walls additionally carry
``endpoints: [[x0,y0],[x1,y1]]`` (+ optional ``thickness`` px) so
``orchestrator._format_for_geometry`` builds a true centreline.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

# Element type strings the geometry generator understands (singular form the
# orchestrator buckets on). Order matches _run_detection's 7 element slots.
TYPE_SLOTS = (
    "column", "wall", "core_wall", "structural_framing", "stairs", "lift", "slab",
)


def _norm_type(t: str) -> str:
    """Normalise a detector 'type' to a canonical slot string."""
    t = (t or "").strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {
        "columns": "column", "col": "column",
        "walls": "wall",
        "core_walls": "core_wall", "corewall": "core_wall",
        "beam": "structural_framing", "beams": "structural_framing",
        "framing": "structural_framing", "structural_framings": "structural_framing",
        "stair": "stairs",
        "lifts": "lift", "elevator": "lift",
        "slabs": "slab", "floor": "slab",
    }
    return aliases.get(t, t)


def _sanitize_box(bbox, W: int, H: int):
    """Validate + clamp a [x1,y1,x2,y2] box to the image. Return None if degenerate."""
    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    x1 = max(0.0, min(x1, W)); x2 = max(0.0, min(x2, W))
    y1 = max(0.0, min(y1, H)); y2 = max(0.0, min(y2, H))
    if (x2 - x1) < 1.0 or (y2 - y1) < 1.0:
        return None
    return [x1, y1, x2, y2]


def _wall_endpoints(bbox):
    """Midline along the longer bbox dimension; thickness = shorter dimension."""
    x1, y1, x2, y2 = bbox
    w, h = x2 - x1, y2 - y1
    if w >= h:   # horizontal wall
        cy = (y1 + y2) / 2.0
        return [[x1, cy], [x2, cy]], h
    cx = (x1 + x2) / 2.0            # vertical wall
    return [[cx, y1], [cx, y2]], w


def _iou(box, boxes):
    """IoU of one [x1,y1,x2,y2] against an (N,4) array."""
    x1 = np.maximum(box[0], boxes[:, 0]); y1 = np.maximum(box[1], boxes[:, 1])
    x2 = np.minimum(box[2], boxes[:, 2]); y2 = np.minimum(box[3], boxes[:, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    a0 = (box[2] - box[0]) * (box[3] - box[1])
    an = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    union = a0 + an - inter
    return np.where(union > 0, inter / union, 0.0)


def nms_merge(dets: list[dict], iou_thr: float = 0.45) -> list[dict]:
    """Greedy per-type NMS. Keeps the highest-confidence box in each overlap
    cluster. Used to dedup the overlap seams of tiled detection; harmless on
    already-clean (interactive) detections. Pure numpy — no torch dependency."""
    if not dets:
        return []
    kept: list[dict] = []
    by_type: dict[str, list[dict]] = {}
    for d in dets:
        by_type.setdefault(d["type"], []).append(d)
    for group in by_type.values():
        boxes = np.array([d["bbox"] for d in group], dtype=float)
        scores = np.array([float(d.get("confidence", 1.0)) for d in group])
        order = scores.argsort()[::-1]
        while order.size:
            i = order[0]
            kept.append(group[i])
            if order.size == 1:
                break
            rest = order[1:]
            ious = _iou(boxes[i], boxes[rest])
            order = rest[ious < iou_thr]
    return kept


def _build_det(raw: dict, idx: int, W: int, H: int, sx: float, sy: float):
    """Turn one raw authored/model detection into a contract dict, or None."""
    etype = _norm_type(raw.get("type"))
    if not etype:
        return None
    bbox = raw.get("bbox")
    if bbox is None:
        return None
    scaled = [bbox[0] * sx, bbox[1] * sy, bbox[2] * sx, bbox[3] * sy]
    box = _sanitize_box(scaled, W, H)
    if box is None:
        return None
    cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
    det = {
        "id": raw.get("id") or f"{etype}_{idx}",
        "type": etype,
        "bbox": box,
        "center": [cx, cy],
        "confidence": float(raw.get("confidence", 1.0)),
    }
    if etype == "wall":
        if raw.get("endpoints"):
            det["endpoints"] = [[p[0] * sx, p[1] * sy] for p in raw["endpoints"]]
            if raw.get("thickness"):
                det["thickness"] = float(raw["thickness"]) * ((sx + sy) / 2.0)
        else:
            ep, thick = _wall_endpoints(box)
            det["endpoints"] = ep
            det["thickness"] = raw.get("thickness", thick)
        det["structural"] = bool(raw.get("structural", False))
    if etype == "core_wall" and raw.get("outline"):
        det["outline"] = [[p[0] * sx, p[1] * sy] for p in raw["outline"]]
    return det


def load_interactive_detections(job_id: str, target_shape) -> list[dict]:
    """Load operator-authored detections for a job and map them into
    ``ctx.image`` pixel space.

    File location: ``$VLM_DETECTIONS_FILE`` if set, else
    ``data/jobs/{job_id}/vlm_detections.json``. Format: either a bare list of
    detections, or ``{"image_size": [W, H], "detections": [...]}`` — when
    ``image_size`` is given and differs from the target render, boxes are
    scaled so the operator can author on any render size.
    """
    H, W = int(target_shape[0]), int(target_shape[1])
    path = os.getenv("VLM_DETECTIONS_FILE") or str(
        Path("data/jobs") / job_id / "vlm_detections.json")
    p = Path(path)
    if not p.exists():
        log.warning("[vlm] no interactive detections file at %s — empty model", p)
        return []
    data = json.loads(p.read_text())
    if isinstance(data, dict):
        raws = data.get("detections", [])
        src_w, src_h = (data.get("image_size") or [W, H])[:2]
    else:
        raws, src_w, src_h = data, W, H
    sx = W / float(src_w or W)
    sy = H / float(src_h or H)
    out: list[dict] = []
    for i, raw in enumerate(raws):
        det = _build_det(raw, i, W, H, sx, sy)
        if det is not None:
            out.append(det)
    log.info("[vlm] loaded %d interactive detections from %s (scale %.3f,%.3f)",
             len(out), p, sx, sy)
    return out


def bucket_by_type(dets: list[dict]) -> tuple[list, list, list, list, list, list, list]:
    """Split a flat detection list into the 7 element slots _run_detection
    returns, in order: column, wall, core_wall, structural_framing, stairs,
    lift, slab."""
    slots = {k: [] for k in TYPE_SLOTS}
    for d in dets:
        slots.get(d["type"], slots.setdefault("_other", [])).append(d)
    return tuple(slots[k] for k in TYPE_SLOTS)


# ── Gemini tiled detection (optional, free-tier) ──────────────────────────────

_DETECT_PROMPT = (
    "This is a crop of a structural engineering floor plan drawing. "
    "Detect every structural element of these types: {types}.\n"
    "- column: a small filled or outlined square/rectangle (or circle) sitting on "
    "a grid-line intersection, often labelled like 'C2 800x800'.\n"
    "- wall: a thin filled/hatched strip.\n"
    "- structural_framing: a beam, drawn as a labelled line between two columns.\n"
    "Return ONLY a JSON array. Each item: "
    '{{"label": "<column|wall|structural_framing>", "box_2d": [ymin, xmin, ymax, xmax]}} '
    "where box_2d is normalized 0-1000 relative to THIS image. "
    "Return [] if there are none. Do not include grid lines, dimensions, or text."
)


def _parse_json(text: str) -> list:
    """Robustly pull a JSON array out of a model reply (handles ```json fences)."""
    import json
    import re
    if not text:
        return []
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t[:4].lower() == "json":
            t = t[4:]
    try:
        data = json.loads(t)
    except Exception:
        m = re.search(r"\[.*\]", t, re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except Exception:
            return []
    if isinstance(data, dict):
        for k in ("detections", "objects", "boxes", "elements"):
            if isinstance(data.get(k), list):
                return data[k]
        return []
    return data if isinstance(data, list) else []


def _tile_items_to_global(items: list, x0: int, y0: int, vw: int, vh: int) -> list[dict]:
    """Map one tile's Gemini boxes (0-1000 [ymin,xmin,ymax,xmax], local) to
    global-pixel detection dicts."""
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        box = it.get("box_2d") or it.get("bbox") or it.get("box")
        etype = _norm_type(it.get("label") or it.get("type"))
        if not etype or not box or len(box) != 4:
            continue
        try:
            ymin, xmin, ymax, xmax = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        gbox = [xmin / 1000.0 * vw + x0, ymin / 1000.0 * vh + y0,
                xmax / 1000.0 * vw + x0, ymax / 1000.0 * vh + y0]
        b = _sanitize_box(gbox, 10 ** 9, 10 ** 9)
        if b is None:
            continue
        det = {"id": f"{etype}_{len(out)}", "type": etype, "bbox": b,
               "center": [(b[0] + b[2]) / 2, (b[1] + b[3]) / 2],
               "confidence": float(it.get("confidence", 0.8))}
        if etype == "wall":
            ep, th = _wall_endpoints(b)
            det["endpoints"], det["thickness"], det["structural"] = ep, th, False
        out.append(det)
    return out


class VlmDetector:
    """VLM detection backend. Constructed once; ``job_id`` is passed per call
    so the shared instance stays stateless across concurrent jobs."""

    def __init__(self):
        self.source = os.getenv("VLM_SOURCE", "interactive").strip().lower()

    async def detect_all(self, ctx, job_id: str) -> list[dict]:
        """Return a flat list of detection dicts in ctx.image pixel space."""
        H, W = ctx.image.shape[0], ctx.image.shape[1]
        if self.source == "interactive":
            return load_interactive_detections(job_id, (H, W))
        if self.source == "gemini":
            return await self._detect_gemini(ctx, job_id)
        raise ValueError(f"unknown VLM_SOURCE={self.source!r} (use interactive|gemini)")

    async def _detect_gemini(self, ctx, job_id: str) -> list[dict]:
        """Tile ctx.image, run free-tier Gemini per tile (JSON mode), map each
        tile's 0-1000 boxes to global pixels, dedup seams with NMS.

        Cost safety: requires a GOOGLE_API_KEY that should be a FREE key with no
        billing enabled — such a key cannot be charged, it only rate-limits. On
        the first rate-limit (429/quota) we STOP issuing calls and return a
        partial result, so we never hammer the quota.
        """
        import asyncio
        import io

        from PIL import Image
        try:
            from google import genai
            from google.genai import types as gtypes
        except Exception as e:  # pragma: no cover - import guard
            raise RuntimeError("google-genai is not installed "
                               "(`pip install google-genai`)") from e
        try:
            from backend.utils.api_keys import get_google_api_key
        except Exception:  # running with CWD=backend
            from utils.api_keys import get_google_api_key
        from backend.services.walls.tiling import tile_image

        key = get_google_api_key()
        if not key:
            raise RuntimeError(
                "VLM_SOURCE=gemini but no GOOGLE_API_KEY. Add a FREE key (no "
                "billing enabled, so it cannot be charged) to backend/.env or "
                "backend/google_key.txt. Get one at aistudio.google.com.")

        model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        tile = int(os.getenv("VLM_TILE_SIZE", "1400"))
        overlap = int(os.getenv("VLM_OVERLAP", "200"))
        conc = int(os.getenv("VLM_MAX_CONCURRENCY", "3"))
        types = os.getenv("VLM_ELEMENT_TYPES", "column,wall,structural_framing")
        prompt = _DETECT_PROMPT.format(types=types)

        client = genai.Client(api_key=key)
        cfg = gtypes.GenerateContentConfig(
            response_mime_type="application/json",
            thinking_config=gtypes.ThinkingConfig(thinking_budget=0),
        )
        tiles, _ = tile_image(ctx.image, tile, overlap)
        sem = asyncio.Semaphore(max(1, conc))
        state = {"stop": False}

        async def do_tile(t):
            if state["stop"]:
                return []
            crop = t.image[: t.valid_h, : t.valid_w]
            buf = io.BytesIO()
            Image.fromarray(crop).save(buf, format="PNG")
            parts = [gtypes.Part.from_bytes(data=buf.getvalue(), mime_type="image/png"),
                     gtypes.Part.from_text(prompt)]
            async with sem:
                if state["stop"]:
                    return []
                try:
                    resp = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: client.models.generate_content(
                            model=model,
                            contents=[gtypes.Content(role="user", parts=parts)],
                            config=cfg))
                except Exception as e:
                    msg = str(e).lower()
                    if any(s in msg for s in ("429", "quota", "resource_exhausted",
                                              "rate limit", "exhausted")):
                        state["stop"] = True
                        log.warning("[vlm/gemini] free-tier limit reached — stopping "
                                    "(no charge). Tiles from #%d skipped.", t.index)
                    else:
                        log.warning("[vlm/gemini] tile #%d failed: %s", t.index, e)
                    return []
            return _tile_items_to_global(_parse_json(getattr(resp, "text", "") or ""),
                                         t.x0, t.y0, t.valid_w, t.valid_h)

        results = await asyncio.gather(*(do_tile(t) for t in tiles))
        dets = [d for r in results for d in r]
        merged = nms_merge(dets)
        log.info("[vlm/gemini] %d tiles -> %d raw -> %d merged%s", len(tiles),
                 len(dets), len(merged), "  (partial: rate-limited)" if state["stop"] else "")
        return merged
