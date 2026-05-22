import React, { useState, useEffect } from 'react';
import {
  PC_BUCKET_GREY, PC_BUCKET_RED, PC_BUCKET_YELLOW,
  formatPc, placementBucket,
} from '../constants/flags';

// Tailwind classes per bucket — same palette family as the review-banner
// row pill so the EditPanel chip and the queue row read as the same colour.
const PC_CHIP_STYLE = {
  [PC_BUCKET_RED]:    'bg-red-900/40 text-red-200',
  [PC_BUCKET_YELLOW]: 'bg-amber-900/40 text-amber-200',
  [PC_BUCKET_GREY]:   'bg-zinc-800/60 text-zinc-300',
};

// Editable fields per element type
const FIELD_DEFS = {
  wall: [
    { key: 'thickness',    label: 'Thickness (mm)', type: 'number' },
    { key: 'height',       label: 'Height (mm)',    type: 'number' },
    { key: 'material',     label: 'Material',       type: 'text'   },
    { key: 'is_structural',label: 'Structural',     type: 'bool'   },
  ],
  column: [
    { key: 'width',    label: 'Width (mm)',  type: 'number' },
    { key: 'depth',    label: 'Depth (mm)',  type: 'number' },
    { key: 'height',   label: 'Height (mm)', type: 'number' },
    { key: 'shape',    label: 'Shape',       type: 'select', options: ['rectangular', 'circular'] },
    { key: 'material', label: 'Material',    type: 'text'   },
  ],
  door: [
    { key: 'width',     label: 'Width (mm)',  type: 'number' },
    { key: 'height',    label: 'Height (mm)', type: 'number' },
    { key: 'type_name', label: 'Type',        type: 'text'   },
  ],
  window: [
    { key: 'width',     label: 'Width (mm)',  type: 'number' },
    { key: 'height',    label: 'Height (mm)', type: 'number' },
    { key: 'type_name', label: 'Type',        type: 'text'   },
  ],
  floor: [
    { key: 'thickness', label: 'Thickness (mm)', type: 'number' },
  ],
  ceiling: [
    { key: 'thickness', label: 'Thickness (mm)', type: 'number' },
  ],
};

// One labelled signed-mm input for the "Position vs. grid" section.
const OffsetInput = ({ axis, lineName, value, onChange }) => {
  const axisLabel = axis === 'V' ? 'V-line' : 'H-line';
  const signHint  = axis === 'V' ? '+E / −W' : '+N / −S';
  return (
    <div>
      <label className="block text-[10px] font-semibold text-slate-400 uppercase tracking-widest mb-1">
        Offset from {axisLabel}{' '}
        <span className="text-red-300 font-mono">{lineName}</span> (mm, {signHint})
      </label>
      <input
        type="number"
        value={value ?? ''}
        onChange={e => onChange(e.target.value)}
        step="1"
        className="w-full bg-slate-800 border border-slate-700 text-slate-200 text-xs rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-indigo-500"
      />
    </div>
  );
};

const TYPE_LABELS = {
  wall:    'Wall',
  column:  'Column',
  door:    'Door',
  window:  'Window',
  floor:   'Floor Slab',
  ceiling: 'Ceiling Slab',
};

