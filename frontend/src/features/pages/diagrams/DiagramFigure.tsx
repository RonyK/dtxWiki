import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { Maximize2 } from "lucide-react";
import { useTranslation } from "react-i18next";

import { CodeBlockWrapper } from "../../../shared/components/CodeBlockWrapper";
import { Dialog } from "../../../shared/components/Dialog";
import { notifyMarkdownGeometryChange } from "../markdownGeometry";
import { DiagramZoomViewer } from "./DiagramZoomViewer";
import { mermaidRenderer } from "./mermaid";
import { sanitizeDiagramSvg } from "./sanitizeDiagramSvg";
import type { DiagramRenderer } from "./types";

export type DiagramSourceAnchorAttributes = {
  "data-source-line"?: number | string;
  "data-source-end-line"?: number | string;
  "data-scroll-sync-anchor"?: string;
};

type DiagramState =
  | { status: "rendering" }
  | { status: "rendered"; svg: string }
  | { status: "error"; message: string };

type DiagramFigureProps = {
  source: string;
  sourceAnchorAttributes?: DiagramSourceAnchorAttributes;
  decorateSvg?: (svg: string) => string;
};

/**
 * A diagram drawn by its renderer through the shared sanitising pipeline,
 * with the zoom viewer. `decorateSvg` may add to the sanitised SVG before it
 * is shown (the graph's static view draws its legend glyphs this way).
 */
export function DiagramFigure({
  renderer,
  source,
  sourceAnchorAttributes = {},
  decorateSvg,
}: DiagramFigureProps & { renderer: DiagramRenderer }) {
  const { t } = useTranslation("pages");
  const figureRef = useRef<HTMLElement | null>(null);
  const [state, setState] = useState<DiagramState>({ status: "rendering" });
  const [zoomOpen, setZoomOpen] = useState(false);
  const titleId = useId();
  const label = renderer.label;
  // The latest decorator, without re-rendering the diagram when only its
  // identity changes: a decorator's inputs are reflected in `source`.
  const decorateSvgRef = useRef(decorateSvg);
  useLayoutEffect(() => {
    decorateSvgRef.current = decorateSvg;
  }, [decorateSvg]);

  useEffect(() => {
    let canceled = false;
    setState({ status: "rendering" });
    void renderer
      .render(source, { placeWidth: diagramContentWidth(figureRef.current) })
      .then((markup) => sanitizeDiagramSvg(markup, renderer))
      .then((svg) => {
        if (!canceled) {
          const decorate = decorateSvgRef.current;
          setState({ status: "rendered", svg: decorate ? decorate(svg) : svg });
        }
      })
      .catch((error: unknown) => {
        if (!canceled) {
          setState({
            status: "error",
            message: error instanceof Error ? error.message : `Invalid ${label} diagram`,
          });
        }
      });
    return () => {
      canceled = true;
    };
  }, [label, renderer, source]);

  useLayoutEffect(() => {
    notifyMarkdownGeometryChange(figureRef.current);
  }, [state.status]);

  if (state.status === "rendered") {
    return (
      <>
        <figure
          {...sourceAnchorAttributes}
          className="diagram-figure diagram-figure-rendered"
          ref={figureRef}
        >
          <div className="diagram-figure-toolbar">
            <button
              aria-expanded={zoomOpen}
              aria-haspopup="dialog"
              aria-label={t("diagram.expand", {
                defaultValue: "Expand {{label}} diagram",
                label,
              })}
              className="diagram-figure-zoom-trigger icon-button"
              type="button"
              onClick={() => setZoomOpen(true)}
            >
              <Maximize2 size={14} aria-hidden="true" />
            </button>
          </div>
          <div className="diagram-figure-viewport">
            <div
              className="diagram-figure-svg"
              dangerouslySetInnerHTML={{ __html: state.svg }}
              onDoubleClick={() => setZoomOpen(true)}
            />
          </div>
        </figure>
        {zoomOpen ? (
          <Dialog
            className="zoom-viewer-panel"
            labelledBy={titleId}
            onClose={() => setZoomOpen(false)}
          >
            <h2 className="visually-hidden" id={titleId}>
              {t("diagram.viewerTitle", { defaultValue: "Diagram viewer" })}
            </h2>
            <DiagramZoomViewer
              label={label}
              svg={state.svg}
              onClose={() => setZoomOpen(false)}
            />
          </Dialog>
        ) : null}
      </>
    );
  }

  if (state.status === "error") {
    return (
      <figure
        {...sourceAnchorAttributes}
        className="diagram-figure diagram-figure-error"
        ref={figureRef}
      >
        <figcaption>
          {t("diagram.renderFailed", {
            defaultValue: "{{label}} diagram could not be rendered.",
            label,
          })}
        </figcaption>
        <CodeBlockWrapper code={source} language={label}>
          <pre>
            <code>{source}</code>
          </pre>
        </CodeBlockWrapper>
      </figure>
    );
  }

  return (
    <figure
      {...sourceAnchorAttributes}
      className="diagram-figure diagram-figure-loading"
      ref={figureRef}
    >
      <figcaption>
        {t("diagram.rendering", {
          defaultValue: "Rendering {{label}} diagram…",
          label,
        })}
      </figcaption>
    </figure>
  );
}

/** A Mermaid diagram, for views that draw generated Mermaid source. */
export function MermaidDiagram(props: DiagramFigureProps) {
  return <DiagramFigure renderer={mermaidRenderer} {...props} />;
}

// The width a diagram is shown in: inside the figure's padding, or inside the
// rendered figure's scroll viewport. 0 when the figure is not laid out.
function diagramContentWidth(figure: HTMLElement | null) {
  const box = figure?.querySelector<HTMLElement>(".diagram-figure-viewport") ?? figure;
  if (!box) {
    return 0;
  }
  const style = getComputedStyle(box);
  const padding = (Number.parseFloat(style.paddingLeft) || 0)
    + (Number.parseFloat(style.paddingRight) || 0);
  return Math.max(0, box.clientWidth - padding);
}
