/**
 * Editing a template section: graph sources and ontology fields are selected
 * from the knowledge base's ontology, several at a time, and saved as arrays.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbPatch = vi.fn();
const kbPost = vi.fn();

vi.mock("../kbApi", () => ({
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbGet: vi.fn(),
  kbPut: vi.fn(),
  kbDelete: vi.fn(),
  kbDownload: vi.fn(),
  readFileText: vi.fn(),
  statusTone: () => "",
  shortHash: (v: string) => v,
  formatDate: (v: string) => v,
}));

import TemplateEditor from "./TemplateEditor";

const instance = { id: "kbi_test", slug: "test-kb", name: "Test KB" } as any;

const TEMPLATE = {
  id: "tpl_1",
  entity_type: "Country",
  card_code: "T-COUNTRY",
  name: "Country Card",
  description: "A country card.",
  sections: [
    {
      key: "overview",
      name: "Overview",
      word_limit: 300,
      instructions: "Summarise.",
      graph_sources: [],
      fields: [],
      curation_note: "",
      live: false,
    },
  ],
  ontology_version: 1,
  version: 1,
  updated_by: null,
  is_default: false,
};

const ENTITY_TYPES = [
  {
    name: "Country",
    label: "Country",
    properties: [
      { name: "population", label: "Population", datatype: "integer" },
      { name: "iso3", label: "ISO3", datatype: "string" },
    ],
    relationships: [{ name: "locatedIn", label: "located in", target: "Region" }],
  },
  { name: "LegalFramework", label: "Legal Framework", properties: [], relationships: [] },
  { name: "Policy", label: "Policy", properties: [], relationships: [] },
];

const RELATIONSHIPS = [
  { name: "locatedIn", label: "located in", from: "Country", to: "Region" },
  { name: "governs", label: "governs", from: "LegalFramework", to: "Policy" },
];

const VALID_REPORT = {
  valid: true,
  errors: [],
  warnings: [],
  impact: [],
  summary: { sections: 1, errors: 0, warnings: 0, impact: 0 },
};

describe("TemplateEditor ontology pickers", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbPost.mockResolvedValue(VALID_REPORT);
    kbPatch.mockResolvedValue({
      template: { ...TEMPLATE, version: 2 },
      cards_marked_stale: 0,
      changed: true,
    });
  });

  async function renderEditor(onSaved = vi.fn(async () => {})) {
    await act(async () => {
      render(
        <TemplateEditor
          instance={instance}
          template={TEMPLATE}
          types={ENTITY_TYPES.map((t) => ({ name: t.name, label: t.label }))}
          entityTypes={ENTITY_TYPES}
          ontologyRelationships={RELATIONSHIPS}
          onSaved={onSaved}
          onCancel={vi.fn()}
        />
      );
    });
    return onSaved;
  }

  it("selects several ontology types as graph sources and saves them", async () => {
    await renderEditor();

    // The section is expanded by default. Wait for the initial compliance
    // check so Save is enabled.
    await screen.findByText(/valid/);
    fireEvent.click(screen.getByRole("checkbox", { name: /^Legal Framework$/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /^Policy$/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /^Country$/ }));

    expect(screen.getByText("LegalFramework nodes")).toBeInTheDocument();
    expect(screen.getByText("Policy nodes")).toBeInTheDocument();
    expect(screen.getByText("Country nodes")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save as version 2/i }));
    });

    await waitFor(() => expect(kbPatch).toHaveBeenCalled());
    const [, payload] = kbPatch.mock.calls[0];
    expect(payload.sections[0].graph_sources).toEqual([
      "LegalFramework nodes",
      "Policy nodes",
      "Country nodes",
    ]);
  });

  it("selects several ontology fields (properties and relationships) and saves them", async () => {
    await renderEditor();

    await screen.findByText(/valid/);
    fireEvent.click(screen.getByRole("checkbox", { name: /Population/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /ISO3/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /locatedIn/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /governs/ }));

    // Chips summarize the selection.
    expect(screen.getByRole("button", { name: /Remove field population/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Remove field governs/i })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save as version 2/i }));
    });

    await waitFor(() => expect(kbPatch).toHaveBeenCalled());
    const [, payload] = kbPatch.mock.calls[0];
    expect(payload.sections[0].fields).toEqual(["population", "iso3", "locatedIn", "governs"]);
  });

  it("shows existing sources and fields as selected/removable chips", () => {
    const template = {
      ...TEMPLATE,
      sections: [
        {
          ...TEMPLATE.sections[0],
          graph_sources: ["LegalFramework nodes"],
          fields: ["iso3", "removedField"],
        },
      ],
    };
    render(
      <TemplateEditor
        instance={instance}
        template={template}
        types={ENTITY_TYPES.map((t) => ({ name: t.name, label: t.label }))}
        entityTypes={ENTITY_TYPES}
        ontologyRelationships={RELATIONSHIPS}
        onSaved={vi.fn()}
        onCancel={vi.fn()}
      />
    );

    expect(
      (screen.getByRole("checkbox", { name: /^Legal Framework$/ }) as HTMLInputElement).checked
    ).toBe(true);
    expect(screen.getByRole("button", { name: /Remove field iso3/i })).toBeInTheDocument();
    expect(screen.getByText(/Not declared for Country: removedField/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Remove field removedField/i })).toBeInTheDocument();
  });
});
