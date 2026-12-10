import React, { useEffect, useMemo, useState } from "react";
import { kbGet, kbPost, statusTone, formatDate } from "../kbApi";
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
}

const TYPES = ["new_card", "card_update", "entity_merge", "ontology_refinement", "contradiction"];
const STATUSES = ["pending", "applied", "auto_accepted", "dismissed", "reverted"];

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
  const [statusFilter, setStatusFilter] = useState("pending");
  const [typeFilter, setTypeFilter] = useState("all");
  const [chosen, setChosen] = useState<Record<string, string>>({});

  const load = async () => {
    setLoading(true);
    try {
      const data = await kbGet<{ suggestions: Suggestion[]; grouped: Record<string, Suggestion[]> }>(
        `/instances/${instance.id}/suggestions`
      );
      setSuggestions(data.suggestions);
      setGrouped(data.grouped);
      setError(null);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, [instance.id]);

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
    run(async () => {
      const result = await kbPost<any>(
        `/instances/${instance.id}/suggestions/${suggestion.id}/accept`,
        body
      );
      const pageId = result?.suggestion?.payload?.page_id;
      if (isNewCard && pageId) {
        await summariseNewCard(pageId, suggestion.title);
      }
      return result;
    }, "Suggestion accepted.");
  };

  const dismiss = (suggestion: Suggestion) => {
    const reason = window.prompt("Reason for dismissal (recorded with the suggestion and not re-proposed for the same evidence):");
    if (reason === null) return;
    run(
      () => kbPost(`/instances/${instance.id}/suggestions/${suggestion.id}/dismiss`, { reason }),
      "Suggestion dismissed."
    );
  };

  const revert = (suggestion: Suggestion) => {
    if (!window.confirm("Revert this applied suggestion? The card change, merge, or ontology patch will be undone and the action logged.")) return;
    run(
      () => kbPost(`/instances/${instance.id}/suggestions/${suggestion.id}/revert`, { reason: "Reverted from the review queue" }),
      "Suggestion reverted."
    );
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

  const pendingCount = suggestions.filter((s) => s.status === "pending").length;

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
              Scan for suggestions
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--brand ds-btn--sm"
              disabled={busy}
              onClick={() => run(() => kbPost(`/instances/${instance.id}/suggestions/auto-accept`), "Auto-accept pass complete.")}
            >
              Apply auto-accept
            </button>
          </div>
        </div>

        <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginTop: "var(--space-3)" }}>
          <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} aria-label="Filter by status">
            <option value="all">All statuses</option>
            {STATUSES.map((s) => <option key={s} value={s}>{s.replace("_", " ")}</option>)}
          </select>
          <select value={typeFilter} onChange={(e) => setTypeFilter(e.target.value)} aria-label="Filter by type">
            <option value="all">All types</option>
            {TYPES.map((t) => <option key={t} value={t}>{t.replace("_", " ")}</option>)}
          </select>
        </div>
      </div>

      {filtered.length === 0 ? (
        <div className="ds-empty">
          <i className="fa-solid fa-inbox" aria-hidden="true" />
          <p>No suggestions match this filter.</p>
          <p>Run a scan after ingesting a document, or clear the filters.</p>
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
                return (
                  <article key={suggestion.id} style={{ border: "var(--border-width) solid var(--color-border)", padding: "var(--space-3)" }}>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between" }}>
                      <div style={{ flex: "1 1 20rem" }}>
                        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginBottom: "var(--space-1)" }}>
                          <span className="ds-badge ds-badge--info">{suggestion.suggestion_type.replace("_", " ")}</span>
                          <span className={`ds-badge ${confidenceTone(suggestion.confidence)}`}>
                            confidence {suggestion.confidence.toFixed(2)}
                          </span>
                          <span className={`ds-badge ${statusTone(suggestion.status)}`}>{suggestion.status.replace("_", " ")}</span>
                          {suggestion.auto_accepted && <span className="ds-badge">auto-accepted · reversible</span>}
                        </div>
                        <h4 style={{ margin: "0 0 var(--space-1)" }}>{suggestion.title}</h4>
                        {suggestion.summary && <p style={{ margin: "0 0 var(--space-1)", color: "var(--color-text-secondary)" }}>{suggestion.summary}</p>}
                        {suggestion.justification && <p className="ds-field__hint" style={{ margin: 0 }}>{suggestion.justification}</p>}
                        {suggestion.evidence?.length > 0 && (
                          <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                            Evidence: {suggestion.evidence.length} source(s)
                          </p>
                        )}
                        {suggestion.suggestion_type === "ontology_refinement" && suggestion.payload?.patch && (
                          <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                            Patch: {suggestion.payload.patch.op} {suggestion.payload.patch.name}
                            {suggestion.payload.patch.entity_type ? ` on ${suggestion.payload.patch.entity_type}` : ""}
                          </p>
                        )}
                        {suggestion.suggestion_type === "entity_merge" && (
                          <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                            Merge “{suggestion.payload?.source_name}” into “{suggestion.payload?.target_name}”.
                          </p>
                        )}
                        {suggestion.resolution_reason && (
                          <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>Resolution: {suggestion.resolution_reason}</p>
                        )}
                      </div>
                      <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-1)", minWidth: "12rem" }}>
                        {suggestion.status === "pending" && (
                          <>
                            {suggestion.suggestion_type === "contradiction" && options.length > 0 && (
                              <label className="ds-field__hint" style={{ display: "block" }}>
                                Keep
                                <select
                                  value={chosen[suggestion.id] || options[0]}
                                  onChange={(e) => setChosen({ ...chosen, [suggestion.id]: e.target.value })}
                                  style={{ display: "block", width: "100%" }}
                                >
                                  {options.map((option: string) => <option key={option} value={option}>{option}</option>)}
                                </select>
                              </label>
                            )}
                            <button type="button" className="ds-btn ds-btn--primary ds-btn--sm" onClick={() => accept(suggestion)} disabled={busy}>
                              Accept
                            </button>
                            <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => dismiss(suggestion)} disabled={busy}>
                              Dismiss with reason
                            </button>
                          </>
                        )}
                        {canRevert && (
                          <button type="button" className="ds-btn ds-btn--danger ds-btn--sm" onClick={() => revert(suggestion)} disabled={busy}>
                            Revert
                          </button>
                        )}
                        <span className="ds-field__hint">Created {formatDate(suggestion.created_at)}</span>
                      </div>
                    </div>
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
