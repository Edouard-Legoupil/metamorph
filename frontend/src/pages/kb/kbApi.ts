import { apiFetch } from "../../utils/api";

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
 * Upload files as `multipart/form-data`.
 *
 * Deliberately does not set Content-Type: the browser must add the multipart
 * boundary, and setting the header by hand omits it — which fails the request
 * with an unhelpful "missing boundary" error rather than anything about files.
 */
export async function kbUpload<T = any>(path: string, form: FormData): Promise<T> {
  return parse<T>(await apiFetch(`${KB_BASE}${path}`, { method: "POST", body: form }));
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
