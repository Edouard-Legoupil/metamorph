import React, { useState } from "react";
import DesignAssistantPanel from "./DesignAssistantPanel";
import { GraphSourcePicker, OntologyFieldsPicker } from "./OntologyPickers";
import type { OntologyEntityType, OntologyRelationship } from "./OntologyPickers";
import { kbPatch, kbPost } from "../kbApi";
import type { KBInstance } from "../WorkspacePage";

/**
 * Template section editor with a live compliance gate.
 *
 * The rules live in the backend (`services/kb/compliance.py`) and are consulted on
 * every keystroke-shaped change, because a template that is only validated on
 * save teaches the curator nothing: they fix one error, submit, and meet the
 * next. Here the current report is always on screen, and saving is blocked while
 * any error stands.
 */

export interface TemplateSection {
  key: string;
  name: string;
  word_limit?: number;
  graph_sources?: string[];
  instructions?: string;
  curation_note?: string;
  fields?: Array<string | { name: string }>;
  live?: boolean;
}

export interface Template {
  id: string;
  entity_type: string;
  card_code: string;
  name: string;
  description: string | null;
  sections: TemplateSection[];
  ontology_version: number;
  version: number;
  updated_by: string | null;
  is_default: boolean;
}

export interface ComplianceIssue {
  code: string;
  message: string;
  section?: string;
}

export interface ComplianceImpact {
  code: string;
  message: string;
  removed_keys?: string[];
  added_keys?: string[];
  affected_cards?: Array<{ id: string; title: string }>;
  affected_count?: number;
}

export interface ComplianceReport {
  valid: boolean;
  errors: ComplianceIssue[];
  warnings: ComplianceIssue[];
  impact: ComplianceImpact[];
  summary: { sections: number; errors: number; warnings: number; impact: number };
}

function fieldName(field: string | { name: string }): string {
  return typeof field === "string" ? field : field.name;
}

const slug = (value: string) =>
  value
    .toLowerCase()
    .replace(/^\s*\d+(\.\d+)*[.)]?\s*/, "")
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "") || "section";

