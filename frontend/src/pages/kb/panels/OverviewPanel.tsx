import React, { useEffect, useState } from "react";
import { kbGet, kbPost, statusTone, formatDate } from "../kbApi";
import type { Journey, KBInstance } from "../WorkspacePage";

interface Metrics {
  suggestions: {
    total: number;
    acceptance_rate: number;
    accepted: number;
    dismissed: number;
    pending: number;
    by_type: Record<string, { total: number; accepted: number; dismissed: number; pending: number }>;
    by_confidence_band: Record<string, number>;
  };
  auto_accept: { threshold: number; accepted: number; reverted: number; precision: number };
  entity_resolution: {
    merges: number;
    reverted_merges: number;
    precision: number;
    low_confidence_nodes: number;
    // The three tiers of the graph. Counted separately because a total that
    // mixes assertions with names read in passing overstates what is known.
    asserted?: number;
    mentioned?: number;
    rejected?: number;
  };
  ontology: {
    entity_types: number;
    populated_types: number;
    coverage: number;
    zero_population_types: string[];
    unmapped_signals: number;
    unmapped_occurrences: number;
    unmapped_share: number;
  };
  registry: { documents: number; by_status: Record<string, number>; ingestion_failures: number; indexing_failures: number };
  wiki: { pages: number; approved: number; stale: number; user_edited: number };
}

interface AuditEvent {
  id: string;
  event_type: string;
  actor: string;
  created_at: string;
  detail: Record<string, any>;
}

const number = (value: number) => (Math.round(value * 1000) / 10).toFixed(1);

function Metric({ label, value, hint, tone }: { label: string; value: string; hint?: string; tone?: string }) {
  return (
    <div className="ds-card" style={{ marginBottom: 0 }}>
      <p style={{ margin: 0, fontSize: "var(--text-caption)", color: "var(--color-text-secondary)" }}>{label}</p>
      <p style={{ margin: "var(--space-1) 0", fontSize: "var(--text-h2)", fontWeight: 600, color: tone }}>{value}</p>
      {hint && <p style={{ margin: 0, fontSize: "var(--text-caption)", color: "var(--color-text-muted)" }}>{hint}</p>}
    </div>
  );
}

