import { useContext, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { Maximize2 } from "lucide-react";
import { useTranslation } from "react-i18next";

import { CodeBlockWrapper } from "../../../shared/components/CodeBlockWrapper";
import { Dialog } from "../../../shared/components/Dialog";
import { notifyMarkdownGeometryChange } from "../markdownGeometry";
import { DiagramSvg, diagramPaper, drawnSurface } from "./DiagramSvg";
import { DiagramZoomViewer } from "./DiagramZoomViewer";
import { LiveDiagramPreviewContext } from "./liveDiagramPreview";
import {
  type DiagramRendererConfig,
  loadDiagramModule,
  useDiagramRenderer,
} from "./registry";
import { sanitizeDiagramSvg } from "./sanitizeDiagramSvg";
import {
  cacheDiagramSvg,
  cachedDiagramSvg,
  cancelDiagramRender,
  DiagramRenderSuperseded,
  requestDiagramRender,
} from "./scheduler";
import type { DiagramColours } from "./types";

export type DiagramSourceAnchorAttributes = {
  "data-source-line"?: number | string;
  "data-source-end-line"?: number | string;
  "data-scroll-sync-anchor"?: string;
};

// `pending`: the live preview keeps showing the last result, marked, until the
// newer source has rendered. A result keeps the paper it was drawn for.
type DiagramState =
  | { status: "rendering" }
  | { status: "rendered"; svg: string; surface: string | undefined; pending: boolean }
  | { status: "error"; source: string; pending: boolean };

type DiagramFigureProps = {
  source: string;
  sourceAnchorAttributes?: DiagramSourceAnchorAttributes;
  decorateSvg?: (svg: string) => string;
};

/**
 * A diagram drawn by its renderer through the shared sanitising pipeline,
 * with the zoom viewer. `decorateSvg` may add to the sanitised SVG (the
 * graph's static view draws its legend glyphs this way); what it returns
 * crosses the same filter again before it is shown.
 */
export function DiagramFigure({
  renderer,
  source,
  sourceAnchorAttributes = {},
  decorateSvg,
}: DiagramFigureProps & { renderer: DiagramRendererConfig }) {
  const { t } = useTranslation("pages");
  const livePreview = useContext(LiveDiagramPreviewContext);
  const { label, module_url: moduleUrl, renderer_id: rendererId } = renderer;
  // Compared by its colours: every answer of the server is a new object.
  const theme = JSON.stringify(renderer.theme);
  const surface = renderer.theme?.surface;
  const figureRef = useRef<HTMLElement | null>(null);
  // The latest decorator, without re-rendering the diagram when only its
  // identity changes: a decorator's inputs are reflected in `source`.
  const decorateSvgRef = useRef(decorateSvg);
  const [state, setState] = useState<DiagramState>(() => {
    const svg = livePreview ? cachedDiagramSvg(resultKey(moduleUrl, theme, source)) : undefined;
    return svg === undefined
      ? { status: "rendering" }
      : {
        status: "rendered",
        svg: decorated(svg, decorateSvg, label),
        surface: drawnSurface(svg, surface),
        pending: false,
      };
  });
  const [zoomOpen, setZoomOpen] = useState(false);
  const titleId = useId();
  // The scheduler's handle for this figure's waiting render.
  const [owner] = useState(() => ({}));
  const shownRef = useRef(false);
  useLayoutEffect(() => {
    decorateSvgRef.current = decorateSvg;
  }, [decorateSvg]);
  useLayoutEffect(() => {
    shownRef.current ||= state.status !== "rendering";
  }, [state.status]);

  useEffect(() => {
    const show = (svg: string) =>
      setState({
        status: "rendered",
        svg: decorated(svg, decorateSvgRef.current, label),
        surface: drawnSurface(svg, surface),
        pending: false,
      });
    // Only the live preview reuses results: it mounts a figure again whenever
    // a block is added above it. A reader renders afresh, so a diagram that
    // draws the date or a random value shows it as of now.
    const cached = livePreview
      ? cachedDiagramSvg(resultKey(moduleUrl, theme, source))
      : undefined;
    if (cached !== undefined) {
      show(cached);
      return;
    }
    let canceled = false;
    const sanitize = (markup: string) => sanitizeDiagramSvg(markup, label);
    const render = async () => {
      const plugin = await loadDiagramModule(rendererId, moduleUrl).catch((error: unknown) => {
        // Reported as Vite reports a chunk that is gone after an update: the
        // app opens the page again (preloadRecovery.ts). A figure the reader
        // has left must not do that to the page they are on now.
        if (!canceled) {
          window.dispatchEvent(new Event("vite:preloadError", { cancelable: true }));
        }
        throw error;
      });
      const svg = sanitize(await plugin.render(source, {
        placeWidth: diagramContentWidth(figureRef.current),
        theme: JSON.parse(theme) as DiagramColours | null,
        sanitize,
      }));
      if (livePreview && plugin.cacheable) {
        cacheDiagramSvg(resultKey(moduleUrl, theme, source), svg);
      }
      return svg;
    };
    let result: Promise<string>;
    if (livePreview) {
      setState((current) => current.status === "rendering" ? current : { ...current, pending: true });
      // A figure's first render does not wait for the editor to be still.
      result = requestDiagramRender(rendererId, owner, shownRef.current, render);
    } else {
      setState({ status: "rendering" });
      result = render();
    }
    result
      .then((svg) => {
        if (!canceled) {
          show(svg);
        }
      })
      .catch((error: unknown) => {
        if (!canceled && !(error instanceof DiagramRenderSuperseded)) {
          setState({ status: "error", source, pending: false });
          // The error has no zoom viewer; a later result must not reopen it.
          setZoomOpen(false);
        }
      });
    return () => {
      canceled = true;
      if (livePreview) {
        cancelDiagramRender(owner);
      }
    };
  }, [label, livePreview, moduleUrl, owner, rendererId, source, surface, theme]);

  // Every committed result can change the figure's height, also when it
  // replaces another result.
  useLayoutEffect(() => {
    notifyMarkdownGeometryChange(figureRef.current);
  }, [state]);

  const pendingMark = state.status !== "rendering" && state.pending ? (
    <span className="diagram-figure-pending" role="status">
      {t("diagram.updating", { defaultValue: "Updating…" })}
    </span>
  ) : null;

  if (state.status === "rendered") {
    return (
      <>
        <figure
          {...sourceAnchorAttributes}
          aria-busy={state.pending || undefined}
          className="diagram-figure diagram-figure-rendered"
          ref={figureRef}
          style={diagramPaper(state.surface)}
        >
          <div className="diagram-figure-toolbar">
            {pendingMark}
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
            <DiagramSvg
              className="diagram-figure-svg"
              svg={state.svg}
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
              surface={state.surface}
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
        aria-busy={state.pending || undefined}
        className="diagram-figure diagram-figure-error"
        ref={figureRef}
      >
        <figcaption>
          {t("diagram.renderFailed", {
            defaultValue: "{{label}} diagram could not be rendered.",
            label,
          })}
        </figcaption>
        {pendingMark}
        <CodeBlockWrapper code={state.source} language={label}>
          <pre>
            <code>{state.source}</code>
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

function resultKey(moduleUrl: string, theme: string, source: string) {
  return `${moduleUrl}\u0000${theme}\u0000${source}`;
}

function decorated(
  svg: string,
  decorate: ((svg: string) => string) | undefined,
  label: string,
) {
  return decorate ? sanitizeDiagramSvg(decorate(svg), label) : svg;
}

/**
 * A diagram in `language`, for views that write its source themselves. The
 * source shows while the workspace has no renderer for it.
 */
export function LanguageDiagram({
  language,
  ...props
}: DiagramFigureProps & { language: string }) {
  const renderer = useDiagramRenderer(language);
  return renderer ? (
    <DiagramFigure key={renderer.renderer_id} renderer={renderer} {...props} />
  ) : (
    <CodeBlockWrapper code={props.source} language={language}>
      <pre>
        <code>{props.source}</code>
      </pre>
    </CodeBlockWrapper>
  );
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
