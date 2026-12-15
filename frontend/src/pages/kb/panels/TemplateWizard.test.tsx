/**
 * The guided card-template creation flow.
 *
 * The properties this test pins:
 *   - the model is asked with the chosen type and the curator's brief;
 *   - the draft arrives with the model's reasoning visible and editable;
 *   - nothing is created until the curator presses "Create template";
 *   - "Revise with AI" sends the current draft plus the feedback;
 *   - when no model answers, the panel says so and offers no draft.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbPost = vi.fn();

vi.mock("../kbApi", () => ({
  kbPost: (...args: any[]) => kbPost(...args),
  kbGet: vi.fn(),
  kbPatch: vi.fn(),
  kbPut: vi.fn(),
  kbDelete: vi.fn(),
  kbDownload: vi.fn(),
  readFileText: vi.fn(),
  statusTone: () => "",
  shortHash: (v: string) => v,
  formatDate: (v: string) => v,
}));

import TemplateWizard from "./TemplateWizard";

const instance = { id: "kbi_test", name: "Test KB", slug: "test-kb" } as any;

const ENTITY_TYPES = [
  {
    name: "Country",
    label: "Country",
    description: "A sovereign state.",
    properties: [
      { name: "population", label: "Population" },
      { name: "iso3", label: "ISO3" },
    ],
    relationships: [{ name: "locatedIn", label: "located in", target: "Region" }],
  },
  { name: "Region", label: "Region" },
];

const DRAFT = {
  entity_type: "Country",
  name: "Country Profile Card",
  description: "What the corpus says about a country.",
  sections: [
    {
      key: "overview",
      name: "Overview",
      word_limit: 300,
      instructions: "Summarise the country and cite evidence documents.",
      fields: ["iso3"],
      graph_sources: ["entity properties"],
      curation_note: "Check the figures.",
      live: false,
    },
  ],
  eligibility: { min_documents: 1 },
};

const COMPLIANCE = {
  valid: true,
  errors: [],
  warnings: [],
  impact: [],
  summary: { sections: 1, errors: 0, warnings: 0, impact: 0 },
};

function draftResponse(overrides: Record<string, any> = {}) {
  return {
    entity_type: "Country",
    draft: DRAFT,
    thinking: "A Country card should establish identity before population.",
    compliance: COMPLIANCE,
    notes: [],
    model: "test-model",
    model_note: null,
    status: "ready",
    ...overrides,
  };
}

function renderWizard(onCreated = vi.fn(async () => {})) {
  return {
    onCreated,
    ...render(
      <TemplateWizard
        instance={instance}
        entityTypes={ENTITY_TYPES}
        onCreated={onCreated}
        onCancel={vi.fn()}
      />
    ),
  };
}

describe("guided template creation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("drafts with the model, shows the reasoning, and creates only on confirmation", async () => {
    kbPost.mockImplementation((path: string) => {
      if (path === "/instances/kbi_test/templates/draft") return Promise.resolve(draftResponse());
      if (path === "/instances/kbi_test/templates/validate") return Promise.resolve(COMPLIANCE);
      return Promise.resolve({ template: { id: "tpl_1" } });
    });
    const { onCreated } = renderWizard();

    await act(async () => {
      fireEvent.change(document.getElementById("wizard-brief") as HTMLTextAreaElement, {
        target: { value: "A profile for analysts" },
      });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Draft with AI/i }));
    });

    await waitFor(() =>
      expect(screen.getByText(/A Country card should establish identity/i)).toBeInTheDocument()
    );
    expect(screen.getByText(/AI reasoning/i)).toBeInTheDocument();
    expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/templates/draft", {
      entity_type: "Country",
      brief: "A profile for analysts",
    });
    // Nothing has been created yet.
    expect(kbPost).not.toHaveBeenCalledWith("/instances/kbi_test/templates", expect.anything());
    expect(
      (document.getElementById("wizard-template-name") as HTMLInputElement).value
    ).toBe("Country Profile Card");

    const createButton = screen.getByRole("button", { name: /Create template/i }) as HTMLButtonElement;
    expect(createButton.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(createButton);
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith("/instances/kbi_test/templates", expect.anything())
    );
    const payload = kbPost.mock.calls.find(
      ([path]) => path === "/instances/kbi_test/templates"
    )![1];
    expect(payload).toEqual({
      entity_type: "Country",
      name: "Country Profile Card",
      description: "What the corpus says about a country.",
      card_code: undefined,
      sections: DRAFT.sections,
      eligibility: { min_documents: 1 },
      is_default: false,
    });
    expect(onCreated).toHaveBeenCalledWith("Template “Country Profile Card” created.");
  });

  it("asks the model to revise the current draft with the feedback", async () => {
    let draftCalls = 0;
    kbPost.mockImplementation((path: string) => {
      if (path === "/instances/kbi_test/templates/draft") {
        draftCalls += 1;
        return Promise.resolve(
          draftCalls === 1
            ? draftResponse()
            : draftResponse({
                thinking: "Added a funding section as asked.",
                draft: {
                  ...DRAFT,
                  sections: [
                    ...DRAFT.sections,
                    {
                      key: "funding",
                      name: "Funding",
                      word_limit: 250,
                      instructions: "List funding history with dates.",
                      fields: [],
                      graph_sources: ["source documents"],
                    },
                  ],
                },
              })
        );
      }
      return Promise.resolve(COMPLIANCE);
    });
    renderWizard();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Draft with AI/i }));
    });
    await waitFor(() => expect(screen.getByText(/AI reasoning/i)).toBeInTheDocument());

    await act(async () => {
      fireEvent.change(document.getElementById("wizard-feedback") as HTMLTextAreaElement, {
        target: { value: "Add a funding section" },
      });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Revise with AI/i }));
    });

    await waitFor(() =>
      expect(screen.getByText(/Added a funding section as asked/i)).toBeInTheDocument()
    );
    const calls = kbPost.mock.calls.filter(
      ([path]) => path === "/instances/kbi_test/templates/draft"
    );
    expect(calls.length).toBe(2);
    const revision = calls[1][1];
    expect(revision.feedback).toBe("Add a funding section");
    expect(revision.previous.name).toBe("Country Profile Card");
    expect(revision.previous.sections[0].key).toBe("overview");
  });

  it("says plainly when no model is reachable and offers no draft", async () => {
    kbPost.mockImplementation(() =>
      Promise.resolve({
        entity_type: "Country",
        draft: null,
        thinking: "",
        compliance: null,
        notes: [],
        model: null,
        model_note: "No model was reachable, so no template was drafted. Nothing was created.",
        status: "model_unavailable",
      })
    );
    renderWizard();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Draft with AI/i }));
    });

    await waitFor(() =>
      expect(screen.getByText(/No model was reachable/i)).toBeInTheDocument()
    );
    expect(screen.queryByRole("button", { name: /Create template/i })).toBeNull();
    expect(document.getElementById("wizard-template-name")).toBeNull();
  });

  it("rechecks compliance when a draft field is edited", async () => {
    kbPost.mockImplementation((path: string) => {
      if (path === "/instances/kbi_test/templates/draft") return Promise.resolve(draftResponse());
      if (path === "/instances/kbi_test/templates/validate") {
        return Promise.resolve({
          ...COMPLIANCE,
          warnings: [{ code: "no-instructions", message: "Overview has no instructions." }],
        });
      }
      return Promise.resolve({});
    });
    renderWizard();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Draft with AI/i }));
    });
    await waitFor(() => expect(screen.getByText(/AI reasoning/i)).toBeInTheDocument());

    await act(async () => {
      fireEvent.change(document.getElementById("wizard-template-name") as HTMLInputElement, {
        target: { value: "Renamed Card" },
      });
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/templates/validate",
        expect.objectContaining({ name: "Renamed Card" })
      )
    );
    expect(await screen.findByText(/Overview has no instructions/i)).toBeInTheDocument();
  });
});
