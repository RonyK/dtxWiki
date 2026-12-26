import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { readWorkspaceDiagrams } from "../../../shared/api/workspace";
import { useWorkspaceContext } from "../../../shared/workspace/WorkspaceContext";
import {
  type DiagramRendererConfig,
  type DiagramRenderers,
  DiagramRenderersContext,
} from "./registry";

/**
 * Gives every signed-in view the diagram renderers of the active workspace. An
 * address names a workspace before the session is known, so nothing is read
 * until `signedIn`.
 */
export function WorkspaceDiagrams({
  children,
  signedIn,
}: {
  children: ReactNode;
  signedIn: boolean;
}) {
  const { selectedId } = useWorkspaceContext();
  const [loaded, setLoaded] = useState<{
    workspaceId: string;
    list: readonly DiagramRendererConfig[];
  } | null>(null);
  // The latest request; an earlier one that answers late is dropped.
  const reading = useRef<{ workspaceId: string } | null>(null);
  const selected = useRef(selectedId);

  const reload = useCallback((changed = false) => {
    // A change can finish saving after the reader moved to another workspace,
    // and one made for the whole server applies there too.
    const workspaceId = changed ? selected.current : selectedId;
    if (
      !signedIn
      || !workspaceId
      || (!changed && reading.current?.workspaceId === workspaceId)
    ) {
      return;
    }
    const request = { workspaceId };
    reading.current = request;
    if (changed) {
      // Were this read to fail, the next fence shown would ask again.
      setLoaded(null);
    }
    readWorkspaceDiagrams(workspaceId)
      .then((list) => {
        if (reading.current === request) {
          setLoaded({ workspaceId, list });
        }
      })
      // Diagrams show their source; the next fence shown asks again.
      .catch(() => undefined)
      .finally(() => {
        if (reading.current === request) {
          reading.current = null;
        }
      });
  }, [selectedId, signedIn]);

  useEffect(() => {
    selected.current = selectedId;
    reload();
  }, [reload, selectedId]);

  const value = useMemo<DiagramRenderers>(() => ({
    list: loaded?.workspaceId === selectedId ? loaded.list : null,
    reload,
  }), [loaded, reload, selectedId]);

  return (
    <DiagramRenderersContext.Provider value={value}>{children}</DiagramRenderersContext.Provider>
  );
}
