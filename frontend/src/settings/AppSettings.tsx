import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";

/**
 * App-wide presentation settings: colour theme and interface language.
 *
 * Both are user preferences persisted locally and reflected on <html> as
 * `data-theme` and `lang`, so the initial paint and the tokens in
 * styles/tokens.css agree. Light is the default (spec §9); French/English is a
 * light switcher, with dates formatted by the selected locale.
 */

export type Theme = "light" | "dark";
export type Lang = "en" | "fr";

const THEME_KEY = "metamorph_theme";
const LANG_KEY = "metamorph_lang";

type Dict = Record<string, string>;

const EN: Dict = {
  "nav.knowledgeBases": "Knowledge bases",
  "nav.cards": "Cards",
  "nav.curate": "Curate",
  "nav.search": "Search",
  "nav.observe": "Observe",
  "nav.admin": "Admin",
  "nav.wiki": "Wiki",
  "nav.websites": "Websites",
  "nav.users": "Users",
  "nav.teams": "Teams",
  "nav.topics": "Topics",
  "nav.scraping": "Scraping",
  "nav.ingestion": "Ingestion",
  "nav.settings": "Settings",
  "nav.about": "About",
  "nav.menu": "Menu",
  "nav.close": "Close menu",
  "nav.login": "Log in",
  "nav.logout": "Log out",
  "common.save": "Save",
  "common.cancel": "Cancel",
  "common.delete": "Delete",
  "common.edit": "Edit",
  "common.create": "Create",
  "common.reload": "Reload",
  "common.loading": "Loading…",
  "common.empty": "Nothing here yet.",
  "common.retry": "Retry",
  "theme.label": "Theme",
  "theme.light": "Light",
  "theme.dark": "Dark",
  "lang.label": "Language",
  "auth.checking": "Checking session…",
  "auth.edgeTitle": "Site password required",
  "auth.edgeBody":
    "This site is protected by an operator password. The last request was rejected before it reached the application. Reloading will prompt for it again.",
  "auth.invalidKey": "Invalid API key.",
  "auth.backendUnreachable": "Cannot reach the backend. Is it running?",
  "login.title": "Log in",
  "login.subtitle": "Enter your API key to continue.",
  "login.keyLabel": "API key",
  "login.submit": "Log in",
  "login.checking": "Checking…",
  "login.required": "Enter your API key.",
};

const FR: Dict = {
  "nav.knowledgeBases": "Bases de connaissance",
  "nav.cards": "Fiches",
  "nav.curate": "Curation",
  "nav.search": "Recherche",
  "nav.observe": "Observation",
  "nav.admin": "Administration",
  "nav.wiki": "Wiki",
  "nav.websites": "Sites web",
  "nav.users": "Utilisateurs",
  "nav.teams": "Équipes",
  "nav.topics": "Sujets",
  "nav.scraping": "Collecte",
  "nav.ingestion": "Ingestion",
  "nav.settings": "Paramètres",
  "nav.about": "À propos",
  "nav.menu": "Menu",
  "nav.close": "Fermer le menu",
  "nav.login": "Se connecter",
  "nav.logout": "Se déconnecter",
  "common.save": "Enregistrer",
  "common.cancel": "Annuler",
  "common.delete": "Supprimer",
  "common.edit": "Modifier",
  "common.create": "Créer",
  "common.reload": "Recharger",
  "common.loading": "Chargement…",
  "common.empty": "Rien pour le moment.",
  "common.retry": "Réessayer",
  "theme.label": "Thème",
  "theme.light": "Clair",
  "theme.dark": "Sombre",
  "lang.label": "Langue",
  "auth.checking": "Vérification de la session…",
  "auth.edgeTitle": "Mot de passe du site requis",
  "auth.edgeBody":
    "Ce site est protégé par un mot de passe opérateur. La dernière requête a été rejetée avant d'atteindre l'application. Rechargez la page pour le saisir à nouveau.",
  "auth.invalidKey": "Clé d'API invalide.",
  "auth.backendUnreachable": "Serveur inaccessible. Est-il démarré ?",
  "login.title": "Connexion",
  "login.subtitle": "Saisissez votre clé d'API pour continuer.",
  "login.keyLabel": "Clé d'API",
  "login.submit": "Se connecter",
  "login.checking": "Vérification…",
  "login.required": "Saisissez votre clé d'API.",
};

const DICTS: Record<Lang, Dict> = { en: EN, fr: FR };

interface SettingsValue {
  theme: Theme;
  setTheme: (t: Theme) => void;
  lang: Lang;
  setLang: (l: Lang) => void;
  t: (key: string) => string;
  formatDate: (value: string | number | Date | null | undefined) => string;
}

const SettingsContext = createContext<SettingsValue | null>(null);

function readTheme(): Theme {
  if (typeof window === "undefined") return "light";
  const stored = localStorage.getItem(THEME_KEY);
  // Default is light (spec §9), regardless of OS preference.
  return stored === "dark" ? "dark" : "light";
}

function readLang(): Lang {
  if (typeof window === "undefined") return "en";
  const stored = localStorage.getItem(LANG_KEY);
  if (stored === "fr" || stored === "en") return stored;
  return navigator.language?.toLowerCase().startsWith("fr") ? "fr" : "en";
}

export function AppSettingsProvider({ children }: { children: React.ReactNode }) {
  const [theme, setThemeState] = useState<Theme>(readTheme);
  const [lang, setLangState] = useState<Lang>(readLang);

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  useEffect(() => {
    document.documentElement.setAttribute("lang", lang);
    localStorage.setItem(LANG_KEY, lang);
  }, [lang]);

  const setTheme = useCallback((next: Theme) => setThemeState(next), []);
  const setLang = useCallback((next: Lang) => setLangState(next), []);
  const t = useCallback((key: string) => DICTS[lang][key] ?? DICTS.en[key] ?? key, [lang]);
  const formatDate = useCallback(
    (value: string | number | Date | null | undefined) => {
      if (value === null || value === undefined || value === "") return "—";
      const d = value instanceof Date ? value : new Date(value);
      if (Number.isNaN(d.getTime())) return "—";
      return new Intl.DateTimeFormat(lang === "fr" ? "fr-FR" : "en-GB", {
        dateStyle: "medium",
      }).format(d);
    },
    [lang]
  );

  const value = useMemo<SettingsValue>(
    () => ({ theme, setTheme, lang, setLang, t, formatDate }),
    [theme, setTheme, lang, setLang, t, formatDate]
  );

  return <SettingsContext.Provider value={value}>{children}</SettingsContext.Provider>;
}

export function useSettings(): SettingsValue {
  const ctx = useContext(SettingsContext);
  if (!ctx) throw new Error("useSettings must be used within AppSettingsProvider");
  return ctx;
}
