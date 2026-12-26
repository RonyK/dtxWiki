import type { DiagramColours } from "../../src/features/pages/diagrams/types";

/**
 * The source with the theme's colours as a `<style>` block. It comes first in
 * the diagram, so what the author sets there (`!theme`, `skinparam`, their own
 * `<style>`) wins.
 */
export function themedSource(source: string, t: DiagramColours, marker: string) {
  const rule = (selector: string, properties: Record<string, string>) => [
    `${selector} {`,
    ...Object.entries(properties).map(([name, value]) => `${name} ${value}`),
    "}",
  ];
  const style = [
    "<style>",
    ...rule(`.${marker}`, {}),
    ...rule("root", { BackgroundColor: t.node, LineColor: t.border, FontColor: t.ink }),
    ...rule("document", { BackgroundColor: t.surface }),
    ...rule("arrow", { LineColor: t.line, FontColor: t.ink }),
    ...rule("note", { BackgroundColor: t.note, LineColor: t.noteBorder, FontColor: t.noteInk }),
    ...rule("group", { BackgroundColor: t.cluster, LineColor: t.clusterBorder }),
    "</style>",
  ];
  const lines = source.split(/\r?\n/);
  const start = lines.findIndex((line) => /^\s*@start/i.test(line));
  lines.splice(start + 1, 0, ...style);
  return lines.join("\n");
}
