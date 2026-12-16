import { useEffect, useState } from "react";
import { api } from "./api.js";

export default function Sources({ notify }) {
  const [d, setD] = useState(null);
  const [value, setValue] = useState("");
  const [openingX, setOpeningX] = useState(false);
  const [xMessage, setXMessage] = useState("");
  const [xError, setXError] = useState("");

  useEffect(() => {
    api.sources().then(setD).catch((e) => notify(e.message, "error"));
  }, [notify]);

  const openXLogin = async () => {
    setOpeningX(true);
    setXMessage("");
    setXError("");
    try {
      await api.openXLogin();
      setXMessage("Sign in to X in the Agent-Reach browser window. Then return to Lead review, re-check the sources and test X live search.");
    } catch (err) {
      setXError(err.message);
    } finally {
      setOpeningX(false);
    }
  };

  const suppress = async (e) => {
    e.preventDefault();
    if (!value.trim()) return;
    try {
      const r = await api.suppress(value.trim(), "manual opt-out / deletion request");
      notify(`Suppressed. ${r.purged_leads} stored lead(s) deleted.`);
      setValue("");
    } catch (err) {
      notify(err.message, "error");
    }
  };

  if (!d) return <p className="muted">Loading…</p>;
  const pol = d.agent_reach_policy;
  const st = d.agent_reach_status || {};

  return (
    <div className="sources">
      <div className={st.installed ? "arstatus ok" : "arstatus no"}>
        <b>Agent-Reach:</b>{" "}
        {st.installed ? (
          <>
            installed · <code>{st.path}</code>
          </>
        ) : (
          <>
            not found — run <code>pip install -r requirements.txt</code> in the backend venv, then restart the API
          </>
        )}
      </div>
      <h3>Social lead sources</h3>
      <div className="cols">
        <div>
          <h4>X / Twitter</h4>
          <p>Connect an X account for live search. You enter your credentials and complete any verification on X in the Agent-Reach browser.</p>
          <button type="button" onClick={openXLogin} disabled={!st.installed || openingX}>
            {openingX ? "Opening Agent-Reach…" : "Sign in to X"}
          </button>
          {xMessage && <p role="status">{xMessage}</p>}
          {xError && <p className="error" role="alert">{xError}</p>}
          <p className="muted">X public search is also available without signing in. Results depend on the search index.</p>
        </div>
        <div>
          <h4>LinkedIn</h4>
          <p>Choose LinkedIn public posts in Lead review. Agent-Reach searches indexed LinkedIn posts for project requests. No account or API key is needed.</p>
        </div>
      </div>
      <h3>Configured sources</h3>
      <table className="small">
        <thead>
          <tr>
            <th>Name</th>
            <th>Kind</th>
            <th>Enabled</th>
          </tr>
        </thead>
        <tbody>
          {d.sources.map((s) => (
            <tr key={s.name}>
              <td>{s.name}</td>
              <td>
                <code>{s.kind}</code>
                {s.kind === "agent_reach" && <> · {s.options.channel}</>}
              </td>
              <td>{s.enabled ? "yes" : "no"}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h3>Agent-Reach compliance gate</h3>
      <div className="cols">
        <div>
          <h4>Allowed channels</h4>
          <ul>
            {Object.entries(pol.allowed).map(([k, v]) => (
              <li key={k}>
                <b>{k}</b> ({v.actions.join(", ")}) — {v.why}
              </li>
            ))}
          </ul>
        </div>
        <div>
          <h4>Blocked channels</h4>
          <ul>
            {Object.entries(pol.blocked).map(([k, v]) => (
              <li key={k}>
                <b>{k}</b> — {v}
              </li>
            ))}
          </ul>
        </div>
      </div>

      <h3>Opt-out / deletion request</h3>
      <form onSubmit={suppress} className="suppress">
        <input placeholder="email@company.com or company.com" value={value} onChange={(e) => setValue(e.target.value)} />
        <button type="submit">Suppress &amp; delete</button>
      </form>
      <p className="muted">
        Stores only a SHA-256 hash of the address/domain so it is never collected or contacted again, and deletes any
        stored lead containing it.
      </p>
    </div>
  );
}
