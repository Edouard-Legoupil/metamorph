/**
 * Section graph links editor: each section can be bound to graph nodes and
 * properties; links save immediately and the section's evidence then comes from
 * those links.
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

import SectionLinksEditor from "./SectionLinksEditor";

const instance = { id: "kbi_test", name: "Test KB" } as any;

const NODES = [
  {
    id: "kbe_kenya",
    name: "Kenya",
    entity_type: "Country",
    role: "primary",
    properties: ["population", "iso3"],
  },
  {
    id: "kbe_kakuma",
    name: "Kakuma",
    entity_type: "Settlement",
    role: "linked",
    properties: ["populationFigure", "settlementType"],
  },
];

function renderEditor(links: any[] = [], extra: Record<string, any> = {}) {
  const onChanged = vi.fn();
  const utils = render(
    <SectionLinksEditor
      instance={instance}
      pageId="kbp_1"
      sectionKey="population"
      links={links}
      nodes={NODES}
      onChanged={onChanged}
      onRegenerate={extra.onRegenerate}
    />
  );
  return { onChanged, ...utils };
}

describe("SectionLinksEditor", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    kbPut.mockResolvedValue({ page: { id: "kbp_1", sections: {} } });
  });

  it("says when no links are set, and explains the fallback", () => {
    renderEditor();
    expect(screen.getByText(/No graph links yet/i)).toBeInTheDocument();
  });

  it("lists existing links and removes one", async () => {
    const { onChanged } = renderEditor([
      {
        entity_id: "kbe_kakuma",
        property: "populationFigure",
        entity_name: "Kakuma",
        entity_type: "Settlement",
        exists: true,
      },
      {
        entity_id: "kbe_kenya",
        property: null,
        entity_name: "Kenya",
        entity_type: "Country",
        exists: true,
      },
    ]);

    expect(screen.getByText(/Kakuma · Settlement/)).toBeInTheDocument();
    // Present both on the link row and as the property selector's whole-node option.
    expect(screen.getAllByText(/whole node/i).length).toBeGreaterThan(0);

    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: /Remove link Kakuma populationFigure/i })
      );
    });

    await waitFor(() =>
      expect(kbPut).toHaveBeenCalledWith(
        "/instances/kbi_test/pages/kbp_1/sections/population/links",
        { links: [{ entity_id: "kbe_kenya", property: null }] }
      )
    );
    expect(onChanged).toHaveBeenCalled();
  });

  it("adds a node-wide link and a property link", async () => {
    const { onChanged } = renderEditor();

    const nodeSelect = screen.getByLabelText(/Graph node to link/i) as HTMLSelectElement;
    const propSelect = screen.getByLabelText(/Property to link/i) as HTMLSelectElement;
    await act(async () => {
      fireEvent.change(nodeSelect, { target: { value: "kbe_kakuma" } });
    });
    // Property options come from the selected node.
    expect(Array.from(propSelect.options).map((o) => o.value)).toEqual([
      "",
      "populationFigure",
      "settlementType",
    ]);
    await act(async () => {
      fireEvent.change(propSelect, { target: { value: "populationFigure" } });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Add link$/i }));
    });

    await waitFor(() =>
      expect(kbPut).toHaveBeenCalledWith(
        "/instances/kbi_test/pages/kbp_1/sections/population/links",
        { links: [{ entity_id: "kbe_kakuma", property: "populationFigure" }] }
      )
    );
    expect(onChanged).toHaveBeenCalledWith(
      { id: "kbp_1", sections: {} },
      expect.stringContaining("Kakuma.populationFigure")
    );

    // Reset state is back to whole-node by default for the next add.
    await act(async () => {
      fireEvent.change(nodeSelect, { target: { value: "kbe_kenya" } });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Add link$/i }));
    });
    await waitFor(() =>
      expect(kbPut).toHaveBeenLastCalledWith(
        "/instances/kbi_test/pages/kbp_1/sections/population/links",
        { links: [{ entity_id: "kbe_kenya", property: null }] }
      )
    );
  });

  it("can search for a node that is not yet on the card", async () => {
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
    renderEditor();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Find another node/i }));
    });
    await act(async () => {
      fireEvent.change(screen.getByLabelText(/Search graph nodes for a section link/i), {
        target: { value: "Uganda" },
      });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /^Search$/i }));
    });
    await waitFor(() => expect(screen.getByText("Uganda")).toBeInTheDocument());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Select/i }));
    });

    const nodeSelect = screen.getByLabelText(/Graph node to link/i) as HTMLSelectElement;
    expect(nodeSelect.value).toBe("kbe_uganda");
    const propSelect = screen.getByLabelText(/Property to link/i) as HTMLSelectElement;
    expect(Array.from(propSelect.options).map((o) => o.value)).toEqual(["", "population"]);
  });

  it("offers regenerating the section when links exist", () => {
    const onRegenerate = vi.fn();
    renderEditor(
      [
        {
          entity_id: "kbe_kakuma",
          property: "populationFigure",
          entity_name: "Kakuma",
          entity_type: "Settlement",
          exists: true,
        },
      ],
      { onRegenerate }
    );
    fireEvent.click(screen.getByRole("button", { name: /Regenerate section from these links/i }));
    expect(onRegenerate).toHaveBeenCalled();
  });

  it("shows a missing node as missing", () => {
    renderEditor([
      { entity_id: "kbe_gone", property: null, entity_name: null, entity_type: null, exists: false },
    ]);
    expect(screen.getByText(/missing node kbe_gone/i)).toBeInTheDocument();
  });
});
