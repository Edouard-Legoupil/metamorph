import React, { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { kbDelete, kbGet, kbPatch, kbPost, readFileText, statusTone } from "./kbApi";
import InstanceDetailsForm from "./InstanceDetailsForm";
import { useFeedback } from "../../components/Feedback";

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
  // One address per knowledge base: /<slug>/api/v1, /<slug>/mcp, /<slug>/redoc
  // (`slug` is declared above.)
  // On-disk size of the instance database, from PostgreSQL. Null while the
  // database is still provisioning.
  disk_size_bytes: number | null;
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

type CreateMode = "core" | "blank" | "ttl" | "demo";

/** The shape returned by POST /ontology/validate. */
interface OntologyValidation {
  valid: boolean;
  errors: string[];
  warnings: string[];
  stats: {
    entity_types?: number;
    relationships?: number;
    datatype_properties?: number;
    concept_schemes?: number;
  };
  // Concrete types a default card template would be generated for.
  template_types?: string[];
  summary?: {
    name?: string | null;
    version?: string | null;
    source?: string | null;
    namespace?: string | null;
    description?: string | null;
    entity_types?: Array<{ name: string; label?: string; parent?: string | null; properties?: number }>;
    relationships?: Array<{ name: string; from?: string | null; to?: string | null }>;
  };
}

/** Bytes as a short human size. Null means "not provisioned yet", not zero. */
function formatBytes(value: number | null | undefined): string {
  if (value == null) return "—";
  if (value < 1024) return `${value} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let size = value / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  // One decimal below 10, none above: "3.4 MB" is useful, "148.2 MB" is noise.
  return `${size < 10 ? size.toFixed(1) : Math.round(size)} ${units[unit]}`;
}

/** Absolute URL for anything on this origin, so a copied link is usable. */
function absolute(path: string): string {
  return typeof window === "undefined" ? path : `${window.location.origin}${path}`;
}

export default function KBInstancesPage() {
  const navigate = useNavigate();
  const feedback = useFeedback();
  const [instances, setInstances] = useState<InstanceRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [mode, setMode] = useState<CreateMode>("core");
  const [busy, setBusy] = useState(false);
  // The uploaded ontology: its text is sent back on create, and the validation
  // report is what lets the submit button allow it.
  const [ttlText, setTtlText] = useState("");
  const [ttlFileName, setTtlFileName] = useState<string | null>(null);
  const [ttlReport, setTtlReport] = useState<OntologyValidation | null>(null);
  const [ttlBusy, setTtlBusy] = useState(false);
  // Generating default card templates for an uploaded ontology is an explicit
  // choice, off by default: the ontology's types are the curator's own and up
  // to 24 generic templates is not obviously what they want.
  const [generateTemplates, setGenerateTemplates] = useState(false);
  // A one-line confirmation: duplicating and copy-link both need to say what
  // happened, and neither is worth a modal.
  const [notice, setNotice] = useState<string | null>(null);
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

  const validateTtl = async (file: File | undefined) => {
    if (!file) return;
    setTtlBusy(true);
    setTtlReport(null);
    setError(null);
    try {
      const text = await readFileText(file);
      setTtlText(text);
      setTtlFileName(file.name);
      const report = await kbPost<OntologyValidation>("/ontology/validate", {
        ttl: text,
        filename: file.name,
      });
      setTtlReport(report);
    } catch (err: any) {
      setError(err.message);
      setTtlText("");
      setTtlFileName(null);
    } finally {
      setTtlBusy(false);
    }
  };

  const create = async (): Promise<InstanceRow | null> => {
    // The preset (or the uploaded Turtle ontology) is chosen at creation and
    // applied by the bootstrap, so there is no second call to fix it up
    // afterwards. "blank" is a real choice: no types, no templates, no preset.
    const payload: Record<string, unknown> = {
      name: name || "Untitled knowledge base",
      description: description || null,
      seed_demo: mode === "demo",
      ontology_preset: mode === "core" ? "core" : mode === "blank" ? "empty" : null,
    };
    if (mode === "ttl") {
      if (!ttlText || !ttlReport?.valid) {
        throw new Error("Choose a valid .ttl ontology file before creating the instance.");
      }
      payload.ontology_ttl = ttlText;
      payload.generate_templates = generateTemplates;
    }
    const created = await kbPost<{ instance: InstanceRow }>("/instances", payload);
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
      setMode("core");
      setTtlText("");
      setTtlFileName(null);
      setTtlReport(null);
      setGenerateTemplates(false);
      await load();
      navigate(`/kb/${created.id}`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const duplicate = async (row: InstanceRow) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const created = await kbPost<{ instance: InstanceRow }>(`/instances/${row.id}/duplicate`, {
        name: `${row.name} (copy)`,
      });
      await load();
      setNotice(`Created ${created.instance.name} — same ontology, templates and sources.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const copyLink = async (path: string) => {
    const url = absolute(path);
    try {
      await navigator.clipboard.writeText(url);
      setNotice(`Link copied: ${url}`);
    } catch {
      // Clipboard access needs a secure context; say the URL rather than
      // pretending the copy worked.
      setNotice(`Copy this link: ${url}`);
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
    const ok = await feedback.confirm({
      title: `Delete “${row.name}”?`,
      body: "This deletes every document, graph node, suggestion and card it owns. This cannot be undone.",
      confirmLabel: "Delete permanently",
      danger: true,
    });
    if (!ok) return;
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
              Start from a starter vocabulary, an uploaded Turtle ontology, or a blank knowledge base.
              You can replace or edit the ontology later; nothing here is irreversible.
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
                key: "blank",
                title: "Blank knowledge base",
                body:
                  "No ontology and no card templates. Start from nothing and upload a .ttl or add " +
                  "types in the Ontology panel — a blank instance extracts nothing until an ontology exists.",
              },
              {
                key: "ttl",
                title: "Upload my own ontology (.ttl)",
                body:
                  "A Turtle ontology file you provide. It is validated before the instance is created: " +
                  "class declarations, relationship targets, duplicate names and syntax are checked.",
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
                <input
                  type="radio"
                  name="mode"
                  checked={mode === option.key}
                  onChange={() => {
                    setMode(option.key as CreateMode);
                    setError(null);
                  }}
                />
                <span>
                  <strong>{option.title}</strong>
                  <span className="ds-field__hint">{option.body}</span>
                </span>
              </label>
            ))}
          </fieldset>
          {mode === "ttl" && (
            <div className="ds-field">
              <label htmlFor="kb-ontology-ttl">Turtle ontology file (.ttl)</label>
              <input
                id="kb-ontology-ttl"
                type="file"
                accept=".ttl,.turtle,text/turtle"
                onChange={(event) => validateTtl(event.target.files?.[0])}
                disabled={busy || ttlBusy}
              />
              <p className="ds-field__hint">
                The file is read and validated before the instance is created — an invalid file is
                not imported partially.
              </p>
              {ttlBusy && (
                <p className="ds-field__hint" role="status">
                  Validating {ttlFileName || "file"}…
                </p>
              )}
              {ttlReport?.valid && (
                <div className="ds-alert ds-alert--success" role="status" style={{ marginTop: "var(--space-2)", marginBottom: 0 }}>
                  <i className="fa-solid fa-circle-check" aria-hidden="true" />
                  <div>
                    <p className="ds-alert__body" style={{ margin: 0 }}>
                      <strong>Valid Turtle ontology.</strong>{" "}
                      {ttlReport.summary?.name || ttlFileName} — {ttlReport.stats.entity_types ?? 0}{" "}
                      entity types, {ttlReport.stats.relationships ?? 0} relationships,{" "}
                      {ttlReport.stats.datatype_properties ?? 0} properties.
                    </p>
                    {(ttlReport.summary?.entity_types?.length ?? 0) > 0 && (
                      <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                        Types:{" "}
                        {ttlReport.summary!.entity_types!.slice(0, 12).map((t) => t.label || t.name).join(", ")}
                        {ttlReport.summary!.entity_types!.length > 12
                          ? ` … +${ttlReport.summary!.entity_types!.length - 12} more`
                          : ""}
                      </p>
                    )}
                    {ttlReport.warnings.length > 0 && (
                      <ul className="ds-field__hint" style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                        {ttlReport.warnings.slice(0, 6).map((warning) => (
                          <li key={warning}>{warning}</li>
                        ))}
                        {ttlReport.warnings.length > 6 && (
                          <li>+{ttlReport.warnings.length - 6} more warning(s).</li>
                        )}
                      </ul>
                    )}
                  </div>
                </div>
              )}
              {ttlReport?.valid && (
                <label
                  htmlFor="kb-generate-templates"
                  style={{ display: "flex", gap: "var(--space-2)", alignItems: "flex-start", marginTop: "var(--space-3)" }}
                >
                  <input
                    id="kb-generate-templates"
                    type="checkbox"
                    checked={generateTemplates}
                    onChange={(event) => setGenerateTemplates(event.target.checked)}
                    disabled={(ttlReport.template_types || []).length === 0}
                  />
                  <span>
                    <strong>
                      Generate default card templates
                      {(ttlReport.template_types || []).length > 0
                        ? ` for ${ttlReport.template_types!.length} concrete type${
                            ttlReport.template_types!.length === 1 ? "" : "s"
                          }`
                        : ""}
                    </strong>
                    {(ttlReport.template_types || []).length > 0 && (
                      <span className="ds-field__hint">
                        {" "}
                        {ttlReport.template_types!.slice(0, 8).join(", ")}
                        {ttlReport.template_types!.length > 8
                          ? ` … +${ttlReport.template_types!.length - 8} more`
                          : ""}
                      </span>
                    )}
                    <span className="ds-field__hint" style={{ display: "block" }}>
                      Optional and off by default. A card suggestion needs a template; without one,
                      card suggestions are not proposed for these types. You can also create templates
                      later in Card templates — with the guided AI assistant or as defaults.
                    </span>
                  </span>
                </label>
              )}
              {ttlReport && !ttlReport.valid && (
                <div className="ds-alert ds-alert--danger" role="alert" style={{ marginTop: "var(--space-2)", marginBottom: 0 }}>
                  <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
                  <div>
                    <p className="ds-alert__body" style={{ margin: 0 }}>
                      <strong>This ontology cannot be used.</strong> Fix the following and upload it again:
                    </p>
                    <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                      {ttlReport.errors.map((problem) => (
                        <li key={problem}>{problem}</li>
                      ))}
                    </ul>
                  </div>
                </div>
              )}
            </div>
          )}
          <div style={{ display: "flex", gap: "var(--space-2)" }}>
            <button
              type="submit"
              className="ds-btn ds-btn--primary"
              disabled={busy || (mode === "ttl" && (ttlBusy || !ttlReport?.valid))}
            >
              {busy ? "Creating…" : "Create instance"}
            </button>
            <button type="button" className="ds-btn ds-btn--ghost" onClick={() => setShowCreate(false)}>
              Cancel
            </button>
          </div>
        </form>
      )}

      {notice && (
        <p className="ds-field__hint" role="status" style={{ marginBottom: "var(--space-3)" }}>
          {notice}{" "}
          <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setNotice(null)}>
            Dismiss
          </button>
        </p>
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
                <span
                  className="ds-badge"
                  title="On-disk size of this knowledge base's own database, indexes included"
                >
                  <i className="fa-solid fa-hard-drive" aria-hidden="true" /> {formatBytes(row.disk_size_bytes)}
                </span>
              </div>

              {/* One address per knowledge base. The API and the MCP server are
                  both reachable under this slug, on the same origin, so a link
                  can be handed to a person or an agent without a port number. */}
              <p className="ds-field__hint" style={{ marginTop: 0 }}>
                <a href={`/${row.slug}/redoc`} target="_blank" rel="noreferrer">
                  <i className="fa-solid fa-book" aria-hidden="true" /> API documentation
                </a>{" "}
                · <code>/{row.slug}/api/v1</code> · <code>/{row.slug}/mcp</code>
              </p>
              <p className="ds-field__hint" style={{ marginTop: 0 }}>
                Database <code>{row.database_name || "provisioning…"}</code>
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
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={() => duplicate(row)}
                  disabled={busy}
                  title="Same ontology, card templates and sources; no documents or cards"
                >
                  Duplicate
                </button>
                <button
                  type="button"
                  className="ds-btn ds-btn--ghost ds-btn--sm"
                  onClick={() => copyLink(`/kb/${row.id}`)}
                >
                  Copy link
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
