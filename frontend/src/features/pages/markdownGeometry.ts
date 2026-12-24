/** Dispatched, bubbling, when rendered Markdown changes size after layout. */
export const MARKDOWN_GEOMETRY_CHANGE_EVENT =
  "dtxwiki:markdown-geometry-change";

export function notifyMarkdownGeometryChange(element: HTMLElement | null) {
  element?.dispatchEvent(
    new CustomEvent(MARKDOWN_GEOMETRY_CHANGE_EVENT, { bubbles: true }),
  );
}
