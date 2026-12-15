import { apiFetch, resolveApiUrl } from "../../utils/api";

export const KB_BASE = "/api/v1/kb";

async function parse<T>(resp: Response): Promise<T> {
  if (!resp) throw new Error("No response from the server");
  if (!resp.ok) {
    let detail = `Request failed (${resp.status})`;
    try {
      const body = await resp.json();
      detail = typeof body?.detail === "string" ? body.detail : JSON.stringify(body?.detail ?? body);
    } catch {
      /* non-JSON error body */
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export async function kbGet<T = any>(path: string): Promise<T> {
  return parse<T>(await apiFetch(`${KB_BASE}${path}`));
}

/**
 * Open a retained original in a new tab.
 *
 * The endpoint is authenticated with a header, so a plain `<a href>` cannot reach
 * it — the browser would send no `X-API-Key` and get a 401. The file is fetched
 * with the session's credentials and handed to the browser as a blob URL, which
 * keeps the key out of the address bar, the history and any referrer.
 *
 * The blob URL is revoked shortly after the click. Revoking immediately races the
 * new tab's own read of it and yields a blank page.
 */
export async function kbOpenOriginal(path: string, filename?: string | null): Promise<void> {
  const resp = await apiFetch(`${KB_BASE}${path}`);
  if (!resp.ok) {
    let detail = `Could not open the original (${resp.status})`;
    try {
      const body = await resp.json();
      detail = typeof body?.detail === "string" ? body.detail : detail;
    } catch {
      /* non-JSON error body */
    }
    throw new Error(detail);
  }
  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const disposition = resp.headers.get("content-disposition") || "";
  if (disposition.includes("attachment")) {
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename || "document";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  } else {
    window.open(url, "_blank", "noopener");
  }
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

/**
 * Read a chosen file as text.
 *
 * `Blob.text()` is the modern path; the FileReader fallback keeps older
 * browsers and the jsdom test environment working without a shim.
 */
export function readFileText(file: File): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error ?? new Error("Could not read the file"));
    reader.readAsText(file);
  });
}

export async function kbPost<T = any>(path: string, body?: any): Promise<T> {
  return parse<T>(
    await apiFetch(`${KB_BASE}${path}`, {
      method: "POST",
      body: body === undefined ? undefined : JSON.stringify(body),
    })
  );
}

export async function kbPut<T = any>(path: string, body: any): Promise<T> {
  return parse<T>(
    await apiFetch(`${KB_BASE}${path}`, { method: "PUT", body: JSON.stringify(body) })
  );
}

export async function kbPatch<T = any>(path: string, body: any): Promise<T> {
  return parse<T>(
    await apiFetch(`${KB_BASE}${path}`, { method: "PATCH", body: JSON.stringify(body) })
  );
}

export async function kbDelete<T = any>(path: string): Promise<T> {
  return parse<T>(await apiFetch(`${KB_BASE}${path}`, { method: "DELETE" }));
}

/**
 * Download a file from the KB API and hand it to the browser.
 *
 * Same authenticated-fetch pattern as `kbOpenOriginal`, but always saved as a
 * file: the server's Content-Disposition filename wins when present, and the
 * caller's fallback is used otherwise.
 */
export async function kbDownload(path: string, fallbackFilename?: string): Promise<string> {
  const resp = await apiFetch(`${KB_BASE}${path}`);
  if (!resp.ok) {
    let detail = `Download failed (${resp.status})`;
    try {
      const body = await resp.json();
      detail = typeof body?.detail === "string" ? body.detail : detail;
    } catch {
      /* non-JSON error body */
    }
    throw new Error(detail);
  }
  const blob = await resp.blob();
  const disposition = resp.headers.get("content-disposition") || "";
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  const filename = match ? match[1] : fallbackFilename || "download";
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  return filename;
}

/**
 * Upload files as `multipart/form-data`.
 *
 * Deliberately does not set Content-Type: the browser must add the multipart
 * boundary, and setting the header by hand omits it — which fails the request
 * with an unhelpful "missing boundary" error rather than anything about files.
 */
export async function kbUpload<T = any>(path: string, form: FormData): Promise<T> {
  return parse<T>(await apiFetch(`${KB_BASE}${path}`, { method: "POST", body: form }));
}

/**
 * Upload with transfer progress.
 *
 * `fetch` cannot report how much of a request body has been sent, and a large
 * archive takes minutes — during which a spinner is indistinguishable from a
 * hang. `XMLHttpRequest` exposes `upload.onprogress`, which is the only honest
 * way to show a percentage for the part the browser actually controls.
 */
export function kbUploadWithProgress<T = any>(
  path: string,
  form: FormData,
  onProgress?: (sentBytes: number, totalBytes: number) => void
): Promise<T> {
  const apiKey =
    typeof window !== "undefined" ? window.localStorage.getItem("API_KEY") : null;
  return new Promise<T>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", resolveApiUrl(`${KB_BASE}${path}`), true);
    request.withCredentials = true;
    if (apiKey) request.setRequestHeader("X-API-Key", apiKey);
    // Deliberately no Content-Type: the browser must add the multipart boundary.

    request.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) onProgress(event.loaded, event.total);
    };
    request.onload = () => {
      let parsed: any = null;
      try {
        parsed = request.responseText ? JSON.parse(request.responseText) : null;
      } catch {
        parsed = null;
      }
      if (request.status >= 200 && request.status < 300) {
        resolve((parsed ?? {}) as T);
        return;
      }
      const detail =
        (parsed && (parsed.detail || parsed.message || parsed.code)) ||
        `Upload failed with status ${request.status}`;
      reject(new Error(typeof detail === "string" ? detail : JSON.stringify(detail)));
    };
    request.onerror = () =>
      reject(new Error("The upload was interrupted before it reached the server."));
    request.ontimeout = () => reject(new Error("The upload timed out."));
    request.send(form);
  });
}

export function statusTone(status: string): string {
  switch (status) {
    case "complete":
    case "active":
    case "approved":
    case "ingested":
    case "validated":
    case "applied":
    case "auto_accepted":
      return "ds-badge--success";
    case "partial":
    case "pending":
    case "candidate":
    case "validated_pending":
      return "ds-badge--warning";
    case "rejected":
    case "stale":
    case "failed":
    case "archived":
    case "dismissed":
    case "reverted":
      return "ds-badge--danger";
    default:
      return "ds-badge--info";
  }
}

export function shortHash(hash?: string | null): string {
  if (!hash) return "—";
  return `${hash.slice(0, 10)}…`;
}

export function formatDate(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}
