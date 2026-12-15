import React, { useMemo, useState } from "react";
import { kbPost } from "../kbApi";
import { GraphSourcePicker, OntologyFieldsPicker } from "./OntologyPickers";
import type { OntologyEntityType, OntologyRelationship } from "./OntologyPickers";
import type { ComplianceReport, TemplateSection } from "./TemplateEditor";
import type { KBInstance } from "../WorkspacePage";

/**
 * Guided creation of a card template, with the model's reasoning on display.
 *
 * The curator chooses a type and writes a short brief; the model proposes a
 * complete template — sections, word limits, instructions, mapped ontology
 * fields — and says *why* it chose that shape. The draft is normalised and
 * checked against the same compliance rules that gate a saved template before
 * it is shown. Nothing is created until the curator presses "Create template",
 * and they can edit every field or ask the model for a revision first.
 */

interface DraftSection extends TemplateSection {
  key: string;
  name: string;
  word_limit: number;
  instructions: string;
  fields: string[];
  graph_sources: string[];
  curation_note?: string;
  live?: boolean;
}

export interface DraftTemplate {
  entity_type: string;
  name: string;
  description: string;
  sections: DraftSection[];
  eligibility?: Record<string, any>;
}

interface DraftResponse {
  entity_type: string;
  draft: DraftTemplate | null;
  thinking: string;
  compliance: ComplianceReport | null;
  notes: string[];
  model: string | null;
  model_note: string | null;
  status: string;
}

export interface EntityTypeDef extends OntologyEntityType {
  name: string;
  label?: string;
  description?: string;
  properties?: Array<{ name: string; label?: string; datatype?: string; description?: string }>;
  relationships?: Array<{ name: string; label?: string; target?: string | null; inherited?: boolean }>;
}

