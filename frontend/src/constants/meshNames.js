// Mirror of the geom_name format emitted by backend/services/exporters/
// gltf_exporter.py: `scene.add_geometry(m, geom_name=f"{type}_{idx}")`.
// Keep these in sync if the exporter renames its meshes.

// door/window are emitted as separate arrays by the exporter (not a single
// "opening" stream), so both prefixes are accepted distinctly here.
export const ELEMENT_NAME_RE = /^(column|structural_framing|core_wall|wall|slab|staircase|lift|opening|door|window)_(\d+)$/;

export const meshName = (type, index) => `${type}_${index}`;
export const columnMeshName = (index) => meshName('column', index);
