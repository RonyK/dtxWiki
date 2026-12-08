import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { apiErrorMessage } from "../api/client";
import { createTreeFolder, deleteTreeNode, listTreeData, updateTreeNode, type TreeNodePayload } from "../api/workspace";
import { useScreenEntryRefresh } from "../hooks/useScreenEntryRefresh";
import { copyTextWithReason, type CopyTextDetailedResult } from "../lib/copyText";
import { nodeIdForPage } from "./FolderSummaryCard";
import { treeNodeActions, type TreeRailFailure } from "./treeNodeActions";
import { TREE_EXPANDED_PARAM } from "./treeRouteState";
import {
  entityRouteKey,
  resolveSectionTarget,
  resolveTreeFolder,
  type FolderResolution,
  type SectionEntity,
  type SectionReaders,
  type SectionRoute,
  type TargetResolution,
  type TreeSection,
} from "./treeScreenRoute";
import {
  useTreeScreenResources,
  type PageWindow,
  type ReadConfigs,
  type ScreenValues,
  type Slot,
} from "./useTreeScreenResources";

type SectionResources<Detail, View, History> = {
  route: FolderResolution;
  detail: TargetResolution<Detail, View>;
  history: History;
};

type SectionExtra<Detail, View, History, Extra> = Extra & SectionResources<Detail, View, History>;
type SectionValues<Row, Detail, View, History, Extra> = ScreenValues<Row, SectionExtra<Detail, View, History, Extra>>;

type SectionExtraReads<Row, Detail, View, History, Extra> = Omit<
  ReadConfigs<SectionValues<Row, Detail, View, History, Extra>>,
  keyof SectionResources<Detail, View, History>
>;

export type TreeSectionAdapter<Row, Detail, View, History, Extra extends object> =
  SectionReaders<Detail, View, History> & {
    section: TreeSection;
    list: {
      filterKey: string;
      pageSize: number;
      rowId(row: Row): string;
      load(workspaceId: string, cursor: string | null, limit: number): Promise<PageWindow<Row>>;
    };
    extraReads: SectionExtraReads<Row, Detail, View, History, Extra>;
    projectNodes?(nodes: TreeNodePayload[]): TreeNodePayload[];
    destinations: {
      home(search: URLSearchParams): string;
      folder(id: string, search: URLSearchParams): string;
      target(id: string, search: URLSearchParams): string;
      artifact?(id: string, search: URLSearchParams): string;
    };
  };

export type TreeSectionInput<Row, Detail, View, History, Extra extends object> = {
  workspaceId: string;
  actorId: string | null;
  role: string | null;
  canEdit: boolean;
  visitKey: string;
  route: SectionRoute;
  search: URLSearchParams;
  adapter: TreeSectionAdapter<Row, Detail, View, History, Extra>;
  treeEditMessages: {
    dropReason: string;
    failureMessages: Record<TreeRailFailure, string>;
    folderParentUnavailable: string;
  };
  readArrivalNotice?(state: unknown): unknown;
  onCopyNodeLinkResult?(result: CopyTextDetailedResult): void;
};

type TreeDialog = { kind: "rename" | "move" | "delete"; node: TreeNodePayload };
const TARGET_SLOTS = ["detail", "history"] as const;
const EMPTY_SEARCH = new URLSearchParams();
const NO_NODES: TreeNodePayload[] = [];
const UNAVAILABLE_STATE = { treeSectionNotice: "unavailable" } as const;

function readUnavailableNotice(state: unknown): boolean {
  return Boolean(state && typeof state === "object" && "treeSectionNotice" in state &&
    state.treeSectionNotice === UNAVAILABLE_STATE.treeSectionNotice);
}

