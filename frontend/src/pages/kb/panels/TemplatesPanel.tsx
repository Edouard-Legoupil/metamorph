import React, { useEffect, useState } from "react";
import { kbDownload, kbGet, kbPost, readFileText, statusTone } from "../kbApi";
import TemplateEditor, { type Template as EditorTemplate, type ComplianceReport } from "./TemplateEditor";
import TemplateWizard, { type EntityTypeDef } from "./TemplateWizard";
import type { OntologyRelationship } from "./OntologyPickers";
import type { KBInstance } from "../WorkspacePage";

interface ImportedTemplatePreview {
  index: number;
  name: string;
  entity_type: string;
  card_code: string;
  description?: string;
  sections: number;
  compliance: {
    valid: boolean;
    errors: Array<{ code: string; message: string; section?: string }>;
    warnings: Array<{ code: string; message: string; section?: string }>;
  };
}

interface ImportReport {
  valid: boolean;
  errors: string[];
  warnings: string[];
  templates: ImportedTemplatePreview[];
  created?: unknown[];
  created_count?: number;
  filename?: string | null;
}

interface Template {
  id: string;
  entity_type: string;
  card_code: string;
  name: string;
  description: string | null;
  sections: Array<{ key: string; name: string; word_limit?: number; graph_sources?: string[]; instructions?: string; curation_note?: string; fields?: string[]; live?: boolean }>;
  ontology_version: number;
  version: number;
  updated_by: string | null;
  is_default: boolean;
}

