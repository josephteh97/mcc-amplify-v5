// Mirror backend/services/geometry_generator.py flag constants.
// Keep these in sync if a backend constant is renamed.
export const FLAG_REVIEW_REQUIRED  = 'review_required';
export const FLAG_OVERALL_LABELLED = 'overall_labelled';
export const FLAG_DIM_FALLBACK     = 'dim_fallback';

export const hasFlag = (el, name) => (el?.flags || []).includes(name);

// Severity bucket assigned per row in the review-queue banner. Derived
// frontend-only (no backend mirror) — review_required wins over
// dim_fallback when a column carries both, matching the glTF colour
// precedence (red over yellow).
export const SEVERITY_REVIEW = 'review';
export const SEVERITY_DIM    = 'dim';
