/**
 * The suggestion queue's filters must be addressable.
 *
 * A curator who narrows the queue to contradictions needs to paste that exact
 * view to a colleague, and the browser's back button has to return to the
 * filter that produced the page. The state therefore lives in the query
 * string, not only in component state.
 */

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import React from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  statusTone: () => "",
  formatDate: (value: string) => value,
}));

import SuggestionsPanel from "./SuggestionsPanel";

const instance = {
  id: "kbi_test",
  name: "Test KB",
  slug: "test-kb",
  status: "active",
  auto_accept_threshold: 0.9,
} as any;

const suggestions = [
  {
    id: "sug_contradiction",
    suggestion_type: "contradiction",
    entity_type: "Organisation",
    title: "Contradiction on Example · budget",
    summary: "Two sources disagree.",
    justification: null,
    confidence: 0.95,
    status: "pending",
    payload: { options: ["10", "20"] },
    evidence: [],
    auto_accepted: false,
    created_at: "2026-01-01",
    resolved_at: null,
    resolution_reason: null,
  },
  {
    id: "sug_new_card",
    suggestion_type: "new_card",
    entity_type: "Organisation",
    title: "Create Organisation card for Example",
    summary: "No card exists.",
    justification: null,
    confidence: 0.8,
    status: "pending",
    payload: {},
    evidence: [],
    auto_accepted: false,
    created_at: "2026-01-01",
    resolved_at: null,
    resolution_reason: null,
  },
];

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-search">{location.search}</div>;
}

async function renderAt(search: string) {
  kbGet.mockResolvedValue({ suggestions, grouped: {} });
  await act(async () => {
    render(
      <MemoryRouter initialEntries={[`/kb/kbi_test${search}`]}>
        <SuggestionsPanel instance={instance} onChanged={async () => {}} />
        <LocationProbe />
      </MemoryRouter>
    );
  });
}

describe("suggestion queue URL filters", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("opens on the type named by the URL", async () => {
    await renderAt("?tab=suggestions&type=contradiction");

    expect(await screen.findByText("Contradiction on Example · budget")).toBeTruthy();
    expect(screen.queryByText("Create Organisation card for Example")).toBeNull();
    const typeGroup = screen.getByRole("group", { name: "Filter by type" });
    expect(within(typeGroup).getByRole("button", { name: /^contradiction/i })).toHaveAttribute("aria-pressed", "true");
  });

  it("writes a changed type filter back to the URL", async () => {
    await renderAt("?tab=suggestions&type=contradiction");

    const typeGroup = screen.getByRole("group", { name: "Filter by type" });
    await act(async () => {
      fireEvent.click(within(typeGroup).getByRole("button", { name: /^new card/i }));
    });

    const search = screen.getByTestId("location-search").textContent || "";
    expect(search).toContain("type=new_card");
    expect(search).toContain("tab=suggestions");
    expect(screen.getByText("Create Organisation card for Example")).toBeTruthy();
  });

  it("keeps the default status out of the URL but records a non-default one", async () => {
    await renderAt("?tab=suggestions&type=contradiction");

    let search = screen.getByTestId("location-search").textContent || "";
    expect(search).not.toContain("status=");

    const statusGroup = screen.getByRole("group", { name: "Filter by status" });
    await act(async () => {
      fireEvent.click(within(statusGroup).getByRole("button", { name: /^all statuses/i }));
    });

    search = screen.getByTestId("location-search").textContent || "";
    expect(search).toContain("status=all");
    expect(search).toContain("type=contradiction");
  });

  it("ignores an unknown type instead of showing an empty queue", async () => {
    await renderAt("?tab=suggestions&type=not_a_type");

    expect(await screen.findByText("Contradiction on Example · budget")).toBeTruthy();
    const typeGroup = screen.getByRole("group", { name: "Filter by type" });
    expect(within(typeGroup).getByRole("button", { name: /^all types/i })).toHaveAttribute("aria-pressed", "true");
  });
});
