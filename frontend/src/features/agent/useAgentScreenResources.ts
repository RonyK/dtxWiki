import { useEffect, useRef } from "react";

import {
  listAgentCategories,
  listAgentChanges,
  listAgentPages,
  readAgentPage,
  type AgentCategoryEntry,
  type AgentChangeHistory,
  type AgentPageDetail,
  type AgentPageSummary,
} from "../../shared/api/agent";
import { ApiError } from "../../shared/api/client";
import { listTreeData } from "../../shared/api/workspace";
import type { TreeEditRefresh } from "../../shared/components/treeNodeActions";
import { resolveTreeFolder, type FolderResolution } from "../../shared/components/treeScreenRoute";
import {
  useTreeScreenResources,
  type ScreenChange,
  type ScreenValues,
  type Slot,
} from "../../shared/components/useTreeScreenResources";

type AgentDetailResult =
  | { kind: "ready"; page: AgentPageDetail }
  | { kind: "restricted" | "unavailable" | "versionUnavailable" };

type AgentResources = {
  categories: AgentCategoryEntry[];
  route: FolderResolution;
  detail: AgentDetailResult;
  history: AgentChangeHistory;
  editDraft: AgentPageDetail;
};

type Values = ScreenValues<AgentPageSummary, AgentResources>;
const OVERVIEW_SLOTS = ["tree", "list", "categories"] as const;
const PAGE_SLOTS = ["detail", "history"] as const;

export function agentPageChange(id: string, rereadDetail: boolean): ScreenChange<Values> {
  return {
    invalidate: ["tree", "list"],
    target: { id, invalidate: rereadDetail ? PAGE_SLOTS : ["history"] },
  };
}

/** Activation returns the page's new active detail. */
export function agentActivatedChange(page: AgentPageDetail, rereadDetail: boolean): ScreenChange<Values> {
  return {
    ...agentPageChange(page.id, rereadDetail),
    known: { slot: "detail", key: JSON.stringify([page.id, null]), value: { kind: "ready", page } },
  };
}

export function agentTreeChange(change: TreeEditRefresh): ScreenChange<Values> {
  return change.renamed
    ? agentPageChange(change.renamed.targetId, true)
    : { invalidate: ["tree"], revealNodeId: change.revealNodeId };
}

function needsDraft(detail: AgentDetailResult | null) {
  return detail?.kind === "ready" &&
    Boolean(detail.page.latest_draft_version_id &&
      detail.page.version_info?.version_id !== detail.page.latest_draft_version_id);
}

type AgentScreenInput = {
  workspaceId: string;
  authorityKey: string;
  visitKey: string;
  pageId: string | null;
  folderId: string | null;
  versionId: string | null;
  editPageId: string | null;
  expandedParam: string | null;
  onUnavailable(): void;
};

