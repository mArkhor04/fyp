import { useCallback, useEffect, useState } from "react";
import { api } from "./api.js";

const EMPTY = { title: "", body: "", url: "", schema_type: "" };

export default function Publishing({ notify }) {
  const [platforms, setPlatforms] = useState({ dry_run: true, platforms: [] });
  const [llm, setLlm] = useState(null);
  const [items, setItems] = useState([]);
  const [current, setCurrent] = useState(null);
  const [form, setForm] = useState(EMPTY);
  const [chosen, setChosen] = useState({});
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [p, l, c] = await Promise.all([api.platforms(), api.llmStatus(), api.contents()]);
      setPlatforms(p);
      setLlm(l);
      setItems(c);
    } catch (e) {
      notify(e.message, "error");
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const open = async (id) => setCurrent(await api.content(id));

  const act = async (fn, ok) => {
    setBusy(true);
    try {
      await fn();
      notify(ok);
      if (current) await open(current.id);
      await load();
    } catch (e) {
      notify(e.message, "error");
    } finally {
      setBusy(false);
    }
  };

  const create = () =>
    act(async () => {
      const body = { ...form, url: form.url || null, schema_type: form.schema_type || null };
      const doc = await api.createContent(body);
      setForm(EMPTY);
      await open(doc.id);
    }, "Content created");

  const selected = Object.keys(chosen).filter((k) => chosen[k]);

  return (
    <div className="publishing">
      <section>
        <div className="card">
          <h3>New content</h3>
          <input placeholder="Title" value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} />
          <textarea placeholder="Brief / default text" value={form.body} onChange={(e) => setForm({ ...form, body: e.target.value })} />
          <input placeholder="URL of the page (optional)" value={form.url} onChange={(e) => setForm({ ...form, url: e.target.value })} />
          <select value={form.schema_type} onChange={(e) => setForm({ ...form, schema_type: e.target.value })}>
            <option value="">Page type: ordinary page / blog post</option>
            <option value="JobPosting">JobPosting page (Indexing API eligible)</option>
            <option value="BroadcastEvent">Livestream / BroadcastEvent (Indexing API eligible)</option>
          </select>
          <button disabled={busy || !form.title} onClick={create}>Create</button>
        </div>
        <div className="card">
          <h3>Platforms {platforms.dry_run && <small className="muted">· DRY RUN (nothing is sent)</small>}</h3>
          {platforms.platforms.map((p) => (
            <label key={p.platform} className="plat">
              <input type="checkbox" checked={!!chosen[p.platform]}
                     onChange={(e) => setChosen({ ...chosen, [p.platform]: e.target.checked })} />
              <span>
                {p.label} {p.enabled && "✓"}
                {!p.enabled && <span className="muted">needs {p.missing_config.join(", ")}</span>}
              </span>
            </label>
          ))}
          <p className="muted">LLM: Groq {llm?.configured ? `· ${llm.content_model}` : "· not configured (GROQ_API_KEY)"}</p>
        </div>
        <div className="card">
          <h3>Content</h3>
          {items.map((c) => (
            <div key={c.id}>
              <a href="#" onClick={(e) => { e.preventDefault(); open(c.id); }}>{c.title}</a>
            </div>
          ))}
        </div>
      </section>
      <section>
        {!current && <p className="muted">Select or create content.</p>}
        {current && (
          <div className="card">
            <h2>{current.title}</h2>
            <p className="muted">{current.url}</p>
            <button disabled={busy || !selected.length || !llm?.configured}
                    onClick={() => act(() => api.generate(current.id, selected), "Copy generated")}>
              Generate copy with Groq
            </button>{" "}
            <button disabled={busy || !selected.length}
                    onClick={() => act(() => api.publish(current.id, selected), "Publish run finished")}>
              Publish to selected
            </button>
            <h3>Platform copy</h3>
            {Object.entries(current.variants || {}).map(([p, v]) => (
              <div key={p}><b>{p}</b>{v.title && <> · {v.title}</>}<pre>{v.text}</pre></div>
            ))}
            <h3>Publications</h3>
            {(current.publications || []).map((p) => (
              <div key={p.id} className="card">
                <b>{p.platform}</b> · {p.status}
                {p.external_url && <> · <a href={p.external_url} target="_blank" rel="noreferrer">open ↗</a></>}
                {p.error && <div className="muted">{p.error}</div>}
                {p.status === "manual_required" && p.detail?.task && (
                  <>
                    <ol>{p.detail.task.steps.map((s) => <li key={s}>{s}</li>)}</ol>
                    <pre>{p.detail.task.copy.title}{"\n\n"}{p.detail.task.copy.text}</pre>
                  </>
                )}
                {p.status === "manual_required" && p.detail?.manual_steps && (
                  <ol>{p.detail.manual_steps.map((s) => <li key={s}>{s}</li>)}</ol>
                )}
                {p.status === "manual_required" && (
                  <button onClick={() => {
                    const url = prompt("Public URL where it was published / indexed:");
                    if (url) act(() => api.completePublication(p.id, url), "Marked as done");
                  }}>Mark done</button>
                )}
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
