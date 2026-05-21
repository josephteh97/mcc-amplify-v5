// Mirror backend/services/columns/flags.py FLAG_* constants.
// Keep these in sync if a backend constant is renamed.
export const FLAG_REVIEW_REQUIRED  = 'review_required';
export const FLAG_OVERALL_LABELLED = 'overall_labelled';
export const FLAG_DIM_FALLBACK     = 'dim_fallback';

export const hasFlag = (el, name) => (el?.flags || []).includes(name);

// Mirror backend/services/columns/scoring.py PC_BUCKET_* thresholds.
// The viewer + review banner colour columns by placement_confidence
// bucket; missing/null score is treated as a clean 1.0 (grey).
export const PC_BUCKET_RED_MAX    = 0.80;
export const PC_BUCKET_YELLOW_MAX = 0.98;

export const placementBucket = (pc) => {
  if (pc == null) return 'grey';
  if (pc < PC_BUCKET_RED_MAX)    return 'red';
  if (pc < PC_BUCKET_YELLOW_MAX) return 'yellow';
  return 'grey';
};
