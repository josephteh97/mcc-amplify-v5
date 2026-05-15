// Mirror backend/services/geometry_generator.py flag constants.
// Keep these in sync if a backend constant is renamed.
export const FLAG_REVIEW_REQUIRED  = 'review_required';
export const FLAG_OVERALL_LABELLED = 'overall_labelled';
export const FLAG_DIM_FALLBACK     = 'dim_fallback';

export const hasFlag = (el, name) => (el?.flags || []).includes(name);
