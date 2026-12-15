/**
 * Administration settings screen.
 *
 * Every setting is editable; a save sends only the changed keys; a reset sends
 * null to clear the stored override; secrets are write-only; and the per-KB
 * section edits the selected knowledge base's search and governance settings.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const fetchSystemSettings = vi.fn();
const saveSystemSettings = vi.fn();
const fetchInstances = vi.fn();
const fetchInstanceStateSettings = vi.fn();
const saveInstanceStateSettings = vi.fn();

vi.mock("./settingsApi", () => ({
  fetchSystemSettings: (...args: any[]) => fetchSystemSettings(...args),
  saveSystemSettings: (...args: any[]) => saveSystemSettings(...args),
  fetchInstances: (...args: any[]) => fetchInstances(...args),
  fetchInstanceStateSettings: (...args: any[]) => fetchInstanceStateSettings(...args),
  saveInstanceStateSettings: (...args: any[]) => saveInstanceStateSettings(...args),
}));

import SettingsPage from "./SettingsPage";

function basePayload() {
  const settings = [
    {
      key: "KB_EXTRACTION_LLM_MAX_CHUNKS",
      category: "extraction",
      description: "Maximum chunks the model pass reads per document.",
      type: "int",
      scope: "deployment",
      secret: false,
      is_editable: true,
      restart_required: false,
      choices: null,
      min: 1,
      max: null,
      default: "40",
      current: "40",
      value: "40",
      has_override: false,
      override_value: null,
      source: "default",
      pending_restart: false,
      configured: true,
    },
    {
      key: "KB_GAZETTEER_DISCOVERY",
      category: "extraction",
      description: "Discover known names in unstructured text.",
      type: "bool",
      scope: "deployment",
      secret: false,
      is_editable: true,
      restart_required: false,
      choices: null,
      default: "on",
      current: "on",
      value: "on",
      has_override: false,
      override_value: null,
      source: "env",
      pending_restart: false,
      configured: true,
    },
    {
      key: "KB_CONTRADICTION_SCAN_CAP",
      category: "contradictions",
      description: "Maximum contradiction suggestions one scan may queue.",
      type: "int",
      scope: "deployment",
      secret: false,
      is_editable: true,
      restart_required: false,
      choices: null,
      default: "50",
      current: "25",
      value: "50",
      has_override: true,
      override_value: "25",
      source: "override",
      pending_restart: false,
      updated_by: "user:admin@example.org",
      configured: true,
    },
    {
      key: "LLM_API_KEY",
      category: "models",
      description: "Bearer token for the reasoning endpoint.",
      type: "string",
      scope: "deployment",
      secret: true,
      is_editable: true,
      restart_required: false,
      choices: null,
      default: null,
      current: null,
      value: null,
      has_override: false,
      override_value: null,
      source: "default",
      pending_restart: false,
      configured: true,
    },
    {
      key: "KB_JOB_WORKERS",
      category: "jobs",
      description: "Concurrent jobs in the thread backend.",
      type: "int",
      scope: "deployment",
      secret: false,
      is_editable: true,
      restart_required: true,
      choices: null,
      default: "2",
      current: "2",
      value: "2",
      has_override: false,
      override_value: null,
      source: "default",
      pending_restart: false,
      configured: true,
    },
    {
      key: "instance.search.mode",
      category: "instance_search",
      description: "Search mode per knowledge base.",
      type: "string",
      scope: "instance",
      secret: false,
      is_editable: true,
      restart_required: false,
      choices: ["hybrid", "lexical", "semantic"],
      default: "hybrid",
      current: null,
      value: "hybrid",
      has_override: false,
      override_value: null,
      source: "instance",
      pending_restart: false,
      configured: false,
    },
    {
      key: "instance.search.lexical_weight",
      category: "instance_search",
      description: "Weight of the lexical score.",
      type: "float",
      scope: "instance",
      secret: false,
      is_editable: true,
      restart_required: false,
      choices: null,
      min: 0,
      max: 1,
      default: "0.4",
      current: null,
      value: "0.4",
      has_override: false,
      override_value: null,
      source: "instance",
      pending_restart: false,
      configured: false,
    },
    {
      key: "instance.governance.verify_citations",
      category: "instance_governance",
      description: "Verify that each cited passage supports its sentence.",
      type: "bool",
      scope: "instance",
      secret: false,
      is_editable: true,
      restart_required: false,
      choices: null,
      default: "false",
      current: null,
      value: "false",
      has_override: false,
      override_value: null,
      source: "instance",
      pending_restart: false,
      configured: false,
    },
  ];
  return {
    source: "database",
    count: settings.length,
    categories: ["extraction", "contradictions", "models", "jobs", "instance_search", "instance_governance"],
    settings,
    updated: [],
  };
}

async function renderPage() {
  await act(async () => {
    render(
      <MemoryRouter initialEntries={["/admin/settings"]}>
        <SettingsPage />
      </MemoryRouter>
    );
  });
  await waitFor(() => expect(fetchSystemSettings).toHaveBeenCalled());
  await waitFor(() => expect(fetchInstances).toHaveBeenCalled());
}

describe("administration settings page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    fetchSystemSettings.mockResolvedValue(basePayload());
    saveSystemSettings.mockResolvedValue({ ...basePayload(), updated: ["KB_EXTRACTION_LLM_MAX_CHUNKS"] });
    fetchInstances.mockResolvedValue([
      { id: "kbi_1", name: "Test KB", slug: "test-kb" },
      { id: "kbi_2", name: "Other KB", slug: "other-kb" },
    ]);
    fetchInstanceStateSettings.mockResolvedValue({
      search: { mode: "hybrid", lexical_weight: 0.4 },
      governance: { verify_citations: false },
    });
    saveInstanceStateSettings.mockResolvedValue(undefined);
  });

  it("renders every deployment and instance setting with editability hints", async () => {
    await renderPage();
    expect(screen.getByText("KB_EXTRACTION_LLM_MAX_CHUNKS")).toBeInTheDocument();
    expect(screen.getByText("KB_GAZETTEER_DISCOVERY")).toBeInTheDocument();
    expect(screen.getByText("LLM_API_KEY")).toBeInTheDocument();
    expect(screen.getAllByText("restart required").length).toBeGreaterThan(0);
    expect(screen.getAllByText("secret").length).toBeGreaterThan(0);
    expect(screen.getAllByText(/override/).length).toBeGreaterThan(0);
    expect(await screen.findByLabelText("instance.search.mode")).toBeInTheDocument();
    const secretInput = screen.getByLabelText("LLM_API_KEY") as HTMLInputElement;
    expect(secretInput.type).toBe("password");
    expect(secretInput.value).toBe("");
    expect(secretInput.placeholder).toMatch(/Configured/);
  });

  it("filters settings by search text", async () => {
    await renderPage();
    await act(async () => {
      fireEvent.change(screen.getByLabelText(/Search settings/i), {
        target: { value: "contradiction" },
      });
    });
    expect(screen.getByText("KB_CONTRADICTION_SCAN_CAP")).toBeInTheDocument();
    expect(screen.queryByText("KB_EXTRACTION_LLM_MAX_CHUNKS")).not.toBeInTheDocument();
  });

  it("saves only changed values, including bools and cleared overrides", async () => {
    await renderPage();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("KB_EXTRACTION_LLM_MAX_CHUNKS"), {
        target: { value: "12" },
      });
      fireEvent.change(screen.getByLabelText("KB_GAZETTEER_DISCOVERY"), {
        target: { value: "false" },
      });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Reset to env\/default/i }));
    });
    expect(screen.getByText(/will clear override/i)).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save changes/i }));
    });
    await waitFor(() => expect(saveSystemSettings).toHaveBeenCalledTimes(1));
    expect(saveSystemSettings).toHaveBeenCalledWith({
      KB_EXTRACTION_LLM_MAX_CHUNKS: "12",
      KB_GAZETTEER_DISCOVERY: "false",
      KB_CONTRADICTION_SCAN_CAP: null,
    });
    expect(await screen.findByText(/setting.* saved/i)).toBeInTheDocument();
  });

  it("sends a typed secret but never pre-fills an empty one", async () => {
    await renderPage();
    await act(async () => {
      fireEvent.change(screen.getByLabelText("LLM_API_KEY"), {
        target: { value: "new-secret-value" },
      });
      fireEvent.click(screen.getByRole("button", { name: /Save changes/i }));
    });
    await waitFor(() => expect(saveSystemSettings).toHaveBeenCalledTimes(1));
    expect(saveSystemSettings).toHaveBeenCalledWith({ LLM_API_KEY: "new-secret-value" });
  });

  it("loads and saves the selected knowledge base's search and governance settings", async () => {
    await renderPage();
    const mode = await screen.findByLabelText("instance.search.mode");
    expect(mode).toHaveValue("hybrid");
    const weight = screen.getByLabelText("instance.search.lexical_weight");
    await act(async () => {
      fireEvent.change(weight, { target: { value: "0.7" } });
      fireEvent.click(screen.getByLabelText("instance.governance.verify_citations"));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save knowledge-base settings/i }));
    });
    await waitFor(() => expect(saveInstanceStateSettings).toHaveBeenCalledTimes(1));
    expect(saveInstanceStateSettings).toHaveBeenCalledWith(
      "kbi_1",
      { mode: "hybrid", lexical_weight: 0.7 },
      { verify_citations: true }
    );
    expect(await screen.findByText(/Knowledge-base settings saved/i)).toBeInTheDocument();

    await act(async () => {
      fireEvent.change(screen.getByLabelText("Knowledge base"), {
        target: { value: "kbi_2" },
      });
    });
    await waitFor(() =>
      expect(fetchInstanceStateSettings).toHaveBeenCalledWith("kbi_2")
    );
  });
});
