import { useState, useRef, useEffect } from 'react';

/**
 * Gemini-powered correction chat. Type a plain-language fix
 * ("delete column 12", "wall 3 is a beam", "make column 5 600x600"); it POSTs
 * to /api/jobs/{id}/correct via applyCorrection, where the free-tier Gemini
 * engine turns the note into recipe edits, the glTF rebuilds, and the model
 * reloads. (In a Claude Code session the operator can drive the same endpoint
 * with explicit actions — this chat is the standalone, no-operator path.)
 */
export default function CorrectionChat({ jobId, modelReady, applyCorrection }) {
  const [messages, setMessages] = useState([]);   // {role:'user'|'agent', text}
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const endRef = useRef(null);

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth' }); }, [messages]);

  const push = (role, text) => setMessages(m => [...m, { role, text }]);

  const send = async () => {
    const text = input.trim();
    if (!text || busy) return;
    if (!jobId || !modelReady) {
      push('agent', 'Load and process a drawing first, then tell me what to fix.');
      return;
    }
    push('user', text);
    setInput('');
    setBusy(true);
    try {
      const data = await applyCorrection({ instruction: text });
      if (data.status === 'noop') {
        push('agent', 'No change inferred — try naming the element, e.g. "delete column 12".');
      } else {
        push('agent', '✓ ' + ((data.applied || []).join('; ') || 'done') + ' — model updated.');
      }
    } catch (err) {
      const msg = String(err.message || err);
      const friendly = /GOOGLE_API_KEY|engine unavailable|google-genai/i.test(msg)
        ? 'The Gemini engine needs a free GOOGLE_API_KEY in backend/.env — or use the ✏️ pen tool, or correct it with me in a Claude Code session.'
        : msg.slice(0, 300);
      push('agent', '⚠ ' + friendly);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="flex h-full flex-col">
      <div className="flex-1 overflow-auto space-y-2 p-1 text-sm">
        {messages.length === 0 && (
          <p className="p-2 text-xs leading-relaxed text-slate-500">
            Tell me what's wrong with the detection and I'll fix it — e.g.
            <span className="text-slate-300"> "delete column 12"</span>,
            <span className="text-slate-300"> "wall 3 is a beam"</span>,
            <span className="text-slate-300"> "make column 5 600×600"</span>.
            Uses free Gemini; the model reloads on each fix.
          </p>
        )}
        {messages.map((m, i) => (
          <div key={i} className={m.role === 'user' ? 'text-right' : ''}>
            <span className={`inline-block max-w-[90%] rounded-lg px-3 py-1.5 text-left ${
              m.role === 'user' ? 'bg-blue-600 text-white' : 'bg-slate-800 text-slate-200'}`}>
              {m.text}
            </span>
          </div>
        ))}
        <div ref={endRef} />
      </div>
      <div className="mt-2 flex gap-1 border-t border-slate-800 pt-2">
        <input
          value={input}
          onChange={e => setInput(e.target.value)}
          onKeyDown={e => e.key === 'Enter' && send()}
          disabled={busy}
          placeholder={busy ? 'Working…' : 'Describe the fix…'}
          className="flex-1 rounded bg-slate-800 px-2 py-1.5 text-sm text-slate-100 outline-none placeholder:text-slate-500"
        />
        <button
          onClick={send}
          disabled={busy}
          className="rounded bg-blue-600 px-3 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
        >
          Send
        </button>
      </div>
    </div>
  );
}
