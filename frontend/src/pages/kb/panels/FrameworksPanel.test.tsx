/**
 * The strategic-framework mapping screen.
 *
 * The capability existed only through the API; these tests pin the interface
 * that now exposes it: the framework list, publishing a draft, adding
 * components, scoring documents, reading a run summary and asking which
 * documents are evidence for one component.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPatch = vi.fn();
const kbDelete = vi.fn();
const kbDownload = vi.fn();
const readFileText = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbDelete: (...args: any[]) => kbDelete(...args),
  kbDownload: (...args: any[]) => kbDownload(...args),
  readFileText: (...args: any[]) => readFileText(...args),
  statusTone: (status: string) => (status === "failed" ? "ds-badge--danger" : "ds-badge--info"),
  formatDate: (value: any) => value || "—",
}));

import FrameworksPanel, { parseComponentLines } from "./FrameworksPanel";

function renderPanel(node: React.ReactElement) {
  return render(<MemoryRouter>{node}</MemoryRouter>);
}

const instance = { id: "kbi_test", name: "KB" } as any;

const FRAMEWORKS = [
  {
    id: "kbfw_1",
    name: "GCM Objectives",
    slug: "gcm-objectives",
    version: 1,
    status: "published",
    description: "Global Compact for Migration objectives",
    source_url: null,
    settings: {},
    created_at: "2026-12-01T00:00:00Z",
    published_at: "2026-12-01T00:00:00Z",
    component_count: 2,
  },
  {
    id: "kbfw_2",
    name: "Work in progress",
    slug: "wip",
    version: 1,
    status: "draft",
    description: null,
    source_url: null,
    settings: {},
    created_at: "2026-12-10T00:00:00Z",
    published_at: null,
    component_count: 1,
  },
];

const COMPONENTS = [
  {
    id: "kbfc_1",
    framework_id: "kbfw_1",
    code: "O1",
    title: "Protection",
    description: "Persons of concern access protection",
    level: 1,
    parent_id: null,
  },
  {
    id: "kbfc_2",
    framework_id: "kbfw_1",
    code: "O1.1",
    title: "Asylum access",
    description: "Access to asylum procedures",
    level: 2,
    parent_id: null,
  },
];

const DRAFT_COMPONENTS = [
  {
    id: "kbfc_9",
    framework_id: "kbfw_2",
    code: "A1",
    title: "Draft objective",
    description: null,
    level: 1,
    parent_id: null,
  },
];

const DOCUMENTS = [
  { id: "kbd_1", title: "Annual Results Report 2025", status: "ingested", content_type: "application/pdf" },
  { id: "kbd_2", title: "Unvalidated brief", status: "candidate", content_type: "application/pdf" },
];

const SUMMARY = {
  documents: 1,
  scores: 2,
  unverified_evidence: 1,
  threshold: 0.66,
  bands: { FUNDAMENTAL: 1, RELEVANT: 1, PERIPHERAL: 0, NOT_RELEVANT: 0 },
  inflation: { suspected: false, count_at_or_above: 2, max_expected: 4, threshold: 0.66 },
  per_document: [
    {
      document_id: "kbd_1",
      narrowed: false,
      components: 2,
      top: ["O1", "O1.1"],
    },
  ],
};

const initialRuns = [
  {
    id: "kbmr_1",
    framework_id: "kbfw_1",
    status: "complete",
    scope: { document_ids: ["kbd_1"] },
    config: {},
    summary: SUMMARY,
    error: null,
    started_at: "2026-12-15T10:00:00Z",
    finished_at: "2026-12-15T10:01:00Z",
  },
];

const MAPPINGS = [
  {
    id: "kbdm_1",
    document_id: "kbd_1",
    component_id: "kbfc_1",
    run_id: "kbmr_1",
    score: 0.88,
    band: "FUNDAMENTAL",
    reasoning: "Primary subject of the report",
    evidence: { quote: "Protection is the first objective", verified: true },
    model: "test-model",
  },
];

let runsState: any[] = [];

function stubApi() {
  runsState = JSON.parse(JSON.stringify(initialRuns));
  kbGet.mockImplementation((path: string) => {
    if (path.endsWith("/frameworks")) return Promise.resolve({ frameworks: FRAMEWORKS });
    if (path.includes("/frameworks/kbfw_1")) {
      return Promise.resolve({ framework: { ...FRAMEWORKS[0], components: COMPONENTS } });
    }
    if (path.includes("/frameworks/kbfw_2")) {
      return Promise.resolve({ framework: { ...FRAMEWORKS[1], components: DRAFT_COMPONENTS } });
    }
    if (path.includes("/frameworks/kbfw_5")) {
      return Promise.resolve({
        framework: { ...FRAMEWORKS[0], id: "kbfw_5", version: 2, status: "draft", components: COMPONENTS },
      });
    }
    if (path.includes("/frameworks/kbfw_6")) {
      return Promise.resolve({
        framework: { ...FRAMEWORKS[1], id: "kbfw_6", name: "Imported Framework", components: [] },
      });
    }
    if (path.includes("/mapping-runs?framework_id=")) return Promise.resolve({ runs: runsState });
    if (path.includes("/framework-components/")) return Promise.resolve({ documents: MAPPINGS });
    if (path.includes("/documents?limit=")) return Promise.resolve({ documents: DOCUMENTS, total: 2 });
    return Promise.resolve({});
  });
  kbPatch.mockResolvedValue({});
  kbDelete.mockResolvedValue({ deleted: 1 });
  kbDownload.mockResolvedValue(undefined);
  readFileText.mockResolvedValue('{"format":"metamorph.framework/v1","name":"Imported Framework"}');
  kbPost.mockImplementation((path: string, body: any) => {
    if (path.endsWith("/frameworks/kbfw_2/publish")) {
      return Promise.resolve({ framework: { ...FRAMEWORKS[1], status: "published" } });
    }
    if (path.endsWith("/new-version")) {
      return Promise.resolve({
        framework: {
          ...FRAMEWORKS[0],
          id: "kbfw_5",
          version: 2,
          status: "draft",
          components: COMPONENTS,
          cloned: true,
        },
      });
    }
    if (path.endsWith("/import-definition")) {
      return Promise.resolve({
        framework: { ...FRAMEWORKS[1], id: "kbfw_6", name: "Imported Framework", version: 1, status: "draft" },
      });
    }
    if (path.endsWith("/mapping-runs")) {
      return Promise.resolve({
        run: { ...initialRuns[0], id: "kbmr_2", status: "queued", summary: {} },
      });
    }
    if (path.endsWith("/mapping-runs/kbmr_2/execute")) {
      const run = {
        ...initialRuns[0],
        id: "kbmr_2",
        status: "complete",
        summary: SUMMARY,
        started_at: "2026-12-15T11:00:00Z",
      };
      runsState = [run, ...runsState];
      return Promise.resolve({ run });
    }
    if (path.endsWith("/components")) {
      return Promise.resolve({ added: { components: 1, links: 0 } });
    }
    if (path.endsWith("/frameworks")) {
      return Promise.resolve({
        framework: { ...FRAMEWORKS[1], id: "kbfw_3", name: body.name, status: "draft" },
      });
    }
    return Promise.resolve({});
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  stubApi();
  vi.spyOn(window, "confirm").mockReturnValue(true);
});

describe("FrameworksPanel", () => {
  it("explains what a framework is and lists the frameworks", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    expect(await screen.findByRole("heading", { name: /Frameworks & document mapping/i })).toBeInTheDocument();
    expect(screen.getByText(/separate from the ontology/i)).toBeInTheDocument();
    expect((await screen.findAllByText("GCM Objectives")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("Work in progress").length).toBeGreaterThan(0);
    expect(screen.getAllByText(/v1/).length).toBeGreaterThan(0);
  });

  it("opens a framework, shows its components and asks which documents are evidence", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    expect(await screen.findByText("Components of GCM Objectives v1")).toBeInTheDocument();
    expect(screen.getByText("Asylum access")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show documents for O1" }));
    });

    await waitFor(() =>
      expect(kbGet).toHaveBeenCalledWith(
        "/instances/kbi_test/framework-components/kbfc_1/documents?min_band=PERIPHERAL&limit=50"
      )
    );
    expect(await screen.findByText(/Evidence documents for O1 — Protection/i)).toBeInTheDocument();
    expect(screen.getByText("Protection is the first objective")).toBeInTheDocument();
    expect(screen.getByText("quote verified")).toBeInTheDocument();
  });

  it("shows an existing run summary with bands and per-document top components", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    const runsTab = await screen.findByRole("tab", { name: /Mapping runs/i });
    await act(async () => {
      fireEvent.click(runsTab);
    });
    expect(await screen.findByText("Run summary")).toBeInTheDocument();
    expect(screen.getByText("documents: 1")).toBeInTheDocument();
    expect(screen.getByText("scores: 2")).toBeInTheDocument();
    expect(screen.getByText("Fundamental: 1")).toBeInTheDocument();
    expect(screen.getByText(/O1 Protection, O1\.1 Asylum access/)).toBeInTheDocument();
    expect(screen.getAllByText(/Annual Results Report 2025/).length).toBeGreaterThan(0);
  });

  it("scores selected ingested documents through a new mapping run", async () => {
    const onChanged = vi.fn().mockResolvedValue(undefined);
    renderPanel(<FrameworksPanel instance={instance} onChanged={onChanged} />);
    const scoreTab = await screen.findByRole("tab", { name: /Score documents/i });
    await act(async () => {
      fireEvent.click(scoreTab);
    });
    const doc = await screen.findByLabelText("Annual Results Report 2025");
    // Only ingested documents are selectable.
    expect(screen.queryByLabelText("Unvalidated brief")).not.toBeInTheDocument();

    await act(async () => {
      fireEvent.click(doc);
    });
    expect(screen.getByText(/Documents to score \(1 selected\)/)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Score 1 document\(s\) against 1 framework\(s\)/i }));
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/mapping-runs", {
        framework_id: "kbfw_1",
        document_ids: ["kbd_1"],
      })
    );
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/mapping-runs/kbmr_2/execute",
        {}
      )
    );
    expect(await screen.findByText(/Scored 1 document\(s\) against 1 framework\(s\): 2 score\(s\), 1 unverified quote\(s\)/i)).toBeInTheDocument();
    expect(await screen.findByText("documents: 1")).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
  });

  it("publishes a draft framework after confirmation", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findAllByText("GCM Objectives");
    const openButtons = screen.getAllByRole("button", { name: /^Open$/ });
    await act(async () => {
      fireEvent.click(openButtons[0]);
    });
    expect(await screen.findByText("Components of Work in progress v1")).toBeInTheDocument();
    expect(screen.getByText("Draft objective")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Publish version/i }));
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/frameworks/kbfw_2/publish")
    );
    expect(await screen.findByText(/Published “Work in progress”/i)).toBeInTheDocument();
  });

  it("adds components parsed from the textarea", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findAllByText("GCM Objectives");
    const openButtons = screen.getAllByRole("button", { name: /^Open$/ });
    await act(async () => {
      fireEvent.click(openButtons[0]);
    });
    expect(await screen.findByText("Components of Work in progress v1")).toBeInTheDocument();

    const textarea = screen.getByLabelText(/Components \(one per line/i);
    fireEvent.change(textarea, {
      target: { value: "O2 | Durable solutions | Support durable solutions | 1\nO2.1 | Local integration | Local integration pathways | 2 | O2" },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Add components/i }));
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/frameworks/kbfw_2/components",
        {
          components: [
            {
              code: "O2",
              title: "Durable solutions",
              description: "Support durable solutions",
              level: 1,
              parent_code: null,
            },
            {
              code: "O2.1",
              title: "Local integration",
              description: "Local integration pathways",
              level: 2,
              parent_code: "O2",
            },
          ],
          links: [],
        }
      )
    );
  });

  it("scores the same documents against several frameworks in one pass", async () => {
    const SECOND = {
      ...FRAMEWORKS[0],
      id: "kbfw_4",
      name: "Results Framework",
      slug: "results-framework",
    };
    const baseGet = kbGet.getMockImplementation()!;
    kbGet.mockImplementation((path: string) =>
      path.endsWith("/frameworks")
        ? Promise.resolve({ frameworks: [...FRAMEWORKS, SECOND] })
        : baseGet(path)
    );

    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    const scoreTab = await screen.findByRole("tab", { name: /Score documents/i });
    await act(async () => {
      fireEvent.click(scoreTab);
    });
    const doc = await screen.findByLabelText("Annual Results Report 2025");
    await act(async () => {
      fireEvent.click(doc);
    });

    const gcm = screen.getByLabelText("Use GCM Objectives v1 for scoring");
    const results = screen.getByLabelText("Use Results Framework v1 for scoring");
    await act(async () => {
      fireEvent.click(gcm);
      fireEvent.click(results);
    });
    expect(screen.getByText(/Frameworks to score against \(2 selected\)/)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Score 1 document\(s\) against 2 framework\(s\)/i }));
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/mapping-runs", {
        framework_id: "kbfw_1",
        document_ids: ["kbd_1"],
      })
    );
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/mapping-runs", {
        framework_id: "kbfw_4",
        document_ids: ["kbd_1"],
      })
    );
    expect(await screen.findByText(/Scored 1 document\(s\) against 2 framework\(s\)/i)).toBeInTheDocument();
  });

  it("edits a draft framework's details", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findAllByText("GCM Objectives");
    await act(async () => {
      fireEvent.click(screen.getAllByRole("button", { name: /^Open$/ })[0]);
    });
    expect(await screen.findByText("Components of Work in progress v1")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Edit details/i }));
    });
    const nameInput = screen.getByLabelText("Framework name");
    fireEvent.change(nameInput, { target: { value: "Renamed framework" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save details/i }));
    });

    await waitFor(() =>
      expect(kbPatch).toHaveBeenCalledWith("/instances/kbi_test/frameworks/kbfw_2", {
        name: "Renamed framework",
        description: "",
        source_url: "",
      })
    );
    expect(await screen.findByText(/Framework details updated/i)).toBeInTheDocument();
  });

  it("clones a published framework into a new draft version", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    expect(await screen.findByRole("button", { name: /New version to edit/i })).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /New version to edit/i }));
    });
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/frameworks/kbfw_1/new-version")
    );
    expect(await screen.findByText(/Created draft v2 of/i)).toBeInTheDocument();
  });

  it("exports the selected framework as JSON and YAML", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findByRole("button", { name: /Export JSON/i });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Export JSON/i }));
    });
    await waitFor(() =>
      expect(kbDownload).toHaveBeenCalledWith(
        "/instances/kbi_test/frameworks/kbfw_1/export?format=json",
        "gcm-objectives-v1.json"
      )
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Export YAML/i }));
    });
    await waitFor(() =>
      expect(kbDownload).toHaveBeenCalledWith(
        "/instances/kbi_test/frameworks/kbfw_1/export?format=yaml",
        "gcm-objectives-v1.yaml"
      )
    );
  });

  it("imports a framework definition file as a draft", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findAllByText("GCM Objectives");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Import framework/i }));
    });
    const fileInput = screen.getByLabelText(/Framework file/i);
    const file = new File(['{"format":"metamorph.framework/v1"}'], "framework.json", {
      type: "application/json",
    });
    await act(async () => {
      fireEvent.change(fileInput, { target: { files: [file] } });
    });
    expect(await screen.findByText(/Loaded framework.json/i)).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Import as draft/i }));
    });
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/frameworks/import-definition", {
        definition_text: '{"format":"metamorph.framework/v1","name":"Imported Framework"}',
        publish: false,
      })
    );
    expect(await screen.findByText(/Imported “Imported Framework” as draft v1/i)).toBeInTheDocument();
  });

  it("edits and deletes a component in a draft", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findAllByText("GCM Objectives");
    await act(async () => {
      fireEvent.click(screen.getAllByRole("button", { name: /^Open$/ })[0]);
    });
    expect(await screen.findByText("Components of Work in progress v1")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Edit component A1" }));
    });
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Updated objective" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save component/i }));
    });
    await waitFor(() =>
      expect(kbPatch).toHaveBeenCalledWith("/instances/kbi_test/frameworks/kbfw_2/components/kbfc_9", {
        code: "A1",
        title: "Updated objective",
        description: "",
        level: 1,
        clear_parent: true,
      })
    );
    expect(await screen.findByText(/Component updated/i)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Delete component A1" }));
    });
    await waitFor(() =>
      expect(kbDelete).toHaveBeenCalledWith("/instances/kbi_test/frameworks/kbfw_2/components/kbfc_9")
    );
    expect(await screen.findByText(/Deleted 1 component\(s\)/i)).toBeInTheDocument();
  });

  it("creates a draft framework from the form", async () => {
    renderPanel(<FrameworksPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} />);
    await screen.findAllByText("GCM Objectives");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /New framework/i }));
    });
    fireEvent.change(screen.getByLabelText("Framework name"), { target: { value: "My results framework" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Create draft framework/i }));
    });
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/frameworks", {
        name: "My results framework",
        slug: undefined,
        description: undefined,
        source_url: undefined,
      })
    );
  });

  it("accepts None as an absent parent and infers levels from parent links", () => {
    const parsed = parseComponentLines(
      [
        "IMPACT1 | Attaining favourable protection environments | Intended changes | Impact | None",
        "OA1 | Access to territory | Interventions to ensure access | Outcome | IMPACT1",
        "EA17 | Systems and processes | Enhancing institutional systems | Enabling | None",
      ].join("\n")
    );
    expect(parsed).toEqual([
      {
        code: "IMPACT1",
        title: "Attaining favourable protection environments",
        description: "Intended changes",
        level: 1,
        parent_code: null,
        metadata: { kind: "Impact" },
      },
      {
        code: "OA1",
        title: "Access to territory",
        description: "Interventions to ensure access",
        level: 2,
        parent_code: "IMPACT1",
        metadata: { kind: "Outcome" },
      },
      {
        code: "EA17",
        title: "Systems and processes",
        description: "Enhancing institutional systems",
        level: 1,
        parent_code: null,
        metadata: { kind: "Enabling" },
      },
    ]);
  });

  it("refuses a parent that is not in the pasted rows, naming the row and the code", () => {
    expect(() =>
      parseComponentLines("OA1 | Access to territory | Interventions | Outcome | IMPACT9")
    ).toThrow(/OA1 → IMPACT9/);
  });

  it("resolves a pasted parent against components already in the framework", () => {
    const parsed = parseComponentLines(
      "OA1 | Access to territory | Interventions | Outcome | IMPACT1",
      [{ code: "IMPACT1", level: 1 }]
    );
    expect(parsed[0].parent_code).toBe("IMPACT1");
    expect(parsed[0].level).toBe(2);
  });
});
