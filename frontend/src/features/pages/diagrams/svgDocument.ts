/** The root of a renderer's SVG markup, parsed strictly. Throws when it is not SVG. */
export function parseSvg(markup: string, label: string): Element {
  const document = new window.DOMParser().parseFromString(markup, "image/svg+xml");
  if (document.querySelector("parsererror")) {
    throw new Error(`${label} returned invalid SVG`);
  }
  const root = document.documentElement;
  if (root.localName.toLowerCase() !== "svg") {
    throw new Error(`${label} returned a non-SVG document`);
  }
  return root;
}

export function serializeSvg(root: Element) {
  return new window.XMLSerializer().serializeToString(root);
}
