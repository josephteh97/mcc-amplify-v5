# MCC Amplify v5 — Storey-Batch Floor Plan to BIM

AI-powered system that converts a **per-storey batch of PDF floor plans** (one overall plan plus any number of enlarged pages it needs) into a native Revit (`.RVT`) BIM model and an interactive 3D web preview (glTF/GLB).

---

## What v5 Adds Over v4

v4 processed a single PDF. v5 ingests a same-storey batch of drawings: the small overall plan (`-00`) supplies grid + global column positions, plus any number of enlarged pages (`-NN`, `N ≥ 1`) that fill in high-fidelity type marks, dimensions, and construction-joint geometry where the overall plan can't. v5's new stages stitch them back together. **Enlarged-quadrant processing is organised into element-typed blocks** (column block, construction-joint block today; beam / slab blocks next) so each structural type can be developed independently.

**Enlarged extraction is a dimension fallback, not a mandatory pass.** Whenever the overall plan already carries a verified type mark + dimensions for a structural element, the enlarged view is redundant for that element. The pipeline enforces this per-column: any column the `-00` column_annotator already labelled is flagged `overall_labelled` at the start of the stamp pass and survives the post-stamp filter without needing an enlarged-page hit. Upload as many or as few enlarged pages as the drawing set actually requires — the only required file is `-00`.

| v5-only stage | Purpose | Module |
|---------------|---------|--------|
| **Storey batch validator** | Requires `<stem>-00.pdf` and accepts any number of same-stem `<stem>-NN.pdf` enlarged pages; rejects mixed stems and duplicate suffixes. | `services/storey_filename.py` |
| **Enlarged-plan extractor** | Per `-NN` page: vector text + YOLO → labelled columns with annotation-verbatim dims, shape, type mark. Rejects pages whose grid affine residual > 1 px. | `services/enlarged_plan_extractor.py` |
| **Cross-page mapper** | Bay-precise grid-coord match between canonical -00 columns and enlarged-page columns. Stamps `(label, shape, dim_x, dim_y, diameter)` onto the recipe; promotes orphan annotations to new columns when YOLO missed them on -00. | `services/columns/cross_page_mapper.py` |
| **Construction-joint detector** | Local-PCA dashline walker traces joint polylines across L/Z/U corners, stitches across page seams, dedups overlapping joints. Joints are rendered as red lines in the glTF. Lives at top-level (cross-cutting, not column-specific). | `services/construction_joint_detector.py` |
| **Column-pair policy** | Classifies columns that straddle construction joints into full back-to-back pairs (20 mm gap) vs on-grid / off-grid one-halves. Preserves consultant-verbatim type names (e.g. `"C1 390x800mm"` stays verbatim even when physical width-along-X is 800). | `services/columns/pair_policy.py` |
| **Column pipeline** | One public entrypoint (`ColumnPipeline.run_post_processing`) drives the entire column post-build chain: BIM enrichment → location dedup → v5 stamp pass → placement-confidence fallback → dim-fallback review collection. Mirror packages will land as `services/beams/`, `/slabs/`, `/lifts/`, `/stairs/`. | `services/columns/pipeline.py` |
| **Review queue** | Writes `{job_id}_review.json` with `label_missing`, `label_conflict`, and pair-policy entries for the operator to confirm in the Edit Panel. | `services/columns/stamp_pass.py` + `services/columns/review.py` |

Downstream, the v4 pipeline (security → vector/raster → detection → fusion → intelligence → semantic AI → geometry → sanitizer → RVT/glTF export) is unchanged.

## What the System Does

Upload a storey batch (`<stem>-00.pdf` plus optional `<stem>-NN.pdf` enlarged pages) and receive a fully-formed, editable Revit file plus a 3D web preview. No manual re-drawing, no IFC round-trips. The system:

1. **Validates the batch** — `<stem>-00.pdf` is required; any number of same-stem `<stem>-NN.pdf` enlarged pages may accompany it. Mixed stems, duplicate suffixes, and a missing `-00` fail loud.
2. Runs **7 ML detection agents** (column, wall, core wall, structural framing, stairs, lift, slab) **in parallel with an algorithmic `GridDetector`** on the **overall (-00)** plan — the grid detector derives the real-world coordinate scale directly from PDF vector text (grid labels + dimension annotations), not from a model. Scale text (e.g. "1:100") is intentionally ignored as unreliable.
3. **Stage 3b — element-typed enlarged blocks.** Once the -00 grid is in hand, each uploaded `-NN` page is processed by per-element-type blocks: the **column block** (`extract_enlarged` × N) produces `LabelledColumn`s with annotation-verbatim dims, and the **construction-joint block** traces dashed joint polylines via a local-PCA walker and stitches them across page seams. The whole stage is skipped when no `-NN` pages were uploaded. Future beam/slab blocks slot in here alongside.
4. Merges all -00 agent outputs, snaps detections to the PDF vector geometry, and resolves pixel coordinates into real-world mm using the detected grid.
5. Runs an **intelligence middleware layer** — type resolution (circular/rectangular/L-shape via cv2 contour analysis), cross-element validation (IoU overlap, grid distance, isolation checks), DfMA rule enforcement (SS CP 65), and an **admittance agent** that scores each element (dashline, legend tag, grid alignment, proximity) into admit / fix / reject.
6. Enriches the Revit recipe with intelligence metadata, deduplicates columns at the same grid intersection, then runs the **v5 column-stamp pass** that consumes the Stage 3b enlarged columns and joints: bay-precise cross-page mapping onto the canonical -00 recipe and column-pair policy. Unresolved labels go to the review queue.
7. Sends the Revit recipe over the network to a Windows machine running Revit 2023, where a C# Add-in creates all structural elements natively via the Revit API and returns the resulting `.RVT` file. Revit warnings trigger a deterministic pattern handler + AI correction loop (max 3 rounds).
8. Simultaneously exports a lightweight `.glb` (glTF binary) — columns, framing, walls, slabs, **and red construction-joint polylines** — for instant web-based 3D preview.

---

## Architecture

