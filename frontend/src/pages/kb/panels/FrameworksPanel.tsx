import React, { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useFeedback } from "../../../components/Feedback";
import { formatDate, kbDelete, kbDownload, kbGet, kbPatch, kbPost, readFileText, statusTone } from "../kbApi";
import type { KBInstance } from "../WorkspacePage";

/**
 * Strategic frameworks and document mapping.
 *
 * A framework is a versioned vocabulary of strategic objectives (a results
 * framework, a policy taxonomy, your own) that documents are *scored against* —
 * it is not the ontology. The ontology describes the things a corpus talks
 * about; a framework describes the dimensions you classify a document along
 * ("which of our documents are evidence for objective X?").
 *
 * The workflow on this screen is the whole capability:
 *   1. define a draft framework (create it or import a vocabulary),
 *   2. add its components and publish the version (immutable once published),
 *   3. choose documents and run a scoring pass,
 *   4. read the score, the relevance band and the quoted passage the score
 *      rests on, or ask which documents are evidence for one component.
 */

interface Framework {
  id: string;
  name: string;
  slug: string;
  version: number;
  status: string;
  description: string | null;
  source_url: string | null;
  settings: Record<string, any>;
  created_at: string | null;
  published_at: string | null;
  component_count?: number;
}

interface FrameworkComponent {
  id: string;
  framework_id?: string;
  code: string;
  title: string;
  description: string | null;
  level: number;
  parent_id: string | null;
  sort_order?: number;
  metadata?: Record<string, any>;
}

interface FrameworkDetail extends Framework {
  components: FrameworkComponent[];
}

interface MappingRunSummary {
  documents?: number;
  scores?: number;
  unverified_evidence?: number;
  threshold?: number;
  bands?: Record<string, number>;
  inflation?: {
    suspected?: boolean;
    count_at_or_above?: number;
    max_expected?: number;
    threshold?: number;
  };
  per_document?: Array<{
    document_id: string;
    narrowed?: boolean;
    components?: number;
    top?: string[];
    reason?: string;
  }>;
}

interface MappingRun {
  id: string;
  framework_id: string;
  status: string;
  scope: Record<string, any>;
  config: Record<string, any>;
  summary: MappingRunSummary;
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
}

interface DocumentMapping {
  id: string;
  document_id: string;
  document_title?: string | null;
  component_id: string;
  run_id: string;
  score: number;
  band: string;
  reasoning: string | null;
  evidence: {
    quote?: string;
    verified?: boolean | null;
    reason?: string | null;
    document_id?: string;
  };
  model: string | null;
}

interface DocOption {
  id: string;
  title: string;
  status: string;
  content_type?: string;
}

const BANDS = ["FUNDAMENTAL", "RELEVANT", "PERIPHERAL", "NOT_RELEVANT"] as const;

const BAND_LABEL: Record<string, string> = {
  FUNDAMENTAL: "Fundamental",
  RELEVANT: "Relevant",
  PERIPHERAL: "Peripheral",
  NOT_RELEVANT: "Not relevant",
};

const BAND_TONE: Record<string, string> = {
  FUNDAMENTAL: "ds-badge--success",
  RELEVANT: "ds-badge--success",
  PERIPHERAL: "ds-badge--warning",
  NOT_RELEVANT: "",
};

const FRAMEWORK_STATUS_TONE: Record<string, string> = {
  published: "ds-badge--success",
  draft: "ds-badge--warning",
  superseded: "",
};

function bandTone(band?: string | null): string {
  if (!band) return "";
  return BAND_TONE[band] ?? "";
}

// Tokens that mean "no value" in pasted pipe-separated rows. Spreadsheet exports
// and hand-written lists write None/null/– for an empty parent or level; taking
// them literally made every row reference a parent component called "None".
const BLANK_TOKENS = new Set(["", "none", "null", "nil", "n/a", "na", "-", "–", "—"]);

function cleanToken(value?: string | null): string | undefined {
  const cleaned = (value ?? "").trim();
  if (!cleaned || BLANK_TOKENS.has(cleaned.toLowerCase())) return undefined;
  return cleaned;
}

export interface ParsedComponent {
  code: string;
  title: string;
  description: string | null;
  level: number;
  parent_code: string | null;
  metadata?: Record<string, any>;
}

/**
 * Parse the bulk-add textarea: one component per line,
 * ``code | title | description | level | parent code``.
 *
 * Forgiving on purpose, because pasted vocabularies vary:
 * - ``None``, ``null``, ``-``, ``—`` and blanks mean "absent" (no parent / no level);
 * - a non-numeric level column (``Impact``, ``Outcome``, ``Enabling``) is kept as
 *   ``metadata.kind`` and the numeric level is inferred from the parent chain
 *   (top level = 1, child = parent + 1);
 * - parent codes resolve case-insensitively against the pasted rows and the
 *   framework's existing components;
 * - a parent that is nowhere in the framework is refused here with the row and
 *   the unknown code, instead of the opaque list of every unresolved parent.
 */
export function parseComponentLines(
  text: string,
  existing: Array<string | { code: string; level: number }> = []
): ParsedComponent[] {
  const rows = text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => (line.includes("|") ? line.split("|") : line.split("\t")).map((part) => part.trim()))
    .filter((parts) => cleanToken(parts[0]));

  const raw = rows.map((parts) => {
    const code = cleanToken(parts[0]) as string;
    const levelToken = cleanToken(parts[3]);
    const numericLevel = levelToken && /^\d+$/.test(levelToken) ? Number(levelToken) : undefined;
    const kind = levelToken && numericLevel === undefined ? levelToken : undefined;
    return {
      code,
      title: cleanToken(parts[1]) || code,
      description: cleanToken(parts[2]) || null,
      explicitLevel: numericLevel,
      kind,
      parent: cleanToken(parts[4]),
    };
  });

  const existingLevels = new Map<string, number>();
  for (const item of existing) {
    if (typeof item === "string") existingLevels.set(item.toUpperCase(), 1);
    else existingLevels.set(item.code.toUpperCase(), Number(item.level || 1));
  }
  const byCode = new Map<string, (typeof raw)[number]>();
  for (const item of raw) byCode.set(item.code.toUpperCase(), item);
  const known = new Set<string>([
    ...existingLevels.keys(),
    ...Array.from(byCode.keys()),
  ]);

  const missing: string[] = [];
  for (const item of raw) {
    if (!item.parent) continue;
    if (item.parent.toUpperCase() === item.code.toUpperCase()) {
      throw new Error(`Component ${item.code} cannot be its own parent.`);
    }
    if (!known.has(item.parent.toUpperCase())) {
      missing.push(`${item.code} → ${item.parent}`);
    }
  }
  if (missing.length > 0) {
    throw new Error(
      `These rows name a parent that is not in this framework: ${missing.join(", ")}. ` +
        "Check the last column (parent code), or add the parent row first."
    );
  }

  const levelCache = new Map<string, number>();
  const resolveLevel = (item: (typeof raw)[number], stack: string[]): number => {
    const key = item.code.toUpperCase();
    const cached = levelCache.get(key);
    if (cached !== undefined) return cached;
    if (stack.includes(key)) {
      throw new Error(`Component parent references form a cycle: ${[...stack, key].join(" → ")}.`);
    }
    if (item.explicitLevel !== undefined) {
      const level = Math.max(1, Math.min(10, item.explicitLevel));
      levelCache.set(key, level);
      return level;
    }
    const parentKey = item.parent?.toUpperCase();
    const parent = parentKey ? byCode.get(parentKey) : undefined;
    let level = 1;
    if (parent) {
      level = Math.min(10, resolveLevel(parent, [...stack, key]) + 1);
    } else if (parentKey) {
      level = Math.min(10, (existingLevels.get(parentKey) ?? 1) + 1);
    }
    levelCache.set(key, level);
    return level;
  };

  return raw.map((item) => ({
    code: item.code,
    title: item.title,
    description: item.description,
    level: resolveLevel(item, []),
    parent_code: item.parent || null,
    ...(item.kind ? { metadata: { kind: item.kind } } : {}),
  }));
}

