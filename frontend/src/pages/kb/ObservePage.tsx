import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { kbGet, kbPost, statusTone } from "./kbApi";
import { useFeedback } from "../../components/Feedback";
import { resolveActiveInstance, InstanceSummary } from "./activeInstance";

/**
 * Observe — what the system is doing, and what is going wrong.
 *
 * The screen leads with **findings**, because a wall of counters puts the burden
 * of diagnosis on the reader: they have to know which number is abnormal. Each
 * finding is a check the backend already performed, with the count behind it and
 * a link to the place where it can be acted on.
 *
 * Everything else is the evidence for those findings — health, recent activity,
 * model usage, coverage — so a suspicious number can be traced without leaving
 * the page.
 *
 * Polling: ten seconds while the tab is visible, and it stops when the tab is
 * hidden. An observability page that keeps polling in a background tab is a load
 * source pretending to be a monitor.
 */

type Severity = "critical" | "warning" | "info";

interface Finding {
  id: string;
  severity: Severity;
  title: string;
  detail: string;
  metric?: string;
  href?: string;
}

interface ModelProbe {
  kind: string;
  model: string | null;
  source: string;
  endpoint: string;
  configured: boolean;
  reachable: boolean | null;
  latency_ms: number | null;
  status?: number;
  error?: string;
}

interface JobRow {
  id: string;
  kind: string;
  status: string;
  stage: string | null;
  done: number;
  total: number;
  percent: number | null;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  elapsed_seconds: number | null;
  dispatch: string | null;
  queue: string | null;
  created_by: string | null;
  can_cancel?: boolean;
}

interface EventRow {
  id: string;
  event_type: string;
  actor: string;
  target_type: string | null;
  target_id: string | null;
  severity: Severity;
  detail: Record<string, unknown>;
  created_at: string | null;
}

interface DiscoveryRow {
  id: string;
  status: string | null;
  outcome: string | null;
  discovered: number | null;
  created: number | null;
  fetched: number | null;
  blocked: number | null;
  robots_denied: number | null;
  duration_ms: number | null;
  started_at: string | null;
  actor?: string | null;
  can_cancel?: boolean;
}

interface Snapshot {
  generated_at: string;
  window_hours: number;
  instance: { id: string; name: string; slug: string; status: string; ontology_version: number };
  health: {
    database: { name?: string; size?: string; size_bytes?: number; error?: string };
    queue: {
      backend: string;
      redis: { configured: boolean; reachable: boolean | null; error?: string };
      queues: Record<string, number | null>;
      queues_expected?: string[];
      workers: string[];
      workers_expected: number;
      consumers?: Record<string, string[]>;
      consumers_error?: string;
      unserved?: string[];
      workers_error?: string;
    };
    models: Record<string, ModelProbe>;
  };
  activity: { jobs: JobRow[]; events: EventRow[]; discovery_runs: DiscoveryRow[] };
  defects: {
    documents_by_status: Record<string, number>;
    entities_by_status: Record<string, number>;
    pending_suggestions_by_type: Record<string, number>;
    extraction_failures: { count: number; recent: Array<{ id: string; title: string; error: string }> };
    rejection_reasons: Array<{ reason: string; count: number }>;
    unmapped_signals: {
      count: number;
      top: Array<{ label: string; kind: string; entity_type: string | null; occurrences: number }>;
    };
    failed_jobs: { count: number; recent: Array<{ id: string; kind: string; error: string; created_at: string }> };
    stuck_jobs: Array<{ id: string; kind: string; stage: string | null; started_at: string; elapsed_seconds: number }>;
    queued_too_long: number;
    stale_cards: number;
  };
  usage: {
    calls: number;
    failed: number;
    prompt_tokens: number;
    completion_tokens: number;
    cost_usd: number;
    latency_ms: { p50: number | null; p95: number | null; max: number | null };
    by_operation: Array<{
      operation: string;
      calls: number;
      failed: number;
      prompt_tokens: number;
      completion_tokens: number;
      cost_usd: number;
    }>;
    recent_failures: Array<{
      operation: string;
      model: string;
      count: number;
      last_at: string | null;
      last_latency_ms: number | null;
    }>;
  };
  coverage: {
    vectors: {
      chunks?: { total: number; embedded: number; pending: number; ratio: number | null };
      vector_rows?: number;
      error?: string;
    };
    chunks_by_embedding_status: Record<string, number>;
  };
  findings: Finding[];
  counts: { critical: number; warning: number; info: number };
  duration_ms: number;
}

const WINDOWS = [
  { hours: 1, label: "1 hour" },
  { hours: 24, label: "24 hours" },
  { hours: 168, label: "7 days" },
];

const SEVERITY_LABEL: Record<Severity, string> = {
  critical: "Critical",
  warning: "Warning",
  info: "Info",
};

const SEVERITY_TONE: Record<Severity, string> = {
  critical: "ds-badge--danger",
  warning: "ds-badge--warning",
  info: "ds-badge--info",
};

const SEVERITY_ORDER: Severity[] = ["critical", "warning", "info"];

// ----------------------------------------------------------------------
// Formatting
// ----------------------------------------------------------------------
const numberFormat = new Intl.NumberFormat();

function count(value: number | null | undefined): string {
  return typeof value === "number" ? numberFormat.format(value) : "—";
}

/** A duration a person can read: "4s", "3m", "2h 10m". */
function duration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

