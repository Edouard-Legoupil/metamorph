/**
 * Creating a knowledge base: blank, from an uploaded .ttl, or from a preset.
 *
 * Three properties the creation form must keep:
 *   - choosing "Blank knowledge base" sends `ontology_preset: "empty"` (not the
 *     default core preset);
 *   - an uploaded .ttl is validated before the instance is created, and its
 *     text is sent with the create request;
 *   - an ontology the validator refuses is shown with its reasons and the
 *     submit button stays disabled — nothing half-created.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPatch = vi.fn();
const kbDelete = vi.fn();

vi.mock("./kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbDelete: (...args: any[]) => kbDelete(...args),
  kbUpload: vi.fn(),
  kbUploadWithProgress: vi.fn(),
  readFileText: (file: File) =>
    new Promise<string>((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result ?? ""));
      reader.readAsText(file);
    }),
  statusTone: () => "",
  shortHash: (v: string) => v,
  formatDate: (v: string) => v,
}));

import KBInstancesPage from "./InstancesPage";

const TTL = "@prefix : <https://example.org/#> .\n:Country a owl:Class .\n";

async function renderAndOpen() {
  kbGet.mockResolvedValue({ instances: [] });
  await act(async () => {
    render(
      <MemoryRouter initialEntries={["/kb"]}>
        <KBInstancesPage />
      </MemoryRouter>
    );
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /new instance/i }));
  });
}

async function fillName(value: string) {
  await act(async () => {
    fireEvent.change(screen.getByLabelText(/^Name/i), { target: { value } });
  });
}

function choose(option: RegExp) {
  const radio = screen.getByRole("radio", { name: option });
  return act(async () => {
    fireEvent.click(radio);
  });
}

describe("knowledge-base creation modes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbPost.mockResolvedValue({ instance: { id: "kbi_new", name: "New KB" } });
  });

  it("offers a blank knowledge base and sends the empty preset", async () => {
    await renderAndOpen();
    await fillName("Blank KB");
    await choose(/Blank knowledge base/i);

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /create instance/i }));
    });

    await waitFor(() => expect(kbPost).toHaveBeenCalledWith("/instances", expect.anything()));
    const [path, payload] = kbPost.mock.calls.find(([p]) => p === "/instances")!;
    expect(path).toBe("/instances");
    expect(payload).toEqual({
      name: "Blank KB",
      description: null,
      seed_demo: false,
      ontology_preset: "empty",
    });
  });

  it("validates an uploaded ontology and sends its text with the instance", async () => {
    kbPost.mockImplementation((path: string) => {
      if (path === "/ontology/validate") {
        return Promise.resolve({
          valid: true,
          errors: [],
          warnings: ["1 of 2 entity type(s) have no rdfs:comment: Agent."],
          stats: { entity_types: 2, relationships: 1, datatype_properties: 3 },
          template_types: ["Country", "Region"],
          summary: {
            name: "My Ontology",
            entity_types: [
              { name: "Country", label: "Country" },
              { name: "Agent", label: "Agent" },
            ],
          },
        });
      }
      return Promise.resolve({ instance: { id: "kbi_ttl", name: "TTL KB" } });
    });

    await renderAndOpen();
    await fillName("TTL KB");
    await choose(/Upload my own ontology/i);

    const file = new File([TTL], "my-ontology.ttl", { type: "text/turtle" });
    await act(async () => {
      fireEvent.change(document.getElementById("kb-ontology-ttl") as HTMLInputElement, {
        target: { files: [file] },
      });
    });

    await waitFor(() => expect(screen.getByText(/Valid Turtle ontology/i)).toBeInTheDocument());
    expect(screen.getByText(/My Ontology/)).toBeInTheDocument();
    expect(kbPost).toHaveBeenCalledWith("/ontology/validate", {
      ttl: TTL,
      filename: "my-ontology.ttl",
    });

    const submit = screen.getByRole("button", { name: /create instance/i }) as HTMLButtonElement;
    expect(submit.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(submit);
    });

    await waitFor(() => expect(kbPost).toHaveBeenCalledWith("/instances", expect.anything()));
    const payload = kbPost.mock.calls.find(([p]) => p === "/instances")![1];
    expect(payload).toEqual({
      name: "TTL KB",
      description: null,
      seed_demo: false,
      ontology_preset: null,
      ontology_ttl: TTL,
      generate_templates: false,
    });
  });

  it("keeps template generation off by default and sends it when checked", async () => {
    kbPost.mockImplementation((path: string) => {
      if (path === "/ontology/validate") {
        return Promise.resolve({
          valid: true,
          errors: [],
          warnings: [],
          stats: { entity_types: 2, relationships: 1 },
          template_types: ["Country", "Region"],
          summary: { name: "My Ontology", entity_types: [] },
        });
      }
      return Promise.resolve({ instance: { id: "kbi_ttl2", name: "TTL KB" } });
    });

    await renderAndOpen();
    await fillName("TTL KB");
    await choose(/Upload my own ontology/i);
    const file = new File([TTL], "my-ontology.ttl", { type: "text/turtle" });
    await act(async () => {
      fireEvent.change(document.getElementById("kb-ontology-ttl") as HTMLInputElement, {
        target: { files: [file] },
      });
    });

    await waitFor(() => expect(screen.getByText(/Valid Turtle ontology/i)).toBeInTheDocument());
    const checkbox = document.getElementById("kb-generate-templates") as HTMLInputElement;
    expect(checkbox).toBeTruthy();
    expect(checkbox.checked).toBe(false);
    expect(screen.getByText(/Generate default card templates for 2 concrete types/i)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(checkbox);
    });
    expect(checkbox.checked).toBe(true);

    const submit = screen.getByRole("button", { name: /create instance/i }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(submit);
    });

    await waitFor(() => expect(kbPost).toHaveBeenCalledWith("/instances", expect.anything()));
    const payload = kbPost.mock.calls.find(([p]) => p === "/instances")![1];
    expect(payload.generate_templates).toBe(true);
  });

  it("refuses an invalid ontology, shows the reasons, and blocks creation", async () => {
    kbPost.mockImplementation((path: string) => {
      if (path === "/ontology/validate") {
        return Promise.resolve({
          valid: false,
          errors: ["No owl:Class declarations were found."],
          warnings: [],
          stats: {},
        });
      }
      return Promise.resolve({ instance: { id: "kbi_bad" } });
    });

    await renderAndOpen();
    await fillName("Bad KB");
    await choose(/Upload my own ontology/i);

    const file = new File(["@prefix : <http://x#> ."], "broken.ttl", { type: "text/turtle" });
    await act(async () => {
      fireEvent.change(document.getElementById("kb-ontology-ttl") as HTMLInputElement, {
        target: { files: [file] },
      });
    });

    await waitFor(() =>
      expect(screen.getByText(/No owl:Class declarations were found/i)).toBeInTheDocument()
    );
    const submit = screen.getByRole("button", { name: /create instance/i }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    expect(kbPost).not.toHaveBeenCalledWith("/instances", expect.anything());
  });
});
