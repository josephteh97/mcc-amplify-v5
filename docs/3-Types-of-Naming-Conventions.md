# Three Types of Naming Conventions

This document is the single reference for the naming conventions used across the project's
BIM and construction information. It will grow to cover **three** conventions. Only the
first (ISO 19650) is documented at this stage; the other two are scaffolded below and will
be filled in later.

All examples here use **generic, vendor-neutral placeholder codes** (e.g. `PRJ`, `ABC`,
`ZZ`, `DR`, `A`, `0001`). Replace them with your project's agreed codes when applying the
convention.

## Conventions covered

| # | Convention | Scope | Status |
|---|------------|-------|--------|
| 1 | **ISO 19650** | International information-management / file-container naming | Documented below |
| 2 | **CORENET X — Regulatory IFC-SG schema (IFC4)** | Singapore BCA regulatory submission data standard | Documented below |
| 3 | **MOHH (MOH Holdings)** | Naming convention for (healthcare) construction projects | To be documented |

---

## 1. ISO 19650 File Naming Convention

### 1.1 Overview

ISO 19650 is the international standard for managing information over the whole life cycle
of a built asset using BIM. A key part of the standard is a consistent way to name every
**information container** — any named, structured set of information such as a model, a
drawing, a document, or a file.

A compliant name is built from a fixed set of **fields**, in a fixed **order**, joined by
**hyphens**. Because the structure is predictable, names can be sorted, filtered, and
machine-parsed reliably across every party on a project (a Common Data Environment, or CDE,
depends on this).

### 1.2 Field structure

The name is composed of seven core fields, in this exact order, each separated by a hyphen:

```
Project - Originator - Volume/System - Level/Location - Type - Role - Number
```

