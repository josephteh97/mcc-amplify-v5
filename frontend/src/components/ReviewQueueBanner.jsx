import { useState } from 'react';

// Top-of-viewport banner that lists every column the v5 pipeline flagged
// for human review. Clicking a row centres the viewer on that column,
// highlights its mesh, and opens the EditPanel. Persistent across
// selections; the reviewer collapses it via the chevron when the list is
// in the way.

// Row colour mirrors the glTF column colour, which is now driven by
// `placement_confidence` bucket (see scoring.placement_bucket) rather
// than by flag precedence — so each row reads as red / yellow / grey
// matching exactly what the operator sees in the viewer.
const ROW_STYLE = {
  red: {
    pill: 'bg-red-900/40 text-red-200',
    hover: 'hover:bg-red-900/30',
    text: 'text-red-100',
    idx: 'text-red-300',
    hint: 'text-red-300/70',
  },
  yellow: {
    pill: 'bg-amber-900/40 text-amber-200',
    hover: 'hover:bg-amber-900/30',
    text: 'text-amber-100',
    idx: 'text-amber-300',
    hint: 'text-amber-300/70',
  },
  grey: {
    pill: 'bg-zinc-800/60 text-zinc-200',
    hover: 'hover:bg-zinc-800/40',
    text: 'text-zinc-100',
    idx: 'text-zinc-300',
    hint: 'text-zinc-300/70',
  },
};

const Row = ({ col, onFocus }) => {
  const style = ROW_STYLE[col.severity] || ROW_STYLE.red;
  const go = col.grid_offset;
  const ps = col.pair_split;
  const hint = ps
    ? `pair · ${ps.axis === 'x' ? 'V' : 'H'}${ps.shared_line ?? '?'}`
    : go
      ? `near V${go.x_line} · H-${go.y_line}`
      : null;
  const pc = col.placement_confidence;
  return (
    <li>
      <button
        onClick={() => onFocus(col.index)}
        className={`w-full text-left px-4 py-2 transition flex items-center gap-2 text-[11px] ${style.hover} ${style.text}`}
      >
        <span className={`font-mono w-12 shrink-0 ${style.idx}`}>
          #{col.index}
        </span>
        {col.type_mark && (
          <span className={`font-mono px-1.5 py-0.5 rounded ${style.pill}`}>
            {col.type_mark}
          </span>
        )}
        {pc != null && (
          <span className={`font-mono ${style.hint}`} title="placement confidence (0..1)">
            {pc.toFixed(2)}
          </span>
        )}
        {hint && (
          <span className={`ml-auto font-mono ${style.hint}`}>
            {hint}
          </span>
        )}
      </button>
    </li>
  );
};

const ReviewQueueBanner = ({ columns, isRebuilding, onSend, onFocus }) => {
  const [collapsed, setCollapsed] = useState(false);
  const nRed    = columns.filter(c => c.severity === 'red').length;
  const nYellow = columns.filter(c => c.severity === 'yellow').length;
  return (
    <div className="absolute top-3 left-1/2 -translate-x-1/2 z-10 w-[420px] max-w-[80vw]">
      <div className="bg-red-950/80 backdrop-blur-sm border border-red-700/60 rounded-xl shadow-lg overflow-hidden">
        <div className="flex items-center gap-3 px-4 py-2">
          <span className="w-2 h-2 rounded-full bg-red-400 animate-pulse" />
          <span className="text-xs text-red-100 flex-1">
            <span className="font-semibold">{columns.length}</span>{' '}
            column{columns.length > 1 ? 's' : ''} need review
            {(nRed > 0 || nYellow > 0) && (
              <span className="text-red-300/80"> ({nRed} urgent · {nYellow} soft)</span>
            )}
          </span>
          <button
            onClick={onSend}
            disabled={isRebuilding}
            className="bg-red-600 hover:bg-red-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-[11px] font-semibold px-3 py-1 rounded-md transition"
          >
            {isRebuilding ? '⟳ Sending…' : 'Send to Revit'}
          </button>
          <button
            onClick={() => setCollapsed(c => !c)}
            aria-label={collapsed ? 'Show review list' : 'Hide review list'}
            className="w-6 h-6 flex items-center justify-center rounded text-red-200 hover:bg-red-900/40 transition"
          >
            {collapsed ? '▾' : '▴'}
          </button>
        </div>
        {!collapsed && (
          <ul className="max-h-56 overflow-y-auto divide-y divide-red-900/40 border-t border-red-800/50">
            {columns.map(col => (
              <Row key={col.index} col={col} onFocus={onFocus} />
            ))}
          </ul>
        )}
      </div>
    </div>
  );
};

export default ReviewQueueBanner;
