import React, { useMemo, useState } from "react";

/**
 * Multi-select pickers backed by the knowledge base's current ontology.
 *
 * A section's "graph sources" are descriptive phrases that should name ontology
 * types, and its "ontology fields" are properties or relationships the ontology
 * declares. Both used to be free-text comma inputs, which made it easy to typo
 * a property name into a compliance error. These pickers read the instance's
 * ontology (entity types, their properties and relationships) and let the
 * curator tick several at once; free-text sources are still allowed because the
 * authored definitions use phrases like "FundingInstrument sector history".
 */

export interface OntologyProperty {
  name: string;
  label?: string;
  datatype?: string;
  description?: string;
}

export interface OntologyTypeRelationship {
  name: string;
  label?: string;
  target?: string | null;
  inherited?: boolean;
}

export interface OntologyEntityType {
  name: string;
  label?: string;
  description?: string;
  parent?: string | null;
  properties?: OntologyProperty[];
  relationships?: OntologyTypeRelationship[];
}

export interface OntologyRelationship {
  name: string;
  label?: string;
  description?: string;
  from?: string | null;
  to?: string | null;
}

function mentionsType(source: string, typeName: string): boolean {
  // Same substring test the compliance checker uses for graph sources.
  return Boolean(typeName) && source.toLowerCase().includes(typeName.toLowerCase());
}

function Chip({
  label,
  onRemove,
  removeLabel,
  tone,
}: {
  label: string;
  onRemove: () => void;
  removeLabel: string;
  tone?: "danger" | "warning";
}) {
  const cls =
    tone === "danger"
      ? "ds-badge ds-badge--danger"
      : tone === "warning"
      ? "ds-badge ds-badge--warning"
      : "ds-badge";
  return (
    <span className={cls} style={{ display: "inline-flex", alignItems: "center", gap: "4px" }}>
      {label}
      <button
        type="button"
        aria-label={removeLabel}
        title={removeLabel}
        onClick={onRemove}
        style={{
          background: "none",
          border: "none",
          cursor: "pointer",
          color: "inherit",
          padding: 0,
          lineHeight: 1,
        }}
      >
        ×
      </button>
    </span>
  );
}

/**
 * Graph sources for one section: pick ontology entity types (multi-select)
 * and/or add free-text sources.
 */
export function GraphSourcePicker({
  entityTypes,
  value,
  onChange,
  idPrefix,
}: {
  entityTypes: OntologyEntityType[];
  value: string[];
  onChange: (next: string[]) => void;
  idPrefix: string;
}) {
  const [custom, setCustom] = useState("");
  const [filter, setFilter] = useState("");

  const sources = Array.isArray(value) ? value : [];
  const sortedTypes = useMemo(
    () => [...(entityTypes || [])].sort((a, b) => (a.name || "").localeCompare(b.name || "")),
    [entityTypes]
  );
  const filteredTypes = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    if (!needle) return sortedTypes;
    return sortedTypes.filter(
      (type) =>
        type.name.toLowerCase().includes(needle) ||
        (type.label || "").toLowerCase().includes(needle)
    );
  }, [sortedTypes, filter]);

  const add = (source: string) => {
    const trimmed = source.trim();
    if (!trimmed) return;
    if (sources.some((item) => item.trim().toLowerCase() === trimmed.toLowerCase())) return;
    onChange([...sources, trimmed]);
  };

  const remove = (index: number) => onChange(sources.filter((_, i) => i !== index));

  const toggleType = (type: OntologyEntityType) => {
    const present = sources.some((source) => mentionsType(source, type.name));
    if (present) {
      onChange(sources.filter((source) => !mentionsType(source, type.name)));
    } else {
      add(`${type.name} nodes`);
    }
  };

  return (
    <div aria-label={`Graph sources picker ${idPrefix}`}>
      {sources.length > 0 ? (
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginBottom: "var(--space-2)" }}>
          {sources.map((source, index) => (
            <Chip
              key={`${source}-${index}`}
              label={source}
              onRemove={() => remove(index)}
              removeLabel={`Remove graph source ${source}`}
            />
          ))}
        </div>
      ) : (
        <p className="ds-field__hint" style={{ margin: "0 0 var(--space-2)" }}>
          No graph sources yet. Pick ontology types below, or add a custom source.
        </p>
      )}

      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
        <input
          aria-label={`Filter ontology types for section ${idPrefix}`}
          placeholder="Filter ontology types…"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
          style={{ flex: "1 1 10rem" }}
        />
        <span className="ds-field__hint">{filteredTypes.length} type(s)</span>
      </div>

      <fieldset
        style={{
          border: "var(--border-width) solid var(--color-border)",
          borderRadius: "6px",
          padding: "var(--space-2)",
          margin: "var(--space-2) 0 0",
          maxHeight: "13rem",
          overflowY: "auto",
        }}
      >
        <legend className="ds-field__hint" style={{ padding: "0 4px" }}>
          Ontology entity types (multi-select)
        </legend>
        {filteredTypes.length === 0 ? (
          <p className="ds-field__hint" style={{ margin: 0 }}>
            {entityTypes.length === 0
              ? "This knowledge base has no entity types in its ontology yet."
              : "No ontology type matches this filter."}
          </p>
        ) : (
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(11rem, 1fr))", gap: "2px" }}>
            {filteredTypes.map((type) => {
              const checked = sources.some((source) => mentionsType(source, type.name));
              const inputId = `gs-${idPrefix}-${type.name}`;
              return (
                <label key={type.name} htmlFor={inputId} style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                  <input
                    id={inputId}
                    type="checkbox"
                    checked={checked}
                    onChange={() => toggleType(type)}
                  />
                  <span title={type.description || type.label || type.name}>
                    {type.label || type.name}
                  </span>
                </label>
              );
            })}
          </div>
        )}
      </fieldset>

      <div style={{ display: "flex", gap: "var(--space-2)", marginTop: "var(--space-2)" }}>
        <input
          aria-label={`Custom graph source for section ${idPrefix}`}
          placeholder="Add custom source, e.g. entity properties"
          value={custom}
          onChange={(event) => setCustom(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              add(custom);
              setCustom("");
            }
          }}
          style={{ flex: "1 1 14rem" }}
        />
        <button
          type="button"
          className="ds-btn ds-btn--secondary ds-btn--sm"
          onClick={() => {
            add(custom);
            setCustom("");
          }}
          disabled={!custom.trim()}
        >
          Add source
        </button>
      </div>
    </div>
  );
}

