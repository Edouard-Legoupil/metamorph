import React from "react";
import { useSettings } from "../settings/AppSettings";

/**
 * Theme and language switchers. Kept small and neutral so they can sit in the
 * navbar at every breakpoint. Both are real controls with visible labels and
 * accessible state, not icon-only toggles with no text alternative.
 */
export function ThemeToggle() {
  const { theme, setTheme, t } = useSettings();
  const next = theme === "light" ? "dark" : "light";
  return (
    <button
      type="button"
      className="ds-btn ds-btn--ghost ds-btn--sm"
      onClick={() => setTheme(next)}
      aria-label={`${t("theme.label")}: ${theme === "light" ? t("theme.light") : t("theme.dark")}`}
      title={`${t("theme.label")}: ${theme === "light" ? t("theme.light") : t("theme.dark")}`}
    >
      <i className={`fa-solid ${theme === "light" ? "fa-moon" : "fa-sun"}`} aria-hidden="true" />
      <span className="ds-theme-toggle__label">
        {theme === "light" ? t("theme.dark") : t("theme.light")}
      </span>
    </button>
  );
}

export function LanguageToggle() {
  const { lang, setLang, t } = useSettings();
  return (
    <div className="ds-lang" role="group" aria-label={t("lang.label")}>
      <button
        type="button"
        className="ds-lang__btn"
        aria-pressed={lang === "fr"}
        onClick={() => setLang("fr")}
        lang="fr"
      >
        FR
      </button>
      <button
        type="button"
        className="ds-lang__btn"
        aria-pressed={lang === "en"}
        onClick={() => setLang("en")}
        lang="en"
      >
        EN
      </button>
    </div>
  );
}