```
Ubuntu (Linux) Machine                                Windows Machine
+----------------------------------------------+      +----------------------------------+
|  FastAPI Backend (port 8000)                 |      |  Revit 2023                      |
|  +----------------------------------------+  |      |  +----------------------------+  |
|  |  Storey Batch Validator (-00 + N enl.) |  |      |  |  C# Add-in (RevitAddin)    |  |
|  |  PDF Security (150 MP budget)          |  |      |  |  TcpListener TCP :5000     |  |
|  |  Source: Vector + Raster (parallel)    |  |      |  |  Receives JSON recipe      |  |
|  |  GridDetector (algorithmic, -00 page)  |  |      |  |  Builds columns/framing/   |  |
|  |   + 7 ML Detection Agents (YOLO)       |  |      |  |  walls/slabs natively      |  |
|  |   Col · Frame · Wall · Stairs ·        |  |      |  |                            |  |
|  |   Lift · Slab                          |  |      |  |  WarningCollector          |  |
|  |  v5 Stage 3b — Enlarged + Joints       |--+------+->|  auto-resolves join errors |  |
|  |   Column Block: Enlarged Extractor × N |  |      |  |  Returns .RVT binary       |  |
|  |   Construction Joint Block (dashline)  |  |      |  +----------------------------+  |
|  |  Detection Merger (grid align)         |  |      |                                  |
|  |  Intelligence (TypeResolver →          |  |      +----------------------------------+
|  |   CrossElemValidator → DfMA →          |  |
|  |   Admittance Agent)                    |  |
|  |  Semantic AI (Ollama SEA-LION)         |  |
|  |  Geometry Generation                   |  |
|  |  BIM Enricher + Dedup                  |  |
|  |  v5 Column-Stamp Pass                  |  |
|  |   Column Pair Policy                   |  |
|  |   Cross-Page Mapper → review.json      |  |
|  |  Pre-Export Sanitizer                  |  |
|  |  RVT Exporter (RevitClient)            |<-+------+
|  |  glTF Exporter (+ joint polylines)     |  |
|  +----------------------------------------+  |
|  Chat Agent (Ollama qwen3-vl / gemma3)       |
|  React + Three.js Frontend (5173)            |
|   UploadPanel · Viewer · ChatPanel ·         |
|   EditPanel · ReviewQueueBanner              |
+----------------------------------------------+
```

Both machines must be on the same local network (or VPN). The Ubuntu machine is the primary — it hosts the web UI, runs all AI processing, and drives the Windows Revit machine.

---

## Pipeline Stages