/**
 * Ontology fields for one section: multi-select properties of the selected
 * entity type and relationships declared by the ontology.
 */
export function OntologyFieldsPicker({
  entityType,
  entityTypes,
  relationships,
  value,
  onChange,
  idPrefix,
}: {
  entityType: string;
  entityTypes: OntologyEntityType[];
  relationships?: OntologyRelationship[];
  value: string[];
  onChange: (next: string[]) => void;
  idPrefix: string;
}) {
  const [filter, setFilter] = useState("");

  const selected = useMemo(() => {
    const names: string[] = [];
    for (const field of value || []) {
      const name = typeof field === "string" ? field : (field as any)?.name;
      if (typeof name === "string" && name.trim() && !names.includes(name)) names.push(name);
    }
    return names;
  }, [value]);

  const typeDef = (entityTypes || []).find((type) => type.name === entityType);
  const properties = useMemo(
    () =>
      [...(typeDef?.properties || [])].sort((a, b) =>
        (a.label || a.name).localeCompare(b.label || b.name)
      ),
    [typeDef]
  );

  const relList = useMemo(() => {
    const seen = new Map<string, OntologyRelationship>();
    for (const rel of relationships || []) {
      if (rel?.name) seen.set(rel.name, rel);
    }
    for (const type of entityTypes || []) {
      for (const rel of type.relationships || []) {
        if (!rel?.name) continue;
        if (!seen.has(rel.name)) {
          seen.set(rel.name, {
            name: rel.name,
            label: rel.label,
            from: type.name,
            to: rel.target || null,
          });
        }
      }
    }
    const list = Array.from(seen.values());
    const local = new Set((typeDef?.relationships || []).map((rel) => rel.name));
    return list.sort((a, b) => {
      const aLocal = local.has(a.name) ? 0 : 1;
      const bLocal = local.has(b.name) ? 0 : 1;
      if (aLocal !== bLocal) return aLocal - bLocal;
      return a.name.localeCompare(b.name);
    });
  }, [relationships, entityTypes, typeDef]);

  const needle = filter.trim().toLowerCase();
  const filteredProps = properties.filter(
    (prop) =>
      !needle ||
      prop.name.toLowerCase().includes(needle) ||
      (prop.label || "").toLowerCase().includes(needle)
  );
  const filteredRels = relList.filter(
    (rel) =>
      !needle ||
      rel.name.toLowerCase().includes(needle) ||
      (rel.label || "").toLowerCase().includes(needle)
  );

  const validNames = new Set(
    [...properties.map((prop) => prop.name), ...relList.map((rel) => rel.name)].filter(Boolean)
  );
  const unknown = selected.filter((name) => !validNames.has(name));

  const toggle = (name: string) => {
    if (selected.includes(name)) onChange(selected.filter((item) => item !== name));
    else onChange([...selected, name]);
  };

  return (
    <div aria-label={`Ontology fields picker ${idPrefix}`}>
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginBottom: "var(--space-2)" }}>
        {selected.length === 0 ? (
          <span className="ds-field__hint">No fields mapped yet.</span>
        ) : (
          selected.map((name) => (
            <Chip
              key={name}
              label={name}
              tone={validNames.has(name) ? undefined : "danger"}
              onRemove={() => toggle(name)}
              removeLabel={`Remove field ${name}`}
            />
          ))
        )}
      </div>

      {unknown.length > 0 && (
        <p className="ds-field__hint" role="note" style={{ color: "var(--color-danger)" }}>
          Not declared for {entityType || "this type"}: {unknown.join(", ")}. Remove them or change
          the entity type.
        </p>
      )}

      {!entityType ? (
        <p className="ds-field__hint">Choose an entity type to list its ontology fields.</p>
      ) : (
        <>
          <input
            aria-label={`Filter ontology fields for section ${idPrefix}`}
            placeholder="Filter fields…"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
            style={{ width: "100%", marginBottom: "var(--space-2)" }}
          />

          <fieldset
            style={{
              border: "var(--border-width) solid var(--color-border)",
              borderRadius: "6px",
              padding: "var(--space-2)",
              margin: 0,
              maxHeight: "12rem",
              overflowY: "auto",
            }}
          >
            <legend className="ds-field__hint" style={{ padding: "0 4px" }}>
              Properties of {entityType} ({filteredProps.length})
            </legend>
            {filteredProps.length === 0 ? (
              <p className="ds-field__hint" style={{ margin: 0 }}>
                {properties.length === 0
                  ? `${entityType} declares no properties.`
                  : "No property matches this filter."}
              </p>
            ) : (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(12rem, 1fr))", gap: "2px" }}>
                {filteredProps.map((prop) => {
                  const inputId = `of-${idPrefix}-${prop.name}`;
                  return (
                    <label key={prop.name} htmlFor={inputId} style={{ display: "flex", gap: "6px", alignItems: "center" }} title={prop.description || ""}>
                      <input
                        id={inputId}
                        type="checkbox"
                        checked={selected.includes(prop.name)}
                        onChange={() => toggle(prop.name)}
                      />
                      <span>
                        {prop.label || prop.name}
                        <span className="ds-field__hint"> · {prop.name}</span>
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </fieldset>

          <fieldset
            style={{
              border: "var(--border-width) solid var(--color-border)",
              borderRadius: "6px",
              padding: "var(--space-2)",
              margin: "var(--space-2) 0 0",
              maxHeight: "12rem",
              overflowY: "auto",
            }}
          >
            <legend className="ds-field__hint" style={{ padding: "0 4px" }}>
              Relationships ({filteredRels.length})
            </legend>
            {filteredRels.length === 0 ? (
              <p className="ds-field__hint" style={{ margin: 0 }}>
                {relList.length === 0
                  ? "The ontology declares no relationships."
                  : "No relationship matches this filter."}
              </p>
            ) : (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(13rem, 1fr))", gap: "2px" }}>
                {filteredRels.map((rel) => {
                  const inputId = `of-${idPrefix}-rel-${rel.name}`;
                  const local = (typeDef?.relationships || []).some((item) => item.name === rel.name);
                  return (
                    <label
                      key={rel.name}
                      htmlFor={inputId}
                      style={{ display: "flex", gap: "6px", alignItems: "center" }}
                      title={`${rel.name}${rel.from ? ` · ${rel.from} → ${rel.to || "?"}` : ""}`}
                    >
                      <input
                        id={inputId}
                        type="checkbox"
                        checked={selected.includes(rel.name)}
                        onChange={() => toggle(rel.name)}
                      />
                      <span>
                        {rel.name}
                        {local && <span className="ds-field__hint"> · related to {entityType}</span>}
                        {!local && rel.from && (
                          <span className="ds-field__hint">
                            {" "}· {rel.from} → {rel.to || "?"}
                          </span>
                        )}
                      </span>
                    </label>
                  );
                })}
              </div>
            )}
          </fieldset>
        </>
      )}
    </div>
  );
}
