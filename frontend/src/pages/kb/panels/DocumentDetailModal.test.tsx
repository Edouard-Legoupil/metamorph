/**
 * Document ingestion details modal.
 *
 * The modal must show the facts actually recorded (the triple table), the
 * extraction quality record (coverage, rejections, history, per-chunk reads),
 * and the per-document parameter editor that re-extracts one document without
 * changing the global defaults.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPut = vi.fn();
const kbPatch = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPut: (...args: any[]) => kbPut(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  statusTone: () => "",
  formatDate: (value: string) => value,
  shortHash: (value: string) => value,
}));

import DocumentDetailModal from "./DocumentDetailModal";

const instance = { id: "kbi_test", name: "Test KB", slug: "test-kb" } as any;

function detailResponse(overrides: Record<string, any> = {}) {
  return {
    document: {
      id: "kbd_1",
      title: "CERF Standard indicators",
      status: "ingested",
      content_type: "application/pdf",
      version: 1,
      content_hash: "abcdef1234567890",
      canonical_url: "upload:cerf.pdf",
      content_text: "# Standard indicators\n\nOutcome indicators",
      extraction_params: overrides,
    },
    extraction: {
      state: "extracted",
      version: 2,
      indexed: true,
      method: "rules+llm+chunked",
      degraded: "read 8 of 21 chunk(s); raise KB_EXTRACTION_LLM_MAX_CHUNKS to read more",
      language: "en",
      stats: { triples: 1, properties: 2, entities: 3, rejected: 1, unmapped: 0 },
      coverage: {
        chunks: 21,
        chunks_read: 8,
        chars_total: 19929,
        chars_read: 12395,
        coverage: 0.622,
        truncated: true,
        stopped_for_time: false,
        numeric_spans: 2,
        chunk_records: [
          {
            chunk_index: 0,
            position: 1,
            heading: "Overview",
            chars: 1200,
            status: "ok",
            entities: 1,
            triples: 1,
            properties: 2,
          },
          {
            chunk_index: 4,
            position: 2,
            heading: "Indicators",
            chars: 900,
            status: "failed",
            entities: 0,
            triples: 0,
            properties: 0,
          },
        ],
      },
      overrides,
      effective_params: { llm_max_chunks: 40, mode: "auto", gazetteer: true },
      triples: [
        {
          subject: "CERF",
          subject_type: "Organisation",
          predicate: "produced",
          object: "Standard indicators",
          object_type: "Entity",
          confidence: 0.9,
        },
      ],
      properties: [
        {
          entity: "Kenya",
          entity_type: "Country",
          property: "iso3",
          value: "KEN",
          fact_date: "2024-11-01",
          confidence: 0.8,
        },
      ],
      entities: [{ name: "CERF", entity_type: "Organisation", confidence: 0.8 }],
      rejected: [
        {
          kind: "entity",
          name: "Standard indicators",
          entity_type: "Organisation",
          reason: "a generic word is not an entity name",
          candidate: { name: "Standard indicators", entity_type: "Organisation", confidence: 0.8 },
        },
      ],
      unmapped: [],
      history: [
        {
          version: 2,
          at: "2026-12-14T10:00:00Z",
          method: "rules+llm+chunked",
          stats: { triples: 1, properties: 2, entities: 3 },
          coverage: { chunks: 21, chunks_read: 8 },
          overrides: {},
        },
      ],
      graph_registration: {
        at: "2026-12-14T10:01:00Z",
        extraction_version: 2,
        entities: 3,
        relationships: 1,
        withheld: { triples: 0, entities: 0, properties: 0 },
      },
    },
    extraction_param_specs: [
      { key: "mode", type: "enum", default: "auto", choices: ["auto", "rules", "llm"], description: "Mode" },
      { key: "llm_max_chunks", type: "int", default: 40, min: 1, description: "Maximum chunks read" },
      { key: "gazetteer", type: "bool", default: true, description: "Discover names" },
    ],
    advice: {
      verdict: "attention",
      headline: "Extraction is recorded in the graph; review the warnings and tune if needed.",
      checks: [
        { key: "coverage", label: "Document read", status: "warning", value: "8 of 21 chunk(s) (62%)" },
      ],
      recommendations: [
        {
          key: "raise_max_chunks",
          priority: "high",
          title: "Raise the chunk ceiling for this document",
          reason: "The model pass read 8 of 21 chunk(s).",
          instruction: "Set llm_max_chunks to 21 and re-extract.",
          params: { llm_max_chunks: 21 },
        },
      ],
      recommended_params: { llm_max_chunks: 21 },
      what_to_look_at: ["Coverage", "Rejected candidates", "Extracted content"],
    },
    metadata: {
      inherited: [],
      created: [],
      sources: [],
      site: null,
      graph: { entities_in_graph: 3, entity_types: ["Organisation"] },
    },
  };
}

async function renderModal(
  overrides: Record<string, any> = {},
  options: { jobs?: any[]; mappings?: any[] } = {}
) {
  const detail = detailResponse(overrides);
  const jobs = [...(options.jobs || [])];
  kbGet.mockImplementation((path: string) => {
    if (path.includes("/jobs/")) {
      const next = jobs.length > 1 ? jobs.shift() : jobs[0];
      return Promise.resolve({ job: next });
    }
    if (path.endsWith("/mappings")) {
      return Promise.resolve({ mappings: options.mappings || [] });
    }
    return Promise.resolve(detail);
  });
  await act(async () => {
    render(
      <DocumentDetailModal
        instance={instance}
        documentId="kbd_1"
        onClose={vi.fn()}
        onChanged={async () => {}}
      />
    );
  });
  await waitFor(() => expect(kbGet).toHaveBeenCalledWith("/instances/kbi_test/documents/kbd_1"));
  await waitFor(() => expect(screen.getAllByText("CERF").length).toBeGreaterThan(0));
}

describe("DocumentDetailModal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbPost.mockResolvedValue({});
    kbPut.mockResolvedValue({});
    kbPatch.mockResolvedValue({});
  });

  it("shows the recorded triples, coverage and rejections", async () => {
    await renderModal();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText("Triples recorded: 1")).toBeInTheDocument();
    expect(screen.getAllByText("Standard indicators").length).toBeGreaterThan(0);
    expect(screen.getAllByText("produced").length).toBeGreaterThan(0);
    expect(screen.getByText(/Read 8 of 21 chunk/)).toBeInTheDocument();
    expect(screen.getByText(/Rejected candidates \(1\)/)).toBeInTheDocument();
    expect(screen.getByText(/a generic word is not an entity name/)).toBeInTheDocument();
    expect(screen.getByText(/Graph registration/)).toBeInTheDocument();
    expect(screen.getByText(/Extraction history \(1 run/)).toBeInTheDocument();
  });

  it("shows the document's framework mapping scores when present", async () => {
    await renderModal(
      {},
      {
        mappings: [
          {
            id: "kbdm_1",
            run_id: "kbmr_1",
            component_id: "kbfc_1",
            component_code: "O1",
            component_title: "Protection",
            score: 0.88,
            band: "FUNDAMENTAL",
            reasoning: "Primary subject of the report",
            evidence: { quote: "Protection is the main objective", verified: true },
          },
        ],
      }
    );
    expect(kbGet).toHaveBeenCalledWith("/instances/kbi_test/documents/kbd_1/mappings");
    expect(screen.getByText("Framework mapping")).toBeInTheDocument();
    expect(screen.getByText(/O1 — Protection/)).toBeInTheDocument();
    expect(screen.getByText(/FUNDAMENTAL/)).toBeInTheDocument();
    expect(screen.getByText("quote verified")).toBeInTheDocument();
    expect(screen.getByText("Protection is the main objective")).toBeInTheDocument();
  });

  it("shows per-chunk reads", async () => {
    await renderModal();
    expect(screen.getByText(/Per-chunk model reads \(2 attempted of 21 chunks\)/)).toBeInTheDocument();
  });

  it("shows ingestion recommendations and loads a suggested parameter into the form", async () => {
    await renderModal();
    expect(screen.getByText("Ingestion recommendations")).toBeInTheDocument();
    expect(screen.getAllByText("Raise the chunk ceiling for this document").length).toBeGreaterThan(0);
    expect(screen.getByText("8 of 21 chunk(s) (62%)")).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Apply recommended parameters/i }));
    });
    expect(screen.getByLabelText("llm_max_chunks")).toHaveValue(21);
  });

  it("saves and re-extracts with per-document parameter overrides through a watched job", async () => {
    await renderModal(
      {},
      {
        jobs: [
          {
            id: "kbj_1",
            status: "complete",
            stage: "finished",
            done: 100,
            total: 100,
            detail: {
              action: "extract",
              extraction: { method: "rules+llm+chunked", stats: { triples: 1, properties: 2 }, indexed: true },
              advice: detailResponse().advice,
            },
          },
        ],
      }
    );
    kbPost.mockResolvedValue({ job_id: "kbj_1" });
    const chunks = screen.getByLabelText("llm_max_chunks");
    await act(async () => {
      fireEvent.change(chunks, { target: { value: "21" } });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save & re-extract/i }));
    });
    await waitFor(() => expect(kbPost).toHaveBeenCalledTimes(1));
    expect(kbPost).toHaveBeenCalledWith(
      "/instances/kbi_test/documents/kbd_1/reextract",
      { params: { llm_max_chunks: 21 }, save_params: true, reindex: true }
    );
    await waitFor(() =>
      expect(kbGet).toHaveBeenCalledWith("/instances/kbi_test/jobs/kbj_1")
    );
    expect(await screen.findByText(/Run finished — what to do next/i)).toBeInTheDocument();
    expect(await screen.findByText(/Document re-extracted and re-indexed/i)).toBeInTheDocument();
  });

  it("shows a progress bar in a modal while re-ingesting, then the final report", async () => {
    await renderModal(
      {},
      {
        jobs: [
          {
            id: "kbj_2",
            status: "running",
            stage: "embedding chunk 3 of 12",
            done: 22,
            total: 100,
          },
          {
            id: "kbj_2",
            status: "complete",
            stage: "finished",
            done: 100,
            total: 100,
            detail: {
              action: "ingest",
              extraction: { method: "rules+llm", stats: { triples: 4, properties: 6 }, indexed: true },
              advice: detailResponse().advice,
            },
          },
        ],
      }
    );
    kbPost.mockResolvedValue({ job_id: "kbj_2" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Re-ingest & re-index/i }));
    });
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/documents/kbd_1/reingest",
        { save_params: false, reindex: true }
      )
    );
    expect(await screen.findByText(/embedding chunk 3 of 12/i)).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(await screen.findByText(/Run finished — what to do next/i, {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.getAllByText("Raise the chunk ceiling for this document").length).toBeGreaterThan(0);
  });

  it("lets a running job move to the background and be reopened", async () => {
    await renderModal(
      {},
      {
        jobs: [
          {
            id: "kbj_3",
            status: "running",
            stage: "embedding chunk 4 of 12",
            done: 33,
            total: 100,
          },
        ],
      }
    );
    kbPost.mockResolvedValue({ job_id: "kbj_3" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Re-ingest & re-index/i }));
    });
    expect(await screen.findByRole("progressbar")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Run in background/i }));
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(await screen.findByText(/embedding chunk 4 of 12/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Show" })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show" }));
    });
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("offers Kill job while a job is running and calls the cancel endpoint", async () => {
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(true);
    await renderModal(
      {},
      {
        jobs: [
          {
            id: "kbj_kill",
            status: "running",
            stage: "extracting facts",
            done: 20,
            total: 100,
            can_cancel: true,
          },
        ],
      }
    );
    kbPost.mockImplementation((path: string) => {
      if (path.endsWith("/reingest")) return Promise.resolve({ job_id: "kbj_kill" });
      if (path.endsWith("/cancel")) return Promise.resolve({ job: { id: "kbj_kill", status: "cancelled" } });
      return Promise.resolve({});
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Re-ingest & re-index/i }));
    });
    const kill = await screen.findByRole("button", { name: /Kill job/i });
    await act(async () => {
      fireEvent.click(kill);
    });
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/jobs/kbj_kill/cancel",
        { reason: "Killed from the document progress dialog" }
      )
    );
    expect(confirmSpy).toHaveBeenCalled();
    confirmSpy.mockRestore();
  });

  it("restores a rejected candidate into the graph", async () => {
    await renderModal();
    kbPost.mockResolvedValueOnce({ kind: "entity", name: "Standard indicators" });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Restore$/i }));
    });
    await waitFor(() => expect(kbPost).toHaveBeenCalledTimes(1));
    expect(kbPost).toHaveBeenCalledWith(
      "/instances/kbi_test/documents/kbd_1/rejected/restore",
      { index: 0 }
    );
    expect(await screen.findByText(/Restored entity/i)).toBeInTheDocument();
  });

  it("saves overrides without running extraction", async () => {
    await renderModal();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("mode"), { target: { value: "llm" } });
      fireEvent.change(screen.getByLabelText("gazetteer"), { target: { value: "false" } });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Save parameters$/i }));
    });
    await waitFor(() => expect(kbPut).toHaveBeenCalledTimes(1));
    expect(kbPut).toHaveBeenCalledWith(
      "/instances/kbi_test/documents/kbd_1/extraction-params",
      { params: { mode: "llm", gazetteer: false } }
    );
    expect(kbPost).not.toHaveBeenCalled();
  });

  it("pre-fills the form with the saved overrides", async () => {
    await renderModal({ llm_max_chunks: 12 });
    expect(screen.getByLabelText("llm_max_chunks")).toHaveValue(12);
  });
});
