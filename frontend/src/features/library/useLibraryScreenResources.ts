import {
  getLibraryCapabilities,
  listLibraryItems,
  readLibraryArtifact,
  readLibraryItem,
  readLibraryVersion,
  type LibraryArtifactPayload,
  type LibraryCapabilities,
  type LibraryItemDetail,
  type LibraryItemSummary,
  type LibraryItemVersionPayload,
} from "../../shared/api/library";
import type { TreeNodePayload } from "../../shared/api/workspace";
import { entityRouteKey, validateSectionEntity } from "../../shared/components/treeScreenRoute";
import { useTreeSection, type TreeSectionInput } from "../../shared/components/useTreeSection";
import type { Origin } from "../../shared/components/useTreeScreenResources";
import { withWorkspaceQuery, workspacePath, workspaceTargetHref } from "../../shared/lib/workspaceRoutes";

type ArtifactPin = { artifact: LibraryArtifactPayload; version: LibraryItemVersionPayload };
type LibraryExtras = { capabilities: LibraryCapabilities };
type LibrarySectionInput = TreeSectionInput<LibraryItemSummary, LibraryItemDetail, ArtifactPin | null, never, LibraryExtras>;

function itemRecord(detail: LibraryItemDetail, view: ArtifactPin | null = null) {
  return {
    targetId: detail.id,
    versionId: detail.current_version?.id ?? detail.current_version_id ?? undefined,
    detail,
    view,
  };
}

export function useLibraryScreenResources(input: Omit<LibrarySectionInput, "adapter">) {
  const { workspaceId, route } = input;
  const destinations: LibrarySectionInput["adapter"]["destinations"] = {
    home: (search) => withWorkspaceQuery(workspacePath(workspaceId, "library"), search),
    folder: (id, search) => withWorkspaceQuery(workspaceTargetHref(workspaceId, "library", id, "folder"), search),
    target: (id, search) => withWorkspaceQuery(workspaceTargetHref(workspaceId, "library", id, "item"), search),
    artifact: (id, search) => withWorkspaceQuery(workspaceTargetHref(workspaceId, "library", id, "artifact"), search),
  };
  const section = useTreeSection<LibraryItemSummary, LibraryItemDetail, ArtifactPin | null, never, LibraryExtras>({
    ...input,
    adapter: {
      section: "library",
      destinations,
      list: {
        filterKey: "items",
        pageSize: 10,
        rowId: (row: LibraryItemSummary) => row.id,
        async load(id, cursor, limit) {
          const result = await listLibraryItems(id, { limit, cursor });
          return { rows: result.data, nextCursor: result.next_cursor, hasMore: result.has_more, total: result.total };
        },
      },
      extraReads: {
        capabilities: {
          key: "capabilities",
          async load() {
            const capabilities = await getLibraryCapabilities(workspaceId);
            if (capabilities.capability_revision === "unavailable") {
              throw new Error("The Library capability response is unavailable");
            }
            return capabilities;
          },
        },
      },
      async readPrimary({ workspaceId }, id) {
        return itemRecord(await readLibraryItem(workspaceId, id));
      },
      async readSelected(ctx, selected) {
        if (selected.kind !== "artifact") return null;
        const artifact = await readLibraryArtifact(ctx.workspaceId, selected.id);
        validateSectionEntity(artifact, ctx.workspaceId, selected.id);
        if (!ctx.isCurrent()) throw new Error("The artifact read was superseded");
        const version = await readLibraryVersion(ctx.workspaceId, artifact.library_item_version_id);
        validateSectionEntity(version, ctx.workspaceId, artifact.library_item_version_id);
        const item = await ctx.readPrimary(version.library_item_id);
        return { ...item, view: { artifact, version } };
      },
      projectNodes: libraryExplorerTreeNodes,
    } satisfies LibrarySectionInput["adapter"],
  });

  function confirmItem(
    origin: Origin,
    id: string,
    detail: LibraryItemDetail | null | undefined,
    options?: { open?: boolean; expectedVersion?: string | null },
  ) {
    const pin = route.kind === "artifact" && section.target?.targetId === id ? section.target.view : null;
    const destination = route.kind === "artifact" && pin ? route : { kind: "item" as const, id };
    const complete = detail?.id === id && Array.isArray(detail.versions) && Array.isArray(detail.artifacts);
    return section.confirmedChange(origin, {
      ...section.targetChange(id),
      ...(complete ? {
        known: {
          slot: "detail",
          key: entityRouteKey(destination),
          value: { kind: "ready", value: itemRecord(detail, pin) },
          currentOnly: !options?.open && !pin,
          expectedVersion: options?.expectedVersion,
        },
      } : {}),
    });
  }

  return { ...section, destinations, confirmItem };
}

function libraryExplorerTreeNodes(nodes: TreeNodePayload[]) {
  const visibleNodes = nodes.filter(
    (node) => node.target_kind !== "library_artifact",
  );
  const visibleNodeIds = new Set(visibleNodes.map((node) => node.id));
  const visibleChildrenByParentId = new Map<string, number>();
  for (const node of visibleNodes) {
    if (!node.parent_id || !visibleNodeIds.has(node.parent_id)) {
      continue;
    }
    visibleChildrenByParentId.set(
      node.parent_id,
      (visibleChildrenByParentId.get(node.parent_id) ?? 0) + 1,
    );
  }
  return visibleNodes.map((node) => {
    const childrenCount = visibleChildrenByParentId.get(node.id) ?? 0;
    return {
      ...node,
      children_count: childrenCount,
      // Recompute has_children against the FILTERED tree: the backend value
      // counts hidden library_artifact children, so a leaf whose only children
      // are artifacts kept a stale expand caret that opened to nothing (item 21).
      has_children: childrenCount > 0,
    };
  });
}
