/** The renderer contract this app speaks (`contract` in plugin.json and the module). */
export const DIAGRAM_CONTRACT = 1;

/** The colours a theme gives a renderer, each one `#rrggbb`. */
export type DiagramColours = {
  surface: string;
  ink: string;
  line: string;
  border: string;
  node: string;
  nodeAlt: string;
  cluster: string;
  clusterBorder: string;
  note: string;
  noteBorder: string;
  noteInk: string;
  series: string[];
};

/** What a renderer is given for one drawing. */
export type RenderEnv = {
  /** The figure's content width in px; 0 when it is not laid out. */
  placeWidth: number;
  /** The workspace's theme for this renderer; null keeps the renderer's own look. */
  theme: DiagramColours | null;
  /** The theme options the plugin declares, all filled in. */
  options: Record<string, string | number | boolean>;
  /**
   * The filter every result crosses before it is shown. A renderer that puts
   * its own SVG on the page to measure it passes it through here first.
   */
  sanitize(svg: string): string;
};

/**
 * What a diagram plugin's entry module exports as its default. The renderer
 * does all of its own work on the SVG and returns it finished: nothing of it
 * runs after sanitizeDiagramSvg, the last step before a result is shown.
 */
export type DiagramModule = {
  contract: typeof DIAGRAM_CONTRACT;
  /** Source to finished SVG markup, not yet sanitised. Throws on failure. */
  render(source: string, env: RenderEnv): Promise<string>;
  /**
   * The same source always draws the same SVG, so the live preview may reuse a
   * result. Mermaid's depends on the width and media of the place it is drawn in.
   */
  cacheable?: boolean;
};
