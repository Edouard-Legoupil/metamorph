import React, { useEffect, useState } from "react";
import NavBar from "./components/NavBar";
import { BrowserRouter as Router, Routes, Route, Navigate, useLocation } from "react-router-dom";
import { AppSettingsProvider, useSettings } from "./settings/AppSettings";
import { FeedbackProvider } from "./components/Feedback";
import Login from "./pages/Login";
import About from "./pages/About";
import SearchPage from "./pages/SearchPage";
import CurateRedirect from "./pages/CurateRedirect";
import ObservePage from "./pages/kb/ObservePage";
import AdminHome from "./pages/admin/AdminHome";
import SystemPage from "./pages/admin/SystemPage";
import SettingsPage from "./pages/admin/SettingsPage";
import KnowledgeCards from "./pages/KnowledgeCards";
import KnowledgeCardDetail from "./pages/KnowledgeCardDetail";
import KBInstancesPage from "./pages/kb/InstancesPage";
import KBWorkspacePage from "./pages/kb/WorkspacePage";

const API_BASE_URL = import.meta.env.VITE_API_URL ?? "";

/**
 * Gate protected routes on a key the backend actually accepts.
 *
 * Checking only that a key exists in localStorage is not enough: a stale key
 * (saved before the key was rotated, or left by the old demo login) passes the
 * presence check and then every page's own fetch returns 401, which looked like
 * a broken page rather than a logged-out session. This verifies the key against
 * /api/v1/auth/verify on mount and clears it + redirects on rejection.
 */
function RequireAuth({ children }: { children: React.ReactNode }) {
  const { t } = useSettings();
  const apiKey = typeof window !== "undefined" ? localStorage.getItem("API_KEY") : null;
  const location = useLocation();
  // 'unknown' until the backend answers, so we never render a protected page
  // with a key we have not confirmed.
  const [status, setStatus] = useState<"unknown" | "ok" | "bad" | "edge">(apiKey ? "unknown" : "bad");

  useEffect(() => {
    if (!apiKey) {
      setStatus("bad");
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`${API_BASE_URL}/api/v1/auth/verify`, {
          headers: { "X-API-Key": apiKey },
        });
        if (cancelled) return;
        if (res.ok) {
          setStatus("ok");
        } else if (res.status === 401) {
          // Two different 401s reach the browser. The edge proxy (Caddy
          // basic_auth) answers with a WWW-Authenticate header; the API answers
          // with JSON and no such header. Only the API's 401 means the stored
          // key is bad -- wiping the key on an edge rejection would log the user
          // out over a problem the key cannot fix.
          const edgeRejection = res.headers.get("www-authenticate") !== null;
          if (edgeRejection) {
            setStatus("edge");
          } else {
            localStorage.removeItem("API_KEY");
            setStatus("bad");
          }
        } else {
          // Backend unreachable or erroring: don't purge a possibly-valid key.
          setStatus("ok");
        }
      } catch {
        if (!cancelled) setStatus("ok");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [apiKey]);

  if (status === "bad") {
    return <Navigate to="/login" state={{ from: location }} replace />;
  }
  if (status === "edge") {
    return (
      <div className="ds-container">
        <div className="ds-card" style={{ maxWidth: "36rem", margin: "var(--space-7) auto" }}>
          <h2>{t("auth.edgeTitle")}</h2>
          <p>{t("auth.edgeBody")}</p>
          <button type="button" className="ds-btn ds-btn--primary" onClick={() => window.location.reload()}>
            <i className="fa-solid fa-rotate-right" aria-hidden="true" />
            {t("common.reload")}
          </button>
        </div>
      </div>
    );
  }
  if (status === "unknown") {
    return (
      <div className="ds-container" role="status" aria-live="polite" style={{ padding: "var(--space-6) 0", color: "var(--color-text-secondary)" }}>
        {t("auth.checking")}
      </div>
    );
  }
  return <>{children}</>;
}

function Shell() {
  return (
    <Router>
      <NavBar />
      <main className="ds-container" style={{ paddingTop: "var(--space-5)", paddingBottom: "var(--space-7)" }}>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="/" element={<Navigate to="/kb" replace />} />

          {/* Configure + manage: one knowledge base at a time. */}
          <Route path="/kb" element={<RequireAuth><KBInstancesPage /></RequireAuth>} />
          <Route path="/kb/:instanceId" element={<RequireAuth><KBWorkspacePage /></RequireAuth>} />

          {/* Consult. */}
          <Route path="/cards" element={<RequireAuth><KnowledgeCards /></RequireAuth>} />
          <Route path="/cards/:cardId" element={<RequireAuth><KnowledgeCardDetail /></RequireAuth>} />
          <Route path="/search" element={<RequireAuth><SearchPage /></RequireAuth>} />

          {/* Curate: the review queue of the active instance. */}
          <Route path="/curate" element={<RequireAuth><CurateRedirect /></RequireAuth>} />
          <Route path="/observe" element={<RequireAuth><ObservePage /></RequireAuth>} />

          {/* Administer. */}
          <Route path="/admin" element={<RequireAuth><AdminHome /></RequireAuth>} />
          <Route path="/admin/settings" element={<RequireAuth><SettingsPage /></RequireAuth>} />
          <Route path="/admin/system" element={<RequireAuth><SystemPage /></RequireAuth>} />
          <Route path="/about" element={<RequireAuth><About /></RequireAuth>} />
          <Route path="/settings" element={<Navigate to="/admin/settings" replace />} />
          <Route path="/wiki" element={<Navigate to="/cards" replace />} />
          <Route path="/wiki/:topicId" element={<Navigate to="/cards" replace />} />

          <Route path="*" element={<Navigate to="/kb" replace />} />
        </Routes>
      </main>
    </Router>
  );
}

export default function App() {
  return (
    <AppSettingsProvider>
      <FeedbackProvider>
        <Shell />
      </FeedbackProvider>
    </AppSettingsProvider>
  );
}