Optional metadata (a **suitability/status** code and a **revision** code) may be appended
after the Number — see [1.6](#16-optional-metadata).

### 1.3 Field reference table

| Field | Description | Typical length | Example |
|-------|-------------|----------------|---------|
| **Project** | Unique identifier for the project | 2–6 | `PRJ` |
| **Originator** | The organisation that authored the information container | 3–6 | `ABC` |
| **Volume/System** | Spatial volume or system breakdown (`ZZ` = all / not split) | 1–2 | `ZZ` |
| **Level/Location** | Level or location within the asset | 2 | `01` |
| **Type** | The information / document type | 2 | `DR` |
| **Role** | Discipline or role of the originator | 1–2 | `A` |
| **Number** | Sequential number, zero-padded | 4+ | `0001` |

> **Note:** Exact field lengths and the permitted code values are **agreed per project in
> the BIM Execution Plan (BEP)**. The lengths above are the common conventions, not hard
> limits.

### 1.4 Standard code lists

The codes below are widely used (inheriting from BS 1192). Treat them as a representative
starting point — confirm the authoritative list for your project in the BEP.

**Type codes** (information / document type)

| Code | Meaning |
|------|---------|
| `DR` | Drawing |
| `M2` | 2D model |
| `M3` | 3D model |
| `CM` | Combined / coordination model |
| `SP` | Specification |
| `SH` | Schedule |
| `RP` | Report |
| `SU` | Survey |
| `RI` | Request for information (RFI) |
| `MS` | Method statement |
| `CO` | Correspondence |

**Role / discipline codes**

| Code | Meaning |
|------|---------|
| `A` | Architect |
| `S` | Structural engineer |
| `M` | Mechanical engineer |
| `E` | Electrical engineer |
| `C` | Civil engineer |
| `P` | Public health |
| `Q` | Quantity surveyor |
| `L` | Landscape architect |
| `K` | Client |
| `W` | Contractor |
| `Y` | Specialist designer |
| `Z` | General / non-disciplinary |

**Level / Location codes**

| Code | Meaning |
|------|---------|
| `00` | Ground level |
| `01`, `02`, … | Storey / floor number |
| `B1` | Basement 1 |
| `M1` | Mezzanine 1 |
| `RF` | Roof |
| `XX` | Multiple levels |
| `ZZ` | All levels / not applicable |

**Volume / System codes**

| Code | Meaning |
|------|---------|
| `ZZ` | Whole project / not split into volumes |
| `01`, `02`, … | Project-defined volume or system |

### 1.5 Formatting rules

- Use the **hyphen `-`** as the **only** field separator. No spaces anywhere in the name.
- Use **ASCII alphanumerics only**. Do **not** use special characters such as
  `/ \ : * ? " < > | . ,` or accented characters.
- Keep field lengths **fixed** as agreed in the BEP; **zero-pad** the Number (e.g. `0001`,
  not `1`).
- Use **UPPERCASE** throughout.
- Append optional metadata (**suitability** then **revision**) **after** the Number, each in
  its own hyphen-separated field.

### 1.6 Optional metadata

**Suitability / status codes** (ISO 19650) — communicate how an information container may be
used at a given point:

| Code | Meaning |
|------|---------|
| `S0` | Work in progress (WIP) |
| `S1` | Suitable for coordination |
| `S2` | Suitable for information |
| `S3` | Suitable for review & comment |
| `S4` | Suitable for stage approval |
| `S6` | Suitable for PIM authorization |
| `S7` | Suitable for AIM authorization |
| `A1…An` | Published — authorized (with comments) |
| `B1…Bn` | Published — authorized (work still required) |
| `CR` | As-constructed record |

**Revision codes** — track the version of the container:

| Code | Meaning |
|------|---------|
| `P01`, `P02`, … | Preliminary / work-in-progress revisions |
| `C01`, `C02`, … | Contractual / construction-issued revisions |

### 1.7 Full example (quick-reference template)

**Base name (seven core fields):**

```
PRJ-ABC-ZZ-01-DR-A-0001
```

**With optional metadata (suitability + revision):**

```
PRJ-ABC-ZZ-01-DR-A-0001-S2-P01
```

**Field-by-field breakdown of the base name:**

| Segment | Field | Meaning |
|---------|-------|---------|
| `PRJ` | Project | Project code |
| `ABC` | Originator | Authoring organisation |
| `ZZ` | Volume/System | Whole project (not split) |
| `01` | Level/Location | Level 01 |
| `DR` | Type | Drawing |
| `A` | Role | Architect |
| `0001` | Number | Sequential number |
| `S2` | *(suitability)* | Suitable for information |
| `P01` | *(revision)* | Preliminary revision 01 |

---

## 2. CORENET X — Regulatory IFC-SG Schema (based on IFC4)

### 2.1 Overview

CORENET X is Singapore's one-stop integrated digital platform (a "digital shopfront") for the
regulatory approval of building works, operated by the Building and Construction Authority (BCA)
together with the other regulatory agencies (e.g. URA, SCDF, NEA, PUB, NParks, LTA).
Soft-launched in December 2023, it replaces separate per-agency submissions with a single,
coordinated **BIM-based joint submission** that the agencies review together through **automated
checking**.

Submissions move through three regulatory **gateways**, processed in dependency order:

- **Design Gateway (DG)** — the start of the approval process (URA's Provisional Permission plus
  Developmental Control clearances from the relevant agencies); must clear first.
- **Piling Gateway (PG)** — piling / foundation works.
- **Construction Gateway (CG)** — building works.

PG and CG draft submissions can only be created after the DG draft, and are approved only after
DG clears. (Other submission types exist — e.g. the Direct Submission Process and agency-specific
independent submissions — refer to the COP.)

Project teams submit **federated, discipline-specific models** (architectural, structural /
civil, MEP) in the **IFC+SG** format; the federated model is the agencies' **single source of
truth**. Unlike ISO 19650 (Section 1), CORENET X does not define a single fixed file-name string.
Its regulatory "naming" is spread across: the **IFC+SG data schema** carried inside the model
(§2.2), the **file naming convention defined in the project BEP** (§2.3–2.4), and **cross-model
consistency** — federation, coordinate system, storey / level, FFL and GUIDs (§2.5).

### 2.2 IFC-SG (IFC+SG) data schema

CORENET X submissions use **IFC4** (IFC4 Reference View) extended by **IFC-SG / IFC+SG** — the
Singapore localisation of IFC that adds the parameters and representations the agencies need to
run automated regulatory checks.

IFC+SG compliance is primarily a **data / schema** requirement (the information carried *inside*
the model), distinct from how the file is named. The CORENET X Good Practices Guidebook (§3.11)
states that models must have:

- correct **IFC entity assignments** (objects mapped to the right IFC class),
- complete **property sets** (no missing required data),
- correct **IFC object subtypes**, and
- valid **IFC+SG classifications**.

> The IFC+SG parameter and classification set is extensive and version-controlled. Do not
> hard-code it here — use the official **IFC-SG Resource Toolkit** and mapping file (see §2.8).

### 2.3 File naming — defined in the BEP, per the Singapore BIM Guide

CORENET X does **not** enforce one rigid file-name format for all deliverables. Instead, the
**Qualified Person (QP)** confirms and defines the **File Naming Convention and Model Structure**
in the project's **BIM Execution Plan (BEP)**, following the **Singapore BIM Guide** (see BCA's
*Essential Guide for BIM Execution Plan*, Section E).

This applies to two categories of submission files:

- **BIM model files** — the IFC models for each discipline, and
- **Supplementary PDFs** — 2D drawings, design calculation reports, and other documents.

> Practical tip (Guidebook): keep folder depth shallow — deeply nested paths such as
> `XX\XX\XX\[File Name]` can cause errors during submission encryption.

### 2.4 Recommended file-name structure

The Singapore BIM Guide / BEP recommendation follows the same field-based approach as ISO 19650.
A typical structure is:

```
[Project Code]_[Originator]_[Volume]_[Level]_[Document Type]_[Role]_[Number]
```

