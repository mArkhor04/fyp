import { useCallback, useEffect, useState } from "react";
import { api } from "./api.js";
import { windowParams, windowValid } from "./timeWindow.js";

const STATUSES = ["", "new", "qualified", "uncertain", "scored", "rejected", "expired", "suppressed", "contacted"];
const CRITERIA = [
  ["hiring_intent", "Hiring intent", 30],
  ["service_relevance", "Service relevance", 25],
  ["project_specificity", "Specificity", 15],
  ["business_need", "Business need", 15],
  ["conversion_likelihood", "Conversion", 15],
];

function fmtDate(s) {
  if (!s) return "—";
  const d = new Date(s);
  return d.toLocaleDateString(undefined, { day: "2-digit", month: "short" });
}

function ScorePill({ score }) {
  if (!score) return <span className="pill muted">—</span>;
  const v = Math.round(score.value * 100);
  const cls = v >= 60 ? "hi" : v >= 35 ? "mid" : "lo";
  return (
    <span className={`pill ${cls}`} title={score.backend}>
      {v}
    </span>
  );
}

export default function LeadReview({ reviewer, notify, timeWindow, reloadKey }) {
  const [filters, setFilters] = useState({ status: "", source: "", q: "", labelled: "", sort: "score" });
  const [page, setPage] = useState(1);
  const [data, setData] = useState({ items: [], total: 0, page_size: 25 });
  const [sel, setSel] = useState(0);
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(false);
  const [sourceOptions, setSourceOptions] = useState([]);

  // Source filter options: the sources that have stored leads, named from the source catalogue
  useEffect(() => {
    let alive = true;
    Promise.all([api.stats(), api.leadSources().catch(() => ({ sources: [] }))])
      .then(([stats, catalog]) => {
        if (!alive) return;
        const labels = Object.fromEntries((catalog.sources || []).map((s) => [s.id, s.label]));
        setSourceOptions(
          Object.keys(stats.by_source || {})
            .filter(Boolean)
            .map((id) => ({ id, label: labels[id] || id }))
            .sort((a, b) => a.label.localeCompare(b.label))
        );
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [reloadKey]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      // the backend applies the time window to the ORIGINAL publication time
      const w = windowValid(timeWindow) ? windowParams(timeWindow) : {};
      setData(await api.leads({ ...filters, ...w, page, page_size: 25 }));
    } catch (e) {
      notify(`Could not load leads: ${e.message}`, "error");
    } finally {
      setLoading(false);
    }
  }, [filters, page, notify, timeWindow, reloadKey]);

  useEffect(() => {
    load();
  }, [load]);

  const current = data.items[sel];

  useEffect(() => {
    if (!current) return setDetail(null);
    api.lead(current.id).then(setDetail).catch(() => setDetail(null));
  }, [current?.id]);

  const label = useCallback(
    async (relevant) => {
      if (!current) return;
      if (!reviewer.trim()) return notify("Enter your name in the top bar before labelling", "error");
      try {
        const r = await api.label(current.id, relevant, reviewer.trim());
        setData((d) => ({
          ...d,
          items: d.items.map((x) =>
            x.id === current.id ? { ...x, status: r.status, label: { value: relevant, reviewer } } : x
          ),
        }));
        setSel((i) => Math.min(i + 1, data.items.length - 1));
      } catch (e) {
        notify(e.message, "error");
      }
    },
    [current, reviewer, data.items.length, notify]
  );

  // Keyboard shortcuts for fast labelling: j/k move, r = relevant, i = irrelevant
  useEffect(() => {
    const onKey = (e) => {
      if (["INPUT", "SELECT", "TEXTAREA"].includes(e.target.tagName)) return;
      if (e.key === "j") setSel((i) => Math.min(i + 1, data.items.length - 1));
      if (e.key === "k") setSel((i) => Math.max(i - 1, 0));
      if (e.key === "r") label(true);
      if (e.key === "i") label(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [label, data.items.length]);

  const remove = async (lead) => {
    if (!window.confirm(`Permanently delete this lead?\n\n"${lead.title}"\n\nIt is removed from the database and will not be collected again.`))
      return;
    try {
      await api.deleteLead(lead.id);
      setData((d) => ({ ...d, total: d.total - 1, items: d.items.filter((x) => x.id !== lead.id) }));
      setSel((i) => Math.max(0, Math.min(i, data.items.length - 2)));
      notify("Lead deleted");
    } catch (e) {
      notify(`Delete failed: ${e.message}`, "error");
    }
  };

  const removeAll = async () => {
    if (!window.confirm("Delete ALL stored leads permanently?\n\nThis removes every lead, its label history, collected raw posts and cached Groq results from the database. It cannot be undone."))
      return;
    if (window.prompt('Type DELETE to confirm deleting all leads') !== "DELETE") return notify("Nothing deleted");
    try {
      const r = await api.deleteAllLeads();
      notify(`Deleted ${r.deleted.leads} leads`);
      setPage(1);
      setSel(0);
      load();
    } catch (e) {
      notify(`Delete all failed: ${e.message}`, "error");
    }
  };

  const set = (k) => (e) => {
    setPage(1);
    setSel(0);
    setFilters((f) => ({ ...f, [k]: e.target.value }));
  };
  const pages = Math.max(1, Math.ceil(data.total / data.page_size));

  return (
    <div className="review">
      <section className="list">
        <div className="filters">
          <input placeholder="Search title, text, company…" value={filters.q} onChange={set("q")} />
          <select value={filters.status} onChange={set("status")}>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {s ? s : "All statuses"}
              </option>
            ))}
          </select>
          <select value={filters.source} onChange={set("source")} title="Show leads from one source only">
            <option value="">All sources</option>
            {filters.source && !sourceOptions.some((o) => o.id === filters.source) && (
              <option value={filters.source}>{filters.source}</option>
            )}
            {sourceOptions.map((o) => (
              <option key={o.id} value={o.id}>
                {o.label}
              </option>
            ))}
          </select>
          <select value={filters.labelled} onChange={set("labelled")}>
            <option value="">Labelled + unlabelled</option>
            <option value="false">Needs label</option>
            <option value="true">Labelled</option>
          </select>
          <select value={filters.sort} onChange={set("sort")}>
            <option value="score">Highest score</option>
            <option value="newest">Newest post</option>
            <option value="collected">Recently collected</option>
          </select>
        </div>
        <div className="meta">
          <button className="danger tiny" onClick={removeAll} title="Permanently delete every stored lead">
            Delete all leads
          </button>{" "}
          {loading ? "Loading…" : `${data.total} leads`} {data.window && <>published in the {data.window}</>} · keys: <kbd>j</kbd>/<kbd>k</kbd> move, <kbd>r</kbd>{" "}
          relevant, <kbd>i</kbd> irrelevant
        </div>
        <table>
          <thead>
            <tr>
              <th>Score</th>
              <th>Lead</th>
              <th>Source</th>
              <th>Posted</th>
              <th>Label</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {data.items.map((l, i) => (
              <tr key={l.id} className={i === sel ? "sel" : ""} onClick={() => setSel(i)}>
                <td>
                  <ScorePill score={l.score} />
                </td>
                <td className="title">
                  <div>{l.title}</div>
                  <div className="kw">
                    {(l.keywords || []).slice(0, 5).map((k) => (
                      <span key={k}>{k}</span>
                    ))}
                    {l.remote && <span className="remote">remote</span>}
                    {l.contact?.emails?.length > 0 && <span className="mail">email</span>}
                  </div>
                </td>
                <td className="src">
                  {l.source}
                  {l.source.startsWith("ar_") && <div className="arbadge">Agent-Reach</div>}
                </td>
                <td>{fmtDate(l.posted_at)}</td>
                <td>
                  {l.label ? (
                    <span className={l.label.value ? "tag ok" : "tag no"}>{l.label.value ? "relevant" : "irrelevant"}</span>
                  ) : (
                    <span className="tag muted">{l.status}</span>
                  )}
                </td>
                <td>
                  <button
                    className="icon"
                    title="Delete this lead"
                    aria-label={`Delete lead ${l.title}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      remove(l);
                    }}
                  >
                    🗑
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="pager">
          <button disabled={page <= 1} onClick={() => (setPage(page - 1), setSel(0))}>
            ‹ Prev
          </button>
          <span>
            Page {page} / {pages}
          </span>
          <button disabled={page >= pages} onClick={() => (setPage(page + 1), setSel(0))}>
            Next ›
          </button>
        </div>
      </section>

      <aside className="detail">
        {!detail ? (
          <p className="muted">Select a lead to review it.</p>
        ) : (
          <>
            <h2>{detail.title}</h2>
            <div className="facts">
              <span>{detail.source}</span>
              {detail.company && <span>{detail.company}</span>}
              <span>posted {fmtDate(detail.posted_at)}</span>
              {detail.extra?.collected_via && <span className="via">via {detail.extra.collected_via}</span>}
              {detail.extra?.enriched_by && <span className="via">email found by {detail.extra.enriched_by}</span>}
              {detail.seen_count > 1 && <span>seen {detail.seen_count}× ({(detail.also_seen_in || []).join(", ")})</span>}
              {detail.canonical_url && (
                <a href={detail.canonical_url} target="_blank" rel="noreferrer">
                  open source ↗
                </a>
              )}
            </div>
            <div className="labelbar">
              <button className="ok" onClick={() => label(true)}>
                ✓ Relevant (r)
              </button>
              <button className="no" onClick={() => label(false)}>
                ✕ Irrelevant (i)
              </button>
              <button className="danger" onClick={() => remove(detail)}>
                Delete
              </button>
              {detail.label && (
                <button
                  className="ghost"
                  onClick={async () => {
                    await api.clearLabel(detail.id);
                    load();
                  }}
                >
                  Clear label
                </button>
              )}
            </div>
            {detail.score && (
              <div className="scorebox">
                <div>
                  <b>{Math.round(detail.score.value * 100)}</b> / 100 · <code>{detail.score.backend}</code>
                  {detail.baseline_score && detail.baseline_score.backend !== detail.score.backend && (
                    <> · heuristic {Math.round(detail.baseline_score.value * 100)}</>
                  )}
                </div>
                <p>{detail.score.rationale}</p>
                {detail.score.assessment?.decision && (
                  <Assessment a={detail.score.assessment} recencyNow={detail.recency_now} />
                )}
              </div>
            )}
            <div className="contact">
              <b>Published contact:</b>{" "}
              {detail.contact?.emails?.length ? detail.contact.emails.join(", ") : detail.contact?.channel_note || "none"}
              {detail.contact?.websites?.length > 0 && <> · {detail.contact.websites.join(", ")}</>}
            </div>
            <pre className="body">{detail.text}</pre>
          </>
        )}
      </aside>
    </div>
  );
}

function Assessment({ a, recencyNow }) {
  return (
    <div className="assessment">
      <div className="facts">
        <span className={`decision ${a.decision}`}>{a.decision}</span>
        <span>{a.intent?.replaceAll("_", " ")}</span>
        <span>{a.technical_category}</span>
        <span>confidence {Math.round((a.confidence || 0) * 100)}%</span>
        <span>
          published {a.publication_date ? new Date(a.publication_date).toISOString().slice(0, 16).replace("T", " ") + " UTC" : "—"}
        </span>
        {recencyNow && !recencyNow.recency_valid && <span className="decision rejected">outside recency window</span>}
      </div>
      {a.hiring_evidence && <blockquote className="evidence">“{a.hiring_evidence}”</blockquote>}
      <table className="criteria">
        <tbody>
          {CRITERIA.map(([k, label, max]) => (
            <tr key={k}>
              <td>{label}</td>
              <td>
                <div className="bar"><div style={{ width: `${((a.criteria?.[k] || 0) / max) * 100}%` }} /></div>
              </td>
              <td>{a.criteria?.[k] ?? 0}/{max}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {a.rejection_reasons?.length > 0 && (
        <ul className="reasons">{a.rejection_reasons.map((r) => <li key={r}>{r}</li>)}</ul>
      )}
    </div>
  );
}