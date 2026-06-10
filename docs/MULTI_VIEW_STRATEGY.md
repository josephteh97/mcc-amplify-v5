# Multi-View BIM Strategy — Findings & Roadmap

**Date:** 2026-06-10
**Scope:** Extending mcc-amplify-v5 from plan-view-only input to reading elevation/section views, schedules, and whole drawing folders — "like a human BIM modeler."
**Method:** 10-agent investigation — 4 codebase audits (Z-axis sources, detection-stack generality, agentic assets, walls end-to-end), 3 external research sweeps (academic SOTA + competitors, drawing-set navigation mechanics, SAM wall segmentation practice), 2 opposed strategy drafts, 1 adversarial critique. Load-bearing claims verified directly against the repo.

---

## 1. Executive Summary

1. **The highest-value information on sections and elevations is TEXT, not geometry** — level datums (`2FL +7.200`), member-size strings (`600x1000 RC BEAM`), schedule tables. The pipeline already proved text-first works: GridDetector v26 derives the entire coordinate system from PDF vector text, no ML. Most of the BIM-correctness value of sections is capturable **without** solving section-geometry computer vision.
2. **Nobody has solved multi-view drawing fusion.** Not WiseBIM, not AmpliFY (France), not Glodon. Academia explicitly names it an open gap. The boss's expectation is beyond the published state of the art — which makes it an open lane, not just a burden.
3. **Every vertical dimension in the current output is a guess** (storey height hand-patched per project, beam depth a global env var, wall/slab defaults). The model's error budget is dominated by the Z axis, and the Z axis is text-shaped.
4. **v5 already invented the right architecture** — the stamp pass: one view fixes positions, another stamps missing dimensions, conflicts go to the review queue. Cross-view fusion = the same pattern generalized: plan fixes XY, sections stamp Z, schedules govern sizes.
5. **"Navigate like a human" is tractable** because drawing sets are deliberately self-indexing: sheet-number grammar, callout bubbles (literal hyperlinks drawn in ink), grid bubbles + level datums shared across views, cover-sheet drawing register.
6. **The real product differentiator** is not "we also read sections" — it is *no silent guesses*: every dimension extracted-with-named-source, user-entered, or flagged, with a per-job verification report card. No competitor publishes end-to-end BIM correctness at all.

---

## 2. Codebase Audit — Verified Findings

### 2.1 Z-axis inventory (everything vertical is a guess)

| Value | Current source | Location |
|---|---|---|
| Storey height | Hardcoded `DEFAULT_STOREY_HEIGHT_MM = 5000` — comment: `# actual case: refer to arch drawing`; hand-patched per project (commit `e41167b` "changed the default to 1200 for T3 project") | `backend/services/geometry_generator.py:32` |
| Levels | Rigid two-level pair (Level 0 at 0 mm, Level 1 at storey height), built by `_build_default_levels()` | `geometry_generator.py:220–246` |
| Column base/top | Always Level 0 → Level 1, hardcoded | `backend/services/columns/geometry.py:345, 361–362, 678–679` |
| Beam Z | Top flush with Level 0 (0 mm), hangs downward | `geometry_generator.py:496` |
| Beam depth | `DEFAULT_BEAM_DEPTH_MM` env var, default 800 | `geometry_generator.py:103–104` |
| Slab thickness | PDF zone codes via `slab_thickness_parser.py`, else 200 mm default | `geometry_generator.py:200`, `intelligence/slab_thickness_parser.py` |
| Wall height / thickness | 2800 / 200 mm defaults, profile-overridable | `geometry_generator.py:88–89` |
| Foundation | **Not implemented** — beams/slabs hang below Level 0 into an "implicit foundation zone" | — |
| Roof | **Not implemented** | — |

**Key integration points (low disruption):**
- `_build_default_levels()` **already consumes a levels list** from the recipe; C# `CreateLevels` (`revit_server/RevitAddin/App.cs:2382–2431`) materializes arbitrary level lists in Revit. A section-derived storey table plugs in with near-zero changes.
- `ColumnItem` already has `top_level` (`App.cs:3545`); adding optional `top_level` to `FramingItem`/`SlabItem` is a zero-breaking-change schema extension — the proven pattern for per-element storey assignment.
- `project_profile.json` override mechanism **already exists and is consumed** (`floor_to_floor_height_mm`, `typical_wall_height_mm`, etc.) — the cheapest kill for hand-patched constants is promoting it to a first-class per-job intake form.