export default function FrameworksPanel({
  instance,
  onChanged,
}: {
  instance: KBInstance;
  onChanged: () => Promise<void>;
}) {
  const [frameworks, setFrameworks] = useState<Framework[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<FrameworkDetail | null>(null);
  const [runs, setRuns] = useState<MappingRun[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [documents, setDocuments] = useState<DocOption[]>([]);
  const [selectedDocIds, setSelectedDocIds] = useState<string[]>([]);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [busyMessage, setBusyMessage] = useState<string | null>(null);

  const [showCreate, setShowCreate] = useState(false);
  const [createForm, setCreateForm] = useState({ name: "", slug: "", description: "", source_url: "" });
  const [showImport, setShowImport] = useState(false);
  const [importForm, setImportForm] = useState({ directory: "", name: "" });
  const [definitionText, setDefinitionText] = useState("");
  const [definitionFileName, setDefinitionFileName] = useState<string | null>(null);
  const [componentsText, setComponentsText] = useState("");
  const [scoreFrameworkIds, setScoreFrameworkIds] = useState<string[]>([]);
  const [editingMeta, setEditingMeta] = useState<{ name: string; description: string; source_url: string } | null>(null);
  const [editingComponent, setEditingComponent] = useState<{
    id: string;
    code: string;
    title: string;
    description: string;
    level: string;
    parent_code: string;
  } | null>(null);

  const [componentEvidence, setComponentEvidence] = useState<{
    component: FrameworkComponent;
    mappings: DocumentMapping[];
  } | null>(null);
  const [searchParams, setSearchParams] = useSearchParams();
  const feedback = useFeedback();
  const tabParam = searchParams.get("fw_tab");
  const [tab, setTab] = useState<"frameworks" | "score" | "runs">(
    tabParam === "score" || tabParam === "runs" ? tabParam : "frameworks"
  );
  const selectTab = (next: "frameworks" | "score" | "runs") => {
    setTab(next);
    const params = new URLSearchParams(searchParams);
    if (next === "frameworks") params.delete("fw_tab");
    else params.set("fw_tab", next);
    setSearchParams(params, { replace: true });
  };
  const selectFramework = (id: string) => {
    setSelectedId(id);
    const params = new URLSearchParams(searchParams);
    params.set("fw", id);
    setSearchParams(params, { replace: true });
  };

  const documentTitles = useMemo(() => {
    const map: Record<string, string> = {};
    for (const doc of documents) map[doc.id] = doc.title || doc.id;
    return map;
  }, [documents]);

  const componentTitles = useMemo(() => {
    const map: Record<string, string> = {};
    for (const component of detail?.components || []) map[component.code] = component.title;
    return map;
  }, [detail]);

  const selectedRun = useMemo(
    () => runs.find((run) => run.id === selectedRunId) || null,
    [runs, selectedRunId]
  );

  const ingestedDocuments = useMemo(
    () => documents.filter((doc) => doc.status === "ingested"),
    [documents]
  );

  const components = detail?.components || [];
  const componentsByLevel = useMemo(() => {
    const groups: Record<number, FrameworkComponent[]> = {};
    for (const component of components) {
      const level = Number(component.level || 1);
      (groups[level] = groups[level] || []).push(component);
    }
    return Object.keys(groups)
      .map(Number)
      .sort((a, b) => a - b)
      .map((level) => ({ level, items: groups[level] }));
  }, [components]);

  const loadFrameworks = async (preferId?: string) => {
    const data = await kbGet<{ frameworks: Framework[] }>(`/instances/${instance.id}/frameworks`);
    const list = data.frameworks || [];
    setFrameworks(list);
    const fromUrl = new URLSearchParams(window.location.search).get("fw");
    setSelectedId((current) => {
      if (preferId && list.some((fw) => fw.id === preferId)) return preferId;
      if (current && list.some((fw) => fw.id === current)) return current;
      if (fromUrl && list.some((fw) => fw.id === fromUrl)) return fromUrl;
      return list[0]?.id || null;
    });
  };

  useEffect(() => {
    setTab(tabParam === "score" || tabParam === "runs" ? tabParam : "frameworks");
  }, [tabParam]);

  const loadDocuments = async () => {
    const data = await kbGet<{ documents: DocOption[] }>(
      `/instances/${instance.id}/documents?limit=500&sort=title&direction=asc`
    );
    setDocuments(data.documents || []);
  };

  const loadDetail = async (frameworkId: string) => {
    const data = await kbGet<{ framework: FrameworkDetail }>(
      `/instances/${instance.id}/frameworks/${frameworkId}`
    );
    setDetail(data.framework);
    setComponentEvidence(null);
  };

  const loadRuns = async (frameworkId: string) => {
    const data = await kbGet<{ runs: MappingRun[] }>(
      `/instances/${instance.id}/mapping-runs?framework_id=${encodeURIComponent(frameworkId)}`
    );
    const list = data.runs || [];
    setRuns(list);
    setSelectedRunId((current) => {
      if (current && list.some((run) => run.id === current)) return current;
      return list[0]?.id || null;
    });
  };

  useEffect(() => {
    let active = true;
    setLoading(true);
    Promise.all([loadFrameworks(), loadDocuments()])
      .catch((err: any) => {
        if (active) setError(err.message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instance.id]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      setRuns([]);
      return;
    }
    let active = true;
    Promise.all([loadDetail(selectedId), loadRuns(selectedId)]).catch((err: any) => {
      if (active) setError(err.message);
    });
    return () => {
      active = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId, instance.id]);

  const refreshAll = async (preferFrameworkId?: string, preferRunId?: string) => {
    await loadFrameworks(preferFrameworkId);
    if (preferRunId) {
      // Runs are reloaded with the framework detail effect; remember the run.
      setSelectedRunId(preferRunId);
    }
    await onChanged();
  };

  const createFramework = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!createForm.name.trim()) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const data = await kbPost<{ framework: Framework }>(`/instances/${instance.id}/frameworks`, {
        name: createForm.name.trim(),
        slug: createForm.slug.trim() || undefined,
        description: createForm.description.trim() || undefined,
        source_url: createForm.source_url.trim() || undefined,
      });
      setShowCreate(false);
      setCreateForm({ name: "", slug: "", description: "", source_url: "" });
      await refreshAll(data.framework.id);
      setNotice(`Created draft framework “${data.framework.name}” v${data.framework.version}. Add components, then publish it.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const updateFrameworkMeta = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!detail || !editingMeta) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await kbPatch(`/instances/${instance.id}/frameworks/${detail.id}`, {
        name: editingMeta.name.trim(),
        description: editingMeta.description,
        source_url: editingMeta.source_url,
      });
      setEditingMeta(null);
      await loadDetail(detail.id);
      await loadFrameworks(detail.id);
      setNotice("Framework details updated.");
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const createNewVersion = async () => {
    if (!detail) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const data = await kbPost<{ framework: FrameworkDetail & { cloned?: boolean } }>(
        `/instances/${instance.id}/frameworks/${detail.id}/new-version`
      );
      await loadFrameworks(data.framework.id);
      selectFramework(data.framework.id);
      setNotice(
        data.framework.cloned === false
          ? `A draft version of “${data.framework.name}” already exists — opening it.`
          : `Created draft v${data.framework.version} of “${data.framework.name}”. Edit it, then publish.`
      );
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const exportFramework = async (format: "json" | "yaml") => {
    if (!detail) return;
    setError(null);
    try {
      await kbDownload(
        `/instances/${instance.id}/frameworks/${detail.id}/export?format=${format}`,
        `${detail.slug}-v${detail.version}.${format}`
      );
    } catch (err: any) {
      setError(err.message);
    }
  };

  const importDefinitionFile = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!definitionText.trim()) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const data = await kbPost<{ framework: Framework & { imported?: boolean; draft?: boolean } }>(
        `/instances/${instance.id}/frameworks/import-definition`,
        {
          definition_text: definitionText,
          ...(importForm.name.trim() ? { name: importForm.name.trim() } : {}),
          publish: false,
        }
      );
      setShowImport(false);
      setDefinitionText("");
      setDefinitionFileName(null);
      setImportForm({ directory: "", name: "" });
      await refreshAll(data.framework.id);
      setNotice(
        `Imported “${data.framework.name}” as draft v${data.framework.version}. Review and publish when ready.`
      );
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const startEditComponent = (component: FrameworkComponent) => {
    const parent = components.find((item) => item.id === component.parent_id);
    setEditingComponent({
      id: component.id,
      code: component.code,
      title: component.title,
      description: component.description || "",
      level: String(component.level || 1),
      parent_code: parent?.code || "",
    });
  };

  const saveComponent = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!detail || !editingComponent) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await kbPatch(
        `/instances/${instance.id}/frameworks/${detail.id}/components/${editingComponent.id}`,
        {
          code: editingComponent.code.trim(),
          title: editingComponent.title.trim(),
          description: editingComponent.description,
          level: Number(editingComponent.level || 1) || 1,
          ...(editingComponent.parent_code.trim()
            ? { parent_code: editingComponent.parent_code.trim() }
            : { clear_parent: true }),
        }
      );
      setEditingComponent(null);
      await loadDetail(detail.id);
      await loadFrameworks(detail.id);
      setNotice("Component updated.");
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const deleteComponent = async (component: FrameworkComponent) => {
    if (!detail) return;
    const ok = await feedback.confirm({
      title: `Delete component ${component.code} — ${component.title}?`,
      body: "Its descendants and links are deleted too.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await kbDelete<{ deleted: number }>(
        `/instances/${instance.id}/frameworks/${detail.id}/components/${component.id}`
      );
      await loadDetail(detail.id);
      await loadFrameworks(detail.id);
      setNotice(`Deleted ${result.deleted ?? 1} component(s).`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const importFramework = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!importForm.directory.trim() || !importForm.name.trim()) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const data = await kbPost<{ framework: Framework }>(
        `/instances/${instance.id}/frameworks/import`,
        { directory: importForm.directory.trim(), name: importForm.name.trim() }
      );
      setShowImport(false);
      setImportForm({ directory: "", name: "" });
      await refreshAll(data.framework.id);
      setNotice(`Imported and published “${data.framework.name}” v${data.framework.version}.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const addComponents = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!detail || !componentsText.trim()) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const parsed = parseComponentLines(
        componentsText,
        components.map((component) => ({ code: component.code, level: component.level }))
      );
      if (parsed.length === 0) return;
      const data = await kbPost<{ added: { components?: number; links?: number } }>(
        `/instances/${instance.id}/frameworks/${detail.id}/components`,
        { components: parsed, links: [] }
      );
      setComponentsText("");
      await loadDetail(detail.id);
      await refreshAll(detail.id);
      setNotice(`Added ${data.added?.components ?? parsed.length} component(s) to “${detail.name}”.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const publishFramework = async () => {
    if (!detail) return;
    const ok = await feedback.confirm({
      title: `Publish “${detail.name}” v${detail.version}?`,
      body: "A published version is immutable — further edits create a new version, because scores stay attributable to this wording.",
      confirmLabel: "Publish",
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const data = await kbPost<{ framework: Framework }>(
        `/instances/${instance.id}/frameworks/${detail.id}/publish`
      );
      await loadDetail(detail.id);
      await refreshAll(detail.id);
      setNotice(`Published “${data.framework.name}” v${data.framework.version}. You can now score documents against it.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const toggleDocument = (id: string) => {
    setSelectedDocIds((current) =>
      current.includes(id) ? current.filter((value) => value !== id) : [...current, id]
    );
  };

  const selectAllIngested = () => {
    setSelectedDocIds(ingestedDocuments.map((doc) => doc.id));
  };

  const targetFrameworks = useMemo(() => {
    const published = frameworks.filter((fw) => fw.status === "published");
    if (scoreFrameworkIds.length > 0) {
      return published.filter((fw) => scoreFrameworkIds.includes(fw.id));
    }
    if (detail?.status === "published") {
      return published.filter((fw) => fw.id === detail.id);
    }
    return [];
  }, [frameworks, scoreFrameworkIds, detail]);

  const toggleScoreFramework = (id: string) => {
    setScoreFrameworkIds((current) =>
      current.includes(id) ? current.filter((value) => value !== id) : [...current, id]
    );
  };

  const scoreDocuments = async () => {
    if (targetFrameworks.length === 0) {
      setError("Choose at least one published framework to score against.");
      return;
    }
    if (selectedDocIds.length === 0) {
      setError("Choose at least one ingested document to score.");
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    const outcomes: Array<{ framework: Framework; run: MappingRun }> = [];
    try {
      for (const framework of targetFrameworks) {
        setBusyMessage(
          `Scoring ${selectedDocIds.length} document(s) against “${framework.name}” v${framework.version}` +
            (targetFrameworks.length > 1
              ? ` (${outcomes.length + 1} of ${targetFrameworks.length} frameworks)`
              : "") +
            " — the model reads each document in turn, so this can take a minute per document."
        );
        const created = await kbPost<{ run: MappingRun }>(`/instances/${instance.id}/mapping-runs`, {
          framework_id: framework.id,
          document_ids: selectedDocIds,
        });
        const executed = await kbPost<{ run: MappingRun }>(
          `/instances/${instance.id}/mapping-runs/${created.run.id}/execute`,
          {}
        );
        outcomes.push({ framework, run: executed.run });
      }
      const failed = outcomes.filter((item) => item.run.status === "failed");
      const last = outcomes[outcomes.length - 1];
      const totalScores = outcomes.reduce(
        (sum, item) => sum + Number(item.run.summary?.scores || 0),
        0
      );
      const totalUnverified = outcomes.reduce(
        (sum, item) => sum + Number(item.run.summary?.unverified_evidence || 0),
        0
      );
      if (detail && outcomes.some((item) => item.framework.id === detail.id)) {
        const forDetail = outcomes.find((item) => item.framework.id === detail.id);
        await loadRuns(detail.id);
        if (forDetail) setSelectedRunId(forDetail.run.id);
      } else if (last) {
        await loadFrameworks(last.framework.id);
        selectFramework(last.framework.id);
      }
      setNotice(
        failed.length > 0
          ? `Scored ${outcomes.length - failed.length} framework(s); ${failed.length} run(s) failed: ` +
              failed.map((item) => `${item.framework.name}: ${item.run.error || "unknown error"}`).join("; ")
          : `Scored ${selectedDocIds.length} document(s) against ${outcomes.length} framework(s): ` +
              `${totalScores} score(s), ${totalUnverified} unverified quote(s).`
      );
      selectTab("runs");
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
      setBusyMessage(null);
    }
  };

  const showComponentDocuments = async (component: FrameworkComponent) => {
    setError(null);
    try {
      const data = await kbGet<{ documents: DocumentMapping[] }>(
        `/instances/${instance.id}/framework-components/${component.id}/documents?min_band=PERIPHERAL&limit=50`
      );
      setComponentEvidence({ component, mappings: data.documents || [] });
    } catch (err: any) {
      setError(err.message);
    }
  };

  if (loading) return <div className="ds-skeleton" style={{ height: "10rem" }} />;

  return (
    <div>
      <div style={{ marginBottom: "var(--space-4)" }}>
        <h2 style={{ marginTop: 0 }}>Frameworks &amp; document mapping</h2>
        <p style={{ maxWidth: "var(--measure-prose)", color: "var(--color-text-secondary)" }}>
          A framework is a <strong>versioned vocabulary of strategic objectives</strong> — a
          results framework, a policy taxonomy, your own — used to classify documents. It is
          separate from the ontology: the ontology describes the entities and facts a corpus
          talks about; a framework describes the dimensions you score a document along.
          Import or define a framework, publish a version (immutable once published), then
          run a scoring pass. Every score carries a relevance band and, above <em>Peripheral</em>,
          the quoted passage it rests on, checked against the text the model actually read.
        </p>
      </div>

      <div className="ds-tabs" role="tablist" aria-label="Framework workflow" style={{ marginBottom: "var(--space-3)" }}>
        {([
          ["frameworks", "Frameworks & components"],
          ["score", "Score documents"],
          ["runs", "Mapping runs"],
        ] as Array<[typeof tab, string]>).map(([key, label]) => (
          <button
            key={key}
            type="button"
            role="tab"
            className="ds-tab"
            aria-selected={tab === key}
            onClick={() => selectTab(key)}
          >
            {label}
          </button>
        ))}
      </div>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <div className="ds-alert__body">
            <p style={{ margin: 0 }}>{error}</p>
          </div>
        </div>
      )}
      {notice && (
        <div className="ds-alert" role="status" style={{ marginBottom: "var(--space-3)" }}>
          <i className="fa-solid fa-circle-info" aria-hidden="true" />
          <p className="ds-alert__body">{notice}</p>
        </div>
      )}
      {busy && busyMessage && (
        <div className="ds-alert" role="status" aria-live="polite" style={{ marginBottom: "var(--space-3)" }}>
          <i className="fa-solid fa-circle-notch fa-spin" aria-hidden="true" />
          <p className="ds-alert__body">{busyMessage}</p>
        </div>
      )}

      {/* ---------------------------------------------------------------- */}
      {/* Frameworks                                                        */}
      {/* ---------------------------------------------------------------- */}
      {tab === "frameworks" && (
        <>
      <section className="ds-card" style={{ marginBottom: "var(--space-4)" }}>
        <div className="ds-card__header" style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center", justifyContent: "space-between" }}>
          <div>
            <h3 className="ds-card__title" style={{ marginTop: 0 }}>Frameworks</h3>
            <p className="ds-card__description">
              Versions are immutable once published. A reworded objective is a new version.
            </p>
          </div>
          <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap" }}>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={() => setShowCreate((value) => !value)}
              disabled={busy}
            >
              <i className="fa-solid fa-plus" aria-hidden="true" /> New framework
            </button>
            <button
              type="button"
              className="ds-btn ds-btn--secondary ds-btn--sm"
              onClick={() => setShowImport((value) => !value)}
              disabled={busy}
            >
              <i className="fa-solid fa-file-import" aria-hidden="true" /> Import framework
            </button>
          </div>
        </div>

        {showCreate && (
          <form onSubmit={createFramework} style={{ display: "grid", gap: "var(--space-2)", marginBottom: "var(--space-3)", maxWidth: "36rem" }}>
            <h4 style={{ margin: 0 }}>Create a draft framework</h4>
            <label>
              Framework name
              <input
                className="ds-input"
                value={createForm.name}
                onChange={(event) => setCreateForm({ ...createForm, name: event.target.value })}
                required
              />
            </label>
            <label>
              Slug (optional)
              <input
                className="ds-input"
                value={createForm.slug}
                onChange={(event) => setCreateForm({ ...createForm, slug: event.target.value })}
                placeholder="e.g. gcm-objectives"
              />
            </label>
            <label>
              Description
              <input
                className="ds-input"
                value={createForm.description}
                onChange={(event) => setCreateForm({ ...createForm, description: event.target.value })}
              />
            </label>
            <label>
              Source URL (optional)
              <input
                className="ds-input"
                value={createForm.source_url}
                onChange={(event) => setCreateForm({ ...createForm, source_url: event.target.value })}
              />
            </label>
            <div style={{ display: "flex", gap: "var(--space-1)" }}>
              <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy}>
                Create draft framework
              </button>
              <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setShowCreate(false)}>
                Cancel
              </button>
            </div>
          </form>
        )}

        {showImport && (
          <div style={{ marginBottom: "var(--space-3)", maxWidth: "42rem" }}>
            <form onSubmit={importDefinitionFile} style={{ display: "grid", gap: "var(--space-2)", marginBottom: "var(--space-3)" }}>
              <h4 style={{ margin: 0 }}>Import a framework definition (.json or .yaml)</h4>
              <p className="ds-field__hint" style={{ margin: 0 }}>
                A file exported with <strong>Export JSON</strong> / <strong>Export YAML</strong> from any knowledge base. Components and links are keyed by component code; the import lands as an editable draft, and creates the next version if a framework with the same slug already exists.
              </p>
              <label>
                Framework file
                <input
                  type="file"
                  accept=".json,.yaml,.yml,application/json,application/x-yaml,text/yaml"
                  onChange={async (event) => {
                    const file = event.target.files?.[0];
                    if (!file) return;
                    setDefinitionText(await readFileText(file));
                    setDefinitionFileName(file.name);
                  }}
                />
              </label>
              {definitionFileName && (
                <p className="ds-field__hint" style={{ margin: 0 }}>
                  Loaded {definitionFileName} ({definitionText.length.toLocaleString()} characters)
                </p>
              )}
              <label>
                Override framework name (optional)
                <input
                  className="ds-input"
                  value={importForm.name}
                  onChange={(event) => setImportForm({ ...importForm, name: event.target.value })}
                  placeholder="Uses the name inside the file"
                />
              </label>
              <div style={{ display: "flex", gap: "var(--space-1)" }}>
                <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy || !definitionText.trim()}>
                  Import as draft
                </button>
                <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setShowImport(false)}>
                  Cancel
                </button>
              </div>
            </form>
            <form onSubmit={importFramework} style={{ display: "grid", gap: "var(--space-2)" }}>
              <h4 style={{ margin: 0 }}>Or import a vocabulary directory (server-side)</h4>
              <p className="ds-field__hint" style={{ margin: 0 }}>
                The directory is read once; the import creates the framework, its components and crosswalk links, and publishes the version.
              </p>
              <label>
                Vocabulary directory
                <input
                  className="ds-input"
                  value={importForm.directory}
                  onChange={(event) => setImportForm({ ...importForm, directory: event.target.value })}
                  placeholder="/path/on/server/to/vocabulary"
                  required
                />
              </label>
              <label>
                Imported framework name
                <input
                  className="ds-input"
                  value={importForm.name}
                  onChange={(event) => setImportForm({ ...importForm, name: event.target.value })}
                  required
                />
              </label>
              <div style={{ display: "flex", gap: "var(--space-1)" }}>
                <button type="submit" className="ds-btn ds-btn--secondary ds-btn--sm" disabled={busy}>
                  Import &amp; publish
                </button>
              </div>
            </form>
          </div>
        )}

        {scoreFrameworkIds.length > 0 && (
          <p className="ds-field__hint" aria-live="polite">
            Scoring targets selected:{" "}
            {frameworks
              .filter((fw) => scoreFrameworkIds.includes(fw.id))
              .map((fw) => `${fw.name} v${fw.version}`)
              .join(", ")}
            .{" "}
            <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setScoreFrameworkIds([])}>
              Clear
            </button>
          </p>
        )}

        {frameworks.length === 0 ? (
          <div className="ds-empty">
            <i className="fa-solid fa-bullseye" aria-hidden="true" />
            <p>No framework yet.</p>
            <p className="ds-field__hint">
              Create one here, or import a published vocabulary to start classifying documents.
            </p>
          </div>
        ) : (
          <div className="ds-table-wrap">
            <table className="ds-table ds-table--stack">
              <thead>
                <tr>
                  <th scope="col">Score</th>
                  <th scope="col">Framework</th>
                  <th scope="col">Version</th>
                  <th scope="col">Status</th>
                  <th scope="col">Components</th>
                  <th scope="col">Published</th>
                  <th scope="col">Action</th>
                </tr>
              </thead>
              <tbody>
                {frameworks.map((framework) => (
                  <tr key={framework.id}>
                    <td data-label="Score">
                      {framework.status === "published" ? (
                        <input
                          type="checkbox"
                          aria-label={`Score against ${framework.name} v${framework.version}`}
                          checked={scoreFrameworkIds.includes(framework.id)}
                          onChange={() => toggleScoreFramework(framework.id)}
                          disabled={busy}
                        />
                      ) : (
                        <span className="ds-field__hint" title="Publish this draft to score against it">—</span>
                      )}
                    </td>
                    <td data-label="Framework">
                      <strong>{framework.name}</strong>
                      {framework.description && (
                        <div className="ds-field__hint">{framework.description}</div>
                      )}
                    </td>
                    <td data-label="Version">v{framework.version}</td>
                    <td data-label="Status">
                      <span className={`ds-badge ${FRAMEWORK_STATUS_TONE[framework.status] ?? statusTone(framework.status)}`}>
                        {framework.status}
                      </span>
                    </td>
                    <td data-label="Components">
                      {framework.component_count ?? (framework.id === selectedId ? detail?.components.length : "—")}
                    </td>
                    <td data-label="Published">{formatDate(framework.published_at)}</td>
                    <td data-label="Action">
                      <button
                        type="button"
                        className="ds-btn ds-btn--ghost ds-btn--sm"
                        aria-pressed={framework.id === selectedId}
                        onClick={() => selectFramework(framework.id)}
                      >
                        {framework.id === selectedId ? "Selected" : "Open"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {detail && (
        <>
          {/* ------------------------------------------------------------ */}
          {/* Components                                                   */}
          {/* ------------------------------------------------------------ */}
          <section className="ds-card" style={{ marginBottom: "var(--space-4)" }}>
            <div className="ds-card__header" style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", justifyContent: "space-between", alignItems: "center" }}>
              <div>
                <h3 className="ds-card__title" style={{ marginTop: 0 }}>
                  Components of {detail.name} v{detail.version}
                </h3>
                <p className="ds-card__description">
                  Nested levels: an objective at level 1, its outcomes at level 2, and so on.
                </p>
              </div>
              <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap" }}>
                {detail.status !== "published" && components.length > 0 && (
                  <button
                    type="button"
                    className="ds-btn ds-btn--primary ds-btn--sm"
                    onClick={publishFramework}
                    disabled={busy}
                  >
                    <i className="fa-solid fa-lock" aria-hidden="true" /> Publish version
                  </button>
                )}
                {detail.status !== "published" && (
                  <button
                    type="button"
                    className="ds-btn ds-btn--secondary ds-btn--sm"
                    onClick={() =>
                      setEditingMeta({
                        name: detail.name,
                        description: detail.description || "",
                        source_url: detail.source_url || "",
                      })
                    }
                    disabled={busy}
                  >
                    <i className="fa-solid fa-pen" aria-hidden="true" /> Edit details
                  </button>
                )}
                {detail.status === "published" && (
                  <button
                    type="button"
                    className="ds-btn ds-btn--secondary ds-btn--sm"
                    onClick={createNewVersion}
                    disabled={busy}
                    title="Published versions are immutable: clone into a new draft version to edit"
                  >
                    <i className="fa-solid fa-code-branch" aria-hidden="true" /> New version to edit
                  </button>
                )}
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={() => exportFramework("json")}
                  disabled={busy}
                >
                  <i className="fa-solid fa-download" aria-hidden="true" /> Export JSON
                </button>
                <button
                  type="button"
                  className="ds-btn ds-btn--secondary ds-btn--sm"
                  onClick={() => exportFramework("yaml")}
                  disabled={busy}
                >
                  <i className="fa-solid fa-download" aria-hidden="true" /> Export YAML
                </button>
              </div>
            </div>

            {editingMeta && (
              <form onSubmit={updateFrameworkMeta} style={{ display: "grid", gap: "var(--space-2)", marginBottom: "var(--space-3)", maxWidth: "36rem" }}>
                <h4 style={{ margin: 0 }}>Edit framework details</h4>
                <label>
                  Framework name
                  <input
                    className="ds-input"
                    value={editingMeta.name}
                    onChange={(event) => setEditingMeta({ ...editingMeta, name: event.target.value })}
                    required
                  />
                </label>
                <label>
                  Description
                  <input
                    className="ds-input"
                    value={editingMeta.description}
                    onChange={(event) => setEditingMeta({ ...editingMeta, description: event.target.value })}
                  />
                </label>
                <label>
                  Source URL
                  <input
                    className="ds-input"
                    value={editingMeta.source_url}
                    onChange={(event) => setEditingMeta({ ...editingMeta, source_url: event.target.value })}
                  />
                </label>
                <div style={{ display: "flex", gap: "var(--space-1)" }}>
                  <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy}>
                    Save details
                  </button>
                  <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditingMeta(null)}>
                    Cancel
                  </button>
                </div>
              </form>
            )}

            {detail.status === "draft" && (
              <p className="ds-field__hint">
                This version is a draft. Edit its components below and publish it before scoring documents against it.
              </p>
            )}

            {components.length === 0 ? (
              <p className="ds-field__hint">No components declared yet.</p>
            ) : (
              componentsByLevel.map((group) => (
                <div key={group.level} style={{ marginBottom: "var(--space-3)" }}>
                  <h4 style={{ margin: "var(--space-2) 0" }}>Level {group.level}</h4>
                  <div className="ds-table-wrap">
                    <table className="ds-table ds-table--stack">
                      <thead>
                        <tr>
                          <th scope="col">Code</th>
                          <th scope="col">Title</th>
                          <th scope="col">Description</th>
                          <th scope="col">Evidence</th>
                          {detail.status !== "published" && <th scope="col">Edit</th>}
                        </tr>
                      </thead>
                      <tbody>
                        {group.items.map((component) => (
                          editingComponent?.id === component.id ? (
                            <tr key={component.id}>
                              <td colSpan={5}>
                                <form onSubmit={saveComponent} style={{ display: "grid", gap: "var(--space-2)" }}>
                                  <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(10rem, 1fr))", gap: "var(--space-2)" }}>
                                    <label>
                                      Code
                                      <input
                                        className="ds-input"
                                        value={editingComponent.code}
                                        onChange={(event) => setEditingComponent({ ...editingComponent, code: event.target.value })}
                                        required
                                      />
                                    </label>
                                    <label>
                                      Level
                                      <input
                                        className="ds-input"
                                        type="number"
                                        min={1}
                                        max={10}
                                        value={editingComponent.level}
                                        onChange={(event) => setEditingComponent({ ...editingComponent, level: event.target.value })}
                                      />
                                    </label>
                                    <label>
                                      Parent code (blank = top level)
                                      <input
                                        className="ds-input"
                                        value={editingComponent.parent_code}
                                        onChange={(event) => setEditingComponent({ ...editingComponent, parent_code: event.target.value })}
                                      />
                                    </label>
                                  </div>
                                  <label>
                                    Title
                                    <input
                                      className="ds-input"
                                      value={editingComponent.title}
                                      onChange={(event) => setEditingComponent({ ...editingComponent, title: event.target.value })}
                                      required
                                    />
                                  </label>
                                  <label>
                                    Description
                                    <input
                                      className="ds-input"
                                      value={editingComponent.description}
                                      onChange={(event) => setEditingComponent({ ...editingComponent, description: event.target.value })}
                                    />
                                  </label>
                                  <div style={{ display: "flex", gap: "var(--space-1)" }}>
                                    <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy}>
                                      Save component
                                    </button>
                                    <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setEditingComponent(null)}>
                                      Cancel
                                    </button>
                                  </div>
                                </form>
                              </td>
                            </tr>
                          ) : (
                            <tr key={component.id}>
                              <td data-label="Code"><code>{component.code}</code></td>
                              <td data-label="Title"><strong>{component.title}</strong></td>
                              <td data-label="Description">{component.description || "—"}</td>
                              <td data-label="Evidence">
                                <button
                                  type="button"
                                  className="ds-btn ds-btn--ghost ds-btn--sm"
                                  onClick={() => showComponentDocuments(component)}
                                  aria-label={`Show documents for ${component.code}`}
                                >
                                  Which documents?
                                </button>
                              </td>
                              {detail.status !== "published" && (
                                <td data-label="Edit">
                                  <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap" }}>
                                    <button
                                      type="button"
                                      className="ds-btn ds-btn--ghost ds-btn--sm"
                                      onClick={() => startEditComponent(component)}
                                      disabled={busy}
                                      aria-label={`Edit component ${component.code}`}
                                    >
                                      Edit
                                    </button>
                                    <button
                                      type="button"
                                      className="ds-btn ds-btn--ghost ds-btn--sm"
                                      onClick={() => deleteComponent(component)}
                                      disabled={busy}
                                      aria-label={`Delete component ${component.code}`}
                                    >
                                      Delete
                                    </button>
                                  </div>
                                </td>
                              )}
                            </tr>
                          )
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              ))
            )}

            {detail.status !== "published" && (
              <form onSubmit={addComponents} style={{ marginTop: "var(--space-3)" }}>
                <label style={{ display: "block" }}>
                  Components (one per line: code | title | description | level | parent code)
                  <textarea
                    className="ds-textarea"
                    rows={4}
                    value={componentsText}
                    onChange={(event) => setComponentsText(event.target.value)}
                    placeholder={"O1 | Protection | Persons of concern access protection | 1\nO1.1 | Asylum access | Access to asylum procedures | 2 | O1"}
                    style={{ width: "100%", fontFamily: "ui-monospace, monospace" }}
                  />
                </label>
                <p className="ds-field__hint" style={{ margin: "var(--space-1) 0 0" }}>
                  The last two columns are the level and the parent code. Write <code>None</code> (or
                  leave a cell blank) for a top-level component. If the level cell holds a label such as
                  <em> Impact</em> or <em>Outcome</em>, it is kept as the component's kind and the level is
                  inferred from the parent chain.
                </p>
                <button type="submit" className="ds-btn ds-btn--secondary ds-btn--sm" disabled={busy || !componentsText.trim()} style={{ marginTop: "var(--space-1)" }}>
                  <i className="fa-solid fa-plus" aria-hidden="true" /> Add components
                </button>
              </form>
            )}
          </section>

          {componentEvidence && (
            <section className="ds-card" style={{ marginBottom: "var(--space-4)" }} aria-label="Component evidence">
              <div className="ds-card__header" style={{ display: "flex", justifyContent: "space-between", gap: "var(--space-2)", alignItems: "center" }}>
                <div>
                  <h3 className="ds-card__title" style={{ marginTop: 0 }}>
                    Evidence documents for {componentEvidence.component.code} — {componentEvidence.component.title}
                  </h3>
                  <p className="ds-card__description">
                    Documents scored at Peripheral or above against this component, strongest first.
                  </p>
                </div>
                <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setComponentEvidence(null)}>
                  Hide
                </button>
              </div>
              {componentEvidence.mappings.length === 0 ? (
                <p className="ds-field__hint">
                  No document has been scored at or above Peripheral for this component yet.
                </p>
              ) : (
                <ul style={{ listStyle: "none", padding: 0, margin: 0, display: "grid", gap: "var(--space-2)" }}>
                  {componentEvidence.mappings.map((mapping) => (
                    <li key={mapping.id} className="ds-card" style={{ padding: "var(--space-2)" }}>
                      <div style={{ display: "flex", gap: "var(--space-2)", alignItems: "baseline", flexWrap: "wrap" }}>
                        <strong>{mapping.document_title || documentTitles[mapping.document_id] || mapping.document_id}</strong>
                        <span className={`ds-badge ${bandTone(mapping.band)}`}>
                          {BAND_LABEL[mapping.band] || mapping.band} · {mapping.score.toFixed(2)}
                        </span>
                        {mapping.evidence?.verified === true && (
                          <span className="ds-badge ds-badge--success">quote verified</span>
                        )}
                        {mapping.evidence?.verified === false && (
                          <span className="ds-badge ds-badge--warning">quote unverified</span>
                        )}
                      </div>
                      {mapping.evidence?.quote && (
                        <blockquote style={{ margin: "var(--space-1) 0", paddingLeft: "var(--space-2)", borderLeft: "2px solid var(--color-border-strong)" }}>
                          {mapping.evidence.quote}
                        </blockquote>
                      )}
                      {mapping.reasoning && <p className="ds-field__hint" style={{ margin: 0 }}>{mapping.reasoning}</p>}
                    </li>
                  ))}
                </ul>
              )}
            </section>
          )}

        </>
      )}
        </>
      )}
      {tab === "score" && (
        <>
          {/* ------------------------------------------------------------ */}
          {/* Scoring                                                      */}
          {/* ------------------------------------------------------------ */}
          <section className="ds-card" style={{ marginBottom: "var(--space-4)" }}>
            <div className="ds-card__header">
              <h3 className="ds-card__title" style={{ marginTop: 0 }}>Score documents against frameworks</h3>
              <p className="ds-card__description">
                A mapping run scores each chosen document against one framework's components. Choose one or several published frameworks below to score the selected documents against all of them in one pass. The model returns a score per component; the band is derived from the score by code, and the quoted passage above Peripheral is verified against the text the model read.
              </p>
            </div>

            <div style={{ marginBottom: "var(--space-2)" }}>
              <strong>Frameworks to score against ({targetFrameworks.length} selected)</strong>
              {frameworks.filter((fw) => fw.status === "published").length === 0 ? (
                <p className="ds-field__hint">
                  No published framework yet. Publish a framework version first — scores must stay attributable to a frozen wording.
                </p>
              ) : (
                <div style={{ display: "grid", gap: "var(--space-1)", marginTop: "var(--space-1)", marginBottom: "var(--space-1)" }}>
                  {frameworks
                    .filter((fw) => fw.status === "published")
                    .map((fw) => (
                      <label key={fw.id} style={{ display: "flex", gap: "var(--space-1)", alignItems: "center" }}>
                        <input
                          type="checkbox"
                          aria-label={`Use ${fw.name} v${fw.version} for scoring`}
                          checked={targetFrameworks.some((item) => item.id === fw.id)}
                          onChange={() => toggleScoreFramework(fw.id)}
                          disabled={busy}
                        />
                        <span>
                          {fw.name} <span className="ds-field__hint">v{fw.version}</span>
                        </span>
                      </label>
                    ))}
                </div>
              )}
              <p className="ds-field__hint" style={{ margin: 0 }}>
                Tick several to score the same documents against multiple frameworks at once; each framework gets its own mapping run.
              </p>
            </div>

            <div style={{ marginBottom: "var(--space-2)" }}>
              <div style={{ display: "flex", gap: "var(--space-1)", flexWrap: "wrap", alignItems: "center", marginBottom: "var(--space-1)" }}>
                <strong>Documents to score ({selectedDocIds.length} selected)</strong>
                <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={selectAllIngested} disabled={busy || ingestedDocuments.length === 0}>
                  Select all ingested ({ingestedDocuments.length})
                </button>
                <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={() => setSelectedDocIds([])} disabled={busy || selectedDocIds.length === 0}>
                  Clear selection
                </button>
              </div>
              {ingestedDocuments.length === 0 ? (
                <p className="ds-field__hint">
                  No ingested document yet. Mapping scores a document's text, so ingest documents first.
                </p>
              ) : (
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(18rem, 1fr))", gap: "var(--space-1)", maxHeight: "14rem", overflowY: "auto", padding: "var(--space-1)", border: "1px solid var(--color-border)" }}>
                  {ingestedDocuments.map((doc) => (
                    <label key={doc.id} style={{ display: "flex", gap: "var(--space-1)", alignItems: "center" }}>
                      <input
                        type="checkbox"
                        checked={selectedDocIds.includes(doc.id)}
                        onChange={() => toggleDocument(doc.id)}
                        disabled={busy}
                      />
                      <span title={doc.id}>{doc.title || doc.id}</span>
                    </label>
                  ))}
                </div>
              )}
            </div>
            <button
              type="button"
              className="ds-btn ds-btn--primary ds-btn--sm"
              onClick={scoreDocuments}
              disabled={busy || selectedDocIds.length === 0 || targetFrameworks.length === 0}
            >
              <i className="fa-solid fa-play" aria-hidden="true" />{" "}
              {busy
                ? "Scoring…"
                : `Score ${selectedDocIds.length || ""} document(s) against ${targetFrameworks.length || ""} framework(s)`}
            </button>

          </section>
        </>
      )}
      {tab === "runs" && (
        <section className="ds-card" style={{ marginBottom: "var(--space-4)" }}>
            <div style={{ marginTop: 0 }}>
              <h4 style={{ marginTop: 0 }}>Mapping runs</h4>
              {runs.length === 0 ? (
                <p className="ds-field__hint">No scoring run yet for this framework version.</p>
              ) : (
                <div className="ds-table-wrap">
                  <table className="ds-table ds-table--stack">
                    <thead>
                      <tr>
                        <th scope="col">Run</th>
                        <th scope="col">Status</th>
                        <th scope="col">Started</th>
                        <th scope="col">Documents</th>
                        <th scope="col">Scores</th>
                        <th scope="col">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {runs.map((run) => (
                        <tr key={run.id}>
                          <td data-label="Run"><code>{run.id.slice(0, 12)}</code></td>
                          <td data-label="Status">
                            <span className={`ds-badge ${statusTone(run.status)}`}>{run.status}</span>
                          </td>
                          <td data-label="Started">{formatDate(run.started_at)}</td>
                          <td data-label="Documents">{run.summary?.documents ?? "—"}</td>
                          <td data-label="Scores">{run.summary?.scores ?? "—"}</td>
                          <td data-label="Action">
                            <button
                              type="button"
                              className="ds-btn ds-btn--ghost ds-btn--sm"
                              aria-pressed={run.id === selectedRunId}
                              onClick={() => setSelectedRunId(run.id)}
                            >
                              {run.id === selectedRunId ? "Selected" : "View"}
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {selectedRun && (
                <div style={{ marginTop: "var(--space-3)" }} aria-label="Run summary">
                  <h4 style={{ marginTop: 0 }}>Run summary</h4>
                  {selectedRun.status === "failed" && (
                    <p className="ds-field__hint" role="alert">Run failed: {selectedRun.error || "unknown error"}</p>
                  )}
                  <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginBottom: "var(--space-2)" }}>
                    <span className="ds-badge">documents: {selectedRun.summary?.documents ?? 0}</span>
                    <span className="ds-badge">scores: {selectedRun.summary?.scores ?? 0}</span>
                    <span className="ds-badge">
                      unverified quotes: {selectedRun.summary?.unverified_evidence ?? 0}
                    </span>
                    {selectedRun.summary?.threshold !== undefined && (
                      <span className="ds-badge">relevant threshold: {selectedRun.summary.threshold}</span>
                    )}
                  </div>
                  {selectedRun.summary?.bands && (
                    <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginBottom: "var(--space-2)" }}>
                      {BANDS.map((band) => (
                        <span key={band} className={`ds-badge ${bandTone(band)}`}>
                          {BAND_LABEL[band]}: {selectedRun.summary?.bands?.[band] ?? 0}
                        </span>
                      ))}
                    </div>
                  )}
                  {selectedRun.summary?.inflation?.suspected && (
                    <div className="ds-alert ds-alert--warning" role="status" style={{ marginBottom: "var(--space-2)" }}>
                      <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
                      <p className="ds-alert__body">
                        Inflation suspected: {selectedRun.summary.inflation.count_at_or_above} components scored at or above the threshold
                        {selectedRun.summary.inflation.max_expected !== undefined
                          ? ` (expected at most ${selectedRun.summary.inflation.max_expected})`
                          : ""}.
                        Relevance may be spread too thinly — review the scores before relying on this run.
                      </p>
                    </div>
                  )}
                  {(selectedRun.summary?.per_document || []).length > 0 && (
                    <ul style={{ listStyle: "none", padding: 0, margin: 0, display: "grid", gap: "var(--space-1)" }}>
                      {(selectedRun.summary?.per_document || []).map((item, index) => (
                        <li key={`${item.document_id}-${index}`}>
                          <strong>{documentTitles[item.document_id] || item.document_id}</strong>
                          {item.reason ? (
                            <span className="ds-field__hint"> — {item.reason}</span>
                          ) : (
                            <span className="ds-field__hint">
                              {" "}
                              — top:{" "}
                              {(item.top || []).length === 0
                                ? "none above threshold"
                                : (item.top || [])
                                    .map((code) => (componentTitles[code] ? `${code} ${componentTitles[code]}` : code))
                                    .join(", ")}
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
        </section>
      )}
    </div>
  );
}
