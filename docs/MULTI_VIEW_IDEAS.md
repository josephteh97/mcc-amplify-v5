# Multi-View BIM — Strategic Addenda

**Date:** 2026-06-10
**Scope:** Companion to `MULTI_VIEW_STRATEGY.md`. Ideas that build on (not restate) the findings doc: architecture decisions to make now, positioning, roadmap critique, and tactics for the strategy discussion.

---

## 0. Thesis

The findings doc's three deepest results — **Z is text-shaped**, **the stamp pass generalizes to cross-view fusion**, **provenance is the moat** — should be promoted from observations to architecture:

1. Make every number in the recipe a provenanced **fact**.
2. Make a golden-set **scorer** the universal definition of done.
3. Make the **report card** the product spine, shipped incrementally from M1.

Everything else is sequencing.

---

## 1. Five structural ideas

### 1.1 Provenance as the data model, not a feature (the Fact Ledger)

"No silent guesses" is currently a slogan layered over ad-hoc mechanisms (flags, review entries, annot_filter snapshots). Decide **now**, before M2–M4 churn, that every scalar entering the recipe is a typed fact:

```
Fact = { kind: level_datum | member_size | grid_point | element_position | …,
         key:  canonical join key ("2FL", "B3", "C/3"),
         value, confidence,
         source: { sheet, rev, viewport,
                   method: vector_text | ocr | yolo | vlm | user | default,
                   raw } }
```

A deterministic resolver applies the precedence lattice (schedules govern sizes; plans govern position; larger scale > smaller; later rev > earlier; written dimensions only) and emits resolved values plus a conflict list. Three "separate milestones" then become views over one structure:

- **Report card** = render the ledger
- **Review queue** = query it for conflicts / low confidence
- **Conflict policy (M5)** = the resolver itself

The existing flag taxonomy becomes *derived*: `dim_fallback` ⇔ winning source is `default`. Migration is non-invasive — the column pipeline emits facts through an adapter; M2/M3 extractors emit them natively. Retrofitting provenance after M4 costs several times more.

Two registries are the join keys: **GridRegistry** (label → world XY, per-sheet affine fits, residuals) and **LevelRegistry** (name → SSL mm). Cross-view fusion is then literally a join: plan column at C/3 ⋈ section cut through grid C ⋈ schedule row "C1, L1–L3". "Navigate like a human" demystifies into "join through shared keys," and the multi-storey shear check (warning 5) becomes a registry invariant: same label → same world XY on every sheet, tolerance-banded.

### 1.2 Golden set + scorer FIRST (W-1) — it IS the report card

Per project: `truth.json` (levels, sizes per mark, element counts per type per storey, spot-check coordinates) + `score.py` diffing any job's recipe against it. One artifact, two jobs: regression gate AND per-job report card (without truth it degrades gracefully to coverage + conflict reporting). This converts the roadmap from feature-shipping to metric-driving — every milestone review becomes "the number moved" — and it forces the fact-schema decision in §1.1; they are one workstream (~4 days total).

**The KPI set** (one dashboard, three numbers):

| KPI | Definition | Target |
|---|---|---|
| Coverage | % of model dimensions with a named non-default source | rises per milestone |
| **Silent-error rate** | % wrong AND unflagged, vs golden truth | **0 — the headline** |
| Review burden | flagged items per 100 elements | falls per milestone |

Competitors optimize coverage and publish unaudited 90–99% claims; we optimize silent-error = 0 and can prove it. That is the moat stated as a number.

Run the doc's one-day go/no-go text study on the same 3 projects while assembling truth, with an explicit hypothesis to falsify: *text alone recovers most member sizes, so section-geometry CV (v2) never becomes worth building.* The entire text-first thesis lives or dies on the target firms' actual sets — test it first.

### 1.3 Ship the report card incrementally; it is also a standalone wedge

Don't park verification at M5. Report card v0 ships **with M1** (sheets classified, revisions resolved + superseded listed, per-page text-health), grows a levels section at M2, sizes at M3, conflicts at M5. Every milestone evolves the same boss-visible artifact, and extraction failures reframe as "the tool found 3 ambiguities" instead of "the tool got it wrong."

Bonus: the M1+M2 report alone is a sellable **drawing-set health check** (pre-tender QA: completeness, revision sanity, level table) with zero modeling risk. Render the final report as a PDF an engineer can attach to a submission — for a QP workflow, the report card is literally the defense document. Maps directly onto CORENET/IDD direction; no French/Finnish competitor can follow there.

### 1.4 Sections are a 1D text problem; the callout graph is a lazy resolver

The scariest-sounding milestone — "read sections" — is structurally the easiest: a structural section's payload is a **vertical ruler** (ordered SSL datums + member-size strings bucketed by Y). That is GridDetector's text-pairing trick rotated 90°, not section-geometry CV. Say this in the meeting; it deflates the hardest-sounding ask.

Likewise, don't build a callout graph upfront. Implement one function — `find_sheets_mentioning(mark | grid | level)` — over the M1 text index. First consumer: the existing dim-fallback flow extended folder-wide (missing dimension → resolver finds the schedule/detail sheet carrying that mark → stamp pass as already proven). This is also the human-modeler workflow and a cost bound: parse plans fully, consult sections/schedules *on demand per unresolved fact*, instead of exhaustively parsing 200-sheet folders.

