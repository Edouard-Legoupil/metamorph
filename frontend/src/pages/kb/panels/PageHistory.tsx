import React, { useEffect, useMemo, useState } from "react";
import { kbGet, kbPost, formatDate } from "../kbApi";
import { changedSectionKeys, diffLines, diffStats, type DiffLine } from "../diff";
import type { KBInstance } from "../WorkspacePage";
import { useFeedback } from "../../../components/Feedback";

/**
 * Card history as a diff.
 *
 * A version counter alone tells a curator that something moved; it does not say
 * what. Selecting a revision here compares it with the revision before it, per
 * section, and shows added and removed lines. Restoring is offered because a
 * history you cannot act on is only a log.
 */

interface Revision {
  id: string;
  version: number;
  change_type: string;
  summary: string | null;
  changed_sections: string[];
  status: string;
  created_by: string;
  created_at: string;
}

interface SectionBody {
  name?: string;
  content?: string;
  mode?: string;
}

interface RevisionDetail extends Revision {
  sections: Record<string, SectionBody>;
}

const CHANGE_LABEL: Record<string, string> = {
  created: "Created",
  section_edited: "Manual edit",
  section_regenerated: "Section regenerated",
  regenerated: "All sections regenerated",
  approved: "Approved",
  suggestion_applied: "Suggestion applied",
  suggestion_reverted: "Suggestion reverted",
  restored: "Restored",
  updated: "Updated",
};

