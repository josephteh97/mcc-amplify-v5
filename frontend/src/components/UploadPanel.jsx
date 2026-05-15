import React, { useState, useRef, useEffect } from 'react';

// v5 storey batch: -00 overall plan is required, any number of
// -NN enlarged pages (N >= 1) optional. Enlarged pages are dimension
// fallbacks; the overall plan already covers anything fully labelled.
const OVERALL_SUFFIX = '00';
const FILENAME_RE = /^(.+)-(\d{2})\.pdf$/i;

function validateBatch(fileList) {
  if (!fileList.length) {
    return { error: 'No PDFs selected.' };
  }
  const stems = new Set();
  const bySuffix = {};
  for (const f of fileList) {
    const m = f.name.match(FILENAME_RE);
    if (!m) {
      return { error: `${f.name} doesn't match the expected pattern <stem>-NN.pdf.` };
    }
    const [, stem, suffix] = m;
    stems.add(stem);
    if (bySuffix[suffix]) {
      return { error: `Duplicate suffix -${suffix} between ${bySuffix[suffix].name} and ${f.name}.` };
    }
    bySuffix[suffix] = f;
  }
  if (stems.size !== 1) {
    return { error: `All files must share the same storey stem; got ${[...stems].join(', ')}.` };
  }
  if (!bySuffix[OVERALL_SUFFIX]) {
    return { error: `Missing the overall plan -${OVERALL_SUFFIX}.pdf — it's the only required file.` };
  }
  return { stem: [...stems][0], bySuffix };
}

function orderBatch(bySuffix) {
  return Object.keys(bySuffix).sort().map((s) => bySuffix[s]);
}

const UploadPanel = ({ onJobCreated, onProcessingComplete }) => {
  const [files, setFiles] = useState([]);            // -00 + any -NN enlarged pages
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
    setFiles(orderBatch(v.bySuffix));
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
    if (!storey || !files.length) return;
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
  const isReady = files.length > 0 && storey && !error;
  const enlargedCount = Math.max(files.length - 1, 0);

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
            <p className="font-semibold text-slate-700">
              Storey: {storey} · {enlargedCount} enlarged page{enlargedCount === 1 ? '' : 's'}
            </p>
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
            <p className="font-semibold text-slate-600">Drop the storey PDFs here</p>
            <p className="text-sm text-slate-400 mt-1">
              <code>&lt;stem&gt;-00.pdf</code> (required) plus any <code>-NN</code> enlarged pages, same stem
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
            -00 pipeline + {enlargedCount} enlarged-page extractor{enlargedCount === 1 ? '' : 's'} · 60–180 seconds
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
