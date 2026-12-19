import { useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { RunStatus } from "./CollectPanel.jsx";

const STAGE_LABEL = {
  queued: "Waiting to start",
  init: "Initializing collection",
  sources: "Loading sources",
  keywords: "Preparing keyword searches",
  agent_reach: "Connecting to Agent-Reach",
  collecting: "Collecting posts",
  processing: "Normalizing and de-duplicating",
  heuristic: "Heuristic scoring and filtering",
  collected: "Collection finished",
  score_init: "Initializing scoring",
  score_fetch: "Retrieving leads",
  score_prepare: "Preparing posts",
  score_filter: "Heuristic gate and cache check",
  gemini: "Gemini buyer filter",
  score_groq: "Groq analysis",
  score_results: "Saving Groq results",
  score_done: "Scoring finished",
  done: "Done",
};

const fmtTime = (s) => new Date(s).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

// Live view of ONE run (collection pipeline or scoring). Everything shown comes from the
// backend: events recorded by the code doing the work, and its progress counters.
export default function RunProgress({ runId, onFinished, onClose, notify }) {
  const [run, setRun] = useState(null);
  const [events, setEvents] = useState([]);
  const [error, setError] = useState(null);
  const lastSeq = useRef(0);
  const logRef = useRef(null);
  const finished = useRef(false);

  useEffect(() => {
    lastSeq.current = 0;
    finished.current = false;
    setEvents([]);
    setRun(null);
    setError(null);
    let alive = true;
    let timer;
    const tick = async () => {
      try {
        const d = await api.run(runId, lastSeq.current);
        if (!alive) return;
        const fresh = (d.events || []).filter((e) => e.seq > lastSeq.current);
        if (fresh.length) {
          lastSeq.current = Math.max(...fresh.map((e) => e.seq));
          setEvents((ev) => [...ev, ...fresh]);
        }
        setRun(d);
        setError(null);
        if (d.status === "running") {
          timer = setTimeout(tick, 1000);
        } else if (!finished.current) {
          finished.current = true;
          onFinished?.(d);
        }
      } catch (e) {
        if (!alive) return;
        setError(`Lost contact with the backend: ${e.message} — retrying…`);
        timer = setTimeout(tick, 3000);
      }
    };
    tick();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [runId]);

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [events.length]);

  if (!run) return <section className="runprogress"><span className="spinner" /> Connecting to run…</section>;

  const running = run.status === "running";
  const p = run.progress || {};
  const stage = p.stage || run.stage || "queued";
  const hasTotal = typeof p.total === "number" && p.total > 0;
  const pct = hasTotal ? Math.min(100, Math.round(((p.current || 0) / p.total) * 100)) : null;
  const unit = stage.startsWith("score") ? "posts" : "sources";
  const kind = run.kind === "score_job" ? "Scoring new leads" : "Lead collection";
  const errors = events.filter((e) => e.level === "error");

  return (
    <section className={`runprogress ${run.status}`}>
      <div className="rp-head">
        <b>
          {running && <span className="spinner" />}
          {kind} — {running ? STAGE_LABEL[stage] || stage : run.status.replaceAll("_", " ")}
        </b>
        {run.window_label && <span className="muted small"> · {run.window_label}</span>}
        {run.kind === "pipeline" && (
          <span className="muted small">
            {" "}
            · {run.keywords?.length ? `keywords: ${run.keywords.join(", ")}` : "built-in queries"}
          </span>
        )}
        {!running && (
          <button className="ghost tiny" onClick={onClose} title="Hide this panel">
            Close
          </button>
        )}
      </div>
      <div className={`rp-bar ${hasTotal ? "" : "indeterminate"}`} aria-label="progress">
        <div style={{ width: hasTotal ? `${running ? pct : 100}%` : undefined }} />
      </div>
      <div className="muted small rp-pos">
        {hasTotal && (
          <>
            {p.current || 0} / {p.total} {unit}
            {pct !== null && ` (${pct}%)`}
          </>
        )}
        {running && stage === "collecting" && p.source && (
          <> · now: <b>{p.source_label || p.source}</b>{typeof p.items_fetched === "number" && ` — ${p.items_fetched} post(s) received so far`}</>
        )}
        {running && !hasTotal && " working…"}
      </div>
      {error && <div className="error small">{error}</div>}
      <ol className="rp-log" ref={logRef}>
        {events.map((e) => (
          <li key={e.seq} className={e.level}>
            <span className="muted">{fmtTime(e.at)}</span> {e.message}
          </li>
        ))}
      </ol>
      {!running && errors.length > 0 && (
        <div className="error small">{errors.length} problem(s) during this run — see the messages above.</div>
      )}
      {!running && run.kind === "pipeline" && <RunStatus run={run} />}
    </section>
  );
}