### 2.2 Detection stack — what generalizes to other views

- **Detection contract** `{bbox, center, confidence, element_type}` enforced at `detection_agents/base.py`; center locked to bbox-center at creation. 10+ downstream consumers assume a point center. The contract permits *optional additional fields* — adding `endpoints`/`polyline`/`thickness_mm` is additive, not a big-bang refactor.
- **GridDetector v26 is text-based, not line-based** — pairs label strings with median pixel coordinates from the PDF text layer. Elegant for plans (labels in cartographic margins); breaks on sections (level datums scatter vertically, not in margins). The *technique* re-aims cleanly at level-label regexes; the *code* assumes plan margins.
- **`enlarged_plan_extractor.py`**: ~35–40% reusable for a section extractor (render, YOLO loop, text classification regexes carry over; grid affine residual gate, back-to-back pair logic, slant-callout filtering do not).
- **Vector snapping** (`fusion/pipeline.py:93–205`): axis-aligned only, scalar snap, walls only — and currently **dead code** (wall agent is an untrained stub returning `[]`, so nothing ever feeds it).

### 2.3 Existing agentic assets (more than expected)

- **A working embedded Claude agent loop already exists**: `backend/agents/revit_agent.py` (cloud `claude-sonnet-4-6`, max 60 turns) drives 10 Revit tools (`mcp/tools.py`): search family library → new session → load family → place instance → get/set parameters → wall join → export. Endpoint `/agent-build/{job_id}`. Traces to `data/traces/{job_id}.jsonl`.
- **`vision_comparator.py`** already diffs an original plan render vs a Revit-exported view via multimodal LLM, returns `{match_score, matches, missing, extra, geometric_errors}`. **Excludes Ollama explicitly** (cloud Gemini/Claude only) — note for the on-prem story.
- **Schedule scan is already cross-sheet**: annotator Pass 1 reads text from *all pages* (pure regex — `C1 800x800`, `Ø200` etc.). It cannot parse structured tables (header rows, level-range spans) or graphical column schedules.
- **Vision LLM machinery** (Ollama, 256-token column-crop calls, capped at 10/job, cached by type_mark) is directly reusable for sheet classification and title-block reading.
- **Upload contract is the bottleneck**: `<stem>-NN.pdf` validation rejects any realistic mixed folder (different stems fail).

### 2.4 Walls end-to-end

- Detection: untrained stub. Admittance: no `wall_rules.py` (slab_rules.py is the template). **Receiving infrastructure is built and idle**: wall recipe schema (`start_point/end_point/thickness/height`), C# `Wall.Create` path, glTF `wall_mesh`, and complete EditPanel wall UI — all waiting for data that never arrives.
- The `{bbox, center}` point contract genuinely breaks for elongated elements; walls need explicit centerline `endpoints` (+ optional `polyline`) and `thickness`.
- **No mask/segmentation support exists anywhere in the repo** — no SAM code, weights, masks, or training scripts (only `scripts/retrain_yolo.py`). SAM integration needs: mask consumer in `detection_agents/`, mask→polyline vectorizer, recipe schema extension.

---

## 3. External Research — What the World Knows

### 3.1 Academic SOTA

