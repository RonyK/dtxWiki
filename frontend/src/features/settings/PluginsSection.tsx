import { Trash2, Upload } from "lucide-react";
import { type ReactNode, useCallback, useContext, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError, apiErrorMessage } from "../../shared/api/client";
import {
  type AdminPlugins,
  installPlugin,
  listAdminPlugins,
  listWorkspacePlugins,
  removePlugin,
  setPluginAlwaysOn,
  updateWorkspacePlugin,
  type WebPlugin,
  type WorkspacePlugin,
} from "../../shared/api/plugins";
import { ConfirmDialog } from "../../shared/components/ConfirmDialog";
import { StatusBanner } from "../../shared/components/StatusBanner";
import { StatusPill } from "../../shared/components/StatusPill";
import { Switch } from "../../shared/components/Switch";
import { IdentityVerificationPanel } from "../auth/IdentityVerificationPanel";
import { DiagramRenderersContext } from "../pages/diagrams/registry";
import { SettingsLoadingRow } from "./SettingsPaneParts";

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
        <ul className="plugin-list">
          {plugins.map((plugin: WorkspacePlugin) => (
            <PluginCard key={plugin.id} plugin={plugin}>
              {plugin.available_themes.length ? (
                <label className="plugin-theme">
                  {t("plugins.theme")}
                  <select
                    aria-label={t("plugins.themeFor", { name: plugin.name })}
                    disabled={busy}
                    onChange={(event) => {
                      const themeId = event.target.value || null;
                      void run(() =>
                        updateWorkspacePlugin(workspaceId, plugin.id, { theme_id: themeId }));
                    }}
                    value={plugin.theme_id ?? ""}
                  >
                    <option value="">{t("plugins.defaultTheme")}</option>
                    {plugin.available_themes.map((theme) => (
                      <option key={theme.id} value={theme.id}>{theme.name}</option>
                    ))}
                  </select>
                </label>
              ) : null}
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
            </PluginCard>
          ))}
        </ul>
      ) : !error ? <SettingsLoadingRow>{t("plugins.loading")}</SettingsLoadingRow> : null}
    </section>
  );
}

/** Installs plugins for every workspace of this server. */
export function ServerPluginsSection({ labelledBy }: { labelledBy: string }) {
  const { t } = useTranslation("settings");
  const { busy, data, error, retry, run } = usePlugins<AdminPlugins>(listAdminPlugins);
  const [removing, setRemoving] = useState<WebPlugin | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  return (
    <section aria-labelledby={labelledBy} className="feature-section plugin-settings">
      <p className="field-hint">{t("plugins.trustHint")}</p>
      <div>
        <input
          accept=".zip"
          aria-label={t("plugins.install")}
          hidden
          onChange={(event) => {
            const file = event.target.files?.[0];
            // The same file can be chosen again after it was fixed.
            event.target.value = "";
            if (file) void run(() => installPlugin(file));
          }}
          ref={fileRef}
          tabIndex={-1}
          type="file"
        />
        <button
          className="icon-button primary"
          disabled={busy || !data}
          onClick={() => fileRef.current?.click()}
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
          <ul className="plugin-list">
            {data.plugins.map((plugin) => (
              <PluginCard key={plugin.id} plugin={plugin}>
                {plugin.languages.length ? (
                  <Switch
                    checked={plugin.always_on}
                    disabled={busy}
                    label={t("plugins.alwaysOnFor", { name: plugin.name })}
                    onChange={(alwaysOn) => void run(() => setPluginAlwaysOn(plugin.id, alwaysOn))}
                  >
                    {t("plugins.alwaysOn")}
                  </Switch>
                ) : null}
                {plugin.built_in ? null : (
                  <button
                    aria-label={t("plugins.removeNamed", { name: plugin.name })}
                    className="icon-button"
                    disabled={busy}
                    onClick={() => setRemoving(plugin)}
                    type="button"
                  >
                    <Trash2 aria-hidden="true" size={16} />
                    {t("plugins.remove")}
                  </button>
                )}
              </PluginCard>
            ))}
          </ul>
          {data.server_plugins.length > 0 ? (
            <div>
              <h2>{t("plugins.python.title")}</h2>
              <p className="field-hint">{t("plugins.python.hint")}</p>
              <ul className="plugin-list">
                {data.server_plugins.map((plugin) => (
                  <li className="plugin-card" key={plugin.name}>
                    <strong>{plugin.name}</strong>
                    <span className="meta-line">{plugin.version}</span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </>
      ) : !error ? <SettingsLoadingRow>{t("plugins.loading")}</SettingsLoadingRow> : null}
      {removing ? (
        <ConfirmDialog
          confirmLabel={t("plugins.remove")}
          labelledBy="plugin-remove-title"
          onCancel={() => setRemoving(null)}
          onConfirm={() => {
            setRemoving(null);
            void run(() => removePlugin(removing.id));
          }}
          title={t("plugins.removeTitle", { name: removing.name })}
          tone="danger"
        >
          {removing.languages.length ? <p>{t("plugins.removeHint")}</p> : null}
          {removing.themes.length ? <p>{t("plugins.removeThemesHint")}</p> : null}
        </ConfirmDialog>
      ) : null}
    </section>
  );
}

function PluginCard({ children, plugin }: { children: ReactNode; plugin: WebPlugin }) {
  const { t } = useTranslation("settings");
  return (
    <li className="plugin-card">
      <div className="plugin-card-main">
        <strong>{plugin.name}</strong>
        <p className="meta-line">
          {[
            plugin.built_in ? t("plugins.builtIn") : null,
            plugin.version,
            plugin.author,
            plugin.license,
          ].filter(Boolean).join(" · ")}
        </p>
        {plugin.languages.length ? (
          <p className="meta-line">
            {t("plugins.languages", { languages: plugin.languages.join(", ") })}
          </p>
        ) : null}
        {plugin.themes.length ? (
          <p className="meta-line">
            {t("plugins.themes", { themes: plugin.themes.join(", ") })}
          </p>
        ) : null}
      </div>
      <div className="plugin-card-actions">{children}</div>
    </li>
  );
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
        if (["plugin_not_found", "plugin_theme_not_found"].includes(errorCode(caught) ?? "")) {
          // Another administrator removed it; the list on screen is old.
          await load().then(setData, () => undefined);
        }
      }
    } finally {
      setBusy(false);
    }
  }

  let error: ReactNode = null;
  if (failure !== null) {
    // What is wrong with a package is for its author, in the server's words.
    const detail = failure instanceof ApiError && errorCode(failure) === "plugin_package_invalid"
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

function errorCode(caught: unknown) {
  return caught instanceof ApiError ? caught.body.error_code : null;
}
