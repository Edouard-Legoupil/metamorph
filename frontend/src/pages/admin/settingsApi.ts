import { apiFetch } from "../../utils/api";

/**
 * The administration settings API.
 *
 * Deployment settings are served/updated through /api/v1/system/settings; the
 * per-knowledge-base search and governance settings keep their existing
 * instance endpoints, so the admin screen calls them for the selected KB.
 */

export interface SystemSetting {
  key: string;
  value?: string | null;
  current?: string | number | boolean | null;
  default?: string | null;
  description: string;
  category: string;
  type: string;
  scope: "deployment" | "instance";
  secret: boolean;
  is_editable: boolean;
  restart_required: boolean;
  choices?: string[] | null;
  min?: number | null;
  max?: number | null;
  has_override: boolean;
  override_value?: string | null;
  source: string;
  pending_restart: boolean;
  configured?: boolean;
  updated_by?: string | null;
}

export interface SystemSettingsResponse {
  source: string;
  error?: any;
  count: number;
  categories: string[];
  settings: SystemSetting[];
  updated?: string[];
}

export interface KBInstanceRow {
  id: string;
  name: string;
  slug: string;
  status?: string;
}

export interface InstanceSettings {
  search: Record<string, any>;
  governance: Record<string, any>;
}

async function parse<T>(resp: Response): Promise<T> {
  if (!resp?.ok) {
    let detail = `Request failed (${resp?.status ?? "?"})`;
    try {
      const body = await resp.json();
      detail =
        typeof body?.detail === "string"
          ? body.detail
          : JSON.stringify(body?.detail ?? body);
    } catch {
      /* non-JSON error body */
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export async function fetchSystemSettings(): Promise<SystemSettingsResponse> {
  return parse<SystemSettingsResponse>(await apiFetch("/api/v1/system/settings"));
}

export async function saveSystemSettings(
  values: Record<string, string | null | boolean | number>
): Promise<SystemSettingsResponse> {
  return parse<SystemSettingsResponse>(
    await apiFetch("/api/v1/system/settings", {
      method: "PATCH",
      body: JSON.stringify({ values }),
    })
  );
}

export async function fetchInstances(): Promise<KBInstanceRow[]> {
  const body = await parse<{ instances: KBInstanceRow[] }>(
    await apiFetch("/api/v1/kb/instances")
  );
  return body.instances || [];
}

export async function fetchInstanceStateSettings(
  instanceId: string
): Promise<InstanceSettings> {
  const [search, governance] = await Promise.all([
    parse<{ search: Record<string, any> }>(
      await apiFetch(`/api/v1/kb/instances/${instanceId}/settings/search`)
    ),
    parse<{ governance: Record<string, any> }>(
      await apiFetch(`/api/v1/kb/instances/${instanceId}/settings/governance`)
    ),
  ]);
  return { search: search.search || {}, governance: governance.governance || {} };
}

export async function saveInstanceStateSettings(
  instanceId: string,
  search: Record<string, any>,
  governance: Record<string, any>
): Promise<void> {
  await Promise.all([
    parse(
      await apiFetch(`/api/v1/kb/instances/${instanceId}/settings/search`, {
        method: "PUT",
        body: JSON.stringify(search),
      })
    ),
    parse(
      await apiFetch(`/api/v1/kb/instances/${instanceId}/settings/governance`, {
        method: "PUT",
        body: JSON.stringify(governance),
      })
    ),
  ]);
}
