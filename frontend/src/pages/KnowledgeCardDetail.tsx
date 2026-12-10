import React, { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { kbGet, statusTone, formatDate } from "./kb/kbApi";
import { resolveActiveInstance, type InstanceSummary } from "./kb/activeInstance";

interface Section {
  name: string;
  content: string;
  word_limit?: number;
  source_document_ids?: string[];
  stale_facts?: string[];
  generated?: boolean;
  edited_by?: string;
  mode?: "narrative" | "evidence" | "gap" | string;
  evidence?: Array<{ n: number; kind: string; text: string; url?: string | null }>;
}

interface Source {
  id: string;
  title: string;
  url: string;
  status: string;
}

interface Page {
  id: string;
  card_code: string | null;
  entity_type: string;
  title: string;
  status: string;
  version: number;
  ontology_version: number;
  user_edited_sections: string[];
  sections: Record<string, Section>;
  sources?: Source[];
  created_at: string;
  updated_at: string | null;
  approved_at: string | null;
  approved_by: string | null;
}

export default function KnowledgeCardDetail() {
  const { cardId = "" } = useParams();
  const [instance, setInstance] = useState<InstanceSummary | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      setLoading(true);
      try {
        const active = await resolveActiveInstance();
        setInstance(active);
        if (!active) {
          setError("No knowledge base selected.");
          return;
        }
        const data = await kbGet<Page>(`/instances/${active.id}/pages/${cardId}`);
        setPage(data);
      } catch (err: any) {
        setError(err.message);
      } finally {
        setLoading(false);
      }
    })();
  }, [cardId]);

  if (loading) return <div className="ds-skeleton" style={{ height: "12rem" }} />;

  if (error || !page || !instance) {
    return (
      <div className="ds-alert ds-alert--danger">
        <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <div>
          <p className="ds-alert__title">Cannot open this card</p>
          <p className="ds-alert__body">{error || "Card not found in the active knowledge base."}</p>
          <Link to="/cards" className="ds-btn ds-btn--secondary ds-btn--sm" style={{ marginTop: "var(--space-2)" }}>
            Back to knowledge cards
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div>
      <div style={{ marginBottom: "var(--space-3)", display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
        <Link to="/cards" className="ds-btn ds-btn--ghost ds-btn--sm">
          <i className="fa-solid fa-arrow-left" aria-hidden="true" /> All cards
        </Link>
        <Link
          to={`/kb/${instance.id}?tab=wiki&page=${page.id}`}
          className="ds-btn ds-btn--secondary ds-btn--sm"
        >
          Edit in workspace
        </Link>
        <Link
          to={`/kb/${instance.id}?tab=wiki&page=${page.id}&view=history`}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          History
        </Link>
        <Link
          to={`/kb/${instance.id}?tab=wiki&page=${page.id}&view=discussion`}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          Discussion
        </Link>
      </div>

      <div className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between" }}>
          <div>
            <h1 style={{ margin: 0 }}>{page.title}</h1>
            <p className="ds-card__description">
              {page.card_code} · {page.entity_type} · version {page.version} · ontology v{page.ontology_version}
            </p>
            <p className="ds-field__hint" style={{ margin: 0 }}>
              {instance.name}
              {page.approved_at ? ` · approved ${formatDate(page.approved_at)} by ${page.approved_by}` : ""}
            </p>
          </div>
          <span className={`ds-badge ${statusTone(page.status)}`}>{page.status}</span>
        </div>
      </div>

      {Object.entries(page.sections).map(([key, section]) => (
        <section key={key} className="ds-card">
          <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)" }}>
            <div>
              <h2 style={{ margin: 0, fontSize: "var(--text-h4)" }}>{section.name}</h2>
              <p className="ds-field__hint" style={{ margin: 0 }}>
                {section.mode ? `${section.mode === "narrative" ? "summarised" : section.mode === "gap" ? "coverage gap" : "facts only"} · ` : ""}
                {section.content ? `${section.content.split(/\s+/).filter(Boolean).length} words · ` : ""}
                {(section.source_document_ids || []).length} source(s)
                {page.user_edited_sections.includes(key) ? " · manually edited" : ""}
                {section.edited_by ? ` · ${section.edited_by}` : ""}
              </p>
            </div>
          </div>
          <div className="kb-prose" style={{ marginTop: "var(--space-2)" }}>
            {section.content}
          </div>
          {section.stale_facts && section.stale_facts.length > 0 && (
            <p className="ds-field__hint" style={{ color: "var(--color-warning)" }}>
              Stale facts: {section.stale_facts.join(", ")}
            </p>
          )}
          {section.evidence && section.evidence.length > 0 && (
            <details style={{ marginTop: "var(--space-2)" }}>
              <summary style={{ cursor: "pointer", fontWeight: 600 }}>
                Evidence behind this section ({section.evidence.length})
              </summary>
              <ol style={{ paddingLeft: "1.4rem", marginTop: "var(--space-1)" }}>
                {section.evidence.map((item) => (
                  <li key={item.n} style={{ marginBottom: "var(--space-1)" }}>
                    <span className="ds-badge" style={{ marginRight: "var(--space-1)" }}>{item.kind}</span>
                    <span style={{ color: "var(--color-text-secondary)" }}>{item.text}</span>
                  </li>
                ))}
              </ol>
            </details>
          )}
        </section>
      ))}

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Provenance</h2>
          <p className="ds-card__description">Registry documents behind the statements above.</p>
        </div>
        {(page.sources || []).length === 0 ? (
          <p className="ds-field__hint">No registered sources linked to this card.</p>
        ) : (
          <ul style={{ margin: 0, paddingLeft: "1.2rem" }}>
            {(page.sources || []).map((source) => (
              <li key={source.id}>
                <a href={source.url} target="_blank" rel="noreferrer">{source.title}</a>{" "}
                <span className={`ds-badge ${statusTone(source.status)}`}>{source.status}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
