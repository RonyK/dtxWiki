import { useEffect, useState } from "react";

import type { TreeNodePayload } from "../api/workspace";
import { NewItemDialog, type NewItemType } from "./NewItemDialog";

export type TreeCreationInput = {
  parentNodeId: string | null;
  title: string;
  slug?: string;
};

export type TreeCreationActions = {
  page?: (input: TreeCreationInput) => Promise<void> | void;
  folder?: (input: TreeCreationInput) => Promise<void> | void;
  upload?: (files: File[], parentNodeId: string | null) => Promise<void> | void;
  uploadAccept?: string;
  typeOrder?: readonly NewItemType[];
};

type CreationRequest = {
  itemType?: NewItemType;
  parentNodeId?: string | null;
};

const DEFAULT_TYPE_ORDER: readonly NewItemType[] = ["page", "upload", "folder"];

/** One creation flow for the rail header and each node's action menu. */
export function useTreeCreation(
  actions: TreeCreationActions | undefined,
  { parentNodes, rootLabel }: { parentNodes: readonly TreeNodePayload[]; rootLabel: string },
) {
  const [request, setRequest] = useState<CreationRequest | null>(null);
  const canCreatePage = Boolean(actions?.page);
  const canCreateFolder = Boolean(actions?.folder);
  const canUpload = Boolean(actions?.upload);
  const typeOrder = actions?.typeOrder ?? DEFAULT_TYPE_ORDER;
  const availableTypes = typeOrder.filter((type) => Boolean(actions?.[type]));
  const enabled = availableTypes.length > 0;
  const parentNodeId = request?.parentNodeId ?? null;

  useEffect(() => {
    if (!enabled) setRequest(null);
  }, [enabled]);

  function open(nextRequest: CreationRequest = {}) {
    if (enabled) setRequest({ ...nextRequest });
  }

  const dialog = request && enabled ? (
    <NewItemDialog
      canCreatePage={canCreatePage}
      canCreateFolder={canCreateFolder}
      canUpload={canUpload}
      uploadAccept={actions?.uploadAccept}
      typeOrder={typeOrder}
      initialItemType={request.itemType ?? availableTypes[0]}
      initialParentId={parentNodeId ?? ""}
      parentLabel={parentNodes.find((node) => node.id === parentNodeId)?.title ?? rootLabel}
      parentNodes={parentNodes}
      rootLabel={rootLabel}
      onClose={() => setRequest((current) => current === request ? null : current)}
      onSubmit={({ itemType, ...input }) => {
        const handler = itemType === "page" ? actions?.page : actions?.folder;
        return handler?.(input);
      }}
      onPickFiles={actions?.upload}
    />
  ) : null;

  return { open, canCreatePage, canCreateFolder, canUpload, enabled, dialog };
}
