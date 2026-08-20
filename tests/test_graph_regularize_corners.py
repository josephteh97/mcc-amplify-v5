"""Corner survival through graph_regularize.

Job 4ab002dd shipped 4070 walls with 3163 free ends, 1341 of which stopped
within 60px of another free end with a FULLY CONTINUOUS mask between the
two — the ink turned the corner and the vectorizer dropped it. The cause was
the min-length filter deleting the short chamfer trace that the skeleton
leaves where two thick walls meet: 4478 of its 5720 victims carried arms at
both ends, so each deletion punched a hole in the graph, and the corner
closure that follows only ever scans FREE ends, so it could not repair one.

These tests pin the corner surviving, and pin the three things the fix must
not do: rescue a stub, collapse a curve to a point, or invent a wall.
"""
from math import hypot

import pytest

from backend.services.walls.config import WallConfig
from backend.services.walls.graph_regularize import graph_regularize
from backend.services.walls.types import JunctionPoint, WallTrace


def _cfg(**kw):
    c = WallConfig()
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _j(jid, x, y):
    return JunctionPoint(id=jid, position=(float(x), float(y)),
                         kind="endpoint", degree=0)


def _t(tid, a, b, thickness=20.0):
    (x0, y0), (x1, y1) = a[1], b[1]
    return WallTrace(
        id=tid,
        centerline=[(float(x0), float(y0)), (float(x1), float(y1))],
        thickness_px=thickness,
        length_px=hypot(x1 - x0, y1 - y0),
        orientation_deg=0.0,
        start_junction_id=a[0],
        end_junction_id=b[0],
    )


def _run(traces, junctions, config=None, thickness=20.0):
    return graph_regularize(
        traces, junctions, config or _cfg(), lambda t: thickness
    )


def _incidence(traces):
    inc = {}
    for t in traces:
        inc.setdefault(t.start_junction_id, []).append(t.id)
        inc.setdefault(t.end_junction_id, []).append(t.id)
    return inc


def _free_ends(traces):
    return [jid for jid, ids in _incidence(traces).items() if len(ids) == 1]


# --- an L whose corner is a short chamfer ----------------------------------
#
#   A (horizontal, 300px) ends at (300,0); a 12px chamfer turns down to
#   (306,12); B (vertical, 300px) runs from there to (306,312).  12px is
#   below min_segment_length_px, and the chamfer turns far enough that the
#   chain collapse refuses it — so the min-length filter used to delete it.

def _l_corner(chamfer_len=12.0):
    d = chamfer_len / hypot(1.0, 2.0)
    ja, jb = _j(1, 0, 0), _j(2, 300, 0)
    jc = _j(3, 300 + d, 0 + 2 * d)
    jd = _j(4, 300 + d, 300)
    traces = [_t(10, (1, ja.position), (2, jb.position)),
              _t(11, (2, jb.position), (3, jc.position)),
              _t(12, (3, jc.position), (4, jd.position))]
    return traces, [ja, jb, jc, jd]


def test_the_two_arms_of_an_l_end_on_one_shared_junction():
    traces, junctions = _run(*_l_corner())
    inc = _incidence(traces)
    shared = [jid for jid, ids in inc.items() if len(ids) >= 2]
    assert len(traces) == 2, "the chamfer is not kept as a wall of its own"
    assert len(shared) == 1, f"the arms do not meet: {inc}"
    assert len(_free_ends(traces)) == 2, "an L has exactly two loose ends"


def test_the_arms_reach_the_corner_instead_of_stopping_short_of_it():
    traces, junctions = _run(*_l_corner())
    jm = {j.id: j for j in junctions}
    inc = _incidence(traces)
    corner = jm[[jid for jid, ids in inc.items() if len(ids) >= 2][0]]
    horizontal = next(t for t in traces if abs(t.orientation_deg % 180.0) < 45.0)
    vertical = next(t for t in traces if t is not horizontal)
    # Every arm's far end is untouched, and both now terminate ON the corner.
    assert min(hypot(p[0] - corner.position[0], p[1] - corner.position[1])
               for p in (horizontal.centerline[0], horizontal.centerline[-1])) \
        == pytest.approx(0.0, abs=1e-6)
    assert min(hypot(p[0] - corner.position[0], p[1] - corner.position[1])
               for p in (vertical.centerline[0], vertical.centerline[-1])) \
        == pytest.approx(0.0, abs=1e-6)
    assert horizontal.length_px > 290.0 and vertical.length_px > 290.0


def test_a_deleted_chamfer_leaves_the_arms_apart():
    """The defect itself, pinned: with the dissolve disabled the corner goes."""
    import backend.services.walls.graph_regularize as GR
    real = GR._dissolve_short_connectors
    GR._dissolve_short_connectors = lambda *a, **k: 0
    try:
        traces, junctions = _run(*_l_corner())
    finally:
        GR._dissolve_short_connectors = real
    inc = _incidence(traces)
    assert len(_free_ends(traces)) == 4, (
        "without the dissolve both arms should be left loose at the corner"
    )
    assert not [jid for jid, ids in inc.items() if len(ids) >= 2]


# --- the three things it must not do ---------------------------------------

def test_a_short_stub_hanging_off_a_wall_is_still_deleted():
    """A free end is the min-length filter's own business, not a corner."""
    ja, jb, jc = _j(1, 0, 0), _j(2, 300, 0), _j(3, 306, 12)
    traces = [_t(10, (1, ja.position), (2, jb.position)),
              _t(11, (2, jb.position), (3, jc.position))]  # 13.4px, free end
    out, _ = _run(traces, [ja, jb, jc])
    assert len(out) == 1, "the stub survived"
    assert out[0].length_px == pytest.approx(300.0, abs=1.0)