export function useAgentScreenResources({
  workspaceId,
  authorityKey,
  visitKey,
  pageId,
  folderId,
  versionId,
  editPageId,
  expandedParam,
  onUnavailable,
}: AgentScreenInput) {
  const owner = useTreeScreenResources<AgentPageSummary, AgentResources>({
    scope: { workspaceId, authorityKey, section: "agent" },
    visitKey,
    entryRevealKey: JSON.stringify([pageId, folderId]),
    expandedParam,
    entryRevealId: pageId ?? folderId,
    tree: { load: () => listTreeData(workspaceId, "agent") },
    list: {
      key: "pages",
      pageSize: 50,
      rowId: (row) => row.id,
      // The shared owner splits replacements at LIST_REQUEST_LIMIT and commits the window at once.
      load: async (cursor, limit) => {
        const result = await listAgentPages(workspaceId, { limit, cursor });
        return { rows: result.data, nextCursor: result.next_cursor, hasMore: result.has_more, total: result.total };
      },
    },
    reads: {
      categories: { key: "categories", load: () => listAgentCategories(workspaceId) },
      route: {
        key: folderId,
        target: folderId,
        async load({ need, isCurrent }) {
          const tree = await need("tree").catch(() => undefined);
          if (!isCurrent() || !folderId) {
            throw new Error("The Agent folder read was superseded");
          }
          return resolveTreeFolder(tree, workspaceId, folderId, "agent");
        },
      },
      detail: {
        key: pageId ? JSON.stringify([pageId, versionId]) : null,
        target: pageId,
        async load({ need, isCurrent }) {
          if (!pageId) {
            throw new Error("No Agent page to read");
          }
          try {
            let selector = "active";
            if (versionId) {
              let history: AgentChangeHistory;
              try {
                history = await need("history");
              } catch (error) {
                if (!(error instanceof ApiError && error.status === 404)) {
                  throw error;
                }
                // History is hidden from a reader who may not open the page;
                // the page read says whether it is restricted or gone.
                try {
                  await readAgentPage(workspaceId, pageId, "active");
                } catch (pageError) {
                  if (pageError instanceof ApiError && pageError.status === 403) {
                    return { kind: "restricted" };
                  }
                  throw pageError;
                }
                return { kind: "versionUnavailable" };
              }
              const version = history.versions.find((item) => item.version_id === versionId);
              if (!version) {
                return { kind: "versionUnavailable" };
              }
              selector = String(version.version_no);
            }
            try {
              let page = await readAgentPage(workspaceId, pageId, selector);
              if (selector === "active" && !page.version_info && page.latest_draft_version_id && isCurrent()) {
                page = await readAgentPage(workspaceId, pageId, "draft");
              }
              if (versionId && page.version_info?.version_id !== versionId) {
                return { kind: "versionUnavailable" };
              }
              return { kind: "ready", page };
            } catch (error) {
              if (error instanceof ApiError && error.status === 403) {
                return { kind: "restricted" };
              }
              throw error;
            }
          } catch (error) {
            if (error instanceof ApiError && error.status === 404) {
              return { kind: "unavailable" };
            }
            throw error;
          }
        },
      },
      history: {
        key: pageId,
        target: pageId,
        load: () => listAgentChanges(workspaceId, pageId!),
      },
      editDraft: {
        // Closing the modal disables the slot. Reopening reserves a fresh ticket.
        key: editPageId,
        target: editPageId,
        enabled: (value) => needsDraft(value("detail")),
        load: () => readAgentPage(workspaceId, editPageId!, "draft"),
      },
    },
  });

  const { records, read, captureOrigin, confirmedChange } = owner;

  const directFolderVisit = useRef<string | null>(null);
  const folderVisit = folderId ? JSON.stringify([workspaceId, authorityKey, folderId]) : null;
  const folder = records.route.value;
  useEffect(() => {
    if (directFolderVisit.current !== folderVisit && folder?.kind === "folder" && folder.source === "direct") {
      directFolderVisit.current = folderVisit;
      read(["tree"]);
    } else if (!folderVisit || !folder) {
      directFolderVisit.current = null;
    }
  }, [folder, folderVisit, read]);

  const detailResult = records.detail.value;
  useEffect(() => {
    // Only the page read decides that a page is gone: History also answers
    // 404 for a page the reader may not open.
    if (pageId && detailResult?.kind === "unavailable") {
      confirmedChange(captureOrigin(), { removedTarget: pageId });
      onUnavailable();
    }
  }, [captureOrigin, confirmedChange, detailResult, onUnavailable, pageId]);

  function retryDetail() {
    read(versionId && records.history.status === "error" ? ["history", "detail"] : ["detail"]);
  }

  function refreshFromRail() {
    const slots: Slot<Values>[] = [...OVERVIEW_SLOTS];
    if (pageId) slots.push(...PAGE_SLOTS);
    if (folderId) slots.push("route");
    owner.refresh(slots);
  }

  return {
    ...owner,
    editNeedsDraftDetail: Boolean(editPageId && needsDraft(detailResult)),
    refreshOverview: () => read(OVERVIEW_SLOTS),
    refreshFromRail,
    retryDetail,
  };
}
