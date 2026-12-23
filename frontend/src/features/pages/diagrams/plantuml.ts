import { loadPlantUmlEngine } from "./plantumlEngine";
import type { DiagramRenderer } from "./types";

export const plantUmlRenderer: DiagramRenderer = {
  languages: ["plantuml"],
  label: "PlantUML",
  render: renderPlantUml,
  prepare: dropDataAttributes,
  cacheKey: (source) => source,
  mount: namespaceIds,
};

// A syntax error comes back as a successful SVG that draws the error and its
// line. onError means the engine could not draw at all: an unsupported diagram
// type, a diagram above its size limit, or a companion file that failed.
async function renderPlantUml(source: string) {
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

// Every diagram uses the same ids (`ent0001`...), and the zoom viewer shows a
// second copy of the inline one. Each copy on the page gets its own prefix,
// with its fragment references (`href="#…"`, `url(#…)`) moved along.
function namespaceIds(svg: SVGSVGElement, mountId: string) {
  const elements = [svg, ...Array.from(svg.querySelectorAll("*"))];
  const ids = new Map<string, string>();
  for (const element of elements) {
    const id = element.getAttribute("id");
    if (id) {
      ids.set(id, `${mountId}-${id}`);
      element.setAttribute("id", `${mountId}-${id}`);
    }
  }
  if (ids.size === 0) {
    return;
  }
  for (const element of elements) {
    for (const attribute of Array.from(element.attributes)) {
      const value = attribute.value;
      const next = attribute.localName === "href" && value.startsWith("#")
        ? `#${ids.get(value.slice(1)) ?? value.slice(1)}`
        : value.replace(
          /url\(\s*(["']?)#([^"')\s]+)\1\s*\)/g,
          (match, quote: string, id: string) => {
            const moved = ids.get(id);
            return moved ? `url(${quote}#${moved}${quote})` : match;
          },
        );
      if (next !== value) {
        element.setAttributeNS(attribute.namespaceURI, attribute.name, next);
      }
    }
  }
}
