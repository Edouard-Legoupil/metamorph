import React, { useEffect, useMemo, useState } from "react";
import { kbGet, kbPost, kbPut, statusTone } from "../kbApi";
import DesignAssistantPanel from "./DesignAssistantPanel";
import type { KBInstance } from "../WorkspacePage";

interface Population {
  ontology_version: number;
  entity_types: Array<{
    name: string;
    label: string;
    parent: string | null;
    population: number;
    zero_population: boolean;
    properties: Array<{ name: string; label: string; population: number; zero_population: boolean }>;
  }>;
  relationships: Array<{
    name: string;
    label: string;
    from: string | null;
    to: string | null;
    population: number;
    zero_population: boolean;
  }>;
  global_properties: any[];
  concept_schemes: any[];
  summary: { entity_types: number; populated_types: number; zero_population_types: string[]; coverage: number };
}

interface OntologyResponse {
  ontology: { version: number; document: any; change_summary?: string; created_at?: string; source?: string } | null;
  population: Population;
  // Which preset this ontology came from; null before the first version exists.
  preset?: string | null;
  presets?: string[];
}

interface Unmapped {
  id: string;
  kind: string;
  label: string;
  occurrences: number;
  examples: string[];
}

const emptyDoc = () => ({ entity_types: [] as any[], relationships: [] as any[], global_properties: [] as any[], concept_schemes: [] as any[] });