const EditPanel = ({
  element,
  elementType,
  elementIndex,
  elementDefaults,
  isPatching,
  isRebuilding,
  onApply,
  onDelete,
  onClose,
  onSendToRevit,
}) => {
  const [fields, setFields] = useState({});
  const [gridOffset, setGridOffset] = useState(null);
  const [pairSplit, setPairSplit] = useState(null);
  const [halfSnap,  setHalfSnap]  = useState(null);

  // Reset local form state whenever a different element is selected
  useEffect(() => {
    if (!element) return;
    const initial = {};
    (FIELD_DEFS[elementType] || []).forEach(({ key }) => {
      initial[key] = element[key] ?? '';
    });
    setFields(initial);
    setGridOffset(element.grid_offset ? { ...element.grid_offset } : null);
    // Display the per-half offset (distance from the shared grid line to
    // this half's face) rather than the backend's full `gap_mm`. The
    // PATCH handler only repositions the clicked half, so this number is
    // what the reviewer actually measures on the drawing.
    setPairSplit(element.pair_split
      ? { ...element.pair_split, gap_mm: element.pair_split.gap_mm / 2 }
      : null);
    setHalfSnap(element.half_snap   ? { ...element.half_snap   } : null);
  }, [element, elementType, elementIndex]);

  const handleChange = (key, value) => {
    setFields(prev => ({ ...prev, [key]: value }));
  };

  const handleOffsetChange = (key, value) => {
    setGridOffset(prev => ({ ...prev, [key]: value }));
  };

  const handlePairGapChange = (value) => {
    setPairSplit(prev => ({ ...prev, gap_mm: value }));
  };

  const handleHalfGapChange = (value) => {
    setHalfSnap(prev => ({ ...prev, gap_mm: value }));
  };

  const handleApply = () => {
    const changes = {};
    (FIELD_DEFS[elementType] || []).forEach(({ key, type }) => {
      const raw = fields[key];
      if (type === 'number') {
        const n = parseFloat(raw);
        if (!isNaN(n)) changes[key] = n;
      } else if (type === 'bool') {
        changes[key] = Boolean(raw);
      } else {
        if (raw !== undefined && raw !== '') changes[key] = raw;
      }
    });
    if (gridOffset) {
      const xOff = parseFloat(gridOffset.x_offset_mm);
      const yOff = parseFloat(gridOffset.y_offset_mm);
      if (!isNaN(xOff) && !isNaN(yOff)) {
        changes.grid_offset = {
          x_line:      gridOffset.x_line,
          x_offset_mm: xOff,
          y_line:      gridOffset.y_line,
          y_offset_mm: yOff,
        };
      }
    }
    if (pairSplit) {
      const gap = parseFloat(pairSplit.gap_mm);
      if (!isNaN(gap) && gap >= 0) {
        // Field shows per-half offset; backend expects the full split
        // value (column_pair_policy.gap_mm). Double on the way out so
        // the recipe semantics stay unchanged.
        changes.pair_split = { ...pairSplit, gap_mm: gap * 2 };
      }
    }
    if (halfSnap) {
      const gap = parseFloat(halfSnap.gap_mm);
      if (!isNaN(gap) && gap >= 0) {
        changes.half_snap = { ...halfSnap, gap_mm: gap };
      }
    }
    onApply(changes);
  };

  if (!element) return null;

  const defs = FIELD_DEFS[elementType] || [];
  const typeLabel = TYPE_LABELS[elementType] || elementType;

  return (
    <div className="bg-slate-900 border border-slate-700 rounded-2xl shadow-2xl overflow-hidden">

      {/* Header */}
      <div className="flex items-center justify-between px-4 py-3 bg-slate-800 border-b border-slate-700">
        <div>
          <p className="text-[10px] font-semibold text-indigo-400 uppercase tracking-widest">
            Edit Element
          </p>
          <p className="text-sm font-bold text-white mt-0.5">
            {typeLabel} <span className="text-slate-400 font-normal text-xs">#{elementIndex}</span>
          </p>
        </div>
        <button
          onClick={onClose}
          className="w-7 h-7 flex items-center justify-center rounded-lg text-slate-400 hover:text-white hover:bg-slate-700 text-sm transition-colors"
          title="Close"
        >
          ✕
        </button>
      </div>

      {/* pc chip colour mirrors the glTF mesh so EditPanel + viewer give
          the reviewer the same urgency cue. */}
      {element.id !== undefined && (() => {
        const pcDisplay = elementType === 'column'
          ? formatPc(element.placement_confidence)
          : null;
        return (
          <div className="px-4 pt-3 flex items-center flex-wrap gap-1.5">
            <span className="inline-block bg-slate-800 text-slate-400 text-[9px] font-mono px-2 py-0.5 rounded">
              id: {element.id}
            </span>
            {element.type_mark && (
              <span className="inline-block bg-indigo-900/50 text-indigo-300 text-[9px] font-mono px-2 py-0.5 rounded">
                {element.type_mark}
              </span>
            )}
            {pcDisplay && (
              <span
                className={`inline-block text-[9px] font-mono px-2 py-0.5 rounded ${PC_CHIP_STYLE[placementBucket(element.placement_confidence)]}`}
                title="placement confidence (0..1)"
              >
                pc: {pcDisplay}
              </span>
            )}
          </div>
        );
      })()}

      {/* Low-confidence warning */}
      {element.confidence !== undefined && element.confidence < 0.6 && (
        <div className="mx-4 mt-3 flex items-center gap-1.5 bg-amber-900/30 border border-amber-700/50 rounded-lg px-2.5 py-1.5">
          <span className="text-amber-400 text-xs shrink-0">⚠</span>
          <span className="text-[10px] text-amber-300">
            Low confidence ({(element.confidence * 100).toFixed(0)}%) — verify this detection
          </span>
        </div>
      )}

      {/* Fields */}
      <div className="px-4 py-3 space-y-3">
        {defs.map(({ key, label, type, options }) => (
          <div key={key}>
            <label className="block text-[10px] font-semibold text-slate-400 uppercase tracking-widest mb-1">
              {label}
            </label>

            {type === 'select' ? (
              <select
                value={fields[key] ?? ''}
                onChange={e => handleChange(key, e.target.value)}
                className="w-full bg-slate-800 border border-slate-700 text-slate-200 text-xs rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-indigo-500"
              >
                {(options || []).map(o => (
                  <option key={o} value={o}>{o}</option>
                ))}
              </select>
            ) : type === 'bool' ? (
              <label className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(fields[key])}
                  onChange={e => handleChange(key, e.target.checked)}
                  className="w-4 h-4 accent-indigo-500"
                />
                <span className="text-xs text-slate-300">Yes</span>
              </label>
            ) : (
              <input
                type={type === 'number' ? 'number' : 'text'}
                value={fields[key] ?? ''}
                onChange={e => handleChange(key, e.target.value)}
                step={type === 'number' ? '1' : undefined}
                className="w-full bg-slate-800 border border-slate-700 text-slate-200 text-xs rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-indigo-500"
              />
            )}

            {/* Firm default hint — shown when historical data differs from current value */}
            {elementDefaults?.[key] !== undefined &&
             String(elementDefaults[key]) !== String(fields[key]) && (
              <div className="flex items-center justify-between mt-1">
                <span className="text-[9px] text-indigo-400">
                  Firm default: <span className="font-mono">{String(elementDefaults[key])}</span>
                </span>
                <button
                  type="button"
                  onClick={() => handleChange(key, elementDefaults[key])}
                  className="text-[9px] text-indigo-400 underline hover:text-indigo-300 transition-colors"
                >
                  use
                </button>
              </div>
            )}
          </div>
        ))}
      </div>

      {/* Grid-relative position — shown for off-grid columns flagged for
          review. Reviewer types signed offsets (mm) from the auto-picked
          nearest V/H grid lines; backend converts back to absolute mm. */}
      {gridOffset && (
        <div className="mx-4 mb-3 p-3 bg-red-950/30 border border-red-800/40 rounded-lg space-y-3">
          <div className="text-[10px] font-semibold text-red-300 uppercase tracking-widest">
            Position vs. grid
          </div>
          <OffsetInput
            axis="V"
            lineName={gridOffset.x_line}
            value={gridOffset.x_offset_mm}
            onChange={v => handleOffsetChange('x_offset_mm', v)}
          />
          <OffsetInput
            axis="H"
            lineName={gridOffset.y_line}
            value={gridOffset.y_offset_mm}
            onChange={v => handleOffsetChange('y_offset_mm', v)}
          />
        </div>
      )}

      {/* Pair-split gap — full pair on a shared V/H grid line. The user
          types the per-half offset (the distance from the shared grid
          line to this half's face — i.e. what they measure on the
          drawing). Submit doubles it so the recipe's `pair_split.gap_mm`
          still carries the full split value the backend expects. */}
      {pairSplit && (
        <div className="mx-4 mb-3 p-3 bg-red-950/30 border border-red-800/40 rounded-lg space-y-2">
          <div className="text-[10px] font-semibold text-red-300 uppercase tracking-widest">
            Column pair · shared {pairSplit.axis === 'x' ? 'V-line' : 'H-line'}{' '}
            <span className="font-mono">{pairSplit.shared_line ?? '?'}</span>
          </div>
          <div>
            <label className="block text-[10px] font-semibold text-slate-400 uppercase tracking-widest mb-1">
              Gap (mm) — distance from the shared grid line to this half
            </label>
            <input
              type="number"
              value={pairSplit.gap_mm ?? ''}
              onChange={e => handlePairGapChange(e.target.value)}
              step="1"
              min="0"
              className="w-full bg-slate-800 border border-slate-700 text-slate-200 text-xs rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-indigo-500"
            />
          </div>
        </div>
      )}

      {/* One-half snap gap — gap between the column face and its anchor
          (grid line for on-grid, joint dashline for off-grid). Backend
          re-derives Location from the persisted snap anchors. */}
      {halfSnap && (
        <div className="mx-4 mb-3 p-3 bg-amber-950/30 border border-amber-800/40 rounded-lg space-y-2">
          <div className="text-[10px] font-semibold text-amber-300 uppercase tracking-widest">
            One-half · {halfSnap.kind === 'on_grid' ? 'on-grid (face → grid line)' : 'off-grid (face → joint line)'}
          </div>
          <div>
            <label className="block text-[10px] font-semibold text-slate-400 uppercase tracking-widest mb-1">
              Gap (mm) — between column face and {halfSnap.kind === 'on_grid' ? 'grid line' : 'joint dashline'}
            </label>
            <input
              type="number"
              value={halfSnap.gap_mm ?? ''}
              onChange={e => handleHalfGapChange(e.target.value)}
              step="1"
              min="0"
              className="w-full bg-slate-800 border border-slate-700 text-slate-200 text-xs rounded-lg px-3 py-2 focus:outline-none focus:ring-2 focus:ring-indigo-500"
            />
          </div>
        </div>
      )}

      {/* Action buttons */}
      <div className="px-4 pb-4 space-y-2 border-t border-slate-800 pt-3">
        <button
          onClick={handleApply}
          disabled={isPatching || isRebuilding}
          className="w-full py-2 bg-indigo-600 hover:bg-indigo-500 disabled:opacity-40 text-white text-xs font-bold rounded-lg transition-colors"
        >
          {isPatching ? '⟳ Applying…' : 'Apply Changes'}
        </button>

        <button
          onClick={onSendToRevit}
          disabled={isPatching || isRebuilding}
          className="w-full py-2 bg-emerald-700 hover:bg-emerald-600 disabled:opacity-40 text-white text-xs font-bold rounded-lg transition-colors"
        >
          {isRebuilding ? '⟳ Sending to Revit…' : 'Send to Revit'}
        </button>

        <button
          onClick={onDelete}
          disabled={isPatching || isRebuilding}
          className="w-full py-2 bg-transparent border border-red-800 hover:bg-red-900/30 disabled:opacity-40 text-red-400 text-xs font-semibold rounded-lg transition-colors"
        >
          Delete Element
        </button>
      </div>
    </div>
  );
};

export default EditPanel;
