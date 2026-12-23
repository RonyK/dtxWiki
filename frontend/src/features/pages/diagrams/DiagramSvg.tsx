import { useLayoutEffect, useMemo, useRef, useState } from "react";

import type { DiagramRenderer } from "./types";

let diagramMountSequence = 0;
// SVG elements the mount hook has run on. React puts the markup back as a new
// element whenever it rewrites the host's innerHTML; that one runs it again.
const mountedSvgs = new WeakSet<Element>();

/**
 * Puts sanitised SVG markup on the page and runs the renderer's `mount` hook
 * on it, with an id of this copy's own.
 */
export function DiagramSvg({
  className,
  mount,
  onDoubleClick,
  svg,
}: {
  className: string;
  mount: DiagramRenderer["mount"];
  onDoubleClick?: () => void;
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
    if (mount && root && !mountedSvgs.has(root)) {
      mountedSvgs.add(root);
      mount(root, mountId);
    }
  });
  return (
    <div
      className={className}
      dangerouslySetInnerHTML={html}
      onDoubleClick={onDoubleClick}
      ref={hostRef}
    />
  );
}
