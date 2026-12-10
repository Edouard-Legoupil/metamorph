import { describe, expect, it } from "vitest";
import { initialDirection, sortRows, typeLabel } from "./candidates";

const rows = [
  { title: "Beta", content_type: "application/pdf", status: "candidate", publication_date: null, discovered_at: "2026-03-01" },
  { title: "Alpha", content_type: "text/html", status: "candidate", publication_date: "2025-01-02", discovered_at: "2026-03-03" },
  { title: "Gamma", content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", status: "candidate", publication_date: "2024-06-01", discovered_at: "2026-03-02" },
];

describe("typeLabel", () => {
  it("names the formats a curator recognises", () => {
    expect(typeLabel("application/pdf")).toBe("PDF");
    expect(typeLabel("text/html; charset=utf-8")).toBe("HTML");
    expect(typeLabel("application/vnd.openxmlformats-officedocument.wordprocessingml.document")).toBe("Word");
    expect(typeLabel("application/vnd.ms-excel")).toBe("Excel");
    expect(typeLabel("text/csv")).toBe("CSV");
    expect(typeLabel("application/vnd.openxmlformats-officedocument.presentationml.presentation")).toBe("PowerPoint");
    expect(typeLabel("application/epub+zip")).toBe("EPUB");
    expect(typeLabel("text/plain")).toBe("Text");
  });

  it("never returns an empty label", () => {
    expect(typeLabel(null)).toBe("unknown");
    expect(typeLabel("")).toBe("unknown");
    expect(typeLabel(undefined)).toBe("unknown");
  });

  it("truncates an unknown type rather than dumping a MIME string", () => {
    const label = typeLabel("application/x-some-vendor-specific-thing");
    expect(label.length).toBeLessThanOrEqual(18);
  });
});

describe("sortRows", () => {
  it("does not mutate the array it was given", () => {
    const original = [...rows];
    sortRows(rows, "title", "asc");
    expect(rows).toEqual(original);
  });

  it("sorts titles a-z", () => {
    expect(sortRows(rows, "title", "asc").map((r) => r.title)).toEqual(["Alpha", "Beta", "Gamma"]);
  });

  it("sorts dates newest-first and keeps the undated row last", () => {
    const out = sortRows(rows, "publication_date", "desc").map((r) => r.publication_date);
    expect(out).toEqual(["2025-01-02", "2024-06-01", null]);
  });

  it("keeps the undated row last in both directions", () => {
    expect(sortRows(rows, "publication_date", "asc").at(-1)?.publication_date).toBeNull();
    expect(sortRows(rows, "publication_date", "desc").at(-1)?.publication_date).toBeNull();
  });

  it("sorts by the displayed type label, not the raw MIME string", () => {
    const labels = sortRows(rows, "type", "asc").map((r) => typeLabel(r.content_type));
    expect(labels).toEqual(["HTML", "PDF", "Word"]);
  });

  it("compares numbers inside a string naturally", () => {
    const numbered = [{ title: "Report 10" }, { title: "Report 9" }];
    expect(sortRows(numbered, "title", "asc").map((r) => r.title)).toEqual(["Report 9", "Report 10"]);
  });
});

describe("initialDirection", () => {
  it("opens names a-z and dates newest-first", () => {
    expect(initialDirection("title")).toBe("asc");
    expect(initialDirection("type")).toBe("asc");
    expect(initialDirection("status")).toBe("asc");
    expect(initialDirection("publication_date")).toBe("desc");
    expect(initialDirection("discovered_at")).toBe("desc");
  });
});
