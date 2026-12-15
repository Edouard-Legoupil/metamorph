import React, { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { kbGet, kbPost, statusTone, formatDate } from "./kb/kbApi";
import { resolveActiveInstance, type InstanceSummary } from "./kb/activeInstance";
import { useFeedback } from "../components/Feedback";

interface Section {
  name: string;
  content: string;
  word_limit?: number;
  source_document_ids?: string[];
  stale_facts?: string[];
  generated?: boolean;
  edited_by?: string;
  mode?: "narrative" | "evidence" | "gap" | string;
  evidence?: Array<{ n: number; kind: string; text: string; url?: string | null }>;
}

interface Source {
  id: string;
  title: string;
  url: string;
  status: string;
}

interface Page {
  id: string;
  card_code: string | null;
  entity_type: string;
  title: string;
  status: string;
  version: number;
  ontology_version: number;
  user_edited_sections: string[];
  sections: Record<string, Section>;
  sources?: Source[];
  created_at: string;
  updated_at: string | null;
  approved_at: string | null;
  approved_by: string | null;
}

export default function KnowledgeCardDetail() {
  const feedback = useFeedback();
  const { cardId = "" } = useParams();
  const [instance, setInstance] = useState<InstanceSummary | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [regenerating, setRegenerating] = useState(false);
  const [regenStatus, setRegenStatus] = useState<string | null>(null);
  const [regenJobId, setRegenJobId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    (async () => {
      setLoading(true);
      try {
        const active = await resolveActiveInstance();
        setInstance(active);
        if (!active) {
          setError("No knowledge base selected.");
          return;
        }
        const data = await kbGet<Page>(`/instances/${active.id}/pages/${cardId}`);
        setPage(data);
      } catch (err: any) {
        setError(err.message);
      } finally {
        setLoading(false);
      }
    })();
  }, [cardId]);

  /**
   * Regenerate the whole card as a server job and follow it.
   *
   * The request returns a job id immediately; the work happens in the API
   * process, so closing this tab or following a link does not stop it. That was
   * the gap: only per-section regeneration existed here, and the whole-card
   * button on the workspace ran a loop in the browser that died with the page.
   */
  const regenerateCard = async () => {
    if (!page || !instance) return;
    const manual = page.user_edited_sections?.length ?? 0;
    const message = manual
      ? `Regenerate the whole card from current evidence? ${manual} hand-edited section(s) will be kept.`
      : "Regenerate all sections of this card from the current evidence? It runs on the server and takes a minute or two.";
    const ok = await feedback.confirm({
      title: "Regenerate this card?",
      body: message,
      confirmLabel: "Regenerate",
    });
    if (!ok) return;

    setRegenerating(true);
    setRegenStatus("Starting…");
    try {
      const started = await kbPost<{ job_id: string }>(
        `/instances/${instance.id}/pages/${page.id}/regenerate?background=true`,
        { force: false }
      );
      setRegenJobId(started.job_id);
      const deadline = Date.now() + 60 * 60 * 1000;
      for (;;) {
        const { job } = await kbGet<{ job: any }>(
          `/instances/${instance.id}/jobs/${started.job_id}`
        );
        if (job.stage) setRegenStatus(`${job.stage}…`);
        if (job.status === "complete") {
          const detail = job.detail || {};
          setRegenStatus(
            `Regenerated ${detail.sections ?? "all"} section(s)` +
              (detail.skipped_manual_edit ? `, ${detail.skipped_manual_edit} kept as edited` : "") +
              "."
          );
          const fresh = await kbGet<Page>(`/instances/${instance.id}/pages/${page.id}`);
          setPage(fresh);
          break;
        }
        if (job.status === "failed" || job.status === "cancelled") {
          throw new Error(job.error || (job.status === "cancelled" ? "Job cancelled." : "The job failed."));
        }
        if (Date.now() > deadline) {
          setRegenStatus("Still running on the server — reload to see the result.");
          break;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 2500));
      }
    } catch (err: any) {
      setError(err.message);
      setRegenStatus(null);
    } finally {
      setRegenJobId(null);
      setRegenerating(false);
    }
  };

  const killRegenerateJob = async () => {
    if (!instance || !regenJobId) return;
    const ok = await feedback.confirm({
      title: "Kill this card regeneration?",
      body: "It stops at its next checkpoint. Sections already written stay; the section in flight rolls back.",
      confirmLabel: "Kill job",
      danger: true,
    });
    if (!ok) return;
    try {
      await kbPost(`/instances/${instance.id}/jobs/${regenJobId}/cancel`, {
        reason: "Killed from the card page",
      });
      setError(null);
      setRegenStatus("Job killed. It stops at its next checkpoint.");
    } catch (err: any) {
      setError(err.message);
    }
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "12rem" }} />;

  if (error || !page || !instance) {
    return (
      <div className="ds-alert ds-alert--danger">
        <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <div>
          <p className="ds-alert__title">Cannot open this card</p>
          <p className="ds-alert__body">{error || "Card not found in the active knowledge base."}</p>
          <Link to="/cards" className="ds-btn ds-btn--secondary ds-btn--sm" style={{ marginTop: "var(--space-2)" }}>
            Back to knowledge cards
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div>
      <div style={{ marginBottom: "var(--space-3)", display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
        <Link to="/cards" className="ds-btn ds-btn--ghost ds-btn--sm">
          <i className="fa-solid fa-arrow-left" aria-hidden="true" /> All cards
        </Link>
        <Link
          to={`/kb/${instance.id}?tab=wiki&page=${page.id}`}
          className="ds-btn ds-btn--secondary ds-btn--sm"
        >
          Edit in workspace
        </Link>
        <Link
          to={`/kb/${instance.id}?tab=wiki&page=${page.id}&view=history`}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          History
        </Link>
        <Link
          to={`/kb/${instance.id}?tab=wiki&page=${page.id}&view=discussion`}
          className="ds-btn ds-btn--ghost ds-btn--sm"
        >
          Discussion
        </Link>
      </div>

      <div className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between" }}>
          <div>
            <h1 style={{ margin: 0 }}>{page.title}</h1>
            <p className="ds-card__description">
              {page.card_code} · {page.entity_type} · version {page.version} · ontology v{page.ontology_version}
            </p>
            <p className="ds-field__hint" style={{ margin: 0 }}>
              {instance.name}
              {page.approved_at ? ` · approved ${formatDate(page.approved_at)} by ${page.approved_by}` : ""}
            </p>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-1)", alignItems: "flex-end" }}>
            <span className={`ds-badge ${statusTone(page.status)}`}>{page.status}</span>
            {/* Regenerating the whole card, not one section at a time. The server
                runs it as a job, so leaving this page does not interrupt it. */}
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={regenerateCard}
              disabled={regenerating}
            >
              {regenerating ? "Regenerating…" : "Regenerate whole card"}
            </button>
            {regenStatus && (
              <span className="ds-field__hint" style={{ margin: 0, textAlign: "right", maxWidth: "18rem" }}>
                {regenStatus}
              </span>
            )}
            {regenJobId && (
              <button
                type="button"
                className="ds-btn ds-btn--secondary ds-btn--sm"
                onClick={killRegenerateJob}
              >
                Kill job
              </button>
            )}
          </div>
        </div>
      </div>

      {Object.entries(page.sections).map(([key, section]) => (
        <section key={key} className="ds-card">
          <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)" }}>
            <div>
              <h2 style={{ margin: 0, fontSize: "var(--text-h4)" }}>{section.name}</h2>
              <p className="ds-field__hint" style={{ margin: 0 }}>
                {section.mode ? `${section.mode === "narrative" ? "summarised" : section.mode === "gap" ? "coverage gap" : "facts only"} · ` : ""}
                {section.content ? `${section.content.split(/\s+/).filter(Boolean).length} words · ` : ""}
                {(section.source_document_ids || []).length} source(s)
                {page.user_edited_sections.includes(key) ? " · manually edited" : ""}
                {section.edited_by ? ` · ${section.edited_by}` : ""}
              </p>
            </div>
          </div>
          <div className="kb-prose" style={{ marginTop: "var(--space-2)" }}>
            {section.content}
          </div>
          {section.stale_facts && section.stale_facts.length > 0 && (
            <p className="ds-field__hint" style={{ color: "var(--color-warning)" }}>
              Stale facts: {section.stale_facts.join(", ")}
            </p>
          )}
          {section.evidence && section.evidence.length > 0 && (
            <details style={{ marginTop: "var(--space-2)" }}>
              <summary style={{ cursor: "pointer", fontWeight: 600 }}>
                Evidence behind this section ({section.evidence.length})
              </summary>
              <ol style={{ paddingLeft: "1.4rem", marginTop: "var(--space-1)" }}>
                {section.evidence.map((item) => (
                  <li key={item.n} style={{ marginBottom: "var(--space-1)" }}>
                    <span className="ds-badge" style={{ marginRight: "var(--space-1)" }}>{item.kind}</span>
                    <span style={{ color: "var(--color-text-secondary)" }}>{item.text}</span>
                  </li>
                ))}
              </ol>
            </details>
          )}
        </section>
      ))}

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Provenance</h2>
          <p className="ds-card__description">Registry documents behind the statements above.</p>
        </div>
        {(page.sources || []).length === 0 ? (
          <p className="ds-field__hint">No registered sources linked to this card.</p>
        ) : (
          <ul style={{ margin: 0, paddingLeft: "1.2rem" }}>
            {(page.sources || []).map((source) => (
              <li key={source.id}>
                <a href={source.url} target="_blank" rel="noreferrer">{source.title}</a>{" "}
                <span className={`ds-badge ${statusTone(source.status)}`}>{source.status}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