export function useTreeSection<Row, Detail extends SectionEntity, View, History, Extra extends object>({
  workspaceId, actorId, role, canEdit, visitKey, route, search, adapter, treeEditMessages, readArrivalNotice,
  onCopyNodeLinkResult,
}: TreeSectionInput<Row, Detail, View, History, Extra>) {
  type ExtraValues = SectionExtra<Detail, View, History, Extra>;
  type Values = SectionValues<Row, Detail, View, History, Extra>;
  const { section, list, destinations, projectNodes } = adapter;
  const location = useLocation();
  const navigate = useNavigate();
  const authorityKey = JSON.stringify([actorId, role]);
  const visit = JSON.stringify([workspaceId, authorityKey, section, visitKey]);
  const folderId = route.kind === "folder" ? route.id : null;
  const entity = route.kind === "page" || route.kind === "item" || route.kind === "artifact" ? route : null;
  const readHistory = adapter.readHistory;
  const historyId = entity?.kind === "page" && readHistory ? entity.id : null;
  const detailKey = entity ? entityRouteKey(entity) : null;
  const [railState, setRailState] = useState<{ visit: string; dialog: TreeDialog | null; error: string | null }>({
    visit, dialog: null, error: null,
  });
  const currentRail = railState.visit === visit ? railState : { visit, dialog: null, error: null };
  if (currentRail !== railState) setRailState(currentRail);

  const owner = useTreeScreenResources<Row, ExtraValues>({
    scope: { workspaceId, authorityKey, section },
    visitKey,
    entryRevealKey: JSON.stringify([route.kind, entity?.id ?? folderId]),
    entryRevealId: entity?.kind === "artifact" ? null : entity?.id ?? folderId,
    entryRevealFrom: entity?.kind === "artifact" ? "detail" : undefined,
    expandedParam: search.get(TREE_EXPANDED_PARAM),
    tree: { load: () => listTreeData(workspaceId, section) },
    list: {
      key: list.filterKey,
      pageSize: list.pageSize,
      rowId: list.rowId,
      load: (cursor, limit) => list.load(workspaceId, cursor, limit),
    },
    reads: {
      ...adapter.extraReads,
      route: {
        key: folderId,
        target: folderId,
        // A folder deleted while its route is open answers as not found.
        removed: () => ({ kind: "notFound" }),
        async load({ need, isCurrent }) {
          const tree = await need("tree").catch(() => undefined);
          if (!isCurrent() || !folderId) throw new Error("The folder read was superseded");
          return resolveTreeFolder(tree, workspaceId, folderId, section);
        },
      },
      detail: {
        key: detailKey,
        target: entity?.id,
        settlesWrites: true,
        resolvedTarget: (result) => result?.kind === "ready" ? result.value.targetId : null,
        resolvedVersion: (result) => result?.kind === "ready" ? result.value.versionId : undefined,
        removed: () => ({ kind: "deleted" }),
        async load({ need, isCurrent }) {
          if (!entity) throw new Error("No target to read");
          return resolveSectionTarget(entity, { workspaceId, isCurrent, needHistory: () => need("history") }, adapter);
        },
      },
      history: {
        key: historyId,
        target: historyId,
        settlesWrites: Boolean(readHistory),
        load: ({ isCurrent, append }, previous) => {
          if (!historyId || !readHistory) throw new Error("No History to read");
          return readHistory(workspaceId, historyId, { previous, isCurrent, append });
        },
      },
    } satisfies ReadConfigs<ScreenValues<Row, SectionResources<Detail, View, History>>> &
      SectionExtraReads<Row, Detail, View, History, Extra> as ReadConfigs<Values>,
  });

  const { records, read, refresh, captureOrigin, confirmedChange, refreshRun } = owner;
  const folder = records.route.value;
  const detail = records.detail.value;
  const target = detail?.kind === "ready" ? detail.value : null;
  const activeTargetId = target?.targetId ?? (entity?.kind !== "artifact" ? entity?.id ?? null : null);
  const loadedNodes = records.tree.value?.nodes ?? NO_NODES;
  const nodes = useMemo(() => projectNodes?.(loadedNodes) ?? loadedNodes, [loadedNodes, projectNodes]);
  const eligibleParentNodes = useMemo(() => {
    const displayedById = new Map(nodes.map((node) => [node.id, node]));
    return loadedNodes
      .filter((node) => node.section === section && node.visibility_status === "visible" && node.can_have_children)
      .map((node) => displayedById.get(node.id) ?? node);
  }, [loadedNodes, nodes, section]);
  const resolvedFolder = folder?.kind === "folder" ? folder.node : null;
  const activeFolder = resolvedFolder && (nodes.find((node) => node.id === resolvedFolder.id) ??
    projectNodes?.([resolvedFolder])[0] ?? resolvedFolder);
  const activeNodeId = activeTargetId ? nodeIdForPage(nodes, activeTargetId) : folderId;
  const activeNode = activeFolder ?? nodes.find((node) => node.id === activeNodeId);
  const createParentId = activeNode && eligibleParentNodes.some((node) => node.id === activeNode.id)
    ? activeNode.id
    : activeNode?.parent_id ?? null;
  const breadcrumbNodes = activeFolder && !nodes.some((node) => node.id === activeFolder.id)
    ? [...nodes, activeFolder]
    : nodes;
  const overviewSlots: Slot<Values>[] = ["tree", "list", ...Object.keys(adapter.extraReads) as Slot<Values>[]];

  useScreenEntryRefresh(destinations.home(EMPTY_SEARCH), () => read(overviewSlots), {
    isHome: route.kind === "home",
    queryDeps: [workspaceId, authorityKey, section, list.filterKey],
    readArrivalNotice: (state) => readUnavailableNotice(state) || readArrivalNotice?.(state),
  });

  const directFolderVisit = useRef<string | null>(null);
  const folderVisit = folderId && JSON.stringify([workspaceId, authorityKey, section, folderId]);
  useEffect(() => {
    if (directFolderVisit.current !== folderVisit) {
      directFolderVisit.current = null;
    }
    if (folderVisit && directFolderVisit.current === null && records.route.status === "ready" &&
      folder?.kind === "folder" && folder.source === "direct") {
      directFolderVisit.current = folderVisit;
      read(["tree"]);
    }
  }, [folder, folderVisit, read, records.route.status]);

  // The eviction can replace an unavailable read with a confirmed removal
  // while the reader is on its way home.
  const handledUnavailable = useRef<string | null>(null);
  const unavailableHome = destinations.home(search);
  useEffect(() => {
    if (detail?.kind !== "unavailable" && detail?.kind !== "deleted") {
      handledUnavailable.current = null;
      return;
    }
    if (handledUnavailable.current === visit) return;
    handledUnavailable.current = visit;
    if (detail.kind === "unavailable") {
      if (detail.targetId) confirmedChange(captureOrigin(), { removedTargets: [detail.targetId] });
      navigate(unavailableHome, { replace: true, state: UNAVAILABLE_STATE });
    } else {
      navigate(unavailableHome, { replace: true });
    }
  }, [captureOrigin, confirmedChange, detail, navigate, unavailableHome, visit]);

  function retryTarget() {
    read(historyId && entity?.kind === "page" && entity.versionId !== null &&
      (detail?.kind === "selectionUnavailable" || records.history.status === "error")
      ? ["history", "detail"] : ["detail"]);
  }

  function selectTarget(id: string) {
    if (entity?.kind !== "artifact" && entity?.id === id &&
      !(entity.kind === "page" && entity.versionId !== null) && records.detail.status === "error") {
      retryTarget();
      return;
    }
    navigate(destinations.target(id, search), { replace: true });
  }

  function selectNode(node: TreeNodePayload) {
    if (node.target_kind === "library_artifact" && node.target_id && destinations.artifact) {
      navigate(destinations.artifact(node.target_id, search), { replace: true });
    } else if (node.node_kind !== "folder" && node.target_id) {
      selectTarget(node.target_id);
    } else if (node.id === folderId && records.route.status === "error") {
      read(["route"]);
    } else {
      navigate(destinations.folder(node.id, search), { replace: true });
    }
  }

  function copyNodeLink(node: TreeNodePayload) {
    const path = node.node_kind === "folder" || !node.target_id
      ? destinations.folder(node.id, EMPTY_SEARCH)
      : node.target_kind === "library_artifact" && destinations.artifact
        ? destinations.artifact(node.target_id, EMPTY_SEARCH)
      : destinations.target(node.target_id, EMPTY_SEARCH);
    const href = typeof window === "undefined" ? path : `${window.location.origin}${path}`;
    return copyTextWithReason(href);
  }

  function targetChange(id: string, rereadDetail = true) {
    return {
      invalidate: ["tree", "list"] as const,
      target: { id, invalidate: TARGET_SLOTS, defer: rereadDetail ? undefined : "detail" as const },
    };
  }

  const treeEdits = treeNodeActions({
    workspaceId,
    dropReason: treeEditMessages.dropReason,
    failureMessages: treeEditMessages.failureMessages,
    clearError: () => setRailState((current) => ({ ...current, error: null })),
    showError: (error, fallback) => setRailState((current) => ({ ...current, error: apiErrorMessage(error, fallback) })),
    captureOrigin,
    confirmed: (origin, { updatedNode, renamedTargetId, revealNodeId }) => {
      confirmedChange(origin, {
        ...(renamedTargetId ? targetChange(renamedTargetId) : { invalidate: ["tree"] }),
        updatedNode,
        revealNodeId,
      });
    },
  });

  function folderParent(parentId: string | null) {
    const node = eligibleParentNodes.find((node) => node.id === parentId);
    return { node: node ?? null, valid: !parentId || Boolean(node) };
  }

  async function createFolder(input: { parentNodeId: string | null; slug?: string; title: string }) {
    const origin = captureOrigin();
    if (!folderParent(input.parentNodeId).valid) {
      throw new Error(treeEditMessages.folderParentUnavailable);
    }
    const created = await createTreeFolder(workspaceId, {
      parent_id: input.parentNodeId, section, slug: input.slug, title: input.title,
    });
    confirmedChange(origin, {
      invalidate: ["tree"],
      insertedNode: created,
      revealNodeId: created.id,
      known: {
        slot: "route",
        key: created.id,
        value: { kind: "folder", node: created, source: "direct" },
      },
    });
    if (origin.sameVisit()) navigate(destinations.folder(created.id, search), { replace: true });
  }

  async function saveNavSummary(node: TreeNodePayload, navSummary: string | null) {
    const origin = captureOrigin();
    const storedNode = loadedNodes.find((stored) => stored.id === node.id) ??
      (resolvedFolder?.id === node.id ? resolvedFolder : null);
    const updated = await updateTreeNode(workspaceId, node.id, {
      // The display projection may localize the stored title.
      display_name: storedNode?.title ?? node.title,
      nav_summary: navSummary,
    });
    confirmedChange(origin, {
      invalidate: ["tree"],
      updatedNode: updated,
      known: { slot: "route", key: updated.id, currentOnly: true, value: { kind: "folder", node: updated, source: "direct" } },
    });
  }

  async function deleteNode(node: TreeNodePayload) {
    const origin = captureOrigin();
    // A folder delete can evict an item another editor moved out after this snapshot.
    const removedNodeIds = subtreeNodeIds(loadedNodes, node.id);
    const removedTargets = loadedNodes
      .filter((stored) => removedNodeIds.has(stored.id) && stored.target_id)
      .map((stored) => stored.target_id as string);
    // The open target may sit in the subtree through any of its placements.
    const removesOpenNode = Boolean(
      (activeTargetId && removedTargets.includes(activeTargetId)) ||
      (folderId && removedNodeIds.has(folderId)),
    );
    await deleteTreeNode(workspaceId, node.id);
    confirmedChange(origin, {
      invalidate: ["tree", "list"],
      removedNodeIds: [...removedNodeIds],
      removedTargets,
    });
    if (removesOpenNode && origin.sameVisit()) navigate(destinations.home(search), { replace: true });
  }

  const dialog = canEdit ? currentRail.dialog : null;
  function closeDialog() {
    setRailState((current) => current.dialog === dialog ? { ...current, dialog: null } : current);
  }
  const openDialog = (kind: TreeDialog["kind"]) => (node: TreeNodePayload) => {
    setRailState({ ...currentRail, dialog: { kind, node } });
  };
  const moveSubtree = dialog?.kind === "move" ? subtreeNodeIds(loadedNodes, dialog.node.id) : null;

  return {
    ...owner,
    nodes,
    eligibleParentNodes,
    resolvedFolder,
    activeFolder,
    activeNodeId,
    breadcrumbNodes,
    target,
    targetChange,
    treeEdits,
    createFolder,
    folderParent,
    createParentId,
    saveNavSummary,
    selectTarget,
    selectNode,
    copyNodeLink,
    rail: {
      section,
      nodes,
      creationParentNodes: eligibleParentNodes,
      activeNodeId,
      activeTargetId,
      favoriteScope: actorId && workspaceId ? { actorId, workspaceId } : undefined,
      expandedNodeIds: [...owner.expandedIds],
      onExpandedNodeIdsChange: owner.setExpanded,
      canEdit,
      onRenameNode: canEdit ? openDialog("rename") : undefined,
      onMoveNode: canEdit ? openDialog("move") : undefined,
      onDeleteNode: canEdit ? openDialog("delete") : undefined,
      onReorderNodeAt: canEdit ? treeEdits.reorderToAnchor : undefined,
      onDropNode: canEdit ? treeEdits.moveByDrop : undefined,
      onCopyNodeLink(node: TreeNodePayload) {
        void copyNodeLink(node).then(onCopyNodeLinkResult);
      },
      onSelectTarget: selectNode,
      onRefresh() {
        const slots = [...overviewSlots];
        if (entity) slots.push(...TARGET_SLOTS);
        if (folderId) slots.push("route");
        refresh(slots);
      },
      refreshRun,
      tree: records.tree,
      retryTree: () => read(["tree"]),
      error: currentRail.error,
    },
    dialogs: {
      dialog,
      closeDialog,
      treeEdits,
      deleteNode,
      moveTargets: dialog && moveSubtree
        ? nodes.filter((node) => node.can_have_children && node.section === dialog.node.section &&
          !moveSubtree.has(node.id))
        : [],
    },
    routeContent: {
      record: entity ? records.detail : folderId ? records.route : null,
      isFolder: folderId !== null,
      notFound: folder?.kind === "notFound",
      unavailableArrival: route.kind === "home" && readUnavailableNotice(location.state),
      // A selected version that cannot be shown offers the page's default reader.
      defaultTargetHref: entity?.kind === "page" && entity.versionId !== null
        ? destinations.target(entity.id, search)
        : undefined,
      retry: entity ? retryTarget : () => read(["route"]),
    },
  };
}

export type TreeSectionController<Row, Detail extends SectionEntity, View, History, Extra extends object> =
  ReturnType<typeof useTreeSection<Row, Detail, View, History, Extra>>;

function subtreeNodeIds(nodes: TreeNodePayload[], rootId: string) {
  const children = new Map<string, string[]>();
  for (const node of nodes) {
    if (!node.parent_id) continue;
    const siblings = children.get(node.parent_id) ?? [];
    siblings.push(node.id);
    children.set(node.parent_id, siblings);
  }
  const ids = new Set([rootId]);
  for (const id of ids) {
    for (const child of children.get(id) ?? []) ids.add(child);
  }
  return ids;
}
