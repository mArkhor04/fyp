import { useEffect, useState } from "react";
import { api } from "./api.js";

function Tile({ label, value, sub }) {
  return (
    <div className="tile">
      <div className="tlabel">{label}</div>
      <div className="tvalue">{value}</div>
      {sub && <div className="tsub">{sub}</div>}
    </div>
  );
}

export default function Overview() {
  const [s, setS] = useState(null);
  const [runs, setRuns] = useState([]);
  const [err, setErr] = useState(null);

  useEffect(() => {
    api.stats().then(setS).catch((e) => setErr(e.message));
    api.runs().then(setRuns).catch(() => {});
  }, []);

  if (err) return <p className="error">Could not reach the API: {err}</p>;
  if (!s) return <p className="muted">Loading…</p>;
  const st = s.by_status || {};

  return (
    <div className="overview">
      <div className="tiles">
        <Tile label="Leads stored" value={s.total} />
        <Tile label="Qualified" value={st.qualified || 0} sub="score ≥ threshold or verified" />
        <Tile label="Labelled" value={s.labelled} sub={`${s.labelled_relevant} relevant`} />
        <Tile label="Suppressed contacts" value={s.suppressed_contacts} sub="opt-outs / deletions" />
      </div>

      <h3>Leads by source</h3>
      <table className="small">
        <tbody>
          {Object.entries(s.by_source).map(([k, v]) => (
            <tr key={k}>
              <td>{k}</td>
              <td className="num">{v}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h3>Recent runs</h3>
      <table className="small">
        <thead>
          <tr>
            <th>Kind</th>
            <th>Started</th>
            <th className="num">Fetched</th>
            <th className="num">Inserted</th>
            <th className="num">Duplicates</th>
            <th className="num">Stale / undated</th>
            <th>Errors</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((r, i) => {
            const t = r.totals || {};
            const errors = Object.entries(r.sources || {})
              .filter(([, v]) => v.error)
              .map(([k, v]) => `${k}: ${v.error}`);
            return (
              <tr key={i}>
                <td>{r.kind}</td>
                <td>{new Date(r.started_at).toLocaleString()}</td>
                <td className="num">{t.fetched ?? t.scored ?? "—"}</td>
                <td className="num">{t.inserted ?? "—"}</td>
                <td className="num">
                  {t.fetched !== undefined ? (t.dup_exact || 0) + (t.dup_near || 0) + (t.dup_same_item || 0) : "—"}
                </td>
                <td className="num">{t.fetched !== undefined ? `${t.stale || 0} / ${t.undated || 0}` : "—"}</td>
                <td className="err">{errors.join("; ")}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
