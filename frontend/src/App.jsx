import { useCallback, useEffect, useState } from "react";
import { api } from "./api.js";
import Overview from "./Overview.jsx";
import LeadReview from "./LeadReview.jsx";
import Sources from "./Sources.jsx";
import Publishing from "./Publishing.jsx";
import CollectPanel from "./CollectPanel.jsx";
import GroqPanel from "./GroqPanel.jsx";
import RunProgress from "./RunProgress.jsx";
import { loadWindow, saveWindow, windowParams, windowValid } from "./timeWindow.js";

const TABS = [
  ["review", "Lead review"],
  ["overview", "Overview"],
  ["groq", "Groq usage"],
  ["publishing", "Publishing"],
  ["sources", "Sources & compliance"],
];

export default function App() {
  const [tab, setTab] = useState("review");
  const [reviewer, setReviewer] = useState(() => localStorage.getItem("reviewer") || "");
  const [toast, setToast] = useState(null);
  const [timeWindow, setTimeWindowState] = useState(loadWindow);
  const [reloadKey, setReloadKey] = useState(0);
  const [runId, setRunId] = useState(null); // the collection/scoring run being shown
  const [runActive, setRunActive] = useState(false);
  const setTimeWindow = (w) => {
    setTimeWindowState(w);
    saveWindow(w);
  };

  useEffect(() => {
    try {
      localStorage.setItem("reviewer", reviewer);
    } catch {}
  }, [reviewer]);

  const notify = useCallback((msg, kind = "info") => {
    setToast({ msg, kind });
    setTimeout(() => setToast(null), 3500);
  }, []);

  // Re-attach to a run that is still going (page reload, second tab)
  const attachActive = useCallback(async () => {
    try {
      const a = await api.activeRun();
      if (a.active && a.run) {
        setRunId(a.run.id);
        setRunActive(true);
      }
    } catch {}
  }, []);

  useEffect(() => {
    attachActive();
  }, [attachActive]);

  const startRun = (id) => {
    setRunId(id);
    setRunActive(true);
  };

  const scoreNew = async () => {
    try {
      const r = await api.score(false);
      startRun(r.run_id);
    } catch (e) {
      notify(`Scoring: ${e.message}`, "error");
      if (/already running/i.test(e.message)) attachActive();
    }
  };

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="dot" /> Lead Discovery <small>FYDP · v0.5</small>
        </div>
        <nav>
          {TABS.map(([k, l]) => (
            <button key={k} className={tab === k ? "tab active" : "tab"} onClick={() => setTab(k)}>
              {l}
            </button>
          ))}
        </nav>
        <div className="actions">
          <input
            className="reviewer"
            placeholder="Your name (reviewer)"
            value={reviewer}
            onChange={(e) => setReviewer(e.target.value)}
          />
          <button onClick={scoreNew} disabled={runActive} title={runActive ? "A run is in progress" : "Score leads that have no score yet"}>
            {runActive ? "Run in progress…" : "Score new"}
          </button>
          <a className="btn ghost" href={api.exportUrl}>Export labels</a>
          <a className="btn ghost" href={api.leadsExportUrl(windowValid(timeWindow) ? windowParams(timeWindow) : {})}>
            Export leads
          </a>
        </div>
      </header>
      <main>
        {runId && (
          <RunProgress
            runId={runId}
            notify={notify}
            onFinished={() => {
              setRunActive(false);
              setReloadKey((k) => k + 1);
            }}
            onClose={() => setRunId(null)}
          />
        )}
        {tab === "review" && (
          <>
            <CollectPanel
              timeWindow={timeWindow}
              setTimeWindow={setTimeWindow}
              notify={notify}
              onRunStarted={startRun}
              onRunConflict={attachActive}
              runActive={runActive}
            />
            <LeadReview reviewer={reviewer} notify={notify} timeWindow={timeWindow} reloadKey={reloadKey} />
          </>
        )}
        {tab === "groq" && <GroqPanel notify={notify} />}
        {tab === "overview" && <Overview />}
        {tab === "publishing" && <Publishing notify={notify} />}
        {tab === "sources" && <Sources notify={notify} />}
      </main>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}
    </div>
  );
}
