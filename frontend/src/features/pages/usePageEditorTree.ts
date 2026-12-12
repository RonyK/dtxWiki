import { useCallback } from "react";

import { listTreeData, type TreeNodePayload } from "../../shared/api/workspace";
import { useTreeScreenResources } from "../../shared/components/useTreeScreenResources";

const NO_NODES: TreeNodePayload[] = [];

export function findPrimaryContextPageNode(nodes: readonly TreeNodePayload[], pageId: string | null | undefined) {
  return nodes.find((node) => node.target_kind === "context_page" && node.target_id === pageId && node.primary_placement);
}

/** The editor shares the tree reads but keeps its own rail expansion and draft lifecycle. */
export function usePageEditorTree(workspaceId: string | null, authorityKey: string, visitKey: string) {
  const { records: { tree }, read, refresh: refreshResources, refreshRun } = useTreeScreenResources<never, object>({
    scope: { workspaceId: workspaceId ?? "", authorityKey, section: "context" },
    visitKey,
    expandedParam: null,
    entryRevealId: null,
    persistExpansion: false,
    reads: {},
    tree: {
      enabled: Boolean(workspaceId),
      load: () => listTreeData(workspaceId ?? "", "context"),
    },
    list: {
      key: null,
      pageSize: 1,
      rowId: (row) => row,
      load: async () => ({ rows: [], nextCursor: null, hasMore: false, total: null }),
    },
  });
  const reread = useCallback(() => void read(["tree"]), [read]);
  const refresh = useCallback(() => refreshResources(["tree"]), [refreshResources]);

  return {
    nodes: tree.value?.nodes ?? NO_NODES,
    status: tree.status,
    error: tree.error,
    hasTree: tree.value !== null,
    reread,
    refresh,
    refreshRun,
  };
}
