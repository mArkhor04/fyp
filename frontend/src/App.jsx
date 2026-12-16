import { useCallback, useEffect, useState } from "react";
import { api } from "./api.js";
import Overview from "./Overview.jsx";
import LeadReview from "./LeadReview.jsx";
import Sources from "./Sources.jsx";
import Publishing from "./Publishing.jsx";
import CollectPanel from "./CollectPanel.jsx";
import GroqPanel from "./GroqPanel.jsx";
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

  const run = async (fn, label) => {
    try {
      await fn();
      notify(`${label} started — refresh in a minute`);
    } catch (e) {
      notify(`${label}: ${e.message}`, "error");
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
          <button onClick={() => run(() => api.score(false), "Scoring")}>Score new</button>
          <a className="btn ghost" href={api.exportUrl}>Export labels</a>
          <a className="btn ghost" href={api.leadsExportUrl(windowValid(timeWindow) ? windowParams(timeWindow) : {})}>
            Export leads
          </a>
        </div>
      </header>
      <main>
        {tab === "review" && (
          <>
            <CollectPanel
              timeWindow={timeWindow}
              setTimeWindow={setTimeWindow}
              notify={notify}
              onRunFinished={() => setReloadKey((k) => k + 1)}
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
