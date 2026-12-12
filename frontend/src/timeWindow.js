// Time window shared by "Run collection" and the leads list. The backend validates
// and enforces it (on the original publication time, UTC); this file only builds params.
export const PRESETS = [
  ["1h", "Last 1 hour"],
  ["6h", "Last 6 hours"],
  ["12h", "Last 12 hours"],
  ["24h", "Last 24 hours"],
  ["3d", "Last 3 days"],
  ["7d", "Last 7 days"],
  ["14d", "Last 14 days"],
  ["30d", "Last 30 days"],
  ["custom", "Custom range…"],
];

const KEY = "leadgen.timeWindow";

export function loadWindow() {
  try {
    return JSON.parse(localStorage.getItem(KEY)) || { preset: "7d", start: "", end: "" };
  } catch {
    return { preset: "7d", start: "", end: "" };
  }
}

export function saveWindow(w) {
  try {
    localStorage.setItem(KEY, JSON.stringify(w));
  } catch {}
}

// <input type="datetime-local"> gives local wall time; send it as an absolute UTC instant.
const toIso = (local) => (local ? new Date(local).toISOString() : "");

export function windowParams(w) {
  if (w.preset !== "custom") return { window: w.preset };
  return { start: toIso(w.start), end: toIso(w.end) };
}

export function windowValid(w) {
  if (w.preset !== "custom") return true;
  if (!w.start) return false;
  if (w.end && new Date(w.end) <= new Date(w.start)) return false;
  return new Date(w.start) <= new Date();
}

export function windowLabel(w) {
  if (w.preset !== "custom") return PRESETS.find(([k]) => k === w.preset)?.[1] || w.preset;
  return `${w.start ? new Date(w.start).toLocaleString() : "?"} → ${w.end ? new Date(w.end).toLocaleString() : "now"}`;
}
