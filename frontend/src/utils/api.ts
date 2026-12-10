// Shared authenticated fetch.
//
// Two credentials are accepted by the backend: the service key (kept for the
// SPA's existing login) and a signed session cookie. Sending the key when one is
// stored costs nothing; sending `credentials: "include"` lets a cookie-signed-in
// user work without one.
//
// The API origin comes from runtime config (`/config.js`), so a deployment can
// point at a different backend without rebuilding the bundle.

import { apiBaseUrl } from "./runtimeEnv";

/**
 * Join an API origin with a request path.
 *
 * `path` always carries its own `/api/v1/...` prefix — that is the convention
 * at every call site (`KB_BASE`, `/api/v1/system/info`). `base` is therefore an
 * ORIGIN: either empty for same-origin or an absolute URL like
 * `https://api.example.org`.
 *
 * This is a function rather than an inline template because getting it wrong is
 * silent: publishing `/api/v1` as the base produced
 * `/api/v1/api/v1/kb/instances`, which the SPA mount answered with 404 for GET
 * and 405 for POST (a static mount allows only GET and HEAD), so the instances
 * page simply failed to load with no obvious cause.
 */
export function resolveApiUrl(path: string, base?: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  const origin = (base ?? apiBaseUrl()).replace(/\/+$/, "");
  const suffix = path.startsWith("/") ? path : `/${path}`;
  // Defensive: a *path-like* base that is already a prefix of the request adds
  // nothing and would double it. Absolute origins never hit this branch, so a
  // genuinely wrong host is still visible rather than silently corrected.
  if (origin.startsWith("/") && suffix.startsWith(origin)) return suffix;
  return `${origin}${suffix}`;
}

export async function apiFetch(path: string, options: any = {}) {
  const apiKey =
    typeof window !== "undefined" ? window.localStorage.getItem("API_KEY") : null;
  const resolved = resolveApiUrl(path);
  options.credentials = options.credentials ?? "include";
  // A FormData body must keep the browser's own Content-Type: it carries the
  // multipart boundary, and setting the header by hand omits it, which fails the
  // request with "missing boundary" instead of anything about the files.
  const isForm = typeof FormData !== "undefined" && options.body instanceof FormData;
  options.headers = {
    ...(options.headers || {}),
    ...(apiKey ? { "X-API-Key": apiKey } : {}),
    ...(isForm
      ? {}
      : { "Content-Type": options.headers?.["Content-Type"] || "application/json" }),
  };
  const resp = await fetch(resolved, options);
  // Handle unauthorized. An edge-proxy 401 carries WWW-Authenticate and is not
  // about the API key, so it must not clear the key or bounce to /login.
  if (resp.status === 401 && typeof window !== 'undefined') {
    if (resp.headers.get('www-authenticate') !== null) {
      throw new Error('Site password required: reload the page and re-enter it.');
    }
    window.localStorage.removeItem('API_KEY');
    window.location.href = '/login';
    // The caller must not continue with a response it will never receive; an
    // exception is the honest signal and keeps the return type a Response.
    throw new Error('Signed out: authentication required.');
  }
  return resp;
}
