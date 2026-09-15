"""Find a drawing sheet's title-block strip, so wall detection can leave it out.

Vendored from wall-detector's `wall_runtime/grid/title_block.py`, like the rest of this package.

A sheet's title block is a tall panel of logos, consultant tables and revision boxes along its right
edge, and the wall UNet paints walls into it. On wall-detector's held-out tiles, 26,053 of the
checkpoint rect21's 26,978 title-block false-positive pixels sat on a single tile.

The strip is found from the drawing's own rules, not learnt. At 300 DPI the sheet frame and the title
block's border are full-height lines: the only columns in the right-hand fifth of the sheet that are
dark over most of their height. The strip runs from the title block's border (the second such rule
from the right, past 85% of the width and at least MIN_WIDTH_PX left of the frame) to the frame.

Measured in wall-detector:
- Found on TD-A-110 (x 12726-13907 of 14043 px), 376 (x 12596-13836) and all nine MRS-326 sheets
  (x 12719-13900).
- Not found on the k19081 pages, whose title block starts at about 0.74 of the width.
- Blanking it lifts held-out F1 by 1.2-2 points with recall unchanged: rect21 goes from 0.875 to 0.887.
"""

from __future__ import annotations

from typing import Optional, Tuple

import numpy as np

DARK = 220            # a pixel below this is ink
MIN_DARK_FRAC = 0.6   # a rule is dark over at least this fraction of the sheet height
SEARCH_FROM = 0.80    # only the right-hand fifth of the sheet is searched
MIN_BORDER_X = 0.85   # the title block's border lies past this fraction of the width
MIN_WIDTH_PX = 300    # and at least this far left of the frame (1 inch at 300 DPI)
GROUP_GAP_PX = 3      # dark columns this close together are one rule


def find_title_block_strip(gray: np.ndarray) -> Optional[Tuple[int, int]]:
    """(x0, x1): the title block from its border rule to the sheet frame, or None if there is none."""
    h, w = gray.shape[:2]
    xs0 = int(w * SEARCH_FROM)
    frac = (gray[:, xs0:] < DARK).mean(axis=0)
    groups: list = []
    for x in np.flatnonzero(frac > MIN_DARK_FRAC) + xs0:
        if groups and x - groups[-1][-1] <= GROUP_GAP_PX:
            groups[-1].append(int(x))
        else:
            groups.append([int(x)])
    centres = sorted((int(np.mean(g)) for g in groups), reverse=True)
    if len(centres) < 2:
        return None
    x0 = next((c for c in centres[1:] if c > MIN_BORDER_X * w and centres[0] - c > MIN_WIDTH_PX), None)
    return (x0, centres[0]) if x0 is not None else None


def blank_strip(mask: np.ndarray, strip: Optional[Tuple[int, int]]) -> np.ndarray:
    """A copy of `mask` with every pixel in the strip's columns set to 0; the mask itself if no strip."""
    if strip is None:
        return mask
    out = mask.copy()
    out[:, strip[0]:strip[1]] = 0
    return out
