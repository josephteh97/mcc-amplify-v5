import { useState } from 'react';

// Top-of-viewport banner that lists every column the on/off-grid policy
// flagged for human review. Clicking a row centres the viewer on that
// column and opens the EditPanel. Persistent across selections; the
// reviewer collapses it via the chevron when the list is in the way.

const Row = ({ col, onFocus }) => {
  const go = col.grid_offset;
  const ps = col.pair_split;
  const hint = ps
    ? `pair · ${ps.axis === 'x' ? 'V' : 'H'}${ps.shared_line ?? '?'}`
    : go
      ? `near V${go.x_line} · H-${go.y_line}`
      : null;
  return (
    <li>
      <button
        onClick={() => onFocus(col.index)}
        className="w-full text-left px-4 py-2 hover:bg-red-900/30 transition flex items-center gap-2 text-[11px] text-red-100"
      >
        <span className="font-mono text-red-300 w-12 shrink-0">
          #{col.index}
        </span>
        {col.type_mark && (
          <span className="font-mono bg-red-900/40 text-red-200 px-1.5 py-0.5 rounded">
            {col.type_mark}
          </span>
        )}
        {hint && (
          <span className="ml-auto text-red-300/70 font-mono">
            {hint}
          </span>
        )}
      </button>
    </li>
  );
};

const ReviewQueueBanner = ({ columns, isRebuilding, onSend, onFocus }) => {
  const [collapsed, setCollapsed] = useState(false);
  return (
    <div className="absolute top-3 left-1/2 -translate-x-1/2 z-10 w-[420px] max-w-[80vw]">
      <div className="bg-red-950/80 backdrop-blur-sm border border-red-700/60 rounded-xl shadow-lg overflow-hidden">
        <div className="flex items-center gap-3 px-4 py-2">
          <span className="w-2 h-2 rounded-full bg-red-400 animate-pulse" />
          <span className="text-xs text-red-100 flex-1">
            <span className="font-semibold">{columns.length}</span>{' '}
            off-grid column{columns.length > 1 ? 's' : ''} need review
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
