import type { ParseResult } from "mermaid";

const ENGINE_COLOURED = ["c4", "wardley", "wardley-beta"];
const COMMENT = /^\s*%%(?!\{).*$/gm;
const STYLED = /(?:^|;)[ \t]*(?:style|linkStyle|classDef)\b[^\n;]*?\b(?:fill|stroke|color|background)\s*:/im;
// `theme`, `themeVariables`, or a family's own such as `journey.titleColor`.
const CONFIGURED = /"(?:theme\w*|\w*(?:colou?r|fill|stroke)s?)":/i;
const SEQUENCE_AREA = /(?:^|;)[ \t]*(?:rect|box)[ \t]+(#\w+|[a-z-]+\([^\n;]*\)|[a-z]+)/gim;
const QUADRANT_POINT = /\bcolor\s*:/;

/**
 * Whether the drawing has colours of its own: the author's, or the ones C4
 * and Wardley maps fix. They were chosen next to the usual colours, so a theme that changes
 * only the rest could leave text nobody can read.
 */
export function hasOwnColours(source: string, { config, diagramType }: ParseResult) {
  if (ENGINE_COLOURED.includes(diagramType) || CONFIGURED.test(JSON.stringify(config))) {
    return true;
  }
  const code = source.replace(COMMENT, "");
  return STYLED.test(code)
    || (diagramType === "quadrantChart" && QUADRANT_POINT.test(code))
    // `box` can also be followed by its title alone.
    || (diagramType === "sequence" && Array.from(code.matchAll(SEQUENCE_AREA))
      .some(([, colour]) => CSS.supports("color", colour)));
}
