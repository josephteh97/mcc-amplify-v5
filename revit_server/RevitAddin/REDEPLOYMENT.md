# Revit Add-in Redeployment Guide

How to rebuild and redeploy the Windows Revit add-in (`RevitModelBuilderAddin`)
so the Linux pipeline's changes actually take effect. Written after a long
debugging session where **the add-in appeared deployed but wasn't** — every
gotcha below cost real time, so follow the verification steps, don't skip them.

---

## What you are deploying (read once)

- **The live add-in is `revit_server/RevitAddin/App.cs`** (project
  `RevitModelBuilder.csproj`), which serves **`POST /build-model`** on **TCP
  port 5000** and reads the flat recipe JSON directly (`WallItem` etc. use
  `[JsonProperty("start_point")]`).
- It is **NOT** `revit_server/csharp_service/` (that serves `/build`, a different
  endpoint) and **NOT** `revit_server/RevitService/ModelBuilder.cs` (uses a
  nested `Curve.Start` schema the pipeline does not send). Ignore those two when
  chasing a `/build-model` behaviour.
- The `.addin` manifest (`RevitModelBuilder.addin`) uses a **relative** assembly
  path, so Revit loads the DLL from the folder the manifest sits in:
  `C:\ProgramData\Autodesk\Revit\Addins\2023\`. That is the only DLL that runs.

> ⚠️ The Windows checkout may have an **unrelated git history** to the Linux
> repo (`git pull` fails with *"refusing to merge unrelated histories"*).
> **Do not force-merge it** — it will conflict and can break your working add-in.
> Sync code by editing files directly or copying single files, never `git pull`.

---

## Redeployment — the 5 steps

Run PowerShell **as Administrator** on the Windows machine.

### 1. Edit the source
Make your change in `revit_server\RevitAddin\App.cs`. Confirm it's actually in
the file you're about to build (edited the right file, saved it):
```powershell
cd "C:\MyDocuments\1. Projects\mcc-amplify-v5\revit_server\RevitAddin"   # quotes required: path has a space
Select-String -Path .\App.cs -Pattern "Arc.Create","MidPoint"   # your change's keywords
```
If this prints nothing, your edit is not in this file — stop and fix that first.

### 2. Build (Release)
```powershell
dotnet clean
dotnet build -c Release
```
A successful build produces `bin\Release\net48\RevitModelBuilderAddin.dll`.
**Use the Release build for deployment, not Debug.** Note its timestamp — you'll
verify it lands:
```powershell
Get-Item ".\bin\Release\net48\RevitModelBuilderAddin.dll" | Select LastWriteTime
```

### 3. Deploy the DLL (and manifest, first time only)
```powershell
$addins = "C:\ProgramData\Autodesk\Revit\Addins\2023"
New-Item -ItemType Directory -Force -Path $addins | Out-Null
Copy-Item ".\RevitModelBuilder.addin" $addins -Force                       # first time only
Copy-Item ".\bin\Release\net48\RevitModelBuilderAddin.dll" $addins -Force
# Verify the DEPLOYED copy is the one you just built (timestamps must match):
Get-Item "$addins\RevitModelBuilderAddin.dll" | Select LastWriteTime
```

### 4. Kill EVERY running Revit — this is the step everyone forgets
An already-running Revit keeps port 5000 bound with the **old** DLL. Launching a
second Revit does **not** take over the port — the old one keeps answering every
build. You must fully close the old instance first.
```powershell
Get-Process Revit -ErrorAction SilentlyContinue | Stop-Process -Force
netstat -ano | findstr "LISTENING" | findstr ":5000"    # must print NOTHING
```
If that still prints a `LISTENING` line, a Revit (or its server) is still up —
find and kill it (`Stop-Process -Id <PID> -Force`) before continuing.

### 5. Launch Revit and confirm the server is live on the new DLL
```powershell
Start-Process "C:\Program Files\Autodesk\Revit 2023\Revit.exe"
# wait ~30–60s for the UI to finish loading (the HTTP server starts AFTER the UI)
netstat -ano | findstr "LISTENING" | findstr ":5000"    # now MUST show TCP 0.0.0.0:5000 ... LISTENING
```
Once you see the `LISTENING` line, the new add-in is serving. Tell the Linux side
to re-run a job.

---

## How to verify the change actually took effect

Element IDs are **not** a reliable canary — an older Windows checkout predates
that feature and will always report zero, regardless of your change.

The reliable signal is the **RVT file size**. For an identical input recipe, the
`.rvt` is byte-for-byte the same size on every build **until the C# logic
changes**. When the new code runs, the geometry differs and the size moves.

- Baseline (straight-wall build of B101): **6,066,176 bytes**.
- After a real change (e.g. curved walls): the number **changes**.

If you redeploy and the size is **still identical**, the new code is **not
running** — go back to steps 1–4 (usually step 4: old Revit still holding 5000,
or step 3: you copied a stale DLL).

---

## Troubleshooting — symptom → cause

| Symptom | Cause | Fix |
|---|---|---|
| RVT byte-identical after redeploy | Old Revit still bound to :5000 | Step 4 — kill all Revit, verify :5000 free, relaunch |
| RVT byte-identical, :5000 was free | Deployed DLL is stale / build didn't include your edit | Step 1 `Select-String` your change; step 3 verify deployed DLL timestamp = build time |
| Your source change "isn't there" | Edited the wrong file/project | It must be `revit_server/RevitAddin/App.cs` (serves `/build-model`), not `csharp_service` or `RevitService` |
| `git pull` → "refusing to merge unrelated histories" | Windows repo ≠ Linux repo history | Don't pull. Edit files directly / copy single files |
| Walls build but all straight | `WallItem` missing `[JsonProperty("kind")]`/`MidPoint`, or `CreateWalls` has no `Arc.Create` branch | Add both (see the arc example below) |
| 0 element IDs on every build | Windows checkout predates the element-id feature | Cosmetic here; not the curve problem. Ignore as a canary |
| Revit shows a "Can't keep elements joined" warning | 3+ walls meet at one junction; Revit can't auto-join all | Benign — pipeline auto-detaches (`JOIN-RESOLVED`); accept it |

---

## Appendix — worked example: curved (arc) walls

The pipeline emits a curved wall as three world-mm points in the recipe:
`kind: "arc"` plus `start_point` / `end_point` / `mid_point`. The add-in rebuilds
it with `Arc.Create(start, end, mid)`.

**`WallItem` class — add two fields:**
```csharp
[JsonProperty("kind")]      public string    Kind     { get; set; } = "line";
[JsonProperty("mid_point")] public PointData MidPoint { get; set; }
```

**`CreateWalls` — branch the curve before `Wall.Create`:**
```csharp
Curve wallCurve;
if (w.Kind == "arc" && w.MidPoint != null)
{
    XYZ mid = Pt(w.MidPoint);
    XYZ v1 = end - start, v2 = mid - start;
    bool collinear = v1.CrossProduct(v2).GetLength() < 1e-6;   // Arc.Create throws on collinear
    wallCurve = collinear ? (Curve)Line.CreateBound(start, end)
                          : (Curve)Arc.Create(start, end, mid);
}
else
{
    wallCurve = Line.CreateBound(start, end);
}
Wall.Create(doc, wallCurve, defaultType.Id, baseLevel.Id, height, 0.0, false, w.IsStructural);
```
`Arc` and `Curve` live in `Autodesk.Revit.DB` (same namespace as `Line`) — no new
`using` needed. Straight walls are unchanged.

---

## Appendix — worked example: core walls (filled poché regions)

A **core wall** (shear / lift-core wall) is a filled region, not a stroke. The
pipeline emits it as a **closed loop of world-mm edges** under a separate recipe
array `core_walls` (NOT `walls`), so the add-in builds it as a ring of straight
walls — one `Wall.Create` per edge. No new geometry primitive: it reuses the exact
straight-wall path.

> ⚠️ Status: the Linux side ships this array today but it is **empty** until the
> 2-channel core-wall model is deployed. Wiring the C# now is safe (it simply
> builds nothing until `core_walls` is non-empty) but not yet urgent.

**Recipe shape** (each entry):
```json
{ "id": "core_wall_0",
  "edges": [ {"start_point": {"x":..,"y":..,"z":0}, "end_point": {"x":..,"y":..,"z":0}}, … ],
  "outline": [ {"x":..,"y":..,"z":0}, … ],   // same ring as points (glTF uses this)
  "thickness": 200.0, "height": 2800.0, "material": "Concrete", "level": "Level 0" }
