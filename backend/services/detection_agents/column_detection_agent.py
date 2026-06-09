"""
ColumnDetectionAgent — three-stage YOLO-YOLO-CNN column detector.

Pipeline:
  1. Primary YOLO  (column-detect.pt)   — high-precision first pass
  2. Rescue  YOLO  (column_rescue.pt)   — relaxed filters, catches misses
  3. CNN classifier (column_classifier.pt) — prunes false positives from merged set

Each stage degrades gracefully: if a model is None the stage is skipped
and the pipeline falls back to fewer stages (ultimately single-YOLO-only).

The two YOLO passes are run by composing two ``YoloDetectionAgent`` instances,
so the image_data plumbing and ``run_yolo`` invocation live in exactly one place.
The rescue pass casts a wider net (relaxed filters, lower confidence); the CNN
gate prunes the extra false positives it lets through.
"""
from __future__ import annotations

import asyncio

import numpy as np
from loguru import logger

from backend.services.cnn_classifier import classify_crops
from .base import DetectionAgent, DetectionContext
from .yolo_agent import YoloDetectionAgent


# Rescue-pass filters (relaxed relative to the primary's 0.75 / 10 / 80 / 0.25).
_RESCUE_MIN_SQUARENESS = 0.55
_RESCUE_MIN_SIDE = 8
_RESCUE_MAX_SIDE = 100
_RESCUE_CONF = 0.15

_CNN_THRESHOLD = 0.5
_CNN_INPUT_SIZE = 64
_MERGE_IOU = 0.45


class ColumnDetectionAgent(DetectionAgent):
    """Composite column detector: primary YOLO → rescue YOLO → CNN gate."""

    element_type = "column"

    def __init__(self, primary_yolo_model, rescue_yolo_model=None, cnn_model=None):
        self._primary_agent = YoloDetectionAgent(primary_yolo_model, "column")
        self._rescue_agent = (
            YoloDetectionAgent(
                rescue_yolo_model, "column",
                min_squareness=_RESCUE_MIN_SQUARENESS,
                min_side=_RESCUE_MIN_SIDE,
                max_side=_RESCUE_MAX_SIDE,
                conf=_RESCUE_CONF,
            )
            if rescue_yolo_model is not None else None
        )
        self._cnn_model = cnn_model

    @property
    def model(self):
        """Primary YOLO model — used by Stage 3b enlarged extraction."""
        return self._primary_agent.model

    async def detect(self, ctx: DetectionContext) -> list[dict]:
        # Stage A + B: primary and rescue YOLO (each returns [] if no model).
        primary_dets = await self._primary_agent.detect(ctx)
        rescue_dets = await self._rescue_agent.detect(ctx) if self._rescue_agent else []

        # Merge + NMS dedup (prefers the higher-confidence box on overlap).
        merged = self._merge_detections(primary_dets, rescue_dets)

        # Stage C: CNN filter.
        pre_cnn = len(merged)
        if self._cnn_model is not None and merged:
            merged = await asyncio.to_thread(self._apply_cnn_filter, ctx.image, merged)

        # Both passes number IDs from 0 — re-assign a single sequence post-merge.
        for i, det in enumerate(merged):
            det["id"] = f"column_{i}"

        logger.info(
            "ColumnDetectionAgent: {} primary + {} rescue → {} merged → {} after CNN",
            len(primary_dets), len(rescue_dets), pre_cnn, len(merged),
        )
        return merged

    # ── internal helpers ─────────────────────────────────────────────────

    def _merge_detections(
        self, primary: list[dict], rescue: list[dict],
    ) -> list[dict]:
        """NMS-merge two YOLO result sets, preferring higher confidence."""
        if not rescue:
            return list(primary)
        if not primary:
            return list(rescue)

        try:
            import torch
            from torchvision.ops import nms as torch_nms
        except ImportError:
            logger.warning("torch/torchvision unavailable — skipping rescue merge")
            return list(primary)

        for d in primary:
            d["_source"] = "primary"
        for d in rescue:
            d["_source"] = "rescue"

        all_dets = primary + rescue
        boxes = torch.tensor([d["bbox"] for d in all_dets], dtype=torch.float32)
        confs = torch.tensor([d["confidence"] for d in all_dets], dtype=torch.float32)
        keep = torch_nms(boxes, confs, iou_threshold=_MERGE_IOU).numpy()
        merged = [all_dets[int(i)] for i in keep]

        n_rescue_kept = sum(1 for d in merged if d.get("_source") == "rescue")
        logger.info(
            "Merge: {} primary + {} rescue → {} merged ({} rescue-only additions)",
            len(primary), len(rescue), len(merged), n_rescue_kept,
        )

        for d in merged:
            d.pop("_source", None)
        return merged

    def _apply_cnn_filter(
        self, image: np.ndarray, detections: list[dict],
    ) -> list[dict]:
        """Keep only detections the CNN classifies as columns."""
        bboxes = [d["bbox"] for d in detections]
        results = classify_crops(
            self._cnn_model, image, bboxes,
            input_size=_CNN_INPUT_SIZE,
            threshold=_CNN_THRESHOLD,
        )

        kept: list[dict] = []
        for det, (is_col, cnn_conf) in zip(detections, results):
            det["cnn_confidence"] = cnn_conf
            if is_col:
                kept.append(det)
            else:
                logger.debug(
                    "CNN rejected detection at {} (cnn_conf={:.3f})",
                    det.get("center"), cnn_conf,
                )

        logger.info(
            "CNN filter: {} → {} kept ({} rejected)",
            len(detections), len(kept), len(detections) - len(kept),
        )
        return kept
