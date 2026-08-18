"""Room-fill suppression: it must eat washes and never eat linework.

Every test mutation-checked. The dangerous failure here is silent and one-way:
this project colours its walls by phase (cyan = existing, magenta = new), so a
filter that keyed on hue instead of thickness would erase the very walls the
pipeline exists to model — and the only symptom would be a plan with fewer walls
in it, which is exactly what a bad detection looks like anyway.
"""
import numpy as np

from backend.services.walls.config import WallConfig
from backend.services.walls.phase_filter import (
    area_fill_mask, prepare_model_input, to_model_input, whiten_area_fills,
)

CFG = WallConfig()
SHAPE = (600, 600)
WASH = (150, 200, 240)          # pale blue room function fill
CYAN_LINE = (0, 190, 200)       # a phase-coloured wall stroke


def _page():
    return np.full(SHAPE + (3,), 255, np.uint8)


def test_a_room_wash_is_whitened():
    img = _page()
    img[100:500, 100:500] = WASH                  # 400 px across — no wall is
    assert area_fill_mask(img, CFG)[300, 300]
    out = whiten_area_fills(img, CFG)
    assert (out[100:500, 100:500] == 255).all(), "including the corners"
    assert (out[:100] == 255).all(), "and the page around it is untouched"


def test_a_phase_coloured_wall_stroke_survives():
    """THE ONE THAT MATTERS. Cyan is existing structure and must reach the model.
    A hue-keyed filter passes every other test in this file and fails this one."""
    img = _page()
    img[300:312, 50:550] = CYAN_LINE              # a 12 px wall, 500 px long
    assert not area_fill_mask(img, CFG).any()
    assert (whiten_area_fills(img, CFG) == img).all()


def test_a_wall_stroke_crossing_a_wash_still_survives_as_linework():
    """THE OTHER ONE THAT MATTERS. Expanding the surviving cores to their whole
    connected component — the obvious spelling — erases this stroke end to end,
    because touching the wash joins its component. An opening keeps it."""
    img = _page()
    img[100:500, 100:500] = WASH
    img[300:312, 50:550] = CYAN_LINE
    fills = area_fill_mask(img, CFG)
    assert fills[150, 150]                        # the wash goes
    assert not fills[305, 60]                     # the stroke outside it stays
    assert not fills[305, 540]                    # both sides, not just the near one


def test_where_a_stroke_crosses_a_wash_the_wash_wins():
    """Known and bounded, pinned so it is a decision rather than a surprise: the
    overlap itself is whitened. Washes in these drawings are laid between walls,
    so this costs the crossing, not the wall."""
    img = _page()
    img[100:500, 100:500] = WASH
    img[300:312, 50:550] = CYAN_LINE
    assert area_fill_mask(img, CFG)[305, 300]


def test_a_page_with_no_colour_is_returned_untouched():
    img = _page()
    img[300:312, 50:550] = (20, 20, 20)           # plain black linework
    assert not area_fill_mask(img, CFG).any()
    assert whiten_area_fills(img, CFG) is img     # not even a copy


def test_a_wash_narrower_than_a_wall_is_left_alone():
    """The threshold is a physical claim — "no wall is wider than this" — so a
    coloured band under it has to be treated as possible linework."""
    img = _page()
    thin = int(CFG.area_fill_max_wall_px) - 10
    img[300:300 + thin, 50:550] = WASH
    assert not area_fill_mask(img, CFG).any()


def test_the_filter_can_be_turned_off():
    img = _page()
    img[100:500, 100:500] = WASH
    off = prepare_model_input(img, WallConfig(area_fill_filter=False, magenta_filter=False), 3)
    assert (off == to_model_input(img, 3)).all()
    on = prepare_model_input(img, WallConfig(area_fill_filter=True, magenta_filter=False), 3)
    assert (on[300, 300] == 255).all()


def test_turning_the_filter_on_changes_the_cache_key():
    """It joins config_hash, so a retune cannot serve results from the old one."""
    assert WallConfig(area_fill_filter=True).config_hash() \
        != WallConfig(area_fill_filter=False).config_hash()
    assert WallConfig(area_fill_max_wall_px=90.0).config_hash() \
        != WallConfig(area_fill_max_wall_px=60.0).config_hash()


def test_the_model_input_is_still_bgr_for_a_three_channel_checkpoint():
    """The filter runs on RGB; the channel conversion must stay last, or the
    3-channel model silently gets red and blue swapped."""
    img = _page()
    img[0, 0] = (10, 20, 200)                     # RGB: mostly blue
    out = prepare_model_input(img, WallConfig(area_fill_filter=True, magenta_filter=False), 3)
    assert tuple(out[0, 0]) == (200, 20, 10)      # BGR


def test_the_room_fill_filter_is_off_by_default():
    """Pinned so turning it on is a decision with a measurement behind it. On the
    deployed checkpoint it moves colour_share 0.258 -> 0.252 for ~30 s a job: the
    model fires on the fixture linework inside the rooms, which the washes merely
    sit under, so whitening them barely moves the mask. It earns its place on a
    weaker checkpoint (0.370 -> 0.295 on the final-epoch one)."""
    assert WallConfig().area_fill_filter is False
    assert WallConfig().magenta_filter is True      # this one is load-bearing
