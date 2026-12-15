import React, { useState } from "react";
import { kbPut } from "../kbApi";
import GraphNodeSearch, { type PickedGraphNode } from "./GraphNodeSearch";
import type { KBInstance } from "../WorkspacePage";

export interface CardGraphNode {
  id: string;
  name: string;
  entity_type: string;
  role?: "primary" | "linked" | string;
  properties?: string[];
}

/**
 * The graph nodes a knowledge card is built on.
 *
 * A card is anchored to its primary node and may draw on additional graph
 * nodes (settlements, operations, legal frameworks). The bar shows every node
 * and lets a curator add or remove linked nodes; section-level bindings are
 * edited per section below.
 */
export default function CardGraphNodes({
  instance,
  pageId,
  nodes,
  linkedIds,
  onChanged,
}: {
  instance: KBInstance;
  pageId: string;
  nodes: CardGraphNode[];
  linkedIds: string[];
  onChanged: (page: any, message?: string) => Promise<void> | void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  const primary = nodes.find((node) => node.role === "primary");
  const linked = nodes.filter((node) => node.role !== "primary");

  const saveLinked = async (ids: string[], message: string) => {
    setBusy(true);
    setError(null);
    try {
      const data = await kbPut<{ page: any }>(
        `/instances/${instance.id}/pages/${pageId}/graph-nodes`,
        { entity_ids: ids }
      );
      await onChanged(data.page, message);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const addNode = (node: PickedGraphNode) => {
    const ids = Array.from(new Set([...linkedIds, node.id]));
    setAdding(false);
    void saveLinked(ids, `Linked graph node “${node.name}”.`);
  };

  const removeNode = (node: CardGraphNode) => {
    void saveLinked(
      linkedIds.filter((id) => id !== node.id),
      `Removed graph node “${node.name}” from this card.`
    );
  };

  const allNodeIds = nodes.map((node) => node.id);

  return (
    <div style={{ marginTop: "var(--space-2)" }}>
      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
        <span className="ds-field__hint" style={{ fontWeight: 600 }}>
          Built on graph nodes:
        </span>
        {primary && (
          <span className="ds-badge ds-badge--success" title="The primary graph node of this card">
            <i className="fa-solid fa-circle-dot" aria-hidden="true" /> {primary.name}
            <span style={{ opacity: 0.75 }}> · {primary.entity_type} · primary</span>
          </span>
        )}
        {linked.map((node) => (
          <span key={node.id} className="ds-badge" data-testid={`linked-node-${node.id}`}>
            {node.name}
            <span style={{ opacity: 0.75 }}> · {node.entity_type}</span>
            <button
              type="button"
              aria-label={`Remove graph node ${node.name}`}
              title="Remove this node from the card"
              disabled={busy}
              onClick={() => removeNode(node)}
              style={{
                marginLeft: "4px",
                background: "none",
                border: "none",
                cursor: "pointer",
                color: "inherit",
                padding: 0,
              }}
            >
              ×
            </button>
          </span>
        ))}
        <button
          type="button"
          className="ds-btn ds-btn--ghost ds-btn--sm"
          onClick={() => setAdding((value) => !value)}
          disabled={busy}
          aria-expanded={adding}
        >
          + Add graph node
        </button>
      </div>
      {error && (
        <p className="ds-field__hint" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}
      {adding && (
        <div
          style={{
            marginTop: "var(--space-2)",
            padding: "var(--space-2)",
            border: "var(--border-width) solid var(--color-border)",
            borderRadius: "8px",
          }}
        >
          <p className="ds-field__hint" style={{ marginTop: 0 }}>
            Add another graph node this card draws on. Nodes linked to a section are added automatically.
          </p>
          <GraphNodeSearch
            instance={instance}
            excludeIds={allNodeIds}
            onPick={addNode}
            ariaLabel="Search graph nodes to add to the card"
          />
        </div>
      )}
    </div>
  );
}