export default function OverviewPanel({
  instance,
  journey,
  onChanged,
}: {
  instance: KBInstance;
  journey: Journey;
  onChanged: () => Promise<void>;
}) {
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [audit, setAudit] = useState<AuditEvent[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    try {
      const [m, a] = await Promise.all([
        kbGet<Metrics>(`/instances/${instance.id}/metrics`),
        kbGet<{ events: AuditEvent[] }>(`/instances/${instance.id}/audit?limit=12`),
      ]);
      setMetrics(m);
      setAudit(a.events);
    } catch (err: any) {
      setError(err.message);
    }
  };

  useEffect(() => {
    load();
  }, [instance.id]);

  const run = async (action: "preset" | "defaults" | "pipeline" | "suggestions") => {
    setBusy(true);
    setError(null);
    try {
      if (action === "preset") await kbPost(`/instances/${instance.id}/ontology/preset`);
      if (action === "defaults") await kbPost(`/instances/${instance.id}/templates/generate-defaults`);
      if (action === "pipeline") await kbPost(`/instances/${instance.id}/pipeline`);
      if (action === "suggestions") await kbPost(`/instances/${instance.id}/suggestions/generate`);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  if (!metrics) {
    return <div className="ds-skeleton" style={{ height: "12rem" }} />;
  }

  const next = journey.next_phase;
  const nextAction = (() => {
    if (!next) return { label: "Open the wiki", action: null as null | (() => void) };
    switch (next.key) {
      case "ontology":
        return { label: "Apply the UNHCR ontology preset", action: () => run("preset") };
      case "templates":
        return { label: "Generate default card templates", action: () => run("defaults") };
      case "registry":
      case "validation":
        return { label: "Open the registry", action: null };
      case "ingestion":
      case "indexing":
        return { label: "Run the pipeline", action: () => run("pipeline") };
      case "refinement":
      case "suggestions":
        return { label: "Generate suggestions", action: () => run("suggestions") };
      default:
        return { label: "Continue", action: null };
    }
  })();

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      {next && (
        <div className="ds-alert ds-alert--info" style={{ alignItems: "center" }}>
          <i className="fa-solid fa-compass" aria-hidden="true" />
          <div style={{ flex: 1 }}>
            <p className="ds-alert__title">Next: phase {next.id} — {next.title}</p>
            <p className="ds-alert__body">{next.next_action || next.detail}</p>
          </div>
          {nextAction.action && (
            <button type="button" className="ds-btn ds-btn--brand ds-btn--sm" onClick={nextAction.action} disabled={busy}>
              {busy ? "Working…" : nextAction.label}
            </button>
          )}
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(13rem, 1fr))", gap: "var(--space-3)", marginBottom: "var(--space-4)" }}>
        <Metric
          label="Suggestion acceptance"
          value={`${number(metrics.suggestions.acceptance_rate)}%`}
          hint={`${metrics.suggestions.accepted} accepted · ${metrics.suggestions.dismissed} dismissed · ${metrics.suggestions.pending} pending`}
        />
        <Metric
          label="Auto-accept precision"
          value={`${number(metrics.auto_accept.precision)}%`}
          hint={`${metrics.auto_accept.accepted} auto-accepted · ${metrics.auto_accept.reverted} reverted · threshold ${metrics.auto_accept.threshold}`}
        />
        <Metric
          label="Entity-resolution precision"
          value={`${number(metrics.entity_resolution.precision)}%`}
          hint={`${metrics.entity_resolution.merges} merges · ${metrics.entity_resolution.low_confidence_nodes} low-confidence nodes`}
        />
        <Metric
          label="Graph tiers"
          value={String(metrics.entity_resolution.asserted ?? 0)}
          hint={`asserted · ${metrics.entity_resolution.mentioned ?? 0} mentioned (names seen, no claim) · ${metrics.entity_resolution.rejected ?? 0} rejected`}
        />
        <Metric
          label="Ontology coverage"
          value={`${number(metrics.ontology.coverage)}%`}
          hint={`${metrics.ontology.populated_types}/${metrics.ontology.entity_types} types populated · ${metrics.ontology.unmapped_signals} unmapped signals`}
        />
        <Metric
          label="Registry"
          value={String(metrics.registry.documents)}
          hint={Object.entries(metrics.registry.by_status).map(([k, v]) => `${k} ${v}`).join(" · ")}
        />
        <Metric
          label="Wiki cards"
          value={String(metrics.wiki.pages)}
          hint={`${metrics.wiki.approved} approved · ${metrics.wiki.stale} stale · ${metrics.wiki.user_edited} with manual edits`}
        />
      </div>

      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(20rem, 1fr))", gap: "var(--space-3)" }}>
        <section className="ds-card">
          <div className="ds-card__header">
            <h2 className="ds-card__title">Suggestion queue by type</h2>
            <p className="ds-card__description">Acceptance is accepted ÷ (accepted + dismissed); pending work is excluded from the denominator.</p>
          </div>
          <div className="ds-table-wrap">
            <table className="ds-table ds-table--stack">
              <thead>
                <tr>
                  <th scope="col">Type</th>
                  <th scope="col">Total</th>
                  <th scope="col">Accepted</th>
                  <th scope="col">Dismissed</th>
                  <th scope="col">Pending</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(metrics.suggestions.by_type).map(([type, row]) => (
                  <tr key={type}>
                    <td data-label="Type">{type.replace("_", " ")}</td>
                    <td data-label="Total">{row.total}</td>
                    <td data-label="Accepted">{row.accepted}</td>
                    <td data-label="Dismissed">{row.dismissed}</td>
                    <td data-label="Pending">{row.pending}</td>
                  </tr>
                ))}
                {Object.keys(metrics.suggestions.by_type).length === 0 && (
                  <tr><td colSpan={5}>No suggestions yet.</td></tr>
                )}
              </tbody>
            </table>
          </div>
        </section>

        <section className="ds-card">
          <div className="ds-card__header">
            <h2 className="ds-card__title">Recent activity</h2>
            <p className="ds-card__description">Every transition is logged with actor and provenance.</p>
          </div>
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {audit.map((event) => (
              <li key={event.id} style={{ padding: "var(--space-2) 0", borderBottom: "var(--border-width) solid var(--color-border)" }}>
                <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)" }}>
                  <strong style={{ fontSize: "var(--text-caption)" }}>{event.event_type.replace(/_/g, " ")}</strong>
                  <span style={{ fontSize: "var(--text-caption)", color: "var(--color-text-muted)" }}>{formatDate(event.created_at)}</span>
                </div>
                <span style={{ fontSize: "var(--text-caption)", color: "var(--color-text-secondary)" }}>
                  by {event.actor}
                  {event.detail?.type ? ` · ${event.detail.type}` : ""}
                  {event.detail?.reason ? ` · ${event.detail.reason}` : ""}
                </span>
              </li>
            ))}
            {audit.length === 0 && <li style={{ color: "var(--color-text-muted)" }}>No activity yet.</li>}
          </ul>
        </section>
      </div>

      {metrics.ontology.zero_population_types.length > 0 && (
        <section className="ds-card" style={{ marginTop: "var(--space-4)" }}>
          <div className="ds-card__header">
            <h2 className="ds-card__title">Zero-population types</h2>
            <p className="ds-card__description">
              These types exist in the ontology but no ingested entity uses them. They are candidates
              for removal — or for a document that actually populates them.
            </p>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)" }}>
            {metrics.ontology.zero_population_types.map((name) => (
              <span key={name} className="ds-badge ds-badge--warning">{name}</span>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