```mermaid
flowchart TB
    PDF(["📄 storey batch
    &lt;stem&gt;-00.pdf  overall  (required)
    &lt;stem&gt;-NN.pdf  enlarged pages  (any count, optional)"])
    PDF -->|"%PDF signature check (upload · file_handler)"| val

    subgraph PIPE["🏗️ Pipeline"]
        direction TB

        subgraph VALBOX["Stage 0 — Storey Batch Validator  (v5)"]
            val["storey_filename.validate_batch
            -00 required · same &lt;stem&gt; · any number of -NN enlarged"]
        end

        subgraph SEC["Stage 1 — Security & Size Check  (-00 page)"]
            sec["SecurePDFRenderer
            150 MP pixel budget · 300 DPI up to A0
            (DPI ladder 300→72 keeps A0 under budget)"]
        end

        subgraph SRC["Stage 2 — Source Data  (parallel I/O)"]
            direction LR
            VEC["VectorProcessor
            PDF paths + text spans"]
            RAS["StreamingProcessor
            300 DPI raster render"]
        end

        subgraph AGENTS["Stage 3 — Parallel Detection  ·  asyncio.gather"]
            direction TB
            subgraph A00BOX["⓪⓪ Overall page (-00)"]
                direction TB
                GRID["🧮 <b>GridDetector</b>  (algorithmic — no ML)
                PyMuPDF text extraction · label ↔ position pairing
                structural grid → mm scale"]
                subgraph MLAGENTS["🧠 ML Detection Agents  (YOLO)"]
                    direction LR
                    COL["Column Agent
                    column-detect.pt  ✅"]
                    FRAME["Framing Agent
                    structural-framing-detect.pt  ✅"]
                    WALL["Wall Agent
                    wall_unet.pt  ✅ UNet (2-class)"]
                    CORE["Core Wall Agent
                    core_wall_unet.pt  🚧 scaffolded"]
                    STAIR["Stairs Agent  🚧"]
                    LIFT["Lift Agent  🚧"]
                    SLAB["Slab Agent
                    slab-detect.pt  ✅"]
                end
            end
            subgraph A3BBOX["⭐ Stage 3b — Enlarged pages (-NN) · element-typed blocks  ·  skipped entirely if no -NN uploaded"]
                direction TB
                EXT4["📐 <b>Column block</b> — extract_enlarged × N
                (N = number of -NN PDFs in this batch, 0..many)
                asyncio.gather: vector text + 300 DPI render +
                GridDetector + YOLO →
                LabelledColumn with annotation-verbatim dims"]
                JNT["🔴 <b>Construction-joint block</b> — detect_construction_joints
                label regex → leader Hough → local-PCA dashline walker
                cross-page extension at seams · dedup overlaps
                (beam / slab blocks slot in here later)"]
                EXT4 --> JNT
            end
        end

        MERGE["Stage 4 — Detection Merger
        HybridFusionPipeline · grid pixel alignment
        {bbox, center, confidence} → pixel coords"]

        subgraph INTBOX["Stage 4c — Intelligence Middleware  (flag for review — don't delete)"]
            direction TB
            INT["TypeResolver
            cv2 contour → circular / rectangular / L-shape"]
            INT --> CEV["CrossElementValidator — FLAGS ONLY, never removes
            ① IoU overlap (duplicate)  ② off-grid  ③ isolated
            → validation_flags; off-grid / isolated are surfaced for
            review (lower placement_confidence), NOT deleted"]
            CEV --> CULL["remove_outside_grid — the ONLY cull in 4c
            drops detections outside the gridded plan + 1 median bay
            (off-plan title-block / legend noise; skipped if grid untrusted)"]
            CULL --> DFMA["DfMA Rules (SS CP 65) — FLAGS ONLY
            bay spacing 3000–12000 mm · orphan = off-grid AND isolated"]
            DFMA --> ADM["Admittance Agent — DISABLED today
            judge() call commented out → every detection admitted
            (when on: score dashline · legend · grid · proximity
            → admit / fix / reject; off-grid columns kept, not dropped)"]
        end

        subgraph SEMBOX["Stage 5 — Semantic AI  (Ollama)  ·  columns.annotator 5-pass"]
            SEM["Column annotation · SemanticAnalyzer
            aisingapore/Gemma-SEA-LION-v4-4B-VL
            5 passes: schedule → proximity → vision LLM
                       → single-scheme fallback → 800 mm safe default
            Pass 5 stamps FLAG_DIM_FALLBACK so the operator can
            spot the guess (cleared if Stage 6.6 finds a real dim)"]
        end

        GEO["Stage 6 — Geometry Generation
        _px_to_world → columns.geometry.build_column_parameters
        Beam Z = Level 0 (beam top and slab top both flush with Level 0)
        Walls top-bind to Level 1 — same height as columns
        (optional beam-clearance drop, OFF by default, lowers only
         beam-carrying walls to the soffit · per-project switch)
        curved walls → 3-point arc (kind:arc → C# Arc.Create)
        + floor_plan overlay mesh (grid-aligned) for the web viewer
        material tag → family name (admittance rejection is off today, so
        only off-plan culls from Stage 4c are missing)"]

        subgraph BTEBOX["Stage 6.5 — ColumnPipeline.run_post_processing"]
            BTE["columns/pipeline.py orchestrates the column chain:
            enrich_recipe → dedup-by-location → apply_stamp_pass →
            placement_confidence fallback → collect_dim_fallback_review
            (one call from the orchestrator; beam/slab mirrors will follow)"]
        end

        subgraph V5BOX["⭐ Stage 6.6 — v5 Column-Stamp Pass  (inside ColumnPipeline; runs when -NN pages present)"]
            direction TB
            SNAP["snapshot self-sufficiency
            mark_overall_labelled() on every column
            whose -00 column_annotator already
            supplied a real type_mark"]
            SNAP --> PAIR["detect_column_pair_layouts
            consumes Stage 3b joints + enlarged columns
            full pair (±10mm gap) · on-grid half · off-grid half
            preserves consultant verbatim type names"]
            PAIR --> MAP["map_enlarged_to_canonical
            bay-precise grid-coord match
            stamp (label, shape, dim_x, dim_y, diameter)
            on real-dim stamp → unmark_dim_fallback()
            promote orphan annotations → new columns
            1 hit · ≥2 agree · conflict · missing"]
            MAP --> DROP["drop filter — keep if any of:
            ① v5 stamp set type-mark prefix
            ② FLAG_OVERALL_LABELLED (skip-when-complete)
            ③ FLAG_DIM_FALLBACK (surface for review, don't drop)
            ④ FLAG_REVIEW_REQUIRED + type_mark (off-grid)"]
            DROP --> REV["📝 Review queue
            {job_id}_review.json
            label_missing · label_conflict · dim_fallback · pair-policy"]
        end

        subgraph SANBOX["Stage 6.7 — Pre-Export Sanitizer"]
            SAN["sanitize_recipe()
            wall↔wall merge · wall↔column (column wins) · wall↔core-wall (core wins)
            Snap beam endpoints to column centres, then trim to column faces
            Reject floating / same-column / diagonal / post-trim &lt; 500 mm beams
            Clamp column size ≥ 200 mm (Revit extrusion floor)"]
        end

        subgraph EXPORTBOX["Stage 7 — Export  (RVT + glTF run in parallel)"]
            direction TB
            subgraph RVTBOX["Stage 7a — RVT Export  (Linux → Windows)"]
                direction TB
                EXP["RevitClient · HTTP POST → :5000
                LoadStructuralFramingFamily → CJY_RC Structural Framing
                GetOrDuplicateSizedType: per-size FamilySymbol
                ApplyRCFramingPlacementDefaults: 0 extensions + Z-justify Center
                WarningCollector auto-resolves join errors"]
                EXP --> WRN{"Revit warnings?"}
                WRN -->|"yes · attempt ≤ 3"| FIX["handle_revit_warnings (deterministic)
                + SemanticAnalyzer.analyze_revit_warnings (AI fallback)
                patch whitelisted fields"]
                FIX -->|resend recipe| EXP
            end
            subgraph GLTBOX["Stage 7b — glTF Export"]
                GLTF["GltfExporter
                Z-up → Y-up rotation
                Columns + walls rise to Level 1 top (same height)
                columns · framing · walls (+ arcs) · core walls · slabs
                <b>+ red construction-joint polylines</b>
                <b>+ floor-plan ground-plane mesh</b>"]
            end
        end

        VALBOX --> SEC --> SRC --> AGENTS --> MERGE --> INTBOX --> SEMBOX --> GEO --> BTEBOX --> V5BOX --> SANBOX --> EXPORTBOX
    end

    WRN -->|"no / accepted"| RVT
    GLTF --> GLB
    REV --> RJSON

    subgraph OUT["📤 Generated Outputs  (outside the pipeline)"]
        direction LR
        RVT(["📦 <b>.rvt file</b>
        native Revit model
        data/models/rvt/{job}.rvt"])
        GLB(["🌐 <b>.glb file</b>
        web 3D preview · floor-plan overlay toggle
        + model opacity slider · click-to-edit
        data/models/gltf/{job}.glb"])
        RJSON(["📝 <b>review.json</b>
        operator review queue
        data/models/rvt/{job}_review.json"])
    end

    classDef output fill:#d4edda,stroke:#28a745,stroke-width:3px,color:#155724
    class RVT,GLB,RJSON output
    classDef algo fill:#fff3cd,stroke:#856404,stroke-width:2px,color:#856404
    class GRID algo
    classDef v5 fill:#e7f3ff,stroke:#0d6efd,stroke-width:3px,color:#084298
    class V5BOX,VALBOX,A3BBOX v5
    classDef pipeline fill:#f8f9fa,stroke:#6c757d,stroke-width:2px
    class PIPE pipeline
```

### Stage Summary

