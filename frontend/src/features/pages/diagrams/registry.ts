import { createContext, useContext, useEffect } from "react";

import { getApiBaseUrl } from "../../../shared/api/client";
import type { components } from "../../../shared/api/types.gen";
import { DIAGRAM_CONTRACT, type DiagramModule } from "./types";

/** One renderer the workspace has on, as the server lists it. */
export type DiagramRendererConfig = components["schemas"]["DiagramRendererView"];

export type DiagramRenderers = {
  /** null until the list has arrived: fences show their source meanwhile. */
  list: readonly DiagramRendererConfig[] | null;
  /**
   * Asks for a list that has not arrived. One `changed` on the server is asked
   * for again, whatever a request already on its way answers.
   */
  reload: (changed?: boolean) => void;
};

/** The renderers of the workspace whose content is on screen. */
export const DiagramRenderersContext = createContext<DiagramRenderers>({
  list: null,
  reload: () => {},
});

/**
 * The renderer that draws `language`; null while unknown or when there is none.
 * It has no theme while the document runs another build than the server lists:
 * that build may not take themes, and would draw dark text on dark paper.
 */
export function useDiagramRenderer(language: string | null) {
  const { list, reload } = useContext(DiagramRenderersContext);
  const waiting = language !== null && list === null;
  // A list that failed to load is asked for again by the next fence shown.
  useEffect(() => {
    if (waiting) {
      reload();
    }
  }, [reload, waiting]);
  const renderer = list?.find((item) =>
    item.contract === DIAGRAM_CONTRACT
    && language !== null
    && item.languages.includes(language)) ?? null;
  return renderer && modules.has(renderer.renderer_id)
    && requestedUrls.get(renderer.renderer_id) !== renderer.module_url
    ? { ...renderer, theme: null }
    : renderer;
}

const modules = new Map<string, Promise<DiagramModule>>();
const requestedUrls = new Map<string, string>();

/**
 * The plugin builds this document asked for. They change without the app's
 * own build, so both together say which version a page is running.
 */
export function requestedDiagramModules() {
  return [...requestedUrls.values()].sort();
}

/**
 * The renderer's module, imported when the first diagram needs it. An open
 * document keeps the build it started with, as it keeps the app's: engines set
 * globals, so two builds of one must not run side by side.
 */
export function loadDiagramModule(id: string, url: string) {
  let loaded = modules.get(id);
  if (!loaded) {
    loaded = importDiagramModule(`${getApiBaseUrl()}${url}`);
    modules.set(id, loaded);
    requestedUrls.set(id, url);
    loaded.catch(() => modules.delete(id));
  }
  return loaded;
}

async function importDiagramModule(url: string) {
  const { default: plugin } = await import(/* @vite-ignore */ url) as { default?: DiagramModule };
  if (plugin?.contract !== DIAGRAM_CONTRACT || typeof plugin.render !== "function") {
    throw new Error(`${url} is not a diagram renderer`);
  }
  return plugin;
}