- Floor-plan recognition is mature but imperfect: Raster-to-Vector ~90% P/R (ICCV 2017); RoomFormer F1 83.5 rooms / 78.5 doors-windows on CubiCasa5k; FloorPlanCAD panoptic symbol spotting PQ 83.3 (SymPoint, ICLR 2024) → 90.1 (SymPoint-V2); ArchCAD-400K (2025) scales data 26×.
- **Elevation/section parsing is strikingly thin**: main published line is layer-classification elevation recognition (~88% of visible members measured correctly, Automation in Construction 2020). Papers explicitly note heights/offsets live in elevations yet pipelines stay plan-only.
- Cross-view orthographic 3D reconstruction is active in *mechanical* CAD (CAD2Program AAAI 2025 — ViT + autoregressive text → parametric 3D, demonstrated on cabinets), not buildings.
- **VLMs are not drawing-literate**: AECV-Bench (Jan 2026) — frontier multimodal models hit ~0.95 on drawing-document *text* QA but only **0.40–0.55 on counting doors/windows**. "Document assistants without drawing literacy."
- **No peer-reviewed system fuses plans + sections + elevations into one BIM with measured accuracy.** Genuine open gap.

### 3.2 Commercial landscape

| Vendor | What it does | Sections/elevations? |
|---|---|---|
| WiseBIM (FR) | Plans2BIM + Revit add-in; walls/doors/windows/slabs from PDF/DWG | No |
| AmpliFY / iFY Solutions (FR, ex-INEX) | PDF plans → IFC/RVT/DWG; claims 90% precision, 20 s/1000 m², 70k+ plans | No (plans only) |
| Make a BIM (FI) | Raster/hand-drawn plans → IFC; claims 99% | "Developing" section/elevation parsing (founder-stated, unaudited) |
| Glodon Cubicost (CN) | CAD → parametric takeoff models at industrial scale | Not published |
| Autodesk | No plan-to-BIM product (Smart Blocks, Markup Assist only) | — |
| Kreo / TestFit / Hypar / BIMDeX / Togal / Bild AI | Takeoff, feasibility, interoperability, estimating | No |

**No vendor verifiably ships elevation/section understanding today.**

### 3.3 Drawing sets are self-indexing (the "navigate like a human" mechanism)

- **Sheet numbering predicts content**: NCS `S-101` (S=structural, 1=plans; 2=elevations, 3=sections, 5=details, 6=schedules); ISO 19650 UK annex hyphen-delimited naming designed for rule-based parsing; **Singapore**: SS CP 83 file/layer naming, CORENET ST packages (ST01 foundation, ST02 superstructure…), drawing info top-right of every sheet, QP certification first/last sheets, BIM e-submission compiles all views into title-blocked vector PDFs.
- **Callout grammar**: section markers = circle with identifier-over-target-sheet-number + direction arrow; sections lettered A–Z (skip I, O); elevation tags and detail callouts use the same bubble grammar. **Grid bubbles and level datums are shared coordinates across plan/section/elevation** — the registration mechanism between plan-XY and section-Z.
- **Proven extractable**: Procore OCR auto-populates sheet number/title/discipline and auto-hyperlinks callouts (documented limits: exact-string matching — `A-100 ≠ A100`; 1–2 digit numbers skipped; raster only inside circle symbols). Bluebeam AutoMark/Batch Link, Autodesk Build sheet OCR similar. **All produce human hyperlinks; none expose a machine-queryable typed graph** — that's the gap.

### 3.4 Wall segmentation literature (SAM context)

- **Fine-tuning recipes**: decoder-only SAM fine-tune (frozen encoder) ≈ 12 GB VRAM at ViT-B/batch-4 (less at batch 1–2 + AMP); SAMed-style LoRA ≈ 6.3M trainable params (1.8% of ViT-B); HQ-SAM adds <0.5% params specifically for thin structures. Decoder fine-tuning saturates fast — useful results from as few as 25 images; a few hundred masks is a comfortable regime.
- **But**: walls form one thin connected network — a poor match for SAM's object-prompt paradigm. Purpose-built semantic segmentation wins in the literature: **MuraNet ~78.4% wall IoU vs ~65.5% plain U-Net**; FGSSNet, MitUNet (Mix-Transformer + U-Net decoder) built precisely because thin walls defeat generic models. YOLOv8-seg is detection-first — used as a *box-prompter for SAM*, weak for thin elongated masks.
- **Mask → vector centerline**: morphological cleanup → skeletonize/medial-axis (distance transform = per-pixel half-thickness) → graph → straight-line fit + Douglas-Peucker → **then** orientation snap (DP rotates near-axis segments if snapped first) → junction repair (T/L junctions produce Y-shaped skeleton artifacts) → **bridge door/window gaps** by extending collinear segments and re-hosting openings.
- **Vector-first alternative**: when PDFs retain line work, pair near-parallel lines at plausible wall-thickness gaps → axis between = centerline, separation = thickness, intersect/trim at corners. Exact coordinates, zero training, CPU-only.
- Datasets: CubiCasa5k (5k plans, the wall benchmark), FloorPlanCAD (10k+ vector CAD), R2V, ResPlan (17k, 2025). All residential-skewed — hand-annotated **Singapore structural vector-PDF** masks are a dataset class public benchmarks don't cover (proprietary asset).
- **Evaluate with vector metrics** (junction P/R, centerline deviation, thickness error), not pixel IoU.