export default function TemplateEditor({
  instance,
  template,
  types,
  entityTypes,
  ontologyRelationships,
  onSaved,
  onCancel,
}: {
  instance: KBInstance;
  template: Template;
  types: Array<{ name: string; label: string }>;
  // The current ontology's entity types (with properties and relationships) and
  // declared relationships, used by the section pickers.
  entityTypes?: OntologyEntityType[];
  ontologyRelationships?: OntologyRelationship[];
  onSaved: (message: string) => Promise<void> | void;
  onCancel: () => void;
}) {
  const [name, setName] = useState(template.name);
  const [description, setDescription] = useState(template.description ?? "");
  const [entityType, setEntityType] = useState(template.entity_type);
  const [sections, setSections] = useState<TemplateSection[]>(
    JSON.parse(JSON.stringify(template.sections || []))
  );
  const [report, setReport] = useState<ComplianceReport | null>(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [openSection, setOpenSection] = useState<number | null>(0);
  // Full type definitions for the pickers. When the caller only passes
  // name/label (older call sites), the pickers still list the type names and the
  // current values remain editable through the chips.
  const pickerTypes: OntologyEntityType[] =
    entityTypes && entityTypes.length > 0
      ? entityTypes
      : types.map((type) => ({ name: type.name, label: type.label, properties: [], relationships: [] }));

  const check = async (next?: {
    name?: string;
    description?: string;
    entity_type?: string;
    sections?: TemplateSection[];
  }) => {
    const body = {
      entity_type: next?.entity_type ?? entityType,
      name: next?.name ?? name,
      sections: next?.sections ?? sections,
      template_id: template.id,
    };
    try {
      const response = await kbFetchCompliance(instance.id, body);
      setReport(response);
      if (!response.impact.length) setAcknowledged(false);
      setError(null);
    } catch (err: any) {
      setError(err.message);
    }
  };

  // Run once when the editor opens, so the current state is known immediately.
  React.useEffect(() => {
    check();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [template.id]);

  const updateSection = (index: number, patch: Partial<TemplateSection>) => {
    const next = sections.map((section, i) => (i === index ? { ...section, ...patch } : section));
    setSections(next);
    // Renaming regenerates the key only while the key is still the auto-derived
    // one; a key a curator has settled on is never silently rewritten.
    if (patch.name !== undefined) {
      const previous = sections[index];
      if (!previous.key || previous.key === slug(previous.name)) {
        next[index].key = slug(patch.name);
      }
    }
    void check({ sections: next });
  };

  const moveSection = (index: number, delta: number) => {
    const target = index + delta;
    if (target < 0 || target >= sections.length) return;
    const next = [...sections];
    [next[index], next[target]] = [next[target], next[index]];
    setSections(next);
    setOpenSection(target);
    void check({ sections: next });
  };

  const addSection = () => {
    const next = [
      ...sections,
      { key: `section-${sections.length + 1}`, name: "New section", word_limit: 400, instructions: "", graph_sources: [], fields: [] },
    ];
    setSections(next);
    setOpenSection(next.length - 1);
    void check({ sections: next });
  };

  const removeSection = (index: number) => {
    const next = sections.filter((_, i) => i !== index);
    setSections(next);
    setOpenSection(null);
    void check({ sections: next });
  };

  const save = async () => {
    if (!report?.valid) return;
    if (report.impact.length && !acknowledged) {
      setError("Confirm the impact on existing cards before saving.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await kbPatch<{ template: Template; cards_marked_stale: number; changed: boolean }>(
        `/instances/${instance.id}/templates/${template.id}`,
        {
          name,
          description,
          entity_type: entityType,
          sections,
          acknowledge_impact: acknowledged,
        }
      );
      const stale = result.cards_marked_stale || 0;
      await onSaved(
        result.changed
          ? `Template saved as version ${result.template.version}` +
              (stale ? `; ${stale} card(s) marked stale.` : ".")
          : "No changes to save."
      );
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const errors = report?.errors ?? [];
  const warnings = report?.warnings ?? [];
  const impact = report?.impact ?? [];
  const canSave = Boolean(report?.valid) && (!impact.length || acknowledged);

  return (
    <>
    <section className="ds-card" aria-label={`Edit ${template.name}`}>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <h2 className="ds-card__title">
            Edit {template.card_code} <span className="ds-badge">v{template.version}</span>
          </h2>
          <p className="ds-card__description">
            Changes are versioned. A template that is not compliant cannot be saved, and an edit
            that affects existing cards has to be acknowledged first.
          </p>
        </div>
        <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={onCancel}>
          Close editor
        </button>
      </div>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)", marginTop: "var(--space-3)" }}>
        <div className="ds-field">
          <label htmlFor={`tpl-name-${template.id}`}>Template name</label>
          <input
            id={`tpl-name-${template.id}`}
            value={name}
            onChange={(event) => {
              setName(event.target.value);
              void check({ name: event.target.value });
            }}
          />
        </div>
        <div className="ds-field">
          <label htmlFor={`tpl-type-${template.id}`}>
            Entity type <span className="ds-field__hint">the template attaches to this type</span>
          </label>
          <select
            id={`tpl-type-${template.id}`}
            value={entityType}
            onChange={(event) => {
              setEntityType(event.target.value);
              void check({ entity_type: event.target.value });
            }}
          >
            {types.map((type) => (
              <option key={type.name} value={type.name}>
                {type.label}
              </option>
            ))}
          </select>
        </div>
      </div>
      <div className="ds-field">
        <label htmlFor={`tpl-desc-${template.id}`}>Description</label>
        <textarea
          id={`tpl-desc-${template.id}`}
          rows={2}
          value={description}
          onChange={(event) => setDescription(event.target.value)}
        />
      </div>

      {/* ---- compliance report ---- */}
      <div
        className="ds-card"
        style={{ background: "var(--color-surface-sunken)", marginBottom: "var(--space-3)" }}
        aria-live="polite"
      >
        <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
          <strong>Compliance</strong>
          <span className={`ds-badge ${errors.length ? "ds-badge--danger" : "ds-badge--success"}`}>
            {errors.length ? `${errors.length} error(s)` : "valid"}
          </span>
          {warnings.length > 0 && <span className="ds-badge ds-badge--warning">{warnings.length} warning(s)</span>}
          {impact.length > 0 && <span className="ds-badge ds-badge--warning">{impact.length} impact(s)</span>}
          <span className="ds-field__hint">{report?.summary.sections ?? sections.length} sections</span>
        </div>

        {errors.length > 0 && (
          <ul style={{ margin: "var(--space-2) 0 0", paddingLeft: "1.2rem" }}>
            {errors.map((issue, index) => (
              <li key={`e-${index}`} style={{ color: "var(--color-danger)" }}>
                {issue.section ? <strong>{issue.section}: </strong> : null}
                {issue.message}
              </li>
            ))}
          </ul>
        )}
        {warnings.length > 0 && (
          <details style={{ marginTop: "var(--space-2)" }} open={warnings.length <= 3}>
            <summary style={{ cursor: "pointer" }}>Warnings ({warnings.length}) — valid, but worth fixing</summary>
            <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
              {warnings.map((issue, index) => (
                <li key={`w-${index}`} style={{ color: "var(--color-text-secondary)" }}>
                  {issue.section ? <strong>{issue.section}: </strong> : null}
                  {issue.message}
                </li>
              ))}
            </ul>
          </details>
        )}
        {impact.length > 0 && (
          <div className="ds-alert ds-alert--warning" style={{ marginTop: "var(--space-2)", marginBottom: 0 }}>
            <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
            <div>
              {impact.map((item, index) => (
                <p key={`i-${index}`} className="ds-alert__body">
                  {item.message}
                </p>
              ))}
              <label style={{ display: "flex", gap: "var(--space-2)", alignItems: "flex-start", marginTop: "var(--space-2)" }}>
                <input
                  type="checkbox"
                  checked={acknowledged}
                  onChange={(event) => setAcknowledged(event.target.checked)}
                />
                <span>
                  I understand existing cards are affected. Saving marks them <strong>stale</strong> so they
                  are reworked.
                </span>
              </label>
            </div>
          </div>
        )}
      </div>

      {/* ---- sections ---- */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "var(--space-2)", flexWrap: "wrap" }}>
        <h3 style={{ margin: 0 }}>Sections ({sections.length})</h3>
        <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={addSection}>
          <i className="fa-solid fa-plus" aria-hidden="true" /> Add section
        </button>
      </div>

      <ol style={{ listStyle: "none", margin: 0, padding: 0, marginTop: "var(--space-2)" }}>
        {sections.map((section, index) => {
          const sectionErrors = errors.filter((issue) => issue.section === section.name || issue.section === section.key);
          const open = openSection === index;
          return (
            <li key={`${section.key}-${index}`} style={{ border: "var(--border-width) solid var(--color-border)", marginBottom: "var(--space-2)" }}>
              <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", padding: "var(--space-2)", flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="ds-btn ds-btn--ghost ds-btn--sm"
                  aria-expanded={open}
                  onClick={() => setOpenSection(open ? null : index)}
                >
                  <i className={`fa-solid ${open ? "fa-chevron-down" : "fa-chevron-right"}`} aria-hidden="true" />{" "}
                  {section.name || "(unnamed)"}
                </button>
                {sectionErrors.length > 0 && <span className="ds-badge ds-badge--danger">{sectionErrors.length} error(s)</span>}
                <span className="ds-field__hint" style={{ marginLeft: "auto" }}>
                  {section.word_limit || 0} words · <code>{section.key}</code>
                </span>
                <div style={{ display: "flex", gap: "var(--space-1)" }}>
                  <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => moveSection(index, -1)} aria-label="Move up">
                    <i className="fa-solid fa-arrow-up" aria-hidden="true" />
                  </button>
                  <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => moveSection(index, 1)} aria-label="Move down">
                    <i className="fa-solid fa-arrow-down" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    className="ds-btn ds-btn--ghost ds-btn--sm"
                    onClick={() => removeSection(index)}
                    aria-label={`Remove ${section.name}`}
                  >
                    <i className="fa-solid fa-trash-can" aria-hidden="true" />
                  </button>
                </div>
              </div>

              {open && (
                <div style={{ padding: "0 var(--space-2) var(--space-2)" }}>
                  <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(13rem, 1fr))", gap: "var(--space-2)" }}>
                    <div className="ds-field">
                      <label>Name</label>
                      <input value={section.name} onChange={(event) => updateSection(index, { name: event.target.value })} />
                    </div>
                    <div className="ds-field">
                      <label>
                        Key <span className="ds-field__hint">URL and diff identity</span>
                      </label>
                      <input value={section.key} onChange={(event) => updateSection(index, { key: event.target.value })} />
                    </div>
                    <div className="ds-field">
                      <label>Word limit</label>
                      <input
                        type="number"
                        min={1}
                        value={section.word_limit ?? 0}
                        onChange={(event) => updateSection(index, { word_limit: Number(event.target.value) })}
                      />
                    </div>
                  </div>

                  <div className="ds-field">
                    <label>
                      Instructions <span className="ds-field__hint">what the generator must cover; this is the section's brief</span>
                    </label>
                    <textarea
                      rows={5}
                      value={section.instructions ?? ""}
                      onChange={(event) => updateSection(index, { instructions: event.target.value })}
                    />
                  </div>

                  <div className="ds-field">
                    <label>
                      Graph sources{" "}
                      <span className="ds-field__hint">
                        pick one or more ontology types, or add a custom source
                      </span>
                    </label>
                    <GraphSourcePicker
                      entityTypes={pickerTypes}
                      value={(section.graph_sources || []).map((source) => String(source))}
                      onChange={(graph_sources) =>
                        updateSection(index, { graph_sources })
                      }
                      idPrefix={`${template.card_code || template.id}-${index}`}
                    />
                  </div>

                  <div className="ds-field">
                    <label>
                      Ontology fields{" "}
                      <span className="ds-field__hint">
                        optional, strict: each must be a property or relationship of {entityType}
                      </span>
                    </label>
                    <OntologyFieldsPicker
                      entityType={entityType}
                      entityTypes={pickerTypes}
                      relationships={ontologyRelationships}
                      value={(section.fields || []).map(fieldName)}
                      onChange={(fields) => updateSection(index, { fields })}
                      idPrefix={`${template.card_code || template.id}-${index}`}
                    />
                  </div>

                  <div className="ds-field">
                    <label>Curation note <span className="ds-field__hint">guidance for the human reviewer</span></label>
                    <textarea
                      rows={2}
                      value={section.curation_note ?? ""}
                      onChange={(event) => updateSection(index, { curation_note: event.target.value })}
                    />
                  </div>

                  <label style={{ display: "flex", gap: "var(--space-2)", alignItems: "center" }}>
                    <input
                      type="checkbox"
                      checked={Boolean(section.live)}
                      onChange={(event) => updateSection(index, { live: event.target.checked })}
                    />
                    <span>Live section — display the graph value directly when one exists</span>
                  </label>
                </div>
              )}
            </li>
          );
        })}
      </ol>

      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
        <button type="button" className="ds-btn ds-btn--primary" onClick={save} disabled={busy || !canSave}>
          {busy ? "Saving…" : `Save as version ${(template.version || 1) + 1}`}
        </button>
        <button type="button" className="ds-btn ds-btn--ghost" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        {!canSave && (
          <span className="ds-field__hint">
            {errors.length
              ? "Fix the errors above to enable saving."
              : impact.length && !acknowledged
              ? "Confirm the impact on existing cards to enable saving."
              : ""}
          </span>
        )}
      </div>
    </section>
      <DesignAssistantPanel
        instance={instance}
        kind="template"
        document={{ entity_type: entityType, name, description, sections }}
      />
    </>
  );
}

/** Compliance is a pure computation; POST keeps it out of any GET cache. */
function kbFetchCompliance(
  instanceId: string,
  body: Record<string, unknown>
): Promise<ComplianceReport> {
  return kbPost<ComplianceReport>(`/instances/${instanceId}/templates/validate`, body);
}
