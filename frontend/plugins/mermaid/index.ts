import { hasUnsafeCss } from "../../src/features/pages/diagrams/cssSafety";
import { parseSvg, serializeSvg } from "../../src/features/pages/diagrams/svgDocument";
import type { DiagramColours, DiagramModule, RenderEnv } from "../../src/features/pages/diagrams/types";
import { hasOwnColours } from "./authorColours";
import { resolveMermaidStylesheet } from "./stylesheet";
import { colourPieLabels, DEFAULT_COLOURS, mermaidLabelCss, mermaidThemeVariables } from "./theme";

const MERMAID_FONT_FAMILY =
  'Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
const MERMAID_FONT_SIZE = "13px";
// Gantt fills the width it is given but always draws about ten date labels;
// below this width they collide, so a narrower place scrolls instead.
const MERMAID_MIN_LAYOUT_WIDTH = 600;
const SVG_NAMESPACE = "http://www.w3.org/2000/svg";
const SVG_NUMBER_PATTERN = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;

let mermaidDiagramSequence = 0;
// The colours are global to Mermaid, so one diagram is drawn at a time.
let lastDrawing: Promise<unknown> = Promise.resolve();

const mermaidPlugin: DiagramModule = {
  contract: 1,
  async render(source, env) {
    const { ownPaper, svg } = await drawInTurn(source, env);
    const root = parseSvg(svg, "Mermaid");
    resolveMermaidStylesheet(root);
    if (env.theme && !ownPaper) {
      colourPieLabels(root, env.theme);
    }
    carryMermaidLabels(root);
    normalizeMermaidSvgDimensions(root, env.sanitize);
    constrainMermaidSequenceNumbers(root);
    if (ownPaper) {
      (root as SVGSVGElement).style.setProperty("background", DEFAULT_COLOURS.surface);
    }
    return serializeSvg(root);
  },
};

export default mermaidPlugin;

function drawInTurn(source: string, env: RenderEnv) {
  const drawing = lastDrawing.then(() => drawMermaidDiagram(source, env));
  lastDrawing = drawing.catch(() => undefined);
  return drawing;
}

async function drawMermaidDiagram(source: string, { placeWidth: width, theme }: RenderEnv) {
  mermaidDiagramSequence += 1;
  const diagramId = `dtxwiki-mermaid-${mermaidDiagramSequence}`;
  const mermaid = (await import("mermaid")).default;
  const setColours = (colours: DiagramColours) => mermaid.initialize({
    flowchart: {
      htmlLabels: false,
      nodeSpacing: 32,
      padding: 10,
      rankSpacing: 36,
      useMaxWidth: false,
    },
    // Renderers with their own typeface settings (sequence actors, notes and
    // messages) take this one, so every label is measured in the face it is
    // shown in.
    fontFamily: MERMAID_FONT_FAMILY,
    htmlLabels: false,
    securityLevel: "strict",
    startOnLoad: false,
    theme: "base",
    themeCSS: colours === DEFAULT_COLOURS ? "" : mermaidLabelCss(colours),
    themeVariables: mermaidThemeVariables(colours, {
      fontFamily: MERMAID_FONT_FAMILY,
      fontSize: MERMAID_FONT_SIZE,
    }),
  });
  setColours(theme ?? DEFAULT_COLOURS);
  // Validate syntax WITHOUT touching the DOM before rendering. mermaid.render()
  // is the only thing that appends a temporary measuring node to <body>; on a
  // syntax error it renders a "Syntax error" bomb SVG into that node and can
  // leak it at the bottom of the page. Parsing first means render() is never
  // called for invalid input, so the orphan can never be created.
  // `suppressErrors` makes parse() return false (instead of throwing) on
  // invalid syntax, so the fallback path is a clean boolean check.
  const parsed = await mermaid.parse(source, { suppressErrors: true });
  if (!parsed) {
    throw new Error("Invalid Mermaid diagram");
  }
  const ownPaper = theme && hasOwnColours(source, parsed);
  if (ownPaper) {
    setColours(DEFAULT_COLOURS);
  }
  // Render into a container we own. Mermaid declares the xlink namespace only
  // on that path, and C4 writes `xlink:href`: without the declaration the
  // strict XML parse of the result rejects the whole diagram. The
  // container is as wide as the place the diagram is shown in (the page when
  // that place is not laid out), because renderers such as gantt size
  // themselves against their parent's width; it stays hidden while Mermaid
  // measures.
  const layoutWidth = width > 0 ? `${Math.max(width, MERMAID_MIN_LAYOUT_WIDTH)}px` : "100%";
  const container = document.createElement("div");
  container.setAttribute("aria-hidden", "true");
  // Keep the measuring box outside the document's scrollable layout.
  container.style.cssText =
    `position:fixed;top:0;left:0;width:${layoutWidth};visibility:hidden;pointer-events:none`;
  document.body.append(container);
  try {
    const { svg } = await mermaid.render(diagramId, source, container);
    return { ownPaper, svg: wellFormedMermaidSvg(svg) };
  } finally {
    // Defense-in-depth for the rare case where parse() passes but render()
    // still throws after appending its temporary node (id `d${diagramId}`,
    // holding the `${diagramId}` svg). A no-op on success (mermaid already
    // cleaned up) and on the invalid path above (render never ran).
    container.remove();
    document.getElementById(`d${diagramId}`)?.remove();
    document.getElementById(diagramId)?.remove();
  }
}