---

## 4. Hard Warnings (failure modes found by adversarial review)

1. **VLM extraction is a trap.** 0.40–0.55 on counting tasks. Rule: VLMs classify sheets and break ties; they never emit coordinates or own extraction. Deterministic vector-text parsing is the primary channel.
2. **Revisions.** Real folders contain Rev A–E + VOID/superseded sheets; the backend has zero revision handling. A folder demo that models superseded geometry is the most trust-destroying failure possible. Revision dedup (extract rev from title block, group by sheet number, latest wins, superseded listed visibly, cross-check cover-sheet register) is 2–3 days and non-negotiable before any folder demo.
3. **SSL vs FFL.** Naive `+7.200` regex mixes structural and finished levels (25–75 mm screed delta), metres vs mm, architectural vs structural sections. Capture the label prefix (SSL/FFL/SFL/RL), prefer SSL from structural sections, flag FFL-only sources, normalize units, handle basement negatives, sanity-band storey heights (2.4–6 m).
4. **Composite sheets.** SG GA sheets routinely carry plan + sections + notes + schedule on one sheet, and sets often arrive as one multi-page PDF. Classify per **viewport region** (cluster vector geometry, read the caption under each view — "SECTION A-A" is in the text layer), not per sheet/file.
5. **Multi-storey shear.** Per-sheet grid-affine fits differ in scale/origin/rotation. Register all sheets into one project frame via shared grid labels (C/3 must map to identical world XY on every storey) + cross-level column-continuity checks, or the building shears — instantly visible in any Revit section.
6. **No conflict policy exists.** Plan says 600×600, schedule says 800×800, section scales to ~750. Codify practitioner precedence as deterministic code: **schedules govern member sizes; plans govern position; larger-scale details over smaller; later revision over earlier; written dimensions only, never scaled.** Conflicts above tolerance auto-flag with both values + source sheets.
7. **Outlined-text PDFs.** CAD exports sometimes convert text to curves — a "vector" PDF with an empty text layer silently defeats every text-first milestone. Add a text-layer health check at intake + OCR degraded path (pytesseract already in requirements).
8. **Graphical column schedules.** SG schedules are often drawn matrices (cross-sections per level range, merged cells). Out of scope v1 — route to review queue with the sheet image attached. Never per-row local-VLM calls.
9. **On-prem claim is currently false as shipped**: `revit_agent.py` requires cloud `ANTHROPIC_API_KEY`; `vision_comparator.py` refuses Ollama. Either add local-model modes or phrase honestly ("drawings processed on-prem; orchestration via API").
10. **A multi-storey demo will be cut in section** — stair/lift shafts currently come out as solid slabs (untrained agents), and the building floats with no foundation. Plan the hygiene (per-level views, openings honesty) before the headline demo.

---

## 5. Roadmap

Ordered by error-reduction per effort; every milestone ships boss-visible value and reuses a battle-tested subsystem.

