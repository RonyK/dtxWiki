import { ApiError } from "../api/client";
import { readTreeNode, type TreeListData, type TreeNodePayload } from "../api/workspace";

export type TreeSection = TreeNodePayload["section"] & ("agent" | "context" | "library");

export type EntityRoute =
  | { kind: "page"; id: string; versionId: string | null }
  | { kind: "item"; id: string }
  | { kind: "artifact"; id: string };

export type SectionRoute =
  | { kind: "home" }
  | { kind: "create"; parentId: string | null }
  | { kind: "folder"; id: string }
  | EntityRoute;

export type SectionDetail<Detail, View> = {
  targetId: string;
  versionId?: string;
  detail: Detail;
  view: View;
};

export type SectionEntity = { id: string; workspace_id?: string };

export type TargetResolution<Detail, View> =
  | { kind: "ready"; value: SectionDetail<Detail, View> }
  | { kind: "restricted" }
  | { kind: "deleted" }
  // An artifact or pinned version may disappear while its owning item still exists.
  | { kind: "unavailable"; targetId: string | null }
  | { kind: "selectionUnavailable" };

export type SectionReadContext<Detail, View, History> = {
  workspaceId: string;
  isCurrent(): boolean;
  needHistory(): Promise<History>;
  /** Artifact readers use this after resolving the canonical item ID. */
  readPrimary(id: string): Promise<SectionDetail<Detail, View>>;
};

export type SectionReaders<Detail, View, History> = {
  readPrimary(
    ctx: Pick<SectionReadContext<Detail, View, History>, "workspaceId" | "isCurrent">,
    id: string,
  ): Promise<SectionDetail<Detail, View>>;
  readSelected?(
    ctx: SectionReadContext<Detail, View, History>,
    route: EntityRoute,
  ): Promise<SectionDetail<Detail, View> | null>;
  readHistory?(
    workspaceId: string, pageId: string, context: { previous: History | null; isCurrent(): boolean; append: boolean },
  ): Promise<History>;
};

export function entityRouteKey(route: EntityRoute): string {
  return JSON.stringify([route.kind, route.id, route.kind === "page" ? route.versionId : null]);
}

export function validateSectionEntity(entity: SectionEntity, workspaceId: string, id: string) {
  if (entity.id !== id || (entity.workspace_id !== undefined && entity.workspace_id !== workspaceId)) {
    throw new Error("The response does not match the requested target");
  }
}

class MissingPrimaryTarget extends Error {
  constructor(readonly targetId: string) {
    super("The primary target is unavailable");
  }
}

export async function resolveSectionTarget<Detail extends SectionEntity, View, History>(
  route: EntityRoute,
  ctx: Omit<SectionReadContext<Detail, View, History>, "readPrimary">,
  readers: SectionReaders<Detail, View, History>,
): Promise<TargetResolution<Detail, View>> {
  const validate = (value: SectionDetail<Detail, View>, id: string) => {
    validateSectionEntity(value.detail, ctx.workspaceId, id);
    if (value.targetId !== id) {
      throw new Error("The response does not match the canonical target");
    }
    return value;
  };
  const readPrimary = async (id: string) => {
    if (!ctx.isCurrent()) throw new Error("The target read was superseded");
    try {
      return validate(await readers.readPrimary(ctx, id), id);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) throw new MissingPrimaryTarget(id);
      throw error;
    }
  };
  const readSelected = async () => {
    if (!readers.readSelected) throw new Error("No selector reader was configured");
    try {
      return await readers.readSelected({ ...ctx, readPrimary }, route);
    } catch (error) {
      // A selector miss, or a selector the reader may not use, is decided by
      // the primary read below.
      if (error instanceof ApiError && (error.status === 404 ||
        (route.kind === "page" && (error.status === 403 || error.status === 422)))) {
        return null;
      }
      throw error;
    }
  };
  try {
    if (route.kind === "artifact" || (route.kind === "page" && route.versionId !== null)) {
      const selected = route.kind === "page" && route.versionId === "" ? null : await readSelected();
      if (selected) {
        return { kind: "ready", value: validate(selected, route.kind === "artifact" ? selected.targetId : route.id) };
      }
      if (route.kind === "artifact") return { kind: "unavailable", targetId: null };
      // History and exact version reads can miss even while the page is readable.
      await readPrimary(route.id);
      return { kind: "selectionUnavailable" };
    }
    return { kind: "ready", value: await readPrimary(route.id) };
  } catch (error) {
    if (error instanceof MissingPrimaryTarget) return { kind: "unavailable", targetId: error.targetId };
    if (error instanceof ApiError && error.status === 403) return { kind: "restricted" };
    throw error;
  }
}

export type FolderResolution =
  | { kind: "folder"; node: TreeNodePayload; source: "tree" | "direct" }
  | { kind: "restricted" }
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
  section: TreeSection,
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
      if (exc instanceof ApiError && exc.status === 403) {
        return { kind: "restricted" };
      }
      throw exc;
    }
  }
  validateSectionEntity(node, workspaceId, nodeId);
  if (node.section !== section || node.node_kind !== "folder") {
    return { kind: "notFound" };
  }
  return { kind: "folder", node, source };
}
