import { loadPlantUmlEngine } from "./plantumlEngine";
import { parseSvg, serializeSvg } from "./svgDocument";
import type { DiagramRenderer } from "./types";

export const plantUmlRenderer: DiagramRenderer = {
  languages: ["plantuml"],
  label: "PlantUML",
  render: renderPlantUml,
  cacheable: true,
};

// A syntax error comes back as a successful SVG that draws the error and its
// line. onError means the engine could not draw at all: an unsupported diagram
// type, a diagram above its size limit, or a companion file that failed.
async function renderPlantUml(source: string) {
  const { renderToString } = await loadPlantUmlEngine();
  const svg = await new Promise<string>((resolve, reject) => {
    renderToString(
      // A fence's code ends with the line end that closes its last line.
      source.replace(/\r?\n$/, "").split(/\r?\n/),
      resolve,
      (message) => reject(new Error(message || "PlantUML could not render the diagram")),
      // Drawn on the light paper surface every diagram has, as Mermaid is.
      { dark: false },
    );
  });
  const root = parseSvg(svg, "PlantUML");
  dropDataAttributes(root);
  return serializeSvg(root);
}

// The engine marks elements with its own source positions and entity names;
// nothing on the page reads them.
function dropDataAttributes(root: Element) {
  for (const element of [root, ...Array.from(root.querySelectorAll("*"))]) {
    for (const attribute of Array.from(element.attributes)) {
      if (attribute.name.toLowerCase().startsWith("data-")) {
        element.removeAttribute(attribute.name);
      }
    }
  }
}