| # | Stage | Component | Notes |
|---|-------|-----------|-------|
| 0 | **Storey batch validator** ⭐ | `storey_filename.validate_batch` | v5 entry point — `<stem>-00.pdf` required; any number of same-stem `<stem>-NN.pdf` enlarged pages accepted. Rejects mixed stems, duplicate suffixes, missing `-00`. Mismatch → HTTP 400 |
| 1 | Security & size check | `SecurePDFRenderer` | 150 MP pixel budget allows 300 DPI up to A0/ANSI-E size (DPI ladder 300→72 keeps larger sheets under budget). Runs on the -00 overall plan. (The `%PDF` magic-byte signature is checked earlier, at upload, in `utils/file_handler.py`.) |
| 2 | Source data (parallel I/O) | `VectorProcessor` + `StreamingProcessor` | PDF paths/text spans + 300 DPI raster render, run concurrently |
| 3 | Parallel detection (-00) | `GridDetector` (algorithmic) + 7 ML agents: Column · Wall · Core Wall · Structural Framing · Stairs · Lift · Slab | All run concurrently via `asyncio.gather`. `GridDetector` uses PyMuPDF text extraction (no ML) and returns `grid_info` (mm scale + line positions). ML agents return `{bbox, center, confidence}` dicts from YOLO weights |
| **3b** | **Enlarged pages + construction joints** ⭐ | `extract_enlarged` × N + `detect_construction_joints` | Runs immediately after Stage 3 once the -00 grid mm scale is known. **Skipped entirely when the batch has no `-NN` pages** — enlarged extraction is a dimension fallback, not a gate. **Element-typed blocks**: the column block produces `LabelledColumn`s with annotation-verbatim dims (e.g. `"390x800mm"`); the construction-joint block traces dashed joint polylines with a local-PCA walker + corner snap + cooldown across L/Z/U turns, then stitches across page seams. Beam / slab blocks slot in here later. Outputs are checkpointed (`enlarged_results`, `joints_00.json`) for the Stage 6.6 stamp pass and the glTF exporter |
| 4 | Detection merger | `HybridFusionPipeline` / `GridDetector` | Fuses agent outputs, snaps to vector geometry, resolves pixel → mm coordinate space |
| 4c | Intelligence middleware | `resolve_types` / `validate_elements` / `enforce_rules` / `remove_outside_grid` / `admittance.judge` | cv2 contour type classification. **`validate_elements` and `enforce_rules` only FLAG — they never delete**: IoU/off-grid/isolation checks write `validation_flags`, and DfMA bay-spacing (SS CP 65, 3000–12000 mm) + orphan (off-grid AND isolated) write `dfma_violations` — off-grid / isolated columns are surfaced for review (lower `placement_confidence`), **not removed**. **`remove_outside_grid` is the only cull here** — it drops off-plan detections (outside the grid rect + 1 median bay), and refuses to cull against an untrusted grid. **Admittance Agent is currently DISABLED** (`admittance_judge` call commented out at `orchestrator.py`), so every detection is admitted; when enabled it scores per-element signals (dashline → RC/steel, legend tag, grid alignment, proximity) into admit / admit-with-fix (snap beam end to column face) / reject (off-grid columns are kept, not dropped) — see `intelligence/VALIDATION_AGENT.skill.md`. Writes decision overlay to `data/debug/{job}_join_conflicts.png` |
| 5 | Semantic AI + column annotation | `SemanticAnalyzer` (Ollama) + `columns.annotator` (5 passes) | `aisingapore/Gemma-SEA-LION-v4-4B-VL`. Column annotation runs 5 passes — schedule scan, proximity match, vision-LLM crop (`VISION_ANNOTATION_MAX_CALLS` cap, default 10), single-scheme fallback, then a safe 800 mm structural default. Any column reaching Pass 5 gets `FLAG_DIM_FALLBACK` so the operator can spot the guess in the glTF preview / review queue (the flag is cleared in Stage 6.6 if the enlarged-page stamp supplies a real dim) |
| 6 | Geometry generation | `GeometryGenerator` + `columns.geometry.build_column_parameters` | `_px_to_world` → snap to grid → Revit recipe. The column slice is built by `columns.geometry.build_column_parameters` (off-mat / no-vector drop filters, pair-split pass, silhouette-aware snap, dimension priority, grid-offset payload); `GeometryGenerator._build_column_parameters` is a 5-line delegate threading instance state through. Beams skip admittance-rejected elements; read `admittance_metadata.material` to emit `RCBeam…` / `SteelBeam…` family names |
| **6.5** | **`ColumnPipeline.run_post_processing`** ⭐ | `columns/pipeline.py` (calls `enrich_recipe` + dedup + `apply_stamp_pass` + `collect_dim_fallback_review`) | Single public entrypoint owning the entire column post-build chain. **6.5** merges intelligence metadata; **6.5b** dedupes columns at the same grid intersection (rounds to 0.1 mm). **6.6 — v5 Column-Stamp Pass**: snapshots self-sufficiency by stamping `FLAG_OVERALL_LABELLED` on every -00-annotator-labelled column *before* the mapper mutates `type_mark`, then consumes Stage 3b enlarged columns + joints. Column pair policy (`columns/pair_policy.py`) classifies joint-straddling columns into full pair (±10 mm gap on joint normal) / on-grid half / off-grid half. Cross-page mapper (`columns/cross_page_mapper.py`) does bay-precise grid-coord matching to stamp `(label, shape, dim_x, dim_y, diameter)` onto -00 columns; when a real dim lands the stamp calls `unmark_dim_fallback()` so the Pass-5 safe-default flag drops (glTF stops colouring the column yellow). Orphan annotations are promoted to new columns. Post-stamp drop filter keeps any column that (a) got a v5 type-mark prefix, (b) carries `FLAG_OVERALL_LABELLED`, (c) carries `FLAG_DIM_FALLBACK` (surfaced for review, not dropped), or (d) is off-grid with any `type_mark`. **6.6b**: when no enlarged pages were uploaded, the stamp pass is skipped — `placement_confidence` is computed on flagged columns from the four remaining terms (YOLO conf + snap + dim + label). **6.7**: `collect_dim_fallback_review` rounds up any column still carrying `FLAG_DIM_FALLBACK` for the review queue. Writes `{job_id}_review.json` (`label_missing` / `label_conflict` / `dim_fallback`) and surfaces construction joints on the recipe. **The whole block is one method call from the orchestrator.** |
| 6.7 | Pre-export sanitizer | `sanitize_recipe` | Snaps beam endpoints to nearest column centre, then trims each endpoint inward by the column's half-dimension so the beam body stops at the column face; rejects floating / same-column / diagonal / post-trim sub-500 mm beams; clamps column size ≥ 200 mm (Revit extrusion floor). On a fresh run, also re-snaps beam endpoints to the post-stamp column positions — fixing columns upstream auto-fixes beams |
| 7a | RVT export | `RvtExporter` + Revit Add-in | Sends recipe to Windows Revit; `LoadStructuralFramingFamily` defaults beams to **CJY_RC Structural Framing** (800×800 mm); per-size `FamilySymbol` duplication via `GetOrDuplicateSizedType`; `ApplyRCFramingPlacementDefaults` zeroes `START/END_EXTENSION` and leaves `Z_JUSTIFICATION = Center`. Deterministic `handle_revit_warnings` runs first (pattern-based fixes); unresolved warnings go to the AI fallback. Max 3 rounds total; `WarningCollector` auto-resolves join errors |
| 7b | glTF export | `GltfExporter` | Writes `.glb` (Z-up → Y-up); columns and walls both rise to the `Level 1` top (same height — beam-clearance wall drop is off by default); renders columns, framing, walls, slabs **and red construction-joint polylines** (recipe `construction_joints[].polyline_mm`) |

