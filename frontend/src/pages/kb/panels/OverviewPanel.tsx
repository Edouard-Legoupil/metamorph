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
  onGoToTab,
}: {
  instance: KBInstance;
  journey: Journey;
  onChanged: () => Promise<void>;
  onGoToTab?: (tab: string) => void;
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
  // Every phase maps to a destination the user can actually reach. The old
  // mapping returned `action: null` for registry/validation, so the banner
  // told the user what to do and rendered no button.
  const nextAction = (() => {
    const go = (tab: string, label: string) => ({
      label,
      action: onGoToTab ? () => onGoToTab(tab) : null,
    });
    if (!next) return { label: "Open the cards", action: onGoToTab ? () => onGoToTab("wiki") : null };
    switch (next.key) {
      case "ontology":
        return go("ontology", "Open ontology");
      case "templates":
        return go("templates", "Open card templates");
      case "registry":
        return go("sites", "Open sources");
      case "validation":
        return go("candidates", "Review candidates");
      case "ingestion":
      case "indexing":
        return { label: busy ? "Working…" : "Ingest & index", action: () => run("pipeline") };
      case "refinement":
        return go("ontology", "Review ontology proposals");
      case "suggestions":
        return go("suggestions", "Open suggestion queue");
      case "consumption":
        return go("wiki", "Open cards");
      default:
        return { label: "Continue", action: onGoToTab ? () => onGoToTab("registry") : null };
    }
  })();

  const attention: Array<{ label: string; detail: string; tab: string; cta: string; tone: string }> = [];
  const candidatesPending = metrics.registry.by_status?.candidate ?? 0;
  if (candidatesPending > 0) {
    attention.push({
      label: `${candidatesPending} candidate document(s) await review`,
      detail: "Nothing enters the knowledge base until you validate or reject them.",
      tab: "candidates",
      cta: "Review candidates",
      tone: "ds-alert--info",
    });
  }
  if (metrics.suggestions.pending > 0) {
    attention.push({
      label: `${metrics.suggestions.pending} suggestion(s) await a decision`,
      detail: "Accept, dismiss with a reason, or resolve contradictions.",
      tab: "suggestions",
      cta: "Open suggestion queue",
      tone: "ds-alert--info",
    });
  }
  if (metrics.wiki.stale > 0) {
    attention.push({
      label: `${metrics.wiki.stale} card(s) predate the documents that inform them`,
      detail: "Drafts can be regenerated; approved cards need a curator's review.",
      tab: "wiki",
      cta: "Open cards",
      tone: "ds-alert--warning",
    });
  }
  if ((metrics.registry.ingestion_failures ?? 0) + (metrics.registry.indexing_failures ?? 0) > 0) {
    attention.push({
      label: `${(metrics.registry.ingestion_failures ?? 0) + (metrics.registry.indexing_failures ?? 0)} ingestion or indexing failure(s)`,
      detail: "Open a document to read its extraction record and tune parameters per document.",
      tab: "registry",
      cta: "Open documents",
      tone: "ds-alert--warning",
    });
  }
  if (metrics.ontology.zero_population_types.length > 0) {
    attention.push({
      label: `${metrics.ontology.zero_population_types.length} ontology type(s) have no populated entity`,
      detail: "Candidates for removal — or for a document that actually populates them.",
      tab: "ontology",
      cta: "Open ontology",
      tone: "ds-alert--warning",
    });
  }

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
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
              {nextAction.label}
            </button>
          )}
        </div>
      )}

      {attention.length > 0 && (
        <section className="ds-card" aria-label="Needs attention">
          <div className="ds-card__header">
            <h2 className="ds-card__title">Needs attention</h2>
            <p className="ds-card__description">Work waiting on a person, first.</p>
          </div>
          <div style={{ display: "grid", gap: "var(--space-2)" }}>
            {attention.map((item) => (
              <div key={item.label} className={`ds-alert ${item.tone}`} style={{ marginBottom: 0, alignItems: "center" }}>
                <i className="fa-solid fa-circle-exclamation" aria-hidden="true" />
                <div style={{ flex: 1 }}>
                  <p className="ds-alert__title" style={{ marginBottom: 0 }}>{item.label}</p>
                  <p className="ds-alert__body">{item.detail}</p>
                </div>
                {onGoToTab && (
                  <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => onGoToTab(item.tab)}>
                    {item.cta}
                  </button>
                )}
              </div>
            ))}
          </div>
        </section>
      )}

      <section style={{ marginBottom: "var(--space-4)" }} aria-label="Work to do">
        <h2 style={{ fontSize: "var(--text-h4)", margin: "0 0 var(--space-2)" }}>Work to do</h2>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(13rem, 1fr))", gap: "var(--space-3)" }}>
          <Metric
            label="Pending suggestions"
            value={String(metrics.suggestions.pending)}
            hint={`${metrics.suggestions.accepted} accepted · ${metrics.suggestions.dismissed} dismissed`}
          />
          <Metric
            label="Candidates awaiting review"
            value={String(candidatesPending)}
            hint={`${metrics.registry.documents} document(s) in the registry`}
          />
          <Metric
            label="Auto-accept precision"
            value={`${number(metrics.auto_accept.precision)}%`}
            hint={`${metrics.auto_accept.accepted} auto-accepted · ${metrics.auto_accept.reverted} reverted · threshold ${metrics.auto_accept.threshold}`}
          />
        </div>
      </section>

      <section style={{ marginBottom: "var(--space-4)" }} aria-label="Quality">
        <h2 style={{ fontSize: "var(--text-h4)", margin: "0 0 var(--space-2)" }}>Quality</h2>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(13rem, 1fr))", gap: "var(--space-3)" }}>
          <Metric
            label="Suggestion acceptance"
            value={`${number(metrics.suggestions.acceptance_rate)}%`}
            hint={`${metrics.suggestions.accepted} accepted · ${metrics.suggestions.dismissed} dismissed`}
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
        </div>
      </section>

      <section style={{ marginBottom: "var(--space-4)" }} aria-label="Content">
        <h2 style={{ fontSize: "var(--text-h4)", margin: "0 0 var(--space-2)" }}>Content</h2>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(13rem, 1fr))", gap: "var(--space-3)" }}>
          <Metric
            label="Registry"
            value={String(metrics.registry.documents)}
            hint={Object.entries(metrics.registry.by_status).map(([k, v]) => `${k} ${v}`).join(" · ")}
          />
          <Metric
            label="Cards"
            value={String(metrics.wiki.pages)}
            hint={`${metrics.wiki.approved} approved · ${metrics.wiki.stale} stale · ${metrics.wiki.user_edited} with manual edits`}
          />
        </div>
      </section>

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
          <details>
            <summary style={{ cursor: "pointer" }}>Show the last {audit.length} event(s)</summary>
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
          </details>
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
