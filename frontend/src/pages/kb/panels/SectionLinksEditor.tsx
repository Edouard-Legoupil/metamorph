import React, { useEffect, useMemo, useState } from "react";
import { kbPut } from "../kbApi";
import GraphNodeSearch, { type PickedGraphNode } from "./GraphNodeSearch";
import type { CardGraphNode } from "./CardGraphNodes";
import type { KBInstance } from "../WorkspacePage";

export interface ResolvedSectionLink {
  entity_id: string;
  property?: string | null;
  entity_name?: string | null;
  entity_type?: string | null;
  exists?: boolean;
}

/**
 * Bind one card section to graph nodes and properties.
 *
 * A link is either a whole node (all its properties and direct relationships)
 * or one specific property on a node. When links exist, the section's evidence
 * — both narrative generation and the deterministic fallback — comes from
 * exactly those links; an unlinked section keeps the automatic behaviour.
 */
export default function SectionLinksEditor({
  instance,
  pageId,
  sectionKey,
  links,
  nodes,
  onChanged,
  onRegenerate,
}: {
  instance: KBInstance;
  pageId: string;
  sectionKey: string;
  links: ResolvedSectionLink[];
  nodes: CardGraphNode[];
  onChanged: (page: any, message?: string) => Promise<void> | void;
  onRegenerate?: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nodeId, setNodeId] = useState<string>("");
  const [property, setProperty] = useState<string>("");
  const [extraNode, setExtraNode] = useState<PickedGraphNode | null>(null);
  const [searching, setSearching] = useState(false);

  // Candidate nodes: the card's graph nodes plus any node just found via search.
  const candidates: PickedGraphNode[] = useMemo(() => {
    const base = nodes.map((node) => ({
      id: node.id,
      name: node.name,
      entity_type: node.entity_type,
      properties: node.properties || [],
    }));
    if (extraNode && !base.some((node) => node.id === extraNode.id)) base.push(extraNode);
    return base;
  }, [nodes, extraNode]);

  useEffect(() => {
    if (!nodeId && candidates.length > 0) setNodeId(candidates[0].id);
  }, [candidates, nodeId]);

  const selectedNode = candidates.find((node) => node.id === nodeId) || null;

  const save = async (next: ResolvedSectionLink[], message: string) => {
    setBusy(true);
    setError(null);
    try {
      const data = await kbPut<{ page: any }>(
        `/instances/${instance.id}/pages/${pageId}/sections/${sectionKey}/links`,
        { links: next.map((link) => ({ entity_id: link.entity_id, property: link.property || null })) }
      );
      await onChanged(data.page, message);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const addLink = () => {
    if (!selectedNode) return;
    const next = [
      ...links.map((link) => ({
        entity_id: link.entity_id,
        property: link.property || null,
        entity_name: link.entity_name,
        entity_type: link.entity_type,
        exists: link.exists,
      })),
      {
        entity_id: selectedNode.id,
        property: property || null,
        entity_name: selectedNode.name,
        entity_type: selectedNode.entity_type,
        exists: true,
      },
    ];
    const label = property
      ? `${selectedNode.name}.${property}`
      : selectedNode.name;
    void save(next, `Linked section to ${label}.`);
    setProperty("");
  };

  const removeLink = (index: number) => {
    const next = links.filter((_, i) => i !== index);
    void save(next, "Section links updated.");
  };

  return (
    <div
      style={{
        marginTop: "var(--space-3)",
        padding: "var(--space-3)",
        border: "var(--border-width) solid var(--color-border)",
        borderRadius: "8px",
        background: "var(--color-surface-sunken)",
      }}
      aria-label={`Graph links for section ${sectionKey}`}
    >
      <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", flexWrap: "wrap" }}>
        <strong>Graph links</strong>
        <span className="ds-field__hint">
          Which graph nodes and properties this section draws on. With links set,
          the section uses exactly these; with none, it falls back to the automatic topic-matching.
        </span>
      </div>

      {error && (
        <p className="ds-field__hint" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}

      {links.length === 0 ? (
        <p className="ds-field__hint">No graph links yet — this section uses the automatic evidence selection.</p>
      ) : (
        <ul style={{ listStyle: "none", padding: 0, margin: "var(--space-2) 0" }}>
          {links.map((link, index) => (
            <li
              key={`${link.entity_id}-${link.property || "node"}-${index}`}
              style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", padding: "2px 0" }}
            >
              <span className={`ds-badge ${link.exists === false ? "ds-badge--danger" : ""}`}>
                {link.exists === false
                  ? `missing node ${link.entity_id}`
                  : `${link.entity_name || link.entity_id}${link.entity_type ? ` · ${link.entity_type}` : ""}`}
              </span>
              <span style={{ fontSize: "0.9em" }}>
                {link.property ? (
                  <>
                    property <code>{link.property}</code>
                  </>
                ) : (
                  "whole node (all properties & relationships)"
                )}
              </span>
              <button
                type="button"
                className="ds-btn ds-btn--ghost ds-btn--sm"
                disabled={busy}
                onClick={() => removeLink(index)}
                aria-label={`Remove link ${link.entity_name || link.entity_id} ${link.property || ""}`}
              >
                Remove
              </button>
            </li>
          ))}
        </ul>
      )}

      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "flex-end", marginTop: "var(--space-2)" }}>
        <label className="ds-field" style={{ margin: 0 }}>
          <span className="ds-field__hint">Node</span>
          <select
            aria-label="Graph node to link"
            value={nodeId}
            onChange={(event) => {
              setNodeId(event.target.value);
              setProperty("");
            }}
            disabled={busy || candidates.length === 0}
          >
            {candidates.length === 0 && <option value="">No graph nodes on this card</option>}
            {candidates.map((node) => (
              <option key={node.id} value={node.id}>
                {node.name} ({node.entity_type})
              </option>
            ))}
          </select>
        </label>
        <label className="ds-field" style={{ margin: 0 }}>
          <span className="ds-field__hint">Property</span>
          <select
            aria-label="Property to link"
            value={property}
            onChange={(event) => setProperty(event.target.value)}
            disabled={busy || !selectedNode}
          >
            <option value="">Whole node (all properties &amp; relationships)</option>
            {(selectedNode?.properties || []).map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          className="ds-btn ds-btn--secondary ds-btn--sm"
          onClick={addLink}
          disabled={busy || !selectedNode}
        >
          Add link
        </button>
        <button
          type="button"
          className="ds-btn ds-btn--ghost ds-btn--sm"
          onClick={() => setSearching((value) => !value)}
          disabled={busy}
          aria-expanded={searching}
        >
          Find another node…
        </button>
      </div>

      {searching && (
        <div style={{ marginTop: "var(--space-2)" }}>
          <GraphNodeSearch
            instance={instance}
            onPick={(node) => {
              setExtraNode(node);
              setNodeId(node.id);
              setProperty("");
              setSearching(false);
            }}
            ariaLabel="Search graph nodes for a section link"
          />
        </div>
      )}

      {links.length > 0 && onRegenerate && (
        <p style={{ margin: "var(--space-2) 0 0" }}>
          <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={onRegenerate} disabled={busy}>
            Regenerate section from these links
          </button>
        </p>
      )}
    </div>
  );
}