---

## Column Placement Pipeline (Protected Subsystem)

The exact flow below is frozen and must be preserved bit-for-bit:

```mermaid
flowchart LR
    YOLO["yolo_runner.run_yolo()
    detection = {bbox, center, confidence}
    center set at creation time
    center = [(x1+x2)/2, (y1+y2)/2]"]
    YOLO --> INT["Intelligence Middleware
    reads center — never writes it
    adds resolved_type, validation_flags"]
    INT --> PXW["_px_to_world()
    grid_detector.pixel_to_world()
    → cx_mm, cy_mm
    (Y-axis flipped)"]
    PXW --> SNAP["_snap_to_nearest_grid()
    nearest grid intersection
    half-bay tolerance gate"]
    SNAP --> DEDUP["Deduplication
    key = (round(x,1), round(y,1))
    first-seen wins"]
    DEDUP --> RECIPE["{x, y, z}
    in Revit recipe"]
```

No middleware, validator, or enricher may alter `cx_mm`, `cy_mm`, or `{x, y, z}` values after `_snap_to_nearest_grid()` runs. Deduplication removes entire column entries — it never modifies coordinate values within a surviving entry.

---

## v5 Column-Stamp Pass (Detail)

The enlarged pages exist to give the consultant's type marks and dimensions to a recipe whose column **positions** were already fixed by the -00 overall plan. The Stage 3b column block produces `LabelledColumn`s; the Stage 6.6 stamp pass projects them onto the canonical recipe. The match is bay-precise — it keys by *which grid intersection the column lives at*, not by absolute mm — so drift between -00 and quadrant grid_info doesn't matter. **Enlarged extraction is a dimension fallback**: any column already labelled on -00 carries `FLAG_OVERALL_LABELLED` and survives the post-stamp drop filter without an enlarged-page hit. When the stamp does apply a real (label, dim) pair it calls `unmark_dim_fallback()`, clearing the Pass-5 safe-default flag so glTF and the review queue stop treating the column as guessed.

```mermaid
flowchart LR
    PRE["each recipe column with
    type_mark from -00 annotator
    → mark_overall_labelled()"]
    PRE --> Q["enlarged_results
    -NN LabelledColumn lists
    page-local grid-mm"]
    Q --> OFF["compute_page_offset
    one shared axis bubble per axis
    Δ in mm = page offset"]
    OFF --> XLATE["translate enlarged centres
    → -00 grid-mm frame"]
    XLATE --> BAY["bay-precise match
    same grid intersection
    as canonical -00 column"]
    BAY --> HITS{"hits"}
    HITS -->|0| MISS["flag label_missing
    review.json entry"]
    HITS -->|1| STAMP["stamp (label, shape,
    dim_x, dim_y, diameter)
    real dim → unmark_dim_fallback()"]
    HITS -->|"≥2 agree"| STAMP
    HITS -->|"≥2 disagree"| CONF["flag label_conflict
    stamp closest as primary
    dissenters → review.json"]
    MISS --> PROMO["unbound enlarged columns
    → promote to new -00 column
    flag promoted_from_orphan"]
    STAMP --> DROP{"drop filter"}
    CONF --> DROP
    MISS --> DROP
    DROP -->|"v5 stamp ✔"| KEEP["keep in recipe"]
    DROP -->|"FLAG_OVERALL_LABELLED ✔"| KEEP
    DROP -->|"FLAG_DIM_FALLBACK ✔"| KEEP_REV["keep + dim_fallback
    review.json entry"]
    DROP -->|"review_required + type_mark ✔"| KEEP
    DROP -->|"none of the above"| FP["drop as
    YOLO false positive"]
```

**Type-name verbatim rule.** The consultant's annotation order is preserved as-is, even when physical width-along-X doesn't match. `LabelledColumn` carries both `dim_x_mm` / `dim_y_mm` (physical, used for placement math) and `annot_dim_x_mm` / `annot_dim_y_mm` (consultant verbatim). `rect_type_name` in `geometry_generator.py` prefers the annotation pair when present, so a column annotated `"390x800"` becomes `"C1 390x800mm"` regardless of measured aspect.

**Column-pair policy.** A back-to-back pair is two narrow rects sharing a face on a construction joint. The detector classifies each joint-straddling column into:

- **Full pair** (two same-joint same-page same-dim candidates within `PAIR_TWIN_MAX_MM`): midpoint snaps to the nearest grid intersection; halves sit ±10 mm along the joint normal.
- **On-grid half** (`d_CS_mm < D_CS_THRESHOLD_MM`): face sits 10 mm short of the perpendicular grid line at the intersection.
- **Off-grid half**: face sits 10 mm short of the joint dashline along the joint normal. Operator confirms V/H deltas in the Edit Panel.

Every output is a row in the review queue — the dataclass type itself signals the bucket.

---

## Project Structure