export default function TemplateWizard({
  instance,
  entityTypes,
  ontologyRelationships,
  onCreated,
  onCancel,
}: {
  instance: KBInstance;
  entityTypes: EntityTypeDef[];
  ontologyRelationships?: OntologyRelationship[];
  onCreated: (message: string) => Promise<void> | void;
  onCancel: () => void;
}) {
  const [entityType, setEntityType] = useState(entityTypes[0]?.name || "");
  const [brief, setBrief] = useState("");
  const [draft, setDraft] = useState<DraftTemplate | null>(null);
  const [thinking, setThinking] = useState("");
  const [notes, setNotes] = useState<string[]>([]);
  const [modelNote, setModelNote] = useState<string | null>(null);
  const [model, setModel] = useState<string | null>(null);
  const [compliance, setCompliance] = useState<ComplianceReport | null>(null);
  const [feedback, setFeedback] = useState("");
  const [cardCode, setCardCode] = useState("");
  const [busy, setBusy] = useState<"draft" | "revise" | "create" | "check" | null>(null);
  const [error, setError] = useState<string | null>(null);

  const selectedType = entityTypes.find((type) => type.name === entityType);

  const refreshCompliance = async (next: DraftTemplate) => {
    try {
      const report = await kbPost<ComplianceReport>(
        `/instances/${instance.id}/templates/validate`,
        {
          entity_type: next.entity_type,
          name: next.name,
          sections: next.sections,
        }
      );
      setCompliance(report);
    } catch (err: any) {
      setError(err.message);
    }
  };

  const runDraft = async (payload: Record<string, unknown>) => {
    setError(null);
    setModelNote(null);
    setBusy(payload.previous ? "revise" : "draft");
    try {
      const response = await kbPost<DraftResponse>(
        `/instances/${instance.id}/templates/draft`,
        payload
      );
      setModel(response.model ?? null);
      setModelNote(response.model_note ?? null);
      setThinking(response.thinking || "");
      setNotes(response.notes || []);
      if (response.draft) {
        setDraft(response.draft);
        setCompliance(response.compliance ?? null);
      } else if (!payload.previous) {
        setDraft(null);
        setCompliance(null);
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(null);
    }
  };

  const draftWithAI = () =>
    runDraft({ entity_type: entityType, brief: brief.trim() || null });

  const reviseWithAI = () => {
    if (!draft || !feedback.trim()) return;
    void runDraft({
      entity_type: draft.entity_type,
      brief: brief.trim() || null,
      previous: draft,
      feedback: feedback.trim(),
    }).then(() => setFeedback(""));
  };

  const updateDraft = (patch: Partial<DraftTemplate>) => {
    if (!draft) return;
    const next = { ...draft, ...patch };
    setDraft(next);
    void refreshCompliance(next);
  };

  const updateSection = (index: number, patch: Partial<DraftSection>) => {
    if (!draft) return;
    const sections = draft.sections.map((section, i) =>
      i === index ? { ...section, ...patch } : section
    );
    updateDraft({ sections });
  };

  const addSection = () => {
    if (!draft) return;
    const sections = [
      ...draft.sections,
      {
        key: `section-${draft.sections.length + 1}`,
        name: "New section",
        word_limit: 400,
        instructions: "",
        fields: [],
        graph_sources: [],
        curation_note: "",
        live: false,
      },
    ];
    updateDraft({ sections });
  };

  const removeSection = (index: number) => {
    if (!draft) return;
    updateDraft({ sections: draft.sections.filter((_, i) => i !== index) });
  };

  const create = async () => {
    if (!draft || !compliance?.valid) return;
    setBusy("create");
    setError(null);
    try {
      const hasEligibility =
        draft.eligibility && Object.keys(draft.eligibility).length > 0;
      await kbPost(`/instances/${instance.id}/templates`, {
        entity_type: draft.entity_type,
        name: draft.name,
        description: draft.description || undefined,
        card_code: cardCode.trim() || undefined,
        sections: draft.sections,
        eligibility: hasEligibility ? draft.eligibility : undefined,
        is_default: false,
      });
      await onCreated(`Template “${draft.name}” created.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(null);
    }
  };

  const errors = compliance?.errors ?? [];
  const warnings = compliance?.warnings ?? [];
  const canCreate = Boolean(draft) && Boolean(compliance?.valid) && busy === null;

  return (
    <section className="ds-card" aria-label="Guided template creation">
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <h2 className="ds-card__title">
            <i className="fa-solid fa-wand-magic-sparkles" aria-hidden="true" /> Guided template creation
          </h2>
          <p className="ds-card__description">
            Choose an entity type and describe what the card should answer. The model drafts
            sections, instructions and field mappings — and explains its reasoning. You review and
            edit before anything is saved.
          </p>
        </div>
        <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={onCancel}>
          Close guide
        </button>
      </div>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(16rem, 1fr))", gap: "var(--space-2)", marginTop: "var(--space-3)" }}>
        <div className="ds-field">
          <label htmlFor="wizard-entity-type">Entity type</label>
          <select
            id="wizard-entity-type"
            value={entityType}
            onChange={(event) => setEntityType(event.target.value)}
            disabled={busy !== null}
          >
            <option value="">Choose…</option>
            {entityTypes.map((type) => (
              <option key={type.name} value={type.name}>
                {type.label || type.name}
              </option>
            ))}
          </select>
          {selectedType?.description && (
            <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
              {selectedType.description}
            </p>
          )}
          {(selectedType?.properties?.length || 0) + (selectedType?.relationships?.length || 0) > 0 && (
            <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
              {(selectedType?.properties?.length || 0)} propert{(selectedType?.properties?.length || 0) === 1 ? "y" : "ies"} ·{" "}
              {(selectedType?.relationships?.length || 0)} relationship(s) available in the picker below.
            </p>
          )}
        </div>
        <div className="ds-field">
          <label htmlFor="wizard-brief">
            What should this card answer? <span className="ds-field__hint">optional</span>
          </label>
          <textarea
            id="wizard-brief"
            rows={3}
            value={brief}
            onChange={(event) => setBrief(event.target.value)}
            disabled={busy !== null}
            placeholder="e.g. A donor relationship brief for proposal writers: who they are, what they fund, how decisions are made."
          />
        </div>
      </div>

      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginTop: "var(--space-2)" }}>
        <button
          type="button"
          className="ds-btn ds-btn--primary ds-btn--sm"
          onClick={draftWithAI}
          disabled={!entityType || busy !== null}
        >
          {busy === "draft" ? "Drafting…" : draft ? "Draft again" : "Draft with AI"}
        </button>
        {draft && (
          <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={onCancel}>
            Discard draft
          </button>
        )}
      </div>

      {modelNote && (
        <div className="ds-alert ds-alert--warning" role="status">
          <i className="fa-solid fa-circle-info" aria-hidden="true" />
          <p className="ds-alert__body">{modelNote}</p>
        </div>
      )}

      {draft && (
        <div style={{ marginTop: "var(--space-3)" }}>
          {thinking && (
            <div
              className="ds-card"
              style={{ background: "var(--color-surface-sunken)", marginBottom: "var(--space-3)" }}
              aria-label="AI reasoning"
            >
              <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", flexWrap: "wrap" }}>
                <h3 className="ds-card__title" style={{ margin: 0 }}>
                  AI reasoning
                </h3>
                <span className="ds-badge">opinion — review before saving</span>
                {model && <span className="ds-field__hint">{model}</span>}
              </div>
              <p style={{ margin: "var(--space-2) 0 0", whiteSpace: "pre-wrap" }}>{thinking}</p>
            </div>
          )}

          {notes.length > 0 && (
            <div className="ds-alert ds-alert--warning" role="note">
              <i className="fa-solid fa-circle-info" aria-hidden="true" />
              <div>
                <p className="ds-alert__body" style={{ margin: 0 }}>
                  <strong>Normalised before checking</strong>
                </p>
                <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                  {notes.map((note) => (
                    <li key={note} className="ds-field__hint">
                      {note}
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          )}

          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
            <div className="ds-field">
              <label htmlFor="wizard-template-name">Template name</label>
              <input
                id="wizard-template-name"
                value={draft.name}
                onChange={(event) => updateDraft({ name: event.target.value })}
              />
            </div>
            <div className="ds-field">
              <label htmlFor="wizard-card-code">
                Card code <span className="ds-field__hint">optional</span>
              </label>
              <input
                id="wizard-card-code"
                value={cardCode}
                onChange={(event) => setCardCode(event.target.value)}
                placeholder="generated if empty"
              />
            </div>
          </div>
          <div className="ds-field">
            <label htmlFor="wizard-template-desc">Description</label>
            <textarea
              id="wizard-template-desc"
              rows={2}
              value={draft.description}
              onChange={(event) => updateDraft({ description: event.target.value })}
            />
          </div>

          {draft.sections.map((section, index) => (
            <article
              key={`${section.key}-${index}`}
              style={{ border: "var(--border-width) solid var(--color-border)", padding: "var(--space-3)", marginBottom: "var(--space-2)" }}
            >
              <div style={{ display: "flex", gap: "var(--space-2)", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap" }}>
                <strong>
                  Section {index + 1}
                  {section.key ? <span className="ds-field__hint"> · {section.key}</span> : null}
                </strong>
                <button
                  type="button"
                  className="ds-btn ds-btn--ghost ds-btn--sm"
                  onClick={() => removeSection(index)}
                >
                  Remove
                </button>
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
                <div className="ds-field">
                  <label htmlFor={`wizard-section-name-${index}`}>Section name</label>
                  <input
                    id={`wizard-section-name-${index}`}
                    value={section.name}
                    onChange={(event) => updateSection(index, { name: event.target.value })}
                  />
                </div>
                <div className="ds-field">
                  <label htmlFor={`wizard-section-limit-${index}`}>Word limit</label>
                  <input
                    id={`wizard-section-limit-${index}`}
                    type="number"
                    min={0}
                    value={section.word_limit || ""}
                    onChange={(event) =>
                      updateSection(index, { word_limit: Number(event.target.value) || 0 })
                    }
                  />
                </div>
              </div>
              <div className="ds-field">
                <label htmlFor={`wizard-section-instructions-${index}`}>Instructions</label>
                <textarea
                  id={`wizard-section-instructions-${index}`}
                  rows={3}
                  value={section.instructions}
                  onChange={(event) => updateSection(index, { instructions: event.target.value })}
                />
              </div>
              <div className="ds-field">
                <label htmlFor={`wizard-section-sources-${index}`}>
                  Graph sources <span className="ds-field__hint">pick ontology types or add a custom source</span>
                </label>
                <GraphSourcePicker
                  entityTypes={entityTypes}
                  value={section.graph_sources}
                  onChange={(graph_sources) => updateSection(index, { graph_sources })}
                  idPrefix={`wizard-${index}`}
                />
              </div>
              <div className="ds-field">
                <label htmlFor={`wizard-section-fields-${index}`}>
                  Ontology fields this section may use
                </label>
                <OntologyFieldsPicker
                  entityType={draft.entity_type}
                  entityTypes={entityTypes}
                  relationships={ontologyRelationships}
                  value={section.fields}
                  onChange={(fields) => updateSection(index, { fields })}
                  idPrefix={`wizard-${index}`}
                />
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
                <div className="ds-field">
                  <label htmlFor={`wizard-section-curation-${index}`}>
                    Curation note <span className="ds-field__hint">optional</span>
                  </label>
                  <input
                    id={`wizard-section-curation-${index}`}
                    value={section.curation_note || ""}
                    onChange={(event) => updateSection(index, { curation_note: event.target.value })}
                  />
                </div>
                <label style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", marginTop: "1.4rem" }}>
                  <input
                    type="checkbox"
                    checked={Boolean(section.live)}
                    onChange={(event) => updateSection(index, { live: event.target.checked })}
                  />
                  <span>Live field (shown without re-approval)</span>
                </label>
              </div>
            </article>
          ))}

          <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={addSection}>
            <i className="fa-solid fa-plus" aria-hidden="true" /> Add section
          </button>

          {/* ---- compliance report ---- */}
          <div
            className="ds-card"
            style={{ background: "var(--color-surface-sunken)", marginTop: "var(--space-3)" }}
            aria-live="polite"
          >
            <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
              <strong>Compliance</strong>
              <span className={`ds-badge ${errors.length ? "ds-badge--danger" : "ds-badge--success"}`}>
                {errors.length ? `${errors.length} error(s)` : compliance ? "valid" : "checking…"}
              </span>
              {warnings.length > 0 && (
                <span className="ds-badge ds-badge--warning">{warnings.length} warning(s)</span>
              )}
              <span className="ds-field__hint">{draft.sections.length} sections</span>
            </div>
            {errors.length > 0 && (
              <ul style={{ margin: "var(--space-2) 0 0", paddingLeft: "1.2rem" }}>
                {errors.map((issue, index) => (
                  <li key={`we-${index}`} style={{ color: "var(--color-danger)" }}>
                    {issue.section ? <strong>{issue.section}: </strong> : null}
                    {issue.message}
                  </li>
                ))}
              </ul>
            )}
            {warnings.length > 0 && (
              <details style={{ marginTop: "var(--space-2)" }} open={warnings.length <= 3}>
                <summary style={{ cursor: "pointer" }}>
                  Warnings ({warnings.length}) — valid, but worth fixing
                </summary>
                <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                  {warnings.map((issue, index) => (
                    <li key={`ww-${index}`} style={{ color: "var(--color-text-secondary)" }}>
                      {issue.section ? <strong>{issue.section}: </strong> : null}
                      {issue.message}
                    </li>
                  ))}
                </ul>
              </details>
            )}
          </div>

          {/* ---- ask for a revision ---- */}
          <div className="ds-field" style={{ marginTop: "var(--space-3)" }}>
            <label htmlFor="wizard-feedback">
              Ask the AI for changes <span className="ds-field__hint">optional</span>
            </label>
            <textarea
              id="wizard-feedback"
              rows={2}
              value={feedback}
              onChange={(event) => setFeedback(event.target.value)}
              disabled={busy !== null}
              placeholder="e.g. add a section on funding history; shorten the overview to 250 words"
            />
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={reviseWithAI}
              disabled={busy !== null || !feedback.trim()}
              style={{ marginTop: "var(--space-2)" }}
            >
              {busy === "revise" ? "Revising…" : "Revise with AI"}
            </button>
          </div>

          <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginTop: "var(--space-3)" }}>
            <button
              type="button"
              className="ds-btn ds-btn--primary"
              onClick={create}
              disabled={!canCreate}
              title={compliance?.valid ? "Create this template" : "Fix compliance errors first"}
            >
              {busy === "create" ? "Creating…" : "Create template"}
            </button>
            <button type="button" className="ds-btn ds-btn--ghost" onClick={onCancel}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
