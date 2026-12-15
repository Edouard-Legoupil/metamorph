import React, { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { kbGet, kbPost, statusTone, formatDate } from "../kbApi";
import { useFeedback } from "../../../components/Feedback";
import type { KBInstance } from "../WorkspacePage";

interface Suggestion {
  id: string;
  suggestion_type: string;
  entity_type: string | null;
  title: string;
  summary: string | null;
  justification: string | null;
  confidence: number;
  status: string;
  payload: Record<string, any>;
  evidence: any[];
  auto_accepted: boolean;
  created_at: string;
  resolved_at: string | null;
  resolution_reason: string | null;
  // Why the suggestion exists, what it rests on and what accepting will change.
  // Computed server-side at read time, so old and new suggestions alike carry it.
  reasoning?: {
    trigger: string;
    confidence_basis: string;
    impact: string;
    reversible: boolean;
    evidence: Array<{
      document_id?: string;
      title?: string;
      status?: string;
      content_type?: string;
      canonical_url?: string;
      publication_date?: string | null;
      snippet?: string | null;
      example?: string;
      value?: unknown;
      date?: string | null;
    }>;
    checks: Array<{ label: string; value: string; detail: string }>;
    caveats: string[];
  };
}

const TYPES = ["new_card", "card_update", "entity_merge", "ontology_refinement", "contradiction"];
const STATUSES = ["pending", "applied", "auto_accepted", "dismissed", "reverted"];

// The queue's filters are addressable. A curator who has narrowed the queue to
// contradictions must be able to paste that view to a colleague, and a browser
// back button has to land on the filter that produced the page. Short names
// keep the permalink readable; WorkspacePage drops them when another tab is
// selected so they cannot leak into an unrelated view.
const STATUS_PARAM = "status";
const TYPE_PARAM = "type";
const DEFAULT_STATUS = "pending";

function readStatus(value: string | null) {
  return value && STATUSES.includes(value) ? value : DEFAULT_STATUS;
}

function readType(value: string | null) {
  return value && TYPES.includes(value) ? value : "all";
}

function confidenceTone(value: number) {
  if (value >= 0.9) return "ds-badge--success";
  if (value >= 0.75) return "ds-badge--warning";
  return "ds-badge--danger";
}

export default function SuggestionsPanel({ instance, onChanged }: { instance: KBInstance; onChanged: () => Promise<void> }) {
  const [suggestions, setSuggestions] = useState<Suggestion[]>([]);
  const [grouped, setGrouped] = useState<Record<string, Suggestion[]>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [searchParams, setSearchParams] = useSearchParams();
  const statusParam = searchParams.get(STATUS_PARAM);
  const typeParam = searchParams.get(TYPE_PARAM);
  const [statusFilter, setStatusFilter] = useState(() => readStatus(statusParam));
  const [typeFilter, setTypeFilter] = useState(() => readType(typeParam));
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [pendingId, setPendingId] = useState<string | null>(null);
  const feedback = useFeedback();

  const load = async () => {
    setLoading(true);
    try {
      const data = await kbGet<{ suggestions: Suggestion[]; grouped: Record<string, Suggestion[]> }>(
        `/instances/${instance.id}/suggestions`
      );
      setSuggestions(data.suggestions);
      setGrouped(data.grouped);
      setError(null);
      const firstPending = data.suggestions.find((item) => item.status === "pending");
      if (firstPending) {
        setExpanded((current) => (Object.keys(current).length ? current : { [firstPending.id]: true }));
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, [instance.id]);

  // Back/forward and pasted links change the query string without remounting
  // the panel, so the controls follow the URL rather than only initialising
  // from it once.
  useEffect(() => {
    setStatusFilter(readStatus(statusParam));
    setTypeFilter(readType(typeParam));
  }, [statusParam, typeParam]);

  const updateFilters = (next: { status?: string; type?: string }) => {
    const nextStatus = next.status ?? statusFilter;
    const nextType = next.type ?? typeFilter;
    setStatusFilter(nextStatus);
    setTypeFilter(nextType);
    const params = new URLSearchParams(searchParams);
    // Defaults stay out of the URL: the address should describe what the
    // curator chose, not every parameter's fallback value.
    if (nextStatus === DEFAULT_STATUS) params.delete(STATUS_PARAM);
    else params.set(STATUS_PARAM, nextStatus);
    if (nextType === "all") params.delete(TYPE_PARAM);
    else params.set(TYPE_PARAM, nextType);
    setSearchParams(params, { replace: true });
  };

  const filtered = useMemo(
    () =>
      suggestions.filter(
        (s) => (statusFilter === "all" || s.status === statusFilter) && (typeFilter === "all" || s.suggestion_type === typeFilter)
      ),
    [suggestions, statusFilter, typeFilter]
  );

  const filteredGroups = useMemo(() => {
    const groups: Record<string, Suggestion[]> = {};
    filtered.forEach((s) => {
      const key = s.entity_type || "Ontology & cross-cutting";
      groups[key] = groups[key] || [];
      groups[key].push(s);
    });
    return groups;
  }, [filtered]);

  const run = async (fn: () => Promise<any>, success: string) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await fn();
      setNotice(success);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  // Per-suggestion pending state: one decision in flight must not disable the
  // rest of the queue or look like a global freeze.
  const runItem = async (id: string, fn: () => Promise<any>, success: string) => {
    setPendingId(id);
    setError(null);
    setNotice(null);
    try {
      await fn();
      setNotice(success);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setPendingId(null);
    }
  };

  const summariseNewCard = async (pageId: string, title: string) => {
    try {
      const page = await kbGet<{ sections: Record<string, { name: string }> }>(
        `/instances/${instance.id}/pages/${pageId}`
      );
      const keys = Object.keys(page.sections || {});
      for (let index = 0; index < keys.length; index += 1) {
        setNotice(`Summarising “${title}” — section ${index + 1} of ${keys.length}…`);
        await kbPost(`/instances/${instance.id}/pages/${pageId}/sections/${keys[index]}/regenerate`, {
          force: false,
        });
      }
      setNotice(`“${title}” is ready: ${keys.length} sections summarised from evidence.`);
    } catch (err: any) {
      setNotice(`Card created. Summarisation did not finish: ${err.message}. Run it from the wiki.`);
    } finally {
      await load();
      await onChanged();
    }
  };

  const accept = (suggestion: Suggestion) => {
    const body: any = { reason: "Approved from the review queue" };
    if (suggestion.suggestion_type === "contradiction") {
      const options = (suggestion.payload?.options || []).map((v: any) => String(v));
      const value = chosen[suggestion.id] || options[0];
      if (value === undefined) {
        setError("Choose which fact to keep before resolving the contradiction.");
        return;
      }
      body.chosen_value = isNaN(Number(value)) ? value : Number(value);
      body.reason = `Arbitrated in favour of ${value}`;
    }
    const isNewCard = suggestion.suggestion_type === "new_card";
    runItem(
      suggestion.id,
      async () => {
        const result = await kbPost<any>(
          `/instances/${instance.id}/suggestions/${suggestion.id}/accept`,
          body
        );
        const pageId = result?.suggestion?.payload?.page_id;
        if (isNewCard && pageId) {
          await summariseNewCard(pageId, suggestion.title);
        }
        return result;
      },
      "Suggestion accepted."
    );
  };

  const dismiss = async (suggestion: Suggestion) => {
    const reason = await feedback.prompt({
      title: "Dismiss this suggestion?",
      body: "The reason is recorded with the suggestion and it is not re-proposed for the same evidence.",
      label: "Reason for dismissal",
      required: true,
      multiline: true,
    });
    if (reason === null) return;
    runItem(
      suggestion.id,
      () => kbPost(`/instances/${instance.id}/suggestions/${suggestion.id}/dismiss`, { reason }),
      "Suggestion dismissed."
    );
  };

  const revert = async (suggestion: Suggestion) => {
    const ok = await feedback.confirm({
      title: "Revert this applied suggestion?",
      body: "The card change, merge, or ontology patch will be undone and the action logged.",
      confirmLabel: "Revert",
      danger: true,
    });
    if (!ok) return;
    runItem(
      suggestion.id,
      () => kbPost(`/instances/${instance.id}/suggestions/${suggestion.id}/revert`, { reason: "Reverted from the review queue" }),
      "Suggestion reverted."
    );
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

  const pendingCount = suggestions.filter((s) => s.status === "pending").length;

  const countBy = (pick: (s: Suggestion) => string) =>
    suggestions.reduce<Record<string, number>>((acc, item) => {
      const key = pick(item);
      acc[key] = (acc[key] || 0) + 1;
      return acc;
    }, {});
  const statusCounts = countBy((s) => s.status);
  const typeCounts = countBy((s) => s.suggestion_type);

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}
      {notice && (
        <div className="ds-alert ds-alert--success">
          <i className="fa-solid fa-circle-check" aria-hidden="true" />
          <p className="ds-alert__body">{notice}</p>
        </div>
      )}

      <div className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-3)", justifyContent: "space-between", alignItems: "flex-start" }}>
          <div>
            <h2 className="ds-card__title">Suggestion queue</h2>
            <p className="ds-card__description">
              {pendingCount} pending · auto-accept threshold {instance.auto_accept_threshold}. Cards are created only by an
              accepted, auto-accepted, or user-approved suggestion. Dismissals keep their reason.
            </p>
          </div>
          <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              disabled={busy}
              onClick={() => run(() => kbPost(`/instances/${instance.id}/suggestions/generate`), "Suggestion scan complete.")}
            >
              Generate suggestions
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--brand ds-btn--sm"
              disabled={busy}
              onClick={() => run(() => kbPost(`/instances/${instance.id}/suggestions/auto-accept`), "Auto-accept pass complete.")}
            >
              Auto-accept
            </button>
          </div>
        </div>

        <div style={{ display: "grid", gap: "var(--space-2)", marginTop: "var(--space-3)" }}>
          <div className="ds-chip-row" role="group" aria-label="Filter by status">
            <span className="ds-field__hint" style={{ margin: 0 }}>Status</span>
            {["all", ...STATUSES].map((status) => (
              <button
                key={status}
                type="button"
                className="ds-chip"
                aria-pressed={statusFilter === status}
                onClick={() => updateFilters({ status })}
              >
                {status === "all" ? "all statuses" : status.replace("_", " ")}
                <span className="ds-badge">{status === "all" ? suggestions.length : statusCounts[status] || 0}</span>
              </button>
            ))}
          </div>
          <div className="ds-chip-row" role="group" aria-label="Filter by type">
            <span className="ds-field__hint" style={{ margin: 0 }}>Type</span>
            {["all", ...TYPES].map((type) => (
              <button
                key={type}
                type="button"
                className="ds-chip"
                aria-pressed={typeFilter === type}
                onClick={() => updateFilters({ type })}
              >
                {type === "all" ? "all types" : type.replace("_", " ")}
                <span className="ds-badge">{type === "all" ? suggestions.length : typeCounts[type] || 0}</span>
              </button>
            ))}
          </div>
        </div>
      </div>

      {filtered.length === 0 ? (
        <div className="ds-empty">
          <i className="fa-solid fa-inbox" aria-hidden="true" />
          <p>No suggestions match this filter.</p>
          <p>Generate suggestions after ingesting a document, or clear the filters.</p>
          <div style={{ display: "flex", gap: "var(--space-2)", justifyContent: "center", flexWrap: "wrap", marginTop: "var(--space-2)" }}>
            {(statusFilter !== DEFAULT_STATUS || typeFilter !== "all") && (
              <button
                type="button"
                className="ds-btn ds-btn--secondary ds-btn--sm"
                onClick={() => updateFilters({ status: DEFAULT_STATUS, type: "all" })}
              >
                Clear filters
              </button>
            )}
            <button
              type="button"
              className="ds-btn ds-btn--primary ds-btn--sm"
              disabled={busy}
              onClick={() => run(() => kbPost(`/instances/${instance.id}/suggestions/generate`), "Suggestion scan complete.")}
            >
              <i className="fa-solid fa-wand-magic-sparkles" aria-hidden="true" /> Generate suggestions
            </button>
          </div>
        </div>
      ) : (
        Object.entries(filteredGroups).map(([group, rows]) => (
          <section key={group} className="ds-card">
            <div className="ds-card__header">
              <h3 className="ds-card__title">{group}</h3>
              <p className="ds-card__description">{rows.length} suggestion(s) grouped by entity type.</p>
            </div>
            <div style={{ display: "grid", gap: "var(--space-2)" }}>
              {rows.map((suggestion) => {
                const options = (suggestion.payload?.options || []).map((v: any) => String(v));
                const canRevert = ["applied", "auto_accepted"].includes(suggestion.status);
                const itemBusy = pendingId === suggestion.id;
                const isOpen = Boolean(expanded[suggestion.id]);
                const evidenceCount = suggestion.reasoning?.evidence?.length ?? 0;
                const selectedOption = chosen[suggestion.id] || options[0] || "";
                return (
                  <article key={suggestion.id} style={{ border: "var(--border-width) solid var(--color-border)", padding: "var(--space-3)" }}>
                    <div className="kb-suggestion-summary">
                      <div style={{ flex: "1 1 22rem", minWidth: 0 }}>
                        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginBottom: "var(--space-1)" }}>
                          <span className="ds-badge ds-badge--info">{suggestion.suggestion_type.replace("_", " ")}</span>
                          <span className={`ds-badge ${confidenceTone(suggestion.confidence)}`}>
                            confidence {suggestion.confidence.toFixed(2)}
                          </span>
                          <span className={`ds-badge ${statusTone(suggestion.status)}`}>{suggestion.status.replace("_", " ")}</span>
                          {suggestion.auto_accepted && <span className="ds-badge">auto-accepted · reversible</span>}
                        </div>
                        <h4 style={{ margin: "0 0 var(--space-1)" }}>{suggestion.title}</h4>
                        {suggestion.summary && <p style={{ margin: "0 0 var(--space-2)", color: "var(--color-text-secondary)" }}>{suggestion.summary}</p>}
                        {suggestion.suggestion_type === "contradiction" && options.length > 0 && (
                          <fieldset style={{ border: 0, padding: 0, margin: "0 0 var(--space-2)" }}>
                            <legend className="ds-field__hint" style={{ marginBottom: "var(--space-1)" }}>
                              Which value should the graph keep?
                            </legend>
                            <div style={{ display: "grid", gap: "var(--space-1)" }}>
                              {options.map((option: string) => (
                                <label
                                  key={option}
                                  style={{
                                    display: "flex",
                                    gap: "var(--space-2)",
                                    alignItems: "center",
                                    padding: "var(--space-1) var(--space-2)",
                                    border: "var(--border-width) solid var(--color-border)",
                                    cursor: "pointer",
                                  }}
                                >
                                  <input
                                    type="radio"
                                    name={`contradiction-${suggestion.id}`}
                                    checked={selectedOption === option}
                                    onChange={() => setChosen({ ...chosen, [suggestion.id]: option })}
                                    disabled={itemBusy || suggestion.status !== "pending"}
                                  />
                                  <span>{option}</span>
                                </label>
                              ))}
                            </div>
                          </fieldset>
                        )}
                        {suggestion.suggestion_type === "entity_merge" && (
                          <p className="ds-field__hint" style={{ margin: "0 0 var(--space-1)" }}>
                            Merge “{suggestion.payload?.source_name}” into “{suggestion.payload?.target_name}”.
                          </p>
                        )}
                        {suggestion.suggestion_type === "ontology_refinement" && suggestion.payload?.patch && (
                          <p className="ds-field__hint" style={{ margin: "0 0 var(--space-1)" }}>
                            Patch: {suggestion.payload.patch.op} {suggestion.payload.patch.name}
                            {suggestion.payload.patch.entity_type ? ` on ${suggestion.payload.patch.entity_type}` : ""}
                          </p>
                        )}
                        {suggestion.resolution_reason && (
                          <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>Resolution: {suggestion.resolution_reason}</p>
                        )}
                      </div>
                      <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-1)", minWidth: "12rem" }}>
                        {suggestion.status === "pending" && (
                          <>
                            <button
                              type="button"
                              className="ds-btn ds-btn--primary ds-btn--sm"
                              onClick={() => accept(suggestion)}
                              disabled={busy || itemBusy}
                            >
                              {itemBusy ? "Applying…" : "Accept"}
                            </button>
                            <button
                              type="button"
                              className="ds-btn ds-btn--secondary ds-btn--sm"
                              onClick={() => dismiss(suggestion)}
                              disabled={busy || itemBusy}
                            >
                              Dismiss with reason
                            </button>
                          </>
                        )}
                        {canRevert && (
                          <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => revert(suggestion)} disabled={busy || itemBusy}>
                            {itemBusy ? "Reverting…" : "Revert"}
                          </button>
                        )}
                        <span className="ds-field__hint">Created {formatDate(suggestion.created_at)}</span>
                      </div>
                    </div>

                    {suggestion.reasoning ? (
                      <>
                        <button
                          type="button"
                          className="ds-btn ds-btn--ghost ds-btn--sm"
                          style={{ marginTop: "var(--space-2)" }}
                          aria-expanded={isOpen}
                          onClick={() => setExpanded((current) => ({ ...current, [suggestion.id]: !isOpen }))}
                        >
                          <i className={`fa-solid ${isOpen ? "fa-chevron-up" : "fa-chevron-down"}`} aria-hidden="true" />{" "}
                          {isOpen
                            ? "Hide reasoning & evidence"
                            : `Show reasoning & evidence${evidenceCount ? ` (${evidenceCount})` : ""}`}
                        </button>
                        {isOpen && (
                          <div style={{ marginTop: "var(--space-2)" }}>
                            <dl
                              style={{
                                display: "grid",
                                gridTemplateColumns: "minmax(9rem, max-content) 1fr",
                                gap: "var(--space-1) var(--space-2)",
                                margin: "0 0 var(--space-2)",
                              }}
                            >
                              <dt className="ds-field__hint" style={{ margin: 0 }}>Why this exists</dt>
                              <dd style={{ margin: 0 }}>{suggestion.reasoning.trigger}</dd>
                              <dt className="ds-field__hint" style={{ margin: 0 }}>Confidence</dt>
                              <dd style={{ margin: 0 }}>
                                {suggestion.confidence.toFixed(2)} — {suggestion.reasoning.confidence_basis}
                              </dd>
                              <dt className="ds-field__hint" style={{ margin: 0 }}>If you accept</dt>
                              <dd style={{ margin: 0 }}>{suggestion.reasoning.impact}</dd>
                              <dt className="ds-field__hint" style={{ margin: 0 }}>Reversible</dt>
                              <dd style={{ margin: 0 }}>
                                {suggestion.reasoning.reversible
                                  ? "Yes — Revert restores the previous state."
                                  : "No reversible path is recorded for this type."}
                              </dd>
                            </dl>

                            {suggestion.reasoning.checks.length > 0 && (
                              <div className="ds-table-wrap" style={{ marginBottom: "var(--space-2)" }}>
                                <table className="ds-table">
                                  <thead>
                                    <tr>
                                      <th scope="col">What was checked</th>
                                      <th scope="col">Value</th>
                                      <th scope="col">How</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {suggestion.reasoning.checks.map((check) => (
                                      <tr key={check.label}>
                                        <td data-label="What was checked">{check.label}</td>
                                        <td data-label="Value">
                                          <strong>{check.value}</strong>
                                        </td>
                                        <td data-label="How">
                                          <span className="ds-field__hint">{check.detail}</span>
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            )}

                            {suggestion.reasoning.evidence.length > 0 && (
                              <div style={{ marginBottom: "var(--space-2)" }}>
                                <p className="ds-field__hint" style={{ margin: "0 0 var(--space-1)" }}>
                                  <strong>Evidence ({suggestion.reasoning.evidence.length})</strong>
                                </p>
                                <ul style={{ margin: 0, paddingLeft: "1.2rem" }}>
                                  {suggestion.reasoning.evidence.slice(0, 25).map((item, index) => (
                                    <li key={`${item.document_id || item.example || index}`}>
                                      {item.example != null ? (
                                        <span>
                                          <code>{String(item.example)}</code>
                                        </span>
                                      ) : item.value != null ? (
                                        <span>
                                          <strong>{String(item.value)}</strong>
                                          {item.date ? ` (${item.date})` : ""}
                                          {item.title || item.canonical_url ? " — " : ""}
                                          {item.canonical_url ? (
                                            <a href={item.canonical_url} target="_blank" rel="noreferrer">
                                              {item.title || item.canonical_url}
                                            </a>
                                          ) : (
                                            item.title
                                          )}
                                        </span>
                                      ) : (
                                        <span>
                                          {item.canonical_url ? (
                                            <a href={item.canonical_url} target="_blank" rel="noreferrer">
                                              {item.title || item.canonical_url}
                                            </a>
                                          ) : (
                                            item.title || item.document_id
                                          )}
                                          {item.status && (
                                            <span className={`ds-badge ${statusTone(item.status)}`} style={{ marginLeft: "var(--space-1)" }}>
                                              {item.status}
                                            </span>
                                          )}
                                          {item.publication_date && (
                                            <span className="ds-field__hint"> · {formatDate(item.publication_date)}</span>
                                          )}
                                          {item.snippet && (
                                            <div className="ds-field__hint" style={{ marginTop: "2px" }}>
                                              {item.snippet}
                                            </div>
                                          )}
                                        </span>
                                      )}
                                    </li>
                                  ))}
                                </ul>
                                {suggestion.reasoning.evidence.length > 25 && (
                                  <p className="ds-field__hint">
                                    +{suggestion.reasoning.evidence.length - 25} more document(s).
                                  </p>
                                )}
                              </div>
                            )}

                            {suggestion.reasoning.caveats.length > 0 && (
                              <div className="ds-alert ds-alert--warning" role="note" style={{ marginBottom: "var(--space-2)" }}>
                                <p className="ds-alert__body" style={{ margin: 0 }}>
                                  <strong>Before you accept</strong>
                                </p>
                                <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                                  {suggestion.reasoning.caveats.map((caveat) => (
                                    <li key={caveat} className="ds-field__hint">{caveat}</li>
                                  ))}
                                </ul>
                              </div>
                            )}
                          </div>
                        )}
                      </>
                    ) : (
                      suggestion.justification && (
                        <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>{suggestion.justification}</p>
                      )
                    )}
                  </article>
                );
              })}
            </div>
          </section>
        ))
      )}
    </div>
  );
}
