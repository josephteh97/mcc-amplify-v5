#!/usr/bin/env python3
"""
Wall UNet Checkpoint Import — provenance-tracked transfer from the training repo.

Training and labeling live in the standalone wall-detector project; v5 only
runs inference. This script copies the newest trained checkpoint into
backend/ml/weights/ and records where it came from, so the pipeline's
wall-detection phase gate can verify the file before every run.

Usage (run from the project root):
    python scripts/import_wall_checkpoint.py
    python scripts/import_wall_checkpoint.py --source ~/Documents/wall-detector/models

Output:
    backend/ml/weights/wall_unet.pt         — the checkpoint (copied verbatim)
    backend/ml/weights/wall_unet.meta.json  — provenance: source path/mtime,
                                              SHA256, import timestamp, and the
                                              checkpoint's architecture metadata

The checkpoint must be a dict with at least {encoder_name, state_dict} whose
state_dict rebuilds and strictly loads into smp.Unet — anything else is a
hard failure and nothing is written.
"""

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEIGHTS_DIR = PROJECT_ROOT / "backend" / "ml" / "weights"
DEFAULT_SOURCE = Path.home() / "Documents" / "wall-detector" / "models"


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def newest_checkpoint(source_dir: Path, pattern: str) -> Path:
    if not source_dir.is_dir():
        fail(f"source directory not found: {source_dir}")
    candidates = sorted(source_dir.glob(pattern), key=lambda p: p.stat().st_mtime)
    if not candidates:
        fail(f"no checkpoint matching {pattern!r} found in {source_dir}")
    return candidates[-1]


def validate_checkpoint(path: Path) -> dict:
    """Load the checkpoint and prove it rebuilds + strictly loads into smp.Unet.

    Returns the architecture metadata for the meta file.
    """
    import torch
    import segmentation_models_pytorch as smp

    ckpt = torch.load(str(path), map_location="cpu", weights_only=False)
    if not isinstance(ckpt, dict):
        fail(f"{path.name} is not a dict checkpoint (got {type(ckpt).__name__}); "
             "expected {encoder_name, in_channels, state_dict, ...}")
    missing = [k for k in ("encoder_name", "state_dict") if k not in ckpt]
    if missing:
        fail(f"{path.name} is missing required key(s) {missing}; "
             f"found keys: {sorted(ckpt.keys())}")

    encoder_name = ckpt["encoder_name"]
    in_channels = int(ckpt.get("in_channels", 1))
    net = smp.Unet(
        encoder_name=encoder_name,
        encoder_weights=None,
        in_channels=in_channels,
        classes=1,
        activation=None,
    )
    try:
        net.load_state_dict(ckpt["state_dict"], strict=True)
    except RuntimeError as e:
        fail(f"state_dict does not strictly load into "
             f"smp.Unet({encoder_name!r}, in_channels={in_channels}): {e}")

    n_params = sum(p.numel() for p in net.parameters())
    print(f"Validated: smp.Unet({encoder_name!r}, in_channels={in_channels}), "
          f"{n_params:,} params")
    return {
        "encoder_name": encoder_name,
        "in_channels": in_channels,
        "model_checkpoint_id": ckpt.get("model_checkpoint_id", "unknown"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                        help=f"directory holding trained checkpoints (default: {DEFAULT_SOURCE})")
    parser.add_argument("--pattern", default="*.pt",
                        help="glob for checkpoint files (default: *.pt)")
    args = parser.parse_args()

    src = newest_checkpoint(args.source.expanduser(), args.pattern)
    print(f"Newest checkpoint: {src} "
          f"(mtime {datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec='seconds')})")

    arch_meta = validate_checkpoint(src)

    WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = WEIGHTS_DIR / "wall_unet.pt"
    shutil.copy2(src, dest)
    digest = sha256_of(dest)

    meta = {
        "source_path": str(src),
        "source_mtime": datetime.fromtimestamp(src.stat().st_mtime,
                                               tz=timezone.utc).isoformat(),
        "sha256": digest,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        **arch_meta,
    }
    meta_path = WEIGHTS_DIR / "wall_unet.meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n")

    print(f"Imported -> {dest} ({dest.stat().st_size / 1e6:.1f} MB)")
    print(f"Provenance -> {meta_path}")
    print(f"SHA256: {digest}")


if __name__ == "__main__":
    main()
