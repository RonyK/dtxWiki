import { ChevronDown, Info, Plus, Trash2, Upload } from "lucide-react";
import { type ReactNode, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";

import { ApiError, apiErrorMessage } from "../../shared/api/client";
import {
  type AdminPlugin,
  type AdminPlugins,
  type DiagramTheme,
  installPlugin,
  listAdminPlugins,
  listWorkspacePlugins,
  removePlugin,
  updatePlugin,
  updateWorkspacePlugin,
  type WorkspacePlugin,
} from "../../shared/api/plugins";
import { ActionMenu, type ActionMenuItem } from "../../shared/components/ActionMenu";
import { ConfirmDialog } from "../../shared/components/ConfirmDialog";
import { StatusBanner } from "../../shared/components/StatusBanner";
import { StatusPill } from "../../shared/components/StatusPill";
import { Switch } from "../../shared/components/Switch";
import { IdentityVerificationPanel } from "../auth/IdentityVerificationPanel";
import { DiagramRenderersContext } from "../pages/diagrams/registry";
import { SettingsLoadingRow } from "./SettingsPaneParts";

const PACKAGE_ERRORS = [
  "plugin_package_invalid", "plugin_theme_other_target", "plugin_theme_target_missing",
];

/** Which plugins draw this workspace's diagrams, and in which theme; its owner decides. */
export function WorkspacePluginsSection({ labelledBy, workspaceId }: {
  labelledBy: string;
  workspaceId: string;
}) {
  const { t } = useTranslation("settings");
  const load = useCallback(() => listWorkspacePlugins(workspaceId), [workspaceId]);
  const { busy, data: plugins, error, run } = usePlugins(load);

  return (
    <section aria-labelledby={labelledBy} className="feature-section plugin-settings">
      {error}
      {plugins ? (
        <>
          <p className="plugin-count">
            {t("plugins.workspaceCount", {
              on: plugins.filter((plugin) => plugin.enabled).length,
              plugins: plugins.length,
            })}
          </p>
          <PluginTable
            columns={["name", "languages", "theme", "use"]}
            variant="workspace"
          >
            {plugins.map((plugin) => (
              <li className="plugin-row" key={plugin.id}>
                <strong className="plugin-name">{plugin.name}</strong>
                <Languages names={plugin.languages} />
                {plugin.takes_themes ? <ThemeMenu
                  choices={workspaceThemes(t, plugin)}
                  disabled={busy}
                  label={(theme) => t("plugins.themeFor", { name: plugin.name, theme })}
                  onChoose={(theme_id) =>
                    void run(() => updateWorkspacePlugin(workspaceId, plugin.id, { theme_id }))}
                  value={plugin.theme_id}
                /> : <span className="plugin-no-themes">{t("plugins.takesNoThemes")}</span>}
                <div className="plugin-use">
                  {plugin.always_on ? (
                    <StatusPill compact label={t("plugins.alwaysOn")} status="always_on" tone="ok" />
                  ) : (
                    <Switch
                      checked={plugin.enabled}
                      disabled={busy}
                      label={t("plugins.useHere", { name: plugin.name })}
                      onChange={(enabled) =>
                        void run(() => updateWorkspacePlugin(workspaceId, plugin.id, { enabled }))}
                    >
                      {t(plugin.enabled ? "plugins.on" : "plugins.off")}
                    </Switch>
                  )}
                </div>
              </li>
            ))}
          </PluginTable>
          {plugins.some((plugin) => plugin.takes_themes)
            && !plugins.some((plugin) => plugin.themes.length)
            ? <p className="field-hint">{t("plugins.noThemesHint")}</p> : null}
        </>
      ) : !error ? <SettingsLoadingRow>{t("plugins.loading")}</SettingsLoadingRow> : null}
    </section>
  );
}

function workspaceThemes(t: TFunction<"settings">, plugin: WorkspacePlugin): ThemeChoice[] {
  const server = plugin.themes.find((theme) => theme.id === plugin.server_theme_id) ?? null;
  return [
    {
      id: null,
      name: t("plugins.serverDefaultIs", { name: server?.name ?? t("plugins.originalColours") }),
      theme: server,
    },
    originalColours(t, "default"),
    ...plugin.themes.map(themeChoice),
  ];
}

/** Installs plugins and their themes for every workspace of this server. */
export function ServerPluginsSection({ labelledBy }: { labelledBy: string }) {
  const { t } = useTranslation("settings");
  const { busy, data, error, retry, run } = usePlugins<AdminPlugins>(listAdminPlugins);
  const [removing, setRemoving] = useState<Removal | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  // The plugin whose "add themes" opened the file dialog; null installs a plugin.
  const themeFor = useRef<string | null>(null);
  const plugins = data?.plugins.filter((item) => item.languages.length) ?? [];
  const themePackages = data?.plugins.filter((item) => !item.languages.length) ?? [];

  function chooseFile(pluginId: string | null) {
    themeFor.current = pluginId;
    fileRef.current?.click();
  }

  return (
    <section aria-labelledby={labelledBy} className="feature-section plugin-settings">
      <p className="field-hint">{t("plugins.trustHint")}</p>
      <input
        accept=".zip"
        aria-label={t("plugins.install")}
        hidden
        onChange={(event) => {
          const file = event.target.files?.[0];
          const target = themeFor.current;
          // The same file can be chosen again after it was fixed.
          event.target.value = "";
          if (file) void run(() => installPlugin(file, target));
        }}
        ref={fileRef}
        tabIndex={-1}
        type="file"
      />
      <div className="plugin-toolbar">
        <p className="plugin-count">
          {data ? t("plugins.serverCount", {
            plugins: plugins.length,
            themes: themePackages.flatMap((item) => item.themes).length,
          }) : null}
        </p>
        <button
          className="icon-button primary"
          disabled={busy || !data}
          onClick={() => chooseFile(null)}
          type="button"
        >
          <Upload aria-hidden="true" size={16} />
          {t("plugins.install")}
        </button>
      </div>
      {error}
      {retry ? (
        <IdentityVerificationPanel
          onVerified={() => void retry()}
          returnTo={`${window.location.pathname}${window.location.search}`}
          scope="admin"
        />
      ) : null}
      {data ? (
        <>
          <PluginTable
            columns={["name", "languages", "version", "alwaysOn"]}
            variant="server"
          >
            {plugins.map((plugin) => (
              <ServerPluginRow
                busy={busy}
                key={plugin.id}
                onAddThemes={() => chooseFile(plugin.id)}
                onChange={(change) => void run(() => updatePlugin(plugin.id, change))}
                onRemove={setRemoving}
                plugin={plugin}
                themePackages={themePackages.filter((item) => item.theme_for === plugin.id)}
              />
            ))}
          </PluginTable>
          {data.server_plugins.length > 0 ? (
            <div>
              <h2>{t("plugins.python.title")}</h2>
              <p className="field-hint">{t("plugins.python.hint")}</p>
              <PluginTable columns={["name", "version"]} variant="python">
                {data.server_plugins.map((plugin) => (
                  <li className="plugin-row" key={plugin.name}>
                    <strong className="plugin-name">{plugin.name}</strong>
                    <span className="plugin-version">{plugin.version}</span>
                  </li>
                ))}
              </PluginTable>
            </div>
          ) : null}
        </>
      ) : !error ? <SettingsLoadingRow>{t("plugins.loading")}</SettingsLoadingRow> : null}
      {removing ? (
        <RemoveDialog
          onCancel={() => setRemoving(null)}
          onConfirm={() => {
            setRemoving(null);
            void run(() => removePlugin(removing.from.id, removing.theme?.id ?? null));
          }}
          removing={removing}
          themes={(data?.plugins ?? [])
            .filter((item) => [item.id, item.theme_for].includes(removing.from.id))
            .flatMap((item) => item.themes)}
        />
      ) : null}
    </section>
  );
}

/** A plugin and, below it, the theme workspaces start with and the added ones. */
function ServerPluginRow({
  busy, onAddThemes, onChange, onRemove, plugin, themePackages,
}: {
  busy: boolean;
  onAddThemes: () => void;
  onChange: (change: Parameters<typeof updatePlugin>[1]) => void;
  onRemove: (removal: Removal) => void;
  plugin: AdminPlugin;
  themePackages: AdminPlugin[];
}) {
  const { t } = useTranslation("settings");
  const [details, setDetails] = useState(false);
  const themes = [plugin, ...themePackages].flatMap((item) => item.themes);
  const defaultId = `plugin-default-theme-${plugin.id}`;

  return (
    <li className="plugin-row">
      <div className="plugin-name">
        <strong>{plugin.name}</strong>
        <span>{plugin.built_in ? t("plugins.builtIn") : plugin.author}</span>
      </div>
      <Languages names={plugin.languages} />
      <span className="plugin-version">{plugin.version}</span>
      <div className="plugin-use">
        <Switch
          checked={plugin.always_on}
          disabled={busy}
          label={t("plugins.alwaysOnFor", { name: plugin.name })}
          onChange={(always_on) => onChange({ always_on })}
        >
          <span className="plugin-switch-label">{t("plugins.alwaysOn")}</span>
        </Switch>
      </div>
      <ActionMenu
        disabled={busy}
        items={[
          {
            icon: <Info aria-hidden="true" size={16} />,
            key: "details",
            label: t(details ? "plugins.hideDetails" : "plugins.showDetails"),
            onSelect: () => setDetails(!details),
          },
          ...(plugin.built_in ? [] : [removeItem(t("plugins.remove"), () => onRemove({ from: plugin, theme: null }))]),
        ]}
        label={t("plugins.actionsFor", { name: plugin.name })}
      />
      {details ? (
        <dl className="plugin-details">
          <div><dt>ID</dt><dd>{plugin.id}</dd></div>
          {plugin.author ? <div><dt>{t("plugins.author")}</dt><dd>{plugin.author}</dd></div> : null}
          {plugin.license ? <div><dt>{t("plugins.license")}</dt><dd>{plugin.license}</dd></div> : null}
        </dl>
      ) : null}
      {plugin.takes_themes ? <div aria-label={t("plugins.themesOf", { name: plugin.name })} className="plugin-themes" role="group">
        <div className="plugin-default-theme">
          <strong>{t("plugins.serverTheme")}</strong>
          <ThemeMenu
            choices={[originalColours(t), ...themes.map(themeChoice)]}
            describedBy={defaultId}
            disabled={busy}
            label={(theme) => t("plugins.serverThemeFor", { name: plugin.name, theme })}
            onChoose={(theme_id) => onChange({ theme_id })}
            value={plugin.theme_id}
          />
          <p id={defaultId}>{t("plugins.serverThemeHint")}</p>
        </div>
        <div className="plugin-added-themes">
          <strong>{t("plugins.addedThemes")}</strong>
          <button
            aria-label={t("plugins.addThemesTo", { name: plugin.name })}
            className="icon-button"
            disabled={busy}
            onClick={onAddThemes}
            type="button"
          >
            <Plus aria-hidden="true" size={15} />
            {t("plugins.addThemes")}
          </button>
          {themePackages.length ? (
            <ul>
              {themePackages.flatMap((from) => from.themes.map((theme) => (
                <li className="plugin-theme-row" key={theme.id}>
                  <ThemeSwatch theme={theme} />
                  <span className="plugin-theme-name">{theme.name}</span>
                  <span className="plugin-theme-source">
                    {[from.author || from.name, from.version, from.license].filter(Boolean).join(" · ")}
                  </span>
                  <button
                    aria-label={t("plugins.removeNamed", { name: theme.name })}
                    className="icon-button"
                    disabled={busy}
                    onClick={() => onRemove({ from, theme })}
                    title={t("plugins.remove")}
                    type="button"
                  >
                    <Trash2 aria-hidden="true" size={16} />
                  </button>
                </li>
              )))}
            </ul>
          ) : <p>{t("plugins.noAddedThemes")}</p>}
        </div>
      </div> : <p className="plugin-no-themes">{t("plugins.takesNoThemes")}</p>}
    </li>
  );
}

/** A plugin with its themes, or one added theme of the package it came in. */
type Removal = { from: AdminPlugin; theme: DiagramTheme | null };

function RemoveDialog({ onCancel, onConfirm, removing: { from, theme }, themes }: {
  onCancel: () => void;
  onConfirm: () => void;
  removing: Removal;
  /** What goes with a plugin. */
  themes: DiagramTheme[];
}) {
  const { t } = useTranslation("settings");
  const names = themes.map((item) => item.name).join(", ");
  return (
    <ConfirmDialog
      confirmLabel={t("plugins.remove")}
      labelledBy="plugin-remove-title"
      onCancel={onCancel}
      onConfirm={onConfirm}
      title={theme
        ? t("plugins.removeThemeTitle", { name: theme.name })
        : t("plugins.removeTitle", { name: from.name })}
      tone="danger"
    >
      <p>{t(theme ? "plugins.removeThemeHint" : "plugins.removeHint")}</p>
      {!theme && names ? <p>{t("plugins.removeWithThemes", { names })}</p> : null}
    </ConfirmDialog>
  );
}

type ThemeChoice = { id: string | null; name: string; theme: DiagramTheme | null };

function themeChoice(theme: DiagramTheme): ThemeChoice {
  return { id: theme.id, name: theme.name, theme };
}

/** What a plugin draws in when no theme is used; a workspace calls it "default". */
function originalColours(t: TFunction<"settings">, id: string | null = null): ThemeChoice {
  return { id, name: t("plugins.originalColours"), theme: null };
}

function ThemeMenu({ choices, describedBy, disabled, label, onChoose, value }: {
  choices: ThemeChoice[];
  describedBy?: string;
  disabled: boolean;
  label: (chosen: string) => string;
  onChoose: (themeId: string | null) => void;
  value: string | null;
}) {
  const chosen = choices.find((choice) => choice.id === value) ?? choices[0];
  return (
    <div aria-describedby={describedBy} className="plugin-theme-menu" role="group">
      <ActionMenu
        disabled={disabled}
        items={choices.map((choice) => ({
          icon: <ThemeSwatch theme={choice.theme} />,
          key: choice.id ?? "",
          label: choice.name,
          onSelect: () => onChoose(choice.id),
          selected: choice === chosen,
        }))}
        label={label(chosen.name)}
      >
        <ThemeSwatch theme={chosen.theme} />
        <span className="plugin-theme-name">{chosen.name}</span>
        <ChevronDown aria-hidden="true" size={16} />
      </ActionMenu>
    </div>
  );
}

/** A few of a theme's colours; crossed out for the original colours. */
function ThemeSwatch({ theme }: { theme: DiagramTheme | null }) {
  const colours = theme?.colours;
  return (
    <span aria-hidden="true" className={colours ? "plugin-swatch" : "plugin-swatch is-none"}>
      {colours ? [colours.surface, colours.node, ...colours.series.slice(0, 3)].map((colour, index) => (
        <i key={index} style={{ background: colour }} />
      )) : null}
    </span>
  );
}

function PluginTable({ children, columns, variant }: {
  children: ReactNode;
  columns: string[];
  variant: "python" | "server" | "workspace";
}) {
  const { t } = useTranslation("settings");
  return (
    <div className={`plugin-table plugin-table--${variant}`}>
      <div aria-hidden="true" className="plugin-table-head">
        {columns.map((column) => <span key={column}>{t(`plugins.columns.${column}`)}</span>)}
      </div>
      <ul>{children}</ul>
    </div>
  );
}

function Languages({ names }: { names: string[] }) {
  return (
    <span className="plugin-languages">
      {names.map((name) => <code key={name}>{name}</code>)}
    </span>
  );
}

function removeItem(label: string, onSelect: () => void): ActionMenuItem {
  return {
    icon: <Trash2 aria-hidden="true" size={16} />, key: "remove", label, onSelect, tone: "danger",
  };
}

/**
 * The list and the changes to it: each change answers with the new list. One
 * that needs the administrator verified again is offered as `retry`.
 */
function usePlugins<T>(load: () => Promise<T>) {
  const { t } = useTranslation("settings");
  const { reload: reloadDiagrams } = useContext(DiagramRenderersContext);
  const [data, setData] = useState<T | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<unknown>(null);
  const [retry, setRetry] = useState<(() => Promise<void>) | null>(null);
  const focused = useRef<Element | null>(null);

  useEffect(() => {
    // The control that saved was disabled meanwhile, which drops its focus.
    if (!busy && document.activeElement === document.body && focused.current instanceof HTMLElement) {
      focused.current.focus({ preventScroll: true });
    }
  }, [busy]);

  useEffect(() => {
    let active = true;
    setData(null);
    setFailure(null);
    load().then(
      (loaded) => active && setData(loaded),
      (caught: unknown) => active && setFailure(caught),
    );
    return () => { active = false; };
  }, [attempt, load]);

  async function run(change: () => Promise<T>) {
    focused.current = document.activeElement;
    setBusy(true);
    setFailure(null);
    setRetry(null);
    try {
      setData(await change());
      // Diagrams on this tab's other pages follow without a page reload.
      reloadDiagrams(true);
    } catch (caught) {
      if (errorCode(caught) === "recent_reauthentication_required") {
        setRetry(() => () => run(change));
      } else {
        setFailure(caught);
        if (GONE_ERRORS.includes(errorCode(caught) ?? "")) {
          // Another administrator removed it; the list on screen is old.
          await load().then(setData, () => undefined);
          reloadDiagrams(true);
        }
      }
    } finally {
      setBusy(false);
    }
  }

  let error: ReactNode = null;
  if (failure !== null) {
    // What is wrong with a package is for its author, in the server's words.
    const detail = failure instanceof ApiError && PACKAGE_ERRORS.includes(errorCode(failure) ?? "")
      ? ` (${failure.body.message})` : "";
    error = (
      <StatusBanner
        action={data ? undefined : (
          <button
            className="text-button"
            onClick={() => setAttempt((count) => count + 1)}
            type="button"
          >
            {t("shell:actions.retry")}
          </button>
        )}
        tone="warning"
      >
        {apiErrorMessage(failure, t(data ? "plugins.saveFailed" : "plugins.loadFailed")) + detail}
      </StatusBanner>
    );
  }
  return { busy, data, error, retry, run };
}

const GONE_ERRORS = ["plugin_not_found", "plugin_theme_not_found", "plugin_theme_target_missing"];

function errorCode(caught: unknown) {
  return caught instanceof ApiError ? caught.body.error_code : null;
}
