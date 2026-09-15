"""
WallDetectionAgent — UNet raster wall detection (inference-only).

Pipeline per drawing:
  validate checkpoint (hard gate) -> colour filters -> tile -> per-tile UNet infer
  -> stitch -> vectorize (skeleton -> prune -> polylines -> segments
  -> thickness) -> wall detection dicts.

Contract notes:
  * The phase gate HARD-FAILS (RuntimeError) on a missing/corrupt checkpoint —
    a deliberate divergence from ColumnDetectionAgent's graceful degradation.
    Columns have rescue stages and annotator fallbacks; walls have no other
    raster source, and a silently skipped wall phase would masquerade as a
    legitimate "no walls detected" result.
  * `thickness` (px) is only emitted when the EDT estimate is confident, so
    geometry_generator falls back to its 200 mm default otherwise.
  * Results are cached content-addressed on (image SHA256, checkpoint SHA256,
    config hash, head channel) under data/cache/walls/ — re-runs on unchanged inputs skip
    model inference entirely.
  * `last_artifacts` holds {mask, overlay, results, inspection} for the orchestrator
    to persist into the job directory (the agent itself has no job_id).
  * Every run is inspected, cache hit included (CLAUDE.md: "inspect every wall
    run"). Scoring is cheap next to inference, so a cache hit recomputes it from
    the reloaded mask + RGB page + cached segments rather than skipping the gate —
    otherwise the orchestrator's `last_artifacts["inspection"]` read KeyErrors and
    a wrong mask reaches Revit looking healthy.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from loguru import logger

from backend.services.walls import WallConfig, WallSegmenter, load_wall_model
from backend.services.walls.inspect import (
    WallInspectionThresholds, inspect as inspect_walls, mask_metrics, trace_metrics,
)
from backend.services.walls.phase_filter import prepare_model_input
from backend.services.walls.thickness import thickness_is_confident
from backend.services.walls.title_block import blank_strip, find_title_block_strip
from backend.services.walls.unet import sha256_file
from backend.services.walls.vectorize import segment_plan, vectorize_mask
from .base import DetectionAgent, DetectionContext

IMPORT_HINT = "run `python scripts/import_wall_checkpoint.py` to (re)import the trained checkpoint"

# Kept alongside the other pipeline artefact trees (data/jobs, data/models).
CACHE_DIR = Path("data/cache/walls")

# One shared instance: the thresholds are a policy, not per-job state, and a
# fresh dataclass per drawing would make retuning look per-job when it is not.
INSPECTION_THRESHOLDS = WallInspectionThresholds()


class WallDetectionAgent(DetectionAgent):
    """Three-phase wall detector: gate -> tiled UNet inference -> vectorize."""

    element_type = "wall"

    def __init__(self, weights_dir: Path, config: WallConfig | None = None):
        self.checkpoint_path = Path(weights_dir) / "wall_unet.pt"
        self.meta_path = Path(weights_dir) / "wall_unet.meta.json"
        self.config = config or WallConfig()
        self._cfg_hash = self.config.config_hash()
        self._segmenter: WallSegmenter | None = None
        self._checkpoint_sha: str | None = None
        self.last_artifacts: dict = {}

    # ── Phase gate ─────────────────────────────────────────────────────────

    def _validate_checkpoint(self) -> str:
        """Verify checkpoint presence + SHA256 against the provenance meta.

        Returns the verified SHA256. Raises RuntimeError on any failure —
        the wall phase is never silently skipped.
        """
        if not self.checkpoint_path.exists():
            raise RuntimeError(
                f"Wall checkpoint missing: {self.checkpoint_path} — {IMPORT_HINT}"
            )
        if not self.meta_path.exists():
            raise RuntimeError(
                f"Wall checkpoint provenance missing: {self.meta_path} — {IMPORT_HINT}"
            )
        meta = json.loads(self.meta_path.read_text())
        actual = sha256_file(self.checkpoint_path)
        expected = meta.get("sha256")
        if actual != expected:
            raise RuntimeError(
                f"Wall checkpoint SHA256 mismatch: {self.checkpoint_path} has {actual[:16]}…, "
                f"meta records {str(expected)[:16]}… — the file was modified or partially "
                f"copied; {IMPORT_HINT}"
            )
        return actual

    def _ensure_model(self) -> None:
        """Run the gate and load the model once (architecture errors also hard-fail)."""
        if self._segmenter is not None:
            return
        self._checkpoint_sha = self._validate_checkpoint()
        try:
            model, meta = load_wall_model(self.checkpoint_path)
        except Exception as e:
            raise RuntimeError(
                f"Wall checkpoint failed to load as smp.Unet: {e} — {IMPORT_HINT}"
            ) from e
        self._segmenter = WallSegmenter(
            model=model,
            model_checkpoint_id=meta["model_checkpoint_id"],
            device=meta["device"],
            in_channels=meta["in_channels"],
            classes=meta["classes"],
            norm_scheme=meta["norm_scheme"],
            # A 2-class checkpoint's channel 1 is the rectangular wall mask, the head wall-detector
            # scores and vectorizes; channel 0 is the stroke mask it was derived from. A 1-class
            # checkpoint only has channel 0.
            channel=1 if meta["classes"] >= 2 else 0,
        )

    # ── Detection ──────────────────────────────────────────────────────────

    async def detect(self, ctx: DetectionContext) -> list[dict]:
        # The whole detection path is CPU/GPU-bound (grayscale conversion,
        # 140-MP hashing, inference, vectorize, overlay) — keep it all off
        # the event loop in one hop.
        return await asyncio.to_thread(self._detect_sync, ctx.image)

    def _detect_sync(self, image: np.ndarray) -> list[dict]:
        self._ensure_model()

        in_channels = self._segmenter.in_channels
        model_input = prepare_model_input(image, self.config, in_channels)
        image_sha = hashlib.sha256(np.ascontiguousarray(model_input)).hexdigest()
        # The head is part of the key: a checkpoint's channel-0 (stroke) result must never be served
        # for a channel-1 (rect) run of the same image, checkpoint and config.
        cache_key = (f"{image_sha[:16]}_{self._checkpoint_sha[:8]}_{self._cfg_hash[:8]}"
                     f"_ch{self._segmenter.channel}")

        cached = self._cache_load(cache_key, image)
        if cached is not None:
            logger.info("WallDetectionAgent: cache hit ({}) — inference skipped", cache_key)
            return cached

        mask = segment_plan(model_input, self._segmenter, self.config)
        # Blank the sheet's title-block strip before vectorizing: the model paints walls into its
        # logos and tables, and the strip is found from the sheet's own rules (walls/title_block.py).
        # The grayscale page also feeds grid detection, which bounds the plan and anchors the snap.
        gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.ndim == 3 else image
        strip = None
        if self.config.suppress_title_block:
            strip = find_title_block_strip(gray)
            if strip is not None:
                logger.info("WallDetectionAgent: blanking the title-block strip x {}-{}", *strip)
                mask = blank_strip(mask, strip)
        traces, junctions = vectorize_mask(mask, self.config, grid_image=gray)
        del gray

        detections = []
        segments_out = []
        for i, t in enumerate(traces):
            (x0, y0), (x1, y1) = t.centerline[0], t.centerline[-1]
            confident = thickness_is_confident(t, self.config.thickness_max_rel_spread)
            half = (t.thickness_px if t.thickness_px > 0 else 8.0) / 2.0
            # Fraction of centerline samples with mask support — weakly-backed
            # centerlines (partial detections) score lower.
            samples = t.thickness_samples
            confidence = round(float(np.mean([s > 0 for s in samples])), 3) if samples \
                else self.config.infer_threshold

            # A curve bows away from its chord, so its bbox is the whole centerline,
            # not just the two ends; geometry_generator gets a mid point to rebuild the arc.
            is_arc = t.kind == "arc"
            xs = [p[0] for p in t.centerline]
            ys = [p[1] for p in t.centerline]
            bx0, by0, bx1, by1 = (min(xs), min(ys), max(xs), max(ys)) if is_arc \
                else (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

            det = {
                "id":         f"wall_{i}",
                "type":       "wall",
                "bbox":       [bx0 - half, by0 - half, bx1 + half, by1 + half],
                "center":     [(x0 + x1) / 2.0, (y0 + y1) / 2.0],
                "confidence": confidence,
                "endpoints":  [[x0, y0], [x1, y1]],
                "structural": False,
            }
            if confident:
                det["thickness"] = t.thickness_px
            if is_arc:
                mx, my = t.centerline[len(t.centerline) // 2]
                det["kind"] = "arc"
                det["arc_mid"] = [mx, my]
            detections.append(det)
            segments_out.append({
                "id":                  det["id"],
                "endpoints":           det["endpoints"],
                "thickness_px":        round(t.thickness_px, 1),
                "thickness_confident": confident,
                "length_px":           round(t.length_px, 1),
                "orientation_deg":     round(t.orientation_deg, 1),
                "is_orthogonal":       t.is_orthogonal,
                "confidence":          confidence,
                "kind":                t.kind,
            })

        results = {
            "checkpoint_sha256":   self._checkpoint_sha,
            "model_checkpoint_id": self._segmenter.model_checkpoint_id,
            "image_sha256":        image_sha,
            "config_hash":         self._cfg_hash,
            "mask_file":           "wall_mask.png",
            "junction_count":      len(junctions),
            "title_block_strip":   list(strip) if strip else None,
            "segments":            segments_out,
        }
        # Scored before anything is built from it: "is the mask trustworthy" and
        # "do the segments represent it" fail separately, and until this existed
        # a run that was wrong in either way reached Revit looking healthy.
        inspection = self._inspect(mask, image, segments_out)
        results["inspection_verdict"] = inspection["verdict"]
        logger.info("WallDetectionAgent: inspection {} ({})", inspection["verdict"].upper(),
                    ", ".join(f["code"] for f in inspection["findings"]) or "nothing flagged")

        self.last_artifacts = {
            "mask":       (mask > 0).astype(np.uint8) * 255,
            "overlay":    self._render_overlay(image, mask),
            "results":    results,
            "inspection": inspection,
        }
        self._cache_store(cache_key, detections)
        logger.info("WallDetectionAgent: {} wall segment(s) detected", len(detections))
        return detections

    @staticmethod
    def _inspect(mask: np.ndarray, image: np.ndarray, segments: list[dict]) -> dict:
        """Score the mask + segments (CLAUDE.md: inspect every wall run). Cheap
        next to inference, so both the fresh and cache-hit paths run it."""
        return inspect_walls(
            mask_metrics(mask, image, INSPECTION_THRESHOLDS),
            trace_metrics(segments, mask, INSPECTION_THRESHOLDS),
            INSPECTION_THRESHOLDS,
        ).to_dict()

    # ── Artifacts & cache ──────────────────────────────────────────────────

    @staticmethod
    def _render_overlay(image: np.ndarray, mask: np.ndarray) -> np.ndarray:
        """Semi-transparent red wall mask over the source drawing (RGB).

        Blends only the masked pixels (typically ~2% of a 140-MP sheet) —
        a full-frame addWeighted would allocate two extra full-size copies.
        """
        overlay = image.copy()
        idx = mask > 0
        px = overlay[idx].astype(np.uint16)
        px[:, 0] += 255  # 50% toward pure red
        overlay[idx] = (px // 2).astype(np.uint8)
        return overlay

    def _cache_path(self, key: str) -> Path:
        return CACHE_DIR / f"{key}.json"

    def _cache_load(self, key: str, image: np.ndarray) -> list[dict] | None:
        path = self._cache_path(key)
        mask_path = path.with_suffix(".png")
        if not (path.exists() and mask_path.exists()):
            return None
        try:
            payload = json.loads(path.read_text())
            mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)
            if mask is None:
                return None
        except Exception as e:
            logger.warning("Wall cache read failed ({}): {}", key, e)
            return None
        self.last_artifacts = {
            "mask":       mask,
            "overlay":    self._render_overlay(image, mask),
            "results":    payload["results"],
            "inspection": self._inspect(mask, image, payload["results"]["segments"]),
        }
        return payload["detections"]

    def _cache_store(self, key: str, detections: list[dict]) -> None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            path = self._cache_path(key)
            cv2.imwrite(str(path.with_suffix(".png")), self.last_artifacts["mask"])
            path.write_text(json.dumps({
                "detections": detections,
                "results":    self.last_artifacts["results"],
            }))
        except Exception as e:
            # Cache is an optimisation, never a gate.
            logger.warning("Wall cache write failed ({}): {}", key, e)
