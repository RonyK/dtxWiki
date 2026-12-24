/** What a renderer is given for one drawing. */
export type DiagramEnv = {
  /** The figure's content width in px; 0 when it is not laid out. */
  placeWidth: number;
  /**
   * The filter every result crosses before it is shown. A renderer that puts
   * its own SVG on the page to measure it passes it through here first.
   */
  sanitize(svg: string): string;
};

/**
 * One diagram language. The renderer does all of its own work on the SVG and
 * returns it finished: nothing of it runs after sanitizeDiagramSvg, the last
 * step before a result is shown.
 */
export type DiagramRenderer = {
  /** Fence languages, lower case: `language-<name>` on the code element. */
  languages: readonly string[];
  /** The name shown on the figure's controls and its error. */
  label: string;
  /** Source to finished SVG markup, not yet sanitised. Throws on failure. */
  render(source: string, env: DiagramEnv): Promise<string>;
  /**
   * The same source always draws the same SVG, so the live preview may reuse a
   * result. Mermaid's depends on the width and media of the place it is drawn in.
   */
  cacheable?: boolean;
};
