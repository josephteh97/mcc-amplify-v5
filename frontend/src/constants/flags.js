// Mirror backend/services/columns/flags.py FLAG_* constants.
// Keep these in sync if a backend constant is renamed.
export const FLAG_REVIEW_REQUIRED  = 'review_required';
export const FLAG_OVERALL_LABELLED = 'overall_labelled';
export const FLAG_DIM_FALLBACK     = 'dim_fallback';

export const hasFlag = (el, name) => (el?.flags || []).includes(name);

// Mirror backend/services/columns/scoring.py PC_BUCKET_* thresholds + names.
// Bucket names are the cross-language contract; rename here = rename
// scoring.py in the same diff.
export const PC_BUCKET_RED_MAX    = 0.80;
export const PC_BUCKET_YELLOW_MAX = 0.98;

export const PC_BUCKET_RED    = 'red';
export const PC_BUCKET_YELLOW = 'yellow';
export const PC_BUCKET_GREY   = 'grey';

export const placementBucket = (pc) => {
  if (pc == null)                return PC_BUCKET_GREY;
  if (pc < PC_BUCKET_RED_MAX)    return PC_BUCKET_RED;
  if (pc < PC_BUCKET_YELLOW_MAX) return PC_BUCKET_YELLOW;
  return PC_BUCKET_GREY;
};

// Two-decimal display string for the score; null on non-finite input so
// callers can skip the chip cleanly. Used by EditPanel + ReviewQueueBanner.
export const formatPc = (pc) =>
  Number.isFinite(pc) ? pc.toFixed(2) : null;
