import React, { useEffect, useMemo, useRef, useState } from "react";
import { kbDelete, kbGet, kbPatch, kbPost, statusTone, formatDate } from "../kbApi";
import PageHistory from "./PageHistory";
import PageDiscussion from "./PageDiscussion";
import CardGraphNodes, { type CardGraphNode } from "./CardGraphNodes";
import SectionLinksEditor, { type ResolvedSectionLink } from "./SectionLinksEditor";
import type { KBInstance } from "../WorkspacePage";
import { useFeedback } from "../../../components/Feedback";

interface EvidenceItem {
  n: number;
  kind: "fact" | "passage";
  text: string;
  document_id?: string | null;
  title?: string | null;
  url?: string | null;
}

interface PageSection {
  name: string;
  content: string;
  word_limit?: number;
  source_document_ids?: string[];
  stale_facts?: string[];
  generated?: boolean;
  edited_by?: string;
  /** narrative = generated prose; evidence = deterministic fallback; gap = no evidence. */
  mode?: "narrative" | "evidence" | "gap" | string;
  citations?: string[];
  // Explicit bindings to graph nodes/properties, resolved with display names.
  links?: ResolvedSectionLink[];
  evidence?: EvidenceItem[];
  generated_at?: string | null;
  narrative_error?: string | null;
  grounding?: { dropped_count?: number; dropped?: Array<{ reason: string; text: string; numbers?: string }> };
}

interface Page {
  id: string;
  entity_id: string | null;
  // Additional graph nodes the card is built on, beyond the primary entity_id.
  linked_entity_ids?: string[];
  graph_nodes?: CardGraphNode[];
  primary_node?: { id: string; name: string; entity_type: string } | null;
  template_id: string | null;
  card_code: string | null;
  entity_type: string;
  title: string;
  status: string;
  sections: Record<string, PageSection>;
  user_edited_sections: string[];
  source_document_ids: string[];
  confidence: number | null;
  ontology_version: number;
  version: number;
  created_at: string;
  updated_at: string | null;
  approved_at: string | null;
  approved_by: string | null;
  sources?: Array<{ id: string; title: string; url: string; status: string }>;
}

interface GraphEntity {
  id: string;
  name: string;
  entity_type: string;
  properties: Record<string, any>;
  provenance: Record<string, any>;
}

interface GraphRelationship {
  id: string;
  subject_id: string;
  predicate: string;
  object_id: string;
}

const MODE_LABEL: Record<string, { text: string; tone: string; title: string }> = {
  narrative: {
    text: "narrative",
    tone: "ds-badge--success",
    title: "Generated prose, grounded in the cited evidence.",
  },
  evidence: {
    text: "facts only",
    tone: "ds-badge--warning",
    title:
      "No summary was generated for this section: the model was unavailable or returned too little text. What you see is the extracted facts.",
  },
  gap: {
    text: "coverage gap",
    tone: "ds-badge--danger",
    title: "No indexed evidence supports this section yet.",
  },
};

function SectionMode({ section }: { section: PageSection }) {
  if (!section.mode) return null;
  const meta = MODE_LABEL[section.mode] ?? { text: section.mode, tone: "", title: "" };
  return (
    <span className={`ds-badge ${meta.tone}`} title={meta.title}>
      {meta.text}
    </span>
  );
}

