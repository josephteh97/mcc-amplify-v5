import React, { useState, useRef, useEffect } from 'react';

// v5: every storey is uploaded as a 5-PDF batch.
//   <stem>-00.pdf  overall plan
//   <stem>-01.pdf  upper-left  enlarged quadrant
//   <stem>-02.pdf  upper-right enlarged quadrant
//   <stem>-03.pdf  lower-left  enlarged quadrant
//   <stem>-04.pdf  lower-right enlarged quadrant
const REQUIRED_SUFFIXES = ['00', '01', '02', '03', '04'];
const FILENAME_RE = /^(.+)-(\d{2})\.pdf$/i;

function validateBatch(fileList) {
  if (fileList.length !== REQUIRED_SUFFIXES.length) {
    return { error: `Expected exactly 5 PDFs (one each for -00..-04), got ${fileList.length}.` };
  }
  const stems = new Set();
  const bySuffix = {};
  for (const f of fileList) {
    const m = f.name.match(FILENAME_RE);
    if (!m || !REQUIRED_SUFFIXES.includes(m[2])) {
      return { error: `${f.name} doesn't match the expected pattern <stem>-NN.pdf with NN in 00..04.` };
    }
    const [_, stem, suffix] = m;
    stems.add(stem);
    if (bySuffix[suffix]) {
      return { error: `Duplicate suffix -${suffix} between ${bySuffix[suffix].name} and ${f.name}.` };
    }
    bySuffix[suffix] = f;
  }
  if (stems.size !== 1) {
    return { error: `All 5 files must share the same storey stem; got ${[...stems].join(', ')}.` };
  }
  const missing = REQUIRED_SUFFIXES.filter((s) => !bySuffix[s]);
  if (missing.length) {
    return { error: `Missing suffix(es): ${missing.map((s) => `-${s}`).join(', ')}` };
  }
  return { stem: [...stems][0], bySuffix };
}

