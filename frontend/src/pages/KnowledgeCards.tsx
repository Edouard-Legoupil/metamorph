import React, { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { kbGet, statusTone } from "./kb/kbApi";
import { resolveActiveInstance, type InstanceSummary } from "./kb/activeInstance";

/**
 * The configured knowledge cards of the active instance.
 *
 * This is the page a curator opens at /cards. It reads the instance selected in
 * the navbar — not a global, hard-coded list — so the six authored templates and
 * every instantiated card belong to the same knowledge base the rest of the UI
 * is showing.
 */

interface TemplateSection {
  key: string;
  name: string;
  word_limit?: number;
  graph_sources?: string[];
}

interface Template {
  id: string;
  entity_type: string;
  card_code: string;
  name: string;
  description: string | null;
  sections: TemplateSection[];
  ontology_version: number;
  is_default: boolean;
}

interface Page {
  id: string;
  template_id: string | null;
  card_code: string | null;
  entity_type: string;
  title: string;
  status: string;
  version: number;
  user_edited_sections: string[];
  confidence: number | null;
  updated_at: string | null;
}

export default function KnowledgeCards() {
  const [instance, setInstance] = useState<InstanceSummary | null>(null);
  const [templates, setTemplates] = useState<Template[]>([]);
  const [pages, setPages] = useState<Page[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoading(true);
      setError(null);
      try {
        const active = await resolveActiveInstance();
        if (cancelled) return;
        if (!active) {
          setInstance(null);
          setTemplates([]);
          setPages([]);
          return;
        }
        const [templateData, pageData] = await Promise.all([
          kbGet<{ templates: Template[] }>(`/instances/${active.id}/templates`),
          kbGet<{ pages: Page[] }>(`/instances/${active.id}/pages`),
        ]);
        if (cancelled) return;
        setInstance(active);
        setTemplates(templateData.templates);
        setPages(pageData.pages);
      } catch (err: any) {
        if (!cancelled) setError(err.message);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const pagesByTemplate = useMemo(() => {
    const grouped: Record<string, Page[]> = {};
    pages.forEach((page) => {
      const key = page.template_id || page.card_code || page.entity_type;
      grouped[key] = grouped[key] || [];
      grouped[key].push(page);
    });
    return grouped;
  }, [pages]);

  const unmatchedPages = useMemo(
    () => pages.filter((page) => !templates.some((template) => template.id === page.template_id)),
    [pages, templates]
  );

  if (loading) return <div className="ds-skeleton" style={{ height: "12rem" }} />;

  if (error) {
    return (
      <div className="ds-alert ds-alert--danger" role="alert">
        <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <div>
          <p className="ds-alert__title">Cannot load knowledge cards</p>
          <p className="ds-alert__body">{error}</p>
        </div>
      </div>
    );
  }

  if (!instance) {
    return (
      <div className="ds-empty">
        <i className="fa-solid fa-database" aria-hidden="true" />
        <p>No knowledge base selected.</p>
        <p>Create or open a knowledge base, then choose it in the top menu.</p>
        <Link to="/kb" className="ds-btn ds-btn--primary ds-btn--sm" style={{ marginTop: "var(--space-2)" }}>
          Go to knowledge bases
        </Link>
      </div>
    );
  }

  return (
    <div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-3)", alignItems: "flex-end", marginBottom: "var(--space-4)" }}>
        <div style={{ flex: "1 1 24rem" }}>
          <h1 style={{ marginBottom: "var(--space-1)" }}>Knowledge cards</h1>
          <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
            The card templates configured in <strong>{instance.name}</strong> and the cards instantiated
            from them. Switch knowledge base in the top menu to see another instance.
          </p>
        </div>
        <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
          <span className="ds-badge">{templates.length} templates</span>
          <span className="ds-badge">{pages.length} cards</span>
          <Link to={`/kb/${instance.id}`} className="ds-btn ds-btn--secondary ds-btn--sm">
            Open workspace
          </Link>
        </div>
      </div>

      {templates.length === 0 ? (
        <div className="ds-empty">
          <i className="fa-solid fa-table-columns" aria-hidden="true" />
          <p>This instance has no card templates yet.</p>
          <p>Generate defaults or author a template in the workspace.</p>
          <Link to={`/kb/${instance.id}`} className="ds-btn ds-btn--primary ds-btn--sm" style={{ marginTop: "var(--space-2)" }}>
            Open workspace
          </Link>
        </div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(20rem, 1fr))", gap: "var(--space-3)" }}>
          {templates.map((template) => {
            const instantiated = pagesByTemplate[template.id] || [];
            return (
              <article key={template.id} className="ds-card" style={{ marginBottom: 0 }}>
                <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)", alignItems: "flex-start" }}>
                  <div>
                    <h2 className="ds-card__title">{template.name}</h2>
                    <p className="ds-card__description">
                      {template.card_code} · {template.entity_type} · {template.sections.length} sections
                    </p>
                  </div>
                  <span className={`ds-badge ${template.card_code.startsWith("AUTO-") ? "" : "ds-badge--success"}`}>
                    {template.card_code.startsWith("AUTO-")
                      ? "generated"
                      : template.is_default
                      ? "configured"
                      : "custom"}
                  </span>
                </div>

                {template.description && (
                  <p style={{ color: "var(--color-text-secondary)", marginTop: "var(--space-2)" }}>
                    {template.description.length > 240
                      ? `${template.description.slice(0, 240)}…`
                      : template.description}
                  </p>
                )}

                <details style={{ marginTop: "var(--space-2)" }}>
                  <summary style={{ cursor: "pointer", fontWeight: 600 }}>
                    Sections ({template.sections.length})
                  </summary>
                  <ol style={{ paddingLeft: "1.2rem", marginTop: "var(--space-1)" }}>
                    {template.sections.map((section) => (
                      <li key={section.key}>
                        {section.name}
                        {section.word_limit ? (
                          <span className="ds-field__hint"> · {section.word_limit} words</span>
                        ) : null}
                      </li>
                    ))}
                  </ol>
                </details>

                <div style={{ marginTop: "var(--space-3)" }}>
                  <p className="ds-field__hint" style={{ marginBottom: "var(--space-1)" }}>
                    Instantiated cards ({instantiated.length})
                  </p>
                  {instantiated.length === 0 ? (
                    <p className="ds-field__hint">None yet. Approve a suggestion in the workspace.</p>
                  ) : (
                    <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
                      {instantiated.map((page) => (
                        <li key={page.id} style={{ marginBottom: "var(--space-1)" }}>
                          <Link to={`/cards/${page.id}`} style={{ display: "flex", gap: "var(--space-2)", alignItems: "center" }}>
                            <span className={`ds-badge ${statusTone(page.status)}`}>{page.status}</span>
                            <span>{page.title}</span>
                            <span className="ds-field__hint">v{page.version}</span>
                          </Link>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}

      {unmatchedPages.length > 0 && (
        <section className="ds-card" style={{ marginTop: "var(--space-4)" }}>
          <div className="ds-card__header">
            <h2 className="ds-card__title">Other cards</h2>
            <p className="ds-card__description">Cards whose template has since been replaced or removed.</p>
          </div>
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {unmatchedPages.map((page) => (
              <li key={page.id} style={{ marginBottom: "var(--space-1)" }}>
                <Link to={`/cards/${page.id}`}>
                  <span className={`ds-badge ${statusTone(page.status)}`}>{page.status}</span> {page.title}
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