```
mcc-amplify-v5/
|-- run.sh                              <- Start Ubuntu backend + frontend
|-- scripts/
|   |-- setup.sh / setup.bat            <- One-time venv + pip install for the backend (Linux / Windows)
|   |-- run.sh                          <- Canonical Ubuntu launcher (root run.sh just forwards here)
|   |-- run.bat                         <- Windows-side: launch Revit 2023 and wait for the add-in on :5000
|   |-- retrain_yolo.py                 <- YOLO fine-tuning flywheel driven by CorrectionsLogger output
|   └-- scan_family_library.py          <- Regenerate data/family_library/index.json
|
|-- backend/
|   |-- app.py                          <- FastAPI entry point
|   |-- .env                            <- Configuration (not committed)
|   |-- api/
|   |   |-- routes.py                   <- REST endpoints (upload, process, download)
|   |   └-- websocket.py               <- Real-time progress updates
|   |-- agents/
|   |   └-- revit_agent.py             <- Claude MCP agent for step-by-step Revit placement
|   |-- chat_agent/
|   |   |-- agent.py                   <- Chat agent (Ollama: qwen3-vl:2b / gemma3:4b-it-qat)
|   |   |-- context_manager.py         <- Per-user conversation context
|   |   |-- message_router.py          <- Routes messages to correct handler
|   |   └-- pipeline_observer.py       <- Bridges pipeline events to chat
|   |-- mcp/
|   |   |-- server.py                  <- MCP server for Revit agent
|   |   └-- tools.py                   <- MCP tool definitions
|   |-- services/
|   |   |-- core/orchestrator.py            <- Main pipeline orchestrator (all stages; calls ColumnPipeline once for column post-processing)
|   |   |-- storey_filename.py              <- ⭐ v5 batch validator (-00 required, any number of -NN)
|   |   |-- enlarged_plan_extractor.py      <- ⭐ v5: per -NN page extraction FRAMEWORK (PDF render, YOLO, grid affine). Element-specific parsers live in <element>/enlarged.py
|   |   |-- construction_joint_detector.py  <- ⭐ v5: dashline walker + cross-page stitching (top-level peer of grid_detector, cross-cutting)
|   |   |-- columns/                        <- ⭐ v5: ALL column post-processing lives here. Public API: ColumnPipeline.run_post_processing
|   |   |   |-- pipeline.py                 <- ColumnPipeline — orchestrates Stages 6.5 → 6.7 (enrich, dedup, v5 stamp pass, dim-fallback review)
|   |   |   |-- annotator.py                <- 5-pass column annotation parser (schedule, proximity, vision LLM, single-scheme, 800 mm default)
|   |   |   |-- pair_policy.py              <- full pair / on-grid / off-grid one-half classifier
|   |   |   |-- cross_page_mapper.py        <- grid-coord match enlarged → canonical -00 columns
|   |   |   |-- enlarged.py                 <- column-specific enlarged-page parsers (label, orientation, back-to-back pair)
|   |   |   |-- geometry.py                 <- build_column_parameters + drop filters + standard sizes + rect_type_name + compute_path_centroids_mm
|   |   |   |-- flags.py                    <- FLAG_REVIEW_REQUIRED / FLAG_DIM_FALLBACK / FLAG_OVERALL_LABELLED + mark_* / unmark_* helpers
|   |   |   |-- scoring.py                  <- placement_confidence formula (5-term weighted)
|   |   |   |-- stamp_pass.py               <- apply_stamp_pass (v5 Stage 6.6 — pair policy + cross-page mapper + drop filter + annotation filter)
|   |   |   |-- enricher.py                 <- enrich_columns (merges detection metadata into recipe column entries)
|   |   |   |-- review.py                   <- collect_dim_fallback_review + write_review_file ({job_id}_review.json writer)
|   |   |   |-- family_inventory.py         <- detect_decorative_param_types + verify_placed_geometry (Revit family inventory checks)
|   |   |   |-- sanitize.py                 <- clamp_column_min_size (Revit 200 mm floor)
|   |   |   └-- mesh.py                     <- glTF column mesh builder + 3-state RGBA palette
|   |   |-- pdf_processing/                 <- VectorProcessor, StreamingProcessor
|   |   |-- security/                       <- SecurePDFRenderer, ResourceMonitor
|   |   |-- fusion/pipeline.py              <- HybridFusionPipeline (vector snapping)
|   |   |-- grid_detector.py                <- Structural grid detection, pixel->mm conversion (cross-cutting, top-level)
|   |   |-- detection_agents/               <- GridDetectionAgent + YoloDetectionAgent wrappers
|   |   |-- yolo_runner.py                  <- Tiling inference: CLAHE + 1280 px tiles / 200 px overlap + NMS
|   |   |-- semantic_analyzer.py            <- Semantic AI (Ollama aisingapore/Gemma-SEA-LION-v4-4B-VL)
|   |   |-- geometry_generator.py           <- 2D -> Revit 3D parameter builder; delegates _build_column_parameters to columns.geometry
|   |   |-- revit_client.py                 <- HTTP client -> Windows Revit Add-in
|   |   |-- revit_warning_handler.py        <- Deterministic pattern handler for Revit warnings
|   |   |-- job_store.py                    <- SQLite-backed persistent job status (LRU eviction)
|   |   |-- intelligence/                   <- Post-detection middleware layer
|   |   |   |-- type_resolver.py            <- Circular/rectangular/L-shape classification
|   |   |   |-- cross_element_validator.py  <- IoU, grid distance, isolation checks
|   |   |   |-- validation_agent.py         <- DfMA rule enforcement (SS CP 65) + join-conflict detection
|   |   |   |-- admittance/                 <- Per-element admit / fix / reject scorer (legend, dashline, grid align)
|   |   |   |-- grid_coords.py              <- ⭐ v5: page-mm <-> overall-mm helpers
|   |   |   |-- debug_overlay.py            <- PNG of beams rejected for join-conflict (data/debug/)
|   |   |   |-- slab_thickness_parser.py    <- Parse slab thickness annotations
|   |   |   └-- recipe_sanitizer.py         <- Pre-export cleanup: snap/filter beams, clamp column min size (delegates the clamp to columns/sanitize.py)
|   |   |-- exporters/
|   |   |   |-- rvt_exporter.py             <- Sends to Windows, receives .RVT
|   |   |   └-- gltf_exporter.py            <- Writes .glb (Z-up to Y-up rotation; renders construction joints)
|   |   |-- corrections_logger.py           <- Logs human corrections for YOLO retraining
|   |   └-- vision_comparator.py            <- Vision-based diff for Revit feedback
|   |-- ml/weights/                     <- ALL model weights, flat (gitignored, per-machine): column-detect.pt, structural-framing-detect.pt, slab-detect.pt user-supplied; wall_unet.pt (+ meta) and sam_vit_b_01ec64.pth arrive via scripts/import_wall_checkpoint.py; see Troubleshooting
|   └-- utils/
|       |-- api_keys.py                <- Key resolution (env var -> .txt file)
|       |-- file_handler.py            <- Upload file handling
|       └-- logger.py                  <- Loguru setup
|
|-- revit_server/                      <- Windows-side Revit integration (C#)
|   |-- RevitAddin/                    <- C# Revit 2023 Add-in (build on Windows)
|   |   |-- App.cs                     <- TcpListener :5000 + ExternalEvent handler
|   |   |-- RevitModelBuilder.addin    <- Revit add-in manifest
|   |   |-- RevitModelBuilder.csproj
|   |   └-- build_and_deploy.bat       <- Build + copy add-in into %APPDATA%\Autodesk\Revit\Addins
|   |-- RevitMacro/                    <- Alternative macro-based runner (legacy)
|   |-- RevitService/                  <- Standalone Windows service variant
|   |-- csharp_service/                <- C# service shim
|   └-- python_service/                <- Python bridge helper
|
|-- frontend/                          <- React + Three.js web UI
|   └-- src/
|       └-- components/
|           |-- Layout.jsx                 <- Root layout; wires upload/viewer/chat/edit + human-in-the-loop state
|           |-- UploadPanel.jsx            <- ⭐ v5: variable-batch upload (validates same-stem; -00 required)
|           |-- Viewer.jsx                 <- 3D glTF viewer (Three.js), shows construction-joint polylines
|           |-- ChatPanel.jsx              <- AI chat assistant
|           |-- ReviewQueueBanner.jsx      <- ⭐ v5: surfaces label_missing / label_conflict entries
|           └-- EditPanel.jsx              <- Element editing panel
|
|-- data/                              <- Runtime data (created automatically)
|   |-- uploads/
|   |-- models/
|   |   |-- rvt/                       <- Returned .RVT files
|   |   └-- gltf/                      <- Exported .glb files
|   |-- family_library/                <- Revit family sidecar JSON files
|   |   └-- index.json                 <- Generated by scripts/scan_family_library.py
    └-- revit_families.json            <- Family type definitions
```

