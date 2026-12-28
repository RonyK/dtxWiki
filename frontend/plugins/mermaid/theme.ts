import type { DiagramColours } from "../../src/features/pages/diagrams/types";

// The default colours Mermaid diagrams are drawn in. Some colours stay
// outside them: those a renderer fixes (Sankey's own palette, C4 shapes, Journey
// actors) and those an author sets in the diagram.
//
// A diagram keeps its own light paper surface whatever the page around it is:
// Mermaid fixes some colours itself (C4 relations) and authors fix others
// (`style`, `classDef`, `rect rgb()`), all of them chosen for a light page. Such
// a diagram keeps the default colours under every theme (authorColours.ts).

// Mermaid numbers its section colours up to 12; past the palette they repeat.
const MERMAID_SCALE_SLOTS = 12;

export const DEFAULT_COLOURS: DiagramColours = {
  surface: "#ffffff",
  ink: "#000000",
  line: "#475569",
  border: "#64748b",
  node: "#f1f5f9",
  nodeAlt: "#e2e8f0",
  cluster: "#f8fafc",
  clusterBorder: "#94a3b8",
  note: "#edf2ae",
  noteBorder: "#666666",
  noteInk: "#333333",
  // Eight hues told apart under every common colour-vision deficiency, in the
  // order series take them.
  series: [
    "#257de0",
    "#f47230",
    "#00b894",
    "#f2a600",
    "#ee7fac",
    "#008a17",
    "#6a4ce2",
    "#ec4647",
  ],
};

/**
 * Mermaid `base` theme variables for every diagram family, from a theme's colours.
 * Families with their own variable blocks or fixed defaults get them from the
 * same colours.
 */