export default function WikiPanel({
  instance,
  onChanged,
  focusPageId = null,
  focusSectionKey = null,
  focusView = null,
  onFocus,
}: {
  instance: KBInstance;
  onChanged: () => Promise<void>;
  /** Card to open, from the URL. Makes a card addressable from elsewhere. */
  focusPageId?: string | null;
  /** Section to scroll to and highlight inside that card. */
  focusSectionKey?: string | null;
  /** Card view to open: content, history or discussion. */
  focusView?: string | null;
  onFocus?: (pageId: string | null, sectionKey?: string | null) => void;
}) {
  const feedback = useFeedback();
  const [pages, setPages] = useState<Page[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(focusPageId);
  const [page, setPage] = useState<Page | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [regenerating, setRegenerating] = useState<string | null>(null);
  const [regenerateReport, setRegenerateReport] = useState<string | null>(null);
  const [regenerateJobId, setRegenerateJobId] = useState<string | null>(null);
  // Which cards predate the evidence they are built on. Computed server-side from
  // "documents informing this entity ⊄ documents this card cites", not guessed.
  const [staleness, setStaleness] = useState<{
    stale: number;
    refreshable: number;
    needs_review: number;
  } | null>(null);
  const [search, setSearch] = useState("");
  const [view, setView] = useState<"cards" | "graph">("cards");
  const [flatList, setFlatList] = useState(false);
  const [editing, setEditing] = useState<{ key: string; content: string } | null>(null);
  const [pageTab, setPageTab] = useState<"content" | "history" | "discussion">(
    focusView === "history" || focusView === "discussion" ? focusView : "content"
  );
  const [highlight, setHighlight] = useState<string | null>(focusSectionKey);
  // Bulk selection. A corpus that produced the wrong cards produces dozens of
  // them, and deleting one at a time is not a workflow.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [deleting, setDeleting] = useState(false);
  const [regeneratingEveryCard, setRegeneratingEveryCard] = useState(false);
  const sectionRefs = useRef<Record<string, HTMLElement | null>>({});
  const cardRef = useRef<HTMLDivElement | null>(null);
  // The card list is a navigator; hiding it gives the card the full column.
  const [listOpen, setListOpen] = useState<boolean>(() => {
    if (typeof window === "undefined") return true;
    return localStorage.getItem("metamorph_kb_list") !== "closed";
  });

  useEffect(() => {
    if (typeof window !== "undefined") localStorage.setItem("metamorph_kb_list", listOpen ? "open" : "closed");
  }, [listOpen]);

  // Below ~1200px the workspace shell cannot hold three panes at a readable
  // measure (measured: 48 characters at 1024px). The card list becomes a
  // selector in that range rather than silently squeezing the text.
  const [wideEnough, setWideEnough] = useState<boolean>(
    () => (typeof window === "undefined" ? true : window.innerWidth >= 1200)
  );
  useEffect(() => {
    const onResize = () => setWideEnough(window.innerWidth >= 1200);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  const showListPane = wideEnough && listOpen;
  const [graph, setGraph] = useState<{ entities: GraphEntity[]; relationships: GraphRelationship[] } | null>(null);

  const load = async (options?: { silent?: boolean }) => {
    // ``silent`` keeps the current card on screen while counts refresh. The
    // skeleton that a normal load shows is what made a section regeneration look
    // like a full page reload.
    if (!options?.silent) setLoading(true);
    try {
      const data = await kbGet<{ pages: Page[] }>(`/instances/${instance.id}/pages`);
      setPages(data.pages);
      // Counts only: enough to show a banner and offer the refresh, without
      // walking every card's evidence on each render.
      kbGet<{ stale: number; refreshable: number; needs_review: number }>(
        `/instances/${instance.id}/cards/staleness`
      )
        .then((info) =>
          setStaleness({
            stale: info.stale ?? 0,
            refreshable: info.refreshable ?? 0,
            needs_review: info.needs_review ?? 0,
          })
        )
        .catch(() => setStaleness(null));
      // Follow the URL when it names a card; otherwise keep the current choice,
      // then the first card.
      const preferred =
        (focusPageId && data.pages.find((row) => row.id === focusPageId)?.id) ||
        (selectedId && data.pages.find((row) => row.id === selectedId)?.id) ||
        data.pages[0]?.id ||
        null;
      if (preferred && preferred !== selectedId) setSelectedId(preferred);
      setError(null);
    } catch (err: any) {
      if (!options?.silent) setError(err.message);
    } finally {
      if (!options?.silent) setLoading(false);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instance.id]);

  // The URL names a card: follow it, including when it changes without a remount
  // (back button, or a link from another card's detail page).
  useEffect(() => {
    if (focusPageId && focusPageId !== selectedId) {
      setSelectedId(focusPageId);
    }
    if (focusView === "history" || focusView === "discussion") setPageTab(focusView);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focusPageId, focusView]);

  useEffect(() => {
    if (!selectedId) {
      setPage(null);
      return;
    }
    (async () => {
      try {
        const data = await kbGet<Page>(`/instances/${instance.id}/pages/${selectedId}`);
        setPage(data);
        setEditing(null);
        // A deep link that names a card view keeps it; otherwise start on content.
        if (focusView !== "history" && focusView !== "discussion") setPageTab("content");
      } catch (err: any) {
        setError(err.message);
      }
    })();
  }, [selectedId, instance.id]);

  // Scroll to a section named in the URL, once the card has rendered. Runs after
  // the content is in the DOM; a timeout of 0 is enough because React has already
  // committed, and it avoids depending on layout timings.
  useEffect(() => {
    if (!focusSectionKey || !page || page.id !== selectedId) return;
    const node = sectionRefs.current[focusSectionKey];
    if (!node) return;
    const timer = window.setTimeout(() => {
      node.scrollIntoView({ behavior: "smooth", block: "start" });
      setHighlight(focusSectionKey);
    }, 50);
    return () => window.clearTimeout(timer);
  }, [focusSectionKey, page, selectedId]);

  // A deep link that names only the card should still bring the card into view —
  // on a narrow screen the card list sits above it, so "open card X" otherwise
  // lands on the list.
  useEffect(() => {
    if (!focusPageId || focusSectionKey) return;
    if (!page || page.id !== selectedId) return;
    const timer = window.setTimeout(() => {
      cardRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 60);
    return () => window.clearTimeout(timer);
  }, [focusPageId, focusSectionKey, page, selectedId]);

  // Drop the highlight after a moment so the section is marked, not recoloured
  // permanently.
  useEffect(() => {
    if (!highlight) return;
    const timer = window.setTimeout(() => setHighlight(null), 4000);
    return () => window.clearTimeout(timer);
  }, [highlight]);

  useEffect(() => {
    if (view !== "graph" || graph) return;
    (async () => {
      try {
        const data = await kbGet<{ entities: GraphEntity[]; relationships: GraphRelationship[] }>(
          `/instances/${instance.id}/graph?limit=300`
        );
        setGraph(data);
      } catch (err: any) {
        setError(err.message);
      }
    })();
  }, [view, graph, instance.id]);

  const filteredPages = useMemo(
    () => pages.filter((p) => !search || p.title.toLowerCase().includes(search.toLowerCase())),
    [pages, search]
  );

  const groups = useMemo(() => {
    const out: Record<string, Page[]> = {};
    filteredPages.forEach((p) => {
      out[p.entity_type] = out[p.entity_type] || [];
      out[p.entity_type].push(p);
    });
    return out;
  }, [filteredPages]);

  const saveSection = async (key: string) => {
    if (!page || !editing) return;
    setBusy(true);
    setError(null);
    try {
      await kbPatch(`/instances/${instance.id}/pages/${page.id}`, { section_key: key, content: editing.content });
      const data = await kbGet<Page>(`/instances/${instance.id}/pages/${page.id}`);
      setPage(data);
      setEditing(null);
      setNotice("Manual edit saved. This section is now protected from later automatic updates.");
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const reloadPage = async () => {
    if (!page) return;
    const data = await kbGet<Page>(`/instances/${instance.id}/pages/${page.id}`);
    setPage(data);
    await load({ silent: true });
    await onChanged();
  };

  // Apply a page payload returned by a link/graph-node mutation: the server
  // resolved links and nodes, so replace state without a second round-trip.
  const applyPageUpdate = async (next: Page, message?: string) => {
    setPage(next);
    if (message) setNotice(message);
    await load({ silent: true });
    await onChanged();
  };

  const regenerateSection = async (key: string) => {
    if (!page) return;
    const section = page.sections[key];
    const isManual = page.user_edited_sections?.includes(key);
    if (isManual) {
      const ok = await feedback.confirm({
        title: `Regenerate “${section.name}”?`,
        body: "This section was edited by hand. Regenerating replaces that text with a summary built from the current evidence.",
        confirmLabel: "Regenerate",
      });
      if (!ok) return;
    }
    // Hold the reader's place. Replacing the panel with a skeleton and resetting
    // scroll was what made regeneration feel like a page reload; the section is
    // updated in state from the response and scrolled back into view instead.
    const scrollY = window.scrollY;
    setRegenerating(key);
    setError(null);
    setNotice(null);
    try {
      const result = await kbPost<{ page: Page; section: PageSection }>(
        `/instances/${instance.id}/pages/${page.id}/sections/${key}/regenerate`,
        { force: Boolean(isManual) }
      );
      if (result?.page) {
        setPage(result.page);
      } else {
        const refreshed = await kbGet<Page>(`/instances/${instance.id}/pages/${page.id}`);
        setPage(refreshed);
      }
      setHighlight(key);
      onFocus?.(page.id, key);
      const mode = result?.section?.mode;
      setNotice(
        mode === "narrative"
          ? `“${section.name}” rewritten from evidence.`
          : mode === "gap"
          ? `“${section.name}” has no evidence for this section yet.`
          : `“${section.name}” could not be summarised; showing extracted facts.`
      );
      await load({ silent: true });
      await onChanged();
      window.requestAnimationFrame(() => {
        window.scrollTo({ top: scrollY });
        sectionRefs.current[key]?.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRegenerating(null);
    }
  };

  /**
   * Rewrite the whole card, as one job.
   *
   * This used to be a loop of one request per section, run in the browser. That
   * worked until the curator changed page: the loop lived in a component that no
   * longer existed, so a card half-regenerated itself and stopped with nothing
   * said. The server now does the whole card in one job, reports each section as
   * it finishes, and finishes whether or not a tab is open.
   */
  const killRegenerateJob = async () => {
    if (!regenerateJobId) return;
    const ok = await feedback.confirm({
      title: "Kill this regeneration job?",
      body: "It stops at its next checkpoint. Sections already written stay; the section in flight rolls back.",
      confirmLabel: "Kill job",
      danger: true,
    });
    if (!ok) return;
    setError(null);
    setNotice(null);
    try {
      await kbPost(`/instances/${instance.id}/jobs/${regenerateJobId}/cancel`, {
        reason: "Killed from the cards panel",
      });
      setNotice("Job killed. It stops at its next checkpoint.");
    } catch (err: any) {
      setError(err.message);
    }
  };

  const regenerateAll = async () => {
    if (!page) return;
    const keys = Object.keys(page.sections);
    const manual = page.user_edited_sections?.length ?? 0;
    const ok = await feedback.confirm({
      title: manual ? "Regenerate the whole card?" : `Regenerate all ${keys.length} sections?`,
      body: manual
        ? `${manual} hand-edited section(s) will be kept as they are.`
        : "This runs on the server and takes a minute or two; you can leave this page.",
      confirmLabel: "Regenerate",
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    setRegenerateReport("Starting…");

    try {
      const started = await kbPost<{ job_id: string }>(
        `/instances/${instance.id}/pages/${page.id}/regenerate?background=true`,
        { force: false }
      );
      setRegenerateJobId(started.job_id);
      const deadline = Date.now() + 60 * 60 * 1000;
      for (;;) {
        const { job } = await kbGet<{ job: any }>(
          `/instances/${instance.id}/jobs/${started.job_id}`
        );
        if (job.stage) setRegenerateReport(`${job.stage}…`);
        if (job.status === "complete") {
          const detail = job.detail || {};
          const skipped = detail.skipped_manual_edit ?? 0;
          setRegenerateReport(
            `Card regenerated — ${detail.sections ?? keys.length} section(s)` +
              (skipped ? `, ${skipped} kept as hand-edited` : "") +
              ". It runs on the server, so leaving this page does not stop it."
          );
          break;
        }
        if (job.status === "failed" || job.status === "cancelled") {
          throw new Error(job.error || (job.status === "cancelled" ? "Job cancelled." : "The job failed."));
        }
        if (Date.now() > deadline) {
          throw new Error(
            "Still running on the server. Leaving this page will not stop it — come back to see the result."
          );
        }
        await new Promise((resolve) => window.setTimeout(resolve, 2500));
      }
      await reloadPage();
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRegenerateJobId(null);
      setBusy(false);
    }
  };

  /**
   * Regenerate every draft card whose evidence has changed, as one job.
   *
   * The per-card button fixes one card; this fixes the set, which is the state a
   * curator is in after ingesting a batch: dozens of cards, all now incomplete in
   * the same way.
   */
  const refreshAllCards = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    setRegenerateReport("Starting…");
    try {
      const started = await kbPost<{ job_id: string }>(
        `/instances/${instance.id}/cards/refresh?background=true`
      );
      setRegenerateJobId(started.job_id);
      const deadline = Date.now() + 2 * 60 * 60 * 1000;
      for (;;) {
        const { job } = await kbGet<{ job: any }>(
          `/instances/${instance.id}/jobs/${started.job_id}`
        );
        if (job.stage) setRegenerateReport(`${job.stage}…`);
        if (job.status === "complete") {
          const detail = job.detail || {};
          setRegenerateReport(
            `Regenerated ${detail.refreshed ?? 0} card(s)` +
              (detail.needs_review ? `; ${detail.needs_review} approved card(s) need review` : "") +
              (detail.deferred ? `; ${detail.deferred} left for a later run` : "") +
              "."
          );
          break;
        }
        if (job.status === "failed" || job.status === "cancelled") {
          throw new Error(job.error || (job.status === "cancelled" ? "Job cancelled." : "The job failed."));
        }
        if (Date.now() > deadline) {
          setRegenerateReport("Still running on the server — reload to see the progress.");
          break;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 2500));
      }
      await load({ silent: true });
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRegenerateJobId(null);
      setBusy(false);
    }
  };

  const toggleSelected = (pageId: string) => {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(pageId)) next.delete(pageId);
      else next.add(pageId);
      return next;
    });
  };

  /**
   * Delete one card.
   *
   * The card is a view built from the graph; the entity and its facts stay. The
   * confirmation says so, because "delete" on a knowledge base reads as though
   * it might take the knowledge with it.
   */
  const deleteCard = async (target: Page) => {
    const ok = await feedback.confirm({
      title: `Delete “${target.title}”?`,
      body: `The card is removed. The ${target.entity_type} it describes, its facts and its sources stay in the knowledge base, and the card is not proposed again.`,
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    setDeleting(true);
    setError(null);
    setNotice(null);
    try {
      await kbDelete(`/instances/${instance.id}/pages/${target.id}`);
      setSelected((current) => {
        const next = new Set(current);
        next.delete(target.id);
        return next;
      });
      if (selectedId === target.id) setSelectedId(null);
      setNotice(`Deleted “${target.title}”.`);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setDeleting(false);
    }
  };

  const deleteSelected = async () => {
    const ids = pages.filter((row) => selected.has(row.id));
    if (ids.length === 0) return;
    const ok = await feedback.confirm({
      title: `Delete ${ids.length} card(s)?`,
      body: "They are removed from the knowledge base. The entities and facts they were built from stay, and these cards are not proposed again.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    setDeleting(true);
    setError(null);
    setNotice(null);
    try {
      const result = await kbPost<{ deleted: number; missing: string[] }>(
        `/instances/${instance.id}/pages/bulk-delete`,
        { page_ids: ids.map((row) => row.id), remember: true, reason: "bulk delete from the cards list" }
      );
      setSelected(new Set());
      if (selectedId && ids.some((row) => row.id === selectedId)) setSelectedId(null);
      setNotice(
        `Deleted ${result.deleted} card(s).` +
          (result.missing?.length ? ` ${result.missing.length} were already gone.` : "")
      );
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setDeleting(false);
    }
  };

  /**
   * Rewrite every section of every card, as one server-side job.
   *
   * Per-card regeneration existed; a corpus change leaves all of them stale at
   * once, and the run must survive the tab being closed.
   */
  const regenerateEveryCard = async () => {
    const approved = pages.filter((row) => row.status === "approved").length;
    const ok = await feedback.confirm({
      title: "Regenerate every card from the current evidence?",
      body:
        `This rewrites ${pages.length - approved} card(s) on the server and can take a while; you can leave this page.` +
        (approved ? ` ${approved} approved card(s) are skipped unless you include them.` : ""),
      confirmLabel: "Regenerate",
    });
    if (!ok) return;
    setRegeneratingEveryCard(true);
    setBusy(true);
    setError(null);
    setNotice(null);
    setRegenerateReport("Starting…");
    try {
      const started = await kbPost<{ job_id: string }>(
        `/instances/${instance.id}/cards/regenerate-all?background=true`,
        { force: false }
      );
      setRegenerateJobId(started.job_id);
      const deadline = Date.now() + 6 * 60 * 60 * 1000;
      for (;;) {
        const { job } = await kbGet<{ job: any }>(`/instances/${instance.id}/jobs/${started.job_id}`);
        if (job.stage) setRegenerateReport(`${job.stage}…`);
        if (job.status === "complete") {
          const detail = job.detail || {};
          setRegenerateReport(
            `Regenerated ${detail.regenerated ?? 0} card(s), ${detail.sections ?? 0} section(s)` +
              (detail.deleted ? `; ${detail.deleted} deleted while it ran` : "") +
              (detail.failed ? `; ${detail.failed} failed` : "") +
              (detail.skipped_approved ? `; ${detail.skipped_approved} approved card(s) left untouched` : "") +
              ". It runs on the server, so leaving this page does not stop it."
          );
          break;
        }
        if (job.status === "failed" || job.status === "cancelled") {
          throw new Error(job.error || (job.status === "cancelled" ? "Job cancelled." : "The job failed."));
        }
        if (Date.now() > deadline) {
          setRegenerateReport("Still running on the server — come back to see the result.");
          break;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 2500));
      }
      await load({ silent: true });
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setRegenerateJobId(null);
      setRegeneratingEveryCard(false);
      setBusy(false);
    }
  };

  const approve = async () => {
    if (!page) return;
    setBusy(true);
    try {
      await kbPost(`/instances/${instance.id}/pages/${page.id}/approve`);
      const data = await kbGet<Page>(`/instances/${instance.id}/pages/${page.id}`);
      setPage(data);
      setNotice("Card approved.");
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };


  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

  const entityById: Record<string, GraphEntity> = {};
  (graph?.entities || []).forEach((entity) => {
    entityById[entity.id] = entity;
  });
  const entityGroups: Record<string, GraphEntity[]> = {};
  (graph?.entities || []).forEach((entity) => {
    entityGroups[entity.entity_type] = entityGroups[entity.entity_type] || [];
    entityGroups[entity.entity_type].push(entity);
  });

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

      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", alignItems: "center", justifyContent: "space-between" }}>
        <div className="ds-tabs" role="tablist" aria-label="Wiki view">
          {[
            { key: "cards", label: "Cards" },
            { key: "graph", label: "Knowledge graph" },
          ].map((item) => (
            <button key={item.key} type="button" className="ds-tab" aria-selected={view === item.key} onClick={() => setView(item.key as any)}>
              {item.label}
            </button>
          ))}
        </div>
        <a href="/search" className="ds-btn ds-btn--ghost ds-btn--sm" title="Search this knowledge base">
          <i className="fa-solid fa-magnifying-glass" aria-hidden="true" /> Search
        </a>
      </div>

      {view === "cards" && (
        <div className={`kb-split${showListPane ? "" : " kb-split--list-hidden"}`}>
          {showListPane && (
          <aside className="ds-card kb-split__aside">
            <div className="ds-card__header">
              <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)", alignItems: "flex-start" }}>
                <h2 className="ds-card__title">Cards</h2>
                <button
                  type="button"
                  className="kb-pane-toggle"
                  onClick={() => setListOpen(false)}
                  aria-expanded={true}
                  aria-controls="kb-card-list"
                  title="Hide the card list"
                >
                  <i className="fa-solid fa-angles-left" aria-hidden="true" /> Hide
                </button>
              </div>
              <p className="ds-card__description">{pages.length} page(s) across {Object.keys(groups).length} entity type(s).</p>
              <div className="ds-chip-row" role="group" aria-label="Card list grouping" style={{ marginTop: "var(--space-2)" }}>
                <button type="button" className="ds-chip" aria-pressed={!flatList} onClick={() => setFlatList(false)}>
                  Group by type
                </button>
                <button type="button" className="ds-chip" aria-pressed={flatList} onClick={() => setFlatList(true)}>
                  Flat list
                </button>
              </div>
            </div>
            <div id="kb-card-list">
            <input placeholder="Filter pages…" value={search} onChange={(e) => setSearch(e.target.value)} style={{ marginBottom: "var(--space-2)" }} />
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "var(--space-2)", marginBottom: "var(--space-2)", flexWrap: "wrap" }}>
              <label style={{ display: "flex", alignItems: "center", gap: "var(--space-1)", fontSize: "0.85em" }}>
                <input
                  type="checkbox"
                  checked={filteredPages.length > 0 && filteredPages.every((row) => selected.has(row.id))}
                  ref={(node) => {
                    if (node) {
                      node.indeterminate =
                        filteredPages.some((row) => selected.has(row.id)) &&
                        !filteredPages.every((row) => selected.has(row.id));
                    }
                  }}
                  onChange={(event) => {
                    setSelected((current) => {
                      const next = new Set(current);
                      filteredPages.forEach((row) => {
                        if (event.target.checked) next.add(row.id);
                        else next.delete(row.id);
                      });
                      return next;
                    });
                  }}
                />
                Select all{search ? " matching" : ""}
              </label>
              {selected.size > 0 && (
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={deleteSelected}
                  disabled={deleting}
                >
                  <i className="fa-solid fa-trash" aria-hidden="true" /> Delete {selected.size}
                </button>
              )}
            </div>
            {Object.keys(groups).length === 0 && <p className="ds-field__hint">No pages yet. Accept a card suggestion first.</p>}
            {(flatList
              ? [["All cards", [...filteredPages].sort((a, b) => a.title.localeCompare(b.title))] as [string, Page[]]]
              : Object.entries(groups)
            ).map(([type, rows]) => (
              <div key={type} style={{ marginBottom: "var(--space-3)" }}>
                <p className="ds-field__hint" style={{ textTransform: "uppercase", letterSpacing: "0.04em" }}>{type}</p>
                <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
                  {rows.map((row) => (
                    <li key={row.id} style={{ display: "flex", alignItems: "center", gap: "var(--space-1)" }}>
                      <input
                        type="checkbox"
                        checked={selected.has(row.id)}
                        onChange={() => toggleSelected(row.id)}
                        aria-label={`Select ${row.title}`}
                      />
                      <button
                        type="button"
                        className="ds-btn ds-btn--ghost ds-btn--sm"
                        style={{ flex: 1, minWidth: 0, justifyContent: "flex-start", textAlign: "left", background: row.id === selectedId ? "var(--color-surface)" : undefined }}
                        onClick={() => {
                          setSelectedId(row.id);
                          setPageTab("content");
                          onFocus?.(row.id, null);
                        }}
                      >
                        <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>{row.title}</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            ))}
            </div>
          </aside>
          )}

          <div ref={cardRef} className="kb-workspace__content">
            {!wideEnough && pages.length > 0 && (
              <div className="ds-card" style={{ marginBottom: "var(--space-2)" }}>
                <div className="ds-field" style={{ marginBottom: 0 }}>
                  <label htmlFor="kb-card-select">
                    Card <span className="ds-field__hint">{pages.length} in this knowledge base</span>
                  </label>
                  <select
                    id="kb-card-select"
                    value={selectedId ?? ""}
                    onChange={(event) => {
                      setSelectedId(event.target.value);
                      setPageTab("content");
                      onFocus?.(event.target.value, null);
                    }}
                  >
                    {Object.entries(groups).map(([type, rows]) => (
                      <optgroup key={type} label={type}>
                        {rows.map((row) => (
                          <option key={row.id} value={row.id}>
                            {row.title}
                          </option>
                        ))}
                      </optgroup>
                    ))}
                  </select>
                </div>
              </div>
            )}
            {wideEnough && !listOpen && (
              <div style={{ display: "flex", gap: "var(--space-2)", marginBottom: "var(--space-2)", alignItems: "center", flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="kb-pane-toggle"
                  onClick={() => setListOpen(true)}
                  aria-expanded={false}
                  aria-controls="kb-card-list"
                  title="Show the card list"
                >
                  <i className="fa-solid fa-angles-right" aria-hidden="true" /> Show cards ({pages.length})
                </button>
                {page && <span className="ds-field__hint">{page.title}</span>}
              </div>
            )}

            {pages.length > 0 && (
              <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", flexWrap: "wrap", marginBottom: "var(--space-2)" }}>
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={regenerateEveryCard}
                  disabled={busy || regeneratingEveryCard}
                  title="Rewrite every section of every card from the current evidence, on the server"
                >
                  <i className="fa-solid fa-wand-magic-sparkles" aria-hidden="true" />{" "}
                  {regeneratingEveryCard ? "Regenerating all cards…" : `Regenerate all ${pages.length} cards`}
                </button>
                {selected.size > 0 && (
                  <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={deleteSelected} disabled={deleting}>
                    <i className="fa-solid fa-trash" aria-hidden="true" /> Delete {selected.size} selected
                  </button>
                )}
              </div>
            )}

            {/* Cards whose evidence has grown since they were built. Drafts can be
                refreshed in one go; approved cards are named, not rewritten —
                silently replacing text under an approval voids it. */}
            {staleness && staleness.stale > 0 && (
              <div className="ds-alert ds-alert--info" role="status" style={{ marginBottom: "var(--space-2)" }}>
                <p className="ds-alert__body">
                  <strong>{staleness.stale}</strong> card(s) predate the documents that now inform them.{" "}
                  {staleness.refreshable > 0
                    ? `${staleness.refreshable} draft(s) can be regenerated now.`
                    : "No drafts — the rest are approved."}
                  {staleness.needs_review > 0
                    ? ` ${staleness.needs_review} approved card(s) need a curator's review.`
                    : ""}
                </p>
                {staleness.refreshable > 0 && (
                  <button
                    type="button"
                    className="ds-btn ds-btn--brand ds-btn--sm"
                    style={{ marginTop: "var(--space-1)" }}
                    onClick={refreshAllCards}
                    disabled={busy}
                  >
                    <i className="fa-solid fa-rotate" aria-hidden="true" /> Regenerate {staleness.refreshable} out-of-date card(s)
                  </button>
                )}
              </div>
            )}
            {!page ? (
              <div className="ds-empty">
                <i className="fa-solid fa-book-open" aria-hidden="true" />
                <p>Select a page to read it.</p>
              </div>
            ) : (
              <>
                <div className="ds-card">
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between" }}>
                    <div>
                      <h2 className="ds-card__title">{page.title}</h2>
                      <p className="ds-card__description">
                        {page.card_code} · {page.entity_type} · version {page.version} · ontology v{page.ontology_version}
                      </p>
                      <CardGraphNodes
                        instance={instance}
                        pageId={page.id}
                        nodes={page.graph_nodes || []}
                        linkedIds={page.linked_entity_ids || []}
                        onChanged={(next, message) => applyPageUpdate(next, message)}
                      />
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: "var(--space-1)", alignItems: "flex-end" }}>
                      <span className={`ds-badge ${statusTone(page.status)}`}>{page.status}</span>
                      {page.status !== "approved" && (
                        <button type="button" className="ds-btn ds-btn--brand ds-btn--sm" onClick={approve} disabled={busy}>
                          Approve card
                        </button>
                      )}
                      <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={regenerateAll} disabled={busy}>
                        {busy ? "Summarising…" : "Summarise all sections"}
                      </button>
                      <button
                        type="button"
                        className="ds-btn ds-btn--ghost ds-btn--sm"
                        onClick={() => deleteCard(page)}
                        disabled={busy || deleting}
                        title="Delete this card. The entity and its facts stay in the knowledge base."
                      >
                        <i className="fa-solid fa-trash" aria-hidden="true" /> Delete card
                      </button>
                    </div>
                  </div>
                  {regenerateReport && (
                    <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "center", flexWrap: "wrap", marginTop: "var(--space-2)" }}>
                      <p className="ds-field__hint" style={{ margin: 0 }}>{regenerateReport}</p>
                      {regenerateJobId && (
                        <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={killRegenerateJob}>
                          Kill job
                        </button>
                      )}
                    </div>
                  )}
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-1)", marginTop: "var(--space-2)" }}>
                    {Object.entries(page.sections).map(([key, section]) => (
                      <button
                        key={key}
                        type="button"
                        className={`ds-badge ${page.user_edited_sections.includes(key) ? "ds-badge--info" : ""}`}
                        style={{ cursor: "pointer", background: "none" }}
                        onClick={() => {
                          setPageTab("content");
                          setHighlight(key);
                          onFocus?.(page.id, key);
                          window.setTimeout(
                            () => sectionRefs.current[key]?.scrollIntoView({ behavior: "smooth", block: "start" }),
                            60
                          );
                        }}
                        title="Jump to this section"
                      >
                        {section.name}{page.user_edited_sections.includes(key) ? " · edited" : ""}
                        {section.stale_facts?.length ? " · stale fact" : ""}
                      </button>
                    ))}
                  </div>

                  <div className="ds-tabs" role="tablist" aria-label="Card views" style={{ marginTop: "var(--space-3)" }}>
                    {[
                      { key: "content", label: "Content" },
                      { key: "history", label: "History" },
                      { key: "discussion", label: "Discussion" },
                    ].map((item) => (
                      <button
                        key={item.key}
                        type="button"
                        role="tab"
                        className="ds-tab"
                        aria-selected={pageTab === item.key}
                        onClick={() => setPageTab(item.key as typeof pageTab)}
                      >
                        {item.label}
                      </button>
                    ))}
                  </div>
                </div>

                {pageTab === "history" && (
                  <PageHistory
                    instance={instance}
                    pageId={page.id}
                    sections={page.sections}
                    version={page.version}
                    onRestored={reloadPage}
                  />
                )}

                {pageTab === "discussion" && (
                  <PageDiscussion
                    instance={instance}
                    pageId={page.id}
                    sections={page.sections}
                    focusSectionKey={highlight}
                    onFocusSection={(key) => {
                      if (!key) return;
                      setPageTab("content");
                      setHighlight(key);
                      onFocus?.(page.id, key);
                    }}
                    onChanged={onChanged}
                  />
                )}

                {pageTab === "content" && Object.entries(page.sections).map(([key, section]) => (
                  <section
                    key={key}
                    className="ds-card"
                    ref={(node) => {
                      sectionRefs.current[key] = node;
                    }}
                    style={
                      highlight === key
                        ? { borderColor: "var(--color-brand)", boxShadow: "0 0 0 2px var(--color-brand)" }
                        : undefined
                    }
                    aria-current={highlight === key ? "true" : undefined}
                  >
                    <div className="kb-section-head">
                      <div className="kb-section-head__main">
                        <div style={{ display: "flex", gap: "var(--space-1)", alignItems: "center", flexWrap: "wrap" }}>
                          <h3 style={{ margin: 0 }}>{section.name}</h3>
                          <SectionMode section={section} />
                          {page.user_edited_sections?.includes(key) && <span className="ds-badge ds-badge--info">edited</span>}
                        </div>
                        <p className="ds-field__hint" style={{ margin: 0 }}>
                          {section.content ? `${section.content.split(/\s+/).filter(Boolean).length} words · ` : ""}
                          {(section.source_document_ids || []).length} source(s)
                          {section.evidence?.length ? ` · ${section.evidence.length} evidence item(s)` : ""}
                          {section.edited_by ? ` · edited by ${section.edited_by}` : ""}
                        </p>
                      </div>
                      {editing?.key !== key && (
                        <div className="kb-section-head__actions">
                          <button
                            type="button"
                            className="ds-btn ds-btn--secondary ds-btn--sm"
                            disabled={busy || regenerating === key}
                            onClick={() => regenerateSection(key)}
                          >
                            {regenerating === key ? "Writing…" : "Regenerate"}
                          </button>
                          <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditing({ key, content: section.content })}>
                            Edit
                          </button>
                        </div>
                      )}
                    </div>
                    {editing?.key === key ? (
                      <div style={{ marginTop: "var(--space-2)" }}>
                        <textarea
                          rows={10}
                          value={editing.content}
                          onChange={(e) => setEditing({ key, content: e.target.value })}
                          style={{ width: "100%" }}
                        />
                        <div style={{ display: "flex", gap: "var(--space-2)", marginTop: "var(--space-2)" }}>
                          <button type="button" className="ds-btn ds-btn--primary ds-btn--sm" onClick={() => saveSection(key)} disabled={busy}>
                            {busy ? "Saving…" : "Save section"}
                          </button>
                          <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditing(null)}>
                            Cancel
                          </button>
                        </div>
                        <SectionLinksEditor
                          instance={instance}
                          pageId={page.id}
                          sectionKey={key}
                          links={section.links || []}
                          nodes={page.graph_nodes || []}
                          onChanged={(next, message) => applyPageUpdate(next, message)}
                          onRegenerate={() => regenerateSection(key)}
                        />
                      </div>
                    ) : (
                      <div className="kb-prose" style={{ marginTop: "var(--space-2)" }}>
                        {section.content}
                      </div>
                    )}
                    {(section.links || []).length > 0 && editing?.key !== key && (
                      <p className="ds-field__hint" style={{ marginTop: "var(--space-1)", display: "flex", gap: "var(--space-1)", flexWrap: "wrap", alignItems: "center" }}>
                        <span>Graph links:</span>
                        {(section.links || []).map((link, index) => (
                          <span key={`${link.entity_id}-${link.property || "node"}-${index}`} className={`ds-badge ${link.exists === false ? "ds-badge--danger" : ""}`}>
                            {link.exists === false ? `missing node` : link.entity_name || link.entity_id}
                            {link.property ? ` · ${link.property}` : " · whole node"}
                          </span>
                        ))}
                      </p>
                    )}
                    {section.stale_facts?.length ? (
                      <p className="ds-field__hint" style={{ color: "var(--color-warning)" }}>
                        Stale facts: {section.stale_facts.join(", ")}
                      </p>
                    ) : null}
                    {section.mode === "evidence" && section.narrative_error && (
                      <p className="ds-field__hint">
                        Summary unavailable ({section.narrative_error}). Showing extracted facts instead.
                      </p>
                    )}
                    {section.grounding?.dropped_count ? (
                      <p className="ds-field__hint">
                        {section.grounding.dropped_count} sentence(s) removed by the grounding check
                        (uncited, unsupported figure, or addressed the proposal rather than the subject).
                      </p>
                    ) : null}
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
                              {item.url && (
                                <>
                                  {" "}
                                  <a href={item.url} target="_blank" rel="noreferrer">source</a>
                                </>
                              )}
                            </li>
                          ))}
                        </ol>
                      </details>
                    )}
                  </section>
                ))}

                <section className="ds-card">
                  <div className="ds-card__header">
                    <h3 className="ds-card__title">Provenance</h3>
                    <p className="ds-card__description">Every section above cites these registry documents.</p>
                  </div>
                  {(page.sources || []).length === 0 ? (
                    <p className="ds-field__hint">No registered source documents are linked to this card.</p>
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
              </>
            )}
          </div>
        </div>
      )}

      {view === "graph" && (
        <div>
          <div className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">Knowledge graph</h2>
              <p className="ds-card__description">
                {graph ? `${graph.entities.length} entities and ${graph.relationships.length} relationships in this instance.` : "Loading…"}
              </p>
            </div>
            {!graph ? (
              <div className="ds-skeleton" style={{ height: "8rem" }} />
            ) : (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(16rem, 1fr))", gap: "var(--space-2)" }}>
                {Object.entries(entityGroups).map(([type, entities]) => (
                  <div key={type} style={{ border: "var(--border-width) solid var(--color-border)", padding: "var(--space-2)" }}>
                    <strong>{type}</strong> <span className="ds-badge">{entities.length}</span>
                    <ul style={{ margin: "var(--space-1) 0 0", paddingLeft: "1.2rem" }}>
                      {entities.map((entity) => (
                        <li key={entity.id}>
                          {entity.name}
                          {Object.keys(entity.properties || {}).length > 0 && (
                            <span className="ds-field__hint"> · {Object.keys(entity.properties).length} propert{Object.keys(entity.properties).length === 1 ? "y" : "ies"}</span>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                ))}
              </div>
            )}
          </div>
          {graph && (
            <section className="ds-card">
              <div className="ds-card__header">
                <h3 className="ds-card__title">Relationships</h3>
              </div>
              <div className="ds-table-wrap">
                <table className="ds-table ds-table--stack">
                  <thead><tr><th scope="col">Subject</th><th scope="col">Predicate</th><th scope="col">Object</th></tr></thead>
                  <tbody>
                    {graph.relationships.map((rel) => (
                      <tr key={rel.id}>
                        <td data-label="Subject">{entityById[rel.subject_id]?.name || rel.subject_id}</td>
                        <td data-label="Predicate"><code>{rel.predicate}</code></td>
                        <td data-label="Object">{entityById[rel.object_id]?.name || rel.object_id}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </div>
      )}

    </div>
  );
}
