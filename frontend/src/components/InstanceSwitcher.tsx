import React, { useCallback, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { kbGet } from "../pages/kb/kbApi";
import {
  ACTIVE_INSTANCE_KEY,
  INSTANCE_CHANGED_EVENT,
  getActiveInstanceId,
  setActiveInstanceId,
  type InstanceSummary,
} from "../pages/kb/activeInstance";

/**
 * Active knowledge-base switcher.
 *
 * The instance is a property of the session, not of one page: selecting it here
 * changes what /cards, /wiki and the workspace read. The choice is persisted and
 * broadcast so components that are already mounted re-read it without a reload.
 */
export default function InstanceSwitcher() {
  const navigate = useNavigate();
  const location = useLocation();
  const [instances, setInstances] = useState<InstanceSummary[]>([]);
  const [activeId, setActiveId] = useState<string | null>(getActiveInstanceId());
  const [loading, setLoading] = useState(true);
  const hasKey = typeof window !== "undefined" && Boolean(localStorage.getItem("API_KEY"));

  const load = useCallback(async () => {
    if (!hasKey) {
      setLoading(false);
      return;
    }
    try {
      const data = await kbGet<{ instances: InstanceSummary[] }>("/instances?include_archived=false");
      const rows = data.instances.filter((row) => row.status !== "archived");
      setInstances(rows);
      const stored = getActiveInstanceId();
      if (rows.length) {
        const fallback = rows.find((row) => (row.counts?.pages ?? 0) > 0) ?? rows[0];
        const match = rows.find((row) => row.id === stored) ?? fallback;
        if (match.id !== stored) setActiveInstanceId(match.id);
        setActiveId(match.id);
      } else {
        setActiveId(null);
      }
    } catch {
      // The navbar must not break the shell when the API is briefly unavailable.
      setInstances([]);
    } finally {
      setLoading(false);
    }
  }, [hasKey]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    const sync = () => {
      setActiveId(getActiveInstanceId());
      load();
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === ACTIVE_INSTANCE_KEY) sync();
    };
    window.addEventListener(INSTANCE_CHANGED_EVENT, sync);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(INSTANCE_CHANGED_EVENT, sync);
      window.removeEventListener("storage", onStorage);
    };
  }, [load]);

  const select = (id: string) => {
    setActiveInstanceId(id);
    setActiveId(id);
    // Keep the user in context: the workspace of the chosen instance is the
    // most useful destination, and /cards will follow the same selection.
    if (location.pathname.startsWith("/kb")) {
      navigate(`/kb/${id}`);
    }
  };

  if (!hasKey) return null;

  if (loading) {
    return <span className="ds-badge" aria-hidden="true">…</span>;
  }

  if (instances.length === 0) {
    return (
      <button
        type="button"
        className="ds-btn ds-btn--secondary ds-btn--sm"
        onClick={() => navigate("/kb")}
        title="No knowledge base yet"
      >
        <i className="fa-solid fa-database" aria-hidden="true" />
        <span className="ds-nav__hide-sm">New knowledge base</span>
      </button>
    );
  }

  return (
    <label className="ds-instance-switcher">
      <span className="ds-nav__hide-sm">Knowledge base</span>
      <select
        value={activeId ?? instances[0].id}
        onChange={(event) => select(event.target.value)}
        aria-label="Active knowledge base"
        title={instances.find((row) => row.id === activeId)?.description ?? undefined}
      >
        {instances.map((row) => (
          <option key={row.id} value={row.id}>
            {row.name}
          </option>
        ))}
      </select>
    </label>
  );
}
