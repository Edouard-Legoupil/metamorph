/**
 * The card list's destructive and bulk controls.
 *
 * Three behaviours the panel did not have, each one a state a curator actually
 * reaches:
 *
 *   - delete one card (the corpus produced a wrong one);
 *   - delete a chosen set (it produced dozens);
 *   - rewrite every card after the evidence or the ontology changed, which is
 *     per-card regeneration repeated sixty times otherwise.
 *
 * The tests mount the real panel with the API mocked, because what can break is
 * the wiring: the wrong endpoint, a selected set that is not the visible set, or
 * a job poll that never terminates. A pure-function test would pass while the
 * button posted to nothing.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
const kbPost = vi.fn();
const kbPatch = vi.fn();
const kbDelete = vi.fn();

vi.mock("../kbApi", () => ({
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: (...args: any[]) => kbPost(...args),
  kbPatch: (...args: any[]) => kbPatch(...args),
  kbDelete: (...args: any[]) => kbDelete(...args),
  statusTone: () => "",
  shortHash: (value: string) => value,
  formatDate: (value: string) => value,
}));

import WikiPanel from "./WikiPanel";

const instance = { id: "kbi_test", name: "KB" } as any;

function page(id: string, title: string) {
  return {
    id,
    entity_id: `kbe_${id}`,
    template_id: "kbt_1",
    card_code: "AUTO-SETTLEMENT",
    entity_type: "Settlement",
    title,
    status: "draft",
    sections: { overview: { name: "Overview", content: "Kakuma hosts refugees.", mode: "narrative" } },
    user_edited_sections: [],
    source_document_ids: [],
    confidence: 0.8,
    ontology_version: 1,
    version: 1,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: null,
    approved_at: null,
    approved_by: null,
    sources: [],
  };
}

const PAGES = [page("kbp_1", "Settlement Card: Kakuma"), page("kbp_2", "Settlement Card: Dadaab")];

function stubApi() {
  kbGet.mockImplementation((path: string) => {
    if (path.endsWith("/pages")) return Promise.resolve({ pages: PAGES });
    if (path.includes("/cards/staleness")) {
      return Promise.resolve({ stale: 0, refreshable: 0, needs_review: 0 });
    }
    if (path.includes("/pages/")) return Promise.resolve(PAGES[0]);
    return Promise.resolve({});
  });
  kbPost.mockResolvedValue({ deleted: 2, cards: [], missing: [] });
  kbDelete.mockResolvedValue({ deleted: true });
  kbPatch.mockResolvedValue({});
}

/** The window is 1200px in jsdom; the panel needs that to show the list pane. */
beforeEach(() => {
  stubApi();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  Object.defineProperty(window, "innerWidth", { value: 1600, configurable: true });
});

describe("card list controls", () => {
  it("deletes one card and reports it", async () => {
    const onChanged = vi.fn().mockResolvedValue(undefined);
    render(<WikiPanel instance={instance} onChanged={onChanged} />);

    const deleteButtons = await screen.findAllByTitle(/Delete this card/i);
    await act(async () => {
      fireEvent.click(deleteButtons[0]);
    });

    await waitFor(() => expect(kbDelete).toHaveBeenCalledWith("/instances/kbi_test/pages/kbp_1"));
    expect(await screen.findByText(/Deleted “Settlement Card: Kakuma”/)).toBeTruthy();
  });

  it("deletes the selected set in one request, not one per card", async () => {
    render(<WikiPanel instance={instance} onChanged={vi.fn()} />);

    const boxes = await screen.findAllByLabelText(/^Select Settlement Card/);
    await act(async () => {
      fireEvent.click(boxes[0]);
      fireEvent.click(boxes[1]);
    });

    const bulk = await screen.findByRole("button", { name: /Delete 2 selected/i });
    await act(async () => {
      fireEvent.click(bulk);
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/pages/bulk-delete",
        expect.objectContaining({ page_ids: ["kbp_1", "kbp_2"], remember: true })
      )
    );
    expect(kbDelete).not.toHaveBeenCalled();
  });

  it("regenerates every card through a job and waits for it to finish", async () => {
    kbPost.mockImplementation((path: string) => {
      if (path.includes("/cards/regenerate-all")) {
        return Promise.resolve({ job_id: "kbj_1", status: "queued" });
      }
      return Promise.resolve({});
    });
    kbGet.mockImplementation((path: string) => {
      if (path.endsWith("/pages")) return Promise.resolve({ pages: PAGES });
      if (path.includes("/cards/staleness")) {
        return Promise.resolve({ stale: 0, refreshable: 0, needs_review: 0 });
      }
      if (path.includes("/jobs/kbj_1")) {
        // Completed on the first poll: the polling loop sleeps between polls,
        // and a test that waits on a real 2.5s timer proves nothing extra.
        return Promise.resolve({
          job: {
            status: "complete",
            stage: "Regenerating “Settlement Card: Kakuma” (2 of 2)",
            detail: { regenerated: 2, sections: 8, failed: 0 },
          },
        });
      }
      if (path.includes("/pages/")) return Promise.resolve(PAGES[0]);
      return Promise.resolve({});
    });

    render(<WikiPanel instance={instance} onChanged={vi.fn()} />);

    const button = await screen.findByRole("button", { name: /Regenerate all 2 cards/i });
    await act(async () => {
      fireEvent.click(button);
    });

    await waitFor(() =>
      expect(kbPost).toHaveBeenCalledWith(
        "/instances/kbi_test/cards/regenerate-all?background=true",
        { force: false }
      )
    );
    expect(await screen.findByText(/Regenerated 2 card\(s\), 8 section\(s\)/)).toBeTruthy();
  });
});
