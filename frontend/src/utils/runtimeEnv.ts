/**
 * Runtime configuration.
 *
 * Deploy-time, non-secret values are served by the backend at `/config.js` as
 * `window.__METAMORPH_CONFIG__`. Reading them at runtime rather than baking them
 * into the bundle means pointing an environment at a different API origin is an
 * environment variable plus a restart, not a rebuild — the same property the
 * deployment's container story depends on.
 *
 * The build-time `import.meta.env` values remain the fallback, so a static build
 * served without the backend (a preview, a test page) still works.
 */

export interface RuntimeConfig {
  environment: string;
  apiBaseUrl: string;
  projectName?: string;
}

declare global {
  interface Window {
    __METAMORPH_CONFIG__?: Partial<RuntimeConfig>;
  }
}

const BUILD_TIME: RuntimeConfig = {
  environment: (import.meta as any).env?.MODE ?? "production",
  apiBaseUrl: (import.meta as any).env?.VITE_API_URL ?? "",
};

/** Read the runtime config, falling back to build-time values field by field. */
export function getRuntimeConfig(): RuntimeConfig {
  const injected =
    typeof window !== "undefined" ? window.__METAMORPH_CONFIG__ : undefined;
  return {
    environment: injected?.environment ?? BUILD_TIME.environment,
    apiBaseUrl:
      injected?.apiBaseUrl !== undefined ? injected.apiBaseUrl : BUILD_TIME.apiBaseUrl,
    projectName: injected?.projectName,
  };
}

/** Absolute or same-origin base for API calls ('' means same origin). */
export function apiBaseUrl(): string {
  return getRuntimeConfig().apiBaseUrl || "";
}

/** Whether the deployment describes itself as production. */
export function isProduction(): boolean {
  return getRuntimeConfig().environment === "production";
}
