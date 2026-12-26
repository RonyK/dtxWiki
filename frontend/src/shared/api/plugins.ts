import { apiRequest } from "./client";
import type { components } from "./types.gen";

export type WebPlugin = components["schemas"]["WebPluginView"];
export type WorkspacePlugin = components["schemas"]["WorkspacePluginView"];
export type AdminPlugins = components["schemas"]["AdminPluginsData"];

const ADMIN_PLUGINS = "/api/v1/admin/plugins";

async function adminPlugins(path: string, init?: RequestInit) {
  const response = await apiRequest<{ data: AdminPlugins }>(path, init);
  return response.data;
}

export function listAdminPlugins() {
  return adminPlugins(ADMIN_PLUGINS);
}

/** Installs the zip's plugin, or replaces the version that is installed. */
export function installPlugin(file: File) {
  const body = new FormData();
  body.set("file", file);
  return adminPlugins(ADMIN_PLUGINS, { method: "POST", body });
}

export function setPluginAlwaysOn(pluginId: string, alwaysOn: boolean) {
  return adminPlugins(`${ADMIN_PLUGINS}/${encodeURIComponent(pluginId)}`, {
    method: "PATCH",
    body: JSON.stringify({ always_on: alwaysOn }),
  });
}

export function removePlugin(pluginId: string) {
  return adminPlugins(`${ADMIN_PLUGINS}/${encodeURIComponent(pluginId)}`, { method: "DELETE" });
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
