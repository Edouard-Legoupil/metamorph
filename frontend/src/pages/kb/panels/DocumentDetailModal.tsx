import React, { useCallback, useEffect, useMemo, useState } from "react";
import Markdown from "markdown-to-jsx";
import { kbGet, kbPatch, kbPost, kbPut, statusTone, formatDate, shortHash } from "../kbApi";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "../../../components/ui/dialog";
import type { KBInstance } from "../WorkspacePage";
import { useFeedback } from "../../../components/Feedback";

/**
 * Document ingestion details.
 *
 * A modal rather than an inline row expansion: the extraction record is a
 * table of triples, properties and rejections, and a curator compares it with
 * the extracted Markdown while tuning parameters for this one document. The
 * modal holds both, plus the per-document extraction overrides and a re-run
 * action that writes the new facts to the graph.
 */

export interface MetadataField {
  key: string;
  label: string;
  value: unknown;
  group: "inherited" | "created";
  link?: string | null;
  mono?: boolean;
  detail?: unknown;
}

export interface EvidenceFields {
  evidence?: string | null;
  evidence_status?: string | null;
  evidence_method?: string | null;
  chunk_index?: number | null;
  origin?: string | null;
}

export interface ExtractionTriple extends EvidenceFields {
  subject: string;
  subject_type?: string;
  predicate: string;
  object: string;
  object_type?: string;
  confidence?: number;
}

export interface ExtractionProperty extends EvidenceFields {
  entity: string;
  entity_type?: string;
  property: string;
  value: string;
  datatype?: string;
  fact_date?: string | null;
  valid_from?: string | null;
  valid_until?: string | null;
  confidence?: number;
}

export interface ExtractionEntity extends EvidenceFields {
  name: string;
  entity_type?: string;
  confidence?: number;
  basis?: string;
}

export interface ExtractionRejection {
  kind?: string;
  name?: string;
  entity_type?: string;
  reason?: string;
  /** Structured rejection code (generic_name, evidence_not_found, ...). */
  code?: string;
  /** The extracted candidate, stored so a wrong rejection can be restored. */
  candidate?: Record<string, any>;
  /** Older records may still restore an entity rejection without the payload. */
  restorable?: boolean;
}

export interface ChunkRecord {
  chunk_index: number;
  position: number;
  heading?: string;
  chars: number;
  status: string;
  entities: number;
  triples: number;
  properties: number;
}

export interface ExtractionCoverage {
  chunks?: number;
  chunks_read?: number;
  chars_total?: number;
  chars_read?: number;
  coverage?: number;
  truncated?: boolean;
  stopped_for_time?: boolean;
  numeric_spans?: number;
  chunk_records?: ChunkRecord[];
}

export interface ExtractionHistoryRow {
  version?: number;
  at?: string;
  actor?: string;
  status?: string;
  method?: string;
  stats?: Record<string, number>;
  coverage?: Omit<ExtractionCoverage, "chunk_records">;
  degraded?: string | null;
  error?: string;
  overrides?: Record<string, unknown>;
}

export interface GraphRegistration {
  at?: string;
  actor?: string;
  extraction_version?: number;
  entities?: number;
  relationships?: number;
  relationships_seen?: number;
  withheld?: { entities?: number; triples?: number; properties?: number };
  declared?: { triples?: number; properties?: number; entities?: number };
}

export interface ExtractionDetail {
  state: string;
  version: number;
  error?: string | null;
  indexed?: boolean;
  method?: string | null;
  degraded?: string | null;
  language?: string | null;
  language_supported?: boolean;
  stats?: Record<string, number>;
  coverage?: ExtractionCoverage;
  overrides?: Record<string, any>;
  effective_params?: Record<string, any>;
  triples?: ExtractionTriple[];
  properties?: ExtractionProperty[];
  entities?: ExtractionEntity[];
  rejected?: ExtractionRejection[];
  unmapped?: Array<{ kind?: string; label?: string; entity_type?: string }>;
  history?: ExtractionHistoryRow[];
  graph_registration?: GraphRegistration | null;
}

export interface ExtractionParamSpec {
  key: string;
  type: "enum" | "int" | "float" | "bool" | string;
  default?: unknown;
  description?: string;
  min?: number | null;
  max?: number | null;
  choices?: string[] | null;
  /** True when 0 / "auto" means "derive per document" rather than a literal value. */
  auto?: boolean;
}

export interface AdviceCheck {
  key: string;
  label: string;
  status: "ok" | "warning" | "attention" | string;
  value: string;
  detail?: string;
  look_at?: string;
}

export interface AdviceRecommendation {
  key: string;
  priority: "high" | "medium" | "low" | string;
  title: string;
  reason: string;
  instruction: string;
  params?: Record<string, any>;
  look_at?: string;
}

export interface IngestionAdvice {
  verdict: "healthy" | "attention" | "degraded" | string;
  headline: string;
  checks: AdviceCheck[];
  recommendations: AdviceRecommendation[];
  recommended_params: Record<string, any>;
  what_to_look_at: string[];
}

export interface DocumentProcessResult {
  document_id?: string;
  action?: string;
  extraction?: {
    version?: number;
    method?: string | null;
    stats?: Record<string, number>;
    indexed?: boolean;
    state?: string;
    degraded?: string | null;
    error?: string | null;
  };
  advice?: IngestionAdvice;
}

export interface DocumentMappingRow {
  id: string;
  run_id: string;
  component_id: string;
  component_code?: string | null;
  component_title?: string | null;
  score: number;
  band: string;
  reasoning?: string | null;
  evidence?: { quote?: string; verified?: boolean | null; reason?: string | null };
  model?: string | null;
}

const MAPPING_BAND_TONE: Record<string, string> = {
  FUNDAMENTAL: "ds-badge--success",
  RELEVANT: "ds-badge--success",
  PERIPHERAL: "ds-badge--warning",
  NOT_RELEVANT: "",
};

export interface DocumentDetailResponse {
  document: {
    id: string;
    title: string;
    status: string;
    content_type?: string;
    version?: number;
    content_hash?: string;
    content_text?: string | null;
    snippet?: string | null;
    canonical_url?: string;
    extraction_params?: Record<string, any>;
  };
  extraction?: ExtractionDetail;
  extraction_param_specs?: ExtractionParamSpec[];
  advice?: IngestionAdvice;
  metadata?: {
    inherited: MetadataField[];
    created: MetadataField[];
    sources: Array<{ site_id: string | null; site_name: string | null; url: string | null; reference_kind?: string | null }>;
    site: string | null;
    graph?: { entities_in_graph: number; entity_types: string[] };
  };
}

function percent(value: number | undefined): string {
  if (value === undefined || value === null || Number.isNaN(value)) return "—";
  return `${Math.round(value * 100)}%`;
}

function StatChip({ label, value, tone }: { label: string; value: React.ReactNode; tone?: string }) {
  return (
    <span className={`ds-badge ${tone || ""}`}>
      {label}: {value}
    </span>
  );
}

const ADVICE_STATUS_TONE: Record<string, string> = {
  ok: "ds-badge--success",
  warning: "ds-badge--warning",
  attention: "ds-badge--danger",
};

