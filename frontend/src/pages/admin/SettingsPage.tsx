import React, { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import {
  fetchInstanceStateSettings,
  fetchInstances,
  fetchSystemSettings,
  saveInstanceStateSettings,
  saveSystemSettings,
  type KBInstanceRow,
  type SystemSetting,
  type SystemSettingsResponse,
} from "./settingsApi";

/**
 * Platform settings — the administration screen.
 *
 * Every documented setting is editable here. Deployment settings write an
 * override into the control database (never an environment file): live settings
 * apply immediately to every worker, restart-required ones are labelled and
 * applied on the next start. Secrets are write-only — the API never returns
 * one, and leaving the field blank keeps the current value.
 *
 * The per-knowledge-base settings (search and governance) live in each instance
 * database, so this screen edits them for a selected knowledge base through the
 * instance settings API.
 */

type DraftValue = string | null;

function categoryLabel(category: string): string {
  return category.replace(/_/g, " ");
}

function asBool(value: unknown): boolean {
  if (typeof value === "boolean") return value;
  return ["1", "true", "yes", "on"].includes(String(value ?? "").toLowerCase());
}

function defaultForInstance(s: SystemSetting): string | number | boolean {
  const raw = s.default ?? "";
  if (s.type === "bool") return asBool(raw);
  if (s.type === "int") return raw === "" ? 0 : Number.parseInt(raw, 10);
  if (s.type === "float") return raw === "" ? 0 : Number(raw);
  return raw;
}

function FieldControl({
  setting,
  value,
  onChange,
}: {
  setting: SystemSetting;
  value: string;
  onChange: (value: string) => void;
}) {
  const id = `setting-${setting.key}`;
  if (setting.type === "bool") {
    return (
      <select
        id={id}
        aria-label={setting.key}
        value={String(asBool(value))}
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="true">true</option>
        <option value="false">false</option>
      </select>
    );
  }
  if (setting.choices && setting.choices.length > 0) {
    const options = setting.choices.includes(value) || !value
      ? setting.choices
      : [value, ...setting.choices];
    return (
      <select id={id} aria-label={setting.key} value={value} onChange={(e) => onChange(e.target.value)}>
        {options.map((option) => (
          <option key={option} value={option}>{option}</option>
        ))}
      </select>
    );
  }
  if (setting.secret) {
    return (
      <input
        id={id}
        aria-label={setting.key}
        type="password"
        autoComplete="new-password"
        value={value}
        placeholder={setting.configured ? "Configured — leave blank to keep" : "Not configured"}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }
  const numeric = setting.type === "int" || setting.type === "float";
  return (
    <input
      id={id}
      aria-label={setting.key}
      type={numeric ? "number" : "text"}
      step={setting.type === "float" ? "any" : undefined}
      min={setting.min ?? undefined}
      max={setting.max ?? undefined}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}

function InstanceFieldControl({
  setting,
  value,
  onChange,
}: {
  setting: SystemSetting;
  value: string | number | boolean;
  onChange: (value: string | number | boolean) => void;
}) {
  const id = `instance-setting-${setting.key}`;
  const label = setting.key.split(".").pop() || setting.key;
  if (setting.type === "bool") {
    return (
      <label style={{ display: "inline-flex", gap: "0.5rem", alignItems: "center" }}>
        <input
          id={id}
          aria-label={setting.key}
          type="checkbox"
          checked={asBool(value)}
          onChange={(e) => onChange(e.target.checked)}
        />
        <span>{label}</span>
      </label>
    );
  }
  if (setting.choices && setting.choices.length > 0) {
    return (
      <select
        id={id}
        aria-label={setting.key}
        value={String(value ?? "")}
        onChange={(e) => onChange(e.target.value)}
      >
        {setting.choices.map((option) => (
          <option key={option} value={option}>{option}</option>
        ))}
      </select>
    );
  }
  const numeric = setting.type === "int" || setting.type === "float";
  return (
    <input
      id={id}
      aria-label={setting.key}
      type={numeric ? "number" : "text"}
      step={setting.type === "float" ? "any" : undefined}
      min={setting.min ?? undefined}
      max={setting.max ?? undefined}
      value={String(value ?? "")}
      onChange={(e) => onChange(numeric ? Number(e.target.value) : e.target.value)}
    />
  );
}

export default function SettingsPage() {
  const [payload, setPayload] = useState<SystemSettingsResponse | null>(null);
  const [draft, setDraft] = useState<Record<string, DraftValue>>({});
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState("all");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [instances, setInstances] = useState<KBInstanceRow[]>([]);
  const [instanceId, setInstanceId] = useState("");
  const [instanceForm, setInstanceForm] = useState<Record<string, string | number | boolean> | null>(null);
  const [instanceLoading, setInstanceLoading] = useState(false);
  const [instanceError, setInstanceError] = useState<string | null>(null);
  const [instanceNotice, setInstanceNotice] = useState<string | null>(null);
  const [instanceSaving, setInstanceSaving] = useState(false);

  const load = async () => {
    setLoading(true);
    setError(null);
    try {
      const [settings, rows] = await Promise.all([
        fetchSystemSettings(),
        fetchInstances().catch(() => [] as KBInstanceRow[]),
      ]);
      setPayload(settings);
      setInstances(rows);
      if (rows.length > 0) {
        setInstanceId((current) => current || rows[0].id);
      }
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const settings = payload?.settings ?? [];
  const deployment = useMemo(
    () => settings.filter((s) => s.scope === "deployment"),
    [settings]
  );
  const instanceSettings = useMemo(
    () => settings.filter((s) => s.scope === "instance"),
    [settings]
  );

  useEffect(() => {
    if (!instanceId || instanceSettings.length === 0) {
      setInstanceForm(null);
      return;
    }
    let cancelled = false;
    setInstanceLoading(true);
    setInstanceError(null);
    setInstanceNotice(null);
    fetchInstanceStateSettings(instanceId)
      .then((data) => {
        if (cancelled) return;
        const form: Record<string, string | number | boolean> = {};
        for (const setting of instanceSettings) {
          const field = setting.key.split(".").pop() || setting.key;
          const source = setting.key.startsWith("instance.search.")
            ? data.search
            : data.governance;
          if (source && Object.prototype.hasOwnProperty.call(source, field)) {
            form[setting.key] = source[field];
          } else {
            form[setting.key] = defaultForInstance(setting);
          }
        }
        setInstanceForm(form);
      })
      .catch((err: any) => {
        if (!cancelled) setInstanceError(err.message);
      })
      .finally(() => {
        if (!cancelled) setInstanceLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [instanceId, instanceSettings]);

  const filtered = deployment.filter((s) => {
    if (category !== "all" && s.category !== category) return false;
    const needle = query.trim().toLowerCase();
    if (!needle) return true;
    return (
      s.key.toLowerCase().includes(needle) ||
      s.description.toLowerCase().includes(needle) ||
      s.category.toLowerCase().includes(needle)
    );
  });
  const groups = new Map<string, SystemSetting[]>();
  for (const setting of filtered) {
    if (!groups.has(setting.category)) groups.set(setting.category, []);
    groups.get(setting.category)!.push(setting);
  }
  const draftCount = Object.keys(draft).length;

  const displayValue = (setting: SystemSetting): string => {
    if (Object.prototype.hasOwnProperty.call(draft, setting.key)) {
      const value = draft[setting.key];
      return value === null ? "" : value;
    }
    if (setting.secret) return "";
    if (setting.has_override && setting.override_value != null) return setting.override_value;
    if (setting.current != null) return String(setting.current);
    return setting.default ?? "";
  };

  const setSettingDraft = (setting: SystemSetting, value: string) => {
    setDraft((previous) => {
      const next = { ...previous };
      if (setting.secret && value === "") {
        // A blank secret field means "leave the stored value alone".
        delete next[setting.key];
      } else {
        next[setting.key] = value;
      }
      return next;
    });
  };

  const toggleReset = (setting: SystemSetting) => {
    setDraft((previous) => {
      const next = { ...previous };
      if (Object.prototype.hasOwnProperty.call(next, setting.key) && next[setting.key] === null) {
        delete next[setting.key];
      } else {
        next[setting.key] = null;
      }
      return next;
    });
  };

  const save = async () => {
    if (draftCount === 0) return;
    setSaving(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await saveSystemSettings({ ...draft });
      setPayload(updated);
      setDraft({});
      const count = updated.updated?.length ?? draftCount;
      setNotice(`${count} setting${count === 1 ? "" : "s"} saved.`);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  const saveInstance = async () => {
    if (!instanceForm || !instanceId) return;
    setInstanceSaving(true);
    setInstanceError(null);
    setInstanceNotice(null);
    try {
      const search: Record<string, any> = {};
      const governance: Record<string, any> = {};
      for (const setting of instanceSettings) {
        const field = setting.key.split(".").pop() || setting.key;
        const raw = Object.prototype.hasOwnProperty.call(instanceForm, setting.key)
          ? instanceForm[setting.key]
          : defaultForInstance(setting);
        const value =
          setting.type === "bool"
            ? asBool(raw)
            : setting.type === "int"
              ? Number.parseInt(String(raw), 10)
              : setting.type === "float"
                ? Number(raw)
                : raw;
        if (setting.key.startsWith("instance.search.")) search[field] = value;
        else if (setting.key.startsWith("instance.governance.")) governance[field] = value;
      }
      await saveInstanceStateSettings(instanceId, search, governance);
      setInstanceNotice("Knowledge-base settings saved.");
    } catch (err: any) {
      setInstanceError(err.message);
    } finally {
      setInstanceSaving(false);
    }
  };

  return (
    <div>
      <nav aria-label="Breadcrumb" style={{ marginBottom: "var(--space-2)" }}>
        <Link to="/admin" className="ds-btn ds-btn--ghost ds-btn--sm">
          <i className="fa-solid fa-arrow-left" aria-hidden="true" /> Administration
        </Link>
      </nav>

      <header style={{ marginBottom: "var(--space-4)" }}>
        <h1 style={{ marginBottom: "var(--space-1)" }}>Settings</h1>
        <p style={{ margin: 0, color: "var(--color-text-secondary)", maxWidth: "var(--measure-prose)" }}>
          Every deployment and knowledge-base setting. Saving writes an override to the control
          database; live settings apply to every worker within seconds, and settings marked{" "}
          <strong>restart required</strong> apply on the next start. Secrets are write-only.
        </p>
      </header>

      {error && (
        <div className="ds-alert ds-alert--danger" role="alert">
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}
      {notice && (
        <div className="ds-alert ds-alert--success" role="status">
          <i className="fa-solid fa-circle-check" aria-hidden="true" />
          <p className="ds-alert__body">{notice}</p>
        </div>
      )}

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Deployment settings</h2>
          <p className="ds-card__description">
            {deployment.length} settings across {payload?.categories?.length ?? 0} categories.
            Search by key or description to find one quickly.
          </p>
        </div>
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))",
            gap: "var(--space-2)",
            marginBottom: "var(--space-3)",
          }}
        >
          <div className="ds-field" style={{ marginBottom: 0 }}>
            <label htmlFor="settings-search">Search settings</label>
            <input
              id="settings-search"
              type="search"
              value={query}
              placeholder="key, description, category"
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
          <div className="ds-field" style={{ marginBottom: 0 }}>
            <label htmlFor="settings-category">Category</label>
            <select
              id="settings-category"
              value={category}
              onChange={(e) => setCategory(e.target.value)}
            >
              <option value="all">All categories</option>
              {(payload?.categories ?? [])
                .filter((item) => item !== "instance_search" && item !== "instance_governance")
                .map((item) => (
                  <option key={item} value={item}>{categoryLabel(item)}</option>
                ))}
            </select>
          </div>
        </div>
      </section>

      {loading && !payload ? (
        <div className="ds-skeleton" style={{ height: "10rem" }} />
      ) : (
        Array.from(groups.entries()).map(([groupCategory, rows]) => (
          <section className="ds-card" key={groupCategory}>
            <div className="ds-card__header">
              <h2 className="ds-card__title">{categoryLabel(groupCategory)}</h2>
              <p className="ds-card__description">{rows.length} setting{rows.length === 1 ? "" : "s"}</p>
            </div>
            {rows.map((setting) => {
              const pendingDraft = Object.prototype.hasOwnProperty.call(draft, setting.key);
              const clearing = pendingDraft && draft[setting.key] === null;
              const inputValue = displayValue(setting);
              return (
                <div
                  key={setting.key}
                  style={{
                    padding: "var(--space-3) 0",
                    borderTop: "var(--border-width) solid var(--color-border)",
                  }}
                >
                  <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", alignItems: "center" }}>
                    <code>{setting.key}</code>
                    {setting.secret && <span className="ds-badge ds-badge--warning">secret</span>}
                    {setting.restart_required && <span className="ds-badge">restart required</span>}
                    {setting.has_override && <span className="ds-badge ds-badge--info">override</span>}
                    {setting.pending_restart && (
                      <span className="ds-badge ds-badge--warning">pending restart</span>
                    )}
                    {pendingDraft && !clearing && <span className="ds-badge ds-badge--info">unsaved</span>}
                    {clearing && <span className="ds-badge ds-badge--warning">will clear override</span>}
                  </div>
                  <p className="ds-field__hint" style={{ marginBottom: "var(--space-2)" }}>
                    {setting.description}
                  </p>
                  <div
                    style={{
                      display: "grid",
                      gridTemplateColumns: "minmax(0, 1fr) auto",
                      gap: "var(--space-2)",
                      alignItems: "end",
                    }}
                  >
                    <div className="ds-field" style={{ marginBottom: 0 }}>
                      <label htmlFor={`setting-${setting.key}`}>Value</label>
                      <FieldControl
                        setting={setting}
                        value={inputValue}
                        onChange={(value) => setSettingDraft(setting, value)}
                      />
                      <span className="ds-field__hint">
                        default <code>{setting.default ?? "—"}</code> · effective{" "}
                        <code>
                          {setting.secret
                            ? setting.configured
                              ? "configured"
                              : "not configured"
                            : setting.current ?? "—"}
                        </code>{" "}
                        · source <code>{setting.source}</code>
                        {setting.updated_by ? ` · set by ${setting.updated_by}` : ""}
                      </span>
                    </div>
                    {setting.has_override && (
                      <button
                        type="button"
                        className="ds-btn ds-btn--ghost ds-btn--sm"
                        onClick={() => toggleReset(setting)}
                      >
                        {clearing ? "Undo reset" : "Reset to env/default"}
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </section>
        ))
      )}

      {draftCount > 0 && (
        <div className="ds-save-bar" style={{ position: "fixed", left: 0, right: 0, bottom: 0, marginBottom: 0, zIndex: 45 }}>
          <span>
            <strong>{draftCount}</strong> unsaved deployment setting{draftCount === 1 ? "" : "s"}
          </span>
          <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
            <button type="button" className="ds-btn ds-btn--secondary" onClick={() => setDraft({})} disabled={saving}>
              Discard changes
            </button>
            <button type="button" className="ds-btn ds-btn--primary" onClick={save} disabled={saving}>
              {saving ? "Saving…" : `Save changes (${draftCount})`}
            </button>
          </div>
        </div>
      )}

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Knowledge-base settings</h2>
          <p className="ds-card__description">
            Search and governance settings are stored per knowledge base. Pick an instance to view
            or change them here.
          </p>
        </div>
        {instances.length === 0 ? (
          <p className="ds-field__hint">No knowledge base is provisioned yet.</p>
        ) : (
          <>
            <div className="ds-field" style={{ maxWidth: "26rem" }}>
              <label htmlFor="settings-instance">Knowledge base</label>
              <select
                id="settings-instance"
                value={instanceId}
                onChange={(e) => setInstanceId(e.target.value)}
              >
                {instances.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.name} ({row.slug})
                  </option>
                ))}
              </select>
            </div>
            {instanceError && (
              <div className="ds-alert ds-alert--danger" role="alert">
                <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
                <p className="ds-alert__body">{instanceError}</p>
              </div>
            )}
            {instanceNotice && (
              <div className="ds-alert ds-alert--success" role="status">
                <i className="fa-solid fa-circle-check" aria-hidden="true" />
                <p className="ds-alert__body">{instanceNotice}</p>
              </div>
            )}
            {instanceLoading && !instanceForm ? (
              <div className="ds-skeleton" style={{ height: "6rem" }} />
            ) : instanceForm ? (
              <>
                <div
                  style={{
                    display: "grid",
                    gridTemplateColumns: "repeat(auto-fit, minmax(14rem, 1fr))",
                    gap: "var(--space-3)",
                  }}
                >
                  {instanceSettings.map((setting) => {
                    const value = Object.prototype.hasOwnProperty.call(instanceForm, setting.key)
                      ? instanceForm[setting.key]
                      : defaultForInstance(setting);
                    return (
                      <div className="ds-field" key={setting.key}>
                        <label htmlFor={`instance-setting-${setting.key}`}>
                          <code>{setting.key.split(".").pop()}</code>
                        </label>
                        <InstanceFieldControl
                          setting={setting}
                          value={value}
                          onChange={(next) =>
                            setInstanceForm((previous) => ({
                              ...(previous ?? {}),
                              [setting.key]: next,
                            }))
                          }
                        />
                        <span className="ds-field__hint">{setting.description}</span>
                      </div>
                    );
                  })}
                </div>
                <button
                  type="button"
                  className="ds-btn ds-btn--primary"
                  onClick={saveInstance}
                  disabled={instanceSaving}
                >
                  {instanceSaving ? "Saving…" : "Save knowledge-base settings"}
                </button>
              </>
            ) : null}
          </>
        )}
      </section>
    </div>
  );
}
