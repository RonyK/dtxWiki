import { Languages, Monitor, Moon, Sun, type LucideIcon } from "lucide-react";
import { useTranslation } from "react-i18next";

import { useMediaQuery } from "../hooks/useMediaQuery";
import { normalizeLocale, setLocale, type SupportedLocale } from "../i18n";
import {
  THEME_PREFERENCES,
  setThemePreference,
  useThemePreference,
  type ThemePreference,
} from "../theme";
import { ActionMenu, type ActionMenuItem } from "./ActionMenu";

const LOCALES: readonly SupportedLocale[] = ["en", "ko"];

const THEME_ICONS: Record<ThemePreference, LucideIcon> = {
  light: Sun,
  dark: Moon,
  system: Monitor,
};

// The phone topbar in styles/07-settings-policy.css starts at the same width.
const PHONE_QUERY = "(max-width: 480px)";

/**
 * The topbar's language and theme controls: a language toggle and a
 * Light / Dark / System menu, or on phones one menu that holds both, so the
 * bar keeps its room for search. The menu stays the same element at every
 * width, so turning a phone keeps focus on it.
 */
export function TopbarPreferences() {
  const { t, i18n } = useTranslation("shell");
  const phone = useMediaQuery(PHONE_QUERY);
  const preference = useThemePreference();
  const activeLocale = normalizeLocale(i18n.language);
  const ThemeIcon = THEME_ICONS[preference];
  const themeName = t(`topbar.theme.${preference}`);
  const themeGroup = t("topbar.preferences.theme");
  const themeItems = THEME_PREFERENCES.map((choice): ActionMenuItem => {
    const Icon = THEME_ICONS[choice];
    return {
      key: `theme-${choice}`,
      label: t(`topbar.theme.${choice}`),
      icon: <Icon size={16} aria-hidden="true" />,
      selected: choice === preference,
      onSelect: () => setThemePreference(choice),
      group: themeGroup,
    };
  });
  const languageItems = LOCALES.map((locale): ActionMenuItem => ({
    key: `language-${locale}`,
    label: t(`topbar.language.${locale}`),
    selected: locale === activeLocale,
    onSelect: () => setLocale(locale),
    group: t("topbar.preferences.language"),
  }));
  const nextLocale = activeLocale === "ko" ? "en" : "ko";
  const nextLocaleLabel = t(`topbar.language.${nextLocale}`);
  const languageToggleLabel = t("topbar.switchLanguage", { language: nextLocaleLabel });

  return (
    <>
      {phone ? null : (
        <button
          aria-label={languageToggleLabel}
          className="icon-button text-button language-toggle"
          onClick={() => setLocale(nextLocale)}
          title={languageToggleLabel}
          type="button"
        >
          <Languages size={16} aria-hidden="true" />
          <span>{nextLocaleLabel}</span>
        </button>
      )}
      <div className="preference-menu">
        <ActionMenu
          items={phone ? [...languageItems, ...themeItems] : themeItems}
          label={phone
            ? t("topbar.preferences.label", { language: t(`topbar.language.${activeLocale}`), theme: themeName })
            : t("topbar.theme.label", { theme: themeName })}
        >
          {phone ? <Languages size={16} aria-hidden="true" /> : null}
          <ThemeIcon size={16} aria-hidden="true" />
        </ActionMenu>
      </div>
    </>
  );
}
