import { parseSvg, serializeSvg } from "../../src/features/pages/diagrams/svgDocument";
import type { DiagramModule, RenderEnv } from "../../src/features/pages/diagrams/types";
import { loadPlantUmlEngine } from "./engine";
import { themedSource } from "./theme";

const plantUmlPlugin: DiagramModule = {
  contract: 1,
  render: renderPlantUml,
  cacheable: true,
};

export default plantUmlPlugin;

// The author's theme sets only some of the colours, so ours do not go with it.
const AUTHOR_THEME = /^\s*!theme\b/im;

// A syntax error comes back as a successful SVG that draws the error and its
// line. onError means the engine could not draw at all: an unsupported diagram
// type, a diagram above its size limit, or a companion file that failed.
async function renderPlantUml(source: string, { theme }: RenderEnv) {
  if (theme && !AUTHOR_THEME.test(source)) {
    // A selector nothing has: only the drawing of an error shows it, because
    // that repeats the source. It would count the theme's lines too.
    // Not randomUUID: a page served over plain HTTP does not have it.
    const marker = `dtx${crypto.getRandomValues(new Uint32Array(4)).join("x")}`;
    const root = await drawPlantUml(themedSource(source, theme, marker));
    const texts = Array.from(root.querySelectorAll("text"));
    if (
      !texts.some((text) => text.textContent?.includes(marker))
      && takesTheme(texts, [theme.ink, theme.noteInk])
    ) {
      return serializeSvg(root);
    }
  }
  const root = await drawPlantUml(source);
  const { style } = root as SVGSVGElement;
  if (theme && !style.backgroundColor) {
    // The colours it has now are for the usual paper, unless it brings its own.
    style.setProperty("background", "#ffffff");
  }
  return serializeSvg(root);
}

// Some drawings keep the engine's own colours (salt, formulas, "not supported"
// notices). None of their text is in the theme's ink, and it might not be readable on the theme's paper.
function takesTheme(texts: Element[], inks: string[]) {
  const wanted = inks.map((ink) => ink.toLowerCase());
  return texts.length === 0
    || texts.some((text) => wanted.includes(text.getAttribute("fill")?.toLowerCase() ?? ""));
}

async function drawPlantUml(source: string) {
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
  return root;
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
