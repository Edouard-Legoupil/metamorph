import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiFetch } from "../../utils/api";
import { kbPost, statusTone } from "../kb/kbApi";
import { useFeedback } from "../../components/Feedback";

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
  platform: { name: string; api_prefix: string; vector_dimensions: number };
  database: { name?: string; version?: string; error?: string };
  models: { reasoning: Probe; embeddings: Probe };
  instances: Array<{ id: string; slug: string; status: string; database_name: string | null; mcp_port: number | null }>;
}

interface SystemJob {
  id: string;
  source?: "job" | "discovery";
  instance_id: string;
  instance_name: string;
  instance_slug: string;
  kind: string;
  status: string;
  stage: string | null;
  done?: number;
  total?: number;
  percent?: number | null;
  elapsed_seconds?: number | null;
  created_by?: string | null;
  created_at?: string | null;
  started_at?: string | null;
  can_cancel?: boolean;
  error?: string | null;
  dispatch?: string | null;
  queue?: string | null;
}

function elapsedLabel(seconds: number | null | undefined): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${Math.round(seconds % 60)}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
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
  const feedback = useFeedback();
  const [info, setInfo] = useState<SystemInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [jobs, setJobs] = useState<SystemJob[]>([]);
  const [jobsError, setJobsError] = useState<string | null>(null);
  const [jobsNotice, setJobsNotice] = useState<string | null>(null);
  const [killing, setKilling] = useState<string | null>(null);

  const loadJobs = async () => {
    try {
      const response = await apiFetch("/api/v1/system/jobs");
      if (!response) return;
      if (!response.ok) {
        setJobsError(`Active jobs unavailable (${response.status})`);
        setJobs([]);
        return;
      }
      const data = await response.json();
      setJobs(data.jobs || []);
      setJobsError(null);
    } catch (err: any) {
      setJobsError(err.message);
    }
  };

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
    await loadJobs();
  };

  const killJob = async (job: SystemJob) => {
    const noun = job.source === "discovery" ? "crawl" : "job";
    const ok = await feedback.confirm({
      title: `Kill this ${noun}?`,
      body: `${job.kind} on ${job.instance_name} is ${job.status}${job.stage ? ` at “${job.stage}”` : ""}. It stops at its next checkpoint; work already committed stays.`,
      confirmLabel: "Kill job",
      danger: true,
    });
    if (!ok) return;
    setKilling(job.id);
    setJobsError(null);
    setJobsNotice(null);
    try {
      if (job.source === "discovery") {
        await kbPost(`/instances/${job.instance_id}/discovery-runs/${job.id}/cancel`, {
          reason: "Killed from Administration → System status",
        });
      } else {
        await kbPost(`/instances/${job.instance_id}/jobs/${job.id}/cancel`, {
          reason: "Killed from Administration → System status",
        });
      }
      setJobsNotice(`Killed ${noun} ${job.id} (${job.kind}) on ${job.instance_name}.`);
      await loadJobs();
    } catch (err: any) {
      setJobsError(err.message);
    } finally {
      setKilling(null);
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
              <h2 className="ds-card__title">Active jobs</h2>
              <p className="ds-card__description">
                Queued and running work across every knowledge base — uploads, ingestion pipelines, card
                regeneration and site crawls. A job running far longer than expected can be killed here;
                it stops at its next checkpoint and work already committed stays.
              </p>
            </div>
            {jobsError && (
              <div className="ds-alert ds-alert--danger" role="alert">
                <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
                <p className="ds-alert__body">{jobsError}</p>
              </div>
            )}
            {jobsNotice && (
              <div className="ds-alert ds-alert--success" role="status">
                <i className="fa-solid fa-circle-check" aria-hidden="true" />
                <p className="ds-alert__body">{jobsNotice}</p>
              </div>
            )}
            {jobs.length === 0 && !jobsError ? (
              <p className="ds-field__hint">No queued or running jobs.</p>
            ) : (
              <div className="ds-table-wrap">
                <table className="ds-table ds-table--stack">
                  <thead>
                    <tr>
                      <th scope="col">Instance</th>
                      <th scope="col">Job</th>
                      <th scope="col">Status</th>
                      <th scope="col">Stage</th>
                      <th scope="col">Elapsed</th>
                      <th scope="col">Started by</th>
                      <th scope="col">Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {jobs.map((job) => (
                      <tr key={`${job.instance_id}-${job.id}`}>
                        <td data-label="Instance">
                          <Link to={`/kb/${job.instance_id}?tab=overview`}>{job.instance_name}</Link>
                        </td>
                        <td data-label="Job">
                          <code>{job.id}</code>
                          <div className="ds-field__hint">{job.kind}</div>
                        </td>
                        <td data-label="Status">
                          <span className={`ds-badge ${statusTone(job.status)}`}>{job.status}</span>
                        </td>
                        <td data-label="Stage">
                          {job.stage || "—"}
                          {job.error && <div className="ds-field__hint">{job.error}</div>}
                        </td>
                        <td data-label="Elapsed">{elapsedLabel(job.elapsed_seconds)}</td>
                        <td data-label="Started by">{job.created_by || "—"}</td>
                        <td data-label="Action">
                          {job.can_cancel !== false ? (
                            <button
                              type="button"
                              className="ds-btn ds-btn--secondary ds-btn--sm"
                              onClick={() => killJob(job)}
                              disabled={killing === job.id}
                              title="Stop this job at its next checkpoint"
                            >
                              {killing === job.id ? "Killing…" : "Kill job"}
                            </button>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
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

        </>
      )}
    </div>
  );
}
