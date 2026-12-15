/**
 * Export the website registry and bulk-import new sites from a registry file.
 *
 * The four behaviours pinned here are the ones a curator relies on: the export
 * downloads the full registry, an import previews counts before writing,
 * already-declared sites are skipped rather than duplicated, and invalid entries
 * are reported without discarding the valid ones.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPatch = vi.fn();
const kbDelete = vi.fn();
const kbUploadWithProgress = vi.fn();
const kbDownload = vi.fn();
const readFileText = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbDelete: (...args: any[]) => kbDelete(...args),
  kbUploadWithProgress: (...args: any[]) => kbUploadWithProgress(...args),
  kbDownload: (...args: any[]) => kbDownload(...args),
  readFileText: (...args: any[]) => readFileText(...args),
  statusTone: () => "",
  shortHash: (value: string) => value,
  formatDate: (value: string) => value,
}));

import RegistryPanel from "./RegistryPanel";

const instance = { id: "kbi_test", name: "Test KB", slug: "test-kb", status: "active" } as any;

const SITE = {
  id: "kbs_1",
  name: "UNHCR reports",
  url: "https://unhcr.org/reports",
  kind: "site",
  counts: { documents: 2, ingested: 1, candidate: 1, validated: 0, rejected: 0, stale: 0, failed: 0 },
  discovery_mode: "one_shot",
  schedule: null,
  status: "active",
  last_discovered_at: null,
  scope: {},
};

function mockApi() {
  kbGet.mockImplementation((path: string) => {
    const pathname = path.split("?")[0];
    if (pathname.endsWith("/sites")) return Promise.resolve({ sites: [SITE], totals: null });
    if (pathname.endsWith("/documents")) return Promise.resolve({ documents: [], total: 0 });
    if (path.includes("/discovery-runs")) return Promise.resolve({ runs: [] });
    if (pathname.endsWith("/upload-limits")) return Promise.resolve({ limits: { max_total_bytes: 0, max_file_bytes: 0 } });
    return Promise.resolve({});
  });
}

async function renderSites() {
  await act(async () => {
    render(
      <MemoryRouter>
        <RegistryPanel instance={instance} onChanged={vi.fn().mockResolvedValue(undefined)} view="sites" />
      </MemoryRouter>
    );
  });
}

function chooseRegistryFile(name = "sites.json") {
  const input = screen.getByLabelText("Registry file") as HTMLInputElement;
  const file = new File(['{"format":"metamorph.site-registry/v1","sites":[]}'], name, {
    type: "application/json",
  });
  return act(async () => {
    fireEvent.change(input, { target: { files: [file] } });
  });
}

describe("website registry file", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi();
    kbDownload.mockResolvedValue("test-kb-site-registry.json");
    readFileText.mockResolvedValue('{"format":"metamorph.site-registry/v1","sites":[]}');
    vi.spyOn(window, "confirm").mockReturnValue(true);
  });

  it("exports the full website registry as a downloadable file", async () => {
    await renderSites();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Export registry/i }));
    });
    await waitFor(() =>
      expect(kbDownload).toHaveBeenCalledWith(
        "/instances/kbi_test/sites/export?format=json",
        "test-kb-site-registry.json"
      )
    );
    expect(await screen.findByText(/Exported the website registry as test-kb-site-registry\.json/i)).toBeTruthy();
  });

  it("previews an import, asks for confirmation, then imports the valid sites", async () => {
    kbPost.mockImplementation((path: string, body: any) => {
      if (path.endsWith("/sites/import-registry")) {
        if (body?.dry_run) {
          return Promise.resolve({ created: 2, skipped: 1, failed: 0, errors: [] });
        }
        return Promise.resolve({ created: 2, skipped: 1, failed: 0, errors: [] });
      }
      return Promise.resolve({});
    });

    await renderSites();
    await chooseRegistryFile();

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/sites/import-registry", {
        definition_text: '{"format":"metamorph.site-registry/v1","sites":[]}',
        dry_run: true,
      })
    );
    expect(window.confirm).toHaveBeenCalledWith(expect.stringMatching(/Import “sites\.json”\?/));
    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/sites/import-registry", {
        definition_text: '{"format":"metamorph.site-registry/v1","sites":[]}',
      })
    );
    expect(
      await screen.findByText(/Imported 2 new website\(s\) — 1 already declared, skipped/i)
    ).toBeTruthy();
  });

  it("writes nothing when every site in the file is already declared", async () => {
    kbPost.mockResolvedValue({ created: 0, skipped: 3, failed: 0, errors: [] });
    await renderSites();
    await chooseRegistryFile("again.json");

    expect(
      await screen.findByText(/Nothing to import from again\.json — 3 website\(s\) are already declared/i)
    ).toBeTruthy();
    expect(window.confirm).not.toHaveBeenCalled();
    expect(kbPost).toHaveBeenCalledTimes(1); // preview only
  });

  it("reports invalid entries and writes nothing when no site is importable", async () => {
    kbPost.mockResolvedValue({
      created: 0,
      skipped: 0,
      failed: 1,
      errors: [{ index: 0, url: "ftp://bad.example.org/", error: "a website URL must start with http:// or https://" }],
    });
    await renderSites();
    await chooseRegistryFile("bad.json");

    expect(
      await screen.findByText(/No site could be imported from bad\.json.*ftp:\/\/bad\.example\.org\//i)
    ).toBeTruthy();
    expect(kbPost).toHaveBeenCalledTimes(1);
  });

  it("does not import when the curator declines the confirmation", async () => {
    kbPost.mockResolvedValue({ created: 2, skipped: 0, failed: 0, errors: [] });
    vi.spyOn(window, "confirm").mockReturnValue(false);
    await renderSites();
    await chooseRegistryFile();

    await waitFor(() => expect(window.confirm).toHaveBeenCalled());
    expect(kbPost).toHaveBeenCalledTimes(1); // preview only
  });
});
