import { apiRequest } from "./client";
import type { components } from "./types.gen";

export type AdminPlugin = components["schemas"]["AdminPluginView"];
export type WorkspacePlugin = components["schemas"]["WorkspacePluginView"];
export type DiagramTheme = components["schemas"]["DiagramThemeView"];
export type AdminPlugins = components["schemas"]["AdminPluginsData"];

const ADMIN_PLUGINS = "/api/v1/admin/plugins";

async function adminPlugins(path: string, init?: RequestInit) {
  const response = await apiRequest<{ data: AdminPlugins }>(path, init);
  return response.data;
}

export function listAdminPlugins() {
  return adminPlugins(ADMIN_PLUGINS);
}

/**
 * Installs the zip's plugin, or replaces the version that is installed. With
 * `themeFor`, the zip has to hold themes for that plugin.
 */
export function installPlugin(file: File, themeFor: string | null) {
  const body = new FormData();
  body.set("file", file);
  if (themeFor) body.set("theme_for", themeFor);
  return adminPlugins(ADMIN_PLUGINS, { method: "POST", body });
}

/** Saves what `change` names and leaves the rest. */
export function updatePlugin(
  pluginId: string,
  change: { always_on: boolean } | { theme_id: string | null },
) {
  return adminPlugins(`${ADMIN_PLUGINS}/${encodeURIComponent(pluginId)}`, {
    method: "PATCH",
    body: JSON.stringify(change),
  });
}

/** Removes a plugin, or with `themeId` only that theme of a package of themes. */
export function removePlugin(pluginId: string, themeId: string | null) {
  const theme = themeId ? `?theme_id=${encodeURIComponent(themeId)}` : "";
  return adminPlugins(`${ADMIN_PLUGINS}/${encodeURIComponent(pluginId)}${theme}`, { method: "DELETE" });
}

async function workspacePlugins(path: string, init?: RequestInit) {
  const response = await apiRequest<{ data: { plugins: WorkspacePlugin[] } }>(path, init);
  return response.data.plugins;
}

export function listWorkspacePlugins(workspaceId: string) {
  return workspacePlugins(`/api/v1/workspaces/${encodeURIComponent(workspaceId)}/plugins`);
}

/** Saves what `change` names and leaves the rest. */
export function updateWorkspacePlugin(
  workspaceId: string,
  pluginId: string,
  change: { enabled: boolean } | { theme_id: string | null },
) {
  return workspacePlugins(
    `/api/v1/workspaces/${encodeURIComponent(workspaceId)}/plugins/${encodeURIComponent(pluginId)}`,
    { method: "PATCH", body: JSON.stringify(change) },
  );
}
