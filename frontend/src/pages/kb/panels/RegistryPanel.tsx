import React, { useEffect, useMemo, useState } from "react";
import Markdown from "markdown-to-jsx";
import { kbDelete, kbGet, kbPatch, kbPost, kbOpenOriginal, kbUploadWithProgress, statusTone, shortHash, formatDate } from "../kbApi";
import { initialDirection, sortRows, typeLabel, type SortKey } from "../candidates";
import type { KBInstance } from "../WorkspacePage";

interface Site {
  id: string;
  name: string;
  url: string;
  // A website is crawled; an upload is a set of files. Same table, two
  // different kinds of reference, and they do not carry the same settings.
  kind?: "site" | "upload";
  counts?: {
    documents: number;
    ingested: number;
    candidate: number;
    validated: number;
    rejected: number;
    stale: number;
    failed: number;
  };
  last_activity_at?: string | null;
  cf_access_client_id?: string | null;
  cf_token_url?: string | null;
  has_cloudflare_credentials?: boolean;
  // Whether a fetch will actually be authenticated, and whose credential it is.
  // A deployment credential covers every site, so "configured" alone is
  // ambiguous in a list.
  cloudflare_effective?: boolean;
  cloudflare_source?: "site" | "deployment" | null;
  // polite | standard | aggressive — how hard this site is fetched.
  crawl_profile?: string | null;
  discovery_mode: string;
  schedule: string | null;
  status: string;
  last_discovered_at: string | null;
  scope: any;
}

/**
 * How large a document is, and what that number measures.
 *
 * The old expression appended the word "page" to every document that was not a
 * binary crawl, so an uploaded PDF read "9 KB page". It was wrong twice: a PDF
 * is not a page, and the number was the length of the extracted *text*, not the
 * size of the file. Uploads now record the file's real size, and the noun comes
 * from the content type — a fetched HTML page is the only thing here that is
 * actually a page.
 */
function sizeLabel(doc: Document): string {
  const bytes = doc.crawl_metadata?.bytes;
  if (!bytes) return "—";
  const size = formatBytes(bytes);
  const contentType = (doc.content_type || "").toLowerCase();
  if (contentType.includes("html")) return `${size} page`;
  return size;
}

/** Bytes as a short human size; used for upload progress and the limit hint. */
function formatBytes(value: number | null | undefined): string {
  if (value == null) return "—";
  if (value < 1024) return `${value} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let size = value / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size < 10 ? size.toFixed(1) : Math.round(size)} ${units[unit]}`;
}

interface Document {
  id: string;
  site_id: string | null;
  title: string;
  canonical_url: string;
  content_hash: string;
  content_type: string;
  snippet: string | null;
  publication_date: string | null;
  status: string;
  version: number;
  discovered_at: string;
  rejection_reason: string | null;
  crawl_metadata: Record<string, any>;
  // Every source that included this document. A document is unique by content,
  // so the same PDF on two sites is one row with two entries here.
  source_count?: number;
  sources?: { site_id: string | null; site_name: string | null; url: string | null }[];
  /** Where the source of this document can be opened. Always present. */
  original?: {
    kind: "website" | "upload";
    label: string;
    filename: string | null;
    available: boolean;
    url: string | null;
    stored_name: string | null;
  };
}

interface DiscoveryRun {
  id: string;
  site_id: string;
  trigger: string;
  actor: string;
  status: "queued" | "running" | "completed" | "failed" | "interrupted";
  outcome: "ok" | "empty" | "partial" | "blocked" | "error";
  chunks: number;
  remaining: number;
  discovered: number;
  created: number;
  updated: number;
  duplicates: number;
  fetched: number;
  blocked: number;
  robots_denied: number;
  duration_ms: number | null;
  started_at: string;
  report: Record<string, any>;
}

const OUTCOME_LABEL: Record<string, { text: string; tone: string; hint: string }> = {
  ok: { text: "found documents", tone: "ds-badge--success", hint: "New or changed documents entered the registry as candidates." },
  empty: { text: "nothing new", tone: "ds-badge--warning", hint: "The crawl worked but every page was unchanged or outside the scope patterns." },
  partial: { text: "partial", tone: "ds-badge--warning", hint: "Stopped on its time or fetch budget. Re-run to continue — collected documents are not duplicated." },
  blocked: { text: "blocked", tone: "ds-badge--danger", hint: "The site refused the request — usually a missing Cloudflare credential." },
  error: { text: "failed", tone: "ds-badge--danger", hint: "The crawl could not complete. See the details." },
};

const STATUS_FILTERS = ["all", "candidate", "validated", "ingested", "rejected", "stale", "failed"];

/**
 * Polling budget for a job that legitimately runs for hours.
 *
 * A pipeline over thousands of documents takes as long as it takes; this only
 * caps how long the browser keeps polling, and the work continues on the server
 * either way. Twelve hours is the point at which a tab that has been open all
 * day should stop asking.
 */
const LONG_RUN = { intervalMs: 3000, timeoutMs: 12 * 60 * 60 * 1000 };

interface MetadataField {
  key: string;
  label: string;
  value: unknown;
  group: "inherited" | "created";
  /** A value that is already a URL and should render as a link. */
  link?: string | null;
  /** Render in a monospace face — hashes and identifiers. */
  mono?: boolean;
  /** A short explanation of what the field means or where it came from. */
  detail?: unknown;
}

