import {
  moveTreeNode,
  reorderTreeNodeAt,
  updateTreeNode,
  type TreeNodePayload,
} from "../api/workspace";
import type { TreeRefreshOptions } from "./useTreeRefresh";

export type TreeRailFailure = "move" | "reorder";

/**
 * What a tree edit changed beyond the tree itself. A move reveals the path
 * above the moved node, read from the server's answer so it holds even when
 * another actor moved the destination meanwhile. Renaming a page renames it
 * in the section's list and in its open view too, so the screen also gets the
 * renamed node as the server answered it.
 */
export type TreeEditRefresh = TreeRefreshOptions & {
  renamed?: TreeNodePayload;
};

/**
 * The nodes a delete removes: the node and everything below it, plus the
 * pages and items they point at, which the server archives with them.
 */
export function deletedSubtree(nodes: TreeNodePayload[], rootNodeId: string) {
  const nodeIds = new Set([rootNodeId]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const node of nodes) {
      if (node.parent_id && nodeIds.has(node.parent_id) && !nodeIds.has(node.id)) {
        nodeIds.add(node.id);
        changed = true;
      }
    }
  }
  const targetIds = new Set(
    nodes.flatMap((node) =>
      nodeIds.has(node.id) && node.target_id ? [node.target_id] : [],
    ),
  );
  return { nodeIds, targetIds };
}

/** `items` without the deleted targets; the same array when none was listed. */
export function withoutDeletedTargets<T extends { id: string }>(
  items: T[],
  targetIds: Set<string>,
): T[] {
  const kept = items.filter((item) => !targetIds.has(item.id));
  return kept.length === items.length ? items : kept;
}

/**
 * The tree edits every TreeRail screen offers: rename, the Move dialog, and
 * the rail's drag and drop and Move up/down.
 *
 * A tree edit only changes the tree: the screen refreshes the tree and keeps
 * what it shows. `refresh` therefore receives no node to select, only what
 * else the edit changed.
 */
export function treeNodeActions({
  workspaceId,
  dropReason,
  failureMessages,
  clearError,
  showError,
  refresh,
}: {
  workspaceId: string | null | undefined;
  /** Audit reason recorded for a drag-and-drop move. */
  dropReason: string;
  /** Banner fallback for a failed rail action. */
  failureMessages: Record<TreeRailFailure, string>;
  clearError: () => void;
  showError: (error: unknown, fallback: string) => void;
  refresh: (change: TreeEditRefresh) => Promise<void> | void;
}) {
  async function write(
    request: (workspaceId: string) => Promise<TreeNodePayload>,
    change: (node: TreeNodePayload) => TreeEditRefresh,
  ) {
    if (!workspaceId) {
      return;
    }
    clearError();
    await refresh(change(await request(workspaceId)));
  }

  // Dialog actions let failures reach the dialog, which stays open. Rail
  // actions report them in the screen's banner and rethrow, so the rail's live
  // region announces a failed move rather than a landing.
  async function reported(failure: TreeRailFailure, action: () => Promise<void>) {
    try {
      await action();
    } catch (exc) {
      showError(exc, failureMessages[failure]);
      throw exc;
    }
  }

  function rename(node: TreeNodePayload, displayName: string) {
    return write(
      (id) => updateTreeNode(id, node.id, { display_name: displayName }),
      (renamed) => ({ refreshOverview: renamed.target_id !== null, renamed }),
    );
  }

  function moveToParent(node: TreeNodePayload, newParentId: string, reason: string) {
    return write(
      (id) =>
        moveTreeNode(id, {
          new_parent_id: newParentId,
          node_id: node.id,
          ...(reason.trim() ? { reason: reason.trim() } : {}),
        }),
      (moved) => ({
        revealNodeIds: moved.breadcrumb
          .map((entry) => entry.id)
          .filter((nodeId) => nodeId !== moved.id),
      }),
    );
  }

  function moveByDrop(node: TreeNodePayload, newParentNode: TreeNodePayload) {
    return reported("move", () => moveToParent(node, newParentNode.id, dropReason));
  }

  // The anchor row was visible when the node was dropped beside it, so the
  // folders above the landing place are open already. Expanding nothing also
  // keeps any folder the actor collapsed while the request was pending.
  function reorderToAnchor(
    node: TreeNodePayload,
    anchorNode: TreeNodePayload,
    placement: "before" | "after",
  ) {
    return reported("reorder", () =>
      write(
        (id) => reorderTreeNodeAt(id, node.id, anchorNode.id, placement),
        () => ({}),
      ),
    );
  }

  return { rename, moveToParent, moveByDrop, reorderToAnchor };
}
