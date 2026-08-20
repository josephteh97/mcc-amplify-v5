import { useMemo, useRef, useState, useEffect } from 'react';

// Locate an element and jump to it — highlight its mesh, centre the camera, and
// open the EditPanel — instead of hunting for it by eye. Accepts two kinds of id:
//
//  • Recipe index — the "#N" the Needs-Review list and review banner show
//    (Column #217 → "column 217"). This is the element's position in its recipe
//    array, which is also its mesh index (column_217).
//  • Revit ElementId — the number that appears in Revit warnings (e.g. 210445).
//    The add-in stamps each built element's ElementId back onto the recipe as
//    `revit_id` (see revit_client._stamp_revit_ids), so pasting a warning id
//    resolves to its element. Only present after a build with the ID-stamping
//    add-in; older jobs / an un-rebuilt add-in carry no revit_id and fall back
//    to index search.

// mesh  — the glTF mesh prefix AND the `type` arg focusElement expects.
// key   — the recipe array key to validate the index against.
const TYPES = [
  { key: 'columns',            mesh: 'column',             label: 'Column', aliases: ['column', 'col', 'c'] },
  { key: 'walls',              mesh: 'wall',               label: 'Wall',   aliases: ['wall', 'w'] },
  { key: 'structural_framing', mesh: 'structural_framing', label: 'Beam',   aliases: ['beam', 'framing', 'sf', 'b'] },
  { key: 'slabs',              mesh: 'slab',               label: 'Slab',   aliases: ['slab', 's'] },
  { key: 'doors',              mesh: 'door',               label: 'Door',   aliases: ['door', 'd'] },
  { key: 'windows',            mesh: 'window',             label: 'Window', aliases: ['window', 'win'] },
];

// Longest aliases first so "col" wins over "c" on "column".
const ALIAS_LOOKUP = TYPES
  .flatMap(t => t.aliases.map(a => [a, t]))
  .sort((a, b) => b[0].length - a[0].length);

// Split a query into an optional type token and an index. Accepts
// "column 42", "col42", "wall_17", "w-3", or a bare "42".
function parseQuery(raw) {
  const q = raw.trim().toLowerCase();
  const m = q.match(/^([a-z_]*)[\s_-]*(\d+)$/);
  if (!m) return null;
  return { token: m[1], index: parseInt(m[2], 10) };
}

const ElementSearch = ({ recipe, onFind }) => {
  const [q, setQ] = useState('');
  const inputRef = useRef(null);

  // Types that actually have elements in this model, in TYPES order.
  const present = useMemo(
    () => TYPES.filter(t => (recipe?.[t.key]?.length ?? 0) > 0),
    [recipe],
  );

  // revit_id → { type, index }, built once per recipe. Empty until a build with
  // the ID-stamping add-in has run. Lets a pasted Revit warning id resolve to
  // its element regardless of type.
  const revitIdIndex = useMemo(() => {
    const map = new Map();
    if (!recipe) return map;
    for (const t of TYPES) {
      (recipe[t.key] || []).forEach((el, index) => {
        const rid = el?.revit_id;
        if (typeof rid === 'number' && rid >= 0) map.set(rid, { type: t, index });
      });
    }
    return map;
  }, [recipe]);

  // "/" focuses the box (unless the user is already typing somewhere).
  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
      const tag = (e.target?.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || e.target?.isContentEditable) return;
      e.preventDefault();
      inputRef.current?.focus();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  // Resolve the current query to a concrete { type, index, revitId? } or an
  // error string, without firing anything — drives both the live hint and submit.
  const resolved = useMemo(() => {
    if (!q.trim()) return null;
    const parsed = parseQuery(q);
    if (!parsed) return { error: 'Type a type + number, e.g. "wall 17"' };

    let type = null;
    if (parsed.token) {
      // Exact alias first (so "w" → wall, not window), then a partial prefix
      // ("col" → column via "column".startsWith("col")). Deliberately NOT
      // token.startsWith(alias), which would let "corridor"/"stair" match the
      // single-letter aliases c/s and hide the "Unknown type" error.
      const hit = ALIAS_LOOKUP.find(([a]) => a === parsed.token)
               ?? ALIAS_LOOKUP.find(([a]) => a.startsWith(parsed.token));
      if (!hit) return { error: `Unknown type "${parsed.token}"` };
      type = hit[1];
    }

    // Try the number as a Revit ElementId first (that's what warning ids are).
    // If a type token was given, honour it — only match a revit_id of that type.
    const ridHit = revitIdIndex.get(parsed.index);
    if (ridHit && (!type || ridHit.type === type)) {
      return { type: ridHit.type, index: ridHit.index, revitId: parsed.index };
    }

    // Otherwise treat the number as a recipe index.
    if (!type) {
      type = present[0];              // bare number → first present type (columns)
      if (!type) return { error: 'No elements loaded' };
    }
    const count = recipe?.[type.key]?.length ?? 0;
    if (count === 0) return { error: `No ${type.label.toLowerCase()}s in this model` };
    if (parsed.index >= count) {
      // A number past the array is almost certainly a Revit ElementId, not an
      // index — tailor the message to whether this model carries revit_ids.
      const looksLikeRevitId = parsed.index > count;
      if (looksLikeRevitId && revitIdIndex.size > 0) {
        return { error: `Revit id ${parsed.index} not found in this model` };
      }
      if (looksLikeRevitId && revitIdIndex.size === 0) {
        return { error: `No Revit ids on this model — rebuild the add-in to search warning ids. (Index 0–${count - 1})` };
      }
      return { error: `${type.label} #${parsed.index} out of range (0–${count - 1})` };
    }
    return { type, index: parsed.index };
  }, [q, recipe, present, revitIdIndex]);

  const submit = () => {
    if (!resolved || resolved.error) return;
    onFind(resolved.type.mesh, resolved.index);
  };

  if (!recipe) return null;

  const err = resolved?.error;
  const ok = resolved && !err;

  return (
    <div className="w-[320px]">
      <div className={`flex items-center gap-2 bg-slate-900/85 backdrop-blur-sm border rounded-xl px-3 py-1.5 shadow-lg transition-colors ${
        err ? 'border-red-700/60' : ok ? 'border-emerald-700/60' : 'border-slate-700'
      }`}>
        <span className="text-slate-500 text-xs shrink-0">🔍</span>
        <input
          ref={inputRef}
          value={q}
          onChange={e => setQ(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') submit(); if (e.key === 'Escape') setQ(''); }}
          placeholder='Find element — "column 42" or Revit id 210445'
          className="flex-1 bg-transparent text-xs text-slate-200 placeholder-slate-500 focus:outline-none"
        />
        <button
          onClick={submit}
          disabled={!ok}
          className="text-[11px] font-semibold text-slate-300 disabled:opacity-30 enabled:hover:text-white shrink-0"
          title="Locate (Enter)"
        >
          Go →
        </button>
      </div>
      <div className="px-3 mt-1 text-[10px] leading-tight">
        {err ? (
          <span className="text-red-300">{err}</span>
        ) : ok ? (
          <span className="text-emerald-300">
            Locate {resolved.type.label} #{resolved.index}
            {resolved.revitId != null && (
              <span className="text-slate-500"> · Revit id {resolved.revitId}</span>
            )}
          </span>
        ) : (
          <span className="text-slate-500">
            “#N” from Needs Review, or a Revit warning id · press <span className="font-mono text-slate-400">/</span> to search
          </span>
        )}
      </div>
    </div>
  );
};

export default ElementSearch;
