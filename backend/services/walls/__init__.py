"""Wall detection package — inference-only (training lives in ~/Documents/wall-detector).

Vendored from that repo's proven `wall_runtime`: UNet model/loader, tiled
inference, mask stitching, and centerline vectorization. The single pipeline
consumer is `detection_agents.wall_detection_agent.WallDetectionAgent`.
"""
from backend.services.walls.config import WallConfig
from backend.services.walls.infer import WallSegmenter
from backend.services.walls.unet import load_wall_model, to_float01
from backend.services.walls.vectorize import segment_plan, vectorize_mask

__all__ = [
    "WallConfig",
    "WallSegmenter",
    "load_wall_model",
    "to_float01",
    "segment_plan",
    "vectorize_mask",
]