```

**Add a `CoreWallItem` DTO** (mirrors `WallItem`'s point fields) and a
`[JsonProperty("core_walls")] public List<CoreWallItem> CoreWalls`.

**Build loop** — one bound wall per edge, same call as a straight wall:
```csharp
foreach (var cw in recipe.CoreWalls ?? new List<CoreWallItem>())
    foreach (var e in cw.Edges ?? new List<EdgeItem>())
    {
        XYZ s = Pt(e.StartPoint), t = Pt(e.EndPoint);
        if ((t - s).GetLength() < 1e-6) continue;      // skip degenerate edge
        Wall.Create(doc, Line.CreateBound(s, t), defaultType.Id, baseLevel.Id,
                    height, 0.0, false, /*structural*/ true);
    }
```
Stamp created ids under `CreatedElementIds["core_walls"]` to match the recipe key
(see the cross-language mirror in the repo `CLAUDE.md`). RVT file-size canary
applies as usual: with a non-empty `core_walls`, the size moves.

---

## Appendix — worked example: wall top constraint (Level 1 − beam depth)

Walls bind their top to **Level 1** (like columns), then drop by one **beam depth**
so the wall top sits at the beam soffit — leaving room for the structural framing.

> ✅ **This is already implemented in `App.cs`** (`WallItem.TopLevel`/`TopOffset` +
> the `WALL_HEIGHT_TYPE`/`WALL_TOP_OFFSET` set in `CreateWalls`). Just **pull +
> rebuild (Release) + redeploy** — no hand-editing. The snippets below are the
> reference for what landed. The Linux side emits these two fields on every wall
> **and** core-wall entry; an add-in that predates this edit simply ignores them and
> falls back to the numeric `height`, so nothing breaks on an old build:

```jsonc
{ "start_point": …, "end_point": …, "thickness": …,
  "level":      "Level 0",
  "top_level":  "Level 1",     // NEW — Top Constraint (Up to Level)
  "top_offset": -800,          // NEW — mm, negative = below Level 1 by one beam depth
  "height":     5000 }         // fallback only (used when top_level is absent/ignored)