const UploadPanel = ({ onJobCreated, onProcessingComplete }) => {
  const [files, setFiles] = useState([]);            // array of 5 File objects (or fewer while building)
  const [storey, setStorey] = useState(null);
  const [status, setStatus] = useState('idle');      // idle | uploading | processing | completed | error
  const [progress, setProgress] = useState(0);
  const [error, setError] = useState(null);
  const fileInputRef = useRef(null);
  const pollIntervalRef = useRef(null);
  const wsRef = useRef(null);
  const wsOpenTimerRef = useRef(null);

  const clearOpenTimer = () => {
    if (wsOpenTimerRef.current) {
      clearTimeout(wsOpenTimerRef.current);
      wsOpenTimerRef.current = null;
    }
  };

  useEffect(() => {
    return () => {
      clearOpenTimer();
      if (wsRef.current) { wsRef.current.close(); wsRef.current = null; }
      if (pollIntervalRef.current) { clearInterval(pollIntervalRef.current); pollIntervalRef.current = null; }
    };
  }, []);

  const acceptFiles = (fileList) => {
    const arr = Array.from(fileList);
    const v = validateBatch(arr);
    if (v.error) {
      setError(v.error);
      setFiles(arr);
      setStorey(null);
      setStatus('idle');
      return;
    }
    setFiles(REQUIRED_SUFFIXES.map((s) => v.bySuffix[s]));
    setStorey(v.stem);
    setError(null);
    setStatus('idle');
  };

  const handleFileSelect = (e) => {
    if (e.target.files?.length) acceptFiles(e.target.files);
  };

  const handleDrop = (e) => {
    e.preventDefault();
    if (e.dataTransfer.files?.length) acceptFiles(e.dataTransfer.files);
  };

  const handleUpload = async () => {
    if (!storey || files.length !== 5) return;
    setStatus('uploading');
    setProgress(10);
    setError(null);
    try {
      const formData = new FormData();
      for (const f of files) formData.append('files', f);

      const uploadRes = await fetch('/api/upload', { method: 'POST', body: formData });
      if (!uploadRes.ok) {
        const detail = await uploadRes.text();
        throw new Error(`Upload failed: ${detail || uploadRes.status}`);
      }
      const { job_id } = await uploadRes.json();
      onJobCreated(job_id);

      setStatus('processing');
      setProgress(25);
      const processRes = await fetch(`/api/process/${job_id}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_name: storey }),
      });
      if (!processRes.ok) throw new Error('Failed to start processing pipeline.');
      startProgressTracking(job_id);
    } catch (err) {
      setError(err.message);
      setStatus('error');
    }
  };

  const startPollingFallback = (id) => {
    if (pollIntervalRef.current) clearInterval(pollIntervalRef.current);
    pollIntervalRef.current = setInterval(async () => {
      try {
        const res = await fetch(`/api/status/${id}`);
        if (!res.ok) return;
        const data = await res.json();
        if (data.progress) setProgress(data.progress);
        if (data.status === 'completed') {
          clearInterval(pollIntervalRef.current); pollIntervalRef.current = null;
          setStatus('completed');
          onProcessingComplete(id, data.result, storey);
        } else if (data.status === 'failed') {
          clearInterval(pollIntervalRef.current); pollIntervalRef.current = null;
          setStatus('error');
          setError(data.error || 'Pipeline processing failed.');
        }
      } catch { /* swallow polling errors */ }
    }, 5000);
  };

  const startProgressTracking = (jobId) => {
    if (wsRef.current) { wsRef.current.close(); wsRef.current = null; }
    if (pollIntervalRef.current) { clearInterval(pollIntervalRef.current); pollIntervalRef.current = null; }

    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${protocol}//${window.location.host}/ws/${jobId}`);
    wsRef.current = ws;

    clearOpenTimer();
    wsOpenTimerRef.current = setTimeout(() => {
      if (ws.readyState !== WebSocket.OPEN) startPollingFallback(jobId);
    }, 3000);

    ws.onopen = () => clearOpenTimer();
    ws.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);
        if (data.progress != null && data.progress >= 0) setProgress(data.progress);
        if (data.type === 'completed') {
          setProgress(100); setStatus('completed');
          onProcessingComplete(jobId, data.result, storey);
          clearOpenTimer(); ws.close(); wsRef.current = null;
        } else if (data.type === 'failed') {
          setStatus('error'); setError(data.message || 'Pipeline processing failed.');
          clearOpenTimer(); ws.close(); wsRef.current = null;
        }
      } catch { /* malformed message — ignore */ }
    };
    ws.onerror = () => { clearOpenTimer(); wsRef.current = null; startPollingFallback(jobId); };
    ws.onclose = () => {
      clearOpenTimer();
      if (wsRef.current === ws) { wsRef.current = null; startPollingFallback(jobId); }
    };
  };

  const isProcessing = status === 'uploading' || status === 'processing';
  const isReady = files.length === 5 && storey && !error;

  return (
    <div className="space-y-4">
      <div
        onClick={() => !isProcessing && fileInputRef.current?.click()}
        onDrop={handleDrop}
        onDragOver={(e) => e.preventDefault()}
        className={`relative border-2 border-dashed rounded-xl flex flex-col items-center justify-center py-10 text-center transition-all cursor-pointer
          ${isProcessing
            ? 'border-blue-200 bg-blue-50/40 cursor-default'
            : isReady
              ? 'border-indigo-400 bg-indigo-50'
              : 'border-blue-300 bg-slate-50 hover:border-blue-500 hover:bg-blue-50'
          }`}
      >
        <input
          ref={fileInputRef}
          type="file"
          accept=".pdf"
          multiple
          onChange={handleFileSelect}
          className="hidden"
          disabled={isProcessing}
        />
        {isReady ? (
          <>
            <span className="text-4xl mb-3">📄</span>
            <p className="font-semibold text-slate-700">Storey: {storey}</p>
            <ul className="text-xs text-slate-500 mt-2 space-y-0.5">
              {files.map((f) => (
                <li key={f.name}>· {f.name}  ({(f.size / 1024 / 1024).toFixed(2)} MB)</li>
              ))}
            </ul>
            {!isProcessing && <p className="text-xs text-blue-500 mt-2 font-medium">Click to change batch</p>}
          </>
        ) : (
          <>
            <span className="text-4xl mb-3 text-blue-300">⬆️</span>
            <p className="font-semibold text-slate-600">Drop the 5 storey PDFs here</p>
            <p className="text-sm text-slate-400 mt-1">
              <code>&lt;stem&gt;-00..04.pdf</code> · all sharing the same storey stem
            </p>
          </>
        )}
      </div>

      {error && (
        <div className="flex items-start gap-2 bg-red-50 border border-red-200 rounded-xl px-4 py-3">
          <span className="text-lg shrink-0">⚠️</span>
          <p className="text-sm text-red-600">{error}</p>
        </div>
      )}

      {isProcessing && (
        <div className="space-y-2">
          <div className="flex justify-between items-center">
            <span className="text-sm font-medium text-slate-600 flex items-center gap-2">
              <span className="inline-block w-3 h-3 bg-blue-500 rounded-full pulse-ring"></span>
              {status === 'uploading' ? 'Uploading…' : 'Running AI pipeline…'}
            </span>
            <span className="text-sm font-bold text-blue-600">{progress}%</span>
          </div>
          <div className="h-2.5 w-full bg-slate-100 rounded-full overflow-hidden">
            <div
              className="h-full bg-gradient-to-r from-blue-500 to-indigo-600 rounded-full transition-all duration-500"
              style={{ width: `${progress}%` }}
            />
          </div>
          <p className="text-xs text-slate-400 text-center">
            -00 pipeline + 4 enlarged-quadrant extractors · 60–180 seconds
          </p>
        </div>
      )}

      {isReady && status === 'idle' && (
        <button
          onClick={handleUpload}
          className="w-full py-3.5 bg-gradient-to-r from-blue-600 to-indigo-600 hover:from-blue-700 hover:to-indigo-700 text-white font-bold rounded-xl shadow-md hover:shadow-lg transition-all hover:scale-[1.02] active:scale-100 flex items-center justify-center gap-2"
        >
          🚀 Generate 3D BIM Model
        </button>
      )}
    </div>
  );
};

export default UploadPanel;
