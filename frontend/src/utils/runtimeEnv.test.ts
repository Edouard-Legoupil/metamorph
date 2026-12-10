import { afterEach, describe, expect, it } from "vitest";
import { apiBaseUrl, getRuntimeConfig, isProduction } from "./runtimeEnv";

afterEach(() => {
  delete (window as any).__METAMORPH_CONFIG__;
});

describe("runtime configuration", () => {
  it("reads values injected by /config.js", () => {
    (window as any).__METAMORPH_CONFIG__ = {
      environment: "production",
      apiBaseUrl: "/api/v1",
      projectName: "Metamorph",
    };
    expect(getRuntimeConfig().apiBaseUrl).toBe("/api/v1");
    expect(getRuntimeConfig().projectName).toBe("Metamorph");
    expect(apiBaseUrl()).toBe("/api/v1");
    expect(isProduction()).toBe(true);
  });

  it("falls back to a same-origin base when nothing is injected", () => {
    expect(apiBaseUrl()).toBe("");
    expect(isProduction()).toBe(false);
  });

  it("keeps an empty injected base rather than the build-time default", () => {
    (window as any).__METAMORPH_CONFIG__ = { apiBaseUrl: "" };
    expect(apiBaseUrl()).toBe("");
  });

  it("merges field by field so a partial injection still works", () => {
    (window as any).__METAMORPH_CONFIG__ = { environment: "staging" };
    const config = getRuntimeConfig();
    expect(config.environment).toBe("staging");
    expect(config.apiBaseUrl).toBe("");
  });
});