```
`top_offset` is a single storey-wide clearance = the deepest placed beam, falling
back to the default beam depth (**800 mm**) when there are no beams.

**`WallItem` DTO — add two fields:**
```csharp
[JsonProperty("top_level")]  public string TopLevel  { get; set; }
[JsonProperty("top_offset")] public double TopOffset { get; set; } = 0.0;   // mm
```

**`CreateWalls` — after `Wall.Create(...)`, bind the top to the level + offset:**
```csharp
Wall _wall = Wall.Create(doc, wallCurve, defaultType.Id, baseLevel.Id,
                         height, 0.0, false, w.IsStructural);
if (_wall != null)
{
    if (!string.IsNullOrEmpty(w.TopLevel))
    {
        Level top = GetLevel(doc, w.TopLevel);
        if (top != null && top.Elevation > baseLevel.Elevation + 1e-6)
        {
            // Top Constraint → "Up to: Level 1"; then drop by the beam depth.
            _wall.get_Parameter(BuiltInParameter.WALL_HEIGHT_TYPE)?.Set(top.Id);
            _wall.get_Parameter(BuiltInParameter.WALL_TOP_OFFSET)?.Set(w.TopOffset * MM); // mm→ft; negative = below
        }
    }
    _ids[_i] = _wall.Id.IntegerValue;
}
```
`WALL_HEIGHT_TYPE` is the wall's *Top Constraint* — set to a Level's `ElementId` to
mean "Up to Level", or `ElementId.InvalidElementId` for "Unconnected". Once it's set
to a level, the unconnected `height` from `Wall.Create` no longer governs — the wall
tracks Level 1 and re-extrudes if the level moves (exactly like the column's
`FAMILY_TOP_LEVEL_PARAM`). `WALL_TOP_OFFSET` is in internal **feet**, so multiply the
mm value by `MM`; a negative offset drops the top below the level. Set both inside the
same transaction as the create; no extra `Regenerate()` needed for parameter sets.

**Verify:** rebuild (Release), redeploy, kill all Revit (free :5000), relaunch, run a
job. In the RVT a wall's *Top Constraint* reads **Up to: Level 1**, *Top Offset* =
**−800 mm**, and the wall top sits 800 mm below the column top. The RVT file-size
canary moves.

> ⚠ Beam-Z convention: this project models beams with their top flush with **Level 0**
> (`geometry_generator.py`), so the beam a wall's top clears (under the slab above, at
> Level 1) usually belongs to the **next storey's `-00`**, not this file. The offset is
> therefore a *nominal clearance allowance* using the beam depth — it will not butt
> against a beam modelled in this same storey (those sit at Level 0).
