import React, { useEffect, useState } from "react";
import { kbPatch } from "./kbApi";
import type { KBInstance } from "./WorkspacePage";

/**
 * Edit an instance's name and description.
 *
 * Shared by the instance list and the workspace header so the two cannot drift.
 * The slug is shown but not editable: it names the database and the MCP unit,
 * and renaming it would orphan both.
 */
export default function InstanceDetailsForm({
  instance,
  onSaved,
  onCancel,
  compact = false,
}: {
  instance: Pick<KBInstance, "id" | "name" | "slug" | "description">;
  onSaved: () => Promise<void> | void;
  onCancel: () => void;
  compact?: boolean;
}) {
  const [name, setName] = useState(instance.name);
  const [description, setDescription] = useState(instance.description ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setName(instance.name);
    setDescription(instance.description ?? "");
  }, [instance.id, instance.name, instance.description]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!name.trim()) {
      setError("A knowledge base needs a name.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await kbPatch(`/instances/${instance.id}`, {
        name: name.trim(),
        // Empty string is a real value here: it clears the description.
        description,
      });
      await onSaved();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} aria-label="Edit knowledge base details">
      {error && (
        <div className="ds-alert ds-alert--danger" role="alert" style={{ marginBottom: "var(--space-2)" }}>
          <i className="fa-solid fa-triangle-exclamation" aria-hidden="true" />
          <p className="ds-alert__body">{error}</p>
        </div>
      )}
      <div className="ds-field">
        <label htmlFor={`kb-name-${instance.id}`}>Name</label>
        <input
          id={`kb-name-${instance.id}`}
          value={name}
          onChange={(event) => setName(event.target.value)}
          required
          autoFocus={!compact}
        />
      </div>
      <div className="ds-field">
        <label htmlFor={`kb-desc-${instance.id}`}>
          Description <span className="ds-field__hint">shown under the name everywhere; leave empty to remove it</span>
        </label>
        <textarea
          id={`kb-desc-${instance.id}`}
          rows={compact ? 2 : 3}
          value={description}
          onChange={(event) => setDescription(event.target.value)}
        />
      </div>
      <p className="ds-field__hint" style={{ marginTop: 0 }}>
        Slug <code>{instance.slug}</code> is fixed: it names the database and the MCP service.
      </p>
      <div style={{ display: "flex", gap: "var(--space-2)", flexWrap: "wrap" }}>
        <button type="submit" className="ds-btn ds-btn--primary ds-btn--sm" disabled={busy}>
          {busy ? "Saving…" : "Save details"}
        </button>
        <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
      </div>
    </form>
  );
}