---

## Configuration

Key settings in `backend/.env`:

```bash
# -- Chat Agent (local Ollama, no API keys) ------------------------------------
#   qwen3_vl  -> qwen3-vl:2b       (default)
#   gemma3_it -> gemma3:4b-it-qat  (alternative)
CHAT_MODEL_BACKEND=qwen3_vl

# -- Semantic AI Backend (pipeline Stage 5, local Ollama) ----------------------
SEMANTIC_BACKEND_PRIORITY=ollama
SEMANTIC_MODEL_BACKEND=ollama
OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=aisingapore/Gemma-SEA-LION-v4-4B-VL:latest

# -- Windows Revit Server ------------------------------------------------------
WINDOWS_REVIT_SERVER=http://LT-HQ-277:5000
REVIT_SERVER_API_KEY=choose_a_shared_secret

# -- Intelligence Middleware ---------------------------------------------------
COLUMN_CONF_THRESHOLD=0.25      # YOLO confidence for column detection
MAX_GRID_DIST_PX=80             # Max px distance from grid before "off_grid" flag
ISOLATION_RADIUS_PX=200         # Neighbourhood consensus radius
MIN_BAY_MM=3000                 # DfMA minimum bay spacing (SS CP 65)
MAX_BAY_MM=12000                # DfMA maximum bay spacing (SS CP 65)

# -- Beam geometry default -----------------------------------------------------
DEFAULT_BEAM_DEPTH_MM=800       # Beam cross-section depth (matches column default)

# -- FastAPI -------------------------------------------------------------------
APP_HOST=0.0.0.0
APP_PORT=8000

# -- Upload Limits -------------------------------------------------------------
MAX_UPLOAD_SIZE=52428800   # 50 MB
ALLOWED_EXTENSIONS=pdf
```

### Structural defaults (geometry_generator)

| Parameter | Default | Unit |
|-----------|---------|------|
| Wall height | 2800 | mm |
| Wall thickness | 200 | mm |
| Slab thickness | 200 | mm |
| Column default size | 800 | mm |
| Beam depth (`DEFAULT_BEAM_DEPTH_MM`) | 800 | mm |

---

## Quick Start

### Step 1 -- Prepare Windows (run once per session)

On the **Windows machine**, open PowerShell as Administrator and run:

```powershell
cd C:\path\to\mcc-amplify-v5\revit_server\RevitAddin
dotnet clean && dotnet build
Copy-Item RevitModelBuilder.addin, bin\Debug\net48\RevitModelBuilderAddin.dll `
    -Destination "C:\ProgramData\Autodesk\Revit\Addins\2023\"
Start-Process "C:\Program Files\Autodesk\Revit 2023\Revit.exe"
```

**When Revit opens:**
- Click **"Always Load"** on the security dialog to allow the Add-in.
- Open or create a project file -- the Add-in requires an active document.

Once Revit has fully loaded, verify the service is reachable from Ubuntu:

```bash
curl http://LT-HQ-277:5000/health
# Expected: Revit Model Builder ready
```

### Step 2 -- Configure network on Ubuntu (first-time only)

```bash
echo "191.168.124.64 LT-HQ-277" | sudo tee -a /etc/hosts
# Replace with your actual Windows IP (ipconfig on Windows) and hostname
```

### Step 3 -- Start the Ubuntu system

```bash
# From the project root
./run.sh
```

This starts:
- **Backend** at `http://localhost:8000`
- **Frontend** at `http://localhost:5173`

The script waits for the backend to be ready before starting the frontend. Press `Ctrl+C` to stop both.

### Step 4 -- Upload and process

1. Open `http://localhost:5173` in a browser.
2. Upload a **storey batch**: at minimum `<stem>-00.pdf` (overall plan); add as many `<stem>-NN.pdf` enlarged pages as the drawing set actually needs (typical: the four `-01..-04` quadrants, but any subset works). All filenames must share the same `<stem>`. The UI and backend both reject mixed stems and missing `-00`.
3. Watch the real-time progress bar advance through all pipeline stages, including Stage 3b (enlarged-page extraction + construction joints) and the Stage 6.6 column-stamp pass.
4. When processing completes:
   - Download the native **`.RVT`** file and open it in Revit -- all columns, structural framing, walls, and slabs will be editable native elements with the consultant's exact type marks and dimensions.
   - View the **3D web preview** (glTF) directly in the browser, with construction-joint polylines drawn as red lines on the floor plane.
   - Inspect the **review queue** (`{job_id}_review.json`, surfaced in the Edit Panel via `ReviewQueueBanner`) for any `label_missing` / `label_conflict` rows the operator should confirm.

---

## Remote review access (free)

The app runs on the office Linux box (GPU inference, local Ollama, the Windows Revit machine on the LAN), so it can't move to a static host like Vercel — and its LAN address (`http://192.168.x.x:5173`) is unreachable from outside the company. To let a reviewer open the **full app** from anywhere on mobile data, `scripts/share.sh` exposes the built app on port `8000` through **Microsoft Dev Tunnels** — a free, outbound-only tunnel (no inbound firewall change) with a stable `https://…devtunnels.ms` URL. The backend already serves `frontend/dist` at `/` plus `/api` and `/ws` on one port, and all frontend calls are relative + protocol-aware, so everything (including WebSockets → `wss://`) works over the single tunnel URL with no code change.

