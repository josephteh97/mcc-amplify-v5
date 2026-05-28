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
| 2 | **CORENET X — Regulatory IFC-SG schema (IFC4)** | Singapore BCA regulatory submission data standard | To be documented |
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

> **Status: to be documented.**
> Scope: the Singapore BCA CORENET X regulatory-submission data standard and its IFC-SG
> schema (based on IFC4). Content to be added in a later update.

---

## 3. MOHH (MOH Holdings) Naming Convention

> **Status: to be documented.**
> Scope: the MOH Holdings naming convention for (healthcare) construction projects.
> Content to be added in a later update.
