import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { translate, type Language } from "./i18n";

export type Theme = "dark" | "light";

const THEME_KEY = "modelguard.theme";
const LANGUAGE_KEY = "modelguard.lang";

type PreferenceValue = {
  theme: Theme;
  lang: Language;
  setTheme: (theme: Theme) => void;
  toggleTheme: () => void;
  setLang: (lang: Language) => void;
  t: (key: string, vars?: Record<string, string | number>) => string;
};

const PreferenceContext = createContext<PreferenceValue | null>(null);

function readTheme(): Theme {
  if (typeof window === "undefined") return "dark";
  return window.localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark";
}

function readLanguage(): Language {
  if (typeof window === "undefined") return "en";
  const stored = window.localStorage.getItem(LANGUAGE_KEY);
  if (stored === "zh" || stored === "en") return stored;
  return window.navigator.language.toLowerCase().startsWith("zh") ? "zh" : "en";
}

export function PreferencesProvider({ children }: { children: ReactNode }) {
  const [theme, setThemeState] = useState<Theme>(readTheme);
  const [lang, setLangState] = useState<Language>(readLanguage);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    document
      .querySelector('meta[name="theme-color"]')
      ?.setAttribute("content", theme === "light" ? "#f4f6fb" : "#0a0e15");
    window.localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  useEffect(() => {
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    window.localStorage.setItem(LANGUAGE_KEY, lang);
  }, [lang]);

  const setTheme = useCallback((next: Theme) => setThemeState(next), []);
  const toggleTheme = useCallback(
    () => setThemeState((current) => (current === "dark" ? "light" : "dark")),
    [],
  );
  const setLang = useCallback((next: Language) => setLangState(next), []);
  const t = useCallback(
    (key: string, vars?: Record<string, string | number>) => translate(lang, key, vars),
    [lang],
  );

  const value = useMemo<PreferenceValue>(
    () => ({ theme, lang, setTheme, toggleTheme, setLang, t }),
    [theme, lang, setTheme, toggleTheme, setLang, t],
  );

  return <PreferenceContext.Provider value={value}>{children}</PreferenceContext.Provider>;
}

export function usePreferences(): PreferenceValue {
  const value = useContext(PreferenceContext);
  if (!value) throw new Error("usePreferences must be used inside PreferencesProvider");
  return value;
}
