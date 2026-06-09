"""
CNN column classifier — binary gate for the YOLO-YOLO-CNN pipeline.

Loads a small PyTorch classifier that answers "is this crop a column?"
and provides batch inference over detection crops.  If the model file
is missing or fails to load, every public function returns a safe
fallback so the pipeline degrades to YOLO-only.
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from loguru import logger


# ── ImageNet normalisation constants ─────────────────────────────────────────
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD  = np.array([0.229, 0.224, 0.225], dtype=np.float32)


def load_cnn(weights_path: str | Path) -> object | None:
    """Load a PyTorch CNN classifier, or *None* if unavailable."""
    weights_path = Path(weights_path)
    if not weights_path.exists():
        logger.warning("CNN weights not found at {} — classifier will be skipped", weights_path)
        return None
    try:
        import torch

        obj = torch.load(str(weights_path), map_location="cpu", weights_only=False)

        if isinstance(obj, torch.nn.Module):
            obj.eval()
            n_params = sum(p.numel() for p in obj.parameters())
            logger.info("CNN classifier loaded (full module): {} ({} params)", weights_path.name, n_params)
            _log_input_hint(obj)
            return obj

        if isinstance(obj, dict):
            state = obj.get("model_state_dict") or obj.get("state_dict") or obj
            logger.warning(
                "CNN loaded as a state-dict ({} keys, e.g. {}) — a matching "
                "architecture class must be defined in cnn_classifier.py before "
                "it can be used.  Skipping classifier for now.",
                len(state), list(state.keys())[:5],
            )
            return None

        logger.warning("CNN load: unexpected type {} — skipping", type(obj).__name__)
        return None
    except Exception as exc:
        logger.warning("CNN load failed ({}) — classifier will be skipped", exc)
        return None


def _log_input_hint(model) -> None:
    """Log the first conv layer's shape as a hint for the expected input."""
    try:
        import torch.nn as nn
        for module in model.modules():
            if isinstance(module, nn.Conv2d):
                logger.info(
                    "CNN first conv: in_channels={}, kernel={}",
                    module.in_channels, module.kernel_size,
                )
                break
    except Exception:
        pass


def classify_crops(
    model,
    image: np.ndarray,
    bboxes: list[list[float]],
    *,
    input_size: int = 64,
    threshold: float = 0.5,
) -> list[tuple[bool, float]]:
    """
    Run the CNN on cropped regions and return (is_column, confidence) per box.

    Falls back to ``(True, 1.0)`` for every box if anything goes wrong,
    so the pipeline never loses detections due to a classifier failure.
    """
    n = len(bboxes)
    if n == 0:
        return []
    fallback = [(True, 1.0)] * n

    try:
        import torch
    except ImportError:
        logger.warning("torch not available — CNN classification skipped")
        return fallback

    try:
        h_img, w_img = image.shape[:2]
        crops: list[np.ndarray] = []
        for bbox in bboxes:
            x1 = max(0, int(bbox[0]))
            y1 = max(0, int(bbox[1]))
            x2 = min(w_img, int(bbox[2]))
            y2 = min(h_img, int(bbox[3]))
            crop = image[y1:y2, x1:x2]
            if crop.size == 0:
                crop = np.zeros((input_size, input_size, 3), dtype=np.uint8)
            interp = cv2.INTER_AREA if max(crop.shape[:2]) > input_size else cv2.INTER_LINEAR
            resized = cv2.resize(crop, (input_size, input_size), interpolation=interp)
            crops.append(resized)

        batch_np = np.stack(crops).astype(np.float32) / 255.0
        batch_np = (batch_np - _MEAN) / _STD
        batch_np = batch_np.transpose(0, 3, 1, 2)  # (N, H, W, C) → (N, C, H, W)

        batch_t = torch.from_numpy(batch_np)
        with torch.no_grad():
            logits = model(batch_t)

        if logits.ndim == 1 or (logits.ndim == 2 and logits.shape[1] == 1):
            probs = torch.sigmoid(logits).squeeze(-1).cpu().numpy()
        else:
            probs = torch.softmax(logits, dim=1)[:, 1].cpu().numpy()

        return [(float(p) >= threshold, float(p)) for p in probs]

    except Exception as exc:
        logger.warning("CNN classify_crops failed ({}) — keeping all detections", exc)
        return fallback