export default function RegistryPanel({
  instance,
  onChanged,
  view,
  onGoToTab,
}: {
  instance: KBInstance;
  onChanged: () => Promise<void>;
  view: "registry" | "candidates" | "sites";
  /** Switch workspace section, so a finished discovery can hand the curator to
   *  the registry rather than leaving them on the sites page. */
  onGoToTab?: (tab: string) => void;
}) {
  const [sites, setSites] = useState<Site[]>([]);
  const [documents, setDocuments] = useState<Document[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [statusFilter, setStatusFilter] = useState(view === "candidates" ? "candidate" : "all");
  // Which source the table is restricted to. "" is every source; "none" is the
  // documents with no source at all, which is a different question.
  const [siteFilter, setSiteFilter] = useState<string>("");
  // A reference is either a crawled website or a set of uploaded files. They
  // share a table but not their settings, so the tab chooses which form and
  // which metadata are shown rather than interleaving both in one page.
  const [refKind, setRefKind] = useState<"site" | "upload">("site");
  // The chosen files are stored as a **copy**, not as `e.target.files`.
  //
  // `e.target.files` is a live FileList owned by the input element: holding a
  // reference to it in state is not the same as holding the files. Any re-render
  // that touches the input, or anything that clears the selection, empties the
  // list the state still points at — and the upload button, which reads
  // `files.length`, then shows as disabled with the filename visible in the field.
  // That is exactly the report: "the upload button is greyed and nothing happens".
  const [uploadForm, setUploadForm] = useState<{ files: File[]; source: string }>({
    files: [],
    source: "",
  });
  const fileInputRef = React.useRef<HTMLInputElement | null>(null);
  // Two-phase progress: bytes sent by the browser, then the server job's stage.
  const [uploadProgress, setUploadProgress] = useState<
    | { sent: number; total: number; phase: "sending" | "processing"; stage?: string; done?: number; total_items?: number }
    | null
  >(null);
  const [selected, setSelected] = useState<string[]>([]);
  // Which column the candidate table is ordered by. Default is newest-first,
  // which is what a curator opening a fresh crawl wants to look at.
  const [sort, setSort] = useState<{ key: SortKey; dir: "asc" | "desc" }>({
    key: "discovered_at",
    dir: "desc",
  });
  const [reason, setReason] = useState("");
  const [openDoc, setOpenDoc] = useState<string | null>(null);
  const [openContent, setOpenContent] = useState<Record<string, Document & { content_text?: string }>>({});
  // Metadata for the open document: what was received and what the pipeline
  // derived, fetched with the content rather than assembled from the list row,
  // which carries only the summary fields.
  const [openMeta, setOpenMeta] = useState<
    Record<
      string,
      {
        inherited: MetadataField[];
        created: MetadataField[];
        sources: Array<{
          site_id: string | null;
          site_name: string | null;
          url: string | null;
          first_seen_at?: string | null;
          last_seen_at?: string | null;
          reference_kind?: string | null;
        }>;
        site: string | null;
        graph: { entities_in_graph: number; entity_types: string[] };
      }
    >
  >({});
  const [siteForm, setSiteForm] = useState({
    name: "", url: "", discovery_mode: "one_shot", schedule: "", patterns: "", scope_depth: 2,
    document_hosts: "",
    crawl_profile: "polite",
    cf_access_client_id: "", cf_access_client_secret: "", cf_token_url: "",
  });
  const [editingSite, setEditingSite] = useState<string | null>(null);
  const [siteDraft, setSiteDraft] = useState({
    name: "", url: "", discovery_mode: "one_shot", schedule: "", patterns: "", scope_depth: 2,
    document_hosts: "",
    crawl_profile: "polite",
    cf_access_client_id: "", cf_access_client_secret: "", cf_token_url: "",
  });
  const [editingContent, setEditingContent] = useState<{ docId: string; text: string; title: string } | null>(null);
  const [runs, setRuns] = useState<DiscoveryRun[]>([]);
  const [openRunLog, setOpenRunLog] = useState<string | null>(null);
  const [lastCandidates, setLastCandidates] = useState<number | null>(null);
  const [activeRun, setActiveRun] = useState<string | null>(null);
  const [uploadLimits, setUploadLimits] = useState<{
    max_total_bytes: number;
    max_file_bytes: number;
    max_member_bytes?: number;
  } | null>(null);
  const [pipelineProgress, setPipelineProgress] = useState<{
    stage: string;
    done?: number;
    total?: number;
  } | null>(null);

  // Paging and server-side ordering. The list used to be fetched once, capped at
  // 200 server-side, and filtered and sorted in the browser — so a queue of 1494
  // candidates rendered 200 rows and looked complete, and a column sort reordered
  // only those 200. Both are now the server's job, and the header states how many
  // of how many are on screen.
  const PAGE_SIZE = 100;
  const [page, setPage] = useState(0);
  const [documentTotal, setDocumentTotal] = useState(0);
  const [corpus, setCorpus] = useState<{
    documents: number;
    ingested: number;
    candidate: number;
    linked_documents: number;
    unlinked_documents: number;
    documents_in_multiple_references: number;
    by_status: Record<string, number>;
  } | null>(null);

  const documentQuery = (overrides: { page?: number } = {}) => {
    const params = new URLSearchParams({
      limit: String(PAGE_SIZE),
      offset: String((overrides.page ?? page) * PAGE_SIZE),
      sort: sort.key,
      direction: sort.dir,
    });
    const effectiveStatus = statusFilter === "all" ? "" : statusFilter;
    if (effectiveStatus) params.set("status", effectiveStatus);
    if (siteFilter) params.set("site_id", siteFilter);
    return params.toString();
  };

  const loadDocuments = async (overrides: { page?: number } = {}) => {
    const data = await kbGet<{
      documents: Document[];
      total: number;
      offset: number;
      limited?: boolean;
    }>(`/instances/${instance.id}/documents?${documentQuery(overrides)}`);
    // A payload without `documents` (an older server, a proxy returning `{}`)
    // must render an empty table, not crash the whole workspace on
    // `documents.length`.
    setDocuments(data.documents ?? []);
    setDocumentTotal(data.total ?? (data.documents?.length ?? 0));
  };

  const load = async () => {
    setLoading(true);
    try {
      const [siteData, docData, runData] = await Promise.all([
        kbGet<{ sites: Site[]; totals: typeof corpus }>(`/instances/${instance.id}/sites`),
        kbGet<{ documents: Document[]; total: number }>(
          `/instances/${instance.id}/documents?${documentQuery()}`
        ),
        kbGet<{ runs: DiscoveryRun[] }>(`/instances/${instance.id}/discovery-runs?limit=50`),
      ]);
      setSites(siteData.sites);
      setCorpus(siteData.totals ?? null);
      // State the upload limit before someone spends minutes uploading
      // something that would be refused. Fetched with the rest rather than on
      // demand so the hint is there when the form opens.
      kbGet<{ limits: { max_total_bytes: number; max_file_bytes: number; max_member_bytes?: number } }>(
        `/instances/${instance.id}/documents/upload-limits`
      )
        .then((data) => setUploadLimits(data.limits))
        .catch(() => setUploadLimits(null));
      setDocuments(docData.documents ?? []);
      setDocumentTotal(docData.total ?? (docData.documents?.length ?? 0));
      setRuns(runData.runs);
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

  useEffect(() => {
    setStatusFilter(view === "candidates" ? "candidate" : "all");
  }, [view]);

  // Filters, ordering and paging are all server-side now, so each change refetches
  // the page rather than re-filtering an already-truncated list in the browser.
  // `filtered` below is the returned page; it no longer stands in for the corpus.
  useEffect(() => {
    loadDocuments().catch((err: any) => setError(err.message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instance.id, statusFilter, siteFilter, sort.key, sort.dir, page]);

  // The kind is authoritative from the API; the fallback keeps an older payload
  // (or a test fixture) working rather than silently filing every reference
  // under "website".
  const kindOf = (site: Site): "site" | "upload" =>
    site.kind ?? ((site.url || "").startsWith("upload:") ? "upload" : "site");
  const references = useMemo(
    () => sites.filter((site) => kindOf(site) === refKind),
    [sites, refKind]
  );
  const referenceCounts = useMemo(() => {
    const total = { documents: 0, ingested: 0 };
    // The visible kind only. Summing every reference while the heading says
    // "these N references" produced a total that matched neither the tab nor the
    // corpus — the arithmetic the user was right to distrust.
    references.forEach((site) => {
      total.documents += site.counts?.documents ?? 0;
      total.ingested += site.counts?.ingested ?? 0;
    });
    return total;
  }, [references]);

  // The server has already filtered, ordered and paged this list; re-filtering
  // it here would re-apply the same predicates to one page and, worse, re-sort
  // the page as if it were the whole set.
  const filtered = documents;
  const pageStart = page * PAGE_SIZE;
  const pageEnd = pageStart + filtered.length;

  // Select-all operates on the page, and says so. A separate action selects every
  // document matching the filter, because "reject all" after filtering to 1494
  // candidates is a statement about 1494 documents, not about the hundred that
  // happen to be visible.
  const selectable = useMemo(
    () => filtered.filter((doc) => doc.status === "candidate").map((doc) => doc.id),
    [filtered]
  );
  const allSelected = selectable.length > 0 && selectable.every((id) => selected.includes(id));
  const someSelected = selectable.some((id) => selected.includes(id)) && !allSelected;

  const selectEveryMatching = async () => {
    setBusy(true);
    setError(null);
    try {
      const params = new URLSearchParams();
      const effectiveStatus = statusFilter === "all" ? "" : statusFilter;
      if (effectiveStatus) params.set("status", effectiveStatus);
      if (siteFilter) params.set("site_id", siteFilter);
      const data = await kbGet<{ ids: string[]; total: number }>(
        `/instances/${instance.id}/documents/ids?${params.toString()}`
      );
      setSelected(data.ids);
      setNotice(
        `Selected all ${data.total} bound document(s) matching the filter — across every page, not just this one.`
      );
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const toggleSort = (key: SortKey) => {
    setPage(0);
    setSort((prev) =>
      prev.key === key
        ? { key, dir: prev.dir === "asc" ? "desc" : "asc" }
        : { key, dir: initialDirection(key) }
    );
  };

  const toggleAll = () =>
    setSelected((prev) => {
      if (allSelected) return prev.filter((id) => !selectable.includes(id));
      const next = new Set(prev);
      selectable.forEach((id) => next.add(id));
      return Array.from(next);
    });

  const run = async (fn: () => Promise<any>, success?: string) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await fn();
      if (success) setNotice(typeof result === "string" ? result : success);
      await load();
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const addSite = async (event: React.FormEvent) => {
    event.preventDefault();
    await run(
      () =>
        kbPost(`/instances/${instance.id}/sites`, {
          name: siteForm.name || siteForm.url,
          url: siteForm.url,
          discovery_mode: siteForm.discovery_mode,
          schedule: siteForm.discovery_mode === "recurring" ? siteForm.schedule || "weekly" : null,
          scope: {
            url_patterns: siteForm.patterns
              .split(",")
              .map((p) => p.trim())
              .filter(Boolean),
            max_depth: siteForm.scope_depth,
            document_hosts: siteForm.document_hosts,
            crawl_profile: siteForm.crawl_profile
              .split(",")
              .map((h) => h.trim())
              .filter(Boolean),
          },
          cf_access_client_id: siteForm.cf_access_client_id || null,
          cf_access_client_secret: siteForm.cf_access_client_secret || null,
          cf_token_url: siteForm.cf_token_url || null,
        }),
      "Reference site added."
    );
    setSiteForm({
      name: "", url: "", discovery_mode: "one_shot", schedule: "", patterns: "", scope_depth: 2,
      document_hosts: "", crawl_profile: "polite",
      cf_access_client_id: "", cf_access_client_secret: "", cf_token_url: "",
    });
  };

  /**
   * Upload files (or a zip of them) as an alternative to crawling a source.
   *
   * The files become candidates in one upload source, so they appear in the same
   * review queue and the same per-source filter as crawled documents. A zip is
   * expanded on the server; anything unreadable comes back by name rather than
   * vanishing, because a curator who uploaded forty files and got thirty-six has
   * no way to know which four are missing.
   */
  /**
   * Ingest → index → suggest, as a job.
   *
   * This is minutes on a real corpus, which is longer than the server will hold
   * a request — the same reason the upload became a job. Polling a stage means
   * the screen says "indexed 12 of 40" rather than showing a spinner that is
   * indistinguishable from a hung request.
   */
  const runPipeline = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    setPipelineProgress({ stage: "starting" });
    try {
      const started = await kbPost<{ job_id: string }>(
        `/instances/${instance.id}/pipeline?background=true`,
        {}
      );
      const job = await pollJob(
        started.job_id,
        (update) =>
          setPipelineProgress({
            stage: update.stage || "working",
            done: update.done,
            total: update.total,
          }),
        LONG_RUN
      );
      const detail = job?.detail || {};
      setNotice(
        `Pipeline finished: ${detail.ingested ?? 0} ingested, ${detail.indexed ?? 0} indexed, ` +
          `${detail.suggestions ?? 0} suggestion(s) created.`
      );
      await load();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setPipelineProgress(null);
      setBusy(false);
    }
  };

  /**
   * Upload files, with two different kinds of progress.
   *
   * The transfer is measured by the browser (bytes sent of bytes total) — the
   * only progress it can honestly report, and it matters because a multi-gigabyte
   * archive over a slow link takes minutes. Everything after the transfer —
   * expanding the archive, extracting text, hashing — happens in a background job
   * on the server, so it is polled from `jobs`, and a spinner alone would be
   * indistinguishable from a hang.
   */
  const uploadDocuments = async () => {
    // State first, the input second. If the selection somehow did not reach
    // state, the input still knows what is in it — so a click can never do
    // nothing at all.
    const chosen =
      uploadForm.files.length > 0
        ? uploadForm.files
        : Array.from(fileInputRef.current?.files ?? []);
    if (chosen.length === 0) {
      setError("Choose at least one file first — the file field above is still empty.");
      fileInputRef.current?.focus();
      return;
    }
    setError(null);
    setNotice(null);
    setBusy(true);
    setUploadProgress({ sent: 0, total: 0, phase: "sending" });
    const form = new FormData();
    chosen.forEach((file) => form.append("files", file));
    if (uploadForm.source.trim()) form.append("source_name", uploadForm.source.trim());
    try {
      const started = await kbUploadWithProgress<{
        job_id: string;
        files: string[];
        bytes_received: number;
        receive_seconds?: number;
        receive_mbps?: number | null;
      }>(`/instances/${instance.id}/documents/upload`, form, (sent, total) =>
        setUploadProgress({ sent, total, phase: "sending" })
      );
      setUploadProgress({ sent: started.bytes_received, total: started.bytes_received, phase: "processing" });

      const finished = await pollJob(started.job_id, (job) =>
        setUploadProgress({
          sent: started.bytes_received,
          total: started.bytes_received,
          phase: "processing",
          stage: job.stage || "processing",
          done: job.done,
          total_items: job.total,
        })
      );

      const detail = finished?.detail || {};
      const parts = [
        `${detail.imported ?? 0} candidate(s) added from ${detail.site?.name || "upload"}`,
        // The achieved rate, reported by the server rather than guessed from the
        // browser's clock: it is what distinguishes a slow link from a slow
        // import, and it is the number to quote when asking why.
        started.receive_mbps
          ? `transferred ${formatBytes(started.bytes_received)} at ${started.receive_mbps} MB/s`
          : "",
        detail.duplicates ? `${detail.duplicates} duplicate(s) skipped` : "",
        // Not "imported": nothing new entered the registry, but documents whose
        // original had never been kept were re-converted from the file just
        // uploaded — the one action that repairs them.
        detail.upgraded ? `${detail.upgraded} re-converted with structure` : "",
        detail.unreadable?.length ? `${detail.unreadable.length} unreadable` : "",
        detail.problems?.length ? `${detail.problems.length} problem(s)` : "",
      ].filter(Boolean);
      setNotice(parts.join(", ") + ".");
      setUploadForm({ files: [], source: uploadForm.source });
      if (fileInputRef.current) fileInputRef.current.value = "";
      await load();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setUploadProgress(null);
      setBusy(false);
    }
  };

  /**
   * Poll a job until it finishes.
   *
   * Gives up after `timeoutMs` and says so rather than polling forever: a job
   * whose worker died is marked failed at startup, but a browser left open on a
   * closed tab should not spin indefinitely either.
   */
  const pollJob = async (
    jobId: string,
    onTick?: (job: any) => void,
    { intervalMs = 1500, timeoutMs = 30 * 60 * 1000 } = {}
  ): Promise<any> => {
    // The timeout only stops *polling*, never the work: the job runs on the
    // server regardless. It exists so a closed tab stops spinning. A pipeline
    // over thousands of documents legitimately runs for hours, so the callers
    // that follow one pass LONG_RUN below.
    const deadline = Date.now() + timeoutMs;
    for (;;) {
      const { job } = await kbGet<{ job: any }>(`/instances/${instance.id}/jobs/${jobId}`);
      onTick?.(job);
      if (job.status === "complete") return job;
      if (job.status === "failed") throw new Error(job.error || "The job failed.");
      if (Date.now() > deadline) {
        throw new Error(
          "This is taking longer than expected. The job continues on the server — reload to check on it."
        );
      }
      await new Promise((resolve) => window.setTimeout(resolve, intervalMs));
    }
  };

  /**
   * Reattach to a job already running on the server.
   *
   * Work runs in a server thread, so changing page never stopped it — but the
   * interface forgot it existed, and a curator who came back saw no sign that
   * anything was happening. This looks for a live job on mount and on every
   * instance change, and follows it to completion.
   *
   * It matters most after the progress fix: the bar used to sit at "0 of 2675"
   * for hours during ingestion, which is indistinguishable from a hang, and it
   * was the only thing on screen. Now the stage line says which document is being
   * read, and leaving and returning keeps it visible.
   */
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await kbGet<{ jobs: any[] }>(`/instances/${instance.id}/jobs?limit=5`);
        const live = (data.jobs || []).find(
          (job) => job.status === "running" || job.status === "queued"
        );
        if (!live || cancelled) return;
        setPipelineProgress({ stage: live.stage || "running", done: live.done, total: live.total });
        await pollJob(
          live.id,
          (job) =>
            setPipelineProgress({
              stage: job.stage || "running",
              done: job.done,
              total: job.total,
            }),
          LONG_RUN
        );
        if (cancelled) return;
        setNotice("The background run on the server finished.");
        setPipelineProgress(null);
        await load();
      } catch {
        // A job that ended while we were attaching, or no job at all: not an error.
        if (!cancelled) setPipelineProgress(null);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instance.id]);

  /**
   * Start discovery and watch the job.
   *
   * The request returns immediately now: a polite crawl of a real site takes
   * minutes, so the run is a background job and this polls its progress. Crawling
   * continues if the curator navigates away, which is the point of making it a job.
   */
  const startDiscovery = async (site: Site) => {
    setError(null);
    setNotice(null);
    setLastCandidates(null);
    try {
      const started = await kbPost<{ run_id: string; status: string }>(
        `/instances/${instance.id}/sites/${site.id}/discover`,
        {}
      );
      const runId = started.run_id;
      setActiveRun(runId);

      for (let attempt = 0; attempt < 600; attempt += 1) {
        await new Promise((resolve) => setTimeout(resolve, 3000));
        const poll = await kbGet<{ run: any }>(
          `/instances/${instance.id}/discovery-runs/${runId}`
        );
        const job = poll.run;
        if (job.status === "running" || job.status === "queued") {
          setNotice(
            `Crawling “${site.name}”: ${job.chunks || 0} chunk(s), ${job.created || 0} new, ` +
              `${job.remaining || 0} URL(s) queued…`
          );
          continue;
        }

        await load();
        await onChanged();
        setActiveRun(null);
        setLastCandidates(job.created || 0);
        const detail = (job.report?.errors || [])[0];
        setNotice(
          `Discovery ${job.outcome}` +
            (job.created ? `: ${job.created} new candidate(s)` : "") +
            (job.updated ? `, ${job.updated} updated` : "") +
            (job.duplicates ? `, ${job.duplicates} unchanged` : "") +
            (job.status === "interrupted" ? " — the process restarted during the run" : "") +
            (detail ? `. ${detail}` : ".")
        );
        return;
      }
      setActiveRun(null);
      setError("Discovery is still running; check the run log in a moment.");
    } catch (err: any) {
      setActiveRun(null);
      setError(err.message);
    }
  };

  const saveSite = async (site: Site) => {
    // An upload has no crawl settings to save. Sending them would write a
    // scope, a schedule and a crawl profile that no code path will ever read,
    // and the edit form no longer shows them either.
    if (kindOf(site) === "upload") {
      await run(
        () => kbPatch(`/instances/${instance.id}/sites/${site.id}`, { name: siteDraft.name }),
        "Reference renamed."
      );
      setEditingSite(null);
      return;
    }
    const patterns = siteDraft.patterns
      .split(",")
      .map((pattern) => pattern.trim())
      .filter(Boolean);
    const documentHosts = siteDraft.document_hosts
      .split(",")
      .map((host) => host.trim())
      .filter(Boolean);
    await run(
      () =>
        kbPatch(`/instances/${instance.id}/sites/${site.id}`, {
          name: siteDraft.name,
          url: siteDraft.url,
          discovery_mode: siteDraft.discovery_mode,
          schedule: siteDraft.discovery_mode === "recurring" ? siteDraft.schedule || null : null,
          // `crawl_profile` is a top-level field on this site, not a scope entry:
          // sent inside `scope` it was validated, accepted and then never read.
          crawl_profile: siteDraft.crawl_profile,
          scope: {
            ...(patterns.length ? { url_patterns: patterns } : {}),
            max_depth: siteDraft.scope_depth,
            // A list, not the raw comma string: discovery iterates this value,
            // so a string was iterated character by character and matched no host.
            document_hosts: documentHosts,
          },
          cf_access_client_id: siteDraft.cf_access_client_id || null,
          cf_token_url: siteDraft.cf_token_url || null,
          // Omitted when blank: the stored secret is kept, never echoed back.
          ...(siteDraft.cf_access_client_secret
            ? { cf_access_client_secret: siteDraft.cf_access_client_secret }
            : {}),
        }),
      "Reference updated."
    );
    setEditingSite(null);
  };

  const saveContent = async () => {
    if (!editingContent) return;
    const { docId, text, title } = editingContent;
    await run(
      () =>
        kbPatch(`/instances/${instance.id}/documents/${docId}/content`, {
          content_text: text,
          title: title || undefined,
        }),
      "Source text saved as a new version. It must be re-ingested for the change to reach the graph."
    );
    setEditingContent(null);
    setOpenContent((prev) => {
      const next = { ...prev };
      delete next[docId];
      return next;
    });
  };

  const decide = async (doc: Document, decision: "validated" | "rejected" | "candidate") => {
    const why = decision === "rejected" ? window.prompt("Reason for rejection (kept in the registry history):", reason) : null;
    if (decision === "rejected" && why === null) return;
    await run(
      () => kbPatch(`/instances/${instance.id}/documents/${doc.id}`, { decision, reason: why || undefined }),
      `Document marked ${decision}.`
    );
  };

  const bulk = async (decision: "validated" | "rejected") => {
    if (selected.length === 0) {
      setError("Select at least one candidate first.");
      return;
    }
    const why = decision === "rejected" ? window.prompt("Reason for rejecting the selected documents:", reason) : null;
    if (decision === "rejected" && why === null) return;
    await run(
      () =>
        kbPost(`/instances/${instance.id}/documents/bulk`, {
          document_ids: selected,
          decision,
          reason: why || undefined,
        }),
      `${selected.length} document(s) marked ${decision}.`
    );
    setSelected([]);
  };

  const toggleDoc = async (doc: Document) => {
    if (openDoc === doc.id) {
      setOpenDoc(null);
      return;
    }
    setOpenDoc(doc.id);
    if (!openContent[doc.id]) {
      try {
        const data = await kbGet<{
          document: Document & { content_text?: string };
          metadata: {
            inherited: MetadataField[];
            created: MetadataField[];
            sources: Array<{
              site_id: string | null;
              site_name: string | null;
              url: string | null;
              first_seen_at?: string | null;
              last_seen_at?: string | null;
              reference_kind?: string | null;
            }>;
            site: string | null;
            graph: { entities_in_graph: number; entity_types: string[] };
          };
        }>(`/instances/${instance.id}/documents/${doc.id}`);
        setOpenContent((prev) => ({ ...prev, [doc.id]: data.document }));
        if (data.metadata) {
          setOpenMeta((prev) => ({ ...prev, [doc.id]: data.metadata }));
        }
      } catch (err: any) {
        setError(err.message);
      }
    }
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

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

      {lastCandidates !== null && lastCandidates > 0 && (
        <div className="ds-alert ds-alert--info" role="status">
          <i className="fa-solid fa-inbox" aria-hidden="true" />
          <div style={{ flex: 1 }}>
            <p className="ds-alert__title">
              {lastCandidates} new document{lastCandidates === 1 ? "" : "s"} surfaced
            </p>
            <p className="ds-alert__body">
              They are in the registry as <strong>candidates</strong>. Nothing is ingested until you
              review and validate them.
            </p>
          </div>
          {onGoToTab && (
            <button type="button" className="ds-btn ds-btn--brand ds-btn--sm" onClick={() => onGoToTab("registry")}>
              Review in registry
            </button>
          )}
        </div>
      )}

      {view === "sites" && (
        <>
          {/* Two kinds of reference, two tabs. A website has crawl settings and
              discovery runs; an uploaded file set has neither, so one shared form
              forced both to show fields that did not apply to them. */}
          <div className="ds-tabs" role="tablist" aria-label="Reference kind">
            <button
              type="button"
              role="tab"
              className="ds-tab"
              aria-selected={refKind === "site"}
              onClick={() => setRefKind("site")}
            >
              <i className="fa-solid fa-globe" aria-hidden="true" /> Websites{" "}
              <span className="ds-field__hint">
                {sites.filter((item) => kindOf(item) === "site").length}
              </span>
            </button>
            <button
              type="button"
              role="tab"
              className="ds-tab"
              aria-selected={refKind === "upload"}
              onClick={() => setRefKind("upload")}
            >
              <i className="fa-solid fa-file-arrow-up" aria-hidden="true" /> File dumps{" "}
              <span className="ds-field__hint">
                {sites.filter((item) => kindOf(item) === "upload").length}
              </span>
            </button>
          </div>

          {refKind === "site" && (
          <form className="ds-card" onSubmit={addSite}>
            <div className="ds-card__header">
              <h2 className="ds-card__title">Reference websites</h2>
              <p className="ds-card__description">
                Step one of the registry wizard: declare a trusted source. Discovery can run once or on a
                recurring schedule; duplicates are detected by content hash, never by URL.
              </p>
              <p className="ds-field__hint" style={{ marginBottom: 0 }}>
                Discovery only <em>proposes</em> documents. Everything it surfaces enters the registry as a{" "}
                <strong>candidate</strong> and is never ingested automatically — validation is your decision,
                on the Candidates tab.
              </p>
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
              <div className="ds-field">
                <label>Name</label>
                <input value={siteForm.name} onChange={(e) => setSiteForm({ ...siteForm, name: e.target.value })} placeholder="UNHCR Operations" />
              </div>
              <div className="ds-field">
                <label>URL</label>
                <input value={siteForm.url} onChange={(e) => setSiteForm({ ...siteForm, url: e.target.value })} placeholder="https://…" required />
              </div>
              <div className="ds-field">
                <label>Discovery mode</label>
                <select value={siteForm.discovery_mode} onChange={(e) => setSiteForm({ ...siteForm, discovery_mode: e.target.value })}>
                  <option value="one_shot">One-shot</option>
                  <option value="recurring">Recurring</option>
                </select>
              </div>
              <div className="ds-field">
                <label>Schedule {siteForm.discovery_mode !== "recurring" && <span className="ds-field__hint">recurring only</span>}</label>
                <select value={siteForm.schedule} onChange={(e) => setSiteForm({ ...siteForm, schedule: e.target.value })} disabled={siteForm.discovery_mode !== "recurring"}>
                  <option value="">—</option>
                  <option value="daily">Daily</option>
                  <option value="weekly">Weekly</option>
                  <option value="monthly">Monthly</option>
                </select>
              </div>
              <div className="ds-field">
                <label>URL patterns <span className="ds-field__hint">comma separated, optional</span></label>
                <input value={siteForm.patterns} onChange={(e) => setSiteForm({ ...siteForm, patterns: e.target.value })} placeholder="*kenya*, /reports/*" />
              </div>
              <div className="ds-field">
                <label>Crawl depth</label>
                <select
                  value={String(siteForm.scope_depth)}
                  onChange={(e) => setSiteForm({ ...siteForm, scope_depth: Number(e.target.value) })}
                >
                  <option value="0">Seed page only</option>
                  <option value="1">Seed + its links</option>
                  <option value="2">Two levels deep (default)</option>
                </select>
                <span className="ds-field__hint">Sitemaps are always read, whatever the depth.</span>
              </div>
              <div className="ds-field">
                <label>
                  Document hosts <span className="ds-field__hint">optional, comma separated</span>
                </label>
                <input
                  value={siteForm.document_hosts}
                  onChange={(e) => setSiteForm({ ...siteForm, document_hosts: e.target.value })}
                  placeholder="data.example.org, cdn.example.org"
                />
                <span className="ds-field__hint">
                  Documents are collected from this site and its own subdomains automatically. Add any
                  other host a PDF is served from — a CDN or data portal.
                </span>
              </div>
              <div className="ds-field">
                <label>
                  Crawl profile{" "}
                  <span className="ds-field__hint">how hard this site is fetched</span>
                </label>
                <select
                  value={siteForm.crawl_profile}
                  onChange={(e) => setSiteForm({ ...siteForm, crawl_profile: e.target.value })}
                >
                  <option value="polite">Polite — identifies itself, low rate</option>
                  <option value="standard">Standard — browser headers, keeps cookies</option>
                  <option value="aggressive">Aggressive — published interfaces first, retries, HTTP/2</option>
                </select>
                <span className="ds-field__hint">
                  Aggressive mines feeds, sitemaps and structured data before crawling. It
                  never solves a CAPTCHA, rotates proxies, or cycles user-agents: if a site
                  still refuses, use a Cloudflare service token or ask the publisher.
                </span>
              </div>
            </div>

            <details style={{ marginBottom: "var(--space-3)" }}>
              <summary style={{ cursor: "pointer", fontWeight: 600 }}>
                Cloudflare Access <span className="ds-field__hint" style={{ display: "inline" }}>only if the site is protected</span>
              </summary>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)", marginTop: "var(--space-2)" }}>
                <div className="ds-field">
                  <label>Client ID</label>
                  <input
                    value={siteForm.cf_access_client_id}
                    onChange={(e) => setSiteForm({ ...siteForm, cf_access_client_id: e.target.value })}
                    placeholder="….access"
                    autoComplete="off"
                  />
                </div>
                <div className="ds-field">
                  <label>Client secret</label>
                  <input
                    type="password"
                    value={siteForm.cf_access_client_secret}
                    onChange={(e) => setSiteForm({ ...siteForm, cf_access_client_secret: e.target.value })}
                    placeholder="service token secret"
                    autoComplete="new-password"
                  />
                </div>
                <div className="ds-field">
                  <label>Token URL <span className="ds-field__hint">optional, OAuth2</span></label>
                  <input
                    value={siteForm.cf_token_url}
                    onChange={(e) => setSiteForm({ ...siteForm, cf_token_url: e.target.value })}
                    placeholder="https://<team>.cloudflareaccess.com/cdn-cgi/access/cfaccess"
                  />
                </div>
              </div>
              <p className="ds-field__hint" style={{ marginTop: 0 }}>
                Sent as a Cloudflare service token (<code>CF-Access-Client-Id</code> / <code>-Secret</code>). If a
                token URL is set, an OAuth2 bearer token is also requested and sent. The secret is stored but never
                returned.
              </p>
            </details>

            <button type="submit" className="ds-btn ds-btn--primary" disabled={busy}>
              <i className="fa-solid fa-plus" aria-hidden="true" /> Add website
            </button>
          </form>
          )}

          {refKind === "upload" && (
          <section className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">Upload a file dump</h2>
              <p className="ds-card__description">
                The alternative when you already hold the files: a single report, a batch, or a zip of
                many. Uploaded files enter the registry as <strong>candidates</strong> against one
                source, so they are reviewed and filtered exactly like crawled ones.
              </p>
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(16rem, 1fr))", gap: "var(--space-2)" }}>
              <div className="ds-field">
                <label>Files or a zip</label>
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  onChange={(e) =>
                    setUploadForm({
                      ...uploadForm,
                      files: Array.from(e.target.files ?? []),
                    })
                  }
                  accept=".pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.csv,.txt,.md,.json,.xml,.html,.htm,.rtf,.epub,.ods,.zip"
                />
                <span className="ds-field__hint">
                  A zip is expanded and each document becomes its own candidate. macOS junk and
                  unsupported files are skipped and reported.
                </span>
                {/* Show the selection. Without this, "nothing happened" is
                    indistinguishable from "the file was not accepted". */}
                {uploadForm.files.length === 0 ? (
                  <span className="ds-field__hint" data-testid="upload-selection">
                    No file chosen yet.
                  </span>
                ) : (
                  <div className="ds-field__hint" data-testid="upload-selection">
                    <strong>{uploadForm.files.length} file(s) ready:</strong>
                    <ul style={{ margin: "2px 0 0", paddingLeft: "1.1rem" }}>
                      {uploadForm.files.map((file, index) => (
                        <li key={`${file.name}-${index}`}>
                          {file.name} <span>({formatBytes(file.size)})</span>
                        </li>
                      ))}
                    </ul>
                    <button
                      type="button"
                      className="ds-btn ds-btn--ghost ds-btn--sm"
                      onClick={() => {
                        setUploadForm({ ...uploadForm, files: [] });
                        if (fileInputRef.current) fileInputRef.current.value = "";
                      }}
                    >
                      Clear selection
                    </button>
                  </div>
                )}
              </div>
              <div className="ds-field">
                <label>
                  Source name <span className="ds-field__hint">optional</span>
                </label>
                <input
                  value={uploadForm.source}
                  onChange={(e) => setUploadForm({ ...uploadForm, source: e.target.value })}
                  placeholder="Partner evaluations 2024"
                />
                <span className="ds-field__hint">
                  Groups this batch under one source. Reuse a name to add to it; leave blank to use
                  “Uploaded documents”.
                </span>
              </div>
            </div>
            {(() => {
              // Checked before the transfer, not after it. A 5 GB archive takes
              // minutes to send; discovering at the end that it was always going
              // to be refused is the worst possible order.
              const total = uploadForm.files.reduce((sum, file) => sum + file.size, 0);
              const tooBigFile = uploadLimits
                ? uploadForm.files.find((file) => file.size > uploadLimits.max_file_bytes)
                : undefined;
              const tooBigTotal =
                uploadLimits && total > uploadLimits.max_total_bytes ? total : undefined;
              const blocking = tooBigFile || tooBigTotal;
              return (
                <>
                  <div
                    style={{
                      marginTop: "var(--space-3)",
                      paddingTop: "var(--space-3)",
                      borderTop: "var(--border-width) solid var(--color-border)",
                      display: "flex",
                      flexWrap: "wrap",
                      gap: "var(--space-2)",
                      alignItems: "center",
                    }}
                  >
                    <button
                      type="button"
                      className="ds-btn ds-btn--primary"
                      onClick={uploadDocuments}
                      // Enabled unless something is already running, or the
                      // selection provably cannot succeed. The reason is always
                      // stated next to it — a disabled control with no
                      // explanation is the failure this card kept having.
                      disabled={busy || Boolean(blocking)}
                    >
                      <i className="fa-solid fa-arrow-up-from-bracket" aria-hidden="true" />{" "}
                      {busy
                        ? "Uploading…"
                        : uploadForm.files.length
                        ? `Upload ${uploadForm.files.length} file(s) and create the source`
                        : "Upload and create the source"}
                    </button>
                    <span className="ds-field__hint" style={{ margin: 0 }}>
                      {uploadForm.files.length === 0
                        ? "Choose a file above to enable this."
                        : `Sends ${formatBytes(total)}${
                            uploadLimits
                              ? ` · limit ${formatBytes(uploadLimits.max_total_bytes)}`
                              : ""
                          }`}
                    </span>
                  </div>

                  {tooBigFile && (
                    <p className="ds-field__error" role="alert">
                      <strong>{tooBigFile.name}</strong> is {formatBytes(tooBigFile.size)},
                      over the {formatBytes(uploadLimits!.max_file_bytes)} limit for one uploaded
                      file. Split the archive and upload it in parts.
                    </p>
                  )}
                  {!tooBigFile && tooBigTotal && (
                    <p className="ds-field__error" role="alert">
                      The selection is {formatBytes(tooBigTotal)}, over the{" "}
                      {formatBytes(uploadLimits!.max_total_bytes)} limit for one upload. Upload it
                      in parts.
                    </p>
                  )}
                </>
              );
            })()}

            {uploadProgress && (
              <div role="status" aria-live="polite" style={{ marginTop: "var(--space-2)" }}>
                {(() => {
                  // Phase one is bytes on the wire; phase two is the server job,
                  // whose total is documents, not bytes. Labelling which is which
                  // matters — a bar that jumps from "100% sent" back to "0 of 40
                  // files" reads as a restart unless it says so.
                  const sending = uploadProgress.phase === "sending";
                  const percent = sending
                    ? uploadProgress.total
                      ? Math.min(100, Math.round((uploadProgress.sent / uploadProgress.total) * 100))
                      : 0
                    : uploadProgress.total_items
                    ? Math.min(100, Math.round(((uploadProgress.done ?? 0) / uploadProgress.total_items) * 100))
                    : null;
                  return (
                    <>
                      <progress
                        value={percent ?? 0}
                        max={100}
                        style={{ width: "100%", height: "0.6rem" }}
                        aria-label={sending ? "Upload progress" : "Processing progress"}
                      />
                      <span className="ds-field__hint">
                        {sending
                          ? `Sending ${formatBytes(uploadProgress.sent)} of ${formatBytes(uploadProgress.total)}`
                          : `${uploadProgress.stage || "processing"}${
                              uploadProgress.total_items
                                ? ` — ${uploadProgress.done ?? 0} of ${uploadProgress.total_items}`
                                : ""
                            }`}
                      </span>
                    </>
                  );
                })()}
              </div>
            )}
          </section>
          )}

          <section className="ds-card">
            <div className="ds-card__header">
              <h2 className="ds-card__title">
                {refKind === "site" ? "Declared websites" : "Declared file dumps"}
              </h2>
              <p className="ds-card__description">
                {refKind === "site"
                  ? "Run discovery per website, refresh it, or remove the declaration. Removing a reference keeps its documents."
                  : "Each dump is a group of uploaded files. Add more files to a dump by uploading again with the same source name. Removing a reference keeps its documents."}
              </p>
              <p className="ds-field__hint" style={{ marginBottom: 0 }}>
                {corpus ? (
                  <>
                    The knowledge base holds <strong>{corpus.documents}</strong> document(s) —{" "}
                    {corpus.by_status?.candidate ?? 0} candidate, {corpus.ingested} ingested.{" "}
                    These {references.length} reference(s) account for{" "}
                    <strong>{referenceCounts.documents}</strong> document link(s)
                    {corpus.unlinked_documents > 0
                      ? `, and ${corpus.unlinked_documents} document(s) belong to no reference`
                      : ""}
                    .
                    {corpus.documents_in_multiple_references > 0
                      ? ` A document can belong to several references, so the per-reference counts add up to more than the corpus: ${corpus.documents_in_multiple_references} document(s) are linked from more than one.`
                      : ""}
                  </>
                ) : (
                  <>
                    {referenceCounts.documents} document link(s) across {sites.length}{" "}
                    reference(s).
                  </>
                )}
              </p>
            </div>
            {references.length === 0 ? (
              <p className="ds-field__hint">
                {refKind === "site"
                  ? "No reference website declared yet."
                  : "No file dump uploaded yet."}
              </p>
            ) : (
              <div className="ds-table-wrap">
                <table className="ds-table ds-table--stack">
                  <thead>
                    <tr>
                      <th scope="col">Reference</th>
                      {refKind === "site" ? (
                        <>
                          <th scope="col">Mode</th>
                          <th scope="col">Last discovery</th>
                        </>
                      ) : (
                        <th scope="col">Last added</th>
                      )}
                      <th scope="col">Documents</th>
                      <th scope="col">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {references.map((site) => (
                      <React.Fragment key={site.id}>
                        <tr>
                          <td data-label="Reference">
                            <strong>{site.name}</strong>
                            <div className="ds-field__hint">
                              {kindOf(site) === "upload"
                                ? "uploaded files"
                                : site.url}
                            </div>
                            {Array.isArray(site.scope?.url_patterns) && site.scope.url_patterns.length > 0 && (
                              <div className="ds-field__hint">patterns: {site.scope.url_patterns.join(", ")}</div>
                            )}
                            {site.cloudflare_effective && (
                              <div className="ds-field__hint">
                                <i className="fa-solid fa-lock" aria-hidden="true" /> Cloudflare Access
                                {site.cloudflare_source === "deployment" ? " (deployment credential)" : " configured"}
                              </div>
                            )}
                          </td>
                          {refKind === "site" ? (
                            <>
                              <td data-label="Mode">
                                <span className="ds-badge">{site.discovery_mode}</span>
                                {site.schedule && <span className="ds-field__hint">{site.schedule}</span>}
                              </td>
                              <td data-label="Last discovery">
                                {(() => {
                                  const siteRuns = runs.filter((item) => item.site_id === site.id);
                                  const latest = siteRuns[0];
                                  if (!latest) {
                                    return <span className="ds-field__hint">never</span>;
                                  }
                                  const meta = OUTCOME_LABEL[latest.outcome] || OUTCOME_LABEL.ok;
                                  return (
                                    <>
                                      <div>{formatDate(latest.started_at)}</div>
                                      <span className={`ds-badge ${meta.tone}`} title={meta.hint}>
                                        {meta.text}
                                      </span>
                                      <button
                                        type="button"
                                        className="ds-btn ds-btn--ghost ds-btn--sm"
                                        aria-expanded={openRunLog === site.id}
                                        onClick={() => setOpenRunLog(openRunLog === site.id ? null : site.id)}
                                      >
                                        Log ({siteRuns.length})
                                      </button>
                                    </>
                                  );
                                })()}
                              </td>
                            </>
                          ) : (
                            <td data-label="Last added">
                              {site.last_activity_at ? (
                                <span>{formatDate(site.last_activity_at)}</span>
                              ) : (
                                <span className="ds-field__hint">never</span>
                              )}
                            </td>
                          )}
                          {/* Yield, not just existence: a reference that has
                              produced 400 documents of which 3 were ingested is
                              a different situation from one that produced 3. */}
                          <td data-label="Documents">
                            <span className="ds-badge">{site.counts?.documents ?? 0}</span>
                            <div className="ds-field__hint">
                              {site.counts?.ingested ?? 0} ingested
                              {site.counts?.candidate ? ` · ${site.counts.candidate} candidate` : ""}
                            </div>
                          </td>
                          <td data-label="Actions">
                            <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap" }}>
                              {(site.url || "").startsWith("upload:") ? (
                                // An upload source has no URL to crawl; offering
                                // the button would promise an action that must fail.
                                <span className="ds-field__hint">uploaded files</span>
                              ) : (
                                <button
                                  type="button"
                                  className="ds-btn ds-btn--secondary ds-btn--sm"
                                  onClick={() => startDiscovery(site)}
                                  disabled={busy || activeRun !== null}
                                >
                                  {activeRun ? "Crawling…" : "Refresh discovery"}
                                </button>
                              )}
                              <button
                                type="button"
                                className="ds-btn ds-btn--ghost ds-btn--sm"
                                aria-expanded={editingSite === site.id}
                                onClick={() => {
                                  if (editingSite === site.id) {
                                    setEditingSite(null);
                                    return;
                                  }
                                  setEditingSite(site.id);
                                  setSiteDraft({
                                    name: site.name,
                                    url: site.url,
                                    discovery_mode: site.discovery_mode,
                                    schedule: site.schedule ?? "",
                                    patterns: (site.scope?.url_patterns || []).join(", "),
                                    scope_depth: Number(site.scope?.max_depth ?? 2),
                                    document_hosts: (site.scope?.document_hosts || []).join(", "),
                                    crawl_profile: site.crawl_profile || "polite",
                                    cf_access_client_id: site.cf_access_client_id || "",
                                    cf_access_client_secret: "",
                                    cf_token_url: site.cf_token_url || "",
                                  });
                                }}
                              >
                                {editingSite === site.id ? "Close" : "Edit"}
                              </button>
                              <button
                                type="button"
                                className="ds-btn ds-btn--danger ds-btn--sm"
                                onClick={() => run(() => kbDelete(`/instances/${instance.id}/sites/${site.id}`), "Reference removed. Its documents are kept.")}
                              >
                                Remove
                              </button>
                            </div>
                          </td>
                        </tr>
                        {openRunLog === site.id && (() => {
                          const siteRuns = runs.filter((item) => item.site_id === site.id);
                          return (
                            <tr>
                              <td colSpan={refKind === "site" ? 5 : 4}>
                                <div style={{ padding: "var(--space-2) 0" }}>
                                  <p className="ds-field__hint" style={{ marginTop: 0 }}>
                                    Every discovery attempt is recorded, including the ones that surfaced
                                    nothing — that is how a silent failure is told apart from a quiet week.
                                  </p>
                                  {siteRuns.length === 0 ? (
                                    <p className="ds-field__hint">No runs recorded yet.</p>
                                  ) : (
                                    <div className="ds-table-wrap">
                                      <table className="ds-table ds-table--stack">
                                        <thead>
                                          <tr>
                                            <th scope="col">When</th>
                                            <th scope="col">Trigger</th>
                                            <th scope="col">Outcome</th>
                                            <th scope="col">Found</th>
                                            <th scope="col">Details</th>
                                          </tr>
                                        </thead>
                                        <tbody>
                                          {siteRuns.slice(0, 8).map((item) => {
                                            const meta = OUTCOME_LABEL[item.outcome] || OUTCOME_LABEL.ok;
                                            const report = item.report || {};
                                            const detail = [
                                              `${item.fetched} fetched`,
                                              item.chunks ? `${item.chunks} chunk(s)` : null,
                                              item.status === "running" && item.remaining
                                                ? `${item.remaining} URL(s) queued`
                                                : null,
                                              report.seed_status ? `seed HTTP ${report.seed_status}` : null,
                                              report.links_found != null ? `${report.links_found} links` : null,
                                              report.sitemap_urls ? `${report.sitemap_urls} sitemap URL(s)` : null,
                                              report.document_candidates != null
                                                ? `${report.document_candidates} document(s)`
                                                : null,
                                              report.documents_queued != null
                                                ? `${report.documents_queued} queued`
                                                : null,
                                              item.blocked ? `${item.blocked} blocked` : null,
                                              item.robots_denied ? `${item.robots_denied} robots-denied` : null,
                                              report.offsite_redirects
                                                ? `${report.offsite_redirects} off-site redirect(s) skipped`
                                                : null,
                                              report.offsite_documents_skipped
                                                ? `${report.offsite_documents_skipped} document(s) on other hosts`
                                                : null,
                                              item.duration_ms ? `${item.duration_ms} ms` : null,
                                            ]
                                              .filter(Boolean)
                                              .join(" · ");
                                            const redirect = report.redirect_off_site;
                                            const firstError = (report.errors || [])[0];
                                            return (
                                              <tr key={item.id}>
                                                <td data-label="When">{formatDate(item.started_at)}</td>
                                                <td data-label="Trigger">{item.trigger}</td>
                                                <td data-label="Outcome">
                                                  <span className={`ds-badge ${meta.tone}`}>{meta.text}</span>
                                                  {item.status === "running" && (
                                                    <span className="ds-badge ds-badge--info" style={{ marginLeft: "var(--space-1)" }}>
                                                      running
                                                    </span>
                                                  )}
                                                  {item.status === "interrupted" && (
                                                    <span className="ds-badge ds-badge--danger" style={{ marginLeft: "var(--space-1)" }}>
                                                      interrupted
                                                    </span>
                                                  )}
                                                  <div className="ds-field__hint">{meta.hint}</div>
                                                </td>
                                                <td data-label="Found">
                                                  {item.created} new · {item.updated} updated · {item.duplicates} unchanged
                                                </td>
                                                <td data-label="Details">
                                                  <span className="ds-field__hint">{detail || "—"}</span>
                                                  {redirect && (
                                                    <div className="ds-field__hint">
                                                      declared <code>{redirect.from}</code> → resolved to{" "}
                                                      <code>{redirect.to}</code>
                                                    </div>
                                                  )}
                                                  {firstError && (
                                                    <div className="ds-field__hint" style={{ color: "var(--color-danger)" }}>
                                                      {firstError}
                                                    </div>
                                                  )}
                                                </td>
                                              </tr>
                                            );
                                          })}
                                        </tbody>
                                      </table>
                                    </div>
                                  )}
                                </div>
                              </td>
                            </tr>
                          );
                        })()}

                        {editingSite === site.id && (
                          <tr>
                            <td colSpan={refKind === "site" ? 5 : 4}>
                              <form
                                onSubmit={async (event) => {
                                  event.preventDefault();
                                  await saveSite(site);
                                }}
                                style={{ padding: "var(--space-2) 0" }}
                                aria-label={`Edit ${site.name}`}
                              >
                                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))", gap: "var(--space-2)" }}>
                                  <div className="ds-field">
                                    <label>Name</label>
                                    <input value={siteDraft.name} onChange={(e) => setSiteDraft({ ...siteDraft, name: e.target.value })} />
                                  </div>
                                  {/* Crawl settings belong to a website. An upload has
                                      no URL to fetch, no schedule and no scope, and
                                      showing those fields invites a curator to set
                                      values nothing will ever read. */}
                                  {kindOf(site) === "site" && (
                                  <>
                                  <div className="ds-field">
                                    <label>URL</label>
                                    <input value={siteDraft.url} onChange={(e) => setSiteDraft({ ...siteDraft, url: e.target.value })} required />
                                  </div>
                                  <div className="ds-field">
                                    <label>Discovery mode</label>
                                    <select value={siteDraft.discovery_mode} onChange={(e) => setSiteDraft({ ...siteDraft, discovery_mode: e.target.value })}>
                                      <option value="one_shot">One-shot</option>
                                      <option value="recurring">Recurring</option>
                                    </select>
                                  </div>
                                  <div className="ds-field">
                                    <label>Schedule</label>
                                    <select
                                      value={siteDraft.schedule}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, schedule: e.target.value })}
                                      disabled={siteDraft.discovery_mode !== "recurring"}
                                    >
                                      <option value="">—</option>
                                      <option value="daily">Daily</option>
                                      <option value="weekly">Weekly</option>
                                      <option value="monthly">Monthly</option>
                                    </select>
                                  </div>
                                  <div className="ds-field">
                                    <label>URL patterns</label>
                                    <input value={siteDraft.patterns} onChange={(e) => setSiteDraft({ ...siteDraft, patterns: e.target.value })} placeholder="*kenya*, /reports/*" />
                                  </div>
                                  <div className="ds-field">
                                    <label>Document hosts</label>
                                    <input
                                      value={siteDraft.document_hosts}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, document_hosts: e.target.value })}
                                      placeholder="optional, comma separated"
                                    />
                                  </div>
                                  <div className="ds-field">
                                    <label>Crawl depth</label>
                                    <select
                                      value={String(siteDraft.scope_depth)}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, scope_depth: Number(e.target.value) })}
                                    >
                                      <option value="0">Seed page only</option>
                                      <option value="1">Seed + its links</option>
                                      <option value="2">Two levels deep</option>
                                    </select>
                                  </div>
                                  <div className="ds-field">
                                    <label>Crawl profile</label>
                                    <select
                                      value={siteDraft.crawl_profile}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, crawl_profile: e.target.value })}
                                    >
                                      <option value="polite">Polite</option>
                                      <option value="standard">Standard</option>
                                      <option value="aggressive">Aggressive</option>
                                    </select>
                                    <span className="ds-field__hint">
                                      Aggressive reads feeds and structured data first, and retries a
                                      transient block once. It does not defeat a bot challenge.
                                    </span>
                                  </div>
                                  <div className="ds-field">
                                    <label>
                                      Cloudflare client ID{" "}
                                      {site.has_cloudflare_credentials && <span className="ds-badge ds-badge--success">configured</span>}
                                    </label>
                                    <input
                                      value={siteDraft.cf_access_client_id}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, cf_access_client_id: e.target.value })}
                                      placeholder="optional"
                                      autoComplete="off"
                                    />
                                  </div>
                                  <div className="ds-field">
                                    <label>Cloudflare client secret</label>
                                    <input
                                      type="password"
                                      value={siteDraft.cf_access_client_secret}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, cf_access_client_secret: e.target.value })}
                                      placeholder={site.has_cloudflare_credentials ? "•••••• set — leave blank to keep" : "optional"}
                                      autoComplete="new-password"
                                    />
                                  </div>
                                  <div className="ds-field">
                                    <label>Cloudflare token URL</label>
                                    <input
                                      value={siteDraft.cf_token_url}
                                      onChange={(e) => setSiteDraft({ ...siteDraft, cf_token_url: e.target.value })}
                                      placeholder="optional"
                                    />
                                  </div>
                                  </>
                                  )}
                                </div>
                                <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
                                  <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy}>
                                    {busy ? "Saving…" : "Save reference"}
                                  </button>
                                  <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditingSite(null)}>
                                    Cancel
                                  </button>
                                </div>
                                <p className="ds-field__hint" style={{ marginBottom: 0 }}>
                                  Editing keeps the link to every document already discovered here; removing and
                                  re-adding the site would not.
                                </p>
                              </form>
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}

      {view !== "sites" && (
      <section className="ds-card">
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)", justifyContent: "space-between", alignItems: "flex-start" }}>
          <div>
            <h2 className="ds-card__title">{view === "candidates" ? "Candidate validation" : "Document registry"}</h2>
            <p className="ds-card__description">
              {view === "candidates"
                ? "Review discovered documents and decide what enters the registry. Rejected documents stay in history and are excluded from ingestion."
                : "Every discovered document with its lifecycle status, content hash, provenance and version."}
            </p>
          </div>
          <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
            {view === "candidates" && (
              <>
                <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => bulk("validated")} disabled={busy}>
                  Validate selected
                </button>
                <button type="button" className="ds-btn ds-btn--danger ds-btn--sm" onClick={() => bulk("rejected")} disabled={busy}>
                  Reject selected
                </button>
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  disabled={
                    busy ||
                    sites.filter((site) => !(site.url || "").startsWith("upload:")).length === 0
                  }
                  onClick={() =>
                    run(async () => {
                      let created = 0;
                      let updated = 0;
                      let duplicates = 0;
                      // An upload source holds files, not a website: there is
                      // nothing to crawl, and asking would fail the whole batch
                      // on the first one.
                      const crawlable = sites.filter(
                        (site) => !(site.url || "").startsWith("upload:")
                      );
                      for (const site of crawlable) {
                        const result = await kbPost<any>(
                          `/instances/${instance.id}/sites/${site.id}/discover`,
                          {}
                        );
                        created += result.created || 0;
                        updated += result.updated || 0;
                        duplicates += result.duplicates || 0;
                      }
                      return `Discovery across ${crawlable.length} site(s): ${created} new, ${updated} updated, ${duplicates} unchanged.`;
                    })
                  }
                >
                  {busy ? "Fetching…" : "Refresh all sites"}
                </button>
                <button
                  type="button"
                  className="ds-btn ds-btn--brand ds-btn--sm"
                  onClick={runPipeline}
                  disabled={busy}
                >
                  {pipelineProgress ? "Running…" : "Run ingestion + indexing"}
                </button>
              </>
            )}
            <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)} aria-label="Filter by status">
              {STATUS_FILTERS.map((status) => <option key={status} value={status}>{status === "all" ? "All statuses" : status}</option>)}
            </select>
            <select
              value={siteFilter}
              onChange={(e) => setSiteFilter(e.target.value)}
              aria-label="Filter by source"
            >
              <option value="">All sources</option>
              {sites.map((site) => {
                const count = documents.filter((doc) => doc.site_id === site.id).length;
                const isUpload = (site.url || "").startsWith("upload:");
                return (
                  <option key={site.id} value={site.id}>
                    {isUpload ? "⬆ " : ""}{site.name} ({count})
                  </option>
                );
              })}
              <option value="none">
                No source ({documents.filter((doc) => !doc.site_id).length})
              </option>
            </select>
          </div>
        </div>

        {pipelineProgress && (
          <div role="status" aria-live="polite" style={{ marginTop: "var(--space-3)" }}>
            <progress
              value={
                pipelineProgress.total
                  ? Math.min(100, Math.round(((pipelineProgress.done ?? 0) / pipelineProgress.total) * 100))
                  : 0
              }
              max={100}
              style={{ width: "100%", height: "0.6rem" }}
              aria-label="Pipeline progress"
            />
            <span className="ds-field__hint">
              <i className="fa-solid fa-circle-notch fa-spin" aria-hidden="true" /> Running on the server — this
              continues if you change page. {pipelineProgress.stage}
              {pipelineProgress.total
                ? ` — ${pipelineProgress.done ?? 0} of ${pipelineProgress.total}`
                : ""}
            </span>
          </div>
        )}

        <div className="ds-tabs" style={{ marginTop: "var(--space-3)" }}>
          {STATUS_FILTERS.map((status) => {
            // Only the active tab has an exact count, because only its documents
            // were fetched. The others show the corpus total from /sites/totals
            // when the filter is "all", and nothing when it is not — a number
            // computed from one page would be wrong in a way that looks precise.
            const corpusCount =
              corpus && siteFilter === ""
                ? status === "all"
                  ? corpus.documents
                  : corpus.by_status?.[status]
                : undefined;
            const count =
              statusFilter === status ? documentTotal : corpusCount;
            return (
              <button key={status} type="button" className="ds-tab" aria-selected={statusFilter === status} onClick={() => { setPage(0); setStatusFilter(status); }}>
                {status} <span className="ds-badge">{count ?? "–"}</span>
              </button>
            );
          })}
        </div>

        {siteFilter !== "" && (
          <p className="ds-field__hint" style={{ marginTop: "var(--space-2)" }}>
            Filtered to{" "}
            <strong>
              {siteFilter === "none"
                ? "documents with no source"
                : sites.find((s) => s.id === siteFilter)?.name || "one source"}
            </strong>{" "}
            — {documentTotal} document(s).{" "}
            <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => { setPage(0); setSiteFilter(""); }}>
              Clear
            </button>
          </p>
        )}

        {filtered.length === 0 ? (
          <p className="ds-field__hint" style={{ marginTop: "var(--space-3)" }}>
            {statusFilter === "all" && siteFilter === ""
              ? "No documents yet."
              : "No documents match this status and source."}
          </p>
        ) : (
          <div className="ds-table-wrap" style={{ marginTop: "var(--space-3)" }}>
            <table className="ds-table ds-table--stack">
              <thead>
                <tr>
                  {view === "candidates" && (
                    <th scope="col" aria-label="Select all">
                      <input
                        type="checkbox"
                        checked={allSelected}
                        ref={(el) => {
                          // Indeterminate is the only honest state for "some of
                          // these are selected"; a plain checkbox would claim
                          // none are.
                          if (el) el.indeterminate = someSelected;
                        }}
                        onChange={toggleAll}
                        disabled={selectable.length === 0}
                        aria-label={
                          allSelected
                            ? "Deselect all candidates"
                            : `Select all ${selectable.length} candidates`
                        }
                        title={
                          selectable.length === 0
                            ? "No candidates in this view"
                            : `Select all ${selectable.length} candidate(s) shown`
                        }
                      />
                    </th>
                  )}
                  {([
                    ["title", "Document"],
                    ["type", "Type"],
                    ["status", "Status"],
                    [null, "Hash"],
                    ["publication_date", "Published"],
                    [null, "Actions"],
                  ] as Array<[SortKey | null, string]>).map(([key, label]) =>
                    key ? (
                      <th
                        key={label}
                        scope="col"
                        aria-sort={
                          sort.key === key
                            ? sort.dir === "asc"
                              ? "ascending"
                              : "descending"
                            : "none"
                        }
                      >
                        <button
                          type="button"
                          className="ds-sort"
                          onClick={() => toggleSort(key)}
                          title={`Sort by ${label.toLowerCase()}`}
                        >
                          {label}
                          <span aria-hidden="true" className="ds-sort__caret">
                            {sort.key === key ? (sort.dir === "asc" ? "▲" : "▼") : "↕"}
                          </span>
                        </button>
                      </th>
                    ) : (
                      <th key={label} scope="col">
                        {label}
                      </th>
                    )
                  )}
                </tr>
              </thead>
              <tbody>
                {filtered.map((doc) => (
                  <React.Fragment key={doc.id}>
                    <tr>
                      {view === "candidates" && (
                        <td>
                          {doc.status === "candidate" ? (
                            <input
                              type="checkbox"
                              checked={selected.includes(doc.id)}
                              onChange={(e) =>
                                setSelected((prev) => (e.target.checked ? [...prev, doc.id] : prev.filter((id) => id !== doc.id)))
                              }
                              aria-label={`Select ${doc.title}`}
                            />
                          ) : null}
                        </td>
                      )}
                      <td data-label="Document">
                        <strong>{doc.title}</strong>
                        {doc.snippet && (
                          <div style={{ color: "var(--color-text-secondary)", marginTop: "2px" }}>
                            {doc.snippet.length > 220 ? `${doc.snippet.slice(0, 220)}…` : doc.snippet}
                          </div>
                        )}
                        {/* The original, always. A website opens directly; an
                            upload is served from the retained file. The label is
                            the page's own words for it when the site gave any,
                            which is how a curator recognises the document. */}
                        {doc.original && (
                          <div className="ds-field__hint" style={{ marginTop: "2px" }}>
                            {doc.original.kind === "website" && doc.original.url ? (
                              <>
                                <i className="fa-solid fa-arrow-up-right-from-square" aria-hidden="true" />{" "}
                                <a href={doc.original.url} target="_blank" rel="noreferrer">
                                  {doc.original.label}
                                </a>
                              </>
                            ) : doc.original.available ? (
                              <>
                                <i className="fa-solid fa-file-arrow-down" aria-hidden="true" />{" "}
                                <button
                                  type="button"
                                  className="ds-btn ds-btn--ghost ds-btn--sm"
                                  style={{ padding: 0, minHeight: 0 }}
                                  onClick={() =>
                                    run(
                                      () => kbOpenOriginal(`/instances/${instance.id}/documents/${doc.id}/original`, doc.original?.filename),
                                      undefined
                                    )
                                  }
                                  title="Open the file as it was uploaded"
                                >
                                  {doc.original.label}
                                </button>
                              </>
                            ) : (
                              <>
                                <i className="fa-solid fa-link-slash" aria-hidden="true" />{" "}
                                {doc.original.label}{" "}
                                <span className="ds-field__hint">
                                  (original not retained — uploaded before files were kept)
                                </span>
                              </>
                            )}
                          </div>
                        )}
                        <div className="ds-field__hint">
                          {doc.content_type} · v{doc.version} · {doc.canonical_url}
                        </div>
                        {(doc.source_count ?? 0) > 1 && (
                          <div className="ds-field__hint">
                            <i className="fa-solid fa-diagram-project" aria-hidden="true" /> found in{" "}
                            {doc.source_count} sources
                          </div>
                        )}
                        <div className="ds-field__hint">
                          {sizeLabel(doc)}
                          {doc.crawl_metadata?.language ? ` · ${doc.crawl_metadata.language}` : ""}
                          {doc.crawl_metadata?.extraction_note ? ` · ${doc.crawl_metadata.extraction_note}` : ""}
                          {doc.crawl_metadata?.fetched_at ? ` · fetched ${formatDate(doc.crawl_metadata.fetched_at)}` : ""}
                        </div>
                      </td>
                      <td data-label="Type">
                        <span className="ds-badge" title={doc.content_type}>
                          {typeLabel(doc.content_type)}
                        </span>
                      </td>
                      <td data-label="Status">
                        <span className={`ds-badge ${statusTone(doc.status)}`}>{doc.status}</span>
                      </td>
                      <td data-label="Hash"><code>{shortHash(doc.content_hash)}</code></td>
                      <td data-label="Published">{formatDate(doc.publication_date)}</td>
                      <td data-label="Actions">
                        <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap" }}>
                          <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => toggleDoc(doc)}>
                            {openDoc === doc.id ? "Hide" : "Preview"}
                          </button>
                          {doc.status !== "validated" && doc.status !== "ingested" && (
                            <button type="button" className="ds-btn ds-btn--secondary ds-btn--sm" onClick={() => decide(doc, "validated")} disabled={busy}>
                              Validate
                            </button>
                          )}
                          {doc.status !== "rejected" && (
                            <button type="button" className="ds-btn ds-btn--danger ds-btn--sm" onClick={() => decide(doc, "rejected")} disabled={busy}>
                              Reject
                            </button>
                          )}
                          {doc.status !== "candidate" && doc.status !== "ingested" && (
                            <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => decide(doc, "candidate")} disabled={busy}>
                              Re-open
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                    {openDoc === doc.id && (
                      <tr>
                        <td colSpan={view === "candidates" ? 7 : 6}>
                          <div style={{ padding: "var(--space-2)" }}>
                            <p style={{ marginTop: 0 }}>{doc.snippet || "No snippet."}</p>
                            {doc.status === "rejected" && doc.rejection_reason && (
                              <p className="ds-field__hint">Rejection reason: {doc.rejection_reason}</p>
                            )}

                            {/* Every metadata field held for this document,
                                grouped by what we received and what we derived.
                                Both were already stored; neither was shown. */}
                            {openMeta[doc.id] && (
                              <div style={{ marginTop: "var(--space-3)" }}>
                                {(
                                  [
                                    ["inherited", "Inherited from the source"],
                                    ["created", "Created by the pipeline"],
                                  ] as Array<["inherited" | "created", string]>
                                ).map(([group, heading]) => {
                                  const fields = openMeta[doc.id][group] || [];
                                  if (fields.length === 0) return null;
                                  return (
                                    <section key={group} style={{ marginBottom: "var(--space-3)" }}>
                                      <h4 style={{ margin: "0 0 var(--space-1)", fontSize: "var(--text-caption)" }}>
                                        {heading}
                                      </h4>
                                      <dl className="ds-meta">
                                        {fields.map((field) => (
                                          <React.Fragment key={field.key}>
                                            <dt title={typeof field.detail === "string" ? field.detail : undefined}>
                                              {field.label}
                                            </dt>
                                            <dd>
                                              {field.value === null || field.value === undefined || field.value === "" ? (
                                                <span className="ds-field__hint">not recorded</span>
                                              ) : field.link ? (
                                                <a href={field.link} target="_blank" rel="noreferrer">
                                                  {String(field.value)}
                                                </a>
                                              ) : typeof field.value === "boolean" ? (
                                                <span className={`ds-badge ${field.value ? "ds-badge--success" : "ds-badge--warning"}`}>
                                                  {field.value ? "yes" : "no"}
                                                </span>
                                              ) : field.mono ? (
                                                <code title={String(field.value)}>{String(field.value).slice(0, 24)}…</code>
                                              ) : (
                                                String(field.value)
                                              )}
                                              {typeof field.detail === "string" && (
                                                <div className="ds-field__hint">{field.detail}</div>
                                              )}
                                            </dd>
                                          </React.Fragment>
                                        ))}
                                      </dl>
                                    </section>
                                  );
                                })}

                                {openMeta[doc.id].graph.entities_in_graph > 0 && (
                                  <p className="ds-field__hint" style={{ marginBottom: "var(--space-2)" }}>
                                    <i className="fa-solid fa-diagram-project" aria-hidden="true" />{" "}
                                    {openMeta[doc.id].graph.entities_in_graph} entity(s) in the graph come from this
                                    document
                                    {openMeta[doc.id].graph.entity_types.length > 0
                                      ? ` (${openMeta[doc.id].graph.entity_types.slice(0, 8).join(", ")}` +
                                        (openMeta[doc.id].graph.entity_types.length > 8 ? ", …)" : ")")
                                      : ""}
                                  </p>
                                )}

                                {(openMeta[doc.id].sources || []).length > 0 && (
                                  <p className="ds-field__hint" style={{ marginBottom: 0 }}>
                                    <strong>Reference(s):</strong>{" "}
                                    {openMeta[doc.id].sources.map((src, index) => (
                                      <span key={`${src.site_id ?? "none"}-${index}`}>
                                        {index > 0 && " · "}
                                        {src.site_name || "no source"}
                                        {src.reference_kind ? ` (${src.reference_kind})` : ""}
                                        {src.url && src.url !== doc.canonical_url ? ` — ${src.url}` : ""}
                                      </span>
                                    ))}
                                  </p>
                                )}
                              </div>
                            )}

                            {doc.crawl_metadata?.diff && (
                              <details style={{ marginTop: "var(--space-2)" }}>
                                <summary style={{ cursor: "pointer" }}>Diff against the previous version</summary>
                                <pre style={{ whiteSpace: "pre-wrap", fontSize: "var(--text-caption)" }}>{doc.crawl_metadata.diff}</pre>
                              </details>
                            )}
                            {(() => {
                              const opened = openContent[doc.id];
                              if (!opened?.content_text || editingContent?.docId === doc.id) return null;
                              const parser = opened.crawl_metadata?.parser_used;
                              return (
                                <details style={{ marginTop: "var(--space-2)" }}>
                                  <summary style={{ cursor: "pointer" }}>
                                    Extracted content{" "}
                                    <span className="ds-field__hint">
                                      Markdown, {opened.content_text.length.toLocaleString()} characters
                                      {parser ? ` · converted by ${parser}` : ""}
                                    </span>
                                  </summary>
                                  {/* Rendered, not a <pre>: the converter recovered
                                      headings, lists and tables, and showing the
                                      raw source put the reader back in front of
                                      the wall of text this replaced. */}
                                  <div className="ds-markdown" style={{ marginTop: "var(--space-2)" }}>
                                    <Markdown>{opened.content_text}</Markdown>
                                  </div>
                                </details>
                              );
                            })()}

                            <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginTop: "var(--space-2)" }}>
                              {editingContent?.docId === doc.id ? (
                                <>
                                  <button type="button" className="ds-btn ds-btn--primary ds-btn--sm" onClick={saveContent} disabled={busy}>
                                    {busy ? "Saving…" : "Save as new version"}
                                  </button>
                                  <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditingContent(null)}>
                                    Cancel
                                  </button>
                                </>
                              ) : (
                                <>
                                  {doc.original && doc.original.url && (
                                    <button
                                      type="button"
                                      className="ds-btn ds-btn--primary ds-btn--sm"
                                      onClick={() => {
                                        if (doc.original?.kind === "website") {
                                          window.open(doc.original.url!, "_blank", "noopener");
                                          return;
                                        }
                                        run(
                                          () =>
                                            kbOpenOriginal(
                                              `/instances/${instance.id}/documents/${doc.id}/original`,
                                              doc.original?.filename
                                            ),
                                          undefined
                                        );
                                      }}
                                      disabled={doc.original.kind === "upload" && !doc.original.available}
                                    >
                                      <i
                                        className={`fa-solid ${
                                          doc.original.kind === "website"
                                            ? "fa-arrow-up-right-from-square"
                                            : "fa-file-arrow-down"
                                        }`}
                                        aria-hidden="true"
                                      />{" "}
                                      {doc.original.kind === "website" ? "Open the original page" : "Open the original file"}
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    className="ds-btn ds-btn--secondary ds-btn--sm"
                                    onClick={() =>
                                      setEditingContent({
                                        docId: doc.id,
                                        title: doc.title,
                                        text: openContent[doc.id]?.content_text || doc.snippet || "",
                                      })
                                    }
                                  >
                                    <i className="fa-solid fa-pen" aria-hidden="true" /> Edit source text
                                  </button>
                                  {(doc.status === "validated" || doc.status === "ingested" || doc.status === "stale") && (
                                    <button
                                      type="button"
                                      className="ds-btn ds-btn--brand ds-btn--sm"
                                      disabled={busy}
                                      onClick={() =>
                                        run(
                                          () => kbPost(`/instances/${instance.id}/documents/${doc.id}/ingest`, {}),
                                          "Document re-ingested and re-indexed."
                                        )
                                      }
                                    >
                                      Re-ingest &amp; re-index
                                    </button>
                                  )}
                                </>
                              )}
                            </div>

                            {editingContent?.docId === doc.id && (
                              <div style={{ marginTop: "var(--space-2)" }}>
                                <p className="ds-field__hint" style={{ marginTop: 0 }}>
                                  Editing the text is editing the source of every fact derived from this document.
                                  Saving creates version {doc.version + 1} and replaces the stored chunks.{" "}
                                  {doc.status === "rejected" || doc.status === "failed" ? (
                                    <>
                                      Because this document was <strong>{doc.status}</strong>, saving re-opens it as{" "}
                                      <strong>candidate</strong>: it returns to the review queue instead of going
                                      straight to ingestion.
                                    </>
                                  ) : (
                                    <>
                                      It stays <strong>validated</strong>, so the next ingest re-reads it.
                                    </>
                                  )}
                                </p>
                                {doc.status === "rejected" && doc.rejection_reason && (
                                  <p className="ds-field__hint" style={{ marginTop: 0 }}>
                                    Previous rejection reason (kept as history): {doc.rejection_reason}
                                  </p>
                                )}
                                <div className="ds-field">
                                  <label htmlFor={`doc-title-${doc.id}`}>Title</label>
                                  <input
                                    id={`doc-title-${doc.id}`}
                                    value={editingContent.title}
                                    onChange={(e) => setEditingContent({ ...editingContent, title: e.target.value })}
                                  />
                                </div>
                                <div className="ds-field">
                                  <label htmlFor={`doc-body-${doc.id}`}>Source text</label>
                                  <textarea
                                    id={`doc-body-${doc.id}`}
                                    rows={16}
                                    value={editingContent.text}
                                    onChange={(e) => setEditingContent({ ...editingContent, text: e.target.value })}
                                    style={{ width: "100%", fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" }}
                                  />
                                </div>
                              </div>
                            )}
                          </div>
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {/* Page position and controls. The old table had no footer because it had
            no pages: it silently showed the first 200 rows of whatever matched.
            The count is stated as "X–Y of Z" so a page can never be mistaken for
            the whole set. */}
        {documentTotal > 0 && (
          <div
            style={{
              display: "flex",
              flexWrap: "wrap",
              gap: "var(--space-2)",
              alignItems: "center",
              marginTop: "var(--space-3)",
            }}
          >
            <span className="ds-field__hint" style={{ margin: 0 }}>
              Showing {pageStart + 1}–{pageEnd} of <strong>{documentTotal}</strong>{" "}
              document(s)
              {documentTotal > filtered.length ? ` · ${PAGE_SIZE} per page` : ""}
            </span>
            {documentTotal > PAGE_SIZE && (
              <>
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  disabled={page === 0 || loading}
                  onClick={() => setPage((prev) => Math.max(0, prev - 1))}
                >
                  Previous
                </button>
                <span className="ds-field__hint" style={{ margin: 0 }}>
                  Page {page + 1} of {Math.max(1, Math.ceil(documentTotal / PAGE_SIZE))}
                </span>
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  disabled={pageEnd >= documentTotal || loading}
                  onClick={() => setPage((prev) => prev + 1)}
                >
                  Next
                </button>
              </>
            )}
            {view === "candidates" && documentTotal > filtered.length && (
              <button
                type="button"
                className="ds-btn ds-btn--ghost ds-btn--sm"
                onClick={selectEveryMatching}
                disabled={busy}
                title="Select every document matching the current filter, across all pages"
              >
                Select all {documentTotal} matching
              </button>
            )}
          </div>
        )}
      </section>
      )}
    </div>
  );
}
