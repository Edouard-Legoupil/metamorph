import React from "react";
import { Link } from "react-router-dom";

/**
 * About — what the system is and how the layers differ.
 *
 * The previous version claimed "Demo mode: all data is simulated". That was not
 * true of the ingestion, graph, or knowledge-base code and is exactly the kind of
 * statement that makes an operator distrust every number on every other screen.
 */
export default function About() {
  return (
    <div>
      <nav aria-label="Breadcrumb" style={{ marginBottom: "var(--space-2)" }}>
        <Link to="/admin" className="ds-btn ds-btn--ghost ds-btn--sm">
          <i className="fa-solid fa-arrow-left" aria-hidden="true" /> Administration
        </Link>
      </nav>

      <header style={{ marginBottom: "var(--space-4)" }}>
        <h1 style={{ marginBottom: "var(--space-1)" }}>About Metamorph</h1>
        <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
          A document-to-knowledge system for humanitarian operations. Documents are ingested, indexed
          into a knowledge graph, and curated into wiki cards that agents and staff can read.
        </p>
      </header>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">How the layers differ</h2>
        </div>
        <dl style={{ margin: 0 }}>
          {[
            {
              term: "Knowledge base",
              body:
                "An isolated environment with one ontology, a card-template set, a document registry, a vector index, a knowledge graph, and wiki pages. Each one owns a dedicated PostgreSQL database and a dedicated read-only MCP server.",
            },
            {
              term: "Consult",
              body:
                "Reading: wiki cards, the graph, and semantic search. No state changes. Available under Cards, Search, and the workspace's Cards tab.",
            },
            {
              term: "Manage",
              body:
                "Curating: validating candidate documents, resolving the suggestion queue, arbitrating contradictions. Every action is attributed and reversible where the schema allows.",
            },
            {
              term: "Configure",
              body:
                "Defining the instance: ontology, card templates, reference sites, thresholds, storage and lifecycle. Changes here increment versions and mark affected cards stale.",
            },
            {
              term: "Administer",
              body:
                "Platform concerns: deployment and knowledge-base settings, system status, and model endpoints. Nothing here is scoped to one knowledge base.",
            },
          ].map((row) => (
            <div key={row.term} style={{ borderTop: "var(--border-width) solid var(--color-border)", padding: "var(--space-2) 0" }}>
              <dt style={{ fontWeight: 600 }}>{row.term}</dt>
              <dd style={{ margin: "var(--space-1) 0 0", color: "var(--color-text-secondary)" }}>{row.body}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Guarantees</h2>
        </div>
        <ul style={{ margin: 0, paddingLeft: "1.2rem", lineHeight: 1.7 }}>
          <li>Cards are created only by an accepted, auto-accepted, or approved suggestion.</li>
          <li>Every status transition, merge, and card change is recorded in the instance audit trail.</li>
          <li>The knowledge graph is the source of truth; the vector index is derived and rebuildable.</li>
          <li>Deleting an instance drops its database and stops its MCP server; archiving keeps everything.</li>
          <li>An MCP server is read-only and bound to one database, so an agent cannot reach another instance.</li>
        </ul>
      </section>

      <p className="ds-field__hint">
        <Link to="/kb">Open the knowledge bases</Link> · <Link to="/admin/system">System status</Link>
      </p>
    </div>
  );
}