def test_a_run_of_short_jogs_is_not_swallowed_into_one_straight_wall():
    """The cluster span cap, pinned.

    Merging moves a junction to the midpoint, so without a bound on how far
    a cluster may spread, each merge drags it toward the next vertex and the
    cluster walks the whole chain — a 96px run of 12px jogs comes out as one
    straight wall with the jogs erased. On job 4ab002dd removing the cap ate
    327 junctions and 5.7 kpx of wall length.
    """
    cfg = _cfg(min_segment_length_px=20.0)
    pts = [(-300.0, 0.0)]
    pts += [(i * 12.0, 8.0 if i % 2 else 0.0) for i in range(9)]
    pts += [(8 * 12.0 + 300.0, 0.0)]
    js = [_j(i + 1, x, y) for i, (x, y) in enumerate(pts)]
    traces = [_t(20 + i, (i + 1, js[i].position), (i + 2, js[i + 1].position))
              for i in range(len(pts) - 1)]
    out, junctions = _run(traces, js, cfg)
    assert len(out) >= 2, "the whole jogged run became one straight wall"
    assert len(junctions) > 2, (
        f"the run collapsed onto a single pair of junctions: "
        f"{[j.position for j in junctions]}"
    )


def test_an_isolated_short_wall_with_two_free_ends_still_dies():
    ja, jb = _j(1, 0, 0), _j(2, 11, 0)
    out, _ = _run([_t(10, (1, ja.position), (2, jb.position))], [ja, jb])
    assert out == []


def test_dissolving_does_not_lengthen_the_wall_run_it_repairs():
    """The corner is put back, not invented: the L's reach is unchanged."""
    traces, junctions = _run(*_l_corner())
    jm = {j.id: j for j in junctions}
    xs = [j.position[0] for j in jm.values()]
    ys = [j.position[1] for j in jm.values()]
    assert max(xs) - min(xs) == pytest.approx(306.0, abs=8.0)
    assert max(ys) - min(ys) == pytest.approx(300.0, abs=14.0)


def test_a_full_length_wall_between_two_corners_is_never_dissolved():
    """The length test, pinned.

    Every other fixture here hangs its long arms off a free end, where the
    degree guard already protects them. A wall running BETWEEN two corners
    has arms at both ends and is a connector by every other test in the
    function — only its length says it is a wall and not a chamfer. Drop
    that check and the 200px wall below vanishes, its two corners merged
    into one point.
    """
    ja, jb = _j(1, 0, -150), _j(2, 0, 0)
    jc, jd = _j(3, 200, 0), _j(4, 200, 150)
    traces = [_t(10, (1, ja.position), (2, jb.position)),
              _t(11, (2, jb.position), (3, jc.position)),   # the wall, 200px
              _t(12, (3, jc.position), (4, jd.position))]
    out, junctions = _run(traces, [ja, jb, jc, jd])
    assert len(out) == 3, (
        f"the wall between the two corners was dissolved: "
        f"{[(t.id, round(t.length_px, 1)) for t in out]}"
    )
    wall = next(t for t in out if t.id == 11)
    assert wall.length_px == pytest.approx(200.0, abs=1.0)
    assert len(junctions) == 4, "the two corners were merged into one"


def test_an_arm_is_measured_from_where_the_merge_left_it():
    """The centerline resync, pinned.

    The min-length filter measures `centerline`, not the junction map. An
    arm whose corner junction has just moved reads at its OLD length there,
    and a drop is not reversible — the next loop iteration cannot bring the
    trace back. Here the arm is 18.8px as drawn and 24.4px once the chamfer
    dissolves; unsynced it reads short and is deleted. On job 4ab002dd not
    syncing costs 444 traces and 11 kpx of wall length, and leaves 206 MORE
    free ends than doing nothing at all.
    """
    ja, jb = _j(1, 283, -8), _j(2, 300, 0)      # arm A, 18.8px, turns 24.7deg
    jc, jd = _j(3, 312, 0), _j(4, 312, 300)     # 12px chamfer, then arm B
    traces = [_t(10, (1, ja.position), (2, jb.position)),
              _t(11, (2, jb.position), (3, jc.position)),
              _t(12, (3, jc.position), (4, jd.position))]
    out, _ = _run(traces, [ja, jb, jc, jd])
    assert len(out) == 2, (
        "the short arm was measured before the merge moved its corner: "
        f"{[(t.id, round(t.length_px, 1)) for t in out]}"
    )
    assert 10 in {t.id for t in out}, "the arm the corner lengthened was dropped"


# --- degenerate shapes the merge must survive ------------------------------

def test_two_traces_between_the_same_pair_of_junctions_do_not_self_loop():
    ja, jb = _j(1, 0, 0), _j(2, 12, 0)
    jc, jd = _j(3, -300, 0), _j(4, 312, 0)
    traces = [_t(10, (3, jc.position), (1, ja.position)),
              _t(11, (1, ja.position), (2, jb.position)),
              _t(12, (1, ja.position), (2, jb.position)),
              _t(13, (2, jb.position), (4, jd.position))]
    out, junctions = _run(traces, [ja, jb, jc, jd])
    for t in out:
        assert t.start_junction_id != t.end_junction_id, "a self-loop survived"
    ids = {j.id for j in junctions}
    for t in out:
        assert t.start_junction_id in ids and t.end_junction_id in ids


def test_the_stage_is_idempotent():
    traces, junctions = _run(*_l_corner())
    again_t, again_j = _run(traces, junctions)
    assert len(again_t) == len(traces)
    assert len(again_j) == len(junctions)
    assert sorted(round(t.length_px, 6) for t in again_t) == \
        sorted(round(t.length_px, 6) for t in traces)
