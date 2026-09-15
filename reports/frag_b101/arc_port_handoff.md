# Handoff to the vectorizer-port session — preserve the arc path

Written by the session that built curved-wall support (arc fitting → recipe →
Revit `Arc.Create`). That work is **live and validated end-to-end in Revit** as of
2026-09-15. The vectorizer port must not regress it. This session is standing
down from all wall-vectorizer files — clean runway.

## Clean base (verified)
- `main` @ `bfd5126a`: linear history, includes `d9f88b37` (C# `App.cs` arc
  commit) and the full curved-wall stack. No divergence.
- **Uncommitted working-tree changes to preserve / build on top of (NOT revert):**
  `channel=1` in `wall_detection_agent.py`, the arc + `suppress_title_block`
  config in `walls/config.py`, and new `walls/title_block.py`.

## The locked contract the port MUST keep intact

Curved walls flow through these stages; the deployed Revit add-in depends on the
final format, so it cannot change:

1. **Vectorizer output** — a curved wall is a `WallTrace` with `kind="arc"` +
   `arc_center` / `arc_radius` / `arc_start_deg` / `arc_end_deg` and a dense arc
   `centerline`. (v5 fields already on `walls/types.py:WallTrace`.)
2. **Detection agent** (`wall_detection_agent.py`) emits `kind:"arc"` + `arc_mid`
   (mid of the centerline) + a full-centerline bbox for arc traces.
3. **Geometry** (`geometry_generator._build_wall_parameters`) emits
   `kind:"arc"` + `mid_point` in world mm (same Y-flip as endpoints).
4. **Recipe → C#**: `Arc.Create(start, end, mid)` — 3 world-mm points. **DEPLOYED
   and working.** Do not change this wire format.
5. The two wall reconcilers skip `kind=="arc"` walls; `drop_thin_arcs` applies the
   thickness floor to arcs. Keep both.

`fit_runs=True` gates arc fitting (config). v5's current arc path lives in
`walls/arc_traces.py` + `walls/fitting.py` + `walls/arcs.py` (a surgical MVP:
curved runs are split out, refit to one circle, welded back — arcs never enter
`graph_regularize`).

## What this means for the port

wall-detector's vectorizer has its OWN native arc extraction (`extract_arcs`,
`fit_runs`). When you port it, **reconcile the arc handling** — either:
- keep v5's `arc_traces.py` MVP layered on the ported vectorizer, OR
- use wall_runtime's native `extract_arcs`,

but **the output must still populate `WallTrace.kind/arc_center/arc_radius/
arc_start_deg/arc_end_deg`**, so steps 2–4 above keep producing the recipe
`kind:"arc"` + `mid_point` the add-in needs. If arcs come out as `kind="line"`,
curved walls silently revert to straight chords in Revit.

## Verification after the port
1. `pytest -q` (esp. `tests/test_arc_fitting.py`, `tests/test_mesh_names.py`).
2. Re-measure B101 fragments/free-ends (your harness).
3. **Arc regression check:** a B101 run must still yield walls with `kind=="arc"`
   in `transaction.json` (last good run had 3). Confirm before declaring done.
4. glTF still renders those as curves (`gltf_exporter._arc_wall_mesh`).
