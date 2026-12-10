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

export async function apiFetch(path: string, options: any = {}) {
  const apiKey =
    typeof window !== "undefined" ? window.localStorage.getItem("API_KEY") : null;
  const resolved = path.startsWith("http") ? path : `${apiBaseUrl()}${path}`;
  options.credentials = options.credentials ?? "include";
  options.headers = {
    ...(options.headers || {}),
    ...(apiKey ? { "X-API-Key": apiKey } : {}),
    "Content-Type": options.headers?.["Content-Type"] || "application/json"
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
