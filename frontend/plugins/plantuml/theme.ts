import type { DiagramColours } from "../../src/features/pages/diagrams/types";

// Stand-ins nobody writes, so a colour in the drawing that is none of them is
// the author's or one the engine fixes.
const DRAWN = {
  surface: "#01f2a0",
  ink: "#01f2a1",
  line: "#01f2a2",
  border: "#01f2a3",
  node: "#01f2a4",
  cluster: "#01f2a5",
  clusterBorder: "#01f2a6",
  note: "#01f2a7",
  noteBorder: "#01f2a8",
  noteInk: "#01f2a9",
} satisfies Partial<DiagramColours>;
const NAMES = new Map(
  Object.entries(DRAWN).map(([name, colour]) => [colour, name as keyof typeof DRAWN]),
);
const PAINTED = ["fill", "stroke", "stop-color", "style"];

/** The source with a `<style>` block of stand-in colours, for `takeTheme`. */
export function themedSource(source: string) {
  const rule = (selector: string, properties: Record<string, string>) => [
    `${selector} {`,
    ...Object.entries(properties).map(([name, value]) => `${name} ${value}`),
    "}",
  ];
  const t = DRAWN;
  const style = [
    "<style>",
    ...rule("root", { BackgroundColor: t.node, LineColor: t.border, FontColor: t.ink, HyperLinkColor: t.line }),
    ...rule("document", { BackgroundColor: t.surface }),
    ...rule("arrow", { LineColor: t.line, FontColor: t.ink }),
    ...rule("note", { BackgroundColor: t.note, LineColor: t.noteBorder, FontColor: t.noteInk, HyperLinkColor: t.noteInk }),
    ...rule("group", { BackgroundColor: t.cluster, LineColor: t.clusterBorder }),
    "</style>",
  ];
  const lines = source.split(/\r?\n/);
  const start = lines.findIndex((line) => /^\s*@start/i.test(line));
  lines.splice(start + 1, 0, ...style);
  return lines.join("\n");
}

/**
 * Puts the theme's colours in place of the stand-ins. False, and the drawing
 * is of no use, when it has any other colour: that was chosen next to the
 * usual ones, and could leave text nobody can read next to the theme's. The
 * same goes for paper of the author's (the engine leaves white out) and for
 * pictures, whose colours are not in the markup.
 */
export function takeTheme(root: Element, theme: DiagramColours) {
  let taken = root.getAttribute("style")?.toLowerCase().includes(DRAWN.surface) === true
    && root.querySelector("image") === null
    // An empty source draws nothing here, and a notice without the style.
    && Number.parseFloat(root.getAttribute("width") ?? "") > 0;
  for (const element of [root, ...Array.from(root.querySelectorAll("*"))]) {
    for (const attribute of PAINTED) {
      const value = element.getAttribute(attribute);
      if (!value) {
        continue;
      }
      element.setAttribute(attribute, value.replace(/#[0-9a-f]+/gi, (colour) => {
        const name = NAMES.get(colour.toLowerCase());
        // Eight digits that end in 00 are transparent.
        taken &&= name !== undefined || /^#[0-9a-f]{6}00$/i.test(colour);
        return name ? theme[name] : colour;
      }));
    }
  }
  return taken;
}
