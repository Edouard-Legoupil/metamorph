// Shared test setup: DOM matchers plus the globals jsdom provides but recent
// Node shadows.
import "@testing-library/jest-dom/vitest";
import { beforeEach, vi } from "vitest";

// Node 22+ defines a `localStorage` global that is `undefined` unless the
// process was started with --localstorage-file. Under Node 26 that global also
// prevents jsdom from installing its own implementation, so `window.localStorage`
// is missing inside the test environment. A minimal in-memory `Storage` restores
// the browser contract the application code is written against; it is a
// test-harness shim, not application behaviour.
function memoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear: () => store.clear(),
    getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    removeItem: (key: string) => void store.delete(key),
    setItem: (key: string, value: string) => void store.set(key, String(value)),
  } as Storage;
}

if (typeof window !== "undefined") {
  if (!window.localStorage) {
    Object.defineProperty(window, "localStorage", {
      value: memoryStorage(),
      configurable: true,
      writable: true,
    });
  }
  if (!window.sessionStorage) {
    Object.defineProperty(window, "sessionStorage", {
      value: memoryStorage(),
      configurable: true,
      writable: true,
    });
  }
  Object.defineProperty(globalThis, "localStorage", {
    value: window.localStorage,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(globalThis, "sessionStorage", {
    value: window.sessionStorage,
    configurable: true,
    writable: true,
  });
}

beforeEach(() => {
  try {
    window.localStorage.clear();
  } catch {
    /* no-op when the environment has no storage */
  }
  vi.restoreAllMocks();
});

if (!("ResizeObserver" in globalThis)) {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  (globalThis as any).ResizeObserver = ResizeObserverStub;
}
