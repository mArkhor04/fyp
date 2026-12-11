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
  collect: () => req("/api/collect", { method: "POST" }),
  score: (rescore = false) => req(`/api/score?rescore=${rescore}`, { method: "POST" }),
  runs: () => req("/api/runs"),
  sources: () => req("/api/sources"),
  suppress: (value, reason) => req("/api/suppression", { method: "POST", body: JSON.stringify({ value, reason }) }),
  exportUrl: `${BASE}/api/labels/export?fmt=csv`,
};

function clean(o) {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== "" && v !== null && v !== undefined));
}