### 1.5 Synthetic drawing-set generator (the fusion test bed)

`scripts/generate_column_dataset.py` already proved procedural synthesis works in this repo. Extend the concept: generate fake multi-sheet projects (plan + section + schedule, known truth) with planted traps — conflicting sizes, Rev A–E + VOID sheets, SSL/FFL mixes, outlined text, composite sheets. Infinite adversarial coverage of exactly the §4 failure modes in the findings doc, with exact ground truth, before any confidential set is risked.

Include **honesty-under-missing-data** tests: delete the L4 section and assert the system flags rather than invents. Honesty becomes a scored property, not a promise.

---

## 2. Positioning & business ideas

- **Choose the buyer explicitly.** Throughput buyer (outsourced modeling firms; price per conversion) vs **liability buyer** (engineers/QPs; pay for defensibility). Every moat in the findings doc §7 serves the liability buyer; the choice sets M5's output format, the pricing unit, and the demo language. This is the open business question to resolve in the meeting.
- **Three flywheels, all currently discarded:**
  1. Capture every review-queue correction as `{crop, guess, truth, context}` — free labeled hard examples per job, hard cases by construction.
  2. Walls: the vector-first extractor **auto-labels** raster training data (run line-pairing on vector PDFs, render, derived centerlines = ground truth) — hand-annotate only scanned sheets, cutting the SAM/SegFormer labeling effort by an order of magnitude.
  3. Per-firm **drawing-dialect profiles** — a VLM proposes title-block/regex configs offline, deterministic code validates them, and they reuse across that firm's projects (firms reuse templates).
- **Rev-diff as a future product**: with per-sheet facts, diffing Rev C vs D yields "B3 600→700 on L2, 14 beams affected." Engineers do this by eye with light tables today; nobody ships it.
- **On-prem honesty — "pixels never leave the building"**: deterministic extraction local; only ambiguous *text snippets* (never images) go to a cloud tie-breaker; vision tie-breaks stay on local Ollama under the existing call cap. A verifiable claim replacing the currently-false one (findings doc warning 9).
- **Timing**: Make a BIM publicly says section parsing is "developing" — assume a 12–18 month open lane. Ship text-first fast; CV later or never.

---

## 3. Roadmap adjustments

- **W0 cannibalization risk**: a good intake form reduces felt urgency for M2. Instrument it (track which profile fields users hand-edit, how often) so M2's value is evidenced; frame W0 as building the slot M2 auto-fills.
- **M1's hidden iceberg is viewport segmentation** on dense SG GA sheets. De-risk: caption-anchored regions first ("SECTION A-A" is in the text layer; flood outward to whitespace/border), plus a 10-second human fallback (reviewer drags a rectangle, tags it). Fully consistent with the no-silent-guesses ethos; keeps M1 at ~1 week honestly.
- **M4 as composition, not rearchitecture**: keep the proven single-storey pipeline untouched; run it per floor sheet; add a registration/merge layer joining per-job recipes through the GridRegistry. Protects the column pipeline the golden set guards.
- **Beam `top_offset_mm` fact** (upstands / step-downs / transfer beams annotated in section text) — otherwise transfer beams become exactly the silent-error class being eliminated.
- **Missing tie rule**: same-kind, same-rev contradictions (plan vs plan) never auto-resolve — always route to review with both sources attached.
- **Foundations fall out of M3+M4 machinery** (ST01 plans + pile-cap schedules = marks→sizes + positions via the same fact flow) — cheaper than the "Later" framing implies, and it fixes the floating building.
- **M6 walls is parallelizable** — it touches disjoint, already-idle infrastructure — if a second pair of hands exists; otherwise keep it last.
- **Build the conflict resolver test-first** — it is pure logic, the repo's first genuinely unit-testable surface, and the natural home for golden-set and synthetic fixtures.

---

## 4. Running the strategy meeting

- **Anchor the demo on T3** — the 5000→1200 storey-height hand-patch (commit `e41167b`) was personally visible. Beats:
  1. Today: every vertical number is a guess.
  2. Drop the folder → intake report, revisions resolved, superseded sheets listed.
  3. Real levels with named sources — storey heights exact, >2 levels.
  4. Schedule-stamped member sizes — review queue visibly shrinks in the existing UI.
  5. The report card.

  **Demo discipline:** no 3D section views until M4 + shaft/foundation hygiene (findings doc warning 10).

- **End the meeting with one falsifiable sentence agreed as the definition of success**, replacing "reads drawings like a human":

  > "Given a complete structural folder, the system produces a multi-storey model where every level and ≥90% of member sizes carry named sources, zero dimensions are silently defaulted, and the rest arrive as a review queue with sheet crops attached — measured by the scorer on three real projects."

- **Decisions to extract from the meeting**:
  1. Which buyer (throughput vs liability)?
  2. Which 3 projects form the golden set?
  3. On-prem GPU budget (one modern card transforms local-VLM economics)?
  4. Does the drawing-set health check ship standalone?
  5. Sign-off on the acceptance sentence above.
