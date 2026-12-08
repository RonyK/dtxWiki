import type { Origin } from "./useTreeScreenResources";
import {
  moveTreeNode,
  reorderTreeNodeAt,
  updateTreeNode,
  type TreeNodePayload,
} from "../api/workspace";

export type TreeRailFailure = "move" | "reorder";

export type TreeEditRefresh = {
  updatedNode?: TreeNodePayload;
  renamedTargetId?: string;
  revealNodeId?: string;
};

// A Library item keeps its own title when its placement is renamed.
const RENAMED_WITH_NODE = new Set(["context_page", "agent_page", "ask_session"]);

type TreeEditOptions = {
  workspaceId: string | null | undefined;
  /** Audit reason recorded for a drag-and-drop move. */
  dropReason: string;
  /** Banner fallback for a failed rail action. */
  failureMessages: Record<TreeRailFailure, string>;
  clearError: () => void;
  showError: (error: unknown, fallback: string) => void;
} & (
  | {
      /** Screens that refresh themselves: the edit waits for the refresh. */
      refresh: (change: TreeEditRefresh) => Promise<void> | void;
      captureOrigin?: never;
      confirmed?: never;
    }
  | {
      /**
       * Screens whose resources have one owner: the edit ends once the server
       * confirms it and the owner records what it changed. A later read
       * failure is that read's error, not the edit's.
       */
      refresh?: never;
      captureOrigin: () => Origin;
      confirmed: (origin: Origin, change: TreeEditRefresh) => void;
    }
);

/**
 * The tree edits every TreeRail screen offers: rename, the Move dialog, and
 * the rail's drag and drop and Move up/down.
 *
 * A tree edit only changes the tree: the screen refreshes the tree and keeps
 * what it shows. The screen therefore receives no node to select, only what
 * else the edit changed.
 */
export function treeNodeActions(options: TreeEditOptions) {
  const { workspaceId, dropReason, failureMessages, clearError, showError } = options;

  async function write(
    request: (workspaceId: string) => Promise<TreeNodePayload>,
    change: (node: TreeNodePayload) => TreeEditRefresh,
  ) {
    if (!workspaceId) {
      return;
    }
    clearError();
    if (options.captureOrigin) {
      const origin = options.captureOrigin();
      const node = await request(workspaceId);
      options.confirmed(origin, change(node));
      return;
    }
    const node = await request(workspaceId);
    await options.refresh(change(node));
  }

  // Dialog actions let failures reach the dialog, which stays open. Rail
  // actions report them in the screen's banner and rethrow, so the rail's live
  // region announces a failed move rather than a landing.
  // A failure that ends after the actor moved on is not shown on the new
  // visit; the rail still announces it.
  async function reported(failure: TreeRailFailure, action: () => Promise<void>) {
    const origin = options.captureOrigin?.();
    try {
      await action();
    } catch (exc) {
      if (!origin || origin.sameVisit()) {
        showError(exc, failureMessages[failure]);
      }
      throw exc;
    }
  }

  function rename(node: TreeNodePayload, displayName: string) {
    return write(
      (id) => updateTreeNode(id, node.id, { display_name: displayName }),
      (updatedNode) => ({
        updatedNode,
        renamedTargetId: updatedNode.target_kind && RENAMED_WITH_NODE.has(updatedNode.target_kind)
          ? updatedNode.target_id ?? undefined
          : undefined,
      }),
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
      (moved) => ({ revealNodeId: moved.id }),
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

/** Match the server's sibling order for rendering and anchor actions. */
export function compareTreeSiblings(left: TreeNodePayload, right: TreeNodePayload) {
  const compare = (a: string, b: string) => a < b ? -1 : a > b ? 1 : 0;
  return compare(left.sort_key, right.sort_key) || compare(left.title, right.title) || compare(left.id, right.id);
}

export function replaceTreeNode(nodes: TreeNodePayload[], updated: TreeNodePayload) {
  return nodes.map((node) => node.id === updated.id ? updated : node);
}
