/**
 * The ontology panel's Turtle export.
 *
 * The button must call the instance's export endpoint and download what the
 * server sends back — the same published ontology that is re-importable — and
 * report the exported version.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPut = vi.fn();
const kbDownload = vi.fn();

vi.mock("../kbApi", () => ({
  kbDownload: (...args: any[]) => kbDownload(...args),
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPut: (...args: any[]) => kbPut(...args),
  readFileText: vi.fn(),
  statusTone: () => "",
  formatDate: (value: string) => value,
}));

import OntologyPanel from "./OntologyPanel";

const instance = {
  id: "kbi_test",
  slug: "test-kb",
  name: "Test KB",
} as any;

const ontologyResponse = {
  ontology: {
    version: 3,
    change_summary: "seeded",
    document: {
      name: "Test Ontology",
      entity_types: [
        {
          name: "Country",
          label: "Country",
          parent: null,
          properties: [],
          relationships: [],
        },
      ],
      relationships: [],
      global_properties: [],
      concept_schemes: [],
    },
  },
  population: {
    ontology_version: 3,
    entity_types: [
      {
        name: "Country",
        label: "Country",
        parent: null,
        population: 0,
        zero_population: true,
        properties: [],
      },
    ],
    relationships: [],
    global_properties: [],
    concept_schemes: [],
    summary: {
      entity_types: 1,
      populated_types: 0,
      zero_population_types: ["Country"],
      coverage: 0,
    },
  },
  preset: "core",
  presets: ["core", "unhcr", "empty"],
};

describe("ontology Turtle export", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbGet.mockImplementation((path: string) => {
      if (path.endsWith("/ontology/unmapped")) return Promise.resolve({ signals: [] });
      return Promise.resolve(ontologyResponse);
    });
    kbDownload.mockResolvedValue("test-kb-ontology-v3.ttl");
  });

  it("downloads the instance's ontology as a .ttl file and reports it", async () => {
    await act(async () => {
      render(
        <MemoryRouter>
          <OntologyPanel instance={instance} onChanged={async () => {}} />
        </MemoryRouter>
      );
    });

    await waitFor(() => expect(screen.getByText(/Ontology v3/)).toBeInTheDocument());
    const button = screen.getByRole("button", { name: /Export Turtle/i });
    await act(async () => {
      fireEvent.click(button);
    });

    await waitFor(() =>
      expect(kbDownload).toHaveBeenCalledWith(
        "/instances/kbi_test/ontology/export.ttl",
        "test-kb-ontology-v3.ttl"
      )
    );
    expect(await screen.findByText(/Exported ontology v3 as test-kb-ontology-v3\.ttl/)).toBeInTheDocument();
  });

  it("shows the error when the download fails", async () => {
    kbDownload.mockRejectedValue(new Error("Download failed (403)"));
    await act(async () => {
      render(
        <MemoryRouter>
          <OntologyPanel instance={instance} onChanged={async () => {}} />
        </MemoryRouter>
      );
    });
    await waitFor(() => expect(screen.getByText(/Ontology v3/)).toBeInTheDocument());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Export Turtle/i }));
    });
    expect(await screen.findByText(/Download failed \(403\)/)).toBeInTheDocument();
  });
});
