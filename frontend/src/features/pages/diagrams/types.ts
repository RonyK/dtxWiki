/** What a renderer knows about the place a diagram is shown in. */
export type DiagramEnv = {
  /** The figure's content width in px; 0 when it is not laid out. */
  placeWidth: number;
};

/**
 * One diagram language. Every renderer's SVG crosses the same boundary,
 * sanitizeDiagramSvg: parse, `prepare`, the shared filter, `finish`, then
 * DOMPurify. A renderer adds only these hooks; none of them can skip it.
 */
export type DiagramRenderer = {
  /** Fence languages, lower case: `language-<name>` on the code element. */
  languages: readonly string[];
  /** The name shown on the figure's controls and its error. */
  label: string;
  /** Source to SVG markup that has not been sanitised. Throws on failure. */
  render(source: string, env: DiagramEnv): Promise<string>;
  /** Runs on the parsed SVG before the shared filter. */
  prepare?(root: Element): void;
  /** Runs on the parsed SVG after the shared filter, before DOMPurify. */
  finish?(root: Element): void;
  /**
   * The key the live preview reuses a sanitised result under. Without one a
   * result is never reused: Mermaid's depends on the width and media of the
   * place it is drawn in.
   */
  cacheKey?(source: string): string;
  /** Runs on the SVG element each time the sanitised result is put on the page. */
  mount?(svg: SVGSVGElement, mountId: string): void;
};
