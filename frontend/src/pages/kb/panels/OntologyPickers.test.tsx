/**
 * Multi-select pickers for a template section's graph sources and ontology
 * fields, both driven by the current knowledge base's ontology.
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import React from "react";
import { describe, expect, it, vi } from "vitest";

import { GraphSourcePicker, OntologyFieldsPicker } from "./OntologyPickers";

const ENTITY_TYPES = [
  {
    name: "Country",
    label: "Country",
    properties: [
      { name: "population", label: "Population", datatype: "integer" },
      { name: "iso3", label: "ISO3", datatype: "string" },
      { name: "capital", label: "Capital", datatype: "string" },
    ],
    relationships: [{ name: "locatedIn", label: "located in", target: "Region" }],
  },
  {
    name: "LegalFramework",
    label: "Legal Framework",
    properties: [{ name: "adoptionDate", label: "Adoption date", datatype: "date" }],
    relationships: [],
  },
  {
    name: "Policy",
    label: "Policy",
    properties: [{ name: "policyStatus", label: "Status", datatype: "string" }],
    relationships: [],
  },
];

const RELATIONSHIPS = [
  { name: "locatedIn", label: "located in", from: "Country", to: "Region" },
  { name: "governs", label: "governs", from: "LegalFramework", to: "Policy" },
];

describe("GraphSourcePicker", () => {
  it("multi-selects ontology entity types and adds each as a source", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <GraphSourcePicker
        entityTypes={ENTITY_TYPES}
        value={[]}
        onChange={onChange}
        idPrefix="p"
      />
    );

    fireEvent.click(screen.getByRole("checkbox", { name: /^Legal Framework$/ }));
    expect(onChange).toHaveBeenLastCalledWith(["LegalFramework nodes"]);

    // Re-render with the first selection so the second toggle builds on it.
    rerender(
      <GraphSourcePicker
        entityTypes={ENTITY_TYPES}
        value={["LegalFramework nodes"]}
        onChange={onChange}
        idPrefix="p"
      />
    );
    fireEvent.click(screen.getByRole("checkbox", { name: /^Policy$/ }));
    expect(onChange).toHaveBeenLastCalledWith(["LegalFramework nodes", "Policy nodes"]);
  });

  it("marks a type checked when an existing phrase mentions it, and removes it on uncheck", () => {
    const onChange = vi.fn();
    render(
      <GraphSourcePicker
        entityTypes={ENTITY_TYPES}
        value={["LegalFramework nodes", "FundingInstrument history"]}
        onChange={onChange}
        idPrefix="p"
      />
    );

    const legal = screen.getByLabelText(/Legal Framework/) as HTMLInputElement;
    expect(legal.checked).toBe(true);
    const policy = screen.getAllByLabelText(/Policy/)[0] as HTMLInputElement;
    expect(policy.checked).toBe(false);

    fireEvent.click(legal);
    expect(onChange).toHaveBeenCalledWith(["FundingInstrument history"]);
  });

  it("adds a custom source and removes a chip", () => {
    const onChange = vi.fn();
    render(
      <GraphSourcePicker
        entityTypes={ENTITY_TYPES}
        value={["source documents"]}
        onChange={onChange}
        idPrefix="p"
      />
    );

    fireEvent.change(screen.getByLabelText(/Custom graph source for section p/), {
      target: { value: "entity properties" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Add source/i }));
    expect(onChange).toHaveBeenCalledWith(["source documents", "entity properties"]);

    fireEvent.click(screen.getByRole("button", { name: /Remove graph source source documents/i }));
    expect(onChange).toHaveBeenLastCalledWith([]);
  });

  it("filters the ontology types by label or name", () => {
    render(
      <GraphSourcePicker entityTypes={ENTITY_TYPES} value={[]} onChange={vi.fn()} idPrefix="p" />
    );
    fireEvent.change(screen.getByLabelText(/Filter ontology types/), {
      target: { value: "legal" },
    });
    expect(screen.getByLabelText(/Legal Framework/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Country/)).toBeNull();
  });
});

describe("OntologyFieldsPicker", () => {
  it("multi-selects properties of the entity type and relationships", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <OntologyFieldsPicker
        entityType="Country"
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={[]}
        onChange={onChange}
        idPrefix="p"
      />
    );

    // Properties of the selected type only.
    expect(screen.getByLabelText(/Population/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Adoption date/)).toBeNull();

    fireEvent.click(screen.getByLabelText(/Population/));
    expect(onChange).toHaveBeenCalledWith(["population"]);

    rerender(
      <OntologyFieldsPicker
        entityType="Country"
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={["population"]}
        onChange={onChange}
        idPrefix="p"
      />
    );
    fireEvent.click(screen.getByRole("checkbox", { name: /locatedIn/ }));
    expect(onChange).toHaveBeenLastCalledWith(["population", "locatedIn"]);

    rerender(
      <OntologyFieldsPicker
        entityType="Country"
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={["population", "locatedIn"]}
        onChange={onChange}
        idPrefix="p"
      />
    );
    fireEvent.click(screen.getByRole("checkbox", { name: /locatedIn/ }));
    expect(onChange).toHaveBeenLastCalledWith(["population"]);
  });

  it("keeps an unknown selected field visible and flagged for removal", () => {
    const onChange = vi.fn();
    render(
      <OntologyFieldsPicker
        entityType="Country"
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={["legacyField", "iso3"]}
        onChange={onChange}
        idPrefix="p"
      />
    );

    expect(
      screen.getByText(/Not declared for Country: legacyField\./)
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Remove field legacyField/i }));
    expect(onChange).toHaveBeenCalledWith(["iso3"]);
  });

  it("lists all declared relationships, prioritising the type's own", () => {
    render(
      <OntologyFieldsPicker
        entityType="Country"
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={[]}
        onChange={vi.fn()}
        idPrefix="p"
      />
    );
    // Both the type's own relationship and another declared one are selectable.
    expect(screen.getByRole("checkbox", { name: /locatedIn/ })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /governs/ })).toBeInTheDocument();
  });

  it("filters fields by name", () => {
    render(
      <OntologyFieldsPicker
        entityType="Country"
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={[]}
        onChange={vi.fn()}
        idPrefix="p"
      />
    );
    fireEvent.change(screen.getByLabelText(/Filter ontology fields/), {
      target: { value: "ISO" },
    });
    expect(screen.getByLabelText(/ISO3/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Population/)).toBeNull();
  });

  it("says so when no entity type is chosen", () => {
    render(
      <OntologyFieldsPicker
        entityType=""
        entityTypes={ENTITY_TYPES}
        relationships={RELATIONSHIPS}
        value={[]}
        onChange={vi.fn()}
        idPrefix="p"
      />
    );
    expect(screen.getByText(/Choose an entity type to list its ontology fields/)).toBeInTheDocument();
  });
});
