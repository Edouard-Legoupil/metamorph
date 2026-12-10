import { describe, expect, it } from "vitest";
import { changedSectionKeys, diffLines, diffStats } from "./diff";

describe("diffLines", () => {
  it("marks an unchanged text as all same", () => {
    const rows = diffLines("one\ntwo", "one\ntwo");
    expect(rows.every((row) => row.op === "same")).toBe(true);
  });

  it("reports an added paragraph", () => {
    const rows = diffLines("one\ntwo", "one\ntwo\nthree");
    expect(rows.some((row) => row.op === "added" && row.text === "three")).toBe(true);
    expect(rows.some((row) => row.op === "removed")).toBe(false);
  });

  it("reports a removed paragraph", () => {
    const rows = diffLines("one\ntwo\nthree", "one\nthree");
    expect(rows.some((row) => row.op === "removed" && row.text === "two")).toBe(true);
  });

  it("splits single-block prose on sentences so a rewrite is sentence-level", () => {
    const rows = diffLines(
      "Kenya hosts refugees. Funding fell in 2024.",
      "Kenya hosts refugees. Funding rose in 2025.",
    );
    const removed = rows.filter((r) => r.op === "removed").map((r) => r.text);
    const added = rows.filter((r) => r.op === "added").map((r) => r.text);
    expect(removed).toContain("Funding fell in 2024.");
    expect(added).toContain("Funding rose in 2025.");
    // The unchanged sentence must not be reported as changed.
    expect(rows.filter((r) => r.op === "same").map((r) => r.text)).toContain(
      "Kenya hosts refugees.",
    );
  });

  it("treats both-empty input as no diff", () => {
    expect(diffLines("", "")).toEqual([]);
  });

  it("normalises CRLF so a Windows export is not wholly different", () => {
    const rows = diffLines("one\r\ntwo", "one\ntwo");
    expect(rows.every((row) => row.op === "same")).toBe(true);
  });
});

describe("diffStats", () => {
  it("counts added and removed lines", () => {
    const stats = diffStats(diffLines("one\ntwo", "one\nthree"));
    expect(stats.added).toBe(1);
    expect(stats.removed).toBe(1);
  });

  it("counts nothing for an unchanged diff", () => {
    expect(diffStats(diffLines("a", "a"))).toEqual({ added: 0, removed: 0 });
  });
});

describe("changedSectionKeys", () => {
  it("reports a section whose text differs", () => {
    const changed = changedSectionKeys(
      { overview: { content: "old" }, needs: { content: "same" } },
      { overview: { content: "new" }, needs: { content: "same" } },
    );
    expect(changed).toEqual(["overview"]);
  });

  it("reports a section present on only one side", () => {
    expect(changedSectionKeys({ a: { content: "x" } }, {})).toEqual(["a"]);
  });

  it("treats whitespace-only differences as unchanged", () => {
    expect(
      changedSectionKeys({ a: { content: "x " } }, { a: { content: " x" } }),
    ).toEqual([]);
  });
});
