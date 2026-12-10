import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { kbDelete, kbPatch } from "../kbApi";
import InstanceDetailsForm from "../InstanceDetailsForm";
import type { KBInstance } from "../WorkspacePage";

/**
 * Instance configuration.
 *
 * Everything that *defines* the instance lives here — identity, retrieval
 * thresholds, storage location, and the destructive actions. It is deliberately
 * separate from the curation tabs: changing a threshold is configuration, not
 * day-to-day review, and the two should not sit side by side where a misclick is
 * possible.
 */

interface AuditEvent {
  id: string;
  event_type: string;
  actor: string;
  created_at: string;
}

export default function SettingsPanel({
  instance,
  onChanged,
}: {
  instance: KBInstance;
  onChanged: () => Promise<void>;
}) {
  const navigate = useNavigate();
  const [threshold, setThreshold] = useState(String(instance.auto_accept_threshold));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmSlug, setConfirmSlug] = useState("");

  useEffect(() => {
    setThreshold(String(instance.auto_accept_threshold));
  }, [instance.id, instance.auto_accept_threshold]);

  const saveThreshold = async () => {
    const value = Number(threshold);
    if (!Number.isFinite(value) || value < 0 || value > 1) {
      setError("The threshold must be a number between 0 and 1.");
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await kbPatch(`/instances/${instance.id}`, { auto_accept_threshold: value });
      setNotice("Threshold saved.");
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const archive = async () => {
    setBusy(true);
    try {
      await kbPatch(`/instances/${instance.id}`, {
        status: instance.status === "archived" ? "active" : "archived",
      });
      setNotice(instance.status === "archived" ? "Instance restored." : "Instance archived.");
      await onChanged();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const destroy = async () => {
    setBusy(true);
    setError(null);
    try {
      await kbDelete(`/instances/${instance.id}?hard=true`);
      navigate("/kb", { replace: true });
    } catch (err: any) {
      setError(err.message);
      setBusy(false);
    }
  };

  return (
    <div>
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
          <h2 className="ds-card__title">Identity</h2>
          <p className="ds-card__description">
            The name is what the top-menu switcher shows. The slug is fixed at creation and names the
            database and the MCP service.
          </p>
        </div>
        <InstanceDetailsForm
          instance={instance}
          onSaved={async () => {
            setNotice("Details saved.");
            await onChanged();
          }}
          onCancel={() => undefined}
        />
      </section>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Retrieval &amp; review</h2>
          <p className="ds-card__description">
            Suggestions at or above the auto-accept threshold are applied without review and stay
            reversible in the queue. Lower it to automate more; raise it to review more.
          </p>
        </div>
        <div className="ds-field" style={{ maxWidth: "22rem" }}>
          <label htmlFor="kb-threshold">Auto-accept threshold (0–1)</label>
          <input
            id="kb-threshold"
            type="number"
            min={0}
            max={1}
            step={0.01}
            value={threshold}
            onChange={(e) => setThreshold(e.target.value)}
          />
          <span className="ds-field__hint">Default 0.90. Only card and update suggestions are auto-applied.</span>
        </div>
        <button type="button" className="ds-btn ds-btn--primary" onClick={saveThreshold} disabled={busy}>
          {busy ? "Saving…" : "Save threshold"}
        </button>
      </section>

      <section className="ds-card">
        <div className="ds-card__header">
          <h2 className="ds-card__title">Storage &amp; agents</h2>
          <p className="ds-card__description">
            This knowledge base owns a dedicated PostgreSQL database and a read-only MCP server.
            Agents connect to the URL below; it can read and cannot write.
          </p>
        </div>
        <dl style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(16rem, 1fr))", gap: "var(--space-3)", margin: 0 }}>
          <div>
            <dt className="ds-field__hint">Database</dt>
            <dd style={{ margin: 0 }}><code>{instance.database_name || "not provisioned"}</code></dd>
          </div>
          <div>
            <dt className="ds-field__hint">MCP endpoint</dt>
            <dd style={{ margin: 0 }}>
              {instance.mcp_url ? <code>{instance.mcp_url}</code> : <span className="ds-field__hint">not allocated</span>}
            </dd>
          </div>
          <div>
            <dt className="ds-field__hint">Ontology version</dt>
            <dd style={{ margin: 0 }}>v{instance.ontology_version}</dd>
          </div>
          <div>
            <dt className="ds-field__hint">Status</dt>
            <dd style={{ margin: 0 }}>{instance.status}</dd>
          </div>
        </dl>
      </section>

      <section className="ds-card" style={{ borderColor: "var(--color-danger)" }}>
        <div className="ds-card__header">
          <h2 className="ds-card__title">Lifecycle</h2>
          <p className="ds-card__description">
            Archiving is reversible and keeps every document, graph node and card. Deletion drops the
            instance database and stops its MCP server; it cannot be undone.
          </p>
        </div>
        <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap", marginBottom: "var(--space-4)" }}>
          <button type="button" className="ds-btn ds-btn--secondary" onClick={archive} disabled={busy}>
            {instance.status === "archived" ? "Restore instance" : "Archive instance"}
          </button>
        </div>

        <div className="ds-field" style={{ maxWidth: "28rem" }}>
          <label htmlFor="kb-confirm">
            Type <code>{instance.slug}</code> to enable deletion
          </label>
          <input id="kb-confirm" value={confirmSlug} onChange={(e) => setConfirmSlug(e.target.value)} />
        </div>
        <button
          type="button"
          className="ds-btn ds-btn--danger"
          disabled={busy || confirmSlug !== instance.slug}
          onClick={destroy}
        >
          <i className="fa-solid fa-trash-can" aria-hidden="true" /> Delete instance and its database
        </button>
      </section>
    </div>
  );
}
