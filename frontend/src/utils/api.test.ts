import { describe, expect, it } from "vitest";
import { resolveApiUrl } from "./api";

/**
 * The join is trivial to look at and easy to get wrong in a way that is silent:
 * a doubled prefix produced 404/405 from the SPA mount and the instances page
 * simply did not load. These pin the contract.
 */
describe("resolveApiUrl", () => {
  it("leaves a same-origin path alone", () => {
    expect(resolveApiUrl("/api/v1/kb/instances", "")).toBe("/api/v1/kb/instances");
  });

  it("prefixes an absolute origin without doubling the version", () => {
    expect(resolveApiUrl("/api/v1/kb/instances", "https://api.example.org")).toBe(
      "https://api.example.org/api/v1/kb/instances",
    );
  });

  it("tolerates a trailing slash on the origin", () => {
    expect(resolveApiUrl("/api/v1/kb", "https://api.example.org/")).toBe(
      "https://api.example.org/api/v1/kb",
    );
  });

  it("adds the leading slash when the caller omits it", () => {
    expect(resolveApiUrl("api/v1/kb", "")).toBe("/api/v1/kb");
  });

  it("passes an already-absolute URL through", () => {
    expect(resolveApiUrl("https://cdn.example.org/x.json", "https://api.example.org")).toBe(
      "https://cdn.example.org/x.json",
    );
  });

  it("never produces a doubled version prefix", () => {
    // The regression: base carried /api/v1 as well as the path.
    const url = resolveApiUrl("/api/v1/kb/instances", "/api/v1");
    expect(url).not.toContain("api/v1/api/v1");
  });
});
