import React, { useCallback, useEffect, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { kbGet, statusTone } from "./kbApi";
import { useFeedback } from "../../components/Feedback";
import { setActiveInstanceId } from "./activeInstance";
import OverviewPanel from "./panels/OverviewPanel";
import OntologyPanel from "./panels/OntologyPanel";
import TemplatesPanel from "./panels/TemplatesPanel";
import RegistryPanel from "./panels/RegistryPanel";
import SuggestionsPanel from "./panels/SuggestionsPanel";
import WikiPanel from "./panels/WikiPanel";
import SettingsPanel from "./panels/SettingsPanel";
import FrameworksPanel from "./panels/FrameworksPanel";

export interface JourneyPhase {
  id: number;
  key: string;
  title: string;
  status: string;
  detail: string;
  next_action?: string;
}

export interface Journey {
  instance_id: string;
  phases: JourneyPhase[];
  completed: number;
  total: number;
  progress: number;
  next_phase: JourneyPhase | null;
}

export interface KBInstance {
  id: string;
  name: string;
  slug: string;
  description: string | null;
  status: string;
  ontology_version: number;
  auto_accept_threshold: number;
  database_name: string | null;
  mcp_url: string | null;
  created_at: string;
  counts: {
    sites: number;
    templates: number;
    documents: number;
    documents_by_status: Record<string, number>;
    entities: number;
    relationships: number;
    pages: number;
    pending_suggestions: number;
    unmapped_signals: number;
  };
}

const EMPTY_COUNTS: KBInstance["counts"] = {
  sites: 0,
  templates: 0,
  documents: 0,
  documents_by_status: {},
  entities: 0,
  relationships: 0,
  pages: 0,
  pending_suggestions: 0,
  unmapped_signals: 0,
};

/**
 * The workspace separates four jobs. Reviewing cards, validating documents,
 * configuring the ontology and destroying the database are different acts with
 * different consequences; presenting them as one flat strip of tabs is what made
 * the previous UI feel undifferentiated.
 */
const NAV: Array<{
  group: string;
  hint?: string;
  items: Array<{ key: string; label: string; icon: string; count?: (c: KBInstance["counts"]) => number }>;
}> = [
  {
    group: "Overview",
    items: [{ key: "overview", label: "Health & journey", icon: "fa-gauge-high" }],
  },
  {
    group: "Consult",
    hint: "Read the knowledge base",
    items: [{ key: "wiki", label: "Cards & search", icon: "fa-book-open", count: (c) => c.pages }],
  },
  {
    group: "Manage",
    hint: "Curate the content",
    items: [
      { key: "registry", label: "Documents", icon: "fa-folder-tree" },
      { key: "candidates", label: "Review candidates", icon: "fa-list-check", count: (c) => c.documents_by_status?.candidate || 0 },
      { key: "suggestions", label: "Suggestion queue", icon: "fa-inbox", count: (c) => c.pending_suggestions },
      { key: "frameworks", label: "Frameworks", icon: "fa-bullseye" },
    ],
  },
  {
    group: "Configure",
    hint: "Define the instance",
    items: [
      { key: "sites", label: "Sources", icon: "fa-globe" },
      { key: "ontology", label: "Ontology", icon: "fa-diagram-project" },
      { key: "templates", label: "Card templates", icon: "fa-table-columns" },
      { key: "settings", label: "Settings", icon: "fa-sliders" },
    ],
  },
];

export default function KBWorkspacePage() {
  const { instanceId = "" } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get("tab");
  // Deep link into one card and one of its sections. The card page is a stable
  // address now, so `Edit in workspace` from a card lands on that card rather
  // than the top of the instance.
  const focusPageId = searchParams.get("page");
  const focusSectionKey = searchParams.get("section");
  // Which card view to open: content, history or discussion.
  const focusView = searchParams.get("view");
  const [instance, setInstance] = useState<KBInstance | null>(null);
  const [journey, setJourney] = useState<Journey | null>(null);
  const [tab, setTab] = useState(requested && requested !== "overview" ? requested : "overview");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Pane visibility is a reading preference, not a per-visit choice: it is kept
  // in localStorage so a curator who works in focus mode stays in it.
  // Default is the compact menu, not the full three-pane layout. Measured at the
  // 1200px shell: nav 240 + card list 320 leaves 504px for the card, about 62
  // characters — under the design system's 65-character floor. With the menu
  // collapsed to an icon rail the card gets ~692px and the 70-character measure
  // applies. "Full" stays available for readers who prefer labels.
  const [copied, setCopied] = useState(false);
  const { toast } = useFeedback();
  const [layout, setLayout] = useState<"full" | "nav" | "focus">(() => {
    if (typeof window === "undefined") return "nav";
    const stored = localStorage.getItem("metamorph_kb_layout");
    return stored === "full" || stored === "focus" || stored === "nav" ? stored : "nav";
  });

  useEffect(() => {
    if (typeof window !== "undefined") localStorage.setItem("metamorph_kb_layout", layout);
  }, [layout]);

  const load = useCallback(async (options?: { silent?: boolean }) => {
    // A silent refresh updates counts without blanking the workspace. Regenerating
    // a section calls this: replacing the whole panel with a skeleton was the
    // "full page reload" the curator noticed.
    if (!options?.silent) setLoading(true);
    setError(null);
    try {
      const data = await kbGet<{ instance: KBInstance; counts?: KBInstance["counts"]; journey: Journey }>(
        `/instances/${instanceId}`
      );
      const counts = data.instance.counts ?? data.counts ?? EMPTY_COUNTS;
      setInstance({
        ...data.instance,
        counts: { ...EMPTY_COUNTS, ...counts, documents_by_status: counts.documents_by_status ?? {} },
      });
      setJourney(data.journey);
    } catch (err: any) {
      if (!options?.silent) setError(err.message);
    } finally {
      if (!options?.silent) setLoading(false);
    }
  }, [instanceId]);

  const quietRefresh = useCallback(() => load({ silent: true }), [load]);

  useEffect(() => {
    load();
  }, [load]);

  // The workspace is the strongest statement of which knowledge base the user
  // is looking at; keep the global active instance in step so /search, /cards
  // and /observe follow when the user leaves the workspace.
  useEffect(() => {
    if (instanceId) setActiveInstanceId(instanceId);
  }, [instanceId]);

  // Keep the panel in step with the URL so back/forward and pasted deep links
  // land on the section they name, instead of only on first mount.
  useEffect(() => {
    if (requested && requested !== tab) setTab(requested);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requested]);

  const selectTab = (key: string) => {
    setTab(key);
    const next = new URLSearchParams(searchParams);
    next.set("tab", key);
    // Leaving the wiki drops the card anchor, so a later visit does not reopen a
    // stale card from an unrelated tab.
    if (key !== "wiki") {
      next.delete("page");
      next.delete("section");
      next.delete("view");
    }
    // Suggestion filters belong to the suggestion queue; carrying them into
    // another tab produces a URL that claims a filter the view does not apply.
    if (key !== "suggestions") {
      next.delete("status");
      next.delete("type");
    }
    setSearchParams(next, { replace: true });
  };

  const focusCard = useCallback(
    (pageId: string | null, sectionKey?: string | null, replace = true) => {
      const next = new URLSearchParams(searchParams);
      if (pageId) next.set("page", pageId);
      else next.delete("page");
      if (sectionKey) next.set("section", sectionKey);
      else next.delete("section");
      next.set("tab", "wiki");
      setTab("wiki");
      setSearchParams(next, { replace });
    },
    [searchParams, setSearchParams]
  );

  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

  if (!instance || !journey) {
    return (
      <div className="ds-alert ds-alert--danger">
        <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
        <div>
          <p className="ds-alert__title">Cannot open this knowledge base</p>
          <p className="ds-alert__body">{error || "Instance not found."}</p>
          <Link to="/kb" className="ds-btn ds-btn--secondary ds-btn--sm" style={{ marginTop: "var(--space-2)" }}>
            Back to knowledge bases
          </Link>
        </div>
      </div>
    );
  }

  const counts = instance.counts;

  return (
    <div>
      <nav aria-label="Breadcrumb" style={{ marginBottom: "var(--space-2)" }}>
        <Link to="/kb" className="ds-btn ds-btn--ghost ds-btn--sm">
          <i className="fa-solid fa-arrow-left" aria-hidden="true" /> Knowledge bases
        </Link>
      </nav>

      <header style={{ marginBottom: "var(--space-4)" }}>
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", alignItems: "center" }}>
          <h1 style={{ margin: 0 }}>{instance.name}</h1>
          <span className={`ds-badge ${statusTone(instance.status)}`}>{instance.status}</span>
          {/* Every view here is addressable — the tab, the focused card and the
              focused section are all in the query string — so a link to what you
              are looking at is the URL you are already on. This makes that
              explicit rather than something a reader has to know. */}
          <button
            type="button"
            className="ds-btn ds-btn--ghost ds-btn--sm"
            title="Copy a link to this exact view"
            onClick={async () => {
              const url = window.location.href;
              try {
                await navigator.clipboard.writeText(url);
                setCopied(true);
                window.setTimeout(() => setCopied(false), 2000);
              } catch {
                toast(`Copy failed — link: ${url}`, "warning");
              }
            }}
          >
            <i className="fa-solid fa-link" aria-hidden="true" /> {copied ? "Copied" : "Permalink"}
          </button>
        </div>
        <p style={{ margin: "var(--space-1) 0 0", color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
          {instance.description || <span className="ds-field__hint">No description yet</span>}
        </p>
        {/* Reading-width control. Three panes at once leaves the card text at
            about 55 characters, below the design system's 65–75; these let the
            reader trade navigation for legibility without losing their place. */}
        <div
          role="group"
          aria-label="Workspace layout"
          style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap", marginTop: "var(--space-2)", alignItems: "center" }}
        >
          <span className="ds-field__hint" style={{ marginRight: "var(--space-1)" }}>Layout</span>
          <button
            type="button"
            className="kb-pane-toggle"
            aria-pressed={layout === "full"}
            onClick={() => setLayout("full")}
          >
            <i className="fa-solid fa-table-columns" aria-hidden="true" /> Full
          </button>
          <button
            type="button"
            className="kb-pane-toggle"
            aria-pressed={layout === "nav"}
            onClick={() => setLayout("nav")}
            title="Collapse the section menu to icons"
          >
            <i className="fa-solid fa-bars-staggered" aria-hidden="true" /> Compact menu
          </button>
          <button
            type="button"
            className="kb-pane-toggle"
            aria-pressed={layout === "focus"}
            onClick={() => setLayout("focus")}
            title="Hide the section menu completely"
          >
            <i className="fa-solid fa-expand" aria-hidden="true" /> Focus
          </button>
        </div>
      </header>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}

      <div
        className={`kb-workspace${
          layout === "nav" ? " kb-workspace--nav-collapsed" : layout === "focus" ? " kb-workspace--focus" : ""
        }`}
      >
        <nav className="kb-workspace__nav" aria-label="Workspace sections" aria-hidden={layout === "focus" ? true : undefined}>
          {layout !== "focus" && NAV.map((group) => (
            <div key={group.group} className="kb-workspace__group">
              <p className="kb-workspace__group-title">
                {group.group}
                {group.hint ? <span className="ds-field__hint">{group.hint}</span> : null}
              </p>
              <ul>
                {group.items.map((item) => {
                  const count = item.count ? item.count(counts) : undefined;
                  return (
                    <li key={item.key}>
                      <button
                        type="button"
                        className="kb-workspace__link"
                        aria-current={tab === item.key ? "page" : undefined}
                        title={layout === "nav" ? item.label : undefined}
                        aria-label={layout === "nav" ? item.label : undefined}
                        onClick={() => selectTab(item.key)}
                      >
                        <i className={`fa-solid ${item.icon}`} aria-hidden="true" />
                        <span>{item.label}</span>
                        {count ? <span className="ds-badge">{count}</span> : null}
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </nav>

        <div className="kb-workspace__content">
          {layout === "focus" && (
            <div style={{ display: "flex", gap: "var(--space-2)", marginBottom: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
              <button type="button" className="kb-pane-toggle" onClick={() => setLayout("full")}>
                <i className="fa-solid fa-table-columns" aria-hidden="true" /> Show navigation
              </button>
              <span className="ds-field__hint">
                Focus mode · {NAV.flatMap((group) => group.items).find((item) => item.key === tab)?.label || tab}
              </span>
            </div>
          )}
          {tab === "overview" && (
            <OverviewPanel instance={instance} journey={journey} onChanged={load} onGoToTab={selectTab} />
          )}
          {tab === "wiki" && (
            <WikiPanel
              instance={instance}
              onChanged={quietRefresh}
              focusPageId={focusPageId}
              focusSectionKey={focusSectionKey}
              focusView={focusView}
              onFocus={focusCard}
            />
          )}
          {tab === "registry" && (
            <RegistryPanel instance={instance} onChanged={quietRefresh} view="registry" onGoToTab={selectTab} />
          )}
          {tab === "candidates" && (
            <RegistryPanel instance={instance} onChanged={quietRefresh} view="candidates" onGoToTab={selectTab} />
          )}
          {tab === "suggestions" && <SuggestionsPanel instance={instance} onChanged={load} />}
          {tab === "sites" && (
            <RegistryPanel instance={instance} onChanged={quietRefresh} view="sites" onGoToTab={selectTab} />
          )}
          {tab === "ontology" && <OntologyPanel instance={instance} onChanged={load} />}
          {tab === "frameworks" && <FrameworksPanel instance={instance} onChanged={quietRefresh} />}
          {tab === "templates" && <TemplatesPanel instance={instance} onChanged={load} />}
          {tab === "settings" && <SettingsPanel instance={instance} onChanged={load} />}
        </div>
      </div>
    </div>
  );
}
