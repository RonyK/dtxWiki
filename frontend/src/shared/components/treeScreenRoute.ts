import { ApiError } from "../api/client";
import { readTreeNode, type TreeListData, type TreeNodePayload } from "../api/workspace";

export type FolderResolution =
  | { kind: "folder"; node: TreeNodePayload; source: "tree" | "direct" }
  | { kind: "notFound" };

/**
 * Resolves a folder route. The answered tree is the first source; a folder it
 * lacks is read directly once, and a valid answer is used as it is (its card
 * and breadcrumb), never discarded for the tree's view.
 */
export async function resolveTreeFolder(
  tree: TreeListData | undefined,
  workspaceId: string,
  nodeId: string,
  section: "agent" | "context" | "library",
): Promise<FolderResolution> {
  let node = tree?.nodes.find((candidate) => candidate.id === nodeId);
  const source = node ? "tree" : "direct";
  if (!node) {
    try {
      node = await readTreeNode(workspaceId, nodeId);
    } catch (exc) {
      if (exc instanceof ApiError && exc.status === 404) {
        return { kind: "notFound" };
      }
      throw exc;
    }
  }
  if (node.id !== nodeId || node.section !== section || node.node_kind !== "folder") {
    return { kind: "notFound" };
  }
  return { kind: "folder", node, source };
}
