import { useSyncExternalStore } from "react";

/**
 * The colour theme. The tokens live in styles/themes/light.css and
 * styles/themes/dark.css; this module only picks which one applies by setting
 * <html data-theme="light" | "dark">. The choice is kept in this browser, like
 * the UI language, and "system" (the default) follows the OS.
 */
export const THEME_PREFERENCES = ["light", "dark", "system"] as const;
export type ThemePreference = (typeof THEME_PREFERENCES)[number];
export type Theme = "light" | "dark";

const THEME_STORAGE_KEY = "dtxwiki.uiTheme";
const DARK_SCHEME_QUERY = "(prefers-color-scheme: dark)";

let preference: ThemePreference = "system";
let systemScheme: MediaQueryList | null = null;
const listeners = new Set<() => void>();

function isThemePreference(value: unknown): value is ThemePreference {
  return THEME_PREFERENCES.includes(value as ThemePreference);
}

function storedPreference(): ThemePreference {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
    return isThemePreference(stored) ? stored : "system";
  } catch {
    return "system";
  }
}

export function resolveTheme(choice: ThemePreference, systemIsDark: boolean): Theme {
  if (choice === "system") return systemIsDark ? "dark" : "light";
  return choice;
}

function applyTheme() {
  document.documentElement.dataset.theme = resolveTheme(preference, systemScheme?.matches ?? false);
}

/** Applies the saved theme. Call once, before the first render. */
export function initTheme() {
  preference = storedPreference();
  systemScheme?.removeEventListener("change", applyTheme);
  systemScheme = window.matchMedia?.(DARK_SCHEME_QUERY) ?? null;
  systemScheme?.addEventListener("change", applyTheme);
  applyTheme();
}

export function setThemePreference(next: ThemePreference) {
  preference = next;
  try {
    if (next === "system") window.localStorage.removeItem(THEME_STORAGE_KEY);
    else window.localStorage.setItem(THEME_STORAGE_KEY, next);
  } catch {
    // Storage may be unavailable (private mode); the choice still applies now.
  }
  applyTheme();
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useThemePreference(): ThemePreference {
  return useSyncExternalStore(subscribe, () => preference);
}
