import { defaultHighlightStyle, HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { EditorView } from "@codemirror/view";

// CodeMirror's default Markdown palette, colour by colour, as theme tokens
// (styles/themes). The light theme's values are these same colours.
const SYNTAX_TOKENS: Record<string, string> = {
  "#404740": "var(--syntax-meta)",
  "#708": "var(--syntax-keyword)",
  "#219": "var(--syntax-atom)",
  "#164": "var(--syntax-literal)",
  "#a11": "var(--syntax-string)",
  "#e40": "var(--syntax-regexp)",
  "#00f": "var(--syntax-definition)",
  "#30a": "var(--syntax-local)",
  "#085": "var(--syntax-type)",
  "#167": "var(--syntax-class)",
  "#256": "var(--syntax-macro)",
  "#00c": "var(--syntax-property)",
  "#940": "var(--syntax-comment)",
  "#f00": "var(--syntax-invalid)",
};

export const sourceHighlightStyle = HighlightStyle.define(
  defaultHighlightStyle.specs.map((spec) => (
    typeof spec.color === "string" && spec.color in SYNTAX_TOKENS
      ? { ...spec, color: SYNTAX_TOKENS[spec.color] }
      : spec
  )),
);

/**
 * The Markdown source editor's colours. Every value is a theme token, so the
 * editor follows <html data-theme> without being rebuilt. This covers every
 * colour CodeMirror's base themes set for the features the editors turn on
 * (search panel, completion without sections, bracket and selection
 * matching, folding).
 */
export const markdownSourceTheme = [
  EditorView.theme({
    "&": { backgroundColor: "var(--surface)", color: "var(--ink)" },
    "&.cm-focused": { outline: "1px dotted var(--ink)" },
    ".cm-content": { caretColor: "var(--ink)" },
    ".cm-cursor, .cm-dropCursor": { borderLeftColor: "var(--ink)" },
    ".cm-gutters": {
      backgroundColor: "var(--surface-hover)",
      color: "var(--ink-faint)",
      borderRight: "1px solid var(--border)",
    },
    ".cm-activeLine": { backgroundColor: "var(--editor-active-line)" },
    ".cm-activeLineGutter": { backgroundColor: "var(--info-soft)" },
    ".cm-selectionBackground, &.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground": {
      backgroundColor: "var(--editor-selection)",
    },
    ".cm-selectionMatch, &.cm-focused .cm-matchingBracket": {
      backgroundColor: "color-mix(in srgb, var(--ok) 25%, transparent)",
    },
    "&.cm-focused .cm-nonmatchingBracket": {
      backgroundColor: "color-mix(in srgb, var(--danger) 27%, transparent)",
    },
    // Matched text takes the body colour: no syntax colour keeps enough
    // contrast on every highlight and active-line combination.
    ".cm-searchMatch": { backgroundColor: "var(--editor-search-match)", color: "var(--ink)" },
    ".cm-searchMatch *": { color: "var(--ink)" },
    ".cm-searchMatch-selected": { backgroundColor: "var(--editor-search-match-selected)" },
    ".cm-specialChar": { color: "var(--danger)" },
    ".cm-foldPlaceholder": {
      backgroundColor: "var(--surface-hover)",
      border: "1px solid var(--border)",
      color: "var(--ink-muted)",
    },
    ".cm-tooltip": {
      backgroundColor: "var(--surface)",
      border: "1px solid var(--border)",
      color: "var(--ink)",
    },
    ".cm-tooltip-section:not(:first-child)": { borderTop: "1px solid var(--border)" },
    ".cm-tooltip-autocomplete ul li[aria-selected]": {
      background: "var(--review)",
      color: "var(--on-accent)",
    },
    ".cm-tooltip-autocomplete-disabled ul li[aria-selected]": {
      background: "var(--ink-faint)",
      color: "var(--surface)",
    },
    ".cm-panels": { backgroundColor: "var(--surface-subtle)", color: "var(--ink)" },
    ".cm-panels-top": { borderBottom: "1px solid var(--border)" },
    ".cm-panels-bottom": { borderTop: "1px solid var(--border)" },
    ".cm-textfield": {
      backgroundColor: "var(--surface)",
      border: "1px solid var(--border-strong)",
      color: "var(--ink)",
    },
    ".cm-button": {
      backgroundColor: "var(--surface)",
      backgroundImage: "none",
      border: "1px solid var(--border-strong)",
      color: "var(--ink)",
      "&:active": { backgroundColor: "var(--surface-active)", backgroundImage: "none" },
    },
  }),
  syntaxHighlighting(sourceHighlightStyle),
];
