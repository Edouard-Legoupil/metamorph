import React, { useState } from "react";
import { kbPost } from "../kbApi";
import type { KBInstance } from "../WorkspacePage";

/**
 * A second opinion on a draft ontology or card template.
 *
 * Authoring a vocabulary is where a knowledge base is easiest to ruin: a type the
 * corpus will never mention stays empty forever, a section with no brief produces
 * prose about nothing, a field the ontology does not declare can never be filled.
 * Someone reviewing their own design does not see those, because they know what
 * they meant — so this asks.
 *
 * Two halves are shown differently on purpose. **Checks** are mechanical and
 * factual (a relationship pointing at a type that does not exist); they are
 * rendered as a list of problems. **Commentary** is a model's opinion and says so.
 * When no model answered, the panel says that rather than showing an empty review
 * that would read as approval.
 */

interface Finding {
  severity: "error" | "warning" | "suggestion";
  code: string;
  where: string | null;
  message: string;
  fix: string | null;
}

interface Review {
  kind: string;
  status: string;
  findings: Finding[];
  commentary: {
    verdict: string;
    strengths: string[];
    risks: string[];
    suggestions: string[];
    model: string;
    is_opinion: boolean;
  } | null;
  model_note: string | null;
  counts: { error: number; warning: number; suggestion: number };
}

const SEVERITY_TONE: Record<Finding["severity"], string> = {
  error: "ds-badge--danger",
  warning: "ds-badge--warning",
  suggestion: "ds-badge",
};

export default function DesignAssistantPanel({
  instance,
  kind,
  document,
  disabled,
}: {
  instance: KBInstance;
  kind: "ontology" | "template";
  /** The draft being written — not the saved version. Advice after a save arrives
   *  after the decision. */
  document: any;
  disabled?: boolean;
}) {
  const [review, setReview] = useState<Review | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const ask = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await kbPost<Review>(`/instances/${instance.id}/assistant/review`, {
        kind,
        document,
      });
      setReview(result);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="ds-card" aria-labelledby={`assistant-${kind}`}>
      <div className="ds-card__header">
        <h2 className="ds-card__title" id={`assistant-${kind}`}>
          <i className="fa-solid fa-comments" aria-hidden="true" /> Ask for a review
        </h2>
        <p className="ds-card__description">
          Checks the draft for problems that are wrong regardless of opinion, then — if a model
          is reachable — offers a reading of the design. Nothing is changed for you.
        </p>
      </div>

      <button
        type="button"
        className="ds-btn ds-btn--secondary ds-btn--sm"
        onClick={ask}
        disabled={busy || disabled}
      >
        {busy ? "Reviewing…" : review ? "Review again" : "Review this draft"}
      </button>

      {error && (
        <p className="ds-field__hint" role="alert" style={{ color: "var(--color-danger)" }}>
          {error}
        </p>
      )}

      {review && (
        <div style={{ marginTop: "var(--space-3)" }}>
          <p className="ds-field__hint" style={{ marginTop: 0 }}>
            {review.counts.error} error(s) · {review.counts.warning} warning(s) ·{" "}
            {review.counts.suggestion} suggestion(s)
            {review.status === "blocking" && (
              <>
                {" "}
                · <span className="ds-badge ds-badge--danger">fix the errors before publishing</span>
              </>
            )}
          </p>

          {review.findings.length === 0 ? (
            <p className="ds-field__hint">No structural problems found.</p>
          ) : (
            <ul style={{ listStyle: "none", padding: 0, margin: 0 }}>
              {review.findings.map((finding, index) => (
                <li key={`${finding.code}-${index}`} style={{ marginBottom: "var(--space-2)" }}>
                  <span className={`ds-badge ${SEVERITY_TONE[finding.severity]}`}>
                    {finding.severity}
                  </span>{" "}
                  {finding.where && <strong>{finding.where}: </strong>}
                  {finding.message}
                  {finding.fix && (
                    <div className="ds-field__hint" style={{ marginTop: "2px" }}>
                      {finding.fix}
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}

          {review.commentary ? (
            <div
              style={{
                marginTop: "var(--space-3)",
                paddingTop: "var(--space-3)",
                borderTop: "var(--border-width) solid var(--color-border)",
              }}
            >
              <p className="ds-field__hint" style={{ marginTop: 0 }}>
                <span className="ds-badge">opinion</span> from <code>{review.commentary.model}</code> ·{" "}
                <strong>{review.commentary.verdict}</strong>
              </p>
              {review.commentary.strengths.length > 0 && (
                <p style={{ marginBottom: "var(--space-2)" }}>
                  <strong>Holds up:</strong> {review.commentary.strengths.join(" · ")}
                </p>
              )}
              {review.commentary.risks.length > 0 && (
                <div style={{ marginBottom: "var(--space-2)" }}>
                  <strong>Risks</strong>
                  <ul>
                    {review.commentary.risks.map((risk, index) => (
                      <li key={index}>{risk}</li>
                    ))}
                  </ul>
                </div>
              )}
              {review.commentary.suggestions.length > 0 && (
                <div>
                  <strong>Suggested changes</strong>
                  <ul>
                    {review.commentary.suggestions.map((suggestion, index) => (
                      <li key={index}>{suggestion}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          ) : (
            review.model_note && (
              <p className="ds-field__hint" style={{ marginTop: "var(--space-2)" }}>
                <i className="fa-solid fa-circle-info" aria-hidden="true" /> {review.model_note}
              </p>
            )
          )}
        </div>
      )}
    </section>
  );
}
