import { mermaidRenderer } from "./mermaid";
import { plantUmlRenderer } from "./plantuml";
import type { DiagramRenderer } from "./types";

// Every diagram language a page code block can be drawn in. A new language is
// one renderer module and one entry here.
const DIAGRAM_RENDERERS: readonly DiagramRenderer[] = [mermaidRenderer, plantUmlRenderer];

export function diagramRendererFor(language: string | null) {
  if (!language) {
    return null;
  }
  return DIAGRAM_RENDERERS.find((renderer) => renderer.languages.includes(language)) ?? null;
}
