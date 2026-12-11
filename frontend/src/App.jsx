import { useEffect, useState } from "react";
import { api } from "./api.js";
import Overview from "./Overview.jsx";
import LeadReview from "./LeadReview.jsx";
import Sources from "./Sources.jsx";

const TABS = [
  ["review", "Lead review"],
  ["overview", "Overview"],
  ["sources", "Sources & compliance"],
];

export default function App() {
  const [tab, setTab] = useState("review");
  const [reviewer, setReviewer] = useState(() => localStorage.getItem("reviewer") || "");
  const [toast, setToast] = useState(null);

  useEffect(() => {
    try {
      localStorage.setItem("reviewer", reviewer);
    } catch {}
  }, [reviewer]);

  const notify = (msg, kind = "info") => {
    setToast({ msg, kind });
    setTimeout(() => setToast(null), 3500);
  };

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
          <span className="dot" /> Lead Discovery <small>FYDP · v0.3</small>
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
          <button onClick={() => run(api.collect, "Collection")}>Run collection</button>
          <button onClick={() => run(() => api.score(false), "Scoring")}>Score new</button>
          <a className="btn ghost" href={api.exportUrl}>Export labels</a>
        </div>
      </header>
      <main>
        {tab === "review" && <LeadReview reviewer={reviewer} notify={notify} />}
        {tab === "overview" && <Overview />}
        {tab === "sources" && <Sources notify={notify} />}
      </main>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}
    </div>
  );
}
