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
            sub={`too old ${fmt(rej.outdated)} · no trusted date ${fmt(rej.no_trusted_date)} · duplicates ${fmt(rej.duplicates)} · rules ${fmt(usage.leads_prefiltered)}`}
          />
          <Card label="Posts collected" value={fmt(usage.items_collected)} sub={`${fmt(usage.leads_deferred)} deferred by limits`} />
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

function Card({ label, value, sub }) {
  return (
    <div className="card">
      <div className="muted small">{label}</div>
      <div className="big">{value}</div>
      {sub && <div className="muted small">{sub}</div>}
    </div>
  );
}
