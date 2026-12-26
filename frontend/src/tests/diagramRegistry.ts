import mermaidManifest from "../../plugins/mermaid/plugin.json";
import plantumlManifest from "../../plugins/plantuml/plugin.json";
import type { DiagramRendererConfig } from "../features/pages/diagrams/registry";
import type { DiagramModule } from "../features/pages/diagrams/types";

// Replaces the parts of `diagrams/registry` that need a server, for component
// tests: jsdom has none to list renderers, nor can it import from an address.
const PLUGINS = {
  mermaid: { manifest: mermaidManifest, load: () => import("../../plugins/mermaid") },
  plantuml: { manifest: plantumlManifest, load: () => import("../../plugins/plantuml") },
};

export function useDiagramRenderer(language: string | null): DiagramRendererConfig | null {
  return RENDERERS.find((renderer) => renderer.languages.includes(language ?? "")) ?? null;
}

const RENDERERS = Object.entries(PLUGINS).map(([name, { manifest }]): DiagramRendererConfig => ({
  contract: manifest.contributes[0].contract,
  label: manifest.name,
  languages: manifest.contributes[0].languages,
  module_url: name,
  renderer_id: manifest.contributes[0].rendererId,
  theme: null,
}));

export async function loadDiagramModule(_id: string, name: string): Promise<DiagramModule> {
  return (await PLUGINS[name as keyof typeof PLUGINS].load()).default;
}