function DiffBlock({ lines }: { lines: DiffLine[] }) {
  const stats = diffStats(lines);
  if (stats.added === 0 && stats.removed === 0) {
    return <p className="ds-field__hint">No textual change in this section.</p>;
  }
  return (
    <div>
      <p className="ds-field__hint" style={{ marginBottom: "var(--space-1)" }}>
        <span style={{ color: "var(--color-success)" }}>+{stats.added}</span>{" "}
        <span style={{ color: "var(--color-danger)" }}>−{stats.removed}</span> lines
      </p>
      <div className="kb-diff">
        {lines.map((line, index) => (
          <div
            key={`${index}-${line.op}`}
            className={`kb-diff__row${
              line.op === "added"
                ? " kb-diff__row--added"
                : line.op === "removed"
                ? " kb-diff__row--removed"
                : ""
            }`}
          >
            <span className="kb-diff__marker" aria-hidden="true">
              {line.op === "added" ? "+" : line.op === "removed" ? "−" : " "}
            </span>
            <span style={{ whiteSpace: "pre-wrap" }}>{line.text}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

export default function PageHistory({
  instance,
  pageId,
  sections,
  version,
  onRestored,
}: {
  instance: KBInstance;
  pageId: string;
  sections: Record<string, SectionBody>;
  version: number;
  onRestored: () => Promise<void>;
}) {
  const feedback = useFeedback();
  const [revisions, setRevisions] = useState<Revision[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState<RevisionDetail | null>(null);
  const [previous, setPrevious] = useState<RevisionDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadList = async () => {
    setLoading(true);
    try {
      const data = await kbGet<{ revisions: Revision[] }>(
        `/instances/${instance.id}/pages/${pageId}/revisions?limit=100`
      );
      setRevisions(data.revisions);
      setError(null);
      if (data.revisions.length && selected === null) {
        // Default to the newest revision that is not the live one, so the first
        // thing shown is a real change rather than "no difference".
        setSelected(data.revisions.length > 1 ? data.revisions[1].version : data.revisions[0].version);
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadList();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instance.id, pageId]);

  useEffect(() => {
    if (selected === null) return;
    (async () => {
      try {
        const data = await kbGet<{ revision: RevisionDetail }>(
          `/instances/${instance.id}/pages/${pageId}/revisions/${selected}`
        );
        setDetail(data.revision);
        const prior = revisions.find((row) => row.version === selected - 1);
        if (prior) {
          const priorData = await kbGet<{ revision: RevisionDetail }>(
            `/instances/${instance.id}/pages/${pageId}/revisions/${prior.version}`
          );
          setPrevious(priorData.revision);
        } else {
          setPrevious(null);
        }
      } catch (err: any) {
        setError(err.message);
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected, pageId, instance.id]);

  const comparison = useMemo(() => {
    if (!detail) return [];
    const before = previous?.sections || {};
    const after = detail.sections || {};
    const keys = Object.keys(after).length ? Object.keys(after) : Object.keys(before);
    const changed = new Set(changedSectionKeys(before, after));
    return keys
      .filter((key) => changed.has(key) || detail.changed_sections.includes(key))
      .map((key) => ({
        key,
        name: after[key]?.name || before[key]?.name || key,
        lines: diffLines(before[key]?.content || "", after[key]?.content || ""),
      }));
  }, [detail, previous]);

  const restore = async (revisionVersion: number) => {
    const ok = await feedback.confirm({
      title: `Restore version ${revisionVersion}?`,
      body: `This creates version ${version + 1}; the current text stays in the history.`,
      confirmLabel: "Restore",
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      await kbPost(`/instances/${instance.id}/pages/${pageId}/revisions/${revisionVersion}/restore`, {});
      setNotice(`Restored version ${revisionVersion} as version ${version + 1}.`);
      setSelected(null);
      await loadList();
      await onRestored();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "8rem" }} />;

  return (
    <div>
      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}
      {notice && (
        <div className="ds-alert ds-alert--success" role="status">
          <i className="fa-solid fa-circle-check" aria-hidden="true" />
          <p className="ds-alert__body">{notice}</p>
        </div>
      )}

      {revisions.length === 0 ? (
        <div className="ds-empty">
          <i className="fa-solid fa-clock-rotate-left" aria-hidden="true" />
          <p>No history yet.</p>
          <p>Revisions are recorded from the next edit or regeneration of this card.</p>
        </div>
      ) : (
        <div>
          {/* A revision strip rather than a side column. The history panel sits
              inside the workspace's content column; a second two-column split
              there left the diff about 168px wide, which is not readable. A
              horizontal strip costs one row and gives the diff the full width. */}
          <div className="kb-rev-strip" role="tablist" aria-label="Card revisions">
            {revisions.map((row) => (
              <button
                key={row.id}
                type="button"
                role="tab"
                className="kb-rev-chip"
                aria-pressed={selected === row.version}
                aria-selected={selected === row.version}
                onClick={() => setSelected(row.version)}
              >
                <span>
                  <strong>v{row.version}</strong>
                  {row.version === version ? " · live" : ""}
                </span>
                <span className="ds-field__hint">{CHANGE_LABEL[row.change_type] || row.change_type}</span>
                <span className="ds-field__hint">{formatDate(row.created_at)}</span>
              </button>
            ))}
          </div>

          {!detail ? (
            <div className="ds-skeleton" style={{ height: "8rem" }} />
          ) : (
            <section className="ds-card" style={{ marginBottom: 0 }}>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between" }}>
                <div>
                  <h3 className="ds-card__title">
                    Version {detail.version} · {CHANGE_LABEL[detail.change_type] || detail.change_type}
                  </h3>
                  <p className="ds-card__description">
                    {formatDate(detail.created_at)} by {detail.created_by}
                    {detail.summary ? ` — ${detail.summary}` : ""}
                  </p>
                </div>
                <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
                  <span className={`ds-badge ${detail.status === "approved" ? "ds-badge--success" : ""}`}>
                    {detail.status}
                  </span>
                  {detail.version !== version && (
                    <button
                      type="button"
                      className="ds-btn ds-btn--secondary ds-btn--sm"
                      disabled={busy}
                      onClick={() => restore(detail.version)}
                    >
                      Restore this version
                    </button>
                  )}
                </div>
              </div>

              <p className="ds-field__hint" style={{ marginTop: "var(--space-2)" }}>
                Compared with {previous ? `version ${previous.version}` : "no earlier version"}.
              </p>

              {comparison.length === 0 ? (
                <p className="ds-field__hint">
                  No section text differs from the previous revision. A status change alone is
                  recorded here without altering content.
                </p>
              ) : (
                comparison.map((section) => (
                  <div key={section.key} style={{ marginTop: "var(--space-3)" }}>
                    <h4 style={{ margin: "0 0 var(--space-1)" }}>{section.name}</h4>
                    <DiffBlock lines={section.lines} />
                  </div>
                ))
              )}
            </section>
          )}
        </div>
      )}
    </div>
  );
}
