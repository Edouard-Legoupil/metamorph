import { afterEach, describe, expect, it, vi } from "vitest";

const kbGet = vi.fn();
vi.mock("./kbApi", () => ({ kbGet: (...args: unknown[]) => kbGet(...args) }));

import {
  ACTIVE_INSTANCE_KEY,
  getActiveInstanceId,
  INSTANCE_CHANGED_EVENT,
  resolveActiveInstance,
  setActiveInstanceId,
} from "./activeInstance";

const instance = (id: string, pages = 0, status = "active") => ({
  id,
  name: id,
  slug: id,
  status,
  description: null,
  ontology_version: 1,
  mcp_url: null,
  database_name: null,
  counts: { pages },
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("active instance persistence", () => {
  it("stores and reads the active instance id", () => {
    setActiveInstanceId("kb_1");
    expect(getActiveInstanceId()).toBe("kb_1");
    expect(localStorage.getItem(ACTIVE_INSTANCE_KEY)).toBe("kb_1");
  });

  it("clearing removes the key", () => {
    setActiveInstanceId("kb_1");
    setActiveInstanceId(null);
    expect(getActiveInstanceId()).toBeNull();
  });

  it("announces a change so open screens can react", () => {
    const listener = vi.fn();
    window.addEventListener(INSTANCE_CHANGED_EVENT, listener);
    setActiveInstanceId("kb_2");
    expect(listener).toHaveBeenCalledTimes(1);
    window.removeEventListener(INSTANCE_CHANGED_EVENT, listener);
  });
});

describe("resolveActiveInstance", () => {
  it("prefers an instance that already has cards on first visit", async () => {
    kbGet.mockResolvedValue({
      instances: [instance("empty", 0), instance("populated", 12)],
    });
    const resolved = await resolveActiveInstance();
    expect(resolved?.id).toBe("populated");
    expect(getActiveInstanceId()).toBe("populated");
  });

  it("honours an explicit stored choice", async () => {
    setActiveInstanceId("empty");
    kbGet.mockResolvedValue({
      instances: [instance("empty", 0), instance("populated", 12)],
    });
    const resolved = await resolveActiveInstance();
    expect(resolved?.id).toBe("empty");
  });

  it("falls back when the stored instance no longer exists", async () => {
    setActiveInstanceId("deleted");
    kbGet.mockResolvedValue({ instances: [instance("alive", 3)] });
    const resolved = await resolveActiveInstance();
    expect(resolved?.id).toBe("alive");
    expect(getActiveInstanceId()).toBe("alive");
  });

  it("ignores archived instances", async () => {
    kbGet.mockResolvedValue({
      instances: [instance("archived", 99, "archived"), instance("active", 1)],
    });
    const resolved = await resolveActiveInstance();
    expect(resolved?.id).toBe("active");
  });

  it("returns null when there is no usable instance", async () => {
    kbGet.mockResolvedValue({ instances: [] });
    expect(await resolveActiveInstance()).toBeNull();
  });
});