export default function OntologyPanel({ instance, onChanged }: { instance: KBInstance; onChanged: () => Promise<void> }) {
  const [data, setData] = useState<OntologyResponse | null>(null);
  const [doc, setDoc] = useState<any>(emptyDoc());
  const [dirty, setDirty] = useState(false);
  const [unmapped, setUnmapped] = useState<Unmapped[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);

  const [kind, setKind] = useState<"type" | "property" | "relationship">("type");
  const [typeForm, setTypeForm] = useState({ name: "", label: "", parent: "", description: "" });
  const [propForm, setPropForm] = useState({ entity_type: "", name: "", label: "", datatype: "string" });
  const [relForm, setRelForm] = useState({ name: "", label: "", from: "", to: "" });

  const load = async () => {
    try {
      const [ontology, signals] = await Promise.all([
        kbGet<OntologyResponse>(`/instances/${instance.id}/ontology`),
        kbGet<{ signals: Unmapped[] }>(`/instances/${instance.id}/ontology/unmapped`),
      ]);
      setData(ontology);
      setDoc(ontology.ontology?.document ? JSON.parse(JSON.stringify(ontology.ontology.document)) : emptyDoc());
      setUnmapped(signals.signals);
      setDirty(false);
      setError(null);
      if (!propForm.entity_type && ontology.ontology?.document?.entity_types?.length) {
        setPropForm((prev) => ({ ...prev, entity_type: ontology.ontology!.document.entity_types[0].name }));
        setRelForm((prev) => ({ ...prev, from: ontology.ontology!.document.entity_types[0].name }));
      }
    } catch (err: any) {
      setError(err.message);
    }
  };

  useEffect(() => {
    load();
  }, [instance.id]);

  const popByName = useMemo(() => {
    const map: Record<string, Population["entity_types"][number]> = {};
    data?.population.entity_types.forEach((row) => {
      map[row.name] = row;
    });
    return map;
  }, [data]);

  const relPop = useMemo(() => {
    const map: Record<string, Population["relationships"][number]> = {};
    data?.population.relationships.forEach((row) => {
      map[row.name] = row;
    });
    return map;
  }, [data]);

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await kbPut(`/instances/${instance.id}/ontology`, {
        document: doc,
        change_summary: "Edited from the ontology workspace.",
      });
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const applyPreset = async (preset?: string) => {
    const chosen = preset || data?.preset || "core";
    const label =
      chosen === "unhcr"
        ? "the authored UNHCR Knowledge Ontology (80+ types) and its six card templates"
        : "the Core starter ontology and its generated card templates";
    if (
      !window.confirm(
        `Replace the current ontology with ${label}?\n\n` +
          "This publishes a new version. Documents and entities already extracted are kept, " +
          "but a type the new vocabulary does not declare becomes an unmapped signal."
      )
    )
      return;
    setBusy(true);
    setError(null);
    try {
      await kbPost(`/instances/${instance.id}/ontology/preset`, { preset: chosen });
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const add = () => {
    const next = JSON.parse(JSON.stringify(doc));
    if (kind === "type") {
      const name = typeForm.name.trim().replace(/\s+/g, "");
      if (!name) return;
      if (next.entity_types.some((t: any) => t.name === name)) {
        setError(`Entity type ${name} already exists`);
        return;
      }
      next.entity_types.push({
        name,
        label: typeForm.label || name,
        description: typeForm.description,
        parent: typeForm.parent || null,
        properties: [],
        relationships: [],
      });
      setTypeForm({ name: "", label: "", parent: "", description: "" });
    } else if (kind === "property") {
      const target = next.entity_types.find((t: any) => t.name === propForm.entity_type);
      if (!target) {
        setError("Choose an entity type first");
        return;
      }
      const name = propForm.name.trim().replace(/\s+/g, "");
      if (!name) return;
      target.properties = target.properties || [];
      if (target.properties.some((p: any) => p.name === name)) {
        setError(`Property ${name} already exists on ${target.name}`);
        return;
      }
      target.properties.push({
        name,
        label: propForm.label || name,
        type: "literal",
        datatype: propForm.datatype,
        required: false,
        description: "",
      });
      setPropForm({ ...propForm, name: "", label: "" });
    } else {
      const name = relForm.name.trim().replace(/\s+/g, "");
      if (!name || !relForm.from || !relForm.to) {
        setError("A relationship needs a name, a source type and a target type");
        return;
      }
      if (next.relationships.some((r: any) => r.name === name)) {
        setError(`Relationship ${name} already exists`);
        return;
      }
      next.relationships.push({
        name,
        label: relForm.label || name,
        description: "",
        from: relForm.from,
        to: relForm.to,
        cardinality: "many-to-many",
      });
      const source = next.entity_types.find((t: any) => t.name === relForm.from);
      if (source) {
        source.relationships = source.relationships || [];
        source.relationships.push({ name, label: relForm.label || name, target: relForm.to, cardinality: "many-to-many" });
      }
      setRelForm({ ...relForm, name: "", label: "" });
    }
    setDoc(next);
    setDirty(true);
    setError(null);
  };

  if (!data) return <div className="ds-skeleton" style={{ height: "12rem" }} />;

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      <div className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-3)", justifyContent: "space-between" }}>
          <div>
            <h2 className="ds-card__title">Ontology v{data.ontology?.version ?? 0}</h2>
            <p className="ds-card__description">
              {data.population.summary.entity_types} entity types · {data.population.relationships.length} relationships ·{" "}
              {Math.round(data.population.summary.coverage * 100)}% populated
            </p>
          </div>
          <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={() => applyPreset(data?.preset || "core")}
              disabled={busy}
              title="Replace this ontology with the preset the instance started from"
            >
              Re-apply {data?.preset === "unhcr" ? "UNHCR" : "Core"} preset
            </button>
            {data?.preset !== "unhcr" && (
              <button
                type="button"
                className="ds-btn ds-btn--ghost ds-btn--sm"
                onClick={() => applyPreset("unhcr")}
                disabled={busy}
                title="Replace this ontology with the full UNHCR taxonomy"
              >
                Use UNHCR ontology
              </button>
            )}
            <button type="button" className="ds-btn ds-btn--primary ds-btn--sm" onClick={save} disabled={!dirty || busy}>
              {busy ? "Publishing…" : "Publish new version"}
            </button>
            {dirty && (
              <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={load}>
                Discard changes
              </button>
            )}
          </div>
        </div>
        {dirty && (
          <div className="ds-alert ds-alert--warning" style={{ marginTop: "var(--space-3)", marginBottom: 0 }}>
            <i className="fa-solid fa-pen" aria-hidden="true" />
            <p className="ds-alert__body">Unpublished changes. Publishing increments the ontology version and is logged.</p>
          </div>
        )}
      </div>

      <div className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Add to the ontology</h2>
          <p className="ds-card__description">
            The seed is meant to grow. Population statistics below show what is actually used; zero-population
            types and properties are flagged as removal candidates.
          </p>
        </div>
        <div className="ds-tabs" role="tablist" aria-label="Add ontology element">
          {[
            { key: "type", label: "Entity type" },
            { key: "property", label: "Property" },
            { key: "relationship", label: "Relationship" },
          ].map((item) => (
            <button key={item.key} type="button" className="ds-tab" aria-selected={kind === item.key} onClick={() => setKind(item.key as any)}>
              {item.label}
            </button>
          ))}
        </div>
        <div style={{ paddingTop: "var(--space-3)" }}>
          {kind === "type" && (
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(12rem, 1fr))", gap: "var(--space-2)" }}>
              <input placeholder="Name (e.g. ShelterSite)" value={typeForm.name} onChange={(e) => setTypeForm({ ...typeForm, name: e.target.value })} />
              <input placeholder="Label" value={typeForm.label} onChange={(e) => setTypeForm({ ...typeForm, label: e.target.value })} />
              <input placeholder="Parent type (optional)" value={typeForm.parent} onChange={(e) => setTypeForm({ ...typeForm, parent: e.target.value })} />
              <input placeholder="Description" value={typeForm.description} onChange={(e) => setTypeForm({ ...typeForm, description: e.target.value })} />
            </div>
          )}
          {kind === "property" && (
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(12rem, 1fr))", gap: "var(--space-2)" }}>
              <select value={propForm.entity_type} onChange={(e) => setPropForm({ ...propForm, entity_type: e.target.value })}>
                <option value="">Entity type…</option>
                {doc.entity_types.map((t: any) => <option key={t.name} value={t.name}>{t.label || t.name}</option>)}
              </select>
              <input placeholder="Name (e.g. shelterCapacity)" value={propForm.name} onChange={(e) => setPropForm({ ...propForm, name: e.target.value })} />
              <input placeholder="Label" value={propForm.label} onChange={(e) => setPropForm({ ...propForm, label: e.target.value })} />
              <select value={propForm.datatype} onChange={(e) => setPropForm({ ...propForm, datatype: e.target.value })}>
                <option value="string">string</option>
                <option value="integer">integer</option>
                <option value="decimal">decimal</option>
                <option value="date">date</option>
                <option value="boolean">boolean</option>
              </select>
            </div>
          )}
          {kind === "relationship" && (
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(12rem, 1fr))", gap: "var(--space-2)" }}>
              <input placeholder="Name (e.g. sheltersIn)" value={relForm.name} onChange={(e) => setRelForm({ ...relForm, name: e.target.value })} />
              <input placeholder="Label" value={relForm.label} onChange={(e) => setRelForm({ ...relForm, label: e.target.value })} />
              <select value={relForm.from} onChange={(e) => setRelForm({ ...relForm, from: e.target.value })}>
                <option value="">From…</option>
                {doc.entity_types.map((t: any) => <option key={t.name} value={t.name}>{t.label || t.name}</option>)}
              </select>
              <select value={relForm.to} onChange={(e) => setRelForm({ ...relForm, to: e.target.value })}>
                <option value="">To…</option>
                {doc.entity_types.map((t: any) => <option key={t.name} value={t.name}>{t.label || t.name}</option>)}
              </select>
            </div>
          )}
          <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={add} style={{ marginTop: "var(--space-2)" }}>
            <i className="fa-solid fa-plus" aria-hidden="true" /> Add
          </button>
        </div>
      </div>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Entity types & population</h2>
          <p className="ds-card__description">Population is the number of indexed entities of each type. Zero means authored but unused.</p>
        </div>
        <div className="ds-table-wrap">
          <table className="ds-table ds-table--stack">
            <thead>
              <tr>
                <th scope="col">Type</th>
                <th scope="col">Parent</th>
                <th scope="col">Population</th>
                <th scope="col">Properties</th>
                <th scope="col" />
              </tr>
            </thead>
            <tbody>
              {doc.entity_types.map((t: any) => {
                const stat = popByName[t.name];
                const zero = !stat || stat.population === 0;
                const isOpen = expanded === t.name;
                return (
                  <React.Fragment key={t.name}>
                    <tr>
                      <td data-label="Type">
                        <strong>{t.label || t.name}</strong>
                        <span className="ds-field__hint">{t.name}</span>
                      </td>
                      <td data-label="Parent">{t.parent || "—"}</td>
                      <td data-label="Population">
                        <span className={`ds-badge ${zero ? "ds-badge--warning" : "ds-badge--success"}`}>
                          {stat?.population ?? 0}
                        </span>
                      </td>
                      <td data-label="Properties">{(t.properties || []).length}</td>
                      <td>
                        <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setExpanded(isOpen ? null : t.name)}>
                          {isOpen ? "Hide" : "Inspect"}
                        </button>
                      </td>
                    </tr>
                    {isOpen && (
                      <tr>
                        <td colSpan={5}>
                          {t.description && <p style={{ marginTop: 0 }}>{t.description}</p>}
                          {(t.properties || []).length === 0 ? (
                            <p className="ds-field__hint">No properties declared for this type.</p>
                          ) : (
                            <ul style={{ margin: 0, paddingLeft: "1.2rem" }}>
                              {t.properties.map((p: any) => {
                                const pstat = stat?.properties.find((x) => x.name === p.name);
                                const pzero = !pstat || pstat.population === 0;
                                return (
                                  <li key={p.name}>
                                    <code>{p.name}</code> ({p.datatype || p.type || "string"}) —{" "}
                                    <span className={`ds-badge ${pzero ? "ds-badge--warning" : ""}`}>{pstat?.population ?? 0} values</span>
                                    {pzero && " candidate for removal"}
                                  </li>
                                );
                              })}
                            </ul>
                          )}
                          {(t.relationships || []).length > 0 && (
                            <p className="ds-field__hint" style={{ marginTop: "var(--space-2)" }}>
                              Outgoing relationships: {t.relationships.map((r: any) => r.name).join(", ")}
                            </p>
                          )}
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Relationships</h2>
          <p className="ds-card__description">Typed and directional. Zero-population relationships are authored but never extracted.</p>
        </div>
        <div className="ds-table-wrap">
          <table className="ds-table ds-table--stack">
            <thead>
              <tr>
                <th scope="col">Relationship</th>
                <th scope="col">From → To</th>
                <th scope="col">Population</th>
              </tr>
            </thead>
            <tbody>
              {doc.relationships.map((r: any) => {
                const stat = relPop[r.name];
                const zero = !stat || stat.population === 0;
                return (
                  <tr key={r.name}>
                    <td data-label="Relationship"><strong>{r.label || r.name}</strong> <span className="ds-field__hint">{r.name}</span></td>
                    <td data-label="From → To">{r.from || "—"} → {r.to || "—"}</td>
                    <td data-label="Population">
                      <span className={`ds-badge ${zero ? "ds-badge--warning" : "ds-badge--success"}`}>{stat?.population ?? 0}</span>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Unmapped signals</h2>
          <p className="ds-card__description">
            Extractions that did not fit the ontology. Recurring signals become refinement proposals in the
            suggestion queue.
          </p>
        </div>
        {unmapped.length === 0 ? (
          <p className="ds-field__hint">No unmapped signals. Every extraction fitted a declared type.</p>
        ) : (
          <div className="ds-table-wrap">
            <table className="ds-table ds-table--stack">
              <thead>
                <tr><th scope="col">Kind</th><th scope="col">Label</th><th scope="col">Occurrences</th><th scope="col">Examples</th></tr>
              </thead>
              <tbody>
                {unmapped.map((signal) => (
                  <tr key={signal.id}>
                    <td data-label="Kind"><span className="ds-badge">{signal.kind}</span></td>
                    <td data-label="Label">{signal.label}</td>
                    <td data-label="Occurrences">
                      <span className={`ds-badge ${signal.occurrences >= 3 ? "ds-badge--warning" : ""}`}>{signal.occurrences}</span>
                    </td>
                    <td data-label="Examples">{signal.examples.slice(0, 3).join(" · ") || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {data.population.concept_schemes?.length > 0 && (
        <section className="ds-card">
          <div className="ds-card__header">
            <h2 className="ds-card__title">Controlled vocabularies</h2>
            <p className="ds-card__description">SKOS schemes carried by the authored ontology.</p>
          </div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
            {data.population.concept_schemes.map((scheme: any) => (
              <div key={scheme.name} style={{ border: "var(--border-width) solid var(--color-border)", padding: "var(--space-2)" }}>
                <strong>{scheme.label || scheme.name}</strong>
                <p className="ds-field__hint">{(scheme.concepts || []).map((c: any) => c.label).join(", ")}</p>
              </div>
            ))}
          </div>
        </section>
      )}

      {/* Reviews the draft in the editor, not the published version: advice is
          useful while writing, and arrives too late after publishing. */}
      <DesignAssistantPanel instance={instance} kind="ontology" document={doc} disabled={busy} />
    </div>
  );
}