**One-time setup (host box):**
```bash
# install the devtunnel CLI: https://learn.microsoft.com/azure/developer/dev-tunnels/get-started
devtunnel user login -g          # free GitHub account (host side only)
```

**Each review session:**
```bash
./scripts/run.sh                 # backend + (LAN) frontend, as usual — keep running
./scripts/share.sh               # rebuilds dist if stale, then prints the public https URL
```
Send that URL to the reviewer. On his phone (mobile data, off the office wifi) he opens it — first visit shows a one-time Dev Tunnels "continue" notice, then the app loads. `Ctrl-C` stops public access; the **same URL** works next time (the persistent tunnel is reused; unused tunnels expire only after 30 days of inactivity, on a sliding window).

Other modes: `./scripts/share.sh --status` (backend / build / login / tunnel state), `--no-build` (skip rebuild), `--recreate` (new tunnel, URL changes), `--quick` (zero-account `cloudflared` fallback whose URL rotates each run — for emergencies).

> ⚠️ **Security — read before sharing.** The API currently has **no authentication**: while the tunnel is hosting, anyone who has the URL can upload, view/download every drawing and RVT, and drive the Revit-session endpoints. Mitigations: host **on demand** (stop it when not reviewing), treat the URL as a secret shared only with the reviewer, and clear tunneling out of the corporate LAN with your IT team first. Free hardening upgrades when you want them: (1) flip the tunnel from anonymous to **required Microsoft/GitHub sign-in** (`devtunnel access` — Access-style auth, no domain needed); (2) the planned `remote-access-hardening` change (env-gated Basic-Auth + enforce the currently-unread `MAX_UPLOAD_SIZE`). A future `share-links` change would add read-only per-job 3D viewer links (that piece *could* live on Vercel) for "view results only" sharing without exposing the box.

Free-tier data/bandwidth limits apply (fine for one reviewer; large RVT downloads count against them) — current figures: <https://aka.ms/devtunnels/limits>.

---

## System Requirements

### Ubuntu Machine
- Ubuntu 20.04 LTS or newer
- Python 3.10+
- Node.js 18+
- 16 GB RAM minimum (32 GB recommended for large PDFs)
- `tesseract-ocr`, `poppler-utils` installed

### Windows Machine
- Windows 10/11 Pro or Windows Server 2019+
- Revit 2023 (with valid license)
- .NET SDK 8.0 (for building) + .NET Framework 4.8 (for running)

---

## Closed-Loop Revit Feedback System

```mermaid
flowchart TD
    BUILD["Revit builds model"] --> WARN["WarningCollector (C#)
    silently dismisses dialogs"]
    WARN --> PARSE["revit_client.py
    parses X-Revit-Warnings header"]
    PARSE --> CHECK{"warnings exist
    AND attempt < 3?"}
    CHECK -->|yes| AI["SemanticAnalyzer
    analyze_revit_warnings()
    returns corrections JSON"]
    AI --> PATCH["_apply_revit_corrections
    patches whitelisted fields only"]
    PATCH --> BUILD
    CHECK -->|"no / accepted"| DONE["Accept result
    warnings logged, not fatal"]
```

Key behaviours:
- **No popup dialogs** -- `IFailuresPreprocessor.PreprocessFailures()` calls `fa.DeleteWarning(msg)` on every warning, so Revit never shows the dialog.
- **Fatal errors** still cause transaction rollback and return a 500 from the C# server.
- **Max 3 export attempts** -- the loop is `for _attempt in range(3)` (attempts 0, 1, 2). After the 3rd build, whatever Revit produced is accepted as-is and any remaining warnings are surfaced on the `rvt_status` field.
- **Safety guardrails** -- `_apply_revit_corrections()` only patches whitelisted numeric fields (width, depth, height, thickness, etc.) so the AI cannot corrupt structural keys like level or id.

---

## Troubleshooting

**`curl http://LT-HQ-277:5000/health` times out**
- Verify the Windows IP in `/etc/hosts` is correct.
- Check that Windows Firewall allows inbound TCP on port 5000:
  ```powershell
  netsh advfirewall firewall add rule name="RevitAddin5000" dir=in action=allow protocol=TCP localport=5000 profile=any
  ```
- Ensure Revit is not in a modal state (Options dialog, Print dialog) -- these block the Revit API.

**Grid detection falls back to uniform grid**
- The system derives scale from structural column grid lines and dimension annotations in the PDF vector layer.
- If no grid is detected, a uniform 5x4 grid at 6000 mm bays is used as a fallback.
- Check the backend log: grid source and line count are logged at Stage 4.

**YOLO weights not found**
- Place the trained weights at `backend/ml/weights/column-detect.pt`, `backend/ml/weights/structural-framing-detect.pt`, and `backend/ml/weights/slab-detect.pt`.
- The pipeline continues if either is missing — affected agents return empty detections and only vector geometry is used downstream for that element type.

**Wall checkpoint missing / SHA mismatch (hard failure)**
- Walls are the exception to the graceful-degradation rule: the wall phase **aborts the job** if `backend/ml/weights/wall_unet.pt` is missing or doesn't match the SHA256 recorded in `wall_unet.meta.json`.
- Fix: `python scripts/import_wall_checkpoint.py` (copies the newest trained checkpoint from `~/Documents/wall-detector` and rewrites the provenance meta). Training and labeling live in that standalone repo — this project is inference-only for walls.

**Backend won't start**
```bash
which python && python -c "import fastapi, loguru; print('OK')"
tail -50 logs/app.log
```

**RVT file empty / Revit error**
- Check `C:\RevitOutput\addin_startup.log` and `C:\RevitOutput\build_log.txt` on Windows.
- Confirm the Add-in loaded: check the Add-ins tab in the Revit ribbon.
- Run Revit as Administrator if permission errors appear.

---

## Performance Expectations

| Metric | Value |
|--------|-------|
| Processing time | 60-180 s per storey batch (1 + N PDFs; depends on N) |
| Column detection accuracy (-00 page) | 75-90 % |
| Type-mark stamping (enlarged quadrants) | >95 % when grid affine residual < 1 px |
| Structural framing (beam) detection | 75-90 % |
| Wall / stair / lift | stub agents — untrained |
| Max file size | 50 MB per PDF (250 MB per batch) |

---

## Support

- GitHub Issues: <https://github.com/josephteh97/mcc-amplify-ai/issues>
- API docs (when backend is running): <http://localhost:8000/api/docs>
