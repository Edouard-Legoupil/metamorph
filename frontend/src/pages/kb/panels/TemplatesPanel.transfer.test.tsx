/**
 * Exporting and importing knowledge-card definitions from the Card templates
 * panel: YAML downloads per template and as a bundle, and an import that is
 * previewed (dry-run) before anything is created.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbDownload = vi.fn();
const readFileText = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPatch: vi.fn(),
  kbPut: vi.fn(),
  kbDelete: vi.fn(),
  kbDownload: (...args: any[]) => kbDownload(...args),
  readFileText: (...args: any[]) => readFileText(...args),
  statusTone: () => "",
  shortHash: (v: string) => v,
  formatDate: (v: string) => v,
}));

import TemplatesPanel from "./TemplatesPanel";

const instance = { id: "kbi_test", slug: "test-kb", name: "Test KB" } as any;

const TEMPLATE = {
  id: "tpl_1",
  entity_type: "Country",
  card_code: "T-COUNTRY",
  name: "Country Profile Card",
  description: "A country profile.",
  sections: [
    {
      key: "overview",
      name: "Overview",
      word_limit: 300,
      instructions: "Summarise.",
      graph_sources: ["entity properties"],
      fields: ["iso3"],
    },
  ],
  ontology_version: 1,
  version: 1,
  updated_by: null,
  is_default: false,
};

const VALID_IMPORT = {
  valid: true,
  errors: [],
  warnings: [],
  created_count: 0,
  templates: [
    {
      index: 0,
      name: "Imported Card",
      entity_type: "Country",
      card_code: "KC-IMP",
      sections: 2,
      compliance: { valid: true, errors: [], warnings: [] },
    },
  ],
};

async function renderPanel() {
  const onChanged = vi.fn(async () => {});
  await act(async () => {
    render(<TemplatesPanel instance={instance} onChanged={onChanged} />);
  });
  return onChanged;
}

describe("card template definitions transfer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbGet.mockImplementation((path: string) => {
      if (path.endsWith("/templates")) return Promise.resolve({ templates: [TEMPLATE] });
      if (path.endsWith("/ontology")) {
        return Promise.resolve({
          ontology: {
            document: {
              entity_types: [{ name: "Country", label: "Country", properties: [], relationships: [] }],
            },
          },
        });
      }
      return Promise.resolve({});
    });
    kbDownload.mockImplementation((path: string) =>
      Promise.resolve(path.includes("/tpl_1/") ? "kc-template.yaml" : "test-kb-card-templates.yaml")
    );
  });

  it("exports all templates and a single template as YAML downloads", async () => {
    await renderPanel();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Export all \(\.yaml\)/i }));
    });
    await waitFor(() =>
      expect(kbDownload).toHaveBeenCalledWith(
        "/instances/kbi_test/templates/export.yaml",
        "test-kb-card-templates.yaml"
      )
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Export \.yaml/i }));
    });
    await waitFor(() =>
      expect(kbDownload).toHaveBeenCalledWith(
        "/instances/kbi_test/templates/tpl_1/export.yaml",
        "T-COUNTRY-template.yaml"
      )
    );
    expect(await screen.findByText(/Exported “Country Profile Card” to kc-template\.yaml/i)).toBeInTheDocument();
  });

  it("validates an imported YAML file, previews it, and creates on confirm", async () => {
    readFileText.mockResolvedValue("kind: metamorph.card-template\n");
    kbPost.mockImplementation((path: string, body: any) => {
      if (path === "/instances/kbi_test/templates/import") {
        return Promise.resolve(
          body.dry_run ? VALID_IMPORT : { ...VALID_IMPORT, created_count: 1, created: [{ id: "tpl_new" }] }
        );
      }
      return Promise.resolve({});
    });
    const onChanged = await renderPanel();

    const file = new File(["kind: metamorph.card-template\n"], "import.yaml", {
      type: "application/yaml",
    });
    await act(async () => {
      fireEvent.change(document.getElementById("templates-import-input") as HTMLInputElement, {
        target: { files: [file] },
      });
    });

    await waitFor(() => expect(screen.getByText(/Import preview — import\.yaml/i)).toBeInTheDocument());
    expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/templates/import", {
      yaml: "kind: metamorph.card-template\n",
      filename: "import.yaml",
      dry_run: true,
    });
    expect(screen.getByText("Imported Card")).toBeInTheDocument();
    expect(screen.getByText(/KC-IMP/)).toBeInTheDocument();

    const confirm = screen.getByRole("button", { name: /Import 1 template\(s\)/i });
    await act(async () => {
      fireEvent.click(confirm);
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/templates/import", {
        yaml: "kind: metamorph.card-template\n",
        filename: "import.yaml",
        dry_run: false,
      })
    );
    expect(await screen.findByText(/Imported 1 card template\(s\) from import\.yaml/i)).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
  });

  it("shows the reasons and disables import when the file is invalid", async () => {
    readFileText.mockResolvedValue("not: a card definition\n");
    kbPost.mockResolvedValue({
      valid: false,
      errors: ["file: not a knowledge-card definition (no kind, template or sections)."],
      warnings: [],
      created_count: 0,
      templates: [],
    });
    await renderPanel();

    const file = new File(["not: a card definition\n"], "bad.yaml", { type: "application/yaml" });
    await act(async () => {
      fireEvent.change(document.getElementById("templates-import-input") as HTMLInputElement, {
        target: { files: [file] },
      });
    });

    await waitFor(() =>
      expect(screen.getByText(/not a knowledge-card definition/i)).toBeInTheDocument()
    );
    const confirm = screen.getByRole("button", { name: /Import 0 template\(s\)/i }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    expect(kbPost).toHaveBeenCalledTimes(1);
  });
});
