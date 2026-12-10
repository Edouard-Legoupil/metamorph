import React, { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { kbDelete, kbGet, kbPatch, kbPost, statusTone } from "./kbApi";
import InstanceDetailsForm from "./InstanceDetailsForm";

interface InstanceRow {
  id: string;
  name: string;
  slug: string;
  description: string | null;
  status: string;
  ontology_version: number;
  auto_accept_threshold: number;
  database_name: string | null;
  mcp_url: string | null;
  created_at: string;
  counts: {
    sites: number;
    templates: number;
    documents: number;
    entities: number;
    pages: number;
    pending_suggestions: number;
  };
}

type CreateMode = "core" | "unhcr" | "demo";

export default function KBInstancesPage() {
  const navigate = useNavigate();
  const [instances, setInstances] = useState<InstanceRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [mode, setMode] = useState<CreateMode>("core");
  const [busy, setBusy] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await kbGet<{ instances: InstanceRow[] }>("/instances");
      setInstances(data.instances);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const create = async (): Promise<InstanceRow | null> => {
    // The preset is chosen at creation and applied by the bootstrap, so there is
    // no second call to fix it up afterwards. A new instance always starts with
    // a working vocabulary: an empty ontology extracts nothing, so "empty" was
    // never a neutral option — it was a broken one.
    const created = await kbPost<{ instance: InstanceRow }>("/instances", {
      name: name || "Untitled knowledge base",
      description: description || null,
      seed_demo: mode === "demo",
      ontology_preset: mode === "demo" ? null : mode,
    });
    return created.instance;
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const created = await create();
      if (!created) return;
      setShowCreate(false);
      setName("");
      setDescription("");
      await load();
      navigate(`/kb/${created.id}`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const seedDemo = async () => {
    setBusy(true);
    setError(null);
    try {
      const data = await kbPost<{ instance: InstanceRow }>("/instances/seed-demo");
      await load();
      navigate(`/kb/${data.instance.id}`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const archive = async (row: InstanceRow) => {
    try {
      await kbPatch(`/instances/${row.id}`, { status: row.status === "archived" ? "active" : "archived" });
      await load();
    } catch (err: any) {
      setError(err.message);
    }
  };

  const remove = async (row: InstanceRow) => {
    if (!window.confirm(`Delete “${row.name}” and every document, graph node, suggestion and card it owns? This cannot be undone.`)) {
      return;
    }
    try {
      await kbDelete(`/instances/${row.id}?hard=true`);
      await load();
    } catch (err: any) {
      setError(err.message);
    }
  };

  return (
    <div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-3)", alignItems: "flex-end", marginBottom: "var(--space-4)" }}>
        <div style={{ flex: "1 1 24rem" }}>
          <h1 style={{ marginBottom: "var(--space-1)" }}>Knowledge Bases</h1>
          <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
            Build independent wiki-style knowledge bases from a curated document registry. Each
            instance owns its ontology, card templates, vector index, knowledge graph, and pages.
          </p>
        </div>
        <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
          <button type="button" className="ds-btn ds-btn--brand" onClick={seedDemo} disabled={busy}>
            <i className="fa-solid fa-wand-magic-sparkles" aria-hidden="true" />
            Seed demonstration instance
          </button>
          <button type="button" className="ds-btn ds-btn--secondary" onClick={() => setShowCreate((v) => !v)}>
            <i className="fa-solid fa-plus" aria-hidden="true" />
            New instance
          </button>
        </div>
      </div>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <div>
            <p className="ds-alert__title">Something went wrong</p>
            <p className="ds-alert__body">{error}</p>
          </div>
        </div>
      )}

      {showCreate && (
        <form className="ds-card" onSubmit={submit}>
          <div className="ds-card__header">
            <h2 className="ds-card__title">Create a knowledge base</h2>
            <p className="ds-card__description">
              Every instance starts with a working vocabulary, because an ontology with no types
              extracts nothing. You can replace or edit it later; nothing here is irreversible.
            </p>
          </div>
          <div className="ds-field">
            <label htmlFor="kb-name">Name</label>
            <input id="kb-name" className="ds-input" value={name} onChange={(e) => setName(e.target.value)} required />
          </div>
          <div className="ds-field">
            <label htmlFor="kb-desc">Description <span className="ds-field__hint">optional</span></label>
            <textarea id="kb-desc" rows={3} value={description} onChange={(e) => setDescription(e.target.value)} />
          </div>
          <fieldset className="ds-field" style={{ border: "none", padding: 0 }}>
            <legend style={{ fontWeight: 600, marginBottom: "var(--space-2)" }}>Starting point</legend>
            {[
              {
                key: "core",
                title: "Core starter ontology (default)",
                body:
                  "A general vocabulary — agents, places, activities, documents, policy, indicators, " +
                  "context — with a card template for each card-worthy type. Small enough to read, " +
                  "broad enough to extract.",
              },
              {
                key: "unhcr",
                title: "UNHCR ontology preset",
                body:
                  "The full authored HKO ontology (80+ types) and its six knowledge-card templates, " +
                  "for a deployment that is UNHCR.",
              },
              {
                key: "demo",
                title: "Full demonstration",
                body:
                  "The UNHCR preset, plus sample sites, candidates, ingested documents, graph, " +
                  "suggestions and cards.",
              },
            ].map((option) => (
              <label key={option.key} style={{ display: "flex", gap: "var(--space-2)", alignItems: "flex-start", marginBottom: "var(--space-2)" }}>
                <input type="radio" name="mode" checked={mode === option.key} onChange={() => setMode(option.key as CreateMode)} />
                <span>
                  <strong>{option.title}</strong>
                  <span className="ds-field__hint">{option.body}</span>
                </span>
              </label>
            ))}
          </fieldset>
          <div style={{ display: "flex", gap: "var(--space-2)" }}>
            <button type="submit" className="ds-btn ds-btn--primary" disabled={busy}>
              {busy ? "Creating…" : "Create instance"}
            </button>
            <button type="button" className="ds-btn ds-btn--ghost" onClick={() => setShowCreate(false)}>
              Cancel
            </button>
          </div>
        </form>
      )}

      {loading ? (
        <div className="ds-skeleton" style={{ height: "8rem" }} />
      ) : instances.length === 0 ? (
        <div className="ds-empty">
          <i className="fa-solid fa-database" aria-hidden="true" />
          <p>No knowledge bases yet.</p>
          <p>Create one, or seed the demonstration instance from the authored ontology and card template.</p>
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(20rem, 1fr))", gap: "var(--space-3)" }}>
          {instances.map((row) => (
            <article key={row.id} className="ds-card" style={{ marginBottom: 0, opacity: row.status === "archived" ? 0.72 : 1 }}>
              <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)", alignItems: "flex-start" }}>
                <div>
                  <h2 className="ds-card__title">{row.name}</h2>
                  <p className="ds-card__description">
                    {row.description || <span className="ds-field__hint">No description yet</span>}
                  </p>
                </div>
                <span className={`ds-badge ${statusTone(row.status)}`}>{row.status}</span>
              </div>

              {editingId === row.id && (
                <div style={{ margin: "var(--space-3) 0", paddingTop: "var(--space-3)", borderTop: "var(--border-width) solid var(--color-border)" }}>
                  <InstanceDetailsForm
                    instance={row}
                    compact
                    onSaved={async () => {
                      setEditingId(null);
                      await load();
                    }}
                    onCancel={() => setEditingId(null)}
                  />
                </div>
              )}
              <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", margin: "var(--space-3) 0" }}>
                <span className="ds-badge">ontology v{row.ontology_version}</span>
                <span className="ds-badge">{row.counts.documents} documents</span>
                <span className="ds-badge">{row.counts.entities} entities</span>
                <span className="ds-badge">{row.counts.pages} cards</span>
                <span className="ds-badge">{row.counts.pending_suggestions} pending</span>
              </div>
              <p className="ds-field__hint" style={{ marginTop: 0 }}>
                Database <code>{row.database_name || "provisioning…"}</code>
                {row.mcp_url ? <> · MCP <code>{row.mcp_url}</code></> : null}
              </p>
              <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
                <Link to={`/kb/${row.id}`} className="ds-btn ds-btn--primary ds-btn--sm">
                  Open
                </Link>
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={() => setEditingId(editingId === row.id ? null : row.id)}
                  aria-expanded={editingId === row.id}
                >
                  {editingId === row.id ? "Close editor" : "Edit details"}
                </button>
                <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => archive(row)}>
                  {row.status === "archived" ? "Restore" : "Archive"}
                </button>
                <button type="button" className="ds-btn ds-btn--danger ds-btn--sm" onClick={() => remove(row)}>
                  Delete
                </button>
              </div>
            </article>
          ))}
        </div>
      )}
    </div>
  );
}
