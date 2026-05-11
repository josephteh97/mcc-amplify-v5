// Mirror backend/services/geometry_generator.py FLAG_REVIEW_REQUIRED.
// Keep this in sync if the backend constant is renamed.
export const FLAG_REVIEW_REQUIRED = 'review_required';

export const hasFlag = (el, name) => (el?.flags || []).includes(name);
