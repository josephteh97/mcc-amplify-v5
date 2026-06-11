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

Output (all local-only — every file in ml/weights/ is gitignored):
    backend/ml/weights/wall_unet.pt         — the checkpoint (copied verbatim)
    backend/ml/weights/wall_unet.meta.json  — provenance: source path/mtime,
                                              SHA256, import timestamp, and the
                                              checkpoint's architecture metadata
    backend/ml/weights/sam_*.pth            — synced alongside when present in
                                              the source dir (wall labeling
                                              tooling; not loaded by the pipeline)

The checkpoint must be a dict with at least {encoder_name, state_dict} whose
state_dict rebuilds and strictly loads into smp.Unet — anything else is a
hard failure and nothing is written.
"""

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.walls.unet import sha256_file  # noqa: E402

WEIGHTS_DIR = PROJECT_ROOT / "backend" / "ml" / "weights"
DEFAULT_SOURCE = Path.home() / "Documents" / "wall-detector" / "models"


def fail(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def sync_sam_weights(source_dir: Path) -> None:
    """Copy SAM weights (wall labeling tooling) into ml/weights when present.

    Advisory only — SAM is never loaded by the v5 pipeline, so absence is a
    note, not a failure. Keeps all wall-related weights in the one canonical
    weights folder.
    """
    sams = sorted(source_dir.glob("sam_*.pth"))
    if not sams:
        print("No sam_*.pth in source dir — skipping SAM sync")
        return
    for sam in sams:
        dest = WEIGHTS_DIR / sam.name
        src_stat = sam.stat()
        # copy2 preserves mtime, so size+mtime equality means "same file" —
        # cheap (two stats) yet catches a replaced source, unlike size alone.
        if dest.exists():
            dst_stat = dest.stat()
            if (dst_stat.st_size, dst_stat.st_mtime) == (src_stat.st_size, src_stat.st_mtime):
                print(f"SAM already in place: {dest.name}")
                continue
        shutil.copy2(sam, dest)
        print(f"Synced SAM weight -> {dest} ({src_stat.st_size / 1e6:.1f} MB)")


def newest_checkpoint(source_dir: Path, pattern: str) -> Path:
    if not source_dir.is_dir():
        fail(f"source directory not found: {source_dir}")
    candidates = sorted(source_dir.glob(pattern), key=lambda p: p.stat().st_mtime)
    if not candidates:
        fail(f"no checkpoint matching {pattern!r} found in {source_dir}")
    return candidates[-1]


def validate_checkpoint(path: Path) -> dict:
    """Prove the checkpoint rebuilds + strictly loads, using the exact loader
    the pipeline agent uses (single source of truth in walls/unet.py).

    Returns the architecture metadata for the meta file.
    """
    from backend.services.walls.unet import load_wall_model

    try:
        model, meta = load_wall_model(path, device="cpu")
    except Exception as e:
        fail(str(e))

    n_params = sum(p.numel() for p in model.parameters())
    print(f"Validated: smp.Unet({meta['encoder_name']!r}, "
          f"in_channels={meta['in_channels']}), {n_params:,} params")
    return {k: meta[k] for k in ("encoder_name", "in_channels", "model_checkpoint_id")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                        help=f"directory holding trained checkpoints (default: {DEFAULT_SOURCE})")
    parser.add_argument("--pattern", default="*.pt",
                        help="glob for checkpoint files (default: *.pt)")
    args = parser.parse_args()

    source = args.source.expanduser()
    src = newest_checkpoint(source, args.pattern)
    print(f"Newest checkpoint: {src} "
          f"(mtime {datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec='seconds')})")

    arch_meta = validate_checkpoint(src)

    WEIGHTS_DIR.mkdir(parents=True, exist_ok=True)
    dest = WEIGHTS_DIR / "wall_unet.pt"
    shutil.copy2(src, dest)
    digest = sha256_file(dest)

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

    sync_sam_weights(source)


if __name__ == "__main__":
    main()
