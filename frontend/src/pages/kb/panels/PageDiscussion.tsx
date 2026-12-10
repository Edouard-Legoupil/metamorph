import React, { useEffect, useMemo, useState } from "react";
import { kbGet, kbPatch, kbPost, formatDate } from "../kbApi";
import type { KBInstance } from "../WorkspacePage";

/**
 * Card discussion and issue disambiguation.
 *
 * Questions about a card belong next to it: "this figure is from the 2024 or the
 * 2025 evaluation?", "Kakuma is 285,000 in one source and 310,000 in another —
 * which do we use?". Each note can be anchored to a section, carries a kind
 * (note / issue / decision), and is closed rather than deleted, so the reasoning
 * behind a choice survives.
 */

interface Comment {
  id: string;
  page_id: string;
  section_key: string | null;
  body: string;
  kind: "note" | "issue" | "decision" | string;
  resolved: boolean;
  resolved_at: string | null;
  resolved_by: string | null;
  created_by: string;
  created_at: string;
}

const KIND_TONE: Record<string, string> = {
  note: "",
  issue: "ds-badge--warning",
  decision: "ds-badge--info",
};

export default function PageDiscussion({
  instance,
  pageId,
  sections,
  focusSectionKey,
  onFocusSection,
  onChanged,
}: {
  instance: KBInstance;
  pageId: string;
  sections: Record<string, { name?: string }>;
  focusSectionKey?: string | null;
  onFocusSection?: (key: string | null) => void;
  onChanged: () => Promise<void>;
}) {
  const [comments, setComments] = useState<Comment[]>([]);
  const [body, setBody] = useState("");
  const [kind, setKind] = useState<"note" | "issue" | "decision">("note");
  const [sectionKey, setSectionKey] = useState<string>(focusSectionKey || "");
  const [showResolved, setShowResolved] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = async () => {
    setLoading(true);
    try {
      const data = await kbGet<{ comments: Comment[] }>(
        `/instances/${instance.id}/pages/${pageId}/comments`
      );
      setComments(data.comments);
      setError(null);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instance.id, pageId]);

  useEffect(() => {
    if (focusSectionKey !== undefined && focusSectionKey !== null) setSectionKey(focusSectionKey);
  }, [focusSectionKey]);

  const visible = useMemo(
    () => comments.filter((comment) => showResolved || !comment.resolved),
    [comments, showResolved]
  );

  const openIssues = useMemo(
    () => comments.filter((comment) => comment.kind === "issue" && !comment.resolved).length,
    [comments]
  );

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!body.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await kbPost(`/instances/${instance.id}/pages/${pageId}/comments`, {
        body,
        kind,
        section_key: sectionKey || null,
      });
      setBody("");
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const setResolved = async (comment: Comment, resolved: boolean) => {
    setBusy(true);
    try {
      await kbPatch(
        `/instances/${instance.id}/pages/${pageId}/comments/${comment.id}`,
        { resolved }
      );
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      <form className="ds-card" onSubmit={submit}>
        <div className="ds-card__header">
          <h3 className="ds-card__title">Add a note</h3>
          <p className="ds-card__description">
            Anchor a question or a conflict to the section it concerns. A “decision” records how a
            disagreement was settled.
          </p>
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(12rem, 1fr))", gap: "var(--space-2)" }}>
          <div className="ds-field">
            <label htmlFor="comment-kind">Kind</label>
            <select
              id="comment-kind"
              value={kind}
              onChange={(event) => setKind(event.target.value as typeof kind)}
            >
              <option value="note">Note</option>
              <option value="issue">Issue / conflict</option>
              <option value="decision">Decision</option>
            </select>
          </div>
          <div className="ds-field">
            <label htmlFor="comment-section">Section</label>
            <select
              id="comment-section"
              value={sectionKey}
              onChange={(event) => {
                setSectionKey(event.target.value);
                onFocusSection?.(event.target.value || null);
              }}
            >
              <option value="">Whole card</option>
              {Object.entries(sections).map(([key, section]) => (
                <option key={key} value={key}>
                  {section.name || key}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className="ds-field">
          <label htmlFor="comment-body">Comment</label>
          <textarea
            id="comment-body"
            rows={3}
            value={body}
            onChange={(event) => setBody(event.target.value)}
            placeholder="e.g. Kakuma is 285,000 in the 2025 overview and 310,000 in the population statistics — which is authoritative?"
          />
        </div>
        <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy}>
          {busy ? "Saving…" : "Add note"}
        </button>
      </form>

      <section className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between", alignItems: "flex-start" }}>
          <div>
            <h3 className="ds-card__title">Discussion</h3>
            <p className="ds-card__description">
              {comments.length} note(s)
              {openIssues ? ` · ${openIssues} open issue(s)` : ""}
            </p>
          </div>
          <label className="ds-field__hint" style={{ display: "inline-flex", gap: "var(--space-1)", alignItems: "center" }}>
            <input
              type="checkbox"
              checked={showResolved}
              onChange={(event) => setShowResolved(event.target.checked)}
            />
            Show resolved
          </label>
        </div>

        {loading ? (
          <div className="ds-skeleton" style={{ height: "6rem" }} />
        ) : visible.length === 0 ? (
          <p className="ds-field__hint">No notes yet.</p>
        ) : (
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {visible.map((comment) => (
              <li
                key={comment.id}
                style={{
                  borderTop: "var(--border-width) solid var(--color-border)",
                  padding: "var(--space-2) 0",
                  opacity: comment.resolved ? 0.65 : 1,
                }}
              >
                <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", alignItems: "center" }}>
                  <span className={`ds-badge ${KIND_TONE[comment.kind] || ""}`}>{comment.kind}</span>
                  {comment.section_key && (
                    <button
                      type="button"
                      className="ds-btn ds-btn--ghost ds-btn--sm"
                      onClick={() => onFocusSection?.(comment.section_key)}
                      title="Jump to this section"
                    >
                      <i className="fa-solid fa-location-crosshairs" aria-hidden="true" />{" "}
                      {sections[comment.section_key]?.name || comment.section_key}
                    </button>
                  )}
                  {comment.resolved && <span className="ds-badge ds-badge--success">resolved</span>}
                  <span className="ds-field__hint" style={{ marginLeft: "auto" }}>
                    {comment.created_by} · {formatDate(comment.created_at)}
                  </span>
                </div>
                <p style={{ margin: "var(--space-1) 0", whiteSpace: "pre-wrap" }}>{comment.body}</p>
                <button
                  type="button"
                  className="ds-btn ds-btn--ghost ds-btn--sm"
                  disabled={busy}
                  onClick={() => setResolved(comment, !comment.resolved)}
                >
                  {comment.resolved ? "Reopen" : "Mark resolved"}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