| Field | Description |
|-------|-------------|
| **Project Code** | Short, unique identifier for the development project |
| **Originator** | Code of the consulting firm preparing the document (e.g. the architectural, civil, or structural engineering company) |
| **Volume** | The part of the project, where the project is split into volumes / systems |
| **Level** | The floor or level reference (e.g. `B1`, `01`, `RF`) |
| **Document Type** | The drawing or report type (e.g. `DR` Drawing, `RP` Report) |
| **Role** | The discipline code (e.g. `A` Architecture, `S` Structural, `M` Mechanical) |
| **Number** | A sequential file number or revision code |

> **Confirm in your BEP:** the exact **separator** and the full **code lists** are set by the
> Singapore BIM Guide and your project BEP — agree them at project kick-off. Note that the ISO
> 19650 convention in Section 1 uses a **hyphen** (`-`) separator, whereas this structure is
> commonly written with an **underscore** (`_`); use whichever your BEP specifies, consistently.

### 2.5 Model federation & cross-model consistency

CORENET X requires **joint submissions**, so the discipline models must federate cleanly. A
**federated model** links the discipline-specific models (architectural, structural, mechanical,
electrical, plumbing) into one coordinated environment — they are **linked, not merged into a
single file** — and it becomes the agencies' single source of truth (Good Practices Guidebook
§3.9). Two setup decisions underpin reliable federation and the cross-model referencing that
supports it:

**Common project reference point & coordinate system.** Agree one shared project reference point
and coordinate system **at project kick-off**, and align every discipline model to it. If the
reference point changes later, notify all BIM teams promptly — silent changes leave teams on
outdated coordinates and cause misaligned models.

**Storey / level naming, FFL and GUID consistency** — the naming requirement CORENET X stresses
most (Guidebook §3.10). Across all discipline models, these must be **consistent and uniquely
defined**:

- **Storey names** (e.g. `1st Storey`),
- **Finished Floor Level (FFL)** / storey height (the "Z" value), and
- the storey **GUID** (each storey keeps a unique, consistent GUID across models).

Storey names and FFL values must be **identical across all models** so the platform can stack,
federate, and run regulatory checks correctly; discrepancies cause translation misalignment and
approval delays. Establish a standardised storey-naming + FFL + GUID strategy at kick-off and
apply it uniformly across disciplines.

Example — the same storey name across disciplines, each model carrying its own consistent storey
GUID:

```
File A (Architecture):  "1st Storey"  - GUID: 1111aaaa-1111-...
File B (Structure):     "1st Storey"  - GUID: 2222bbbb-2222-...
File C (MEP):           "1st Storey"  - GUID: 3333cccc-3333-...
```

> Tip (Guidebook §3.9): keep IFC+SG exports lean — convert only the elements needed for
> regulatory review ("submit only what is needed") rather than exporting the entire native model.

### 2.6 Field codes

CORENET X / the Singapore BIM Guide do not publish a single fixed code list — the codes are
agreed in your **BEP**. In practice they reuse the same ISO 19650-style code families documented
in **Section 1.4** (Type, Role / Discipline, Level / Location, Volume), so cross-reference those
rather than redefining them. Representative examples:

- **Document Type:** `DR` Drawing, `RP` Report.
- **Role / discipline:** `A` Architecture, `S` Structural, `M` Mechanical.
- **Level:** `B1` basement 1, `01` level 01, `RF` roof.

> These are examples only — confirm the authoritative codes in your project BEP.

### 2.7 Example (quick-reference template)

```
PRJ_ABC_ZZ_01_DR_A_0001
```

| Segment | Field | Meaning |
|---------|-------|---------|
| `PRJ` | Project Code | Project identifier |
| `ABC` | Originator | Authoring firm |
| `ZZ` | Volume | Whole project (not split) |
| `01` | Level | Level 01 |
| `DR` | Document Type | Drawing |
| `A` | Role | Architecture |
| `0001` | Number | Sequential number |

### 2.8 Authoritative sources

Official CORENET X links (Good Practices Guidebook, Annex A):

- [CORENET X website](https://go.gov.sg/cx)
- [CORENET X Code of Practice (COP)](https://go.gov.sg/cxcodeofpractice) — submission requirements per agency at each gateway / milestone, including the required level of detail.
- [CORENET X Helpdesk](https://go.gov.sg/cxhelpdesk) · [Training courses](https://go.gov.sg/cxtrainingcourses) · [Training environment](https://go.gov.sg/cxtrainingenv) · [FAQ](https://go.gov.sg/cxfaq)

Related BIM references:

- **CORENET X Good Practices Guidebook** (BCA, First Edition, Dec 2025) — source for the §2.5 federation and storey / FFL / GUID guidance.
- [BCA — Essential Guide for BIM Execution Plan (BEP)](https://info.corenet.gov.sg/docs/default-source/bim-guides/essential/essential-guide-bep.pdf) — Section E: the QP confirms the File Naming Convention and Model Structure.
- **Singapore BIM Guide** (BCA) — the authoritative file-naming and model-structure reference.
- **IFC+SG Resource Kit** — technical templates and mapping files for building IFC+SG models (via the CORENET X website above).

---

## 3. MOHH (MOH Holdings) Naming Convention

> **Status: to be documented.**
> Scope: the MOH Holdings naming convention for (healthcare) construction projects.
> Content to be added in a later update.
