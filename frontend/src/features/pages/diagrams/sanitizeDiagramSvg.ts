import DOMPurify from "dompurify";

import { hasUnsafeCss } from "./cssSafety";
import { parseSvg, serializeSvg } from "./svgDocument";

/**
 * The one boundary every diagram's SVG crosses before it is shown: strict
 * parse, the shared filter, then DOMPurify.
 */
export function sanitizeDiagramSvg(markup: string, label: string) {
  if (typeof window === "undefined") {
    throw new Error(`${label} rendering requires a browser DOM`);
  }
  const root = parseSvg(markup, label);
  filterDiagramElement(root);
  return String(
    DOMPurify.sanitize(serializeSvg(root), {
      USE_PROFILES: { svg: true, svgFilters: true },
    }),
  );
}

/** True for a parsed element the shared filter removes with its subtree. */
function isForbiddenDiagramSvgElement(tagName: string) {
  return [
    "audio",
    "animate",
    "animatemotion",
    "animatetransform",
    "canvas",
    "discard",
    "embed",
    "feimage",
    "filter",
    "foreignobject",
    "iframe",
    "object",
    "script",
    "set",
    "use",
    "video",
  ].includes(tagName);
}

function filterDiagramElement(root: Element) {
  for (const element of [root, ...Array.from(root.querySelectorAll("*"))]) {
    const tagName = element.localName.toLowerCase();
    if (isForbiddenDiagramSvgElement(tagName)) {
      element.remove();
      continue;
    }
    // SVG style blocks are document-global once inserted with innerHTML. Even
    // syntactically safe CSS can escape the diagram and hide or restyle the
    // application shell (for example `body { display:none }`). A renderer
    // whose drawing depends on its stylesheet resolves it onto the elements
    // before it returns, so no authored or generated style element crosses here.
    if (tagName === "style") {
      element.remove();
      continue;
    }
    // A raster image embedded in the SVG itself (C4's person icon) loads
    // nothing and runs nothing. An image with any other source goes.
    if (tagName === "image" && !hasOnlyEmbeddedRaster(element)) {
      element.remove();
      continue;
    }
    for (const attribute of Array.from(element.attributes)) {
      if (isUnsafeDiagramSvgAttribute(attribute.name, attribute.value, root.ownerDocument, tagName)) {
        element.removeAttribute(attribute.name);
      }
    }
  }
}

function isUnsafeDiagramSvgAttribute(
  name: string,
  value: string,
  owner: Document,
  tagName: string,
) {
  const normalizedName = name.toLowerCase();
  const normalizedValue = value.trim().toLowerCase();
  if (normalizedName.startsWith("on")) {
    return true;
  }
  // Every presentation attribute is parsed as CSS, not only `style`.
  if (
    (normalizedName === "style" || /\\|url\s*\(/i.test(normalizedValue)) &&
    hasUnsafeCss(value.trim(), owner)
  ) {
    return true;
  }
  if (
    ["href", "xlink:href", "src"].includes(normalizedName) &&
    !normalizedValue.startsWith("#") &&
    !(tagName === "image" && isEmbeddedRaster(value))
  ) {
    return true;
  }
  return false;
}

// PNG, JPEG, GIF or WebP data only: SVG data could carry its own references.
const EMBEDDED_RASTER = /^data:image\/(?:png|jpeg|gif|webp);base64,[a-z0-9+/]+={0,2}$/i;
// Far above C4's 3 KB icon; bounds what one diagram can make the browser decode.
const EMBEDDED_RASTER_MAX_LENGTH = 200_000;

function isEmbeddedRaster(value: string) {
  const source = value.trim();
  return source.length <= EMBEDDED_RASTER_MAX_LENGTH && EMBEDDED_RASTER.test(source);
}

function hasOnlyEmbeddedRaster(image: Element) {
  const sources = ["href", "xlink:href", "src"]
    .map((name) => image.getAttribute(name))
    .filter((source): source is string => source !== null);
  return sources.length > 0 && sources.every(isEmbeddedRaster);
}