export default function TemplatesPanel({ instance, onChanged }: { instance: KBInstance; onChanged: () => Promise<void> }) {
  const [templates, setTemplates] = useState<Template[]>([]);
  const [types, setTypes] = useState<Array<{ name: string; label: string }>>([]);
  const [entityTypes, setEntityTypes] = useState<EntityTypeDef[]>([]);
  const [ontologyRelationships, setOntologyRelationships] = useState<OntologyRelationship[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [showWizard, setShowWizard] = useState(false);
  const [form, setForm] = useState({ entity_type: "", name: "", card_code: "", sections: "Overview | 400\nEvidence & Sources | 400" });
  const [editingId, setEditingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reports, setReports] = useState<Record<string, ComplianceReport>>({});
  const [importFile, setImportFile] = useState<{ filename: string; yaml: string } | null>(null);
  const [importReport, setImportReport] = useState<ImportReport | null>(null);
  const [importing, setImporting] = useState(false);

  const load = async () => {
    setLoading(true);
    try {
      const [templateData, ontology] = await Promise.all([
        kbGet<{ templates: Template[] }>(`/instances/${instance.id}/templates`),
        kbGet<{ ontology: any }>(`/instances/${instance.id}/ontology`),
      ]);
      setTemplates(templateData.templates);
      const ontologyTypes = ontology.ontology?.document?.entity_types || [];
      setEntityTypes(ontologyTypes);
      setOntologyRelationships(ontology.ontology?.document?.relationships || []);
      setTypes(ontologyTypes.map((t: any) => ({ name: t.name, label: t.label || t.name })));
      setError(null);
      if (!form.entity_type && ontology.ontology?.document?.entity_types?.length) {
        setForm((prev) => ({ ...prev, entity_type: ontology.ontology.document.entity_types[0].name }));
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, [instance.id]);

  const slug = (value: string) =>
    value.toLowerCase().replace(/^\s*\d+(\.\d+)*[.)]?\s*/, "").replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "section";

  const create = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const sections = form.sections
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => {
          const [namePart, limitPart] = line.split("|");
          const name = namePart.trim();
          return {
            key: slug(name),
            name,
            word_limit: Number(limitPart?.trim() || 0) || 400,
            graph_sources: [],
            instructions: "",
            fields: [],
          };
        });
      await kbPost(`/instances/${instance.id}/templates`, {
        entity_type: form.entity_type,
        name: form.name,
        card_code: form.card_code || undefined,
        sections,
        is_default: false,
      });
      setShowCreate(false);
      setForm({ entity_type: types[0]?.name || "", name: "", card_code: "", sections: "Overview | 400\nEvidence & Sources | 400" });
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const generateDefaults = async () => {
    setBusy(true);
    setError(null);
    try {
      await kbPost(`/instances/${instance.id}/templates/generate-defaults`);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const exportAll = async () => {
    setError(null);
    setNotice(null);
    try {
      const filename = await kbDownload(
        `/instances/${instance.id}/templates/export.yaml`,
        `${instance.slug || instance.id}-card-templates.yaml`
      );
      setNotice(`Exported ${templates.length} card template(s) to ${filename}.`);
    } catch (err: any) {
      setError(err.message);
    }
  };

  const exportOne = async (template: Template) => {
    setError(null);
    setNotice(null);
    try {
      const filename = await kbDownload(
        `/instances/${instance.id}/templates/${template.id}/export.yaml`,
        `${template.card_code}-template.yaml`
      );
      setNotice(`Exported “${template.name}” to ${filename}.`);
    } catch (err: any) {
      setError(err.message);
    }
  };

  const chooseImportFile = async (file: File | undefined) => {
    if (!file) return;
    setError(null);
    setNotice(null);
    setImportReport(null);
    setBusy(true);
    try {
      const yaml = await readFileText(file);
      const report = await kbPost<ImportReport>(
        `/instances/${instance.id}/templates/import`,
        { yaml, filename: file.name, dry_run: true }
      );
      setImportFile({ filename: file.name, yaml });
      setImportReport(report);
    } catch (err: any) {
      setError(err.message);
      setImportFile(null);
    } finally {
      setBusy(false);
    }
  };

  const confirmImport = async () => {
    if (!importFile) return;
    setImporting(true);
    setError(null);
    try {
      const result = await kbPost<ImportReport>(
        `/instances/${instance.id}/templates/import`,
        { yaml: importFile.yaml, filename: importFile.filename, dry_run: false }
      );
      const count = result.created_count ?? result.created?.length ?? 0;
      setNotice(`Imported ${count} card template(s) from ${importFile.filename}.`);
      setImportFile(null);
      setImportReport(null);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setImporting(false);
    }
  };

  /**
   * A compliance report, shown inline. The previous version raised window.alert
   * with a joined string, which hid the difference between an error and a
   * warning and could not be read alongside the template.
   */
  const validate = async (template: Template) => {
    setError(null);
    setNotice(null);
    try {
      const report = await kbPost<ComplianceReport>(`/instances/${instance.id}/templates/validate`, {
        entity_type: template.entity_type,
        name: template.name,
        sections: template.sections,
        template_id: template.id,
      });
      setReports((prev) => ({ ...prev, [template.id]: report }));
    } catch (err: any) {
      setError(err.message);
    }
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}
      {notice && (
        <div className="ds-alert ds-alert--success" role="status">
          <i className="fa-solid fa-circle-check" aria-hidden="true" />
          <p className="ds-alert__body">{notice}</p>
        </div>
      )}

      <div className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-3)", justifyContent: "space-between", alignItems: "flex-start" }}>
          <div>
            <h2 className="ds-card__title">Card templates</h2>
            <p className="ds-card__description">
              One template per entity type, or several. Sections map to ontology properties and relationships;
              validation rejects dangling references.
            </p>
          </div>
          <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={generateDefaults}
              disabled={busy}
              title="Create a default template for each card-worthy concrete type that has none"
            >
              Generate defaults
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={exportAll}
              disabled={busy || templates.length === 0}
              title="Download every card template definition as one YAML file"
            >
              <i className="fa-solid fa-download" aria-hidden="true" /> Export all (.yaml)
            </button>
            <input
              id="templates-import-input"
              type="file"
              accept=".yaml,.yml,application/yaml,text/yaml,text/plain"
              style={{ display: "none" }}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                chooseImportFile(file);
              }}
            />
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={() => document.getElementById("templates-import-input")?.click()}
              disabled={busy || importing}
              title="Validate and import knowledge card definitions from a .yaml file"
            >
              <i className="fa-solid fa-upload" aria-hidden="true" /> Import (.yaml)
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--primary ds-btn--sm"
              onClick={() => {
                setShowWizard((value) => !value);
                setShowCreate(false);
              }}
              aria-expanded={showWizard}
            >
              <i className="fa-solid fa-wand-magic-sparkles" aria-hidden="true" /> Create with AI guide
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={() => {
                setShowCreate((value) => !value);
                setShowWizard(false);
              }}
            >
              {showCreate ? "Close" : "New template"}
            </button>
          </div>
        </div>
      </div>

      {importReport && importFile && (
        <section className="ds-card" aria-label="Import card template preview">
          <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)", flexWrap: "wrap" }}>
            <div>
              <h3 className="ds-card__title">Import preview — {importFile.filename}</h3>
              <p className="ds-card__description">
                {importReport.templates.length} definition(s) parsed. Nothing is created until you confirm.
              </p>
            </div>
            <span className={`ds-badge ${importReport.valid ? "ds-badge--success" : "ds-badge--danger"}`}>
              {importReport.valid ? "valid" : `${importReport.errors.length} error(s)`}
            </span>
          </div>
          {importReport.errors.length > 0 && (
            <div className="ds-alert ds-alert--danger" role="alert">
              <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
              <div>
                <p className="ds-alert__body" style={{ margin: 0 }}>
                  <strong>This file cannot be imported.</strong>
                </p>
                <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                  {importReport.errors.map((problem, index) => (
                    <li key={`${index}-${problem}`}>{problem}</li>
                  ))}
                </ul>
              </div>
            </div>
          )}
          {importReport.templates.map((item) => (
            <article key={`${item.index}-${item.card_code}`} style={{ padding: "var(--space-2) 0", borderBottom: "var(--border-width) solid var(--color-border)" }}>
              <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", flexWrap: "wrap" }}>
                <strong>{item.name || "(unnamed template)"}</strong>
                <span className="ds-badge">{item.entity_type || "no type"}</span>
                <span className="ds-field__hint">{item.card_code} · {item.sections} section(s)</span>
                <span className={`ds-badge ${item.compliance.valid ? "ds-badge--success" : "ds-badge--danger"}`}>
                  {item.compliance.valid ? "compliant" : "not compliant"}
                </span>
              </div>
              {item.compliance.errors.length > 0 && (
                <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                  {item.compliance.errors.map((issue, index) => (
                    <li key={`e-${index}`} style={{ color: "var(--color-danger)" }}>{issue.message}</li>
                  ))}
                </ul>
              )}
              {item.compliance.warnings.length > 0 && (
                <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                  {item.compliance.warnings.map((issue, index) => (
                    <li key={`w-${index}`} className="ds-field__hint">{issue.message}</li>
                  ))}
                </ul>
              )}
            </article>
          ))}
          <div style={{ display: "flex", gap: "var(--space-2)", marginTop: "var(--space-2)", flexWrap: "wrap" }}>
            <button
              type="button"
              className="ds-btn ds-btn--primary ds-btn--sm"
              onClick={confirmImport}
              disabled={!importReport.valid || importing}
            >
              {importing
                ? "Importing…"
                : `Import ${importReport.templates.length} template(s)`}
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--ghost ds-btn--sm"
              onClick={() => {
                setImportFile(null);
                setImportReport(null);
              }}
              disabled={importing}
            >
              Cancel
            </button>
          </div>
        </section>
      )}

      {showWizard && (
        <TemplateWizard
          instance={instance}
          entityTypes={entityTypes}
          ontologyRelationships={ontologyRelationships}
          onCreated={async (message) => {
            setShowWizard(false);
            setNotice(message);
            await load();
            await onChanged();
          }}
          onCancel={() => setShowWizard(false)}
        />
      )}

      {showCreate && (
        <form className="ds-card" onSubmit={create}>
          <div className="ds-card__header">
            <h2 className="ds-card__title">New card template</h2>
            <p className="ds-card__description">Sections are one per line, formatted “Section name | word limit”.</p>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
            <div className="ds-field">
              <label>Entity type</label>
              <select value={form.entity_type} onChange={(e) => setForm({ ...form, entity_type: e.target.value })} required>
                <option value="">Choose…</option>
                {types.map((t) => <option key={t.name} value={t.name}>{t.label}</option>)}
              </select>
            </div>
            <div className="ds-field">
              <label>Template name</label>
              <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required placeholder="e.g. Settlement Profile Card" />
            </div>
            <div className="ds-field">
              <label>Card code <span className="ds-field__hint">optional</span></label>
              <input value={form.card_code} onChange={(e) => setForm({ ...form, card_code: e.target.value })} placeholder="e.g. KC-7" />
            </div>
          </div>
          <div className="ds-field">
            <label>Sections</label>
            <textarea rows={6} value={form.sections} onChange={(e) => setForm({ ...form, sections: e.target.value })} />
          </div>
          <button type="submit" className="ds-btn ds-btn--primary" disabled={busy}>
            {busy ? "Creating…" : "Create template"}
          </button>
        </form>
      )}

      {templates.length === 0 ? (
        <div className="ds-empty">
          <i className="fa-solid fa-table-columns" aria-hidden="true" />
          <p>No templates yet.</p>
          <p>Generate a default template for each card-worthy type, create one with the AI guide, or create one manually.</p>
        </div>
      ) : (
        <>
        {editingId && (() => {
          const editing = templates.find((row) => row.id === editingId);
          if (!editing) return null;
          return (
            <TemplateEditor
              instance={instance}
              template={editing as unknown as EditorTemplate}
              types={types}
              entityTypes={entityTypes}
              ontologyRelationships={ontologyRelationships}
              onSaved={async (message) => {
                setNotice(message);
                setEditingId(null);
                await load();
                await onChanged();
              }}
              onCancel={() => setEditingId(null)}
            />
          );
        })()}
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(22rem, 1fr))", gap: "var(--space-3)" }}>
          {templates.map((template) => (
            <article key={template.id} className="ds-card" style={{ marginBottom: 0 }}>
              <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)" }}>
                <div>
                  <h3 className="ds-card__title">{template.name}</h3>
                  <p className="ds-card__description">
                    {template.card_code} · {template.entity_type} · {template.sections.length} sections
                  </p>
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-1)", alignItems: "flex-end" }}>
                  <span className={`ds-badge ${template.is_default ? "ds-badge--success" : ""}`}>{template.is_default ? "default" : "custom"}</span>
                  <span className="ds-badge" title="Template revision">v{template.version ?? 1}</span>
                </div>
              </div>
              {template.description && <p style={{ color: "var(--color-text-secondary)" }}>{template.description}</p>}
              <details>
                <summary style={{ cursor: "pointer", fontWeight: 600 }}>Sections</summary>
                <ol style={{ paddingLeft: "1.2rem" }}>
                  {template.sections.map((section) => (
                    <li key={section.key} style={{ marginBottom: "var(--space-1)" }}>
                      <strong>{section.name}</strong>
                      {section.word_limit ? <span className="ds-badge" style={{ marginLeft: "var(--space-1)" }}>{section.word_limit} words</span> : null}
                      {section.live ? <span className="ds-badge ds-badge--info" style={{ marginLeft: "var(--space-1)" }}>live</span> : null}
                      {section.graph_sources?.length ? (
                        <div className="ds-field__hint">Sources: {section.graph_sources.join(" · ")}</div>
                      ) : null}
                    </li>
                  ))}
                </ol>
              </details>
              <div style={{ display: "flex", gap: "var(--space-2)", marginTop: "var(--space-2)", flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="ds-btn ds-btn--primary ds-btn--sm"
                  onClick={() => setEditingId(editingId === template.id ? null : template.id)}
                  aria-expanded={editingId === template.id}
                >
                  <i className="fa-solid fa-pen" aria-hidden="true" /> {editingId === template.id ? "Editing…" : "Edit"}
                </button>
                <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => validate(template)}>
                  Check compliance
                </button>
                <button
                  type="button"
                  className="ds-btn ds-btn--ghost ds-btn--sm"
                  onClick={() => exportOne(template)}
                  title="Download this card template definition as a YAML (.yaml) file"
                >
                  <i className="fa-solid fa-download" aria-hidden="true" /> Export .yaml
                </button>
              </div>
              {template.updated_by && (
                <p className="ds-field__hint" style={{ marginBottom: 0 }}>
                  Last edited by {template.updated_by}
                </p>
              )}

              {reports[template.id] && (
                <div style={{ marginTop: "var(--space-2)", borderTop: "var(--border-width) solid var(--color-border)", paddingTop: "var(--space-2)" }}>
                  <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap", alignItems: "center" }}>
                    <span className={`ds-badge ${reports[template.id].valid ? "ds-badge--success" : "ds-badge--danger"}`}>
                      {reports[template.id].valid ? "compliant" : `${reports[template.id].errors.length} error(s)`}
                    </span>
                    {reports[template.id].warnings.length > 0 && (
                      <span className="ds-badge ds-badge--warning">{reports[template.id].warnings.length} warning(s)</span>
                    )}
                  </div>
                  {reports[template.id].errors.slice(0, 4).map((issue, index) => (
                    <p key={`err-${index}`} className="ds-field__hint" style={{ color: "var(--color-danger)", margin: "var(--space-1) 0 0" }}>
                      {issue.message}
                    </p>
                  ))}
                  {reports[template.id].warnings.slice(0, 3).map((issue, index) => (
                    <p key={`warn-${index}`} className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                      {issue.message}
                    </p>
                  ))}
                </div>
              )}
            </article>
          ))}
        </div>
        </>
      )}
    </div>
  );
}
