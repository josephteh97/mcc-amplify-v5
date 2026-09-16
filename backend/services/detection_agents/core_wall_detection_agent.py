"""Core-wall detector — a SEPARATE agent from WallDetectionAgent.

A core wall (shear / lift-core wall) is drawn as a solid poché *region*, not a
double-line stroke, so its natural output is a filled **polygon outline**, not a
centreline. This agent therefore has its own class, its own model
(`core_wall_unet.pt`), its own config, and its own post-processing. It shares
NOTHING of WallDetectionAgent's *logic* — only the model-agnostic segmentation
primitives (`load_wall_model`, tiling, `stitch`) in `services/walls/`, the same
way ColumnDetectionAgent reuses YoloDetectionAgent. Tuning one wall agent never
touches the other.

Status (2026-09-16): SCAFFOLDING. The model is not deployed — a 2-channel
core-wall UNet is being retrained. Until `core_wall_unet.pt` exists the agent is
**disabled** and `detect()` returns `[]` (graceful degrade, like the column
rescue/classifier models). The mask->polygon step (`_extract_core_wall_polygons`)
is a documented stub, because which head carries the core-wall mask is a property
of the 2-channel model that does not exist yet. When the model lands, finishing
that one function is the whole job.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from loguru import logger

from backend.services.walls import WallConfig, WallSegmenter, load_wall_model
from backend.services.walls.phase_filter import prepare_model_input
from backend.services.walls.vectorize import segment_plan
from .base import DetectionAgent, DetectionContext


@dataclass
class CoreWallConfig:
    """The core-wall agent's own knobs — independent of WallConfig, so it never
    perturbs the wall UNet's cache hash."""
    checkpoint_name: str = "core_wall_unet.pt"
    # Head to read once the 2-channel model exists: 1 = filled/core mask,
    # 0 = stroke. Set from the checkpoint's `classes` at load time.
    channel: int = 0
    tile_size: int = 1280
    tile_overlap: int = 128
    infer_threshold: float = 0.5
    min_polygon_area_px: float = 400.0   # drop specks that aren't real cores
    simplify_eps_px: float = 3.0         # Douglas-Peucker tolerance on the outline


class CoreWallDetectionAgent(DetectionAgent):
    """Segment the core-wall mask, emit one filled polygon per core wall.

    Detections carry `type="core_wall"` + `outline` (pixel-space points) so the
    merge/geometry path buckets them into `core_walls[]`; geometry converts the
    outline to a world-mm edge loop the Revit add-in builds as a ring of walls.
    """

    element_type = "core_wall"

    def __init__(self, weights_dir: Path, config: CoreWallConfig | None = None):
        self.config = config or CoreWallConfig()
        self.checkpoint_path = Path(weights_dir) / self.config.checkpoint_name
        self._segmenter: WallSegmenter | None = None
        # Absent weights → inert. This is the whole "scaffolding is safe to ship"
        # guarantee: no model, no work, no change to pipeline output.
        self.enabled = self.checkpoint_path.exists()
        if not self.enabled:
            logger.info(
                "CoreWallDetectionAgent disabled — {} not found (awaiting the "
                "2-channel core-wall model). Core walls will be empty.",
                self.checkpoint_path,
            )

    async def detect(self, ctx: DetectionContext) -> list[dict]:
        if not self.enabled:
            return []
        return await asyncio.to_thread(self._detect_sync, ctx.image)

    def _ensure_model(self) -> None:
        if self._segmenter is not None:
            return
        model, meta = load_wall_model(self.checkpoint_path)
        self._segmenter = WallSegmenter(
            model=model,
            model_checkpoint_id=meta["model_checkpoint_id"],
            device=meta["device"],
            in_channels=meta["in_channels"],
            classes=meta["classes"],
            norm_scheme=meta["norm_scheme"],
            # A 2-class core model puts the filled/core mask on channel 1; a
            # 1-class one only has channel 0.
            channel=1 if meta["classes"] >= 2 else 0,
        )

    def _detect_sync(self, image: np.ndarray) -> list[dict]:
        self._ensure_model()
        seg_cfg = WallConfig(
            tile_size=self.config.tile_size,
            tile_overlap=self.config.tile_overlap,
            infer_threshold=self.config.infer_threshold,
        )
        model_input = prepare_model_input(image, seg_cfg, self._segmenter.in_channels)
        mask = segment_plan(model_input, self._segmenter, seg_cfg)
        polygons = self._extract_core_wall_polygons(mask)

        detections: list[dict] = []
        for i, outline in enumerate(polygons):
            xs = [p[0] for p in outline]
            ys = [p[1] for p in outline]
            detections.append({
                "id":         f"core_wall_{i}",
                "type":       "core_wall",
                "bbox":       [min(xs), min(ys), max(xs), max(ys)],
                "center":     [sum(xs) / len(xs), sum(ys) / len(ys)],
                "confidence": 1.0,
                "outline":    [[float(x), float(y)] for x, y in outline],
            })
        logger.info("CoreWallDetectionAgent: {} core wall(s)", len(detections))
        return detections

    def _extract_core_wall_polygons(self, mask: np.ndarray) -> list[list[tuple[float, float]]]:
        """Filled core-wall mask -> simplified polygon outlines (pixel space).

        TODO(core-wall model): finish when the 2-channel core-wall UNet is
        deployed. Intended body — pure, model-independent OpenCV:
            cnts, _ = cv2.findContours(mask.astype("uint8"), RETR_EXTERNAL,
                                       CHAIN_APPROX_SIMPLE)
            for c in cnts:
                if cv2.contourArea(c) < self.config.min_polygon_area_px: continue
                approx = cv2.approxPolyDP(c, self.config.simplify_eps_px, True)
                if len(approx) >= 3: out.append([(x, y) for [[x, y]] in approx])
        It returns [] today so the agent stays inert even if a stray weights file
        appears; the channel semantics (which head is the core mask) are fixed by
        the model that does not exist yet, so wiring it now would be guesswork.
        """
        return []
