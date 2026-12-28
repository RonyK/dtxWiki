import { type CSSProperties, useLayoutEffect, useMemo, useRef, useState } from "react";

import { LOCAL_URL_PATTERN } from "./cssSafety";

let diagramMountSequence = 0;
// SVG elements whose ids have been moved. React puts the markup back as a new
// element whenever it rewrites the host's innerHTML; that one is moved again.
const mountedSvgs = new WeakSet<Element>();

/** The paper of a themed diagram, for the element around it; undefined keeps the usual one. */
export function diagramPaper(surface: string | undefined) {
  return surface ? { "--chart-surface": surface } as CSSProperties : undefined;
}

/** The theme's surface, unless the drawing says it did not take the theme. */
export function drawnSurface(svg: string, surface: string | undefined) {
  return /^[^>]*\sstyle="(?:[^"]*[;\s])?background:/.test(svg) ? undefined : surface;
}

/** Puts sanitised SVG markup on the page, with ids of this copy's own. */
export function DiagramSvg({
  className,
  onDoubleClick,
  style,
  svg,
}: {
  className: string;
  onDoubleClick?: () => void;
  style?: CSSProperties;
  svg: string;
}) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [mountId] = useState(() => {
    diagramMountSequence += 1;
    return `diagram-${diagramMountSequence}`;
  });
  const html = useMemo(() => ({ __html: svg }), [svg]);
  useLayoutEffect(() => {
    const root = hostRef.current?.querySelector("svg");
    if (root && !mountedSvgs.has(root)) {
      mountedSvgs.add(root);
      namespaceIds(root, mountId);
    }
  });
  return (
    <div
      className={className}
      dangerouslySetInnerHTML={html}
      onDoubleClick={onDoubleClick}
      ref={hostRef}
      style={style}
    />
  );
}

// Attributes whose value is a list of ids.
const ID_LIST_ATTRIBUTES = ["aria-labelledby", "aria-describedby"];

// An engine may use the same ids in every diagram (PlantUML's `ent0001`...),
// and the zoom viewer shows a second copy of the inline one. Each copy on the
// page gets its own prefix, with its references (`href="#…"`, `url(#…)`, id
// lists) moved along.
function namespaceIds(svg: SVGSVGElement, mountId: string) {
  const elements = [svg, ...Array.from(svg.querySelectorAll("*"))];
  const ids = new Map<string, string>();
  for (const element of elements) {
    const id = element.getAttribute("id");
    if (id) {
      ids.set(id, `${mountId}-${id}`);
      element.setAttribute("id", `${mountId}-${id}`);
    }
  }
  if (ids.size === 0) {
    return;
  }
  for (const element of elements) {
    for (const attribute of Array.from(element.attributes)) {
      const value = attribute.value;
      const next = movedReferences(attribute.localName, value, ids);
      if (next !== value) {
        element.setAttributeNS(attribute.namespaceURI, attribute.name, next);
      }
    }
  }
}

function movedReferences(name: string, value: string, ids: ReadonlyMap<string, string>) {
  if (name === "href" && value.startsWith("#")) {
    return `#${ids.get(value.slice(1)) ?? value.slice(1)}`;
  }
  if (ID_LIST_ATTRIBUTES.includes(name)) {
    return value.split(/\s+/).map((id) => ids.get(id) ?? id).join(" ");
  }
  return value.replace(
    LOCAL_URL_PATTERN,
    (match, quote: string, id: string) => {
      const moved = ids.get(id);
      return moved ? `url(${quote}#${moved}${quote})` : match;
    },
  );
}
