import React, { useEffect, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { useSettings } from "../settings/AppSettings";
import { LanguageToggle, ThemeToggle } from "./AppSettingsControls";
import InstanceSwitcher from "./InstanceSwitcher";
import logoLight from "../assets/parciomie_logo.svg";
import logoWhite from "../assets/parciomie_logo_white.svg";

/**
 * Responsive application navbar.
 *
 * Desktop: horizontal links. Under `md` it collapses to a hamburger that opens
 * a full-width panel, so the shell stays usable at 360px with 44px touch
 * targets. The logo is used exactly as provided (never recoloured); the white
 * variant is swapped in only on the dark theme for contrast.
 */
export default function NavBar() {
  const loc = useLocation();
  const { t, theme } = useSettings();
  const [open, setOpen] = useState(false);
  const [hasKey, setHasKey] = useState(
    typeof window !== "undefined" && Boolean(localStorage.getItem("API_KEY"))
  );

  // Five entries, one per job. Everything else is reachable from inside them:
  // configuration from the workspace, platform functions from /admin. A flat list
  // of eleven links was itself the information-architecture problem.
  const items = [
    { to: "/kb", label: t("nav.knowledgeBases") },
    { to: "/cards", label: t("nav.cards") },
    { to: "/curate", label: t("nav.curate") },
    { to: "/search", label: t("nav.search") },
    // Observe sits next to Curate in the daily loop: the queue is what to do
    // next, the observation screen is what is going wrong. Both are per
    // knowledge base, so both get the instance switcher.
    { to: "/observe", label: t("nav.observe") },
    { to: "/admin", label: t("nav.admin") },
  ];

  // Close the mobile panel on navigation.
  useEffect(() => setOpen(false), [loc.pathname]);

  // Reflect auth changes without a reload (login/logout elsewhere).
  useEffect(() => {
    const sync = () => setHasKey(Boolean(localStorage.getItem("API_KEY")));
    window.addEventListener("storage", sync);
    const id = window.setInterval(sync, 1000);
    return () => {
      window.removeEventListener("storage", sync);
      window.clearInterval(id);
    };
  }, []);

  const logout = () => {
    localStorage.removeItem("API_KEY");
    setHasKey(false);
    window.location.assign("/login");
  };

  const isActive = (to: string) => loc.pathname === to || loc.pathname.startsWith(to + "/");

  // The switcher is a control for "which knowledge base am I looking at", so it
  // belongs only where one is implied. On the landing page (/kb) nothing is
  // selected yet — offering a selector there asks a question before the premise
  // exists — and /admin is platform-level, not per knowledge base.
  const showsInstanceContext =
    loc.pathname === "/curate" ||
    loc.pathname === "/cards" ||
    loc.pathname.startsWith("/cards/") ||
    loc.pathname === "/search" ||
    loc.pathname === "/observe" ||
    (loc.pathname.startsWith("/kb/") && loc.pathname !== "/kb/");

  return (
    <header className="ds-nav">
      <div className="ds-nav__bar">
        <Link to="/kb" className="ds-nav__brand" aria-label="Metamorph">
          <img
            src={theme === "dark" ? logoWhite : logoLight}
            alt="Parcimonie"
            className="ds-nav__logo"
          />
        </Link>

        <nav className="ds-nav__links" aria-label={t("nav.menu")}>
          {items.map((item) => (
            <Link
              key={item.to}
              to={item.to}
              className="ds-nav__link"
              aria-current={isActive(item.to) ? "page" : undefined}
            >
              {item.label}
            </Link>
          ))}
        </nav>

        <div className="ds-nav__actions">
          {showsInstanceContext && <InstanceSwitcher />}
          <div className="ds-nav__settings">
            <LanguageToggle />
            <ThemeToggle />
          </div>
          {hasKey ? (
            <button type="button" className="ds-btn ds-btn--ghost ds-btn--sm" onClick={logout}>
              <i className="fa-solid fa-arrow-right-from-bracket" aria-hidden="true" />
              <span className="ds-nav__hide-sm">{t("nav.logout")}</span>
            </button>
          ) : (
            <Link to="/login" className="ds-btn ds-btn--secondary ds-btn--sm">
              {t("nav.login")}
            </Link>
          )}
          <button
            type="button"
            className="ds-nav__toggle"
            aria-expanded={open}
            aria-controls="ds-nav-panel"
            aria-label={open ? t("nav.close") : t("nav.menu")}
            onClick={() => setOpen((v) => !v)}
          >
            <i className={`fa-solid ${open ? "fa-xmark" : "fa-bars"}`} aria-hidden="true" />
          </button>
        </div>
      </div>

      {open && (
        <nav id="ds-nav-panel" className="ds-nav__panel" aria-label={t("nav.menu")}>
          {items.map((item) => (
            <Link
              key={item.to}
              to={item.to}
              className="ds-nav__panel-link"
              aria-current={isActive(item.to) ? "page" : undefined}
            >
              {item.label}
            </Link>
          ))}
        </nav>
      )}
    </header>
  );
}
