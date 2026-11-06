#!/usr/bin/env python3
"""
VLM interactive detection — STEP 1 of 2: render + tile a drawing.

Renders a PDF (page 0) to a full-resolution raster and cuts it into overlapping
tiles small enough for a vision model (or a human/Claude-Code operator) to see
the symbols clearly — the whole-sheet view downsamples them into oblivion.

Writes, into the output dir:
  - plan_full.png            the full render (reference / what boxes are relative to)
  - tile_000.png, ...        overlapping tiles, each at most --tile px
  - tiles_index.json         {image_size:[W,H], dpi, tile_size, overlap,
                              tiles:[{index,x0,y0,valid_w,valid_h,file}]}

Then read the tiles, note each element's box IN TILE-LOCAL pixels, and feed them
to scripts/vlm_detect_write.py (STEP 2), which maps them to full-render pixels,
dedups the tile-overlap seams, and writes vlm_detections.json for the pipeline
(run with DETECTION_BACKEND=vlm VLM_SOURCE=interactive).

Usage:
    python scripts/vlm_detect_prep.py "<plan>.pdf" --out vlm_prep/<name>
    python scripts/vlm_detect_prep.py "<plan>.pdf"            # out defaults to ./vlm_prep/<stem>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import fitz  # PyMuPDF
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.services.walls.tiling import tile_image  # noqa: E402

Image.MAX_IMAGE_PIXELS = None  # full E-size sheets exceed PIL's DoS guard


def render_pdf(pdf_path: str, dpi: int, max_megapixels: float) -> tuple[np.ndarray, int]:
    """Render page 0 to an RGB array, reducing dpi to stay under the pixel budget."""
    doc = fitz.open(pdf_path)
    page = doc[0]
    w_in = page.rect.width / 72.0
    h_in = page.rect.height / 72.0
    budget = max_megapixels * 1_000_000
    while dpi > 72 and (w_in * dpi) * (h_in * dpi) > budget:
        dpi = int(dpi * 0.9)
    mat = fitz.Matrix(dpi / 72.0, dpi / 72.0)
    pix = page.get_pixmap(matrix=mat)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n == 4:
        img = img[:, :, :3]
    elif pix.n == 1:
        img = np.repeat(img, 3, axis=2)
    doc.close()
    return np.ascontiguousarray(img), dpi


def main() -> int:
    ap = argparse.ArgumentParser(description="Render + tile a drawing for VLM detection.")
    ap.add_argument("pdf", help="path to the PDF")
    ap.add_argument("--out", default=None, help="output dir (default ./vlm_prep/<stem>)")
    ap.add_argument("--dpi", type=int, default=300)
    ap.add_argument("--tile", type=int, default=1400, help="tile size px")
    ap.add_argument("--overlap", type=int, default=200, help="tile overlap px")
    ap.add_argument("--max-mp", type=float, default=40.0, help="max render megapixels")
    args = ap.parse_args()

    pdf = Path(args.pdf)
    if not pdf.exists():
        print(f"error: no such file: {pdf}", file=sys.stderr)
        return 2
    out = Path(args.out) if args.out else Path("vlm_prep") / pdf.stem
    out.mkdir(parents=True, exist_ok=True)

    img, dpi = render_pdf(str(pdf), args.dpi, args.max_mp)
    H, W = img.shape[:2]
    Image.fromarray(img).save(out / "plan_full.png")

    tiles, grid = tile_image(img, args.tile, args.overlap)
    index = {"image_size": [W, H], "dpi": dpi, "tile_size": args.tile,
             "overlap": args.overlap, "source_pdf": str(pdf), "tiles": []}
    for t in tiles:
        fname = f"tile_{t.index:03d}.png"
        # save only the valid (un-padded) region so what you see is real ink
        Image.fromarray(t.image[: t.valid_h, : t.valid_w]).save(out / fname)
        index["tiles"].append({"index": t.index, "x0": t.x0, "y0": t.y0,
                               "valid_w": t.valid_w, "valid_h": t.valid_h, "file": fname})
    (out / "tiles_index.json").write_text(json.dumps(index, indent=2))

    print(f"rendered {W}x{H}px @ {dpi}dpi  ->  {len(tiles)} tiles "
          f"({args.tile}px / {args.overlap}px overlap)")
    print(f"out dir: {out}")
    print(f"index:   {out/'tiles_index.json'}")
    print("next: read the tiles, then scripts/vlm_detect_write.py --index "
          f"{out/'tiles_index.json'} --boxes <your_boxes.json> --out <job>/vlm_detections.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