function wellFormedMermaidSvg(svg: string) {
  // Only HTML labels can make Mermaid's markup unreadable as XML.
  if (!/<foreignObject\b/i.test(svg)) {
    return svg;
  }
  const parsed = new window.DOMParser().parseFromString(svg, "image/svg+xml");
  return parsed.querySelector("parsererror") ? xmlFromMermaidHtmlLabels(svg) : svg;
}

// Mermaid hands its SVG back serialised as HTML, so an HTML label's empty
// elements (`<br>`, `<hr>`) lose their closing slash and its spaces come back
// as `&nbsp;`; XML reads neither (event modeling writes both). Only those, and
// only inside HTML labels.
const HTML_VOID_ELEMENT =
  /<(area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr)((?:\s+[^\s"'<>/=]+(?:="[^"]*")?)*)\s*\/?>/gi;

function xmlFromMermaidHtmlLabels(svg: string) {
  return svg.replace(
    /(<foreignObject\b[^>]*>)([\s\S]*?)(<\/foreignObject>)/gi,
    (_match, open: string, label: string, close: string) =>
      open + label.replace(HTML_VOID_ELEMENT, "<$1$2/>").replaceAll("&nbsp;", "&#160;") + close,
  );
}

function constrainMermaidSequenceNumbers(root: Element) {
  if (root.getAttribute("aria-roledescription")?.trim().toLowerCase() !== "sequence") {
    return;
  }
  // Native long numbers can exceed the 24px badge even at Mermaid's smallest
  // font size. Leave 2px inside each edge while keeping its adaptive sizes.
  for (const number of Array.from(root.querySelectorAll("text.sequenceNumber"))) {
    if ((number.textContent?.length ?? 0) <= 3) {
      continue;
    }
    if (!number.hasAttribute("textLength")) {
      number.setAttribute("textLength", "20");
    }
    if (!number.hasAttribute("lengthAdjust")) {
      number.setAttribute("lengthAdjust", "spacingAndGlyphs");
    }
  }
}

// Mermaid's diagram-specific renderers do not agree on intrinsic sizing.
// Flowcharts respect `flowchart.useMaxWidth: false`, while sequence, state,
// class, ER, and future diagram types can still emit `width="100%"` plus an
// inline max-width. Our scroll viewport deliberately renders SVGs at their
// intrinsic size, so a percentage-only root collapses to 0 x 0 in Chromium.
// Renderers provide their measured geometry in viewBox; use that single,
// type-independent source when it is well formed. A renderer that omits it
// (`info` sizes itself with only `width="100%"`) is measured instead.
function normalizeMermaidSvgDimensions(root: Element, sanitize: RenderEnv["sanitize"]) {
  let viewBox = parseMermaidViewBox(root.getAttribute("viewBox"));
  if (!viewBox && !root.hasAttribute("viewBox")) {
    viewBox = measureMermaidSvgContent(root, sanitize);
    if (viewBox) {
      root.setAttribute("viewBox", viewBox.join(" "));
    }
  }
  if (!viewBox) {
    throw new Error("Mermaid returned SVG without positive intrinsic geometry");
  }

  root.setAttribute("width", String(viewBox[2]));
  root.setAttribute("height", String(viewBox[3]));

  removeMermaidInlineStyleProperties(root, ["width", "max-width", "height"]);
}

function parseMermaidViewBox(value: string | null) {
  const tokens = value?.trim().split(/[\s,]+/);
  if (
    tokens?.length !== 4 ||
    !tokens.every((token) => SVG_NUMBER_PATTERN.test(token))
  ) {
    return null;
  }
  const viewBox = tokens.map(Number);
  return viewBox.every(Number.isFinite) && viewBox[2] > 0 && viewBox[3] > 0
    ? viewBox
    : null;
}

// Mermaid's own margin around a diagram's content.
const MERMAID_MEASURED_PADDING = 8;

// Measure the content of an SVG that carries no viewBox. Only markup that has
// already been through the shared filter is mounted, hidden, for one getBBox() call.
function measureMermaidSvgContent(root: Element, sanitize: RenderEnv["sanitize"]) {
  const host = window.document.createElement("div");
  host.innerHTML = sanitize(serializeSvg(root));
  const probe = host.firstElementChild;
  if (!(probe instanceof window.SVGSVGElement)) {
    return null;
  }
  host.setAttribute("aria-hidden", "true");
  host.style.cssText =
    "position:absolute;top:0;left:0;visibility:hidden;pointer-events:none";
  window.document.body.append(host);
  try {
    const box = probe.getBBox();
    if (!(box.width > 0 && box.height > 0)) {
      return null;
    }
    // getBBox() leaves out strokes: widen Mermaid's margin by half the widest
    // one painted.
    const padding = MERMAID_MEASURED_PADDING + Math.max(
      0,
      ...Array.from(probe.querySelectorAll("*"), (element) =>
        Number.parseFloat(window.getComputedStyle(element).strokeWidth) / 2 || 0),
    );
    return parseMermaidViewBox(
      [
        box.x - padding,
        box.y - padding,
        box.width + 2 * padding,
        box.height + 2 * padding,
      ].join(" "),
    );
  } finally {
    host.remove();
  }
}

function removeMermaidInlineStyleProperties(
  element: Element,
  properties: string[],
) {
  const styledElement = element as SVGElement;
  for (const property of properties) {
    styledElement.style.removeProperty(property);
  }
  if (!element.getAttribute("style")?.trim()) {
    element.removeAttribute("style");
  }
}

// The shared filter removes every foreignObject. A label it holds keeps its
// text: inside a <switch> through Mermaid's own SVG fallback, elsewhere as SVG
// text drawn in its place.
function carryMermaidLabels(root: Element) {
  for (const element of Array.from(root.querySelectorAll("*"))) {
    if (element.localName.toLowerCase() !== "foreignobject") {
      continue;
    }
    if (element.parentElement?.localName.toLowerCase() === "switch") {
      carryMermaidLabelColour(element);
    } else {
      carryMermaidLabelText(element);
    }
  }
}

// A <switch> shows only its first child the browser can render. With the HTML
// label removed, Mermaid's SVG <text> fallback shows instead, so it takes the
// label's text colour: journey sections give that fallback the box's own
// class, which would paint it in the box's fill. The fallback lines move into
// one group so every line shows, not just the first.
function carryMermaidLabelColour(foreignObject: Element) {
  const parent = foreignObject.parentElement;
  if (parent?.localName.toLowerCase() !== "switch") {
    return;
  }
  const label = Array.from(foreignObject.querySelectorAll("*"))
    .reverse()
    .find((element) => (element as HTMLElement).style?.getPropertyValue("color"));
  const lines = Array.from(parent.children).filter(
    (child) => child.localName.toLowerCase() === "text",
  );
  const document = parent.ownerDocument;
  const colour = (label as HTMLElement | undefined)?.style.getPropertyValue("color") ?? "";
  // The label was never validated: it was about to be removed.
  if (!label || lines.length === 0 || hasUnsafeCss(colour, document)) {
    return;
  }
  // The colour may use custom properties declared inside the label. Each
  // level that declares some becomes a nested group, so every var() resolves
  // at the level it did before.
  const outer = document.createElementNS(SVG_NAMESPACE, "g");
  let inner = outer;
  const levels: Element[] = [];
  for (let element: Element | null = label; element && element !== parent; element = element.parentElement) {
    levels.unshift(element);
  }
  for (const level of levels) {
    const source = (level as HTMLElement).style;
    const properties = Array.from(source ?? []).filter((property) =>
      property.startsWith("--") && !hasUnsafeCss(source.getPropertyValue(property), document));
    if (properties.length === 0) {
      continue;
    }
    const group = document.createElementNS(SVG_NAMESPACE, "g");
    for (const property of properties) {
      group.style.setProperty(property, source.getPropertyValue(property));
    }
    inner.append(group);
    inner = group;
  }
  parent.insertBefore(outer, lines[0]);
  for (const line of lines) {
    (line as SVGElement).style.setProperty("fill", colour);
    inner.append(line);
  }
}

// An HTML label with no SVG fallback (event modeling boxes, venn text) would
// vanish with its foreignObject. Its text takes its place as SVG text centred
// in the same box, one line per `<br>`, in the label's colour, size and weight.
// A line inside <b> or <strong> is bold. Lines are not wrapped. A formula stays
// out: MathML text without its layout reads as another value (√2 as 2).
function carryMermaidLabelText(foreignObject: Element) {
  const [x, y, width, height] = ["x", "y", "width", "height"].map((name) =>
    Number(foreignObject.getAttribute(name) ?? "0"));
  if (foreignObject.querySelector("math") || ![x, y, width, height].every(Number.isFinite)) {
    return;
  }
  const lines = mermaidLabelLines(foreignObject);
  if (lines.length === 0) {
    return;
  }
  // The element that holds all of the text, for the label's own style.
  let label: Element = foreignObject;
  while (
    label.children.length === 1
    && label.children[0].textContent?.trim() === label.textContent?.trim()
  ) {
    label = label.children[0];
  }
  const document = foreignObject.ownerDocument;
  const text = document.createElementNS(SVG_NAMESPACE, "text");
  text.setAttribute("x", String(x + width / 2));
  text.setAttribute("y", String(y + height / 2));
  text.setAttribute("text-anchor", "middle");
  text.setAttribute("dominant-baseline", "central");
  // Recreate the label's CSS scopes so a value is resolved where it was
  // declared. A variable overridden inside a label cannot change a colour
  // already inherited from its parent.
  const boundary = foreignObject.parentElement;
  let projected: SVGElement = text;
  let hasColour = false;
  let hasFontWeight = false;
  for (let level: Element | null = label; level && level !== boundary; level = level.parentElement) {
    const source = (level as HTMLElement | SVGElement).style;
    if (!source) {
      continue;
    }
    const properties = [
      "color", "font-size", "font-weight",
      ...Array.from(source).filter((property) => property.startsWith("--")),
    ];
    const declarations = properties.flatMap((property) => {
      const value = source.getPropertyValue(property);
      return value && !hasUnsafeCss(value, document) ? [[property, value] as const] : [];
    });
    if (declarations.length === 0) {
      continue;
    }
    const target = level === label ? text : document.createElementNS(SVG_NAMESPACE, "g");
    for (const [property, value] of declarations) {
      target.style.setProperty(property, value, source.getPropertyPriority(property));
    }
    hasColour ||= Boolean(target.style.getPropertyValue("color"));
    hasFontWeight ||= Boolean(target.style.getPropertyValue("font-weight"));
    if (target !== text) {
      target.append(projected);
      projected = target;
    }
  }
  if (hasColour) {
    text.style.setProperty("fill", "currentColor");
  }
  // A blank line between two lines keeps its height: the next line moves
  // down past it.
  let previous = (lines.length - 1) / 2;
  lines.forEach((line, index) => {
    if (!line.text) {
      return;
    }
    const span = document.createElementNS(SVG_NAMESPACE, "tspan");
    span.setAttribute("x", String(x + width / 2));
    span.setAttribute("dy", `${((index - previous) * 12) / 10}em`);
    if (line.bold && !hasFontWeight) {
      span.style.setProperty("font-weight", "bold");
    }
    span.textContent = line.text;
    text.append(span);
    previous = index;
  });
  foreignObject.before(projected);
}

// The label's text split at <br> and <hr>, without the blank lines at its ends.
function mermaidLabelLines(foreignObject: Element) {
  const lines: { text: string; bold: boolean }[] = [];
  let parts: Node[] = [];
  const endLine = () => {
    const words = parts.filter((part) => part.textContent?.trim());
    lines.push({
      text: parts.map((part) => part.textContent).join("").replace(/\s+/g, " ").trim(),
      bold: words.length > 0 && words.every((part) => part.parentElement?.closest("b, strong")),
    });
    parts = [];
  };
  const walker = foreignObject.ownerDocument.createTreeWalker(
    foreignObject,
    NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT,
  );
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.nodeType === Node.TEXT_NODE) {
      parts.push(node);
    } else if (["br", "hr"].includes((node as Element).localName.toLowerCase())) {
      endLine();
    }
  }
  endLine();
  while (lines.length > 0 && !lines[0].text) {
    lines.shift();
  }
  while (lines.length > 0 && !lines[lines.length - 1].text) {
    lines.pop();
  }
  return lines;
}
