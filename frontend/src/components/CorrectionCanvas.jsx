import { useRef, useEffect, useState, useCallback } from 'react';

/**
 * Pen-annotation correction overlay.
 *
 * Shows the source floor plan; the user draws on wrong/missing detections with
 * a pen and types a short note ("delete this", "this is a beam"). On apply, the
 * marked-up plan image + note are POSTed to /api/jobs/{id}/correct, where the
 * VLM interprets the marks into recipe edits, the glTF rebuilds, and the viewer
 * reloads (via the applyCorrection action from useModelSession).
 */
const COLORS = ['#e11d48', '#2563eb', '#16a34a', '#f59e0b'];

export default function CorrectionCanvas({ jobId, applyCorrection, onClose }) {
  const canvasRef = useRef(null);
  const imgRef = useRef(null);
  const strokesRef = useRef([]);        // committed strokes (for undo/redraw)
  const drawingRef = useRef(null);      // in-progress stroke
  const [color, setColor] = useState(COLORS[0]);
  const [width, setWidth] = useState(5);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState('');
  const [ready, setReady] = useState(false);

  const redraw = useCallback(() => {
    const c = canvasRef.current;
    if (!c || !imgRef.current) return;
    const ctx = c.getContext('2d');
    ctx.clearRect(0, 0, c.width, c.height);
    ctx.drawImage(imgRef.current, 0, 0, c.width, c.height);
    for (const s of strokesRef.current) {
      ctx.strokeStyle = s.color;
      ctx.lineWidth = s.width;
      ctx.lineCap = 'round';
      ctx.lineJoin = 'round';
      ctx.beginPath();
      s.points.forEach((p, i) => (i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y)));
      ctx.stroke();
    }
  }, []);

  useEffect(() => {
    const img = new Image();
    img.crossOrigin = 'anonymous';
    img.onload = () => {
      imgRef.current = img;
      const maxW = 1100;
      const scale = Math.min(1, maxW / img.naturalWidth);
      const c = canvasRef.current;
      c.width = Math.round(img.naturalWidth * scale);
      c.height = Math.round(img.naturalHeight * scale);
      setReady(true);
      redraw();
    };
    img.onerror = () => setStatus('Could not load the plan image for this job.');
    img.src = `/api/download/render-source/${jobId}?t=${Date.now()}`;
  }, [jobId, redraw]);

  const toCanvas = (e) => {
    const c = canvasRef.current;
    const r = c.getBoundingClientRect();
    return { x: (e.clientX - r.left) * (c.width / r.width),
             y: (e.clientY - r.top) * (c.height / r.height) };
  };

  const onDown = (e) => {
    if (busy) return;
    e.preventDefault();
    e.currentTarget.setPointerCapture?.(e.pointerId);
    drawingRef.current = { points: [toCanvas(e)], color, width };
  };
  const onMove = (e) => {
    const d = drawingRef.current;
    if (!d) return;
    const p = toCanvas(e);
    const prev = d.points[d.points.length - 1];
    d.points.push(p);
    const ctx = canvasRef.current.getContext('2d');
    ctx.strokeStyle = d.color;
    ctx.lineWidth = d.width;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.beginPath();
    ctx.moveTo(prev.x, prev.y);
    ctx.lineTo(p.x, p.y);
    ctx.stroke();
  };
  const onUp = () => {
    if (drawingRef.current && drawingRef.current.points.length > 1) {
      strokesRef.current.push(drawingRef.current);
    }
    drawingRef.current = null;
  };

  const undo = () => { strokesRef.current.pop(); redraw(); };
  const clear = () => { strokesRef.current = []; redraw(); };

  const apply = async () => {
    if (!strokesRef.current.length && !note.trim()) {
      setStatus('Draw on the plan and/or type a note first.');
      return;
    }
    setBusy(true);
    setStatus('Interpreting your annotation…');
    try {
      const annotation = canvasRef.current.toDataURL('image/png');
      const data = await applyCorrection({ instruction: note.trim(), annotation });
      if (data.status === 'noop') {
        setStatus('No change inferred — mark the element more clearly or add a note.');
      } else {
        setStatus(`✓ ${(data.applied || []).join('; ') || 'Applied'} — model updated.`);
        clear();
        setNote('');
      }
    } catch (err) {
      setStatus(`Failed: ${String(err.message || err).slice(0, 300)}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div className="flex max-h-full w-full max-w-5xl flex-col rounded-lg bg-white shadow-xl">
        <div className="flex items-center justify-between border-b px-4 py-2">
          <h2 className="text-sm font-semibold text-gray-800">
            ✏️ Fix on plan — draw on a wrong detection and describe the fix
          </h2>
          <button onClick={onClose} className="rounded px-2 py-1 text-gray-500 hover:bg-gray-100">✕</button>
        </div>

        <div className="flex flex-wrap items-center gap-2 border-b bg-gray-50 px-4 py-2 text-xs">
          <span className="text-gray-500">Pen:</span>
          {COLORS.map(c => (
            <button key={c} onClick={() => setColor(c)}
              className={`h-5 w-5 rounded-full border-2 ${color === c ? 'border-gray-800' : 'border-transparent'}`}
              style={{ background: c }} aria-label={`color ${c}`} />
          ))}
          <input type="range" min="2" max="14" value={width}
            onChange={e => setWidth(Number(e.target.value))} className="mx-1 w-24" />
          <button onClick={undo} className="rounded border px-2 py-1 hover:bg-gray-100">Undo</button>
          <button onClick={clear} className="rounded border px-2 py-1 hover:bg-gray-100">Clear</button>
        </div>

        <div className="flex-1 overflow-auto bg-gray-100 p-3">
          {!ready && <div className="p-8 text-center text-sm text-gray-500">Loading plan…</div>}
          <canvas
            ref={canvasRef}
            onPointerDown={onDown}
            onPointerMove={onMove}
            onPointerUp={onUp}
            onPointerLeave={onUp}
            className="mx-auto block touch-none rounded border bg-white shadow-sm"
            style={{ maxWidth: '100%', cursor: 'crosshair' }}
          />
        </div>

        <div className="border-t px-4 py-3">
          <div className="flex gap-2">
            <input
              value={note}
              onChange={e => setNote(e.target.value)}
              onKeyDown={e => e.key === 'Enter' && !busy && apply()}
              placeholder='e.g. "delete the circled column" or "this wall is a beam"'
              className="flex-1 rounded border px-3 py-2 text-sm"
              disabled={busy}
            />
            <button
              onClick={apply}
              disabled={busy}
              className="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            >
              {busy ? 'Applying…' : 'Apply fix'}
            </button>
          </div>
          {status && <p className="mt-2 text-xs text-gray-600">{status}</p>}
        </div>
      </div>
    </div>
  );
}
