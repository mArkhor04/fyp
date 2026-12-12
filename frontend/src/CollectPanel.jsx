import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { PRESETS, windowLabel, windowParams, windowValid } from "./timeWindow.js";

const SEL_KEY = "leadgen.selectedSources";
const STATUS_TEXT = {
  ready: "ready",
  needs_credentials: "needs credentials",
  needs_setup: "needs setup",
  not_installed: "Agent-Reach not installed",
  unsupported: "not supported by installed Agent-Reach",
  blocked: "blocked by policy",
  error: "error",
};

function loadSelection() {
  try {
    return JSON.parse(localStorage.getItem(SEL_KEY));
  } catch {
    return null;
  }
}

// Source picker (from GET /api/lead-sources), time window and "Run collection".
export default function CollectPanel({ timeWindow, setTimeWindow, notify, onRunFinished }) {
  const [catalog, setCatalog] = useState(null);
  const [selected, setSelected] = useState(() => loadSelection());
  const [open, setOpen] = useState(false);
  const [run, setRun] = useState(null);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState({});
  const poll = useRef(null);
  const boxRef = useRef(null);

  const loadCatalog = useCallback(
    async (refresh = false) => {
      try {
        const c = await api.leadSources(refresh);
        setCatalog(c);
        // first visit: the backend's defaults; later: the saved choice, minus sources that vanished
        setSelected((cur) => {
          const ids = new Set(c.sources.map((s) => s.id));
          if (cur === null) return c.sources.filter((s) => s.default_selected && s.selectable).map((s) => s.id);
          return cur.filter((id) => ids.has(id));
        });
      } catch (e) {
        notify(`Could not load lead sources: ${e.message}`, "error");
      }
    },
    [notify]
  );

  useEffect(() => {
    loadCatalog();
    return () => clearInterval(poll.current);
  }, [loadCatalog]);

  useEffect(() => {
    if (selected !== null) {
      try {
        localStorage.setItem(SEL_KEY, JSON.stringify(selected));
      } catch {}
    }
  }, [selected]);

  useEffect(() => {
    const close = (e) => boxRef.current && !boxRef.current.contains(e.target) && setOpen(false);
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);

  const sources = catalog?.sources || [];
  const sel = selected || [];
  const toggle = (id) => setSelected((s) => (s.includes(id) ? s.filter((x) => x !== id) : [...s, id]));
  const selectAll = () => setSelected(sources.filter((s) => s.selectable).map((s) => s.id));
  const clearAll = () => setSelected([]);
  const byId = Object.fromEntries(sources.map((s) => [s.id, s]));
  const notReady = sel.filter((id) => byId[id] && !byId[id].selectable);

  const start = async () => {
    if (!sel.length) return notify("Select at least one source", "error");
    if (!windowValid(timeWindow)) return notify("Choose a valid custom time range", "error");
    setBusy(true);
    try {
      const r = await api.runPipeline(sel, windowParams(timeWindow));
      setRun({ _id: r.run_id, status: "running", stage: "queued", window_label: r.window });
      clearInterval(poll.current);
      poll.current = setInterval(async () => {
        try {
          const d = await api.run(r.run_id);
          setRun(d);
          if (d.status !== "running") {
            clearInterval(poll.current);
            setBusy(false);
            const t = d.collect_totals || {};
            notify(
              d.status === "failed"
                ? `Run failed: ${d.error}`
                : `Run finished: ${t.fetched || 0} posts fetched, ${t.inserted || 0} new leads` +
                    (d.score_error ? " — Groq analysis did not run (see panel)" : ""),
              d.status === "completed" ? "info" : "error"
            );
            onRunFinished?.();
          }
        } catch (e) {
          clearInterval(poll.current);
          setBusy(false);
          notify(`Lost track of the run: ${e.message}`, "error");
        }
      }, 2500);
    } catch (e) {
      setBusy(false);
      notify(e.message, "error");
    }
  };

  const testOne = async (id) => {
    setTesting((t) => ({ ...t, [id]: "testing…" }));
    try {
      const r = await api.testSource(id, windowParams(timeWindow));
      setTesting((t) => ({
        ...t,
        [id]: r.ok
          ? `${r.items.length} result(s), ${r.accepted} inside the window (${r.elapsed_ms} ms)` +
            (r.items.length ? ` · dates: ${[...new Set(r.items.map((i) => i.recency))].join(", ")}` : "")
          : `error: ${r.error}`,
      }));
    } catch (e) {
      setTesting((t) => ({ ...t, [id]: `error: ${e.message}` }));
    }
  };

  return (
    <section className="collect">
      <div className="collect-row">
        <div className="dropdown" ref={boxRef}>
          <button className="ghost" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
            Sources ({sel.length} selected) ▾
          </button>
          {open && (
            <div className="dropdown-menu">
              <div className="dropdown-actions">
                <button className="ghost" onClick={selectAll}>Select all</button>
                <button className="ghost" onClick={clearAll}>Clear all</button>
                <button className="ghost" onClick={() => loadCatalog(true)} title="Re-check Agent-Reach">
                  ↻ Re-check
                </button>
              </div>
              {catalog && !catalog.agent_reach.installed && (
                <p className="error">Agent-Reach is not installed in the backend environment.</p>
              )}
              {sources.map((s) => (
                <div key={s.id} className={`src-item ${s.selectable ? "" : "disabled"}`}>
                  <label>
                    <input
                      type="checkbox"
                      checked={sel.includes(s.id)}
                      disabled={!s.selectable && !sel.includes(s.id)}
                      onChange={() => toggle(s.id)}
                    />
                    <span>
                      <b>{s.label}</b>{" "}
                      <span className={`st ${s.status}`}>{STATUS_TEXT[s.status] || s.status}</span>
                      {s.provider === "agent_reach" && <span className="arbadge">Agent-Reach</span>}
                      <div className="muted small">
                        {s.description || s.access}
                        {s.problems?.length > 0 && <div className="error">{s.problems.join("; ")}</div>}
                        {s.dates && <div>Dates: {s.dates}</div>}
                      </div>
                    </span>
                  </label>
                  {s.selectable && (
                    <button className="ghost tiny" onClick={() => testOne(s.id)}>Test</button>
                  )}
                  {testing[s.id] && <div className="muted small test-out">{testing[s.id]}</div>}
                </div>
              ))}
              {catalog?.other_agent_reach_channels?.length > 0 && (
                <details>
                  <summary className="muted small">Other Agent-Reach channels (not used for leads)</summary>
                  {catalog.other_agent_reach_channels.map((c) => (
                    <div key={c.channel} className="muted small">
                      <b>{c.channel}</b> — {c.status.replace("_", " ")}: {c.why}
                    </div>
                  ))}
                </details>
              )}
            </div>
          )}
        </div>

        <select
          value={timeWindow.preset}
          onChange={(e) => setTimeWindow({ ...timeWindow, preset: e.target.value })}
          title="Only posts PUBLISHED in this window are collected and shown"
        >
          {PRESETS.map(([k, l]) => (
            <option key={k} value={k}>{l}</option>
          ))}
        </select>
        {timeWindow.preset === "custom" && (
          <>
            <input
              type="datetime-local"
              value={timeWindow.start}
              onChange={(e) => setTimeWindow({ ...timeWindow, start: e.target.value })}
              aria-label="From"
            />
            <input
              type="datetime-local"
              value={timeWindow.end}
              onChange={(e) => setTimeWindow({ ...timeWindow, end: e.target.value })}
              aria-label="To (empty = now)"
              title="Empty = now"
            />
          </>
        )}
        <button onClick={start} disabled={busy || !sel.length || !windowValid(timeWindow)}>
          {busy ? "Running…" : "Run collection"}
        </button>
      </div>

      <div className="muted small selected-line">
        {sel.length ? (
          <>Selected: {sel.map((id) => byId[id]?.label || id).join(", ")}</>
        ) : (
          <>No source selected.</>
        )}{" "}
        · Window: {windowLabel(timeWindow)}
        {notReady.length > 0 && (
          <span className="error"> · not usable now: {notReady.map((id) => byId[id]?.label || id).join(", ")}</span>
        )}
      </div>

      {run && <RunStatus run={run} />}
    </section>
  );
}

function RunStatus({ run }) {
  const t = run.collect_totals || {};
  const s = run.score_totals || {};
  const srcs = run.collect?.sources || {};
  const rejected = (t.stale || 0) + (t.future_dated || 0) + (t.undated || 0);
  const dups = (t.dup_same_item || 0) + (t.dup_exact || 0) + (t.dup_near || 0) + (t.dup_url || 0);
  return (
    <div className={`runbox ${run.status}`}>
      <b>
        {run.status === "running" ? <span className="spinner" /> : null}
        {run.status === "running" ? `Running — ${run.stage}` : run.status.replaceAll("_", " ")}
      </b>{" "}
      · {run.window_label}
      {run.collect_totals && (
        <div>
          Fetched {t.fetched || 0} · new leads {t.inserted || 0} · rejected by recency {rejected} (no trusted
          date {t.undated || 0}) · duplicates {dups}
        </div>
      )}
      {run.score_totals && (
        <div>
          Groq: {s.llm || 0} analysed in {s.groq_requests || 0} request(s) · {s.cache_hits || 0} from cache ·{" "}
          {s.prefiltered || 0} rejected by rules before Groq · {s.qualified || 0} qualified, {s.uncertain || 0}{" "}
          uncertain{s.deferred ? ` · ${s.deferred} deferred (Groq paused)` : ""}
        </div>
      )}
      {run.score_error && <div className="error">Groq analysis did not run: {run.score_error}</div>}
      {run.error && <div className="error">{run.error}</div>}
      {Object.entries(run.source_errors || {}).map(([k, v]) => (
        <div key={k} className="error small">
          {k}: {v}
        </div>
      ))}
      {Object.keys(srcs).length > 0 && (
        <details>
          <summary className="small">Per source</summary>
          <table className="mini">
            <tbody>
              {Object.entries(srcs).map(([k, v]) => (
                <tr key={k}>
                  <td>{k}</td>
                  <td>fetched {v.fetched}</td>
                  <td>new {v.inserted}</td>
                  <td>too old {v.stale}</td>
                  <td>no trusted date {v.undated}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      )}
    </div>
  );
}