/** "just now", "4m ago", "3h ago", then a date. */
function relative(iso: string | null | undefined): string {
  if (!iso) return "—";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return iso;
  const seconds = Math.max(0, Math.round((Date.now() - then) / 1000));
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return new Date(iso).toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

function bytes(value: number | null | undefined): string {
  if (typeof value !== "number") return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(unit === 0 ? 0 : 1)} ${units[unit]}`;
}

/**
 * The most informative single line in an audit event's detail.
 *
 * Scalars only. An event that records a whole section map ("sections: {…}") used
 * to print it in full and push every other event off the row: a detail line is a
 * hint about what changed, not a payload viewer. Nested values are dropped
 * rather than serialised, and the result is capped so one event cannot take
 * three lines of a stream.
 */
function summarise(detail: Record<string, unknown>): string {
  const skip = new Set(["received_at", "method", "path", "status_code"]);
  const parts: string[] = [];
  for (const [key, value] of Object.entries(detail || {})) {
    if (skip.has(key) || value === null || value === undefined || value === "") continue;
    if (typeof value === "object") continue;
    const text = String(value);
    parts.push(`${key}: ${text.length > 48 ? `${text.slice(0, 48)}…` : text}`);
    if (parts.length === 3) break;
  }
  const joined = parts.join(" · ");
  return joined.length > 150 ? `${joined.slice(0, 150)}…` : joined;
}

// ----------------------------------------------------------------------
// Small pieces
// ----------------------------------------------------------------------
function Kpi({
  label,
  value,
  hint,
  tone,
  children,
}: {
  label: string;
  value: string;
  hint?: React.ReactNode;
  tone?: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="ds-card" style={{ marginBottom: 0 }}>
      <p style={{ margin: 0, fontSize: "var(--text-caption)", color: "var(--color-text-secondary)" }}>
        {label}
      </p>
      <p style={{ margin: "var(--space-1) 0", fontSize: "var(--text-h2)", fontWeight: 600, color: tone }}>
        {value}
      </p>
      {hint && (
        <p style={{ margin: 0, fontSize: "var(--text-caption)", color: "var(--color-text-muted)" }}>
          {hint}
        </p>
      )}
      {children}
    </div>
  );
}

function Progress({ percent, status }: { percent: number | null; status: string }) {
  if (percent === null) return <span className="ds-field__hint">—</span>;
  const tone =
    status === "failed"
      ? "var(--color-danger, #b3261e)"
      : status === "complete"
        ? "var(--color-success, #2e7d5b)"
        : "var(--color-brand)";
  return (
    <div
      role="progressbar"
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={percent}
      style={{
        height: "6px",
        borderRadius: "999px",
        background: "var(--color-surface-sunken)",
        overflow: "hidden",
        minWidth: "5rem",
      }}
    >
      <div style={{ width: `${percent}%`, height: "100%", background: tone }} />
    </div>
  );
}

function Section({
  id,
  title,
  description,
  action,
  children,
}: {
  id?: string;
  title: string;
  description?: string;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <div className="ds-card" id={id}>
      <div className="ds-card__header" style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)", flexWrap: "wrap" }}>
        <div>
          <h2 className="ds-card__title">{title}</h2>
          {description && <p className="ds-card__description">{description}</p>}
        </div>
        {action}
      </div>
      {children}
    </div>
  );
}

// ----------------------------------------------------------------------
// Page
// ----------------------------------------------------------------------
export default function ObservePage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const paramWindow = Number(searchParams.get("window"));
  const paramSeverity = searchParams.get("severity");
  const [instance, setInstance] = useState<InstanceSummary | null>(null);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [windowHours, setWindowHours] = useState(
    WINDOWS.some((option) => option.hours === paramWindow) ? paramWindow : 24
  );
  const [auto, setAuto] = useState(true);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [eventFilter, setEventFilter] = useState<Severity | "all">(
    SEVERITY_ORDER.includes(paramSeverity as Severity) ? (paramSeverity as Severity) : "all"
  );

  const updateParam = (key: string, value: string | null) => {
    const next = new URLSearchParams(searchParams);
    if (value === null) next.delete(key);
    else next.set(key, value);
    setSearchParams(next, { replace: true });
  };
  const feedback = useFeedback();
  const [cancellingJob, setCancellingJob] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [lastLoaded, setLastLoaded] = useState<number>(0);
  // A monotonic counter for "updated Xs ago"; incremented by a one-second timer
  // so the label stays honest without re-rendering the whole snapshot.
  const [tick, setTick] = useState(0);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const load = useCallback(
    async (options?: { silent?: boolean }) => {
      if (!options?.silent) setLoading(true);
      setRefreshing(true);
      try {
        const active = instance ?? (await resolveActiveInstance());
        if (!active) {
          setInstance(null);
          setSnapshot(null);
          setError(null);
          return;
        }
        setInstance(active);
        const data = await kbGet<Snapshot>(
          `/instances/${active.id}/observe?window_hours=${windowHours}`
        );
        if (!mounted.current) return;
        setSnapshot(data);
        setLastLoaded(Date.now());
        setError(null);
      } catch (err: any) {
        if (!mounted.current) return;
        setError(err.message || "Could not load the observation snapshot.");
      } finally {
        if (!mounted.current) return;
        setLoading(false);
        setRefreshing(false);
      }
    },
    [instance, windowHours]
  );

  useEffect(() => {
    load();
    // Deliberately keyed on the window, not on ``instance``: the instance is
    // resolved inside ``load`` and set from the result, so depending on it would
    // refetch on every successful load.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [windowHours]);

  // Auto-refresh, paused while the tab is hidden.
  useEffect(() => {
    if (!auto) return;
    const id = window.setInterval(() => {
      if (document.visibilityState === "visible") load({ silent: true });
    }, 10_000);
    return () => window.clearInterval(id);
  }, [auto, load]);

  useEffect(() => {
    const id = window.setInterval(() => setTick((value) => value + 1), 1000);
    return () => window.clearInterval(id);
  }, []);

  const killJob = async (job: JobRow) => {
    if (!instance) return;
    const ok = await feedback.confirm({
      title: `Kill job ${job.id}?`,
      body: `${job.kind} is ${job.status}${job.stage ? ` at “${job.stage}”` : ""}. It stops at its next checkpoint; work already committed stays.`,
      confirmLabel: "Kill job",
      danger: true,
    });
    if (!ok) return;
    setCancellingJob(job.id);
    setActionError(null);
    setActionNotice(null);
    try {
      await kbPost(`/instances/${instance.id}/jobs/${job.id}/cancel`, {
        reason: "Killed from the Observe screen",
      });
      setActionNotice(`Job ${job.id} killed. It stops at its next checkpoint.`);
      await load({ silent: true });
    } catch (err: any) {
      setActionError(err.message);
    } finally {
      setCancellingJob(null);
    }
  };

  const killCrawl = async (run: DiscoveryRow) => {
    if (!instance) return;
    const ok = await feedback.confirm({
      title: `Kill crawl ${run.id}?`,
      body: "The crawl stops after its current chunk. Documents already discovered stay in the registry.",
      confirmLabel: "Kill crawl",
      danger: true,
    });
    if (!ok) return;
    setCancellingJob(run.id);
    setActionError(null);
    setActionNotice(null);
    try {
      await kbPost(`/instances/${instance.id}/discovery-runs/${run.id}/cancel`, {
        reason: "Killed from the Observe screen",
      });
      setActionNotice(`Crawl ${run.id} killed. It stops after the current chunk.`);
      await load({ silent: true });
    } catch (err: any) {
      setActionError(err.message);
    } finally {
      setCancellingJob(null);
    }
  };

  const filteredEvents = useMemo(() => {
    const events = snapshot?.activity.events ?? [];
    return eventFilter === "all" ? events : events.filter((event) => event.severity === eventFilter);
  }, [snapshot, eventFilter]);

  const groupedFindings = useMemo(() => {
    const findings = snapshot?.findings ?? [];
    return SEVERITY_ORDER.map((severity) => ({
      severity,
      rows: findings.filter((finding) => finding.severity === severity),
    })).filter((group) => group.rows.length > 0);
  }, [snapshot]);

  if (loading && !snapshot) {
    return (
      <div className="ds-container" style={{ paddingBlock: "var(--space-6)" }}>
        <div className="ds-skeleton" style={{ height: "10rem" }} />
      </div>
    );
  }

  if (!instance) {
    return (
      <div className="ds-container" style={{ paddingBlock: "var(--space-6)" }}>
        <div className="ds-empty">
          <i className="fa-solid fa-satellite-dish" aria-hidden="true" />
          <p>No knowledge base yet — create one to observe it.</p>
          <Link to="/kb" className="ds-btn ds-btn--brand ds-btn--sm">
            Go to knowledge bases
          </Link>
        </div>
      </div>
    );
  }

  const updatedAgo = lastLoaded ? `${Math.max(0, Math.round((Date.now() - lastLoaded) / 1000))}s ago` : "never";

  return (
    <div className="ds-container" style={{ paddingBlock: "var(--space-5)" }}>
      {/* ---------------------------------------------------------------- */}
      {/* Header                                                            */}
      {/* ---------------------------------------------------------------- */}
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "flex-start",
          gap: "var(--space-3)",
          flexWrap: "wrap",
          marginBottom: "var(--space-4)",
        }}
      >
        <div>
          <p className="ds-overline" style={{ margin: 0 }}>Observe</p>
          <h1 style={{ margin: "var(--space-1) 0", fontSize: "var(--text-h1)" }}>
            {instance.name}
          </h1>
          <p className="ds-field__hint" style={{ margin: 0 }}>
            {snapshot
              ? `${snapshot.instance.slug} · ontology v${snapshot.instance.ontology_version} · snapshot took ${snapshot.duration_ms} ms`
              : instance.slug}
          </p>
        </div>
        <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", flexWrap: "wrap" }}>
          <label className="ds-field" style={{ marginBottom: 0 }}>
            <span className="ds-field__hint">Window</span>
            <select
              value={windowHours}
              onChange={(event) => {
                const next = Number(event.target.value);
                setWindowHours(next);
                updateParam("window", next === 24 ? null : String(next));
              }}
              aria-label="Look-back window"
            >
              {WINDOWS.map((option) => (
                <option key={option.hours} value={option.hours}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className={`ds-btn ds-btn--sm ${auto ? "ds-btn--brand" : "ds-btn--secondary"}`}
            aria-pressed={auto}
            onClick={() => setAuto((value) => !value)}
            title={auto ? "Polling every 10 seconds while this tab is visible" : "Polling is off"}
          >
            <i className={`fa-solid ${auto ? "fa-circle-play" : "fa-circle-pause"}`} aria-hidden="true" />
            {auto ? " Live" : " Paused"}
          </button>
          <button
            type="button"
            className="ds-btn ds-btn--secondary ds-btn--sm"
            onClick={() => load({ silent: true })}
            disabled={refreshing}
          >
            <i className="fa-solid fa-rotate" aria-hidden="true" /> Refresh
          </button>
          <span
            className="ds-field__hint"
            aria-live="polite"
            style={{ minWidth: "6.5rem", textAlign: "right" }}
            data-tick={tick}
          >
            Updated {refreshing ? "now" : updatedAgo}
          </span>
        </div>
      </div>

      {snapshot && (
        <nav aria-label="Observe sections" className="ds-chip-row" style={{ marginBottom: "var(--space-3)" }}>
          {[
            ["observe-findings", "Findings"],
            ["observe-health", "Health"],
            ["observe-activity", "Activity"],
            ["observe-events", "Event stream"],
            ["observe-model-usage", "Model usage"],
            ["observe-corpus", "Corpus"],
            ["observe-defects", "Defects"],
            ["observe-crawls", "Recent crawls"],
          ].map(([id, label]) => (
            <button
              key={id}
              type="button"
              className="ds-chip"
              onClick={() => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" })}
            >
              {label}
            </button>
          ))}
        </nav>
      )}

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert" style={{ marginBottom: "var(--space-3)" }}>
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <div className="ds-alert__body">
            <p className="ds-alert__title">The snapshot could not be loaded</p>
            <p>{error}</p>
          </div>
        </div>
      )}

      {actionError && (
        <div className="ds-alert ds-alert--danger" role="alert" style={{ marginBottom: "var(--space-3)" }}>
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <div className="ds-alert__body">
            <p className="ds-alert__title">The job could not be killed</p>
            <p>{actionError}</p>
          </div>
        </div>
      )}
      {actionNotice && (
        <div className="ds-alert ds-alert--success" role="status" style={{ marginBottom: "var(--space-3)" }}>
          <i className="fa-solid fa-circle-check" aria-hidden="true" />
          <p className="ds-alert__body">{actionNotice}</p>
        </div>
      )}

      {snapshot && (
        <>
          {/* ------------------------------------------------------------ */}
          {/* Findings                                                      */}
          {/* ------------------------------------------------------------ */}
          <Section
            id="observe-findings"
            title="Findings"
            description="Checks derived from the data on this page. A finding is a condition, not a guess — each one cites the count behind it."
            action={
              <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap" }}>
                {SEVERITY_ORDER.map((severity) => (
                  <span
                    key={severity}
                    // A zero in red reads as an alarm. The tone follows the count,
                    // so an empty category is quiet and a populated one is not.
                    className={`ds-badge ${
                      snapshot.counts[severity] > 0 ? SEVERITY_TONE[severity] : ""
                    }`}
                  >
                    {snapshot.counts[severity]} {SEVERITY_LABEL[severity].toLowerCase()}
                  </span>
                ))}
              </div>
            }
          >
            {groupedFindings.length === 0 ? (
              <div className="ds-alert ds-alert--success" role="status">
                <i className="fa-solid fa-circle-check" aria-hidden="true" />
                <div className="ds-alert__body">
                  <p className="ds-alert__title">Nothing needs attention</p>
                  <p>
                    Every check passed: the queue is consuming, the model endpoints answer,
                    nothing failed in this window, and the corpus is fully embedded.
                  </p>
                </div>
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-2)" }}>
                {groupedFindings.map((group) => (
                  <div key={group.severity}>
                    <p
                      className="ds-field__hint"
                      style={{
                        margin: "0 0 var(--space-1)",
                        textTransform: "uppercase",
                        letterSpacing: "0.04em",
                      }}
                    >
                      {SEVERITY_LABEL[group.severity]}
                    </p>
                    <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "var(--space-2)" }}>
                      {group.rows.map((finding) => (
                        <li
                          key={finding.id}
                          style={{
                            border: "var(--border-width) solid var(--color-border)",
                            borderLeft: `3px solid ${
                              finding.severity === "critical"
                                ? "var(--color-danger, #b3261e)"
                                : finding.severity === "warning"
                                  ? "var(--color-warning, #8a5200)"
                                  : "var(--color-border-strong)"
                            }`,
                            borderRadius: "var(--radius)",
                            padding: "var(--space-2) var(--space-3)",
                            background: "var(--color-surface-raised)",
                          }}
                        >
                          <div
                            style={{
                              display: "flex",
                              justifyContent: "space-between",
                              gap: "var(--space-2)",
                              alignItems: "baseline",
                              flexWrap: "wrap",
                            }}
                          >
                            <strong style={{ fontSize: "var(--text-body)" }}>{finding.title}</strong>
                            <div style={{ display: "flex", alignItems: "center", gap: "var(--space-2)" }}>
                              {finding.metric && <span className="ds-badge">{finding.metric}</span>}
                              {finding.href && (
                                <Link to={finding.href} className="ds-btn ds-btn--ghost ds-btn--sm">
                                  Open <i className="fa-solid fa-arrow-right" aria-hidden="true" />
                                </Link>
                              )}
                            </div>
                          </div>
                          {finding.detail && (
                            <p
                              style={{
                                margin: "var(--space-1) 0 0",
                                color: "var(--color-text-secondary)",
                                fontSize: "var(--text-caption)",
                                maxWidth: "80ch",
                              }}
                            >
                              {finding.detail}
                            </p>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                ))}
              </div>
            )}
          </Section>

          {/* ------------------------------------------------------------ */}
          {/* Health                                                        */}
          {/* ------------------------------------------------------------ */}
          <div style={{ height: "var(--space-3)" }} />
          <Section
            id="observe-health"
            title="Health"
            description="Probes are cached for fifteen seconds, so this screen cannot become the busiest client in the system."
          >
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fit, minmax(15rem, 1fr))",
                gap: "var(--space-2)",
              }}
            >
              <Kpi
                label="Database"
                value={snapshot.health.database.error ? "Unreadable" : snapshot.health.database.size || "—"}
                tone={snapshot.health.database.error ? "var(--color-danger, #b3261e)" : undefined}
                hint={snapshot.health.database.error || snapshot.health.database.name}
              />
              <Kpi
                label="Job queue"
                value={
                  snapshot.health.queue.backend === "celery"
                    ? snapshot.health.queue.redis.reachable === false
                      ? "Redis down"
                      : snapshot.health.queue.unserved?.length
                        ? "Lane unserved"
                        : `${snapshot.health.queue.workers.length} worker(s)`
                    : "In-process"
                }
                tone={
                  snapshot.health.queue.backend === "celery" &&
                  (snapshot.health.queue.redis.reachable === false ||
                    Boolean(snapshot.health.queue.unserved?.length))
                    ? "var(--color-danger, #b3261e)"
                    : undefined
                }
                hint={
                  snapshot.health.queue.backend === "celery" ? (
                    <span>
                      {Object.entries(snapshot.health.queue.queues)
                        .map(([name, depth]) => {
                          const unserved = snapshot.health.queue.unserved ?? [];
                          const consumerCount = snapshot.health.queue.consumers?.[name]?.length;
                          // A lane with no consumer is absent from `consumers`
                          // rather than present with a zero, so the absence has
                          // to be read against `unserved` — otherwise the worst
                          // case renders as no marker at all.
                          const lane = unserved.includes(name)
                            ? " · no consumer"
                            : consumerCount === undefined
                              ? ""
                              : ` · ${consumerCount} consumer(s)`;
                          return `${name}: ${depth === null ? "—" : depth} queued${lane}`;
                        })
                        .join(" · ") || "queues not reported"}
                    </span>
                  ) : (
                    "KB_JOB_BACKEND=thread — jobs run in the API process"
                  )
                }
              >
                {snapshot.health.queue.workers.length > 0 && (
                  <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                    {snapshot.health.queue.workers.join(", ")}
                  </p>
                )}
              </Kpi>
              <Kpi
                label="Embedding coverage"
                value={
                  snapshot.coverage.vectors.chunks?.ratio === null ||
                  snapshot.coverage.vectors.chunks?.ratio === undefined
                    ? "—"
                    : `${Math.round(snapshot.coverage.vectors.chunks.ratio * 100)}%`
                }
                hint={
                  snapshot.coverage.vectors.error
                    ? snapshot.coverage.vectors.error
                    : `${count(snapshot.coverage.vectors.chunks?.embedded)} of ${count(
                        snapshot.coverage.vectors.chunks?.total
                      )} chunks · ${count(snapshot.coverage.vectors.chunks?.pending)} pending`
                }
              />
            </div>

            <div className="ds-table-wrap" style={{ marginTop: "var(--space-3)" }}>
              <table className="ds-table ds-table--stack">
                <thead>
                  <tr>
                    <th scope="col">Model endpoint</th>
                    <th scope="col">Model</th>
                    <th scope="col">Endpoint</th>
                    <th scope="col">State</th>
                    <th scope="col">Latency</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.values(snapshot.health.models).map((model) => (
                    <tr key={model.kind}>
                      <td data-label="Endpoint kind">
                        <code>{model.kind}</code>
                      </td>
                      <td data-label="Model">{model.model || "—"}</td>
                      <td data-label="Endpoint">
                        <code>{model.endpoint || "not configured"}</code>
                        {model.source === "instance" && (
                          <span className="ds-badge ds-badge--info" style={{ marginLeft: "var(--space-1)" }}>
                            per instance
                          </span>
                        )}
                      </td>
                      <td data-label="State">
                        {!model.configured ? (
                          <span className="ds-badge">not configured</span>
                        ) : model.reachable === null ? (
                          <span className="ds-badge ds-badge--info">not probed</span>
                        ) : model.reachable ? (
                          <span className="ds-badge ds-badge--success">answering</span>
                        ) : (
                          <span className="ds-badge ds-badge--danger" title={model.error}>
                            unreachable{model.error ? ` · ${model.error}` : ""}
                          </span>
                        )}
                      </td>
                      <td data-label="Latency">
                        {model.latency_ms === null ? "—" : `${model.latency_ms} ms`}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Section>

          {/* ------------------------------------------------------------ */}
          {/* Activity                                                      */}
          {/* ------------------------------------------------------------ */}
          <div style={{ height: "var(--space-3)" }} />
          <Section
            id="observe-activity"
            title="Activity"
            description="Jobs and transitions, newest first. A job that sits at queued or running is the first thing to look at."
            action={
              <span className="ds-field__hint">
                snapshot window: {snapshot.window_hours}h
              </span>
            }
          >
            {snapshot.activity.jobs.length === 0 ? (
              <div className="ds-empty">
                <i className="fa-solid fa-list" aria-hidden="true" />
                <p>No jobs have run in this knowledge base.</p>
              </div>
            ) : (
              <div className="ds-table-wrap">
                <table className="ds-table ds-table--stack">
                  <thead>
                    <tr>
                      <th scope="col">Job</th>
                      <th scope="col">Status</th>
                      <th scope="col">Stage</th>
                      <th scope="col">Progress</th>
                      <th scope="col">Elapsed</th>
                      <th scope="col">Where</th>
                      <th scope="col">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {snapshot.activity.jobs.slice(0, 12).map((job) => (
                      <tr key={job.id}>
                        <td data-label="Job">
                          <code>{job.id}</code>
                          {/* The kind moved under the id: it is a label, not a
                              column worth 8 characters of width on a screen
                              that needs room for the queue and the stage. */}
                          <div className="ds-field__hint">{job.kind}</div>
                          {job.created_by && (
                            <div className="ds-field__hint">by {job.created_by}</div>
                          )}
                        </td>
                        <td data-label="Status">
                          <span className={`ds-badge ${statusTone(job.status)}`}>{job.status}</span>
                        </td>
                        <td data-label="Stage">
                          {job.stage || "—"}
                          {job.error && (
                            <div
                              className="ds-field__hint"
                              title={job.error}
                              style={{
                                color: "var(--color-danger, #b3261e)",
                                maxWidth: "32ch",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {job.error.split("\n")[0]}
                            </div>
                          )}
                        </td>
                        <td data-label="Progress">
                          <Progress percent={job.percent} status={job.status} />
                        </td>
                        <td
                          data-label="Elapsed"
                          title={job.started_at ? `Started ${relative(job.started_at)}` : undefined}
                        >
                          {duration(job.elapsed_seconds)}
                        </td>
                        <td data-label="Where">
                          {job.dispatch === "celery" ? (
                            <span className="ds-badge ds-badge--success" style={{ whiteSpace: "nowrap" }}>
                              {job.queue || "queued"}
                            </span>
                          ) : job.dispatch ? (
                            <span className="ds-badge">{job.dispatch}</span>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td data-label="Actions">
                          {job.can_cancel && (job.status === "queued" || job.status === "running") ? (
                            <button
                              type="button"
                              className="ds-btn ds-btn--secondary ds-btn--sm"
                              onClick={() => killJob(job)}
                              disabled={cancellingJob === job.id}
                              title="Stop this job at its next checkpoint"
                            >
                              {cancellingJob === job.id ? "Killing…" : "Kill job"}
                            </button>
                          ) : (
                            "—"
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {snapshot.activity.jobs.length > 12 && (
                  <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                    Showing the 12 most recent of {count(snapshot.activity.jobs.length)} jobs in
                    the snapshot.
                  </p>
                )}
              </div>
            )}
          </Section>

          {/* ------------------------------------------------------------ */}
          {/* Event stream                                                  */}
          {/* ------------------------------------------------------------ */}
          <div style={{ height: "var(--space-3)" }} />
          <Section
            id="observe-events"
            title="Event stream"
            description="Every state transition, with the actor and the structured detail. Filter by risk to see only what might need action."
            action={
              <div className="ds-tabs" role="tablist" aria-label="Filter events by severity" style={{ margin: 0 }}>
                {(["all", ...SEVERITY_ORDER] as const).map((value) => (
                  <button
                    key={value}
                    type="button"
                    role="tab"
                    className="ds-tab"
                    aria-selected={eventFilter === value}
                    onClick={() => {
                      setEventFilter(value);
                      updateParam("severity", value === "all" ? null : value);
                    }}
                  >
                    {value === "all" ? "All" : SEVERITY_LABEL[value]}
                  </button>
                ))}
              </div>
            }
          >
            {filteredEvents.length === 0 ? (
              <div className="ds-empty">
                <i className="fa-solid fa-wave-square" aria-hidden="true" />
                <p>No events match this filter.</p>
              </div>
            ) : (
              <ul style={{ listStyle: "none", margin: 0, padding: 0, maxHeight: "26rem", overflowY: "auto" }}>
                {filteredEvents.map((event) => (
                  <li
                    key={event.id}
                    style={{
                      display: "grid",
                      gridTemplateColumns: "6.5rem 1fr",
                      gap: "var(--space-2)",
                      padding: "var(--space-1) 0",
                      borderBottom: "var(--border-width) solid var(--color-border)",
                      alignItems: "baseline",
                    }}
                  >
                    <span className="ds-field__hint" style={{ whiteSpace: "nowrap" }}>
                      {relative(event.created_at)}
                    </span>
                    <div>
                      <div style={{ display: "flex", gap: "var(--space-1)", alignItems: "center", flexWrap: "wrap" }}>
                        <span className={`ds-badge ${SEVERITY_TONE[event.severity]}`}>
                          {SEVERITY_LABEL[event.severity]}
                        </span>
                        <code style={{ fontSize: "var(--text-caption)" }}>{event.event_type}</code>
                        <span className="ds-field__hint">by {event.actor || "system"}</span>
                      </div>
                      {event.detail && Object.keys(event.detail).length > 0 && (
                        <p
                          className="ds-field__hint"
                          style={{ margin: "2px 0 0", overflowWrap: "anywhere" }}
                        >
                          {summarise(event.detail)}
                        </p>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </Section>

          {/* ------------------------------------------------------------ */}
          {/* Model usage                                                   */}
          {/* ------------------------------------------------------------ */}
          <div style={{ height: "var(--space-3)" }} />
          <Section
            id="observe-model-usage"
            title="Model usage"
            description={`Calls recorded in the last ${windowHours} hour(s). Failure is recorded as a failure, never as a zero.`}
          >
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "repeat(auto-fit, minmax(9rem, 1fr))",
                gap: "var(--space-2)",
              }}
            >
              <Kpi label="Calls" value={count(snapshot.usage.calls)} />
              <Kpi
                label="Failed"
                value={count(snapshot.usage.failed)}
                tone={snapshot.usage.failed > 0 ? "var(--color-danger, #b3261e)" : undefined}
                hint={
                  snapshot.usage.calls
                    ? `${Math.round((100 * snapshot.usage.failed) / snapshot.usage.calls)}% of calls`
                    : undefined
                }
              />
              <Kpi
                label="Tokens"
                value={count(snapshot.usage.prompt_tokens + snapshot.usage.completion_tokens)}
                hint={`${count(snapshot.usage.prompt_tokens)} in · ${count(snapshot.usage.completion_tokens)} out`}
              />
              <Kpi
                label="Latency p95"
                value={snapshot.usage.latency_ms.p95 === null ? "—" : `${snapshot.usage.latency_ms.p95} ms`}
                hint={
                  snapshot.usage.latency_ms.p50 === null
                    ? "no timed calls"
                    : `p50 ${snapshot.usage.latency_ms.p50} ms · max ${snapshot.usage.latency_ms.max} ms`
                }
              />
              <Kpi
                label="Cost"
                value={snapshot.usage.cost_usd ? `$${snapshot.usage.cost_usd.toFixed(4)}` : "—"}
                hint={snapshot.usage.cost_usd ? undefined : "no price table configured"}
              />
            </div>

            {snapshot.usage.by_operation.length > 0 && (
              <div className="ds-table-wrap" style={{ marginTop: "var(--space-3)" }}>
                <table className="ds-table ds-table--stack">
                  <thead>
                    <tr>
                      <th scope="col">Operation</th>
                      <th scope="col">Calls</th>
                      <th scope="col">Failed</th>
                      <th scope="col">Tokens in</th>
                      <th scope="col">Tokens out</th>
                      <th scope="col">Cost</th>
                    </tr>
                  </thead>
                  <tbody>
                    {snapshot.usage.by_operation.map((row) => (
                      <tr key={row.operation}>
                        <td data-label="Operation">
                          <code>{row.operation}</code>
                        </td>
                        <td data-label="Calls">{count(row.calls)}</td>
                        <td data-label="Failed">
                          {row.failed > 0 ? (
                            <span className="ds-badge ds-badge--danger">{row.failed}</span>
                          ) : (
                            "0"
                          )}
                        </td>
                        <td data-label="Tokens in">{count(row.prompt_tokens)}</td>
                        <td data-label="Tokens out">{count(row.completion_tokens)}</td>
                        <td data-label="Cost">{row.cost_usd ? `$${row.cost_usd.toFixed(4)}` : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {snapshot.usage.recent_failures.length > 0 && (
              <div style={{ marginTop: "var(--space-3)" }}>
                <p className="ds-field__hint" style={{ textTransform: "uppercase", letterSpacing: "0.04em" }}>
                  Recent failures
                </p>
                <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
                  {snapshot.usage.recent_failures.map((failure) => (
                    <li key={`${failure.operation}-${failure.model}`} className="ds-field__hint">
                      <strong>{failure.count}×</strong> <code>{failure.operation}</code>
                      {failure.model ? ` · ${failure.model}` : ""} · last {relative(failure.last_at)}
                      {failure.last_latency_ms ? ` · ${failure.last_latency_ms} ms` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </Section>

          {/* ------------------------------------------------------------ */}
          {/* Corpus and defects                                            */}
          {/* ------------------------------------------------------------ */}
          <div style={{ height: "var(--space-3)" }} />
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(20rem, 1fr))",
              gap: "var(--space-3)",
              alignItems: "start",
            }}
          >
            <Section id="observe-corpus" title="Corpus" description="Where the documents and the graph stand.">
              <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-2)" }}>
                <div>
                  <p className="ds-field__hint" style={{ margin: 0 }}>Documents by status</p>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginTop: "var(--space-1)" }}>
                    {Object.entries(snapshot.defects.documents_by_status).length === 0 && (
                      <span className="ds-field__hint">none</span>
                    )}
                    {Object.entries(snapshot.defects.documents_by_status)
                      .sort((a, b) => b[1] - a[1])
                      .map(([status, value]) => (
                        <span key={status} className={`ds-badge ${statusTone(status)}`}>
                          {status}: {count(value)}
                        </span>
                      ))}
                  </div>
                </div>
                <div>
                  <p className="ds-field__hint" style={{ margin: 0 }}>Graph nodes by tier</p>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginTop: "var(--space-1)" }}>
                    {Object.entries(snapshot.defects.entities_by_status).length === 0 && (
                      <span className="ds-field__hint">none</span>
                    )}
                    {Object.entries(snapshot.defects.entities_by_status)
                      .sort((a, b) => b[1] - a[1])
                      .map(([status, value]) => (
                        <span key={status} className={`ds-badge ${statusTone(status)}`}>
                          {status}: {count(value)}
                        </span>
                      ))}
                  </div>
                </div>
                <div>
                  <p className="ds-field__hint" style={{ margin: 0 }}>Pending suggestions</p>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginTop: "var(--space-1)" }}>
                    {Object.entries(snapshot.defects.pending_suggestions_by_type).length === 0 && (
                      <span className="ds-field__hint">none</span>
                    )}
                    {Object.entries(snapshot.defects.pending_suggestions_by_type)
                      .sort((a, b) => b[1] - a[1])
                      .map(([type, value]) => (
                        <span key={type} className="ds-badge">
                          {type}: {count(value)}
                        </span>
                      ))}
                  </div>
                </div>
              </div>
            </Section>

            <Section
              id="observe-defects"
              title="Defects"
              description="Conditions that indicate something is wrong rather than busy."
            >
              {snapshot.defects.extraction_failures.count === 0 &&
              snapshot.defects.rejection_reasons.length === 0 &&
              snapshot.defects.unmapped_signals.top.length === 0 ? (
                <div className="ds-empty">
                  <i className="fa-solid fa-circle-check" aria-hidden="true" />
                  <p>No extraction failures, rejections or unmapped labels recorded.</p>
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-2)" }}>
                  {snapshot.defects.extraction_failures.count > 0 && (
                    <div>
                      <p className="ds-field__hint" style={{ margin: 0 }}>
                        Extraction failures ({snapshot.defects.extraction_failures.count})
                      </p>
                      <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.1rem" }}>
                        {snapshot.defects.extraction_failures.recent.map((row) => (
                          <li key={row.id} className="ds-field__hint">
                            {row.title || row.id} — {row.error || "no error recorded"}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {snapshot.defects.rejection_reasons.length > 0 && (
                    <div>
                      <p className="ds-field__hint" style={{ margin: 0 }}>Why documents were rejected</p>
                      <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.1rem" }}>
                        {snapshot.defects.rejection_reasons.map((row) => (
                          <li key={row.reason} className="ds-field__hint">
                            {count(row.count)}× {row.reason}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {snapshot.defects.unmapped_signals.top.length > 0 && (
                    <div>
                      <p className="ds-field__hint" style={{ margin: 0 }}>
                        Labels the ontology does not know ({snapshot.defects.unmapped_signals.count})
                      </p>
                      <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.1rem" }}>
                        {snapshot.defects.unmapped_signals.top.map((row) => (
                          <li key={`${row.kind}-${row.label}`} className="ds-field__hint">
                            {row.label} ({row.kind}
                            {row.entity_type ? ` · ${row.entity_type}` : ""}) — {count(row.occurrences)}×
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </Section>
          </div>

          {/* ------------------------------------------------------------ */}
          {/* Crawls                                                        */}
          {/* ------------------------------------------------------------ */}
          {snapshot.activity.discovery_runs.length > 0 && (
            <>
              <div style={{ height: "var(--space-3)" }} />
              <Section id="observe-crawls" title="Recent crawls" description="Discovery runs, with what each one found and what it was refused.">
                <div className="ds-table-wrap">
                  <table className="ds-table ds-table--stack">
                    <thead>
                      <tr>
                        <th scope="col">Started</th>
                        <th scope="col">Status</th>
                        <th scope="col">Outcome</th>
                        <th scope="col">Discovered</th>
                        <th scope="col">New</th>
                        <th scope="col">Fetched</th>
                        <th scope="col">Blocked</th>
                        <th scope="col">robots.txt</th>
                        <th scope="col">Duration</th>
                        <th scope="col">Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      {snapshot.activity.discovery_runs.map((run) => (
                        <tr key={run.id}>
                          <td data-label="Started">{relative(run.started_at)}</td>
                          <td data-label="Status">
                            <span className={`ds-badge ${statusTone(run.status || "")}`}>{run.status || "—"}</span>
                          </td>
                          <td data-label="Outcome">{run.outcome || "—"}</td>
                          <td data-label="Discovered">{count(run.discovered)}</td>
                          <td data-label="New">{count(run.created)}</td>
                          <td data-label="Fetched">{count(run.fetched)}</td>
                          <td data-label="Blocked">
                            {run.blocked ? (
                              <span className="ds-badge ds-badge--warning">{run.blocked}</span>
                            ) : (
                              "0"
                            )}
                          </td>
                          <td data-label="robots.txt">{count(run.robots_denied)}</td>
                          <td data-label="Duration">
                            {run.duration_ms ? duration(Math.round(run.duration_ms / 1000)) : "—"}
                          </td>
                          <td data-label="Actions">
                            {run.can_cancel && (run.status === "queued" || run.status === "running") ? (
                              <button
                                type="button"
                                className="ds-btn ds-btn--secondary ds-btn--sm"
                                onClick={() => killCrawl(run)}
                                disabled={cancellingJob === run.id}
                                title="Stop this crawl after its current chunk"
                              >
                                {cancellingJob === run.id ? "Killing…" : "Kill crawl"}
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
              </Section>
            </>
          )}

          <p className="ds-field__hint" style={{ marginTop: "var(--space-4)" }}>
            Read-only except for killing a job or crawl. Nothing here retries, repairs or edits
            content — a monitor that changes the system is not a monitor. Snapshot built in {snapshot.duration_ms} ms at{" "}
            {new Date(snapshot.generated_at).toLocaleTimeString()}.
            {snapshot.health.database.size_bytes ? ` Instance database: ${bytes(snapshot.health.database.size_bytes)}.` : ""}
          </p>
        </>
      )}
    </div>
  );
}
