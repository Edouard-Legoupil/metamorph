import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiFetch } from "../../utils/api";
import { statusTone } from "../kb/kbApi";

/**
 * System status.
 *
 * Replaces the old /settings page, which edited a list of "topics" in
 * localStorage and printed a hard-coded copy of the card templates. Neither was
 * system configuration: the first was never persisted server-side and duplicated
 * /topics, the second duplicated the backend template registry.
 */

interface Probe {
  url: string;
  configured: boolean;
  reachable: boolean;
  status: number | null;
  latency_ms: number;
  error?: string;
}

interface SystemInfo {
  platform: { name: string; api_prefix: string; vector_dimensions: number; storage_provider: string };
  database: { name?: string; version?: string; error?: string };
  models: { reasoning: Probe; embeddings: Probe };
  instances: Array<{ id: string; slug: string; status: string; database_name: string | null; mcp_port: number | null }>;
  legacy_counts: Record<string, number>;
}

function ProbeRow({ label, probe, note }: { label: string; probe: Probe; note: string }) {
  const state = !probe.configured ? "not configured" : probe.reachable ? "reachable" : "unreachable";
  const tone = !probe.configured ? "" : probe.reachable ? "ds-badge--success" : "ds-badge--danger";
  return (
    <tr>
      <td data-label="Service">
        <strong>{label}</strong>
        <div className="ds-field__hint">{note}</div>
      </td>
      <td data-label="Endpoint"><code>{probe.url || "—"}</code></td>
      <td data-label="State">
        <span className={`ds-badge ${tone}`}>{state}</span>
        {probe.status ? <span className="ds-field__hint"> HTTP {probe.status}</span> : null}
        {probe.error ? <span className="ds-field__hint"> {probe.error}</span> : null}
      </td>
      <td data-label="Latency">{probe.reachable ? `${probe.latency_ms} ms` : "—"}</td>
    </tr>
  );
}

export default function SystemPage() {
  const [info, setInfo] = useState<SystemInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await apiFetch("/api/v1/system/info");
      if (!response) return;
      if (!response.ok) throw new Error(`Status unavailable (${response.status})`);
      setInfo(await response.json());
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  return (
    <div>
      <nav aria-label="Breadcrumb" style={{ marginBottom: "var(--space-2)" }}>
        <Link to="/admin" className="ds-btn ds-btn--ghost ds-btn--sm">
          <i className="fa-solid fa-arrow-left" aria-hidden="true" /> Administration
        </Link>
      </nav>

      <header style={{ marginBottom: "var(--space-4)", display: "flex", gap: "var(--space-3)", flexWrap: "wrap", justifyContent: "space-between", alignItems: "flex-end" }}>
        <div>
          <h1 style={{ marginBottom: "var(--space-1)" }}>System status</h1>
          <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
            What this deployment is connected to. Secrets are never shown; only hosts, ports and
            reachability.
          </p>
        </div>
        <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={load} disabled={loading}>
          {loading ? "Checking…" : "Re-check"}
        </button>
      </header>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      {!info ? (
        <div className="ds-skeleton" style={{ height: "10rem" }} />
      ) : (
        <>
          <section className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">Platform</h2>
            </div>
            <dl style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-3)", margin: 0 }}>
              <div>
                <dt className="ds-field__hint">Database</dt>
                <dd style={{ margin: 0 }}>
                  <code>{info.database.name ?? "unknown"}</code>
                  {info.database.version ? <span className="ds-field__hint"> PostgreSQL {info.database.version}</span> : null}
                  {info.database.error ? <span className="ds-field__hint"> {info.database.error}</span> : null}
                </dd>
              </div>
              <div>
                <dt className="ds-field__hint">Vector dimensions</dt>
                <dd style={{ margin: 0 }}>{info.platform.vector_dimensions}</dd>
              </div>
              <div>
                <dt className="ds-field__hint">Storage provider</dt>
                <dd style={{ margin: 0 }}>{info.platform.storage_provider}</dd>
              </div>
              <div>
                <dt className="ds-field__hint">API prefix</dt>
                <dd style={{ margin: 0 }}><code>{info.platform.api_prefix}</code></dd>
              </div>
            </dl>
          </section>

          <section className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">Model services</h2>
              <p className="ds-card__description">
                Extraction and embedding are delegated to these endpoints. If embeddings are down,
                ingestion still stores documents but search degrades to the graph.
              </p>
            </div>
            <div className="ds-table-wrap">
              <table className="ds-table ds-table--stack">
                <thead>
                  <tr><th scope="col">Service</th><th scope="col">Endpoint</th><th scope="col">State</th><th scope="col">Latency</th></tr>
                </thead>
                <tbody>
                  <ProbeRow label="Reasoning" probe={info.models.reasoning} note="Extraction and card generation" />
                  <ProbeRow label="Embeddings" probe={info.models.embeddings} note="Vector index and semantic search" />
                </tbody>
              </table>
            </div>
          </section>

          <section className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">Knowledge bases</h2>
              <p className="ds-card__description">
                Each instance owns a database and an MCP server. Lifecycle is managed from the instance's
                Settings tab.
              </p>
            </div>
            {info.instances.length === 0 ? (
              <p className="ds-field__hint">No instance provisioned.</p>
            ) : (
              <div className="ds-table-wrap">
                <table className="ds-table ds-table--stack">
                  <thead>
                    <tr><th scope="col">Instance</th><th scope="col">Status</th><th scope="col">Database</th><th scope="col">MCP</th></tr>
                  </thead>
                  <tbody>
                    {info.instances.map((row) => (
                      <tr key={row.slug}>
                        <td data-label="Instance"><Link to={`/kb/${row.id}`}>{row.slug}</Link></td>
                        <td data-label="Status"><span className={`ds-badge ${statusTone(row.status)}`}>{row.status}</span></td>
                        <td data-label="Database"><code>{row.database_name ?? "—"}</code></td>
                        <td data-label="MCP"><code>{row.mcp_port ? `127.0.0.1:${row.mcp_port}/mcp` : "—"}</code></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">Residual pre-instance tables</h2>
              <p className="ds-card__description">
                Row counts in the platform tables left from the retired single-tenant pipeline. No screen
                reads them any more; they are shown only so an operator can confirm what remains before
                dropping them.
              </p>
            </div>
            <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
              {Object.entries(info.legacy_counts).map(([table, count]) => (
                <span key={table} className="ds-badge">{table}: {count}</span>
              ))}
            </div>
          </section>
        </>
      )}
    </div>
  );
}
