/**
 * The card's graph nodes bar: a card can be built on a primary node plus
 * additional linked nodes, added by searching the graph and removed per chip.
 */

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const kbPut = vi.fn();
const kbGet = vi.fn();

vi.mock("../kbApi", () => ({
  kbPut: (...args: any[]) => kbPut(...args),
  kbGet: (...args: any[]) => kbGet(...args),
  kbPost: vi.fn(),
  kbPatch: vi.fn(),
  kbDelete: vi.fn(),
  kbDownload: vi.fn(),
  readFileText: vi.fn(),
  statusTone: () => "",
  shortHash: (v: string) => v,
  formatDate: (v: string) => v,
}));

import CardGraphNodes from "./CardGraphNodes";

const instance = { id: "kbi_test", name: "Test KB" } as any;

const NODES = [
  { id: "kbe_kenya", name: "Kenya", entity_type: "Country", role: "primary", properties: ["iso3"] },
  { id: "kbe_kakuma", name: "Kakuma", entity_type: "Settlement", role: "linked", properties: ["populationFigure"] },
];

describe("CardGraphNodes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows the primary node and linked nodes, and removes a linked node", async () => {
    kbPut.mockResolvedValue({ page: { id: "kbp_1", graph_nodes: [NODES[0]] } });
    const onChanged = vi.fn();
    render(
      <CardGraphNodes
        instance={instance}
        pageId="kbp_1"
        nodes={NODES}
        linkedIds={["kbe_kakuma"]}
        onChanged={onChanged}
      />
    );

    expect(screen.getByText(/Kenya/)).toBeInTheDocument();
    expect(screen.getByTestId("linked-node-kbe_kakuma")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Remove graph node Kakuma/i }));
    });

    await waitFor(() =>
      expect(kbPut).toHaveBeenCalledWith("/instances/kbi_test/pages/kbp_1/graph-nodes", {
        entity_ids: [],
      })
    );
    expect(onChanged).toHaveBeenCalledWith(
      { id: "kbp_1", graph_nodes: [NODES[0]] },
      expect.stringContaining("Kakuma")
    );
  });

  it("searches the graph and adds a selected node", async () => {
    kbGet.mockResolvedValue({
      entities: [
        {
          id: "kbe_uganda",
          name: "Uganda",
          entity_type: "Country",
          properties: [{ name: "population", values: [] }],
        },
      ],
    });
    kbPut.mockResolvedValue({
      page: { id: "kbp_1", graph_nodes: [...NODES, { id: "kbe_uganda", name: "Uganda", entity_type: "Country", role: "linked" }] },
    });
    const onChanged = vi.fn();
    render(
      <CardGraphNodes
        instance={instance}
        pageId="kbp_1"
        nodes={NODES}
        linkedIds={["kbe_kakuma"]}
        onChanged={onChanged}
      />
    );

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Add graph node/i }));
    });
    await act(async () => {
      fireEvent.change(screen.getByLabelText(/Search graph nodes to add/i), {
        target: { value: "Uga" },
      });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Search$/i }));
    });

    await waitFor(() => expect(kbGet).toHaveBeenCalledWith(
      "/instances/kbi_test/ontology/entities?q=Uga&limit=20"
    ));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Select/i }));
    });

    await waitFor(() =>
      expect(kbPut).toHaveBeenCalledWith("/instances/kbi_test/pages/kbp_1/graph-nodes", {
        entity_ids: ["kbe_kakuma", "kbe_uganda"],
      })
    );
    expect(onChanged).toHaveBeenCalled();
  });
});
