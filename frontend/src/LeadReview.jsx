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

const POST_FACTORS = [
  ["hiring_intent", "Hiring intent"],
  ["requirements_clarity", "Requirement clarity"],
  ["scope_complexity", "Scope & complexity"],
  ["budget_signal", "Budget / willingness to pay"],
  ["urgency_timeline", "Urgency / timeline"],
  ["service_match", "Matches our services"],
];
const STAGES = [
  ["", "All pipeline stages"],
  ["passed", "Passed heuristic filter"],
  ["filtered", "Rejected by heuristics"],
  ["sent", "Sent to Groq (analyzed)"],
  ["awaiting", "Awaiting AI analysis"],
  ["rule_rejected", "Rejected by Gemini-stage keyword rules"],
  ["gemini_rejected", "Rejected by Gemini (not a buyer)"],
  ["gemini_qualified", "Qualified by Gemini (sent to Groq)"],
  ["clients", "Potential clients"],
  ["not_clients", "Job seekers / irrelevant"],
];
const H_CLASS = {
  potential_client: "client",
  unclear: "unclear",
  job_seeker: "job seeker",
  employment_ad: "job ad",
  discussion: "discussion",
  irrelevant: "irrelevant",
};

function HeuristicPill({ h }) {
  if (!h) return <span className="pill muted">—</span>;
  const cls = h.passed ? "hi" : h.classification === "potential_client" || h.classification === "unclear" ? "mid" : "lo";
  return (
    <span className={`pill ${cls}`} title={`${h.explanation}\n${(h.reasons || []).join("\n")}`}>
      {h.score}
      <small className="pill-cat">
        {h.passed ? "✓ " : "✕ "}
        {H_CLASS[h.classification] || h.classification}
      </small>
    </span>
  );
}

function AiCell({ lead }) {
  const st = lead.ai_status;
  if (st === "filtered") return <span className="tag muted" title="Below the heuristic threshold: not sent to Groq">not sent</span>;
  if (st === "pending") return <span className="tag" title="Passed the heuristic filter, waiting for Gemini / Groq">awaiting AI</span>;
  if (st === "prefilter_rejected")
    return (
      <span className="tag muted" title={`Gemini-stage keyword rules: ${lead.gemini?.prefilter || ""}. Not sent to Gemini or Groq`}>
        rules ✕
      </span>
    );
  if (st === "gemini_rejected")
    return (
      <span className="tag muted" title={`Gemini: ${lead.gemini?.reasoning || "not a qualified buyer"}. Not sent to Groq`}>
        Gemini ✕
      </span>
    );
  if (st === "expired") return <span className="tag muted">expired</span>;
  return <ScorePill score={lead.score} />;
}

const CATEGORY_SHORT = {
  client: "client",
  job_seeker: "job seeker",
  discussion: "discussion",
  irrelevant: "irrelevant",
  unclear: "unclear",
};

function PostPill({ ps }) {
  const cls = ps.score >= 60 ? "hi" : ps.score >= 35 ? "mid" : "lo";
  return (
    <span className={`pill ${cls}`} title={`Individual post score · ${ps.category_label}\n${ps.explanation}`}>
      {ps.score}
      <small className="pill-cat">{CATEGORY_SHORT[ps.category] || ps.category}</small>
    </span>
  );
}

