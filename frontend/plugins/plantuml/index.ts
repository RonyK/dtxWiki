import { parseSvg, serializeSvg } from "../../src/features/pages/diagrams/svgDocument";
import type { DiagramModule, RenderEnv } from "../../src/features/pages/diagrams/types";
import { loadPlantUmlEngine } from "./engine";
import { takeTheme, themedSource } from "./theme";

const plantUmlPlugin: DiagramModule = {
  contract: 1,
  render: renderPlantUml,
  cacheable: true,
};

export default plantUmlPlugin;

// A syntax error comes back as a successful SVG that draws the error and its
// line. onError means the engine could not draw at all: an unsupported diagram
// type, a diagram above its size limit, or a companion file that failed.
async function renderPlantUml(source: string, { theme }: RenderEnv) {
  if (theme) {
    // An error is drawn in the engine's own colours, so it is drawn again
    // below: it would count the style's lines too.
    const root = await drawPlantUml(themedSource(source));
    if (takeTheme(root, theme)) {
      return serializeSvg(root);
    }
  }
  const root = await drawPlantUml(source);
  const { style } = root as SVGSVGElement;
  if (theme) {
    // The colours it has now are for the usual paper, unless it brings its own.
    style.setProperty("background", style.backgroundColor || "#ffffff");
  }
  return serializeSvg(root);
}

// The engine takes an ambiguous source of eight lines or more for the type it
// drew last, and a theme adds more lines than that: `A -> B` after a class
// diagram became two classes. A sequence diagram drawn first prevents it.
const NEUTRAL_SOURCE = "@startuml\nA -> B\n@enduml";
let lastDrawing: Promise<unknown> = Promise.resolve();

async function drawPlantUml(source: string) {
  const drawing = lastDrawing.then(async () => {
    await runEngine(NEUTRAL_SOURCE);
    return runEngine(source);
  });
  lastDrawing = drawing.catch(() => undefined);
  const root = parseSvg(await drawing, "PlantUML");
  dropDataAttributes(root);
  return root;
}

async function runEngine(source: string) {
  const { renderToString } = await loadPlantUmlEngine();
  return new Promise<string>((resolve, reject) => {
    renderToString(
      // A fence's code ends with the line end that closes its last line.
      source.replace(/\r?\n$/, "").split(/\r?\n/),
      resolve,
      (message) => reject(new Error(message || "PlantUML could not render the diagram")),
      // Drawn on the light paper surface every diagram has, as Mermaid is.
      { dark: false },
    );
  });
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
