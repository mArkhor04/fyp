const BASE = import.meta.env.VITE_API_URL || "";

async function req(path, opts = {}) {
  const r = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    let msg = `HTTP ${r.status}`;
    try {
      msg = (await r.json()).detail || msg;
    } catch {}
    throw new Error(msg);
  }
  return r.json();
}

export const api = {
  stats: () => req("/api/stats"),
  leads: (params) => req(`/api/leads?${new URLSearchParams(clean(params))}`),
  lead: (id) => req(`/api/leads/${id}`),
  label: (id, relevant, reviewer, note = "") =>
    req(`/api/leads/${id}/label`, { method: "POST", body: JSON.stringify({ relevant, reviewer, note }) }),
  clearLabel: (id) => req(`/api/leads/${id}/label`, { method: "DELETE" }),
  deleteLead: (id) => req(`/api/leads/${id}`, { method: "DELETE" }),
  deleteAllLeads: () => req(`/api/leads?confirm=DELETE_ALL_LEADS`, { method: "DELETE" }),
  leadSources: (refresh = false) => req(`/api/lead-sources${refresh ? "?refresh=true" : ""}`),
  openXLogin: () => req("/api/lead-sources/x/login", { method: "POST" }),
  testSource: (id, windowParams) =>
    req(`/api/lead-sources/${encodeURIComponent(id)}/test?${new URLSearchParams(clean(windowParams))}`, { method: "POST" }),
  runPipeline: (sources, windowParams, keywords = []) =>
    req("/api/pipeline/run", { method: "POST", body: JSON.stringify({ sources, keywords, ...windowParams }) }),
  collectionKeywords: () => req("/api/collection/keywords"),
  keywordPlan: (sources, keywords) =>
    req("/api/collection/keywords/plan", { method: "POST", body: JSON.stringify({ sources, keywords }) }),
  forgetKeyword: (keyword) =>
    req(`/api/collection/keywords/history?${new URLSearchParams({ keyword })}`, { method: "DELETE" }),
  run: (id, after = 0) => req(`/api/runs/${id}?after=${after}`),
  activeRun: () => req("/api/runs/active"),
  heuristicSettings: (preview) => req(`/api/settings/heuristic${preview !== undefined ? `?preview=${preview}` : ""}`),
  saveHeuristicThreshold: (min_score) =>
    req("/api/settings/heuristic", { method: "PUT", body: JSON.stringify({ min_score }) }),
  postScore: (id, force = false) => req(`/api/leads/${id}/post-score?force=${force}`, { method: "POST" }),
  llmHealth: () => req("/api/llm/health", { method: "POST" }),
  llmUsage: (days = 30) => req(`/api/llm/usage?days=${days}`),
  collect: () => req("/api/collect", { method: "POST" }),
  score: (rescore = false) => req(`/api/score?rescore=${rescore}`, { method: "POST" }),
  runs: () => req("/api/runs"),
  sources: () => req("/api/sources"),
  suppress: (value, reason) => req("/api/suppression", { method: "POST", body: JSON.stringify({ value, reason }) }),
  exportUrl: `${BASE}/api/labels/export?fmt=csv`,
  leadsExportUrl: (windowParams) =>
    `${BASE}/api/leads/export/all?${new URLSearchParams({ fmt: "csv", ...clean(windowParams || {}) })}`,
  llmStatus: () => req("/api/llm/status"),
  geminiStatus: () => req("/api/llm/gemini/status"),
  geminiHealth: () => req("/api/llm/gemini/health", { method: "POST" }),
  platforms: () => req("/api/publishing/platforms"),
  contents: () => req("/api/content"),
  content: (id) => req(`/api/content/${id}`),
  createContent: (body) => req("/api/content", { method: "POST", body: JSON.stringify(body) }),
  generate: (id, platforms) =>
    req(`/api/content/${id}/generate`, { method: "POST", body: JSON.stringify({ platforms }) }),
  publish: (id, platforms, force = false) =>
    req(`/api/content/${id}/publish`, { method: "POST", body: JSON.stringify({ platforms, force }) }),
  publications: (status) => req(`/api/publications${status ? `?status=${status}` : ""}`),
  completePublication: (id, external_url) =>
    req(`/api/publications/${id}/complete`, { method: "POST", body: JSON.stringify({ external_url }) }),
};

function clean(o) {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== "" && v !== null && v !== undefined));
}