export function mermaidThemeVariables(
  t: DiagramColours,
  font: { fontFamily: string; fontSize: string },
): Record<string, unknown> {
  const tint = (colour: string, amount: number) => mixColours(colour, t.surface, amount);
  // The text colour that reads best on every one of `fills`, for labels drawn
  // on an opaque series fill.
  const inkOn = (...fills: string[]) => readableOn(t, fills);
  const [first, second, third, fourth, fifth, sixth, seventh, last] = t.series;
  const variables: Record<string, unknown> = {
    ...font,
    background: t.surface,
    primaryColor: t.node,
    primaryTextColor: t.ink,
    primaryBorderColor: t.border,
    secondaryColor: t.nodeAlt,
    secondaryTextColor: t.ink,
    secondaryBorderColor: t.border,
    tertiaryColor: t.cluster,
    tertiaryTextColor: t.ink,
    tertiaryBorderColor: t.clusterBorder,
    mainBkg: t.node,
    secondBkg: t.nodeAlt,
    nodeBorder: t.border,
    nodeTextColor: t.ink,
    clusterBkg: t.cluster,
    clusterBorder: t.clusterBorder,
    textColor: t.ink,
    titleColor: t.ink,
    lineColor: t.line,
    edgeLabelBackground: t.surface,
    noteBkgColor: t.note,
    noteBorderColor: t.noteBorder,
    noteTextColor: t.noteInk,
    actorBkg: t.node,
    actorBorder: t.border,
    actorTextColor: t.ink,
    actorLineColor: t.line,
    signalColor: t.line,
    signalTextColor: t.ink,
    labelBoxBkgColor: t.node,
    labelBoxBorderColor: t.border,
    labelTextColor: t.ink,
    loopTextColor: t.ink,
    activationBkgColor: t.nodeAlt,
    activationBorderColor: t.border,
    sequenceNumberColor: t.surface,
    pieTitleTextColor: t.ink,
    // Slices are translucent, so their labels sit on a light tint. A theme gets
    // one for each slice (colourPieLabels).
    pieSectionTextColor: t.ink,
    pieLegendTextColor: t.ink,
    pieStrokeColor: t.surface,
    pieOuterStrokeColor: t.surface,
    // Entity attribute rows alternate.
    rowOdd: t.surface,
    rowEven: t.node,
    gridColor: t.nodeAlt,
    // Gantt draws its section bands at 0.2 opacity.
    sectionBkgColor: t.clusterBorder,
    sectionBkgColor2: t.clusterBorder,
    altSectionBkgColor: t.surface,
    taskBkgColor: first,
    taskBorderColor: first,
    taskTextColor: inkOn(first, last),
    taskTextOutsideColor: t.ink,
    taskTextDarkColor: t.ink,
    activeTaskBkgColor: tint(first, 0.35),
    activeTaskBorderColor: first,
    doneTaskBkgColor: t.nodeAlt,
    doneTaskBorderColor: t.border,
    critBkgColor: last,
    critBorderColor: last,
    todayLineColor: last,
    excludeBkgColor: tint(t.border, 0.15),
    xyChart: {
      backgroundColor: t.surface,
      titleColor: t.ink,
      xAxisLabelColor: t.ink,
      xAxisTitleColor: t.ink,
      xAxisTickColor: t.line,
      xAxisLineColor: t.line,
      yAxisLabelColor: t.ink,
      yAxisTitleColor: t.ink,
      yAxisTickColor: t.line,
      yAxisLineColor: t.line,
      plotColorPalette: t.series.join(","),
    },
    quadrant1Fill: tint(first, 0.14),
    quadrant2Fill: tint(third, 0.14),
    quadrant3Fill: tint(fourth, 0.14),
    quadrant4Fill: tint(fifth, 0.14),
    quadrant1TextFill: t.ink,
    quadrant2TextFill: t.ink,
    quadrant3TextFill: t.ink,
    quadrant4TextFill: t.ink,
    quadrantPointFill: first,
    quadrantPointTextFill: t.ink,
    quadrantXAxisTextFill: t.ink,
    quadrantYAxisTextFill: t.ink,
    quadrantInternalBorderStrokeFill: t.border,
    quadrantExternalBorderStrokeFill: t.border,
    quadrantTitleFill: t.ink,
    packet: {
      startByteColor: t.line,
      endByteColor: t.line,
      labelColor: t.ink,
      titleColor: t.ink,
      blockStrokeColor: t.border,
      blockFillColor: t.node,
    },
    treeView: {
      labelColor: t.ink,
      lineColor: t.line,
      iconColor: t.line,
      descriptionColor: t.line,
    },
    vennTitleTextColor: t.ink,
    vennSetTextColor: t.ink,
    archEdgeColor: t.line,
    archEdgeArrowColor: t.line,
    archGroupBorderColor: t.border,
    wardleyEvolutionColor: last,
    // Event modeling keeps its method's colours (commands blue, events orange,
    // read models green), taken from the palette.
    emUiFill: t.surface,
    emUiStroke: t.border,
    emCommandFill: tint(first, 0.3),
    emCommandStroke: first,
    emEventFill: tint(second, 0.45),
    emEventStroke: second,
    emReadModelFill: tint(sixth, 0.25),
    emReadModelStroke: sixth,
    emProcessorFill: tint(seventh, 0.3),
    emProcessorStroke: seventh,
    emSwimlaneBackgroundOdd: t.cluster,
    emSwimlaneBackgroundStroke: t.clusterBorder,
    cynefin: {
      textColor: t.ink,
      labelColor: t.ink,
      boundaryColor: t.line,
      arrowColor: t.line,
      cliffColor: last,
      complexBg: tint(third, 0.18),
      complicatedBg: tint(first, 0.18),
      chaoticBg: tint(last, 0.18),
      clearBg: tint(fourth, 0.18),
      confusionBg: tint(seventh, 0.28),
    },
  };
  t.series.forEach((colour, index) => {
    variables[`venn${index + 1}`] = colour;
    // Journey sections.
    variables[`fillType${index}`] = tint(colour, 0.18);
    variables[`git${index}`] = colour;
    variables[`gitBranchLabel${index}`] = inkOn(colour);
    // The outer square of a highlighted commit.
    variables[`gitInv${index}`] = t.ink;
  });
  for (let index = 0; index < MERMAID_SCALE_SLOTS; index += 1) {
    const colour = t.series[index % t.series.length];
    variables[`pie${index + 1}`] = colour;
    variables[`cScale${index}`] = colour;
    // Treemap draws a section's label on another section's translucent fill, so
    // the label has to read on a hue and on its tint.
    variables[`cScaleLabel${index}`] = inkOn(colour, tint(colour, 0.6));
  }
  return variables;
}

/**
 * Label colours no variable reaches: Mermaid fixes them, or gives one colour to
 * labels on different fills.
 */