const ADVICE_VERDICT_TONE: Record<string, string> = {
  healthy: "ds-badge--success",
  attention: "ds-badge--warning",
  degraded: "ds-badge--danger",
};

const PRIORITY_TONE: Record<string, string> = {
  high: "ds-badge--danger",
  medium: "ds-badge--warning",
  low: "",
};

/**
 * Deterministic ingestion report: what the run achieved, what needs attention,
 * parameter suggestions that can be loaded into the form, and the exact parts
 * of the extraction record to inspect. Shown both in the document modal and in
 * the completion view of the processing job.
 */
function AdviceReport({
  advice,
  onApplyParams,
  title = "Ingestion report",
}: {
  advice: IngestionAdvice;
  onApplyParams?: (params: Record<string, any>) => void;
  title?: string;
}) {
  const recommendedKeys = Object.keys(advice.recommended_params || {});
  return (
    <section aria-label={title} style={{ marginBottom: "var(--space-3)" }}>
      <div style={{ display: "flex", alignItems: "center", gap: "var(--space-2)", flexWrap: "wrap" }}>
        <h3 style={{ margin: 0 }}>{title}</h3>
        <span className={`ds-badge ${ADVICE_VERDICT_TONE[advice.verdict] || ""}`}>{advice.verdict}</span>
      </div>
      <p style={{ margin: "var(--space-1) 0 var(--space-2)" }}>{advice.headline}</p>

      {advice.checks?.length > 0 && (
        <ul style={{ listStyle: "none", padding: 0, margin: "0 0 var(--space-3)", display: "grid", gap: "var(--space-1)" }}>
          {advice.checks.map((check) => (
            <li key={check.key} style={{ display: "flex", gap: "var(--space-2)", alignItems: "baseline", flexWrap: "wrap" }}>
              <span className={`ds-badge ${ADVICE_STATUS_TONE[check.status] || ""}`}>{check.status}</span>
              <strong>{check.label}:</strong> <span>{check.value}</span>
              {check.detail && <span className="ds-field__hint">{check.detail}</span>}
            </li>
          ))}
        </ul>
      )}

      {advice.what_to_look_at?.length > 0 && (
        <div style={{ marginBottom: "var(--space-3)" }}>
          <h4 style={{ margin: "0 0 var(--space-1)" }}>What to look at</h4>
          <ol style={{ margin: 0, paddingLeft: "1.2rem" }}>
            {advice.what_to_look_at.map((item, index) => (
              <li key={`${item}-${index}`}>{item}</li>
            ))}
          </ol>
        </div>
      )}

      {advice.recommendations?.length > 0 && (
        <div>
          <h4 style={{ margin: "0 0 var(--space-1)" }}>Recommended actions</h4>
          <ul style={{ listStyle: "none", padding: 0, margin: 0, display: "grid", gap: "var(--space-2)" }}>
            {advice.recommendations.map((rec) => (
              <li key={rec.key} className="ds-card" style={{ padding: "var(--space-2)" }}>
                <div style={{ display: "flex", alignItems: "baseline", gap: "var(--space-2)", flexWrap: "wrap" }}>
                  <span className={`ds-badge ${PRIORITY_TONE[rec.priority] || ""}`}>{rec.priority}</span>
                  <strong>{rec.title}</strong>
                </div>
                <p style={{ margin: "var(--space-1) 0" }}>{rec.reason}</p>
                <p className="ds-field__hint" style={{ margin: "0 0 var(--space-1)" }}>{rec.instruction}</p>
                {rec.params && Object.keys(rec.params).length > 0 && (
                  <div style={{ display: "flex", alignItems: "center", gap: "var(--space-2)", flexWrap: "wrap" }}>
                    <code>
                      {Object.entries(rec.params)
                        .map(([key, value]) => `${key}=${String(value)}`)
                        .join(", ")}
                    </code>
                    {onApplyParams && (
                      <button
                        type="button"
                        className="ds-btn ds-btn--secondary ds-btn--sm"
                        onClick={() => onApplyParams(rec.params || {})}
                      >
                        Use these values in the form
                      </button>
                    )}
                  </div>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {recommendedKeys.length > 0 && onApplyParams && (
        <div style={{ marginTop: "var(--space-2)" }}>
          <button
            type="button"
            className="ds-btn ds-btn--primary ds-btn--sm"
            onClick={() => onApplyParams(advice.recommended_params)}
          >
            Apply recommended parameters ({recommendedKeys.length})
          </button>
        </div>
      )}
    </section>
  );
}

function ErrorOrNotice({ error, notice }: { error?: string | null; notice?: string | null }) {
  if (!error && !notice) return null;
  return (
    <>
      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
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
    </>
  );
}

function MetadataBlock({ metadata }: { metadata: NonNullable<DocumentDetailResponse["metadata"]> }) {
  return (
    <details style={{ marginTop: "var(--space-2)" }}>
      <summary style={{ cursor: "pointer" }}>Document metadata</summary>
      <div style={{ marginTop: "var(--space-2)" }}>
        {(
          [
            ["inherited", "Inherited from the source"],
            ["created", "Created by the pipeline"],
          ] as Array<[keyof Pick<NonNullable<DocumentDetailResponse["metadata"]>, "inherited" | "created">, string]>
        ).map(([group, heading]) => {
          const fields = metadata[group] || [];
          if (fields.length === 0) return null;
          return (
            <section key={group} style={{ marginBottom: "var(--space-3)" }}>
              <h4 style={{ margin: "0 0 var(--space-1)", fontSize: "var(--text-caption)" }}>{heading}</h4>
              <dl className="ds-meta">
                {fields.map((field) => (
                  <React.Fragment key={field.key}>
                    <dt title={typeof field.detail === "string" ? field.detail : undefined}>{field.label}</dt>
                    <dd>
                      {field.value === null || field.value === undefined || field.value === "" ? (
                        <span className="ds-field__hint">not recorded</span>
                      ) : field.link ? (
                        <a href={field.link} target="_blank" rel="noreferrer">
                          {String(field.value)}
                        </a>
                      ) : typeof field.value === "boolean" ? (
                        <span className={`ds-badge ${field.value ? "ds-badge--success" : "ds-badge--warning"}`}>
                          {field.value ? "yes" : "no"}
                        </span>
                      ) : field.mono ? (
                        <code title={String(field.value)}>{String(field.value).slice(0, 24)}…</code>
                      ) : (
                        String(field.value)
                      )}
                      {typeof field.detail === "string" && <div className="ds-field__hint">{field.detail}</div>}
                    </dd>
                  </React.Fragment>
                ))}
              </dl>
            </section>
          );
        })}
        {metadata.graph && metadata.graph.entities_in_graph > 0 && (
          <p className="ds-field__hint">
            <i className="fa-solid fa-diagram-project" aria-hidden="true" />{" "}
            {metadata.graph.entities_in_graph} entity(s) in the graph come from this document
            {metadata.graph.entity_types.length > 0
              ? ` (${metadata.graph.entity_types.slice(0, 8).join(", ")}${metadata.graph.entity_types.length > 8 ? ", …)" : ")"}`
              : ""}
          </p>
        )}
      </div>
    </details>
  );
}

const EVIDENCE_TONE: Record<string, string> = {
  verified: "ds-badge--success",
  verified_fuzzy: "ds-badge--success",
  missing: "ds-badge--warning",
  unchecked: "",
};

/** Verified quote, or the reason a fact has no verified evidence. */
function EvidenceCell({ item }: { item: EvidenceFields }) {
  const status = item.evidence_status;
  if (!status && !item.evidence) return <span className="ds-field__hint">—</span>;
  // A structured source (XML) has no prose to quote: the snippet is the element
  // the value was read from, not a verified sentence. Say so rather than
  // badging it "unchecked" as if verification had failed.
  const structured = item.evidence_method === "xml";
  return (
    <div>
      {status && (
        <span
          className={`ds-badge ${structured ? "" : EVIDENCE_TONE[status] || "ds-badge--warning"}`}
        >
          {structured ? "structured source" : status}
        </span>
      )}
      {item.evidence && (
        <div className="ds-field__hint" title={item.evidence} style={{ marginTop: "0.2rem" }}>
          “{item.evidence.length > 140 ? `${item.evidence.slice(0, 140)}…` : item.evidence}”
        </div>
      )}
      {item.chunk_index !== undefined && item.chunk_index !== null && (
        <div className="ds-field__hint">chunk #{item.chunk_index}</div>
      )}
    </div>
  );
}

function TriplesTable({ triples }: { triples: ExtractionTriple[] }) {
  if (triples.length === 0) {
    return (
      <p className="ds-field__hint">
        No triples were recorded for this document. Look at the rejected candidates below and the
        per-chunk reads to see whether the model read the facts and refused them, or never reached them.
      </p>
    );
  }
  return (
    <div className="ds-table-wrap">
      <table className="ds-table">
        <thead>
          <tr>
            <th scope="col">Subject</th>
            <th scope="col">Subject type</th>
            <th scope="col">Predicate</th>
            <th scope="col">Object</th>
            <th scope="col">Object type</th>
            <th scope="col">Confidence</th>
            <th scope="col">Evidence</th>
          </tr>
        </thead>
        <tbody>
          {triples.map((triple, index) => (
            <tr key={`${triple.subject}-${triple.predicate}-${triple.object}-${index}`}>
              <td data-label="Subject"><strong>{triple.subject}</strong></td>
              <td data-label="Subject type">{triple.subject_type || "—"}</td>
              <td data-label="Predicate"><code>{triple.predicate}</code></td>
              <td data-label="Object"><strong>{triple.object}</strong></td>
              <td data-label="Object type">{triple.object_type || "—"}</td>
              <td data-label="Confidence">{triple.confidence ?? "—"}</td>
              <td data-label="Evidence">
                <EvidenceCell item={triple} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function PropertiesTable({ properties }: { properties: ExtractionProperty[] }) {
  if (properties.length === 0) return <p className="ds-field__hint">No property facts were recorded.</p>;
  return (
    <div className="ds-table-wrap">
      <table className="ds-table">
        <thead>
          <tr>
            <th scope="col">Entity</th>
            <th scope="col">Type</th>
            <th scope="col">Property</th>
            <th scope="col">Value</th>
            <th scope="col">Fact date</th>
            <th scope="col">Confidence</th>
            <th scope="col">Evidence</th>
          </tr>
        </thead>
        <tbody>
          {properties.map((fact, index) => (
            <tr key={`${fact.entity}-${fact.property}-${fact.value}-${index}`}>
              <td data-label="Entity"><strong>{fact.entity}</strong></td>
              <td data-label="Type">{fact.entity_type || "—"}</td>
              <td data-label="Property"><code>{fact.property}</code></td>
              <td data-label="Value">{fact.value}</td>
              <td data-label="Fact date">
                {fact.fact_date || "—"}
                {(fact.valid_from || fact.valid_until) && (
                  <div className="ds-field__hint">
                    valid {fact.valid_from || "…"} → {fact.valid_until || "…"}
                  </div>
                )}
              </td>
              <td data-label="Confidence">{fact.confidence ?? "—"}</td>
              <td data-label="Evidence">
                <EvidenceCell item={fact} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function EntitiesTable({ entities }: { entities: ExtractionEntity[] }) {
  if (entities.length === 0) return <p className="ds-field__hint">No entities were declared.</p>;
  return (
    <div className="ds-table-wrap">
      <table className="ds-table">
        <thead>
          <tr>
            <th scope="col">Name</th>
            <th scope="col">Type</th>
            <th scope="col">Basis</th>
            <th scope="col">Confidence</th>
          </tr>
        </thead>
        <tbody>
          {entities.map((entity, index) => (
            <tr key={`${entity.name}-${entity.entity_type}-${index}`}>
              <td data-label="Name"><strong>{entity.name}</strong></td>
              <td data-label="Type">{entity.entity_type || "—"}</td>
              <td data-label="Basis">{entity.basis || "extracted"}</td>
              <td data-label="Confidence">{entity.confidence ?? "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function ChunkRecordsTable({ coverage }: { coverage: ExtractionCoverage }) {
  const records = coverage.chunk_records || [];
  if (records.length === 0) return null;
  return (
    <details style={{ marginTop: "var(--space-3)" }}>
      <summary style={{ cursor: "pointer" }}>
        Per-chunk model reads ({records.length} attempted of {coverage.chunks ?? records.length} chunks)
      </summary>
      <div className="ds-table-wrap" style={{ marginTop: "var(--space-2)" }}>
        <table className="ds-table">
          <thead>
            <tr>
              <th scope="col">#</th>
              <th scope="col">Chunk</th>
              <th scope="col">Heading</th>
              <th scope="col">Chars</th>
              <th scope="col">Status</th>
              <th scope="col">Entities</th>
              <th scope="col">Triples</th>
              <th scope="col">Properties</th>
            </tr>
          </thead>
          <tbody>
            {records.map((record) => (
              <tr key={`${record.chunk_index}-${record.position}`}>
                <td data-label="#">{record.position}</td>
                <td data-label="Chunk">#{record.chunk_index}</td>
                <td data-label="Heading">{record.heading || "—"}</td>
                <td data-label="Chars">{record.chars}</td>
                <td data-label="Status">
                  <span
                    className={`ds-badge ${
                      record.status === "ok" ? "ds-badge--success" : record.status === "failed" ? "ds-badge--danger" : "ds-badge--warning"
                    }`}
                  >
                    {record.status}
                  </span>
                </td>
                <td data-label="Entities">{record.entities}</td>
                <td data-label="Triples">{record.triples}</td>
                <td data-label="Properties">{record.properties}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}

function HistoryTable({ history }: { history: ExtractionHistoryRow[] }) {
  if (history.length === 0) return null;
  const ordered = [...history].reverse();
  return (
    <details style={{ marginTop: "var(--space-3)" }}>
      <summary style={{ cursor: "pointer" }}>Extraction history ({history.length} run(s))</summary>
      <div className="ds-table-wrap" style={{ marginTop: "var(--space-2)" }}>
        <table className="ds-table">
          <thead>
            <tr>
              <th scope="col">Version</th>
              <th scope="col">At</th>
              <th scope="col">Method</th>
              <th scope="col">Triples</th>
              <th scope="col">Properties</th>
              <th scope="col">Entities</th>
              <th scope="col">Chunks read</th>
              <th scope="col">Overrides</th>
            </tr>
          </thead>
          <tbody>
            {ordered.map((row, index) => (
              <tr key={`${row.version}-${row.at}-${index}`}>
                <td data-label="Version">v{row.version ?? "—"}</td>
                <td data-label="At">{row.at ? formatDate(row.at) : "—"}</td>
                <td data-label="Method">
                  {row.status === "failed" ? (
                    <span className="ds-badge ds-badge--danger">failed</span>
                  ) : (
                    row.method || "—"
                  )}
                </td>
                <td data-label="Triples">{row.stats?.triples ?? "—"}</td>
                <td data-label="Properties">{row.stats?.properties ?? "—"}</td>
                <td data-label="Entities">{row.stats?.entities ?? "—"}</td>
                <td data-label="Chunks read">
                  {row.coverage?.chunks_read !== undefined && row.coverage?.chunks !== undefined
                    ? `${row.coverage.chunks_read}/${row.coverage.chunks}`
                    : "—"}
                </td>
                <td data-label="Overrides">
                  {row.overrides && Object.keys(row.overrides).length > 0 ? (
                    <code>{JSON.stringify(row.overrides)}</code>
                  ) : (
                    "defaults"
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}

function ParamField({
  spec,
  value,
  onChange,
}: {
  spec: ExtractionParamSpec;
  value: string;
  onChange: (next: string) => void;
}) {
  const id = `doc-extraction-param-${spec.key}`;
  const isAuto = Boolean(spec.auto) && (spec.default === 0 || spec.default === 0.0 || spec.default === "0");
  const defaultLabel = isAuto ? "Use default (auto)" : `Use default (${String(spec.default ?? "—")})`;
  const placeholder = isAuto ? "auto" : String(spec.default ?? "");
  if (spec.type === "enum") {
    return (
      <select id={id} aria-label={spec.key} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{defaultLabel}</option>
        {(spec.choices || []).map((choice) => (
          <option key={choice} value={choice}>{choice}</option>
        ))}
      </select>
    );
  }
  if (spec.type === "bool") {
    return (
      <select id={id} aria-label={spec.key} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{defaultLabel}</option>
        <option value="true">true</option>
        <option value="false">false</option>
      </select>
    );
  }
  const numeric = spec.type === "int" || spec.type === "float";
  return (
    <input
      id={id}
      aria-label={spec.key}
      type={numeric ? "number" : "text"}
      step={spec.type === "float" ? "any" : undefined}
      min={spec.min ?? undefined}
      max={spec.max ?? undefined}
      placeholder={placeholder}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}

export default function DocumentDetailModal({
  instance,
  documentId,
  onClose,
  onChanged,
}: {
  instance: KBInstance;
  documentId: string;
  onClose: () => void;
  onChanged: () => Promise<void>;
}) {
  const feedback = useFeedback();
  const [minimized, setMinimized] = useState(false);
  const [detail, setDetail] = useState<DocumentDetailResponse | null>(null);
  const [mappings, setMappings] = useState<DocumentMappingRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [editing, setEditing] = useState<{ title: string; text: string } | null>(null);
  const [restoringIndex, setRestoringIndex] = useState<number | "all" | null>(null);
  const [killingJob, setKillingJob] = useState(false);
  const [jobState, setJobState] = useState<{
    action: "ingest" | "extract";
    title: string;
    status: "starting" | "running" | "complete" | "failed" | "cancelled";
    stage?: string;
    done?: number;
    total?: number;
    error?: string | null;
    jobId?: string;
    canCancel?: boolean;
    result?: DocumentProcessResult;
  } | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [data, mappingData] = await Promise.all([
        kbGet<DocumentDetailResponse>(`/instances/${instance.id}/documents/${documentId}`),
        kbGet<{ mappings: DocumentMappingRow[] }>(
          `/instances/${instance.id}/documents/${documentId}/mappings`
        ).catch(() => ({ mappings: [] })),
      ]);
      setDetail(data);
      setMappings(mappingData.mappings || []);
      const overrides = data.extraction?.overrides || {};
      const nextDraft: Record<string, string> = {};
      for (const spec of data.extraction_param_specs || []) {
        if (Object.prototype.hasOwnProperty.call(overrides, spec.key) && overrides[spec.key] !== undefined) {
          nextDraft[spec.key] = String(overrides[spec.key]);
        }
      }
      setDraft(nextDraft);
      setError(null);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [instance.id, documentId]);

  useEffect(() => {
    load();
  }, [load]);

  const extraction = detail?.extraction;
  const specs = detail?.extraction_param_specs || [];
  const triples = extraction?.triples || [];
  const properties = extraction?.properties || [];
  const entities = extraction?.entities || [];
  const rejected = extraction?.rejected || [];
  const unmapped = extraction?.unmapped || [];
  const coverage = extraction?.coverage || {};
  const registration = extraction?.graph_registration;

  const buildParams = (): Record<string, any> => {
    const out: Record<string, any> = {};
    for (const spec of specs) {
      const raw = draft[spec.key];
      if (raw === undefined || raw === "") continue;
      if (spec.type === "bool") out[spec.key] = raw === "true";
      else if (spec.type === "int") out[spec.key] = Number.parseInt(raw, 10);
      else if (spec.type === "float") out[spec.key] = Number(raw);
      else out[spec.key] = raw;
    }
    return out;
  };

  const runAction = async (action: string, fn: () => Promise<string>) => {
    setBusyAction(action);
    setError(null);
    setNotice(null);
    try {
      const message = await fn();
      setNotice(message);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusyAction(null);
    }
  };

  const restoreRejected = async (index: number) => {
    setRestoringIndex(index);
    setError(null);
    setNotice(null);
    try {
      const result = await kbPost<{ kind?: string; name?: string }>(
        `/instances/${instance.id}/documents/${documentId}/rejected/restore`,
        { index }
      );
      setNotice(
        `Restored ${result?.kind || "candidate"} “${result?.name || ""}” into the graph. ` +
          "It will not be rejected again on the next extraction."
      );
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRestoringIndex(null);
    }
  };

  const restoreAllRejected = async () => {
    const indices = rejected
      .map((item, index) => ({ item, index }))
      .filter(({ item }) => item.restorable ?? !!item.candidate)
      .map(({ index }) => index);
    if (indices.length === 0) return;
    const ok = await feedback.confirm({
      title: `Restore ${indices.length} rejected candidate(s) into the graph?`,
      body: "They will be accepted again on future extractions. This does not change the ontology.",
      confirmLabel: "Restore",
    });
    if (!ok) return;
    setRestoringIndex("all");
    setError(null);
    setNotice(null);
    try {
      const result = await kbPost<{ count?: number }>(
        `/instances/${instance.id}/documents/${documentId}/rejected/restore`,
        { indices }
      );
      setNotice(
        `Restored ${result?.count ?? indices.length} rejected candidate(s) into the graph. ` +
          "They will not be rejected again on the next extraction."
      );
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRestoringIndex(null);
    }
  };

  const saveParams = () =>
    runAction("save", async () => {
      await kbPut(`/instances/${instance.id}/documents/${documentId}/extraction-params`, {
        params: buildParams(),
      });
      return "Extraction parameters saved for this document.";
    });

  /**
   * Poll a background document job until it settles.
   *
   * Document processing runs on the server as a job, so the modal can show a
   * live stage and percentage instead of a frozen dialog. The polling loop
   * stops after an hour and says the job keeps running server-side.
   */
  const pollDocumentJob = async (jobId: string, onTick: (job: any) => void) => {
    const deadline = Date.now() + 60 * 60 * 1000;
    for (;;) {
      const { job } = await kbGet<{ job: any }>(`/instances/${instance.id}/jobs/${jobId}`);
      if (job.status === "cancelled") {
        const cancelled: any = new Error(job.error || "Job cancelled.");
        cancelled.cancelled = true;
        throw cancelled;
      }
      onTick(job);
      if (job.status === "complete") return job;
      if (job.status === "failed") throw new Error(job.error || "The job failed.");
      if (Date.now() > deadline) {
        throw new Error(
          "This is taking longer than expected. The job continues on the server — reopen this document to check its result."
        );
      }
      await new Promise((resolve) => window.setTimeout(resolve, 1000));
    }
  };

  const runDocumentJob = async (
    action: "ingest" | "extract",
    options: { params?: Record<string, any>; save_params?: boolean } = {}
  ) => {
    const title = action === "ingest" ? "Re-ingesting & re-indexing" : "Re-extracting & re-indexing";
    setBusyAction(action);
    setError(null);
    setNotice(null);
    setJobState({
      action,
      title,
      status: "starting",
      stage: "Queuing the job on the server…",
      done: 0,
      total: 100,
    });
    try {
      const started = await kbPost<{ job_id: string }>(
        `/instances/${instance.id}/documents/${documentId}/${action === "ingest" ? "reingest" : "reextract"}`,
        {
          ...(options.params !== undefined ? { params: options.params } : {}),
          save_params: !!options.save_params,
          reindex: true,
        }
      );
      setJobState((prev) =>
        prev ? { ...prev, jobId: started.job_id } : prev
      );
      const job = await pollDocumentJob(started.job_id, (update) => {
        setJobState((prev) =>
          prev
            ? {
                ...prev,
                jobId: started.job_id,
                canCancel: Boolean(update.can_cancel),
                status: update.status === "queued" ? "starting" : "running",
                stage: update.stage || prev.stage,
                done: update.done ?? prev.done,
                total: update.total || prev.total || 100,
              }
            : prev
        );
      });
      const detail = (job?.detail || {}) as DocumentProcessResult;
      setJobState((prev) => ({
        action,
        title: prev?.title || title,
        status: "complete",
        stage: "finished",
        done: 100,
        total: 100,
        result: detail,
      }));
      setNotice(
        action === "ingest"
          ? "Document re-ingested, re-extracted and re-indexed."
          : "Document re-extracted and re-indexed."
      );
      await load();
      await onChanged();
    } catch (err: any) {
      setJobState((prev) => ({
        action,
        title: prev?.title || title,
        status: err?.cancelled ? "cancelled" : "failed",
        stage: prev?.stage,
        done: prev?.done,
        total: prev?.total,
        jobId: prev?.jobId,
        canCancel: false,
        error: err.message,
      }));
    } finally {
      setBusyAction(null);
    }
  };

  const killDocumentJob = async (jobId: string) => {
    const ok = await feedback.confirm({
      title: "Kill this job?",
      body: "It stops at its next checkpoint. Work already committed (for example chunks or facts from earlier steps) stays; the step in flight rolls back.",
      confirmLabel: "Kill job",
      danger: true,
    });
    if (!ok) return;
    setKillingJob(true);
    setError(null);
    try {
      await kbPost(`/instances/${instance.id}/jobs/${jobId}/cancel`, {
        reason: "Killed from the document progress dialog",
      });
      setNotice("Job killed. It stops at the next checkpoint.");
    } catch (err: any) {
      setError(err.message);
    } finally {
      setKillingJob(false);
    }
  };

  const applyRecommendedParams = (params: Record<string, any>) => {
    const next = { ...draft };
    for (const [key, value] of Object.entries(params || {})) {
      if (value === undefined || value === null) continue;
      if (!specs.some((spec) => spec.key === key)) continue;
      next[key] = String(value);
    }
    setDraft(next);
    setJobState(null);
    setNotice(
      "Recommended parameters loaded into the per-document form. Review them and click 'Save & re-extract'."
    );
  };

  const saveAndExtract = () =>
    runDocumentJob("extract", { params: buildParams(), save_params: true });

  const extractWithSaved = () =>
    runDocumentJob("extract", { save_params: false });

  const reingest = () => runDocumentJob("ingest", { save_params: false });

  const saveContent = () =>
    runAction("content", async () => {
      if (!editing) return "";
      await kbPatch(`/instances/${instance.id}/documents/${documentId}/content`, {
        content_text: editing.text,
        title: editing.title || undefined,
      });
      setEditing(null);
      return "Source text saved as a new version. Re-ingest to send the change to the graph.";
    });

  const resetDraft = () => setDraft({});
  const busy = busyAction !== null;

  const docInfo = detail?.document;
  const jobActive = jobState?.status === "starting" || jobState?.status === "running";
  const hasOverrides = Object.keys(extraction?.overrides || {}).length > 0;
  const draftChanged = useMemo(() => {
    const current = buildParams();
    const saved = extraction?.overrides || {};
    return JSON.stringify(current) !== JSON.stringify(saved);
  }, [draft, specs, extraction]);

  return (
    <>
    <Dialog
      open={!minimized && !jobActive}
      onOpenChange={(open) => {
        if (open) return;
        if (busy) setMinimized(true);
        else onClose();
      }}
    >
      <DialogContent className="ds-modal--wide" aria-label="Document ingestion details">
        <DialogHeader className="ds-sticky-head">
          <DialogTitle>
            {docInfo?.title || "Document ingestion details"}{" "}
            {docInfo?.status && (
              <span className={`ds-badge ${statusTone(docInfo.status)}`}>{docInfo.status}</span>
            )}
          </DialogTitle>
          {docInfo && (
            <p className="ds-field__hint" style={{ margin: 0 }}>
              {docInfo.content_type} · v{docInfo.version ?? 1} ·{" "}
              <code title={docInfo.content_hash}>{shortHash(docInfo.content_hash || "")}</code>
              {docInfo.canonical_url ? ` · ${docInfo.canonical_url}` : ""}
            </p>
          )}
          {extraction && (
            <p style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", margin: "var(--space-2) 0 0" }}>
              <StatChip label="Triples" value={extraction.stats?.triples ?? triples.length} />
              <StatChip label="Entities" value={extraction.stats?.entities ?? entities.length} />
              <StatChip label="Rejected" value={extraction.stats?.rejected ?? rejected.length} />
              {coverage.chunks !== undefined && (
                <StatChip label="Read" value={`${coverage.chunks_read ?? 0}/${coverage.chunks} chunks`} />
              )}
              <StatChip
                label="Graph"
                value={extraction.indexed ? "indexed" : "not indexed"}
                tone={extraction.indexed ? "ds-badge--success" : "ds-badge--warning"}
              />
            </p>
          )}
          {detail && (
            <div className="ds-chip-row" style={{ marginTop: "var(--space-2)" }} role="navigation" aria-label="Document sections">
              {[
                ["doc-section-extraction", "Extraction"],
                ["doc-section-mapping", "Mapping"],
                ["doc-section-advice", "Recommendations"],
                ["doc-section-parameters", "Parameters"],
                ["doc-section-content", "Content"],
              ].map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className="ds-chip"
                  onClick={() => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" })}
                >
                  {label}
                </button>
              ))}
            </div>
          )}
        </DialogHeader>

        <ErrorOrNotice error={error} notice={notice} />

        {loading && !detail ? (
          <div className="ds-skeleton" style={{ height: "10rem" }} />
        ) : detail ? (
          <>
            <section id="doc-section-extraction" style={{ marginBottom: "var(--space-4)" }}>
              <h3 style={{ marginTop: 0 }}>Extraction record</h3>
              {extraction ? (
                <>
                  <p style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", margin: "0 0 var(--space-2)" }}>
                    <StatChip label="State" value={extraction.state} />
                    <StatChip label="Version" value={`v${extraction.version}`} />
                    <StatChip label="Method" value={extraction.method || "—"} />
                    <StatChip
                      label="Graph"
                      value={extraction.indexed ? "indexed" : "not indexed"}
                      tone={extraction.indexed ? "ds-badge--success" : "ds-badge--warning"}
                    />
                    {extraction.language && <StatChip label="Language" value={extraction.language} />}
                  </p>
                  {(extraction.error || extraction.degraded) && (
                    <div className="ds-alert ds-alert--warning" role="status">
                      <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
                      <p className="ds-alert__body">
                        {extraction.error || extraction.degraded}
                        <br />
                        <span className="ds-field__hint">
                          Set the per-document parameters below and re-extract if this document needs a
                          deeper read.
                        </span>
                      </p>
                    </div>
                  )}
                  <p style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", margin: "0 0 var(--space-2)" }}>
                    <StatChip label="Triples recorded" value={extraction.stats?.triples ?? triples.length} />
                    <StatChip label="Properties" value={extraction.stats?.properties ?? properties.length} />
                    <StatChip label="Entities" value={extraction.stats?.entities ?? entities.length} />
                    <StatChip label="Rejected" value={extraction.stats?.rejected ?? rejected.length} />
                    <StatChip label="Unmapped" value={extraction.stats?.unmapped ?? unmapped.length} />
                    {extraction.stats?.evidence_verified !== undefined && (
                      <StatChip
                        label="Evidence"
                        value={`${extraction.stats.evidence_verified ?? 0} verified · ${
                          extraction.stats.evidence_missing ?? 0
                        } missing · ${extraction.stats.evidence_held ?? 0} held`}
                        tone={
                          (extraction.stats.evidence_held || extraction.stats.evidence_missing)
                            ? "ds-badge--warning"
                            : "ds-badge--success"
                        }
                      />
                    )}
                  </p>
                  {coverage.chunks !== undefined && (
                    <p className="ds-field__hint" style={{ marginTop: 0 }}>
                      Read {coverage.chunks_read ?? 0} of {coverage.chunks} chunk(s) ·{" "}
                      {(coverage.chars_read ?? 0).toLocaleString()} of{" "}
                      {(coverage.chars_total ?? 0).toLocaleString()} characters ({percent(coverage.coverage)})
                      {coverage.truncated ? " · truncated" : ""}
                      {coverage.stopped_for_time ? " · stopped on time budget" : ""}
                      {coverage.numeric_spans !== undefined ? ` · ${coverage.numeric_spans} numeric span(s)` : ""}
                    </p>
                  )}
                  {registration && (
                    <p className="ds-field__hint" style={{ marginTop: 0 }}>
                      <strong>Graph registration:</strong>{" "}
                      {registration.relationships_seen !== undefined
                        ? `${registration.relationships_seen} relationship(s) declared (${registration.relationships ?? 0} new)`
                        : `${registration.relationships ?? 0} relationship(s)`}
                      , {registration.entities ?? 0} entity declaration(s) linked
                      {registration.withheld &&
                      (registration.withheld.triples || registration.withheld.entities || registration.withheld.properties)
                        ? ` · withheld: ${registration.withheld.triples ?? 0} triple(s), ${registration.withheld.entities ?? 0} entity(s), ${registration.withheld.properties ?? 0} propert(y/ies)`
                        : ""}
                      {registration.at ? ` · ${formatDate(registration.at)}` : ""}
                    </p>
                  )}

                  <h4 style={{ margin: "var(--space-3) 0 var(--space-1)" }}>Triples recorded</h4>
                  <TriplesTable triples={triples} />

                  <details style={{ marginTop: "var(--space-3)" }}>
                    <summary style={{ cursor: "pointer" }}>
                      Properties recorded ({properties.length})
                    </summary>
                    <div style={{ marginTop: "var(--space-2)" }}>
                      <PropertiesTable properties={properties} />
                    </div>
                  </details>

                  <details style={{ marginTop: "var(--space-3)" }}>
                    <summary style={{ cursor: "pointer" }}>
                      Entities declared ({entities.length})
                    </summary>
                    <div style={{ marginTop: "var(--space-2)" }}>
                      <EntitiesTable entities={entities} />
                    </div>
                  </details>

                  <details style={{ marginTop: "var(--space-3)" }}>
                    <summary style={{ cursor: "pointer" }}>
                      Rejected candidates ({extraction.stats?.rejected ?? rejected.length})
                    </summary>
                    {rejected.length === 0 ? (
                      <p className="ds-field__hint">Nothing was refused by the validation layer.</p>
                    ) : (
                      <>
                        <p className="ds-field__hint" style={{ marginBottom: "var(--space-1)" }}>
                          Validation refused these candidates. If a heuristic was wrong for one,{" "}
                          <strong>Restore</strong> puts it back into the graph and keeps it
                          accepted on future extractions.
                          {rejected.length < (extraction.stats?.rejected ?? rejected.length)
                            ? ` Showing the first ${rejected.length} of ${extraction.stats?.rejected ?? rejected.length}; re-extract to refresh the list.`
                            : ""}
                        </p>
                        {rejected.filter((item) => item.restorable ?? !!item.candidate).length > 1 && (
                          <button
                            type="button"
                            className="ds-btn ds-btn--secondary ds-btn--sm"
                            onClick={restoreAllRejected}
                            disabled={busy || restoringIndex !== null}
                          >
                            {restoringIndex === "all"
                              ? "Restoring…"
                              : `Restore all shown (${
                                  rejected.filter((item) => item.restorable ?? !!item.candidate).length
                                })`}
                          </button>
                        )}
                        <ul style={{ margin: "var(--space-2) 0 0", paddingLeft: "1.2rem" }}>
                          {rejected.map((item, index) => (
                            <li
                              key={`${item.kind}-${item.name}-${index}`}
                              style={{ display: "flex", gap: "var(--space-2)", alignItems: "baseline", flexWrap: "wrap" }}
                            >
                              <span style={{ flex: "1 1 18rem" }}>
                                <strong>{item.name}</strong>
                                {item.kind ? ` (${item.kind}${item.entity_type ? `, ${item.entity_type}` : ""})` : ""}:{" "}
                                {item.reason || "rejected"}
                                {item.code && (
                                  <>
                                    {" "}
                                    <code title="Rejection code">{item.code}</code>
                                  </>
                                )}
                              </span>
                              {(item.restorable ?? !!item.candidate) ? (
                                <button
                                  type="button"
                                  className="ds-btn ds-btn--secondary ds-btn--sm"
                                  onClick={() => restoreRejected(index)}
                                  disabled={busy || restoringIndex !== null}
                                  title="Undo this rejection and add the candidate to the graph"
                                >
                                  {restoringIndex === index ? "Restoring…" : "Restore"}
                                </button>
                              ) : (
                                <span className="ds-field__hint">
                                  Re-extract this document once to record the candidate, then restore it.
                                </span>
                              )}
                            </li>
                          ))}
                        </ul>
                      </>
                    )}
                  </details>

                  {unmapped.length > 0 && (
                    <details style={{ marginTop: "var(--space-3)" }}>
                      <summary style={{ cursor: "pointer" }}>Unmapped signals ({unmapped.length})</summary>
                      <ul style={{ margin: "var(--space-2) 0 0", paddingLeft: "1.2rem" }}>
                        {unmapped.map((item, index) => (
                          <li key={`${item.kind}-${item.label}-${index}`}>
                            <strong>{item.label}</strong> ({item.kind}
                            {item.entity_type ? `, ${item.entity_type}` : ""})
                          </li>
                        ))}
                      </ul>
                    </details>
                  )}

                  <ChunkRecordsTable coverage={coverage} />
                  <HistoryTable history={extraction.history || []} />
                </>
              ) : (
                <p className="ds-field__hint">
                  This document has not been extracted yet. Ingesting it runs extraction; the
                  per-document parameters below are applied when it does.
                </p>
              )}
            </section>

            {mappings.length > 0 && (
              <section id="doc-section-mapping" style={{ marginBottom: "var(--space-4)" }} aria-label="Framework mapping">
                <h3 style={{ marginTop: 0 }}>Framework mapping</h3>
                <p className="ds-field__hint">
                  How this document scores against the strategic framework components it has been
                  mapped to (run from the workspace's Frameworks tab).
                </p>
                <ul style={{ listStyle: "none", padding: 0, margin: 0, display: "grid", gap: "var(--space-2)" }}>
                  {mappings.map((mapping) => (
                    <li key={mapping.id} className="ds-card" style={{ padding: "var(--space-2)" }}>
                      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "baseline" }}>
                        <strong>
                          {mapping.component_code ? `${mapping.component_code} — ` : ""}
                          {mapping.component_title || mapping.component_id}
                        </strong>
                        <span className={`ds-badge ${MAPPING_BAND_TONE[mapping.band] || ""}`}>
                          {mapping.band} · {mapping.score.toFixed(2)}
                        </span>
                        {mapping.evidence?.verified === true && (
                          <span className="ds-badge ds-badge--success">quote verified</span>
                        )}
                        {mapping.evidence?.verified === false && (
                          <span className="ds-badge ds-badge--warning">quote unverified</span>
                        )}
                      </div>
                      {mapping.evidence?.quote && (
                        <blockquote style={{ margin: "var(--space-1) 0", paddingLeft: "var(--space-2)", borderLeft: "2px solid var(--color-border-strong)" }}>
                          {mapping.evidence.quote}
                        </blockquote>
                      )}
                      {mapping.reasoning && (
                        <p className="ds-field__hint" style={{ margin: 0 }}>{mapping.reasoning}</p>
                      )}
                    </li>
                  ))}
                </ul>
              </section>
            )}

            {detail.advice && (
              <section id="doc-section-advice" style={{ marginBottom: "var(--space-4)" }}>
                <AdviceReport
                  advice={detail.advice}
                  onApplyParams={applyRecommendedParams}
                  title="Ingestion recommendations"
                />
              </section>
            )}

            <section id="doc-section-parameters" style={{ marginBottom: "var(--space-4)" }}>
              <h3 style={{ marginTop: 0 }}>Per-document extraction parameters</h3>
              <p className="ds-field__hint" style={{ marginTop: 0 }}>
                The deployment defaults are in parentheses. An override here applies to this document
                only; saving and re-extracting records a new extraction version and writes the resulting
                facts to the graph.
              </p>
              <div
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(auto-fit, minmax(15rem, 1fr))",
                  gap: "var(--space-3)",
                }}
              >
                {specs.map((spec) => (
                  <div className="ds-field" key={spec.key} style={{ marginBottom: 0 }}>
                    <label htmlFor={`doc-extraction-param-${spec.key}`}>
                      <code>{spec.key}</code>
                    </label>
                    <ParamField
                      spec={spec}
                      value={draft[spec.key] ?? ""}
                      onChange={(next) =>
                        setDraft((previous) => {
                          const updated = { ...previous };
                          if (next === "") delete updated[spec.key];
                          else updated[spec.key] = next;
                          return updated;
                        })
                      }
                    />
                    <span className="ds-field__hint">{spec.description}</span>
                  </div>
                ))}
              </div>
              <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginTop: "var(--space-3)" }}>
                <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={saveParams} disabled={busy || !draftChanged}>
                  {busyAction === "save" ? "Saving…" : "Save parameters"}
                </button>
                <button type="button" className="ds-btn ds-btn--primary ds-btn--sm" onClick={saveAndExtract} disabled={busy}>
                  {busyAction === "extract" ? "Re-extracting…" : "Save & re-extract"}
                </button>
                <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={extractWithSaved} disabled={busy}>
                  Re-extract with saved parameters
                </button>
                <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={resetDraft} disabled={busy || !hasOverrides && Object.keys(draft).length === 0}>
                  Reset fields to defaults
                </button>
              </div>
              {draftChanged && (
                <p className="ds-field__hint" style={{ marginBottom: 0 }}>
                  Unsaved parameter changes: use <strong>Save parameters</strong> or{" "}
                  <strong>Save &amp; re-extract</strong> to apply them.
                </p>
              )}
            </section>

            {docInfo?.content_text && (
              <section id="doc-section-content" style={{ marginBottom: "var(--space-4)" }}>
                <h3 style={{ marginTop: 0 }}>Extracted content</h3>
                {editing ? (
                  <>
                    <div className="ds-field">
                      <label htmlFor={`doc-detail-title-${documentId}`}>Title</label>
                      <input
                        id={`doc-detail-title-${documentId}`}
                        value={editing.title}
                        onChange={(e) => setEditing({ ...editing, title: e.target.value })}
                      />
                    </div>
                    <div className="ds-field">
                      <label htmlFor={`doc-detail-body-${documentId}`}>Source text</label>
                      <textarea
                        id={`doc-detail-body-${documentId}`}
                        rows={16}
                        value={editing.text}
                        onChange={(e) => setEditing({ ...editing, text: e.target.value })}
                        style={{ width: "100%", fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" }}
                      />
                    </div>
                    <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
                      <button type="button" className="ds-btn ds-btn--primary ds-btn--sm" onClick={saveContent} disabled={busy}>
                        {busyAction === "content" ? "Saving…" : "Save as new version"}
                      </button>
                      <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditing(null)} disabled={busy}>
                        Cancel
                      </button>
                    </div>
                  </>
                ) : (
                  <>
                    <details>
                      <summary style={{ cursor: "pointer" }}>
                        Markdown, {docInfo.content_text.length.toLocaleString()} characters
                      </summary>
                      <div className="ds-markdown" style={{ marginTop: "var(--space-2)" }}>
                        <Markdown>{docInfo.content_text}</Markdown>
                      </div>
                    </details>
                    <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginTop: "var(--space-2)" }}>
                      <button
                        type="button"
                        className="ds-btn ds-btn--secondary ds-btn--sm"
                        onClick={() => setEditing({ title: docInfo.title, text: docInfo.content_text || "" })}
                        disabled={busy}
                      >
                        <i className="fa-solid fa-pen" aria-hidden="true" /> Edit source text
                      </button>

                    </div>
                  </>
                )}
              </section>
            )}

            {detail.metadata && (
              <MetadataBlock metadata={detail.metadata} />
            )}
          </>
        ) : null}

        <DialogFooter className="ds-sticky-foot">
          {docInfo && (docInfo.status === "validated" || docInfo.status === "ingested" || docInfo.status === "stale") && (
            <button type="button" className="ds-btn ds-btn--brand ds-btn--sm" onClick={reingest} disabled={busy}>
              {busyAction === "ingest" ? "Re-ingesting…" : "Re-ingest & re-index"}
            </button>
          )}
          <button
            type="button"
            className="ds-btn ds-btn--ghost ds-btn--sm"
            onClick={() => {
              if (busy) setMinimized(true);
              else onClose();
            }}
          >
            {busy ? "Run in background" : "Close"}
          </button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    {minimized && (
      <div className="ds-progress-pill" role="status" aria-live="polite">
        <i className={`fa-solid ${busy ? "fa-circle-notch fa-spin" : "fa-circle-check"}`} aria-hidden="true" />
        <span>
          {busy
            ? `${jobState?.title || "Document run"} — ${jobState?.stage || "running"}${jobState?.total ? ` (${jobState?.done ?? 0}/${jobState.total})` : ""}`
            : `${jobState?.title || "Document run"} finished`}
        </span>
        <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => setMinimized(false)}>
          Show
        </button>
      </div>
    )}

    {jobState && (
      <Dialog
        open={!minimized}
        onOpenChange={(open) => {
          if (open) return;
          if (jobState.status === "starting" || jobState.status === "running") {
            setMinimized(true);
          } else {
            setJobState(null);
          }
        }}
      >
        <DialogContent className="ds-modal--wide" aria-label="Document processing progress">
          <DialogHeader>
            <DialogTitle>{jobState.title}</DialogTitle>
            {docInfo?.title && (
              <p className="ds-field__hint" style={{ margin: 0 }}>{docInfo.title}</p>
            )}
          </DialogHeader>

          {(jobState.status === "starting" || jobState.status === "running") && (
            <div role="status" aria-live="polite" style={{ marginBottom: "var(--space-3)" }}>
              <progress
                value={
                  jobState.total
                    ? Math.min(100, Math.round(((jobState.done ?? 0) / jobState.total) * 100))
                    : 0
                }
                max={100}
                style={{ width: "100%", height: "0.7rem" }}
                aria-label="Document processing progress"
              />
              <p className="ds-field__hint" style={{ marginTop: "var(--space-1)" }}>
                <i className="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />{" "}
                {jobState.stage || "Working…"}
                {jobState.total
                  ? ` — ${Math.min(100, Math.round(((jobState.done ?? 0) / jobState.total) * 100))}%`
                  : ""}
              </p>
              <p className="ds-field__hint">
                The work runs on the server and reports each stage:
                {jobState.action === "ingest"
                  ? " splitting text, embedding each chunk, extracting facts, then indexing the graph."
                  : " extracting facts, then indexing the graph."}{" "}
                Send it to the background to keep working; it continues on the server.
              </p>
            </div>
          )}

          {jobState.status === "cancelled" && (
            <div className="ds-alert ds-alert--warning" role="status">
              <i className="fa-solid fa-circle-stop" aria-hidden="true" />
              <p className="ds-alert__body">
                {jobState.error || "Job cancelled."} Work already committed before the checkpoint stays.
              </p>
            </div>
          )}

          {jobState.status === "failed" && (
            <div className="ds-alert ds-alert--danger" role="alert">
              <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
              <p className="ds-alert__body">{jobState.error || "The document job failed."}</p>
            </div>
          )}

          {jobState.status === "complete" && jobState.result && (
            <>
              {jobState.result.extraction && (
                <p style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", margin: "0 0 var(--space-2)" }}>
                  <StatChip label="Method" value={jobState.result.extraction.method || "—"} />
                  <StatChip
                    label="Triples"
                    value={jobState.result.extraction.stats?.triples ?? 0}
                  />
                  <StatChip
                    label="Properties"
                    value={jobState.result.extraction.stats?.properties ?? 0}
                  />
                  <StatChip
                    label="Graph"
                    value={jobState.result.extraction.indexed ? "indexed" : "not indexed"}
                    tone={jobState.result.extraction.indexed ? "ds-badge--success" : "ds-badge--warning"}
                  />
                </p>
              )}
              {jobState.result.advice && (
                <AdviceReport
                  advice={jobState.result.advice}
                  onApplyParams={applyRecommendedParams}
                  title="Run finished — what to do next"
                />
              )}
            </>
          )}

          <DialogFooter>
            {(jobState.status === "starting" || jobState.status === "running") ? (
              <>
                {jobState.jobId && jobState.canCancel && (
                  <button
                    type="button"
                    className="ds-btn ds-btn--danger ds-btn--sm"
                    onClick={() => killDocumentJob(jobState.jobId!)}
                    disabled={killingJob}
                  >
                    {killingJob ? "Killing…" : "Kill job"}
                  </button>
                )}
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={() => setMinimized(true)}
                >
                  Run in background
                </button>
              </>
            ) : (
              <button
                type="button"
                className="ds-btn ds-btn--secondary ds-btn--sm"
                onClick={() => setJobState(null)}
              >
                Close
              </button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    )}
    </>
  );
}
