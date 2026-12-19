import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { PRESETS, windowLabel, windowParams, windowValid } from "./timeWindow.js";

const SEL_KEY = "leadgen.selectedSources";
const KW_KEY = "leadgen.collectionKeywords";
const kwKey = (k) => k.replace(/\s+/g, " ").trim().toLowerCase();
const kwClean = (k) => k.replace(/"/g, " ").replace(/\s+/g, " ").trim();
const USES = {
  keywords: ["searches", "kw-search"],
  keyword_filter: ["filters only", "kw-filter"],
  built_in: ["built-in queries", "kw-builtin"],
};
const STATUS_TEXT = {
  ready: "ready",
  needs_credentials: "needs credentials",
  needs_setup: "needs setup",
  not_installed: "Agent-Reach not installed",
  unsupported: "not supported by installed Agent-Reach",
  blocked: "blocked by policy",
  error: "error",
};

function loadKeywords() {
  try {
    const v = JSON.parse(localStorage.getItem(KW_KEY));
    return Array.isArray(v) ? v : null;
  } catch {
    return null;
  }
}

function loadSelection() {
  try {
    return JSON.parse(localStorage.getItem(SEL_KEY));
  } catch {
    return null;
  }
}

// Source picker (from GET /api/lead-sources), time window and "Run collection".
export default function CollectPanel({ timeWindow, setTimeWindow, notify, onRunStarted, onRunConflict, runActive }) {
  const [catalog, setCatalog] = useState(null);
  const [selected, setSelected] = useState(() => loadSelection());
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState({});
  const boxRef = useRef(null);
  const [keywords, setKeywords] = useState(() => loadKeywords());
  const [kwInfo, setKwInfo] = useState(null); // {defaults, history, initial, max_keywords, max_length}
  const [plan, setPlan] = useState(null);

  const loadKeywordInfo = useCallback(async () => {
    try {
      const k = await api.collectionKeywords();
      setKwInfo(k);
      setKeywords((cur) => (cur === null ? k.initial || [] : cur)); // first visit: last run's or defaults
    } catch (e) {
      notify(`Could not load keywords: ${e.message}`, "error");
    }
  }, [notify]);

  useEffect(() => {
    loadKeywordInfo();
  }, [loadKeywordInfo]);

  useEffect(() => {
    if (keywords !== null) {
      try {
        localStorage.setItem(KW_KEY, JSON.stringify(keywords));
      } catch {}
    }
  }, [keywords]);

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
  const kws = keywords || [];

  // What each selected source will do with the keywords (no network call on the backend)
  const selKey = sel.join("|");
  const kwKeyStr = kws.join("|");
  useEffect(() => {
    if (!sel.length) return setPlan(null);
    let alive = true;
    const t = setTimeout(() => {
      api
        .keywordPlan(sel, kws)
        .then((p) => alive && setPlan(p))
        .catch(() => alive && setPlan(null));
    }, 250);
    return () => {
      alive = false;
      clearTimeout(t);
    };
  }, [selKey, kwKeyStr]);

  const start = async () => {
    if (!sel.length) return notify("Select at least one source", "error");
    if (!windowValid(timeWindow)) return notify("Choose a valid custom time range", "error");
    setBusy(true);
    try {
      const r = await api.runPipeline(sel, windowParams(timeWindow), kws);
      loadKeywordInfo(); // history now includes this run's keywords
      const notReady = Object.keys(r.not_ready || {});
      if (notReady.length) notify(`Not usable now and skipped: ${notReady.join(", ")}`, "error");
      onRunStarted?.(r.run_id); // live progress is shown by the run panel
    } catch (e) {
      notify(e.message, "error");
      if (/already running/i.test(e.message)) onRunConflict?.();
    } finally {
      setBusy(false);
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
        <button
          onClick={start}
          disabled={busy || runActive || !sel.length || !windowValid(timeWindow)}
          title={runActive ? "A collection or scoring run is in progress" : ""}
        >
          {busy ? "Starting…" : runActive ? "Run in progress…" : "Run collection"}
        </button>
      </div>

      <KeywordEditor
        keywords={kws}
        setKeywords={setKeywords}
        info={kwInfo}
        notify={notify}
        onForget={async (k) => {
          try {
            await api.forgetKeyword(k);
            loadKeywordInfo();
          } catch (e) {
            notify(e.message, "error");
          }
        }}
      />
      <KeywordPlan plan={plan} keywords={kws} />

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

    </section>
  );
}

// Keywords for the next collection: add (Enter, comma or the button), remove (×), edit (click a
// keyword), reuse from history, reset to the defaults. Validation mirrors the backend.
function KeywordEditor({ keywords, setKeywords, info, notify, onForget }) {
  const [draft, setDraft] = useState("");
  const [err, setErr] = useState("");
  const max = info?.max_keywords || 10;
  const maxLen = info?.max_length || 100;

  const add = (raw) => {
    const parts = raw.split(/[,\n]/).map(kwClean);
    let next = [...keywords];
    const problems = [];
    if (parts.every((p) => !p)) problems.push("Type a keyword first (empty keywords are not allowed)");
    for (const k of parts) {
      if (!k) continue;
      if (k.length < 2) problems.push(`"${k}" is too short`);
      else if (k.length > maxLen) problems.push(`"${k.slice(0, 20)}…" is longer than ${maxLen} characters`);
      else if (next.some((x) => kwKey(x) === kwKey(k))) problems.push(`"${k}" is already in the list`);
      else if (next.length >= max) problems.push(`At most ${max} keywords per run`);
      else next.push(k);
    }
    setKeywords(next);
    setErr(problems.join(" · "));
    if (next.length !== keywords.length) setDraft("");
  };
  const remove = (k) => setKeywords(keywords.filter((x) => x !== k));
  const edit = (k) => {
    remove(k);
    setDraft(k);
    setErr("");
  };
  const unused = (info?.history || []).filter((h) => !keywords.some((k) => kwKey(k) === kwKey(h.keyword)));
  const sameAsDefaults =
    info && keywords.length === info.defaults.length && keywords.every((k, i) => kwKey(k) === kwKey(info.defaults[i]));

  return (
    <div className="keywords">
      <div className="kw-row">
        <b className="small">Search keywords</b>
        <input
          value={draft}
          placeholder="e.g. react native app, Power BI dashboard — press Enter"
          aria-label="Add a search keyword"
          maxLength={maxLen * 4}
          onChange={(e) => {
            setDraft(e.target.value);
            setErr("");
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === ",") {
              e.preventDefault();
              add(draft);
            } else if (e.key === "Backspace" && !draft && keywords.length) {
              edit(keywords[keywords.length - 1]);
            }
          }}
        />
        <button className="ghost" onClick={() => add(draft)} disabled={keywords.length >= max}>
          Add
        </button>
        {info && !sameAsDefaults && (
          <button className="ghost tiny" onClick={() => (setKeywords(info.defaults), setErr(""))}
                  title={`Defaults: ${info.defaults.join(", ")}`}>
            Reset to defaults
          </button>
        )}
        {keywords.length > 0 && (
          <button className="ghost tiny" onClick={() => (setKeywords([]), setErr(""))}
                  title="No keywords: every source runs its built-in queries">
            Clear all
          </button>
        )}
      </div>
      {err && <div className="error small">{err}</div>}
      <div className="kw-chips" aria-label="Keywords for the next collection">
        {keywords.map((k) => (
          <span key={k} className="kw-chip">
            <button className="kw-text" title="Click to edit" onClick={() => edit(k)}>
              {k}
            </button>
            <button className="kw-x" aria-label={`Remove keyword ${k}`} title="Remove" onClick={() => remove(k)}>
              ×
            </button>
          </span>
        ))}
        <span className="muted small">
          {keywords.length
            ? `${keywords.length}/${max} keyword(s) will be used for the next collection`
            : "No keywords: every source uses its built-in search queries"}
        </span>
      </div>
      {unused.length > 0 && (
        <div className="kw-history small">
          <span className="muted">Recent:</span>
          {unused.slice(0, 12).map((h) => (
            <span key={h.keyword} className="kw-chip recent">
              <button className="kw-text" title={`Used ${h.uses}× — click to add`} onClick={() => add(h.keyword)}>
                + {h.keyword}
              </button>
              <button className="kw-x" aria-label={`Forget keyword ${h.keyword}`} title="Remove from history"
                      onClick={() => onForget(h.keyword)}>
                ×
              </button>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function KeywordPlan({ plan, keywords }) {
  if (!plan?.sources?.length) return null;
  const limited = plan.sources.filter((s) => s.uses !== "keywords" || s.limitation);
  return (
    <details className="kw-plan">
      <summary className="small">
        How the selected sources use {keywords.length ? "these keywords" : "their built-in queries"}
        {keywords.length > 0 && limited.length > 0 && (
          <span className="error"> · {limited.length} source(s) with limitations</span>
        )}
      </summary>
      <table className="mini">
        <tbody>
          {plan.sources.map((s) => {
            const [txt, cls] = USES[s.uses] || [s.uses, ""];
            return (
              <tr key={s.source}>
                <td>
                  <b>{s.label}</b>
                </td>
                <td>
                  <span className={`kw-mode ${cls}`}>{txt}</span>
                </td>
                <td className="small">
                  {s.how}
                  {s.limitation && <div className="error">⚠ {s.limitation}</div>}
                  {s.queries?.length > 0 && (
                    <ul className="kw-queries">
                      {s.queries.map((q, i) => (
                        <li key={i}>
                          <code>{q}</code>
                        </li>
                      ))}
                    </ul>
                  )}
                  {s.filter && <div>Keeps posts containing: {s.filter.join(", ")}</div>}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </details>
  );
}

export function RunStatus({ run }) {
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
      {run.keywords && <> · {run.keywords.length ? `keywords: ${run.keywords.join(", ")}` : "built-in queries"}</>}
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