export default function LeadReview({ reviewer, notify, timeWindow, reloadKey }) {
  const [filters, setFilters] = useState({ status: "", source: "", q: "", labelled: "", sort: "score", stage: "" });
  const [skippedPost, setSkippedPost] = useState(null); // {id, reason} when Score post was stopped by the gate
  const [page, setPage] = useState(1);
  const [data, setData] = useState({ items: [], total: 0, page_size: 25 });
  const [sel, setSel] = useState(0);
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(false);
  const [sourceOptions, setSourceOptions] = useState([]);
  const [scoringPost, setScoringPost] = useState(null); // lead id being scored individually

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

  // Individual post score (Groq, this post only); independent of the pipeline lead score
  const scorePost = async (lead, force = false) => {
    if (scoringPost) return;
    setScoringPost(lead.id);
    try {
      const r = await api.postScore(lead.id, force);
      if (r.skipped) {
        setSkippedPost({ id: lead.id, reason: r.reason });
        notify("Not sent to Groq: filtered by heuristics (use “Score anyway” to force)", "error");
        return;
      }
      setSkippedPost(null);
      const ps = r.post_score;
      setData((d) => ({ ...d, items: d.items.map((x) => (x.id === lead.id ? { ...x, post_score: ps } : x)) }));
      setDetail((d) => (d && d.id === lead.id ? { ...d, post_score: ps, post_score_status: "current" } : d));
      notify(ps.cached ? `Post score ${ps.score}/100 (stored result, no Groq call)` : `Post scored by Groq: ${ps.score}/100`);
    } catch (e) {
      notify(`Post scoring failed: ${e.message}`, "error");
    } finally {
      setScoringPost(null);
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
          <select value={filters.stage} onChange={set("stage")} title="Pipeline: heuristics, then keyword rules + Gemini, then Groq">
            {STAGES.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
          <select value={filters.labelled} onChange={set("labelled")}>
            <option value="">Labelled + unlabelled</option>
            <option value="false">Needs label</option>
            <option value="true">Labelled</option>
          </select>
          <select value={filters.sort} onChange={set("sort")}>
            <option value="score">Highest AI score</option>
            <option value="heuristic">Highest heuristic score</option>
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
              <th title="Stage 1: deterministic heuristic score (no AI); ✓ = passed the threshold">Heuristic</th>
              <th title="Stage 2: Groq qualification score (only for posts sent to Groq)">AI score</th>
              <th title="Individual post score (Score post)">Post score</th>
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
                  <HeuristicPill h={l.heuristic} />
                </td>
                <td>
                  <AiCell lead={l} />
                </td>
                <td>
                  {l.post_score ? (
                    <PostPill ps={l.post_score} />
                  ) : (
                    <button
                      className="ghost tiny"
                      disabled={!!scoringPost}
                      title="Score this post individually with Groq"
                      onClick={(e) => {
                        e.stopPropagation();
                        scorePost(l);
                      }}
                    >
                      {scoringPost === l.id ? "…" : "Score"}
                    </button>
                  )}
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
            <HeuristicBox detail={detail} />
            <GeminiBox detail={detail} />
            <PostScoreBox
              detail={detail}
              busy={scoringPost === detail.id}
              disabled={!!scoringPost}
              onScore={(force) => scorePost(detail, force)}
              skipped={skippedPost && skippedPost.id === detail.id ? skippedPost.reason : null}
            />
            {detail.score && (
              <div className="scorebox">
                <div className="box-title">
                  {detail.ai_status === "filtered"
                    ? "AI lead score — not analyzed (filtered by heuristics)"
                    : detail.ai_status === "prefilter_rejected"
                      ? "AI lead score — not analyzed (rejected by the Gemini-stage keyword rules)"
                      : detail.ai_status === "gemini_rejected"
                        ? "AI lead score — not analyzed by Groq (Gemini: not a qualified buyer)"
                        : "AI lead score (Groq qualification, final stage)"}
                </div>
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
function HeuristicBox({ detail }) {
  const h = detail.heuristic;
  if (!h) return null;
  const sent = {
    analyzed: "yes",
    pending: "not yet (awaiting AI)",
    filtered: "no",
    expired: "no (expired)",
    prefilter_rejected: "no (keyword rules)",
    gemini_rejected: "no (Gemini)",
  }[
    detail.ai_status
  ];
  return (
    <div className={`scorebox heuristicbox ${h.passed ? "passed" : "filtered"}`}>
      <div className="box-title">Heuristic screening (stage 1, no AI)</div>
      <div>
        <b>{h.score}</b> / 100 · threshold {h.threshold} ·{" "}
        <span className={`decision ${h.passed ? "qualified" : "rejected"}`}>{h.passed ? "passed" : "filtered"}</span>{" "}
        · class: <b>{H_CLASS[h.classification] || h.classification}</b> · sent to Groq: <b>{sent || "—"}</b>
      </div>
      <p>{h.explanation}</p>
      {h.reasons?.length > 0 && (
        <ul className="reasons">
          {h.reasons.map((r) => (
            <li key={r}>{r}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

const ROLE = { buyer: "buyer", seller: "seller", other: "other" };
const ENGAGEMENT = {
  freelance_project: "freelance project",
  contract_role: "contract role",
  full_time_job: "full-time job",
  none: "none",
};

function GeminiBox({ detail }) {
  const g = detail.gemini;
  if (!g) return null;
  if (g.prefilter)
    return (
      <div className="scorebox heuristicbox filtered">
        <div className="box-title">Gemini buyer filter — keyword rules (no AI)</div>
        <p>
          Rejected before Gemini: <b>{g.prefilter}</b>. Not sent to Gemini or Groq.
        </p>
      </div>
    );
  if (g.error)
    return (
      <div className="scorebox heuristicbox">
        <div className="box-title">Gemini buyer filter</div>
        <p className="muted">Gemini could not classify this post ({g.error}). It stays pending and is retried on the next run.</p>
      </div>
    );
  const ok = g.is_qualified_lead;
  return (
    <div className={`scorebox heuristicbox ${ok ? "passed" : "filtered"}`}>
      <div className="box-title">
        Gemini buyer filter <span className="muted">({g.model || "Gemini"}{g.cached ? ", cached" : ""})</span>
      </div>
      <div>
        <span className={`decision ${ok ? "qualified" : "rejected"}`}>{ok ? "qualified lead" : "not qualified"}</span> ·
        role: <b>{ROLE[g.poster_role] || g.poster_role}</b> · engagement:{" "}
        <b>{ENGAGEMENT[g.engagement_type] || g.engagement_type}</b> · confidence{" "}
        <b>{Math.round((g.confidence_score || 0) * 100)}%</b> · sent to Groq: <b>{ok ? "yes" : "no"}</b>
      </div>
      <p>{g.reasoning}</p>
      {(g.service_needed || g.contact_method) && (
        <ul className="reasons">
          {g.service_needed && <li>Service needed: {g.service_needed}</li>}
          {g.contact_method && <li>Contact: {g.contact_method}</li>}
        </ul>
      )}
    </div>
  );
}

function PostScoreBox({ detail, busy, disabled, onScore, skipped }) {
  const ps = detail.post_score;
  return (
    <div className="scorebox postscore">
      <div className="box-title">
        Individual post score <span className="muted">(Groq, this post only)</span>
      </div>
      {!ps ? (
        <>
          <p className="muted small">
            Rates how strong this post is as a project lead: hiring intent, requirement clarity, scope, budget,
            urgency and fit with our services.
          </p>
          <button onClick={() => onScore(false)} disabled={disabled}>
            {busy ? "Scoring…" : "Score post"}
          </button>
          {skipped && (
            <>
              <p className="error small">{skipped}</p>
              <button className="ghost" onClick={() => onScore(true)} disabled={disabled}
                      title="Send this filtered post to Groq anyway (uses one API request)">
                Score anyway
              </button>
            </>
          )}
        </>
      ) : (
        <>
          <div>
            <b>{ps.score}</b> / 100 · <span className={`decision cat-${ps.category}`}>{ps.category_label}</span>
            <button className="ghost tiny rescore" onClick={() => onScore(true)} disabled={disabled}
                    title="Ask Groq again (uses one API request)">
              {busy ? "Scoring…" : "Rescore"}
            </button>
          </div>
          {detail.post_score_status === "stale" && (
            <p className="error small">The post or the scoring configuration changed since this score — rescore it.</p>
          )}
          <p>{ps.explanation}</p>
          {ps.hiring_evidence && <blockquote className="evidence">“{ps.hiring_evidence}”</blockquote>}
          <table className="criteria">
            <tbody>
              {POST_FACTORS.map(([k, label]) => (
                <tr key={k}>
                  <td>{label}</td>
                  <td>
                    <div className="bar">
                      <div style={{ width: `${((ps.factors?.[k] || 0) / (ps.factor_max?.[k] || 1)) * 100}%` }} />
                    </div>
                  </td>
                  <td>
                    {ps.factors?.[k] ?? 0}/{ps.factor_max?.[k]}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {ps.rule_notes?.length > 0 && (
            <ul className="reasons">{ps.rule_notes.map((r) => <li key={r}>{r}</li>)}</ul>
          )}
          <p className="muted small">
            {ps.model} · scored {new Date(ps.scored_at).toLocaleString()}
            {ps.tokens ? ` · ${ps.tokens} tokens` : ""}
          </p>
        </>
      )}
    </div>
  );
}
