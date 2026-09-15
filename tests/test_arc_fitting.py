"""Curved-wall arc fitting: circle fit, the arc-vs-corner gate, run decomposition."""
import math

import pytest

from backend.services.walls.arcs import arc_gate, fit_circle_kasa, fit_two_lines
from backend.services.walls.arc_traces import attach_arc_traces, split_curved_runs
from backend.services.walls.config import WallConfig
from backend.services.walls.fitting import fit_run_segments


def _circle(cx, cy, r, deg0, deg1, step=2):
    return [(cx + r * math.cos(math.radians(t)), cy + r * math.sin(math.radians(t)))
            for t in range(deg0, deg1 + 1, step)]


def test_fit_circle_kasa_recovers_a_known_circle():
    cx, cy, r, rms = fit_circle_kasa(_circle(500, 500, 200, 0, 90))
    assert abs(cx - 500) < 1e-6 and abs(cy - 500) < 1e-6
    assert abs(r - 200) < 1e-6 and rms < 1e-6


def test_fit_two_lines_abstains_on_short_runs():
    # Fewer than six vertices cannot be split into two over-determined sides, so the
    # two-line hypothesis abstains (inf) and the arc decision falls to the other gates.
    assert fit_two_lines([(0, 0), (10, 0), (20, 1), (30, 3)]) == math.inf


def test_arc_gate_accepts_a_curve_rejects_two_straight_walls():
    arc = _circle(0, 0, 200, 0, 90)
    _cx, _cy, _r, rms = fit_circle_kasa(arc)
    ok, _ = arc_gate(arc, rms, WallConfig())
    assert ok

    # An L: two straight walls meeting at a right angle — not a curve.
    ell = [(x, 0.0) for x in range(0, 101, 10)] + [(100.0, y) for y in range(10, 101, 10)]
    _cx, _cy, _r, rms2 = fit_circle_kasa(ell)
    ok2, reason = arc_gate(ell, rms2, WallConfig())
    assert not ok2 and reason == "two_straight_walls_fit_better"


def test_fit_run_segments_flags_curve_and_leaves_line_straight():
    cfg = WallConfig()
    _s, _r, curved_arc = fit_run_segments([_circle(500, 500, 200, 0, 90)], cfg,
                                          thick_at=lambda x, y: 8.0)
    assert any(curved_arc)

    line = [(float(x), 300.0) for x in range(100, 701, 10)]
    _s, _r, curved_line = fit_run_segments([line], cfg, thick_at=lambda x, y: 8.0)
    assert not any(curved_line)


def test_attach_arc_traces_emits_one_arc_and_honours_radius_gate():
    cfg = WallConfig()
    segs, run_ids, curved = fit_run_segments([_circle(500, 500, 200, 0, 90)], cfg,
                                             thick_at=lambda x, y: 8.0)
    _straight, curved_runs = split_curved_runs(segs, run_ids, curved)
    traces, junctions = attach_arc_traces([], [], curved_runs, cfg)
    arcs = [t for t in traces if t.kind == "arc"]
    assert len(arcs) == 1
    a = arcs[0]
    assert abs(a.arc_radius - 200) < 1.0
    assert a.arc_center is not None and a.start_junction_id is not None

    # A tight radius (below arc_min_radius_px) is rejected as a curved wall.
    segs2, run2, cv2 = fit_run_segments([_circle(0, 0, 15, 0, 179, step=6)], cfg,
                                        thick_at=lambda x, y: 6.0)
    _s2, curved_runs2 = split_curved_runs(segs2, run2, cv2)
    traces2, _ = attach_arc_traces([], [], curved_runs2, cfg)
    assert not any(t.kind == "arc" for t in traces2)
