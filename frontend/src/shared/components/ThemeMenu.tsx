import { Monitor, Moon, Sun, type LucideIcon } from "lucide-react";
import { useTranslation } from "react-i18next";

import {
  THEME_PREFERENCES,
  setThemePreference,
  useThemePreference,
  type ThemePreference,
} from "../theme";
import { ActionMenu } from "./ActionMenu";

const THEME_ICONS: Record<ThemePreference, LucideIcon> = {
  light: Sun,
  dark: Moon,
  system: Monitor,
};

/** The topbar's Light / Dark / System choice. */
export function ThemeMenu() {
  const { t } = useTranslation();
  const preference = useThemePreference();
  const TriggerIcon = THEME_ICONS[preference];
  const label = t("topbar.theme.label", {
    theme: t(`topbar.theme.${preference}`),
  });
  return (
    <div className="theme-menu">
      <ActionMenu
        items={THEME_PREFERENCES.map((choice) => {
          const Icon = THEME_ICONS[choice];
          return {
            key: choice,
            label: t(`topbar.theme.${choice}`),
            icon: <Icon size={16} aria-hidden="true" />,
            selected: choice === preference,
            onSelect: () => setThemePreference(choice),
          };
        })}
        label={label}
      >
        <TriggerIcon size={16} aria-hidden="true" />
      </ActionMenu>
    </div>
  );
}
