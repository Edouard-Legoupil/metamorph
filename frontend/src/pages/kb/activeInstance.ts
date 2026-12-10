import { kbGet } from "./kbApi";

export const ACTIVE_INSTANCE_KEY = "metamorph_kb_instance";
export const INSTANCE_CHANGED_EVENT = "kb-instance-changed";

export function getActiveInstanceId(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(ACTIVE_INSTANCE_KEY);
}

export function setActiveInstanceId(id: string | null): void {
  if (typeof window === "undefined") return;
  if (id) window.localStorage.setItem(ACTIVE_INSTANCE_KEY, id);
  else window.localStorage.removeItem(ACTIVE_INSTANCE_KEY);
  window.dispatchEvent(new Event(INSTANCE_CHANGED_EVENT));
}

export interface InstanceSummary {
  id: string;
  name: string;
  slug: string;
  status: string;
  description: string | null;
  ontology_version: number;
  mcp_url: string | null;
  database_name: string | null;
  counts?: {
    documents?: number;
    pages?: number;
    templates?: number;
    pending_suggestions?: number;
  };
}

/**
 * Resolve the active instance, falling back to the first active one.
 *
 * A stored id can point at a deleted or archived instance; silently keeping it
 * would leave every page empty with no explanation, so the fallback is explicit
 * and persisted.
 */
export async function resolveActiveInstance(): Promise<InstanceSummary | null> {
  const data = await kbGet<{ instances: InstanceSummary[] }>("/instances?include_archived=false");
  const active = data.instances.filter((row) => row.status !== "archived");
  if (active.length === 0) return null;
  const stored = getActiveInstanceId();
  // With no explicit choice, prefer an instance that actually has cards. First
  // visit then lands on something useful instead of an empty shell; an explicit
  // selection is always honoured.
  const fallback =
    active.find((row) => (row.counts?.pages ?? 0) > 0) ?? active[0];
  const match = active.find((row) => row.id === stored) ?? fallback;
  if (match.id !== stored) setActiveInstanceId(match.id);
  return match;
}