export function mermaidLabelCss(t: DiagramColours) {
  const fill = (selector: string, colour: string) =>
    `${selector} { fill: ${colour} !important; }`;
  // For labels that may reach over another fill: the ink, outlined.
  const outlined = (selector: string) =>
    `${selector} { fill: ${t.ink} !important; paint-order: stroke; stroke: ${t.surface};`
    + " stroke-width: 3px; stroke-linejoin: round; }";
  const [first] = t.series;
  const last = t.series[t.series.length - 1];
  const bar = (state: string) =>
    `.taskText[class*="${state}Text"], .taskText[class*="${state}CritText"]`;
  return [
    fill(".noteLabel text", t.noteInk),
    // Leaves are drawn in their section's colour over the section, and in none
    // without one.
    ...t.series.map((colour) =>
      fill(`.treemapLeaf[fill="${colour}"] ~ text`,
        readableOn(t, [mixColours(colour, t.surface, 0.72)]))),
    // The 13th section has no colour either, and may lie in one that has.
    outlined('.treemapLeaf[fill="transparent"] ~ text'),
    outlined('.treemapSection[fill="transparent"] ~ text'),
    // Bar values sit in their bar, or outside it when the chart asks for that,
    // where another series may have its bar.
    outlined('[class^="bar-plot"] [text-anchor="start"], [class^="bar-plot"] [dominant-baseline="auto"]'),
    ...t.series.map((colour) => {
      const inside = (anchor: string) => `[class^="bar-plot"] rect[fill="${colour}"] ~ text${anchor}`;
      return fill(
        `${inside('[text-anchor="end"]')}, ${inside('[dominant-baseline="hanging"]')}`,
        readableOn(t, [colour]));
    }),
    fill(".taskText.taskText", readableOn(t, [first])),
    // Active and done tasks keep their fill when they are critical too.
    fill('.taskText[class*="critText"]', readableOn(t, [last])),
    fill(bar("active"), readableOn(t, [mixColours(first, t.surface, 0.35)])),
    fill(bar("done"), readableOn(t, [t.nodeAlt])),
    fill(".taskTextOutsideLeft.clickable, .taskTextOutsideRight.clickable", t.ink),
    // Markers across the chart, with their label below it.
    fill(".vertText.vertText.vertText", t.ink),
    `.vert.vert { stroke: ${t.line} !important; }`,
  ].join("\n");
}

/** Slices differ in colour, and only their order ties a label to its slice. */
export function colourPieLabels(root: Element, t: DiagramColours) {
  const labels = root.querySelectorAll<SVGElement>(".slice");
  root.querySelectorAll<SVGElement>(".pieCircle").forEach((slice, index) => {
    const colour = slice.getAttribute("fill");
    const label = labels[index];
    if (!colour || !label) {
      return;
    }
    // A donut's slices have two radii, and its labels may sit in the hole.
    const radii = [...(slice.getAttribute("d") ?? "").matchAll(/A([\d.]+)/g)]
      .map((arc) => Number(arc[1]));
    const hole = Math.min(...radii) < Math.max(...radii) ? Math.min(...radii) : 0;
    const [x = 0, y = 0] = label.getAttribute("transform")?.match(/-?[\d.]+(?:e-?\d+)?/g)?.map(Number) ?? [];
    const opacity = Number.parseFloat(slice.style.opacity || "1");
    label.style.fill = Math.hypot(x, y) < hole
      ? t.ink
      : readableOn(t, [mixColours(colour, t.surface, opacity)]);
  });
}

/** The ink, or the surface where that reads better on the least readable fill. */
function readableOn(t: DiagramColours, fills: string[]) {
  const worst = (colour: string) =>
    Math.min(...fills.map((fill) => contrastRatio(colour, fill)));
  return worst(t.ink) >= worst(t.surface) ? t.ink : t.surface;
}

function channels(colour: string) {
  return [1, 3, 5].map((start) => Number.parseInt(colour.slice(start, start + 2), 16));
}

/** `colour` laid over `base` at `amount` opacity. */
function mixColours(colour: string, base: string, amount: number) {
  const over = channels(colour);
  const under = channels(base);
  return `#${over
    .map((value, index) =>
      Math.round(value * amount + under[index] * (1 - amount)).toString(16).padStart(2, "0"))
    .join("")}`;
}

function relativeLuminance(colour: string) {
  const [red, green, blue] = channels(colour).map((value) => {
    const channel = value / 255;
    return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
}

function contrastRatio(a: string, b: string) {
  const [lighter, darker] = [relativeLuminance(a), relativeLuminance(b)].sort((x, y) => y - x);
  return (lighter + 0.05) / (darker + 0.05);
}
