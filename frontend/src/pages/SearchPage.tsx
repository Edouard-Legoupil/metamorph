import React, { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { kbGet } from "./kb/kbApi";
import { resolveActiveInstance, type InstanceSummary } from "./kb/activeInstance";

/**
 * Consultation: ask the active knowledge base a question.
 *
 * This replaces the old /search screen, which called an endpoint that does not
 * exist (/api/v1/search) and therefore never returned anything. Search is
 * scoped to one instance by construction: the vector index it reads lives in
 * that instance's database.
 */

interface Hit {
  document_id: string;
  title: string;
  url: string;
  snippet: string;
  similarity: number;
  chunk_index: number;
}

interface Entity {
  id: string;
  name: string;
  entity_type: string;
  properties: Record<string, any>;
}

export default function SearchPage() {
  const [instance, setInstance] = useState<InstanceSummary | null>(null);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<Hit[]>([]);
  const [degraded, setDegraded] = useState<string | null>(null);
  const [searched, setSearched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [entities, setEntities] = useState<Entity[]>([]);
  const [typeFilter, setTypeFilter] = useState("all");

  useEffect(() => {
    (async () => {
      try {
        const active = await resolveActiveInstance();
        setInstance(active);
        if (active) {
          const graph = await kbGet<{ entities: Entity[] }>(`/instances/${active.id}/graph?limit=400`);
          setEntities(graph.entities);
        }
      } catch (err: any) {
        setError(err.message);
      }
    })();
  }, []);

  const entityMatches = useMemo(() => {
    if (!query.trim()) return [];
    const term = query.trim().toLowerCase();
    return entities
      .filter((entity) => entity.name.toLowerCase().includes(term))
      .filter((entity) => typeFilter === "all" || entity.entity_type === typeFilter)
      .slice(0, 12);
  }, [entities, query, typeFilter]);

  const entityTypes = useMemo(
    () => Array.from(new Set(entities.map((entity) => entity.entity_type))).sort(),
    [entities]
  );

  const run = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!instance || !query.trim()) return;
    setBusy(true);
    setError(null);
    setDegraded(null);
    try {
      const data = await kbGet<{ results: Hit[]; degraded: string | null }>(
        `/instances/${instance.id}/search?q=${encodeURIComponent(query)}&limit=12`
      );
      setResults(data.results);
      setDegraded(data.degraded);
      setSearched(true);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  if (!instance) {
    return (
      <div className="ds-empty">
        <i className="fa-solid fa-magnifying-glass" aria-hidden="true" />
        <p>No knowledge base selected.</p>
        <Link to="/kb" className="ds-btn ds-btn--primary ds-btn--sm">Choose a knowledge base</Link>
      </div>
    );
  }

  return (
    <div>
      <header style={{ marginBottom: "var(--space-4)" }}>
        <h1 style={{ marginBottom: "var(--space-1)" }}>Search</h1>
        <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
          Asking <strong>{instance.name}</strong>. Results come from its derived vector index; entity
          matches come from its knowledge graph. Switch knowledge base in the top menu to search another.
        </p>
      </header>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      <form className="ds-card" onSubmit={run}>
        <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="e.g. sanitation coverage Kakuma"
            aria-label="Search this knowledge base"
            style={{ flex: "1 1 20rem" }}
          />
          <button type="submit" className="ds-btn ds-btn--primary" disabled={busy}>
            {busy ? "Searching…" : "Search"}
          </button>
        </div>
        <p className="ds-field__hint" style={{ marginBottom: 0 }}>
          Semantic search needs the embedding server. When it is unavailable the screen says so instead
          of returning nothing.
        </p>
      </form>

      {degraded && (
        <div className="ds-alert ds-alert--warning" role="status">
          <i className="fa-solid fa-plug" aria-hidden="true" />
          <div>
            <p className="ds-alert__title">Semantic search unavailable</p>
            <p className="ds-alert__body">
              {degraded}. Entity matches below still work, because they read the graph rather than the
              index.
            </p>
          </div>
        </div>
      )}

      {entityMatches.length > 0 && (
        <section className="ds-card">
          <div className="ds-card__header">
            <h2 className="ds-card__title">Named entities</h2>
            <p className="ds-card__description">Graph nodes whose name contains “{query}”.</p>
          </div>
          <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap", marginBottom: "var(--space-2)" }}>
            <button
              type="button"
              className={`ds-btn ds-btn--sm ${typeFilter === "all" ? "ds-btn--brand" : "ds-btn--ghost"}`}
              onClick={() => setTypeFilter("all")}
            >
              All types
            </button>
            {entityTypes.slice(0, 8).map((type) => (
              <button
                key={type}
                type="button"
                className={`ds-btn ds-btn--sm ${typeFilter === type ? "ds-btn--brand" : "ds-btn--ghost"}`}
                onClick={() => setTypeFilter(type)}
              >
                {type}
              </button>
            ))}
          </div>
          <ul style={{ margin: 0, paddingLeft: "1.2rem" }}>
            {entityMatches.map((entity) => (
              <li key={entity.id}>
                <strong>{entity.name}</strong> <span className="ds-badge">{entity.entity_type}</span>
                <span className="ds-field__hint">
                  {" "}
                  {Object.keys(entity.properties || {}).length} properties
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Passages</h2>
          <p className="ds-card__description">
            {searched
              ? `${results.length} passage(s), ranked by similarity.`
              : "Run a search to see matching passages from the ingested registry."}
          </p>
        </div>
        {searched && results.length === 0 && !degraded && (
          <p className="ds-field__hint">No passage matched. Try a broader term, or check that documents are ingested.</p>
        )}
        <div>
          {results.map((hit, index) => (
            <article
              key={`${hit.document_id}-${hit.chunk_index}-${index}`}
              style={{ padding: "var(--space-2) 0", borderBottom: "var(--border-width) solid var(--color-border)" }}
            >
              <div style={{ display: "flex", gap: "var(--space-2)", justifyContent: "space-between", flexWrap: "wrap" }}>
                <a href={hit.url} target="_blank" rel="noreferrer"><strong>{hit.title}</strong></a>
                <span className={`ds-badge ${hit.similarity >= 0.5 ? "ds-badge--success" : ""}`}>
                  similarity {hit.similarity.toFixed(3)}
                </span>
              </div>
              <p style={{ margin: "var(--space-1) 0 0", color: "var(--color-text-secondary)" }}>{hit.snippet}</p>
            </article>
          ))}
        </div>
      </section>
    </div>
  );
}