| # | Milestone | Effort | Kills which error class | Builds on |
|---|---|---|---|---|
| W0 | **Project profile as first-class intake form** — surface `project_profile.json` (storey table, beam depth, wall dims) in EditPanel, provenance "user-entered" | 2–3 days | Hand-patched constant bleed across projects (the 5000→1200 story); creates the slot extraction later auto-fills | Existing profile mechanism + EditPanel |
| M1 | **Folder intake + sheet/page/viewport classification** — text-first (filename grammar + vector-text keywords; VLM capped tiebreaker), **with revision dedup and text-layer health check** | ~1 week | Wrong-input errors; manual pre-sorting; superseded-sheet disasters | `storey_filename.py`, VectorProcessor, annotator's capped VLM pattern |
| M2 | **Level datum extraction from sections/elevations** — GridDetector's text-pairing trick re-aimed at level regexes; SSL/FFL-aware, unit-normalized, Y-ordered, plausibility-banded → `levels.json` with per-level source + confidence → `_build_default_levels()` | 1–2 weeks | **The hardcoded-storey-height class — highest value on the board**; unlocks >2 levels | GridDetector technique, existing levels-list plumbing, C# CreateLevels |
| M3 | **Storey-indexed member sizes** from section text + ruled schedule tables (deterministic cell assignment via vector line grid; level-range headers "L1–L3"; graphical schedules → review queue) | 1–2 weeks | Wrong beam depth (800 guess), wrong slab thickness; shrinks dim-fallback population | annotator Pass 1 cross-sheet plumbing, slab_thickness_parser, flags |
| M4 | **Multi-storey assembly** — plan pipeline per floor sheet; grid-anchor registration into one frame; `top_level` on FramingItem/SlabItem (ColumnItem pattern); cross-level continuity checks; per-level Revit views | 2–3 weeks | Single-storey-only output — the most boss-visible gap | Entire proven plan pipeline, M1 manifest, M2 levels |
| M5 | **Conflict precedence + deterministic verification report** — diff facts (placed marks vs plan marks, model levels vs datum table, placed sizes vs schedule) → per-job report card; VLM image-diff only as opt-in advisory | ~1 week | Silent contradictions; unanswerable "is it right?" | review queue, recipe, M2/M3 outputs |
| M6 | **Walls — vector-first** (parallel-line pairing from VectorProcessor paths → centerline + thickness; promote dead `_snap_walls_to_vectors`; `wall_rules.py` on slab_rules template; trained segmenter = raster fallback + pre-annotator; add optional `endpoints/polyline/thickness_mm` contract fields) | 2–3 weeks | Missing-walls-entirely (whole element class absent) | Idle wall infra: EditPanel UI, C# CreateWall, glTF wall_mesh |
| Later | Callout graph (start with the one consumed edge: section bubble → target sheet); foundations from ST01 package; stair/lift shaft openings; roof closure | — | Wrong-section-to-wrong-zone; floating building; solid shafts | M1 registry, GridDetector label machinery |

**Cross-cutting (do early):**
- **Golden set**: 2 days assembling 3 real projects' ground truth (levels, member sizes, element counts) → regression metrics; protects the working column pipeline while everything churns.
- **One-day go/no-go measurement**: on 3 real sets, count what fraction of beam/slab sizes are recoverable from section/schedule **text** alone. That number gates whether section *geometry* parsing (v2) is ever worth attempting.

---

## 6. Wall Pipeline Recommendation (SAM work)

- **The hand-annotated masks are the durable asset, not the SAM checkpoint.** They transfer fully to any architecture.
- **Ship walls vector-first** (Section 3.4 method) — exact coordinates, zero training, CPU-only; the receiving infrastructure is already built and idle. Do not gate the milestone on model convergence.
- **Train two models on the same masks and let benchmarks pick**: (a) SegFormer-B0/B2 or MiT-UNet semantic segmentation (literature favorite for thin connected wall networks); (b) SAM/SAM2 decoder-only or LoRA fine-tune (HQ-SAM variant targets thin structures). Evaluate with junction P/R, centerline deviation, thickness error — not pixel IoU.
- **SAM's best role**: pre-annotation accelerator (multiplies labeling speed for every future element class) + interactive cleanup + raster/scanned-set fallback, prompted by YOLO boxes.
- Mask→centerline pitfalls to engineer around: skeleton spurious branches (prune by significance), Y-artifacts at T/L junctions, DP-before-orientation-snap ordering, opening-bridging with re-hosted doors/windows.

