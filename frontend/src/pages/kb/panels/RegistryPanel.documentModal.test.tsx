/**
 * Clicking a document's Details button opens the ingestion modal with the
 * stored extraction record (the real triples) instead of an inline expansion.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPut = vi.fn();
const kbPatch = vi.fn();
const kbDelete = vi.fn();
const kbUploadWithProgress = vi.fn();
const kbDownload = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPut: (...args: any[]) => kbPut(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbDelete: (...args: any[]) => kbDelete(...args),
  kbUploadWithProgress: (...args: any[]) => kbUploadWithProgress(...args),
  kbDownload: (...args: any[]) => kbDownload(...args),
  kbOpenOriginal: vi.fn(),
  readFileText: vi.fn(),
  statusTone: () => "",
  shortHash: (value: string) => value,
  formatDate: (value: string) => value,
}));

import RegistryPanel from "./RegistryPanel";

const instance = { id: "kbi_test", name: "Test KB", slug: "test-kb", status: "active" } as any;

const doc = {
  id: "kbd_1",
  site_id: null,
  title: "CERF Standard indicators",
  canonical_url: "upload:cerf.pdf",
  content_hash: "abcdef123456",
  content_type: "application/pdf",
  snippet: "Overview",
  publication_date: null,
  status: "ingested",
  version: 1,
  discovered_at: "2026-12-14T10:00:00Z",
  rejection_reason: null,
  crawl_metadata: {},
};

const detail = {
  document: { ...doc, content_text: "# Standard indicators" },
  original: { kind: "upload", label: "cerf.pdf", filename: "cerf.pdf", available: true, url: null, stored_name: "cerf.pdf" },
  extraction: {
    state: "extracted",
    version: 2,
    indexed: true,
    method: "rules+llm+chunked",
    stats: { triples: 1, properties: 0, entities: 1, rejected: 0, unmapped: 0 },
    coverage: { chunks: 2, chunks_read: 2, chars_read: 100, chars_total: 100, coverage: 1 },
    overrides: {},
    effective_params: {},
    triples: [
      { subject: "CERF", subject_type: "Organisation", predicate: "produced", object: "Indicators", object_type: "Entity", confidence: 0.9 },
    ],
    properties: [],
    entities: [],
    rejected: [],
    unmapped: [],
    history: [],
    graph_registration: null,
  },
  extraction_param_specs: [{ key: "llm_max_chunks", type: "int", default: 40, description: "Max chunks" }],
  metadata: { inherited: [], created: [], sources: [], site: null },
};

describe("RegistryPanel document modal", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbGet.mockImplementation((path: string) => {
      const pathname = path.split("?")[0];
      if (pathname.endsWith("/sites")) return Promise.resolve({ sites: [], totals: null });
      if (pathname.endsWith("/documents")) return Promise.resolve({ documents: [doc], total: 1 });
      if (pathname.includes("/discovery-runs")) return Promise.resolve({ runs: [] });
      if (pathname.endsWith("/upload-limits")) return Promise.resolve({ limits: { max_total_bytes: 1, max_file_bytes: 1 } });
      if (pathname.endsWith("/documents/kbd_1")) return Promise.resolve(detail);
      return Promise.resolve({});
    });
  });

  it("opens the extraction record in a modal when Details is clicked", async () => {
    await act(async () => {
      render(
        <MemoryRouter>
          <RegistryPanel instance={instance} onChanged={async () => {}} view="registry" />
        </MemoryRouter>
      );
    });
    await waitFor(() => expect(screen.getByText("CERF Standard indicators")).toBeInTheDocument());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Details/i }));
    });
    await waitFor(() =>
      expect(kbGet).toHaveBeenCalledWith("/instances/kbi_test/documents/kbd_1")
    );
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(await screen.findByText("Triples recorded: 1")).toBeInTheDocument();
    expect(screen.getAllByText("CERF").length).toBeGreaterThan(0);
    expect(screen.getByText("produced")).toBeInTheDocument();
  });
});
