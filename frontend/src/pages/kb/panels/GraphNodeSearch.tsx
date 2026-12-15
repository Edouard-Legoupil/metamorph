import React, { useState } from "react";
import { kbGet } from "../kbApi";
import type { KBInstance } from "../WorkspacePage";

export interface PickedGraphNode {
  id: string;
  name: string;
  entity_type: string;
  properties: string[];
}

/**
 * Search the knowledge graph for a node to link.
 *
 * Queries the same `/ontology/entities` route the ontology panel uses, so it
 * searches what extraction actually recorded (names + types), independent of
 * which nodes are already attached to the card.
 */
export default function GraphNodeSearch({
  instance,
  excludeIds = [],
  onPick,
  placeholder = "Search graph nodes by name…",
  ariaLabel = "Search graph nodes",
}: {
  instance: KBInstance;
  excludeIds?: string[];
  onPick: (node: PickedGraphNode) => void;
  placeholder?: string;
  ariaLabel?: string;
}) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<PickedGraphNode[]>([]);
  const [searching, setSearching] = useState(false);
  const [searched, setSearched] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const search = async () => {
    const q = query.trim();
    if (!q) return;
    setSearching(true);
    setError(null);
    try {
      const data = await kbGet<{ entities: Array<any> }>(
        `/instances/${instance.id}/ontology/entities?q=${encodeURIComponent(q)}&limit=20`
      );
      const nodes: PickedGraphNode[] = (data.entities || []).map((item) => {
        // The entities endpoint returns properties as [{name, values}].
        const rawProps = Array.isArray(item.properties) ? item.properties : [];
        const names: string[] = rawProps
          .map((prop: any) => (typeof prop === "string" ? prop : prop?.name))
          .filter(
            (value: any): value is string => typeof value === "string" && value.length > 0
          );
        return {
          id: item.id,
          name: item.name,
          entity_type: item.entity_type,
          properties: Array.from(new Set<string>(names)).sort(),
        };
      });
      setResults(nodes.filter((node) => !excludeIds.includes(node.id)));
      setSearched(true);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSearching(false);
    }
  };

  return (
    <div>
      <div style={{ display: "flex", gap: "var(--space-2)" }}>
        <input
          aria-label={ariaLabel}
          value={query}
          placeholder={placeholder}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              search();
            }
          }}
          style={{ flex: "1 1 12rem" }}
        />
        <button
          type="button"
          className="ds-btn ds-btn--secondary ds-btn--sm"
          onClick={search}
          disabled={searching || !query.trim()}
        >
          {searching ? "Searching…" : "Search"}
        </button>
      </div>
      {error && (
        <p className="ds-field__hint" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}
      {searched && results.length === 0 && !searching && (
        <p className="ds-field__hint">No graph node matches “{query.trim()}”.</p>
      )}
      {results.length > 0 && (
        <ul style={{ listStyle: "none", padding: 0, margin: "var(--space-2) 0 0" }}>
          {results.map((node) => (
            <li
              key={node.id}
              style={{
                display: "flex",
                gap: "var(--space-2)",
                justifyContent: "space-between",
                alignItems: "center",
                padding: "var(--space-1) 0",
                borderBottom: "var(--border-width) solid var(--color-border)",
              }}
            >
              <span>
                <strong>{node.name}</strong>{" "}
                <span className="ds-badge">{node.entity_type}</span>
                {node.properties.length > 0 && (
                  <span className="ds-field__hint"> · {node.properties.slice(0, 5).join(", ")}
                    {node.properties.length > 5 ? ` +${node.properties.length - 5}` : ""}
                  </span>
                )}
              </span>
              <button
                type="button"
                className="ds-btn ds-btn--secondary ds-btn--sm"
                onClick={() => onPick(node)}
              >
                Select
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
