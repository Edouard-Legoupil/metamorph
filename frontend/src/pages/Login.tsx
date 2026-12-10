import React, { useState } from "react";
import { useNavigate, useLocation } from "react-router-dom";
import { useSettings } from "../settings/AppSettings";

const API_BASE_URL = import.meta.env.VITE_API_URL ?? "";

export default function Login() {
  const { t } = useSettings();
  const [apiKey, setApiKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const from =
    (location.state as { from?: { pathname?: string } } | null)?.from?.pathname || "/kb";

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    const key = apiKey.trim();
    if (!key) {
      setError(t("login.required"));
      return;
    }
    setBusy(true);
    try {
      // The key is only stored after the backend confirms it.
      const res = await fetch(`${API_BASE_URL}/api/v1/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-API-Key": key },
        // The endpoint declares `api_key: str = Body(...)`: a raw JSON string.
        body: JSON.stringify(key),
      });
      if (res.status === 401) {
        // A Caddy basic_auth rejection carries WWW-Authenticate and never reaches
        // the API; that is the site password, not the API key.
        setError(
          res.headers.get("www-authenticate") !== null
            ? t("auth.edgeBody")
            : t("auth.invalidKey")
        );
        return;
      }
      if (!res.ok) {
        setError(`Login failed (${res.status}).`);
        return;
      }
      localStorage.setItem("API_KEY", key);
      navigate(from, { replace: true });
    } catch {
      setError(t("auth.backendUnreachable"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ maxWidth: "26rem", margin: "var(--space-7) auto 0" }}>
      <div className="ds-card">
        <h1 style={{ fontSize: "var(--text-h2)" }}>{t("login.title")}</h1>
        <p style={{ color: "var(--color-text-secondary)" }}>{t("login.subtitle")}</p>
        <form onSubmit={handleSubmit} noValidate>
          <div className="ds-field">
            <label htmlFor="api-key">{t("login.keyLabel")}</label>
            <input
              id="api-key"
              autoFocus
              type="password"
              autoComplete="current-password"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? "login-error" : undefined}
            />
            {error && (
              <span id="login-error" className="ds-field__error" role="alert">
                <i className="fa-solid fa-circle-exclamation" aria-hidden="true" /> {error}
              </span>
            )}
          </div>
          <button type="submit" className="ds-btn ds-btn--primary ds-btn--block ds-btn--lg" disabled={busy}>
            {busy ? (
              <>
                <i className="fa-solid fa-spinner fa-spin" aria-hidden="true" /> {t("login.checking")}
              </>
            ) : (
              t("login.submit")
            )}
          </button>
        </form>
      </div>
    </div>
  );
}
