import { useCallback, useEffect, useState } from "react";
import { api } from "./api.js";

const fmt = (n) => (n === null || n === undefined ? "—" : Number(n).toLocaleString());

// Groq health (one real API request) + usage statistics recorded from Groq's responses.
export default function GroqPanel({ notify }) {
  const [status, setStatus] = useState(null);
  const [usage, setUsage] = useState(null);
  const [health, setHealth] = useState(null);
  const [checking, setChecking] = useState(false);

  const load = useCallback(async () => {
    try {
      const [s, u] = await Promise.all([api.llmStatus(), api.llmUsage(30)]);
      setStatus(s);
      setUsage(u);
    } catch (e) {
      notify(`Could not load Groq statistics: ${e.message}`, "error");
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const check = async () => {
    setChecking(true);
    try {
      const h = await api.llmHealth();
      setHealth(h);
      notify(h.ok ? `Groq answered in ${h.latency_ms} ms` : `Groq check failed: ${h.error_type}`, h.ok ? "info" : "error");
      load();
    } catch (e) {
      notify(e.message, "error");
    } finally {
      setChecking(false);
    }
  };

  const env = status?.environment;
  const rej = usage?.items_rejected_at_collection || {};
  return (
    <div className="overview groq">
      <h2>Groq (AI analysis)</h2>
      {status && (
        <p>
          Model <code>{status.scoring_model}</code> · scoring backend <code>{status.scoring_backend}</code> · batch
          size {status.batch_size} · rule pre-filter {status.prefilter_enabled ? "on" : "off"}
          {status.daily_token_budget ? ` · daily budget ${fmt(status.daily_token_budget)} tokens` : ""}
        </p>
      )}
      {env && (
        <p>
          Config file <code>{env.env_file}</code>: {env.env_file_exists ? "found" : "missing"} · API key{" "}
          {env.groq_key_loaded ? "loaded" : <b className="error">not loaded</b>}
        </p>
      )}
      {env?.warnings?.map((w) => (
        <p key={w} className="error">
          ⚠ {w}
        </p>
      ))}
      <button onClick={check} disabled={checking}>
        {checking ? "Checking…" : "Test Groq connection (real request)"}
      </button>
      {health && (
        <div className={`runbox ${health.ok ? "completed" : "failed"}`}>
          {health.ok ? "✓ Groq responded" : `✕ ${health.error_type}: ${health.error}`}
          <div className="small">
            model {health.model_used} · HTTP {health.status_code ?? "—"} · {fmt(health.latency_ms)} ms · tokens{" "}
            {fmt(health.prompt_tokens)} in / {fmt(health.completion_tokens)} out · remaining today{" "}
            {fmt(health.ratelimit_remaining_requests)} requests
          </div>
        </div>
      )}

      <ThresholdCard notify={notify} />

      <GeminiSection usage={usage?.gemini} notify={notify} reload={load} />

      <h3>
        Usage, last 30 days <button className="ghost tiny" onClick={load}>↻</button>
      </h3>
      {usage && (
        <div className="cards">
          <Card label="API requests" value={fmt(usage.requests)} sub={`${fmt(usage.failed_requests)} failed · ${fmt(usage.rate_limited)} rate-limited`} />
          <Card label="Input tokens" value={fmt(usage.input_tokens)} sub={`${fmt(usage.cached_input_tokens)} cached`} />
          <Card label="Output tokens" value={fmt(usage.output_tokens)} sub={`${fmt(usage.reasoning_tokens)} reasoning`} />
          <Card label="Total tokens" value={fmt(usage.total_tokens)} sub={`${fmt(usage.tokens_today)} today`} />
          <Card label="Avg response" value={usage.avg_latency_ms ? `${fmt(usage.avg_latency_ms)} ms` : "—"} />
          <Card label="Leads analysed by Groq" value={fmt(usage.leads_analyzed_by_groq)} sub={`${fmt(usage.leads_from_cache)} reused from cache`} />
          <Card
            label="Rejected before Groq"
            value={fmt(usage.leads_rejected_before_groq)}
            sub={`too old ${fmt(rej.outdated)} · no trusted date ${fmt(rej.no_trusted_date)} · duplicates ${fmt(rej.duplicates)} · heuristics ${fmt(usage.leads_prefiltered)} · Gemini stage ${fmt(usage.leads_rejected_by_gemini_stage)}`}
          />
          <Card label="Posts collected" value={fmt(usage.items_collected)} sub={`${fmt(usage.leads_deferred)} deferred by limits`} />
          <Card
            label="Heuristic stage (scoring runs)"
            value={`${fmt(usage.eligible_for_groq)} eligible`}
            sub={`${fmt(usage.heuristic_evaluated)} evaluated · ${fmt(usage.heuristic_filtered)} filtered (never sent)`}
          />
          <Card
            label="Sent to Groq"
            value={fmt(usage.sent_to_groq)}
            sub={`${fmt(usage.leads_from_cache)} skipped (cached) · ${fmt(usage.failed_ai_analyses)} failed`}
          />
        </div>
      )}
      {usage?.last_call && (
        <p className="muted small">
          Last call {new Date(usage.last_call.at).toLocaleString()} · {usage.last_call.model} ·{" "}
          {usage.last_call.ok ? "ok" : usage.last_call.error_type} · Groq says {fmt(usage.last_call.ratelimit_remaining_requests)}{" "}
          requests / {fmt(usage.last_call.ratelimit_remaining_tokens)} tokens left in the current limit window
        </p>
      )}
    </div>
  );
}

// Gemini buyer filter: keyword rules + Gemini classification, between the heuristic gate and Groq.
function GeminiSection({ usage, notify, reload }) {
  const [st, setSt] = useState(null);
  const [health, setHealth] = useState(null);
  const [checking, setChecking] = useState(false);
  useEffect(() => {
    api.geminiStatus().then(setSt).catch(() => setSt(null));
  }, []);
  const check = async () => {
    setChecking(true);
    try {
      const h = await api.geminiHealth();
      setHealth(h);
      notify(h.ok ? `Gemini answered in ${h.latency_ms} ms` : `Gemini check failed: ${h.error}`, h.ok ? "info" : "error");
      reload();
    } catch (e) {
      notify(e.message, "error");
    } finally {
      setChecking(false);
    }
  };
  return (
    <>
      <h3>Gemini buyer filter (before Groq)</h3>
      {st && (
        <p>
          Model <code>{st.model}</code> · {st.enabled ? "enabled" : <b>disabled (GEMINI_ENABLED=false)</b>} · API key{" "}
          {st.configured ? "loaded" : <b className="error">not set — posts go straight to Groq</b>} · up to{" "}
          {st.max_workers} requests at a time · temperature {st.temperature}
        </p>
      )}
      <button onClick={check} disabled={checking || (st && !st.configured)} style={{ marginBottom: 8 }}>
        {checking ? "Checking…" : "Test Gemini (real request, sample buyer post)"}
      </button>
      {health && (
        <div className={`runbox ${health.ok ? "completed" : "failed"}`}>
          {health.ok ? "✓ Gemini responded" : `✕ ${health.error}`}
          <div className="small">
            model {health.model} · {fmt(health.latency_ms)} ms · {fmt(health.total_tokens)} tokens · attempts{" "}
            {fmt(health.attempts)}
            {health.ok &&
              ` · ${health.classification.poster_role} / ${health.classification.engagement_type} · qualified: ${health.classification.is_qualified_lead}`}
          </div>
        </div>
      )}
      {usage && (
        <div className="cards">
          <Card
            label="Gemini requests"
            value={fmt(usage.requests)}
            sub={`${fmt(usage.failed_requests)} failed · ${fmt(usage.rate_limited)} rate-limited (429)`}
          />
          <Card
            label="Gemini tokens"
            value={fmt(usage.total_tokens)}
            sub={`${fmt(usage.input_tokens)} in · ${fmt(usage.output_tokens)} out · ${fmt(usage.thinking_tokens)} thinking`}
          />
          <Card label="Gemini avg response" value={usage.avg_latency_ms ? `${fmt(usage.avg_latency_ms)} ms` : "—"} />
          <Card label="Rejected by keyword rules" value={fmt(usage.rule_rejected)} sub="never sent to Gemini or Groq" />
          <Card
            label="Gemini decisions"
            value={`${fmt(usage.qualified)} qualified`}
            sub={`${fmt(usage.not_qualified)} not qualified (not sent to Groq) · ${fmt(usage.from_cache)} from cache · ${fmt(usage.failed)} failed`}
          />
        </div>
      )}
    </>
  );
}

function Card({ label, value, sub }) {
  return (
    <div className="card">
      <div className="muted small">{label}</div>
      <div className="big">{value}</div>
      {sub && <div className="muted small">{sub}</div>}
    </div>
  );
}

function ThresholdCard({ notify }) {
  const [cfg, setCfg] = useState(null);
  const [value, setValue] = useState(null);
  const [preview, setPreview] = useState(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    try {
      const c = await api.heuristicSettings();
      setCfg(c);
      setValue(c.min_score);
      setPreview(null);
    } catch (e) {
      notify(`Could not load the heuristic threshold: ${e.message}`, "error");
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (!cfg || value === null || value === cfg.min_score) return setPreview(null);
    const t = setTimeout(async () => {
      try {
        setPreview((await api.heuristicSettings(value)).preview);
      } catch {}
    }, 250);
    return () => clearTimeout(t);
  }, [value, cfg]);

  const save = async (v) => {
    setSaving(true);
    try {
      const c = await api.saveHeuristicThreshold(v);
      setCfg(c);
      setValue(c.min_score);
      setPreview(null);
      notify(`Heuristic threshold set to ${c.min_score} — applies to the next collection and scoring runs`);
    } catch (e) {
      notify(e.message, "error");
    } finally {
      setSaving(false);
    }
  };

  if (!cfg) return null;
  const hist = Object.entries(cfg.score_histogram || {});
  const max = Math.max(1, ...hist.map(([, n]) => n));
  return (
    <div className="threshold-card">
      <b>AI filter threshold (stage 1 → Groq)</b>
      <p className="muted small">
        Every collected post gets a heuristic score (0–100, no AI). Only posts scoring at least the threshold — and not
        classified as job seeker, job ad, discussion or irrelevant — are sent to Groq. Lower = more posts analysed
        (more API usage); higher = fewer. Current: <b>{cfg.min_score}</b> ({cfg.source}; default {cfg.default}).
        {!cfg.gate_enabled && <b className="error"> The gate is OFF (PREFILTER_ENABLED=false): every post goes to Groq.</b>}
      </p>
      <input type="range" min="0" max="100" value={value ?? 0} onChange={(e) => setValue(Number(e.target.value))} />{" "}
      <b>{value}</b>{" "}
      <button onClick={() => save(value)} disabled={saving || value === cfg.min_score}>
        Save threshold
      </button>{" "}
      <button className="ghost" onClick={() => save(null)} disabled={saving || cfg.source.startsWith("env")}>
        Reset to default
      </button>
      <div className="muted small">
        Stored posts with a heuristic score: {fmt(cfg.posts_with_heuristic)} · would pass now: {fmt(cfg.would_pass_now)}
        {preview && (
          <>
            {" "}
            · at <b>{preview.min_score}</b>: <b>{fmt(preview.would_pass)}</b> would pass
          </>
        )}
      </div>
      <div className="hist" title="Heuristic score distribution of stored posts (highlighted = at or above the slider)">
        {hist.map(([k, n]) => (
          <div key={k} className={Number(k.split("-")[0]) + 9 >= (value ?? 0) ? "on" : ""} style={{ height: `${(n / max) * 100}%` }}
               title={`${k}: ${n} post(s)`} />
        ))}
      </div>
    </div>
  );
}