### Hardware

- **Training (main machine, Quadro RTX 4000, 8 GB)**: comfortable for SegFormer-B0–B2, YOLOv8/11-seg, and SAM ViT-B decoder-only fine-tune at batch 1–2 with mixed precision + gradient accumulation (LoRA/SAMed also fits). SAM2 hiera-small feasible. Tile training crops (1024 px) rather than downsampling full sheets.
- **Dev/pipeline machine (NVIDIA T500, 4 GB)**: cannot train; 11B local VLMs CPU-offload at minutes/call (the 10-call/job cap exists for this reason). Keep per-sheet VLM economics in mind for whichever box serves Ollama in production.

---

## 7. Differentiators (the moat)

1. **No silent guesses**: every dimension extracted-with-named-source, user-entered, or flagged; per-job verification report card. Competitors ship black-box converters with unaudited 90–99% claims; nobody measures end-to-end BIM correctness.
2. **Cross-view Z-triangulation** (plan fixes XY, sections stamp Z, schedules govern sizes): no vendor or paper verifiably ships it.
3. **Singapore-native drawing literacy**: ST packages, SS CP 83, CORENET title-block grammar, QP workflow — encoded by no French/Finnish competitor.
4. **On-prem processing** for confidential structural submissions (once the cloud dependencies in revit_agent/vision_comparator are addressed or honestly framed).
5. **Proprietary training data**: annotated Singapore structural vector-PDF drawings — a dataset class public benchmarks don't cover.
6. **A closed-loop Revit agent** (place → read back → verify → export) rather than a one-shot converter.

**The boss reframe**: change the promise from "the AI reads everything" (unfalsifiable; punished by every miss) to **"no silent guesses — the model arrives with a per-sheet report card and a short review queue"** (deliverable in weeks, demo-able incrementally, exactly what a QP-certified workflow needs). W0 + M2 alone kill the most embarrassing error class — every storey exactly 5000 mm — within a fortnight.

---

## 8. Key Sources

- AECV-Bench (VLM drawing literacy): https://arxiv.org/pdf/2601.04819
- Elevation recognition for 3D BIM (AutCon 2020, 88% members): https://www.sciencedirect.com/science/article/abs/pii/S0926580519303735
- CAD2Program (AAAI 2025, multi-view → parametric 3D): https://arxiv.org/abs/2412.11892
- Raster-to-Vector (ICCV 2017): https://openaccess.thecvf.com/content_ICCV_2017/papers/Liu_Raster-To-Vector_Revisiting_Floorplan_ICCV_2017_paper.pdf
- CubiCasa5k: https://arxiv.org/pdf/1904.01920 · FloorPlanCAD/SymPoint: https://arxiv.org/html/2401.10556v1 · ArchCAD-400K: https://arxiv.org/abs/2503.22346
- MuraNet (wall IoU vs U-Net): https://arxiv.org/pdf/2309.00348 · HQ-SAM: https://arxiv.org/pdf/2306.01567 · SAM decoder fine-tuning: https://github.com/mazurowski-lab/finetune-SAM
- WiseBIM: https://wisebim.fr/software/plans2bim/ · AmpliFY/iFY: https://ify.solutions/fr/index.html · Make a BIM: https://aec-business.com/make-a-bim-converts-drawings-into-bim-models-automatically/
- NCS sheet numbering: https://www.archtoolbox.com/construction-document-sheet-numbers/ · ISO 19650 UK naming: https://support.edocuments.co.uk/kb/article/179-07-file-naming-iso-19650-uk-annex/
- CORENET BIM e-submission: https://www.corenet.gov.sg/media/2032994/1_cp_for_bim_esubmission_gr_v1.pdf
- Procore callout OCR + documented limits: https://support.procore.com/products/online/user-guide/project-level/drawings/tutorials/automatic-drawing-sheet-linking
- Section/callout grammar: https://www.firstinarchitecture.co.uk/technical-drawing-labelling-and-annotation/ · Reading structural sets: https://sheerforceeng.com/2021/09/14/how-to-read-structural-drawings-a-deep-dive-from-a-to-z/
