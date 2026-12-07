import { inputTextError, textInputLimit } from "../../shared/lib/inputPolicy";
import type { TFunction } from "i18next";
import {
  Bot,
  Eye,
  EyeOff,
  FileText,
  Power,
  RefreshCw,
  RotateCcw,
  Settings2,
  ShieldAlert,
} from "lucide-react";
import type { FormEvent } from "react";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Link,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import { useTranslation } from "react-i18next";

import { NotFoundScreen } from "../errors/NotFoundScreen";
import {
  activateAgentPage,
  createAgentPageDraft,
  diffAgentPageVersions,
  listAgentPageBundles,
  restoreAgentPageVersion,
  updateAgentPageDraft,
} from "../../shared/api/agent";
import type {
  AgentChangeHistory,
  AgentCategoryEntry,
  AgentPageDraftPayload,
  AgentPageDraftResult,
  AgentPageDetail,
  AgentPageBundleSummary,
  AgentPageSummary,
  AgentVersionEntry,
} from "../../shared/api/agent";
import {
  createTreeFolder,
  deleteTreeNode,
  fetchTreeNodeIndexPreview,
  updateTreeNode,
} from "../../shared/api/workspace";
import {
  FolderSummaryCard,
  nodeIdForPage,
} from "../../shared/components/FolderSummaryCard";
import { TreeIndexPreview } from "../../shared/components/TreeIndexPreview";
import { isSemanticSectionRoot } from "../../shared/components/treeSectionRoot";
import { apiErrorMessage } from "../../shared/api/client";
import type {
  TreeNodePayload,
} from "../../shared/api/workspace";
import { isEditorRole } from "../../shared/workspace/permissions";
import { useOptionalAuth } from "../../shared/auth/AuthContext";
import { useOptionalWorkspaceContext } from "../../shared/workspace/WorkspaceContext";
import { AdvancedSection } from "../../shared/components/AdvancedSection";
import { AvatarWithTimestamp } from "../../shared/components/Avatar";
import { Breadcrumbs } from "../../shared/components/Breadcrumbs";
import { CountChip } from "../../shared/components/CountChip";
import { ListPanelHeader } from "../../shared/components/ListPanelHeader";
import { Dialog } from "../../shared/components/Dialog";
import {
  HistoryActionButton,
  HistoryCard,
  HistoryChangesButton,
  HistoryChangesUnavailable,
  HistoryLineDelta,
} from "../../shared/components/HistoryCard";
import { HistoryDiffDialog } from "../../shared/components/HistoryDiffDialog";
import { HistoryGraphList } from "../../shared/components/HistoryGraphList";
import { useVersionPairDiff } from "../../shared/hooks/useVersionPairDiff";
import {
  buildHistoryGraph,
  type HistoryGraphRow,
} from "../../shared/lib/historyGraph";
import {
  changesPairFor,
  normalizeVersionPair,
  type VersionPair,
} from "../../shared/lib/historyVersionPair";
import { agentHistoryNodes } from "./agentHistory";
import { FAB } from "../../shared/components/FAB";
import { NewItemDialog } from "../../shared/components/NewItemDialog";
import { ReaderTabs } from "../../shared/components/ReaderTabs";
import { RouteLoading } from "../../shared/components/RouteLoading";
import { StatusBanner } from "../../shared/components/StatusBanner";
import { StatusPill } from "../../shared/components/StatusPill";
import {
  DeleteTreeNodeDialog,
  MoveTreeNodeDialog,
  RenameTreeNodeDialog,
} from "../../shared/components/TreeNodeActionDialogs";
import { TreeRail } from "../../shared/components/TreeRail";
import { treeNodeActions } from "../../shared/components/treeNodeActions";
import { WorkspaceLayout } from "../../shared/components/WorkspaceLayout";
import { targetBreadcrumbs } from "../../shared/components/treeBreadcrumbs";
import {
  TREE_EXPANDED_PARAM,
  TREE_VERSION_PARAM,
  updateTreeSearchParams,
} from "../../shared/components/treeRouteState";
import type { ReadState } from "../../shared/components/useTreeScreenResources";
import { agentActivatedChange, agentPageChange, agentTreeChange, useAgentScreenResources } from "./useAgentScreenResources";
import { useScreenEntryRefresh } from "../../shared/hooks/useScreenEntryRefresh";
import { formatVersionTimestamp } from "../../shared/lib/datetime";
import { domainLabel, humanizeEnum } from "../../shared/lib/domainLabel";
import { normalizeSlugInput, slugify } from "../../shared/text/slug";
import {
  useRouteWorkspaceId,
  useWorkspaceRoute,
  withWorkspaceQuery,
  workspacePath,
  workspaceTargetHref,
} from "../../shared/lib/workspaceRoutes";
import { ArtifactChatsSection } from "../mcp-chats/ArtifactChatsSection";
import { MarkdownView } from "../pages/MarkdownView";
import {
  AGENT_TEMPLATES,
  BLANK_TEMPLATE_ID,
  findAgentTemplate,
} from "./agentTemplates";

const VISIBLE_CATEGORIES = ["agent_guide", "persona", "skill", "memory"];
const ADVANCED_CATEGORIES: string[] = [];
const SENSITIVE_CATEGORIES = new Set(["agent_guide", "memory"]);
const AGENT_PAGE_CATEGORIES = [...VISIBLE_CATEGORIES, ...ADVANCED_CATEGORIES];
const SENSITIVITY_OPTIONS: AgentPageDraftPayload["sensitivity"][] = [
  "workspace",
  "private",
  "public",
  "secret_candidate",
];

type AgentReaderTab = "view" | "history" | "bundle" | "activity";
type AgentArrival = { agentNotice?: string; restoreNotice?: string };
type TreeDialog = { kind: "rename" | "move" | "delete"; node: TreeNodePayload; visit: string };

export function AgentScreen() {
  const { t } = useTranslation("agent");
  const auth = useOptionalAuth();
  const workspaceContext = useOptionalWorkspaceContext();
  const workspaceRoute = useWorkspaceRoute();
  const routeWorkspaceId = useRouteWorkspaceId();
  const routeWorkspace = (workspaceContext?.workspaces ?? []).find(
    (workspace) => workspace.id === routeWorkspaceId,
  ) ?? (workspaceContext?.selectedWorkspace?.id === routeWorkspaceId
    ? workspaceContext.selectedWorkspace
    : null);
  const workspaceRole = routeWorkspace?.role ?? null;
  const canEdit = isEditorRole(workspaceRole);
  const [treeDialog, setTreeDialog] = useState<TreeDialog | null>(null);
  const [railError, setRailError] = useState<{ visit: string; message: string } | null>(null);
  const [activation, setActivation] = useState<{ visit: string; pending: boolean; error?: string } | null>(null);
  // Each page's draft version last activated; its button stays off until the
  // reader shows the page after that write.
  const [activatedVersions, setActivatedVersions] = useState<Readonly<Record<string, string>>>({});
  const [readerTab, setReaderTab] = useState<{ reader: string; tab: AgentReaderTab } | null>(null);
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedVersionId = searchParams.get(TREE_VERSION_PARAM);
  const routePageId = workspaceRoute?.targetKind === "page" ? workspaceRoute.targetId : null;
  const routeFolderId = workspaceRoute?.targetKind === "folder" ? workspaceRoute.targetId : null;
  const folderCreateRoute = Boolean(workspaceRoute?.create && workspaceRoute.section === "agent" && workspaceRoute.suffix.endsWith("folders/new"));
  const creationRoute = Boolean(workspaceRoute?.create && workspaceRoute.section === "agent" && workspaceRoute.suffix.endsWith("pages/new"));
  const routeFolderParentId = searchParams.get("parent");
  const editAgentPageId = canEdit && workspaceRoute?.edit ? routePageId : null;
  const arrival = location.state as AgentArrival | null;
  const authorityKey = JSON.stringify([auth?.user?.user_id ?? null, workspaceRole]);
  const actionVisit = JSON.stringify([authorityKey, location.key]);
  const currentActivation = activation?.visit === actionVisit ? activation : null;
  const activeTreeDialog = canEdit && treeDialog?.visit === actionVisit ? treeDialog : null;
  if (treeDialog && !activeTreeDialog) {
    setTreeDialog(null);
  }
  const onUnavailable = useCallback(() => {
    navigate(workspacePath(routeWorkspaceId, "agent"), {
      replace: true,
      state: { agentNotice: t("errors.itemUnavailable") },
    });
  }, [navigate, routeWorkspaceId, t]);

  const {
    records, expandedIds, setExpanded, append, loadMore, read,
    refreshRun, captureOrigin, confirmedChange, editNeedsDraftDetail,
    refreshOverview, refreshFromRail, retryDetail,
  } = useAgentScreenResources({
    workspaceId: routeWorkspaceId,
    authorityKey,
    visitKey: location.key,
    pageId: routePageId,
    folderId: routeFolderId,
    versionId: selectedVersionId,
    editPageId: editAgentPageId,
    expandedParam: searchParams.get(TREE_EXPANDED_PARAM),
    onUnavailable,
  });

  useScreenEntryRefresh(workspacePath(routeWorkspaceId, "agent"), refreshOverview, {
    isHome: !routePageId && !routeFolderId && !workspaceRoute?.create && !workspaceRoute?.edit,
    queryDeps: [routeWorkspaceId, authorityKey],
  });

  const loadedTree = records.tree.value?.nodes;
  const pages = records.list.value?.rows ?? [];
  const categories = records.categories.value ?? [];
  const categoryMap = new Map(categories.map((category) => [category.category, category]));
  const treeNodes = useMemo(
    () => (loadedTree ? withCategoryLabels(loadedTree, t) : []),
    [loadedTree, t],
  );
  const folder = records.route.value;
  const resolvedFolder = folder?.kind === "folder" ? folder.node : null;
  const selectedNode = routeFolderId && resolvedFolder
    ? treeNodes.find((node) => node.id === routeFolderId) ?? withCategoryLabels([resolvedFolder], t)[0]
    : null;
  const routeNodeId = routePageId ? nodeIdForPage(treeNodes, routePageId) : selectedNode?.id ?? routeFolderId;
  const breadcrumbNodes = selectedNode && !treeNodes.some((node) => node.id === selectedNode.id)
    ? [...treeNodes, selectedNode]
    : treeNodes;
  const detailResult = records.detail.value;
  const visibleDetail = detailResult?.kind === "ready" ? detailResult.page : null;
  const detailRouteLoading = routePageId && !detailResult && records.detail.status === "pending";
  const readerEditDetail = visibleDetail?.id === editAgentPageId ? visibleDetail : null;
  // The editor keeps the page it opened with: a refresh while it is open
  // neither replaces the form nor moves its save base.
  const editVisit = editAgentPageId ? JSON.stringify([actionVisit, editAgentPageId]) : null;
  const liveEditDetail = editNeedsDraftDetail ? records.editDraft.value : readerEditDetail;
  const [editOpened, setEditOpened] = useState<{ visit: string; page: AgentPageDetail } | null>(null);
  if (editVisit && liveEditDetail && editOpened?.visit !== editVisit) {
    setEditOpened({ visit: editVisit, page: liveEditDetail });
  }
  const editDetail = editVisit
    ? (editOpened?.visit === editVisit ? editOpened.page : liveEditDetail)
    : null;
  const visiblePages = records.list.value ? pages.filter((page) => VISIBLE_CATEGORIES.includes(page.category)) : null;
  const advancedPages = records.list.value ? pages.filter((page) => ADVANCED_CATEGORIES.includes(page.category)) : null;
  const agentPolicy = records.tree.value?.policies.agent;
  const agentRoot = treeNodes.find((node) =>
    node.section === "agent" && isSemanticSectionRoot(node, "Agent"),
  );
  const itemParent = routeFolderParentId
    ? treeNodes.find((node) => node.id === routeFolderParentId) ?? null
    : null;
  const routeFolderParentValid = !routeFolderParentId || Boolean(
    itemParent?.section === "agent" && itemParent.can_have_children,
  );
  const activeFolderDialog = folderCreateRoute && canEdit &&
    agentPolicy?.allow_user_folder_create === true && routeFolderParentValid;
  const agentFolderNodes = treeNodes.filter((node) => node.can_have_children);
  const parentCandidate = selectedNode ?? treeNodes.find((node) => node.id === routeNodeId);
  const newItemParentNodeId = parentCandidate?.can_have_children
    ? parentCandidate.id
    : parentCandidate?.parent_id ?? null;
  const moveTargetNodes = activeTreeDialog?.kind === "move"
    ? selectableMoveTargets(treeNodes, activeTreeDialog.node)
    : [];
  function closeTreeDialog() {
    setTreeDialog((current) => current === activeTreeDialog ? null : current);
  }

  function selectPage(pageId: string) {
    if (pageId === routePageId && !selectedVersionId && records.detail.status === "error") {
      retryDetail();
      return;
    }
    navigate(pageRoute(pageId), { replace: true });
  }

  function selectNode(node: TreeNodePayload) {
    if (node.target_kind === "agent_page" && node.target_id) {
      selectPage(node.target_id);
      return;
    }
    if (node.id === routeFolderId && records.route.status === "error") {
      read(["route"]);
      return;
    }
    navigate(withWorkspaceQuery(workspaceTargetHref(routeWorkspaceId, "agent", node.id, "folder"), searchParams), { replace: true });
  }

  async function createFolder(input: {
    parentNodeId: string | null;
    slug?: string;
    title: string;
  }) {
    const origin = captureOrigin();
    if (input.parentNodeId && !loadedTree?.some(
      (node) => node.id === input.parentNodeId && node.section === "agent" && node.can_have_children,
    )) {
      throw new Error(t("errors.folderParentUnavailable"));
    }
    const folder = await createTreeFolder(routeWorkspaceId, {
      parent_id: input.parentNodeId,
      section: "agent",
      slug: input.slug,
      title: input.title,
    });
    confirmedChange(origin, { invalidate: ["tree"], insertedNode: folder });
    if (origin.sameVisit()) {
      navigate(withWorkspaceQuery(workspaceTargetHref(routeWorkspaceId, "agent", folder.id, "folder"), searchParams), { replace: true });
    }
  }

  async function saveNavSummary(node: TreeNodePayload, navSummary: string | null) {
    const origin = captureOrigin();
    const storedNode = loadedTree?.find((stored) => stored.id === node.id) ?? resolvedFolder;
    await updateTreeNode(routeWorkspaceId, node.id, {
      // Echo the stored title so a relabelled category does not get renamed.
      display_name: storedNode?.title ?? node.title,
      nav_summary: navSummary,
    });
    confirmedChange(origin, { invalidate: ["tree"] });
  }

  const folderChildMeta = (child: TreeNodePayload) => {
    const listedPage = child.target_id
      ? pages.find((candidate) => candidate.id === child.target_id)
      : null;
    const category = child.target_meta?.category ?? listedPage?.category;
    const injectionPolicy =
      child.target_meta?.injection_policy ?? listedPage?.injection_policy;
    return {
      subtitle: category
        ? `${enumLabel(t, "category", category)} - ${enumLabel(t, "injectionPolicy", injectionPolicy ?? "")}`
        : "",
      pillStatus:
        child.target_meta?.lifecycle_status ??
        listedPage?.lifecycle_status ??
        child.node_kind,
    };
  };

  const treeEdits = treeNodeActions({
    workspaceId: routeWorkspaceId,
    dropReason: "Drag-and-drop move in Agent explorer",
    failureMessages: {
      move: t("errors.moveTreeNode"),
      reorder: t("errors.reorderTreeNode"),
    },
    clearError: () => setRailError(null),
    showError: (exc, fallback) => setRailError({ visit: actionVisit, message: apiErrorMessage(exc, fallback) }),
    captureOrigin,
    confirmed: (origin, change) => confirmedChange(origin, agentTreeChange(change)),
  });

  async function deleteTreeNodeById(node: TreeNodePayload) {
    const origin = captureOrigin();
    const removedNodeIds = collectSubtreeNodeIds(loadedTree ?? [], node.id);
    const removesOpenNode = routeNodeId && removedNodeIds.has(routeNodeId);
    await deleteTreeNode(routeWorkspaceId, node.id);
    confirmedChange(origin, {
      invalidate: ["tree", "list"],
      removedNodeIds: [...removedNodeIds],
      removedTarget: removesOpenNode ? routePageId ?? routeFolderId ?? undefined : undefined,
    });
    if (removesOpenNode && origin.sameVisit()) {
      navigate(withWorkspaceQuery(workspacePath(routeWorkspaceId, "agent"), searchParams), { replace: true });
    }
  }

  function copyTreeNodeLink(node: TreeNodePayload) {
    const path = workspaceTargetHref(routeWorkspaceId, "agent", node.target_id ?? node.id, node.node_kind === "folder" ? "folder" : "page");
    const href =
      typeof window === "undefined" ? path : `${window.location.origin}${path}`;
    void navigator.clipboard?.writeText(href);
  }

  if (folder?.kind === "notFound" || (folderCreateRoute && records.tree.value && !activeFolderDialog)) {
    return <NotFoundScreen />;
  }

  function selectVersion(versionId: string | null) {
    setSearchParams(updateTreeSearchParams(searchParams, { versionId }), {
      replace: false,
    });
  }

  function pageRoute(pageId: string, versionId?: string | null) {
    const href = withWorkspaceQuery(
      workspaceTargetHref(routeWorkspaceId, "agent", pageId, "page"),
      searchParams,
    );
    return versionId
      ? `${href}${href.includes("?") ? "&" : "?"}version=${encodeURIComponent(versionId)}`
      : href;
  }

  function openCreateAgentPage(category: string, parentNodeId?: string | null, title?: string) {
    const params = new URLSearchParams({ category });
    if (title) params.set("title", title);
    if (parentNodeId) {
      params.set("parent", parentNodeId);
    }
    navigate(`${workspacePath(routeWorkspaceId, "agent/pages/new")}?${params.toString()}`);
  }

  function closeCreateAgentPage() {
    navigate(workspacePath(routeWorkspaceId, "agent"), { replace: true });
  }

  function closeEditAgentPage() {
    if (editAgentPageId) {
      navigate(workspaceTargetHref(routeWorkspaceId, "agent", editAgentPageId, "page"), { replace: true });
    }
  }

  function openFolderDialog(parentNodeId: string | null) {
    const parent = parentNodeId ? `?parent=${encodeURIComponent(parentNodeId)}` : "";
    navigate(`${workspacePath(routeWorkspaceId, "agent/folders/new")}${parent}`);
  }

  async function createAgentPage(input: AgentPageDraftPayload) {
    const origin = captureOrigin();
    const result = await createAgentPageDraft(routeWorkspaceId, input);
    confirmedChange(origin, agentPageChange(result.agent_page_id, !origin.sameVisit()));
    if (origin.sameVisit()) {
      navigate(pageRoute(result.agent_page_id), {
        replace: true,
        state: { agentNotice: agentDraftNotice(result, t) },
      });
    }
  }

  async function updateAgentPage(input: AgentPageDraftPayload) {
    if (!editDetail) return;
    const origin = captureOrigin();
    const result = await updateAgentPageDraft(routeWorkspaceId, editDetail.id, input);
    confirmedChange(origin, agentPageChange(result.agent_page_id,
      !origin.sameVisit() || selectedVersionId === result.draft_version_id));
    if (origin.sameVisit()) {
      navigate(pageRoute(result.agent_page_id, result.draft_version_id), {
        replace: true,
        state: { agentNotice: agentDraftNotice(result, t) },
      });
    }
  }

  async function restoreVersion(pageId: string, version: AgentVersionEntry) {
    const origin = captureOrigin();
    const restored = await restoreAgentPageVersion(routeWorkspaceId, pageId, version.version_id);
    confirmedChange(origin, agentPageChange(restored.agent_page_id,
      !origin.sameVisit() || selectedVersionId === restored.draft_version_id));
    if (origin.sameVisit()) {
      navigate(pageRoute(restored.agent_page_id, restored.draft_version_id), {
        state: {
          restoreNotice: t("history.restored", {
            version: version.version_no,
            draft: restored.draft_version_id.slice(0, 8),
          }),
        },
      });
    }
  }

  async function activateDraft(detail: AgentPageDetail) {
    if (
      !detail.latest_draft_version_id ||
      currentActivation?.pending ||
      detail.latest_draft_version_id === activatedVersions[detail.id]
    ) return;
    if (!window.confirm(t("reader.activateConfirm", { title: detail.title }))) return;
    const origin = captureOrigin();
    setActivation({ visit: actionVisit, pending: true });
    try {
      const activeDetail = await activateAgentPage(
        routeWorkspaceId,
        detail.id,
        detail.latest_draft_version_id,
        t("reader.activateReason"),
      );
      const activatedVersionId = detail.latest_draft_version_id;
      setActivatedVersions((current) => ({ ...current, [detail.id]: activatedVersionId }));
      confirmedChange(origin, agentActivatedChange(activeDetail, !origin.sameVisit() || selectedVersionId === null));
      if (origin.sameVisit()) {
        navigate(pageRoute(detail.id), {
          replace: true,
          state: { agentNotice: t("notice.activated", { title: activeDetail.title }) },
        });
      }
    } catch (exc) {
      if (origin.sameVisit()) {
        setActivation({ visit: actionVisit, pending: false, error: apiErrorMessage(exc, t("errors.activate")) });
      }
    } finally {
      setActivation((current) => current?.visit === actionVisit && current.pending ? null : current);
    }
  }

  const readRecord = routePageId ? records.detail : records.route;
  const treeStatus = records.tree.status === "error"
    ? {
        kind: "error" as const,
        message: refreshRun || records.tree.value ? t("errors.refreshTree") : t("tree:loadFailed"),
        onRetry: () => read(["tree"]),
        retained: records.tree.value !== null,
      }
    : !records.tree.value ? { kind: "loading" as const } : undefined;
  const overviewLoading = (!records.list.value && records.list.status === "pending") ||
    (!records.categories.value && records.categories.status === "pending");
  const overviewListFailed = records.list.status === "error";
  const overviewCategoriesFailed = records.categories.status === "error";
  const overviewAppendFailed = append.error !== null;
  const readerKey = JSON.stringify([authorityKey, routeWorkspaceId, routePageId]);
  if (readerTab && readerTab.reader !== readerKey) {
    setReaderTab(null);
  }

  return (
    <>
      <WorkspaceLayout
        defaultInspectorOpen={false}
        defaultLeftOpen
        inspectorLabel={t("layout.details", { defaultValue: "Details" })}
        layoutKey="agent"
        leftLabel={t("layout.explorer", { defaultValue: "Explorer" })}
        mobileAction={
          canEdit && agentPolicy?.allow_user_folder_create === true ? (
            <FAB
              ariaLabel={t("layout.createFolder", { defaultValue: "Create Agent folder" })}
              label={t("layout.newFolder", { defaultValue: "New folder" })}
              onClick={() => openFolderDialog(newItemParentNodeId)}
            />
          ) : null
        }
        left={({
          expandWidthLabel,
          expandWidthAtMax,
          onClose,
          onExpandWidth,
        }) => (
          <>
            {railError?.visit === actionVisit ? <StatusBanner tone="warning">{railError.message}</StatusBanner> : null}
            <TreeRail
              favoriteScope={auth?.user && routeWorkspaceId ? { actorId: auth.user.user_id, workspaceId: routeWorkspaceId } : undefined}
              title={t("title", { defaultValue: "Agent" })}
              accent="agent"
              nodes={treeNodes}
              activeTargetId={routePageId}
              activeNodeId={routeNodeId}
              expandedNodeIds={[...expandedIds]}
              forceActivePathExpanded={false}
              emptyLabel={t("empty.noTreeNodes", {
                defaultValue: "No Agent tree nodes",
              })}
              hideSystemRootNodes
              expandWidthLabel={expandWidthLabel}
              expandWidthAtMax={expandWidthAtMax}
              creation={canEdit ? {
                page: (input) => {
                  const parent = loadedTree?.find((node) => node.id === input.parentNodeId);
                  openCreateAgentPage(categoryForTreeParent(parent ?? null, pages), input.parentNodeId, input.title);
                },
                folder: agentPolicy?.allow_user_folder_create === true ? createFolder : undefined,
              } : undefined}
              onCopyNodeLink={copyTreeNodeLink}
              onDeleteNode={canEdit ? (node) => setTreeDialog({ kind: "delete", node, visit: actionVisit }) : undefined}
              onDropNode={canEdit ? treeEdits.moveByDrop : undefined}
              onClose={onClose}
              onExpandWidth={onExpandWidth}
              onExpandedNodeIdsChange={setExpanded}
              onMoveNode={canEdit ? (node) => setTreeDialog({ kind: "move", node, visit: actionVisit }) : undefined}
              onReorderNodeAt={canEdit ? treeEdits.reorderToAnchor : undefined}
              onRefresh={refreshFromRail}
              refreshRun={refreshRun}
              treeStatus={treeStatus}
              onRenameNode={canEdit ? (node) => setTreeDialog({ kind: "rename", node, visit: actionVisit }) : undefined}
              onSelectTarget={selectNode}
            />
          </>
        )}
        main={
          <section className="feature-main feature-main--reader agent-main">
            <Breadcrumbs
              items={targetBreadcrumbs({
                basePath: workspacePath(routeWorkspaceId, "agent"),
                workspaceId: routeWorkspaceId,
                rootLabel: t("title", { defaultValue: "Agent" }),
                nodes: breadcrumbNodes,
                targetId: visibleDetail?.id,
                targetNodeId: routeNodeId,
                fallbackLabel: visibleDetail?.title,
              })}
            />
            {!routePageId && !routeFolderId ? (
              <div className="feature-header">
                <div>
                  <p className="eyebrow">
                    {t("header.eyebrow", { defaultValue: "Behavior layer" })}
                  </p>
                  <h1>{t("header.title", { defaultValue: "Agent pages" })}</h1>
                  <p className="feature-subtitle">
                    {t("header.description", {
                      defaultValue:
                        "Agent pages store instructions, skills, and memory for Ask and MCP clients. MCP clients must read an Agent page or build a bundle; pages are not injected into prompts automatically.",
                    })}
                  </p>
                </div>
                <div className="feature-header-actions">
                  {pages.length > 0 ? (
                    <CountChip
                      value={pages.length}
                      label={t("header.configuredUnit", {
                        count: pages.length,
                        defaultValue: "configured",
                      })}
                      compact
                    />
                  ) : null}
                  <Link
                    className="icon-button text-button"
                    to={`${workspacePath(routeWorkspaceId, "settings")}?section=agent-injection`}
                  >
                    <Settings2 size={16} aria-hidden="true" />
                    <span>
                      {t("header.injectionSettings", {
                        defaultValue: "Injection settings",
                      })}
                    </span>
                  </Link>
                </div>
              </div>
            ) : null}
            {readRecord.status === "error" ? (
              <AgentRetry message={apiErrorMessage(readRecord.error, t("errors.loadDetail"))}
                onRetry={routePageId ? retryDetail : () => read(["route"])} />
            ) : null}
            {detailResult?.kind === "versionUnavailable" ? (
              <AgentRetry message={t("history.versionUnavailable")} onRetry={() => read(["history", "detail"])} />
            ) : null}
            {arrival?.agentNotice ? <StatusBanner tone="info">{arrival.agentNotice}</StatusBanner> : null}
            {currentActivation?.error ? <StatusBanner tone="warning">{currentActivation.error}</StatusBanner> : null}
            {detailRouteLoading ? (
              <RouteLoading
                label={t("reader.loadingDetail", {
                  defaultValue: "Loading Agent detail",
                })}
              />
            ) : visibleDetail ? (
              <AgentReader
                key={readerKey}
                activating={currentActivation?.pending ?? false}
                canActivate={
                  Boolean(visibleDetail.latest_draft_version_id) &&
                  visibleDetail.latest_draft_version_id !== activatedVersions[visibleDetail.id] &&
                  (workspaceRole === "owner" ||
                    (workspaceRole === "admin" &&
                      !SENSITIVE_CATEGORIES.has(visibleDetail.category)))
                }
                canEdit={canEdit}
                detail={visibleDetail}
                historyRecord={records.history}
                onRetryHistory={() => read(["history"])}
                onActivate={() => activateDraft(visibleDetail)}
                onRestoreVersion={restoreVersion}
                restoreNotice={arrival?.restoreNotice}
                tab={readerTab?.reader === readerKey ? readerTab.tab : "view"}
                onChangeTab={(tab) => setReaderTab({ reader: readerKey, tab })}
                onSelectVersion={selectVersion}
                selectedVersionId={selectedVersionId}
                workspaceId={routeWorkspaceId}
              />
            ) : detailResult?.kind === "restricted" ? (
              <section className="feature-section detail-section">
                <div className="empty-state">
                  <ShieldAlert size={18} aria-hidden="true" />
                  <p>
                    {t("reader.sensitiveOwnerOnly", {
                      defaultValue:
                        "This is a sensitive Agent page. Only workspace " +
                        "owners can view its contents.",
                    })}
                  </p>
                </div>
              </section>
            ) : routeFolderId && !folder && records.route.status === "pending" ? (
              <RouteLoading label={t("tree:loading")} />
            ) : selectedNode ? (
              <FolderSummaryCard
                canEdit={canEdit}
                childMeta={folderChildMeta}
                emptyLabel={t("folder.emptyCategory", {
                  defaultValue: "This Agent category is empty",
                })}
                eyebrow={selectedNode.node_kind.replace(/_/g, " ")}
                fallbackSummary={
                  (selectedNode.slug
                    ? categoryMap.get(selectedNode.slug)?.description
                    : null) ??
                  selectedNode.nav_summary_auto ??
                  null
                }
                loadIndexPreview={
                  selectedNode.node_kind === "folder"
                    ? () =>
                        fetchTreeNodeIndexPreview(
                          routeWorkspaceId,
                          selectedNode.id,
                        )
                    : undefined
                }
                node={selectedNode}
                nodes={treeNodes}
                onSaveNavSummary={(navSummary) =>
                  saveNavSummary(selectedNode, navSummary)
                }
                onSelectNode={selectNode}
                workspaceId={routeWorkspaceId}
              />
            ) : !routePageId && !routeFolderId ? (
              <>
                {overviewLoading || overviewListFailed || overviewCategoriesFailed || overviewAppendFailed ? (
                  <div>
                    {overviewListFailed ? (
                      <AgentRetry message={t("errors.loadOverview")} onRetry={() => read(["list"])} />
                    ) : null}
                    {overviewCategoriesFailed ? (
                      <AgentRetry message={t("errors.loadCategories")} onRetry={() => read(["categories"])} />
                    ) : null}
                    {overviewAppendFailed ? (
                      <AgentRetry message={t("errors.loadMore")} onRetry={loadMore} />
                    ) : null}
                    {overviewLoading ? <RouteLoading label={t("overview.loading")} /> : null}
                  </div>
                ) : null}
                {agentRoot ? (
                  <TreeIndexPreview
                    key={`${routeWorkspaceId}:${agentRoot.id}`}
                    loadIndexPreview={() =>
                      fetchTreeNodeIndexPreview(routeWorkspaceId, agentRoot.id)
                    }
                    nodeId={agentRoot.id}
                    nodes={treeNodes}
                    workspaceId={routeWorkspaceId}
                  />
                ) : null}
                {pages.length > 0 ? <SelectAgentPageHint /> : null}
                {records.categories.value ? (
                  <CategoryGrid
                    title={t("categories.visible", { defaultValue: "Visible" })}
                    categories={VISIBLE_CATEGORIES}
                    categoryMap={categoryMap}
                    onCreate={canEdit ? openCreateAgentPage : undefined}
                    pages={visiblePages}
                  />
                ) : null}
                {records.categories.value && ADVANCED_CATEGORIES.length > 0 ? (
                  <details
                    className="advanced-section"
                    open={Boolean(advancedPages?.length)}
                  >
                    <summary>
                      {t("categories.advancedCategories", {
                        defaultValue: "Advanced categories",
                      })}
                    </summary>
                    <CategoryGrid
                      title={t("categories.advanced", {
                        defaultValue: "Advanced",
                      })}
                      categories={ADVANCED_CATEGORIES}
                      categoryMap={categoryMap}
                      onCreate={canEdit ? openCreateAgentPage : undefined}
                      pages={advancedPages}
                      compact
                    />
                  </details>
                ) : null}
                {pages.length > 0 ? (
                  // M-20 (260908 UI audit): the CategoryGrid header/cards above
                  // already say "0 pages" in five places once this list is
                  // empty -- a sixth "No Agent pages yet" line added nothing.
                  <AgentTable
                    activeId={null}
                    onSelect={selectPage}
                    pages={pages}
                  />
                ) : null}
                {records.list.value?.hasMore ? (
                  <div className="load-more-row">
                    <button
                      className="icon-button text-button"
                      disabled={append.pending || records.list.status === "pending"}
                      type="button"
                      onClick={loadMore}
                    >
                      {append.pending ? t("loadingMore") : t("loadMore")}
                    </button>
                  </div>
                ) : null}
              </>
            ) : null}
          </section>
        }
        inspector={
          visibleDetail ? (
            <AgentDetail detail={visibleDetail} history={records.history.value} workspaceId={routeWorkspaceId} />
          ) : undefined
        }
      />
      {activeFolderDialog ? (
        <NewItemDialog
          canCreateFolder={agentPolicy?.allow_user_folder_create === true}
          canCreatePage={false}
          initialItemType="folder"
          initialParentId={routeFolderParentId ?? ""}
          parentLabel={
            itemParent?.title ?? t("title", { defaultValue: "Agent" })
          }
          parentNodes={agentFolderNodes}
          rootLabel={t("title", { defaultValue: "Agent" })}
          onClose={(reason) => {
            if (reason === "cancel" && activeFolderDialog) {
              navigate(workspacePath(routeWorkspaceId, "agent"), { replace: true });
            }
          }}
          onSubmit={(input) => createFolder(input)}
        />
      ) : null}
      {activeTreeDialog?.kind === "rename" ? (
        <RenameTreeNodeDialog
          node={activeTreeDialog.node}
          onClose={closeTreeDialog}
          onSubmit={(displayName) =>
            treeEdits.rename(activeTreeDialog.node, displayName).then(closeTreeDialog)
          }
        />
      ) : null}
      {activeTreeDialog?.kind === "move" ? (
        <MoveTreeNodeDialog
          node={activeTreeDialog.node}
          targets={moveTargetNodes}
          onClose={closeTreeDialog}
          onSubmit={(parentNodeId, reason) =>
            treeEdits.moveToParent(activeTreeDialog.node, parentNodeId, reason).then(closeTreeDialog)
          }
        />
      ) : null}
      {activeTreeDialog?.kind === "delete" ? (
        <DeleteTreeNodeDialog
          node={activeTreeDialog.node}
          onClose={closeTreeDialog}
          onSubmit={() => deleteTreeNodeById(activeTreeDialog.node).then(closeTreeDialog)}
        />
      ) : null}
      {creationRoute ? (
        <AgentCreationModal
          key="create"
          categories={categories}
          defaultCategory={normalizeAgentCategory(searchParams.get("category"))}
          mode="create"
          initialTitle={searchParams.get("title") ?? ""}
          parentNodeId={routeFolderParentId}
          onClose={closeCreateAgentPage}
          onSubmit={createAgentPage}
        />
      ) : null}
      {editDetail ? (
        <AgentCreationModal
          key={editDetail.id}
          categories={categories}
          defaultCategory={editDetail.category}
          initialPage={editDetail}
          mode="edit"
          parentNodeId={editDetail.parent_node_id}
          onClose={closeEditAgentPage}
          onSubmit={updateAgentPage}
        />
      ) : null}
      {canEdit && editNeedsDraftDetail && !editDetail ? (
        <Dialog
          className="agent-editor-dialog agent-editor-loading-dialog"
          labelledBy="agent-edit-loading-title"
          onClose={closeEditAgentPage}
          closeLabel={t("dialog.closeAria", {
            defaultValue: "Close agent dialog",
          })}
          title={t("dialog.loadingDraftTitle", {
            defaultValue: "Loading pending draft",
          })}
        >
          <div className="dialog-form">
            {records.editDraft.status === "error" ? (
              <>
                <StatusBanner tone="warning">{apiErrorMessage(records.editDraft.error, t("errors.loadDraft"))}</StatusBanner>
                <div className="dialog-actions">
                  <button
                    className="icon-button text-button"
                    onClick={() => read(["editDraft"])}
                    type="button"
                  >
                    <RefreshCw size={16} aria-hidden="true" />
                    <span>{t("shell:actions.retry")}</span>
                  </button>
                </div>
              </>
            ) : (
              <p aria-busy={records.editDraft.status === "pending"} aria-live="polite">
                {t("dialog.loadingDraft", {
                  defaultValue: "Loading the latest pending draft…",
                })}
              </p>
            )}
          </div>
        </Dialog>
      ) : null}
    </>
  );
}

function AgentRetry({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { t } = useTranslation("shell");
  return (
    <StatusBanner tone="warning" action={
      <button className="icon-button text-button" type="button" onClick={onRetry}>
        {t("actions.retry")}
      </button>
    }>
      {message}
    </StatusBanner>
  );
}

function CategoryGrid({
  title,
  categories,
  categoryMap,
  onCreate,
  pages,
  compact = false,
}: {
  title: string;
  categories: string[];
  categoryMap: Map<string, AgentCategoryEntry>;
  // Undefined for viewers: the card renders as a static count tile (no create
  // affordance) rather than a button that would only fail on save.
  onCreate?: (category: string) => void;
  pages: readonly AgentPageSummary[] | null;
  compact?: boolean;
}) {
  const { t } = useTranslation("agent");
  const counts = useMemo(() => pages ? countByCategory(pages) : null, [pages]);
  return (
    <section className={`feature-section ${compact ? "compact" : ""}`}>
      {pages ? <ListPanelHeader
        title={title}
        count={pages.length}
        unit={t(pages.length === 1 ? "units.item_one" : "units.item_other", {
          defaultValue: pages.length === 1 ? "item" : "items",
        })}
      /> : <div className="panel-header"><span className="panel-title">{title}</span></div>}
      <div className="metric-grid">
        {categories.map((category) => {
          const body = (
            <>
              <div className="metric-card-title">
                <Bot size={16} aria-hidden="true" />
                <span>{enumLabel(t, "category", category)}</span>
              </div>
              {counts ? <strong>
                {t("categories.pageCount", {
                  count: counts.get(category) ?? 0,
                  defaultValue: "{{count}} pages",
                })}
              </strong> : null}
              <p
                title={t(
                  `categories.injectionPolicyHint.${categoryMap.get(category)?.default_injection_policy}`,
                  { defaultValue: "" },
                )}
              >
                {enumLabel(
                  t,
                  "injectionPolicy",
                  categoryMap.get(category)?.default_injection_policy,
                )}
              </p>
              {SENSITIVE_CATEGORIES.has(category) ? (
                <span
                  className="sensitive-note"
                  title={t("categories.sensitiveHint", {
                    defaultValue:
                      "Sensitive category: only workspace owners can activate a draft here.",
                  })}
                >
                  <ShieldAlert size={14} aria-hidden="true" />
                  {t("categories.sensitive", { defaultValue: "Sensitive" })}
                </span>
              ) : null}
              {/* UI-05: explicit create affordance, separated from the count so
                  the number reads as "existing pages" rather than the action. */}
              {onCreate ? (
                <span className="metric-card-cta">
                  {t("categories.newAction", { defaultValue: "+ New" })}
                </span>
              ) : null}
            </>
          );
          return onCreate ? (
            <button
              aria-label={t("categories.createPage", {
                category: enumLabel(t, "category", category),
                defaultValue: "Create {{category}} Agent page",
              })}
              className="metric-card metric-card-button"
              key={category}
              onClick={() => onCreate(category)}
              type="button"
            >
              {body}
            </button>
          ) : (
            <div className="metric-card" key={category}>
              {body}
            </div>
          );
        })}
      </div>
    </section>
  );
}

function AgentCreationModal({
  categories,
  defaultCategory,
  initialPage,
  initialTitle = "",
  mode = "create",
  parentNodeId,
  onClose,
  onSubmit,
}: {
  categories: AgentCategoryEntry[];
  defaultCategory: string;
  initialPage?: AgentPageDetail | null;
  initialTitle?: string;
  mode?: "create" | "edit";
  parentNodeId?: string | null;
  onClose: () => void;
  onSubmit: (input: AgentPageDraftPayload) => Promise<void>;
}) {
  const { t } = useTranslation("agent");
  const isEdit = mode === "edit";
  const [category, setCategory] = useState(
    initialPage?.category ?? defaultCategory,
  );
  const [title, setTitle] = useState(initialPage?.title ?? initialTitle);
  const [customSlug, setCustomSlug] = useState(initialPage?.slug ?? "");
  const [showAdvanced, setShowAdvanced] = useState(false);
  // F-10: a NEW agent page whose category has a bundled template defaults to it
  // (the "default system prompt" / agent_guide category ships the Karpathy
  // guidelines), instead of the minimal heading. Edits keep the page's own body.
  const defaultNewTemplate = !isEdit
    ? AGENT_TEMPLATES.find((template) =>
        template.categories.includes(defaultCategory),
      )
    : undefined;
  const defaultNewBody = () =>
    initialPage?.body_markdown ??
    defaultNewTemplate?.body ??
    defaultAgentBody(defaultCategory, title);
  const [body, setBody] = useState(defaultNewBody);
  // The edit's base is the version its body came from. A refresh while the
  // form is open does not move it, so a stale body is rejected, not saved
  // over a newer draft.
  const [baseVersionId] = useState(
    () =>
      initialPage?.latest_draft_version_id ??
      initialPage?.version_info?.version_id ??
      initialPage?.current_active_version_id ??
      null,
  );
  const [templateId, setTemplateId] = useState(
    defaultNewTemplate ? defaultNewTemplate.id : BLANK_TEMPLATE_ID,
  );
  // The value the form last auto-filled into `body` (a category heading or a
  // template). The body is "pristine" — safe to auto-replace — while it still
  // equals this; once the user types, it diverges and we stop touching it.
  const [appliedDefault, setAppliedDefault] = useState(defaultNewBody);
  const [reason, setReason] = useState(
    isEdit
      ? t("dialog.defaultUpdateReasonWithTitle", {
          title:
            initialPage?.title ??
            t("dialog.agentPage", { defaultValue: "Agent page" }),
          defaultValue: "Update {{title}} draft",
        })
      : t("dialog.defaultCreateReason", {
          defaultValue: "Create Agent page draft",
        }),
  );
  const [sensitivity, setSensitivity] = useState<
    AgentPageDraftPayload["sensitivity"]
  >(
    (initialPage?.sensitivity as
      AgentPageDraftPayload["sensitivity"] | undefined) ?? "workspace",
  );
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const categoryOptions =
    categories.length > 0
      ? categories.map((entry) => entry.category)
      : AGENT_PAGE_CATEGORIES;
  const derivedSlug = slugify(title);
  const slug = isEdit
    ? normalizeSlugInput(initialPage?.slug ?? customSlug)
    : showAdvanced
      ? normalizeSlugInput(customSlug)
      : derivedSlug;
  const invalidTitle = title.trim().length === 0 || Boolean(inputTextError(title, 256));
  const invalidSlug = slug.length === 0;

  // The body is auto-replaceable only while the user hasn't edited it (still the
  // last heading/template we filled in). A picked template or hand-typed body
  // diverges from appliedDefault and is never clobbered by category/title edits.
  const bodyIsPristine = !body.trim() || body === appliedDefault;
  // Only templates mapped to the selected category are offered; the picker hides
  // entirely for categories with none.
  const availableTemplates = AGENT_TEMPLATES.filter((template) =>
    template.categories.includes(category),
  );
  const selectedTemplate = findAgentTemplate(templateId);

  function applyTemplate(nextTemplateId: string) {
    setTemplateId(nextTemplateId);
    const template = findAgentTemplate(nextTemplateId);
    const nextBody = template
      ? template.body
      : defaultAgentBody(category, title);
    setBody(nextBody);
    setAppliedDefault(nextBody);
  }

  function changeCategory(nextCategory: string) {
    setCategory(nextCategory);
    const templateStillOffered =
      templateId === BLANK_TEMPLATE_ID ||
      AGENT_TEMPLATES.some(
        (template) =>
          template.id === templateId &&
          template.categories.includes(nextCategory),
      );
    if (templateId === BLANK_TEMPLATE_ID && bodyIsPristine) {
      const nextBody = defaultAgentBody(nextCategory, title);
      setBody(nextBody);
      setAppliedDefault(nextBody);
    } else if (!templateStillOffered) {
      // The picked template isn't offered under the new category: drop the
      // picker to Blank but keep the body the user already has, and rebase the
      // pristine baseline so a later title edit won't wipe that kept content.
      setTemplateId(BLANK_TEMPLATE_ID);
      setAppliedDefault(defaultAgentBody(nextCategory, title));
    }
  }

  function changeTitle(nextTitle: string) {
    setTitle(nextTitle);
    if (templateId === BLANK_TEMPLATE_ID && bodyIsPristine) {
      const nextBody = defaultAgentBody(category, nextTitle);
      setBody(nextBody);
      setAppliedDefault(nextBody);
    }
    const previousDefaultReason = isEdit
      ? t("dialog.defaultUpdateReasonWithTitle", {
          title: title || t("dialog.agentPage", { defaultValue: "Agent page" }),
          defaultValue: "Update {{title}} draft",
        })
      : t("dialog.defaultCreateReasonWithTitle", {
          title,
          defaultValue: "Create {{title}} draft",
        });
    const emptyDefaultReason = isEdit
      ? t("dialog.defaultUpdateReason", {
          defaultValue: "Update Agent page draft",
        })
      : t("dialog.defaultCreateReason", {
          defaultValue: "Create Agent page draft",
        });
    if (reason === emptyDefaultReason || reason === previousDefaultReason) {
      const nextReason = isEdit
        ? t("dialog.defaultUpdateReasonWithTitle", {
            title: nextTitle.trim(),
            defaultValue: "Update {{title}} draft",
          })
        : t("dialog.defaultCreateReasonWithTitle", {
            title: nextTitle.trim(),
            defaultValue: "Create {{title}} draft",
          });
      setReason(nextTitle.trim() ? nextReason : emptyDefaultReason);
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const bodyError = inputTextError(body, 1_000_000, false);
    if (bodyError) {
      setError(bodyError);
      return;
    }
    if (invalidTitle || invalidSlug || submitting) {
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await onSubmit({
        base_version_id: isEdit
          ? // Prefer the pending draft as the base when one exists: the backend
            // stale-base check expects the latest draft and only falls back to
            // the active version when there is no draft. The reader loads the
            // active detail (?version=active), so version_info.version_id is the
            // active id — submitting it while a draft is pending was rejected as
            // stale (C20).
            baseVersionId
          : undefined,
        body_markdown: body,
        category,
        frontmatter: initialPage?.frontmatter ?? {},
        parent_node_id: parentNodeId ?? null,
        reason:
          reason.trim() ||
          (isEdit
            ? t("dialog.defaultUpdateReasonWithTitle", {
                title: title.trim(),
                defaultValue: "Update {{title}} draft",
              })
            : t("dialog.defaultCreateReasonWithTitle", {
                title: title.trim(),
                defaultValue: "Create {{title}} draft",
              })),
        sensitivity,
        slug,
        title: title.trim(),
      });
    } catch (exc) {
      setError(
        apiErrorMessage(
          exc,
          isEdit
            ? t("dialog.failedUpdate", {
                defaultValue: "Failed to update Agent page",
              })
            : t("dialog.failedCreate", {
                defaultValue: "Failed to create Agent page",
              }),
        ),
      );
      setSubmitting(false);
    }
  }

  function requestClose() {
    if (!submitting) {
      onClose();
    }
  }

  return (
    <Dialog
      className="agent-editor-dialog"
      dismissible={!submitting}
      labelledBy="agent-create-title"
      onClose={requestClose}
      closeLabel={t("dialog.closeAria", {
        defaultValue: "Close agent dialog",
      })}
      title={
        isEdit
          ? t("dialog.editTitle", { defaultValue: "Edit Agent draft" })
          : t("dialog.createTitle", {
              defaultValue: "Create Agent draft",
            })
      }
    >
      <form className="dialog-form agent-create-form" onSubmit={submit}>
        {isEdit ? (
          <div className="form-field">
            <span className="form-field-label">
              {t("dialog.metadata", { defaultValue: "Metadata" })}
            </span>
            <dl className="detail-list inline agent-edit-metadata">
              <div>
                <dt>{t("dialog.category", { defaultValue: "Category" })}</dt>
                <dd>{enumLabel(t, "category", category)}</dd>
              </div>
              <div>
                <dt>{t("dialog.title", { defaultValue: "Title" })}</dt>
                <dd>{title}</dd>
              </div>
              <div>
                <dt>{t("dialog.slug", { defaultValue: "Slug" })}</dt>
                <dd>{slug}</dd>
              </div>
              <div>
                <dt>
                  {t("dialog.sensitivity", { defaultValue: "Sensitivity" })}
                </dt>
                <dd>{enumLabel(t, "sensitivity", sensitivity)}</dd>
              </div>
            </dl>
          </div>
        ) : (
          <>
            <label className="form-field">
              <span>{t("dialog.category", { defaultValue: "Category" })}</span>
              <select
                aria-label={t("dialog.category", { defaultValue: "Category" })}
                onChange={(event) => changeCategory(event.currentTarget.value)}
                value={category}
              >
                {categoryOptions.map((option) => (
                  <option key={option} value={option}>
                    {enumLabel(t, "category", option)}
                  </option>
                ))}
              </select>
            </label>
            {availableTemplates.length > 0 ? (
              <label className="form-field">
                <span>
                  {t("templates.label", { defaultValue: "Template" })}
                </span>
                <select
                  aria-label={t("templates.label", {
                    defaultValue: "Template",
                  })}
                  onChange={(event) => applyTemplate(event.currentTarget.value)}
                  value={templateId}
                >
                  <option value={BLANK_TEMPLATE_ID}>
                    {t("templates.blank", { defaultValue: "Blank" })}
                  </option>
                  {availableTemplates.map((template) => (
                    <option key={template.id} value={template.id}>
                      {t(template.nameKey, { defaultValue: template.id })}
                    </option>
                  ))}
                </select>
                {selectedTemplate ? (
                  <small className="field-hint">
                    {t(selectedTemplate.descriptionKey, { defaultValue: "" })}
                  </small>
                ) : null}
              </label>
            ) : null}
            <label className="form-field">
              <span>{t("dialog.title", { defaultValue: "Title" })}</span>
              <input
                aria-label={t("dialog.title", { defaultValue: "Title" })}
                autoFocus
                {...textInputLimit(256)}
                onChange={(event) => changeTitle(event.currentTarget.value)}
                placeholder={t("dialog.defaultPersona", {
                  defaultValue: "Default persona",
                })}
                value={title}
              />
              <small className="field-hint">
                {invalidTitle
                  ? t("dialog.titleHintInvalid", {
                      defaultValue: "Enter 1-256 characters.",
                    })
                  : t("dialog.slugPreview", {
                      slug,
                      defaultValue: "Slug preview: {{slug}}",
                    })}
              </small>
            </label>
            <AdvancedSection
              label={t("dialog.advancedSlug", {
                defaultValue: "Advanced slug",
              })}
              open={showAdvanced}
              onOpenChange={setShowAdvanced}
            >
              <label className="form-field">
                <span>{t("dialog.slug", { defaultValue: "Slug" })}</span>
                <input
                  aria-label={t("dialog.slug", { defaultValue: "Slug" })}
                  maxLength={64}
                  onChange={(event) => setCustomSlug(event.currentTarget.value)}
                  placeholder={derivedSlug}
                  value={customSlug}
                />
              </label>
            </AdvancedSection>
          </>
        )}
        <label className="form-field">
          <span>{t("dialog.body", { defaultValue: "Body" })}</span>
          <textarea
            aria-label={t("dialog.body", { defaultValue: "Body" })}
            autoFocus={isEdit}
            onChange={(event) => setBody(event.currentTarget.value)}
            rows={7}
            value={body}
          />
        </label>
        {!isEdit ? (
          <label className="form-field">
            <span>
              {t("dialog.sensitivity", { defaultValue: "Sensitivity" })}
            </span>
            <select
              aria-label={t("dialog.sensitivity", {
                defaultValue: "Sensitivity",
              })}
              onChange={(event) =>
                setSensitivity(
                  event.currentTarget
                    .value as AgentPageDraftPayload["sensitivity"],
                )
              }
              value={sensitivity}
            >
              {SENSITIVITY_OPTIONS.map((option) => (
                <option key={option} value={option}>
                  {enumLabel(t, "sensitivity", option)}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <label className="form-field">
          <span>{t("dialog.reason", { defaultValue: "Reason" })}</span>
          <input
            aria-label={t("dialog.reason", { defaultValue: "Reason" })}
            {...textInputLimit(2000, false)}
            onChange={(event) => setReason(event.currentTarget.value)}
            value={reason}
          />
        </label>
        {error ? <StatusBanner tone="warning">{error}</StatusBanner> : null}
        <div className="dialog-actions">
          <button
            className="icon-button"
            disabled={submitting}
            onClick={requestClose}
            type="button"
          >
            {t("dialog.cancel", { defaultValue: "Cancel" })}
          </button>
          <button
            className="icon-button primary"
            disabled={invalidTitle || invalidSlug || submitting}
            type="submit"
          >
            {submitButtonLabel({ isEdit, submitting, t })}
          </button>
        </div>
      </form>
    </Dialog>
  );
}

function AgentTable({
  pages,
  activeId,
  onSelect,
}: {
  pages: readonly AgentPageSummary[];
  activeId: string | null;
  onSelect: (pageId: string) => void;
}) {
  const { t } = useTranslation("agent");
  return (
    <section className="feature-section">
      <ListPanelHeader
        title={t("panel.recentHeading", { defaultValue: "Recent updates" })}
        count={pages.length}
        unit={t(pages.length === 1 ? "units.item_one" : "units.item_other", {
          defaultValue: pages.length === 1 ? "item" : "items",
        })}
      />
      <div className="data-table">
        {/* Without this row the four values after the title are unlabelled:
            "persona", "Draft", "Default on", "Workspace" with nothing saying
            which column is which. */}
        <div className="data-row data-row-head">
          <div>{t("table.page", { defaultValue: "Page" })}</div>
          <span>{t("table.category", { defaultValue: "Category" })}</span>
          <span>{t("table.status", { defaultValue: "Status" })}</span>
          <span>{t("table.injection", { defaultValue: "Injection" })}</span>
          <span>{t("table.sensitivity", { defaultValue: "Sensitivity" })}</span>
        </div>
        {pages.map((page) => (
          <button
            aria-pressed={page.id === activeId}
            className={`data-row selectable-row ${
              page.id === activeId ? "active" : ""
            }`}
            key={page.id}
            type="button"
            onClick={() => onSelect(page.id)}
          >
            <div>
              <strong>{page.title}</strong>
              <p>{page.slug}</p>
            </div>
            {/* The row is one button, so a column header cannot label these
                cells the way a table's would — each value states its own field
                for anyone who cannot see the header. */}
            <span
              aria-label={`${t("table.category", { defaultValue: "Category" })}: ${enumLabel(t, "category", page.category)}`}
            >
              {enumLabel(t, "category", page.category)}
            </span>
            <StatusPill
              status={page.lifecycle_status}
              title={`${t("table.status", { defaultValue: "Status" })}: ${page.lifecycle_status}`}
              compact
            />
            <span
              aria-label={`${t("table.injection", { defaultValue: "Injection" })}: ${enumLabel(t, "injectionPolicy", page.injection_policy)}`}
              title={t(`categories.injectionPolicyHint.${page.injection_policy}`, {
                defaultValue: "",
              })}
            >
              {enumLabel(t, "injectionPolicy", page.injection_policy)}
            </span>
            <span
              aria-label={`${t("table.sensitivity", { defaultValue: "Sensitivity" })}: ${enumLabel(t, "sensitivity", page.sensitivity)}`}
            >
              {enumLabel(t, "sensitivity", page.sensitivity)}
            </span>
          </button>
        ))}
      </div>
    </section>
  );
}

function submitButtonLabel({
  isEdit,
  submitting,
  t,
}: {
  isEdit: boolean;
  submitting: boolean;
  t: (key: string, options?: Record<string, unknown>) => string;
}) {
  if (submitting) {
    return isEdit
      ? t("dialog.updating", { defaultValue: "Updating…" })
      : t("dialog.creating", { defaultValue: "Creating…" });
  }
  return isEdit
    ? t("dialog.updateDraft", { defaultValue: "Update draft" })
    : t("dialog.createDraft", { defaultValue: "Create draft" });
}

function AgentReader({
  activating,
  canActivate,
  canEdit,
  detail,
  historyRecord,
  onRetryHistory,
  onActivate,
  onRestoreVersion,
  onSelectVersion,
  restoreNotice,
  selectedVersionId,
  tab,
  onChangeTab,
  workspaceId,
}: {
  activating: boolean;
  canActivate: boolean;
  canEdit: boolean;
  detail: AgentPageDetail;
  historyRecord: ReadState<AgentChangeHistory>;
  onRetryHistory: () => void;
  onActivate: () => void;
  onRestoreVersion: (pageId: string, version: AgentVersionEntry) => Promise<void>;
  onSelectVersion: (versionId: string | null) => void;
  restoreNotice?: string;
  selectedVersionId: string | null;
  tab: AgentReaderTab;
  onChangeTab: (tab: AgentReaderTab) => void;
  workspaceId: string;
}) {
  const { t } = useTranslation("agent");
  const history = historyRecord.value;
  const [bundles, setBundles] = useState<AgentPageBundleSummary[] | null>(null);
  const [bundleError, setBundleError] = useState<string | null>(null);
  useEffect(() => {
    setBundles(null);
    setBundleError(null);
  }, [detail.id]);
  useEffect(() => {
    if (tab !== "bundle" || bundles !== null || bundleError !== null) {
      return;
    }
    let cancelled = false;
    void listAgentPageBundles(workspaceId, detail.id)
      .then((items) => {
        if (!cancelled) setBundles(items);
      })
      .catch((cause: unknown) => {
        if (!cancelled) {
          setBundleError(
            apiErrorMessage(
              cause,
              t("reader.bundleLoadFailed", {
                defaultValue: "Could not load bundles",
              }),
            ),
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [bundleError, bundles, detail.id, tab, t, workspaceId]);
  const displayedVersion = detail.version_info;
  const pendingVersion = detail.latest_draft_version_id
    ? (history?.versions.find(
        (version) => version.version_id === detail.latest_draft_version_id,
      ) ?? null)
    : null;
  const hasPendingDraft = Boolean(
    detail.latest_draft_version_id &&
    detail.latest_draft_version_id !== detail.current_active_version_id,
  );
  return (
    <section className="feature-section detail-section agent-reader">
      <div className="detail-heading">
        <div>
          <h2>{detail.title}</h2>
        </div>
        <div className="detail-heading-actions">
          {canActivate ? (
            <button
              aria-busy={activating}
              // Publishing a draft to every MCP client is the consequential
              // action in this row; the neighbours are an editor link and a
              // settings link. Give it the primary weight so the row reads.
              className="icon-button primary"
              disabled={activating}
              onClick={onActivate}
              type="button"
            >
              <Power size={16} aria-hidden="true" />
              <span>
                {activating
                  ? t("reader.activating", { defaultValue: "Activating…" })
                  : t("reader.activateDraft", {
                      defaultValue: "Activate draft",
                    })}
              </span>
            </button>
          ) : null}
          {canEdit ? (
            <Link
              className="icon-button text-button"
              to={`${workspaceTargetHref(workspaceId, "agent", detail.id, "page")}/edit`}
            >
              <FileText size={16} aria-hidden="true" />
              <span>
                {hasPendingDraft
                  ? t("reader.editPendingDraft", {
                      defaultValue: "Edit pending draft",
                    })
                  : t("reader.createDraft", { defaultValue: "Create draft" })}
              </span>
            </Link>
          ) : null}
          <Link
            className="icon-button text-button"
            to={`${workspacePath(workspaceId, "settings")}?section=agent-injection`}
          >
            <Settings2 size={16} aria-hidden="true" />
            <span>
              {t("reader.injectionSettings", {
                defaultValue: "Injection settings",
              })}
            </span>
          </Link>
        </div>
      </div>
      {displayedVersion ? (
        <div
          className="agent-reader-version-state"
          aria-label={t("reader.versionState", {
            defaultValue: "Agent version state",
          })}
        >
          <StatusPill
            compact
            status={displayedVersion.version_status}
            label={
              displayedVersion.version_status === "draft"
                ? t("reader.viewingDraft", {
                    version: displayedVersion.version_no,
                    defaultValue: "Viewing draft v{{version}}",
                  })
                : t("reader.viewingActive", {
                    version: displayedVersion.version_no,
                    defaultValue: "Viewing active v{{version}}",
                  })
            }
          />
          {hasPendingDraft ? (
            <StatusPill
              compact
              status="draft"
              label={t("reader.pendingDraft", {
                version: pendingVersion?.version_no ?? "?",
                defaultValue: "Pending draft v{{version}}",
              })}
            />
          ) : null}
          <time
            className="reader-meta-date"
            dateTime={detail.updated_at}
            title={formatVersionTimestamp(detail.updated_at, "long")}
          >
            {formatVersionTimestamp(detail.updated_at)}
          </time>
        </div>
      ) : null}
      <dl className="detail-list inline">
        <div>
          <dt>{t("reader.injection", { defaultValue: "Injection" })}</dt>
          <dd
            title={t(`categories.injectionPolicyHint.${detail.injection_policy}`, {
              defaultValue: "",
            })}
          >
            {enumLabel(t, "injectionPolicy", detail.injection_policy)}
          </dd>
        </div>
        <div>
          <dt>{t("reader.priority", { defaultValue: "Priority" })}</dt>
          <dd>{detail.priority}</dd>
        </div>
        <div>
          <dt>{t("reader.sensitivity", { defaultValue: "Sensitivity" })}</dt>
          <dd>{enumLabel(t, "sensitivity", detail.sensitivity)}</dd>
        </div>
      </dl>
      <ReaderTabs
        accent="agent"
        active={tab}
        ariaLabel={t("reader.ariaLabel", {
          defaultValue: "Agent reader views",
        })}
        idBase="agent-reader"
        onChange={onChangeTab}
        tabs={[
          {
            key: "view",
            label: t("reader.tabs.view", { defaultValue: "View" }),
          },
          {
            key: "history",
            label: t("reader.tabs.history", { defaultValue: "History" }),
            count: history?.versions.length,
          },
          {
            key: "bundle",
            label: t("reader.tabs.bundle", { defaultValue: "Bundle" }),
            count: bundles?.length,
          },
          {
            key: "activity",
            label: t("reader.tabs.activity", { defaultValue: "Activity" }),
          },
        ]}
      />
      {tab === "view" ? (
        <div
          id="agent-reader-panel-view"
          role="tabpanel"
          aria-labelledby="agent-reader-tab-view"
          tabIndex={0}
        >
          {detail.body_markdown ? (
            <MarkdownView
              body={detail.body_markdown}
              linkTargets={detail.link_targets}
              workspaceId={workspaceId}
              allowWorkspaceNavigationLinks
              stripLeadingHeading={detail.title}
            />
          ) : (
            <div className="empty-state">
              {t("reader.noBody", { defaultValue: "No body" })}
            </div>
          )}
        </div>
      ) : null}
      {tab === "history" ? (
        <div
          id="agent-reader-panel-history"
          role="tabpanel"
          aria-labelledby="agent-reader-tab-history"
          tabIndex={0}
        >
          {restoreNotice ? <StatusBanner tone="info">{restoreNotice}</StatusBanner> : null}
          {historyRecord.status === "error" ? (
            <AgentRetry message={t("history.loadFailed")} onRetry={onRetryHistory} />
          ) : null}
          {!history && historyRecord.status === "pending" ? <RouteLoading label={t("history.loading")} /> : null}
          {history ? (
            <AgentHistory
              canEdit={canEdit}
              detail={detail}
              history={history}
              onRestoreVersion={onRestoreVersion}
              onSelectVersion={onSelectVersion}
              selectedVersionId={selectedVersionId}
              workspaceId={workspaceId}
            />
          ) : null}
        </div>
      ) : null}
      {tab === "bundle" ? (
        <div
          id="agent-reader-panel-bundle"
          role="tabpanel"
          aria-labelledby="agent-reader-tab-bundle"
          tabIndex={0}
        >
          {bundleError ? (
            <StatusBanner tone="warning">{bundleError}</StatusBanner>
          ) : bundles === null ? (
            <div className="empty-state">
              {t("reader.bundleLoading", {
                defaultValue: "Loading bundles…",
              })}
            </div>
          ) : bundles.length === 0 ? (
            <div className="empty-state">
              {t("reader.bundleEmpty", {
                defaultValue: "No bundles reference this Agent page yet.",
              })}
            </div>
          ) : (
            <div className="history-list">
              {bundles.map((bundle) => (
                <div className="history-row" key={bundle.bundle_id}>
                  <div>
                    <strong>
                      {t("reader.bundleName", {
                        id: bundle.bundle_id,
                        defaultValue: "Bundle {{id}}",
                      })}
                    </strong>
                    <p>
                      {bundle.included
                        ? t("reader.bundleIncluded", {
                            defaultValue: "Page included",
                          })
                        : t("reader.bundleOmitted", {
                            defaultValue: "Page omitted",
                          })}
                      {" · "}
                      {t("reader.bundleCreated", {
                        date: formatVersionTimestamp(bundle.created_at),
                        defaultValue: "Created {{date}}",
                      })}
                    </p>
                  </div>
                  <StatusPill compact status={bundle.status} />
                  <time
                    className="meta-line"
                    dateTime={bundle.valid_until}
                    title={formatVersionTimestamp(bundle.valid_until, "long")}
                  >
                    {t("reader.bundleExpires", {
                      date: formatVersionTimestamp(bundle.valid_until),
                      defaultValue: "Expires {{date}}",
                    })}
                  </time>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : null}
      {tab === "activity" ? (
        <div
          className="wiki-empty"
          id="agent-reader-panel-activity"
          role="tabpanel"
          aria-labelledby="agent-reader-tab-activity"
          tabIndex={0}
        >
          {t("reader.noActivity", {
            defaultValue:
              "No per-page activity stream yet. MCP chats that touched this page are listed under Linked chats below, and the workspace feed lives on the Activity page.",
          })}
        </div>
      ) : null}
    </section>
  );
}

// Agent's own diffs always have two real ends: unlike Context there is no
// empty baseline to compare a first version against.
type AgentVersionPair = { from: string; to: string };

function AgentHistory({
  canEdit,
  detail,
  history,
  onRestoreVersion,
  onSelectVersion,
  selectedVersionId,
  workspaceId,
}: {
  canEdit: boolean;
  detail: AgentPageDetail;
  history: AgentChangeHistory | null;
  onRestoreVersion: (pageId: string, version: AgentVersionEntry) => Promise<void>;
  onSelectVersion: (versionId: string | null) => void;
  selectedVersionId: string | null;
  workspaceId: string;
}) {
  const { t } = useTranslation("agent");
  const { t: tShell } = useTranslation("shell");
  const [pair, setPair] = useState<AgentVersionPair | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);
  const [restoreVersionId, setRestoreVersionId] = useState<string | null>(null);
  // One restore at a time for the whole tab, whichever version or pair is on
  // screen: every Restore, the dialog's pickers and its Close wait on this.
  const restoring = restoreVersionId !== null;
  const versions = useMemo(() => history?.versions ?? [], [history?.versions]);
  const versionNodes = useMemo(() => agentHistoryNodes(versions), [versions]);
  const historyGraph = useMemo(
    () =>
      buildHistoryGraph(versionNodes, {
        headCandidateIds: [
          detail.latest_draft_version_id,
          detail.current_active_version_id,
        ],
        complete: true,
      }),
    [
      detail.current_active_version_id,
      detail.latest_draft_version_id,
      versionNodes,
    ],
  );
  const loadDiff = useCallback(
    (next: AgentVersionPair, signal: AbortSignal) =>
      diffAgentPageVersions(workspaceId, detail.id, next.from, next.to, {
        signal,
      }),
    [detail.id, workspaceId],
  );
  const {
    diff,
    error: diffError,
    loadingVersionId,
  } = useVersionPairDiff(
    pair,
    loadDiff,
    tShell("history.failedChanges", {
      defaultValue: "Failed to load changes",
    }),
  );
  const pairedVersion =
    versions.find((version) => version.version_id === pair?.to) ?? null;
  // What "Compare two versions" opens first: the newest version's own
  // Changes, or the two newest when that parent is not visible.
  const newestRow = historyGraph.rows[0];
  const defaultPair = newestRow
    ? (changesPairFor(newestRow) ??
      (historyGraph.rows[1]
        ? { from: historyGraph.rows[1].node.id, to: newestRow.node.id }
        : null))
    : null;
  useEffect(() => {
    setPair(null);
    setRestoreError(null);
    setRestoreVersionId(null);
  }, [detail.id]);
  useEffect(() => {
    setRestoreError(null);
  }, [pair]);

  function openPair(candidate: VersionPair) {
    if (restoring) {
      return;
    }
    const normalized = normalizeVersionPair(versionNodes, candidate);
    if (normalized?.from) {
      setPair({ from: normalized.from, to: normalized.to });
    }
  }

  async function restoreVersion(version: AgentVersionEntry) {
    // Restoring the version you are already on just stacks an identical one.
    if (version.is_current || restoring) {
      return;
    }
    const ok = window.confirm(
      t("history.restoreConfirm", {
        version: version.version_no,
        defaultValue:
          "Restore Agent v{{version}} as a new draft? The active version stays unchanged.",
      }),
    );
    if (!ok) {
      return;
    }
    setRestoreError(null);
    setRestoreVersionId(version.version_id);
    try {
      await onRestoreVersion(detail.id, version);
      setPair(null);
    } catch (exc) {
      setRestoreError(
        apiErrorMessage(
          exc,
          t("history.failedRestore", {
            defaultValue: "Failed to restore Agent version",
          }),
        ),
      );
    } finally {
      setRestoreVersionId(null);
    }
  }

  function renderCard(row: HistoryGraphRow<AgentVersionEntry>) {
    const version = row.entry;
    const selected = selectedVersionId === version.version_id;
    const open = pair?.to === version.version_id;
    const changes = changesPairFor(row);
    return (
      <HistoryCard
        actions={
          <>
            <HistoryActionButton
              accessibleLabel={
                selected
                  ? t("history.clearSelection", {
                      defaultValue: "Clear selection",
                    })
                  : t("history.selectVersion", {
                      defaultValue: "Select version",
                    })
              }
              icon={selected ? EyeOff : Eye}
              label={
                selected
                  ? t("history.clearShort", { defaultValue: "Clear" })
                  : t("history.selectShort", { defaultValue: "Select" })
              }
              onClick={() =>
                onSelectVersion(selected ? null : version.version_id)
              }
            />
            {/* Restoring the version already being read would only stack an
                identical one, so the current row never offers it. */}
            {canEdit && !open && !version.is_current ? (
              <HistoryActionButton
                accessibleLabel={t("history.restore", {
                  defaultValue: "Restore this version",
                })}
                busy={restoreVersionId === version.version_id}
                disabled={restoring}
                icon={RotateCcw}
                label={
                  restoreVersionId === version.version_id
                    ? t("history.restoring", { defaultValue: "Restoring" })
                    : tShell("history.restoreShort", { defaultValue: "Restore" })
                }
                onClick={() => void restoreVersion(version)}
              />
            ) : null}
            {changes ? (
              <HistoryChangesButton
                loading={loadingVersionId === version.version_id}
                onToggle={() => (open ? setPair(null) : openPair(changes))}
                open={open}
                row={row}
              />
            ) : null}
          </>
        }
        author={
          <AvatarWithTimestamp
            actorType={version.actor_type}
            name={version.actor_display_name}
            timestamp={version.created_at}
          />
        }
        badges={
          <HistoryLineDelta
            added={version.lines_added}
            removed={version.lines_removed}
          />
        }
        description={describeAgentVersion(version, t)}
        notices={
          row.relation === "hidden" || row.relation === "missing" ? (
            <HistoryChangesUnavailable />
          ) : null
        }
        row={row}
        status={<StatusPill status={version.version_status} compact />}
      />
    );
  }

  if (versions.length === 0) {
    return <div className="wiki-empty">{t("history.noVersionHistory")}</div>;
  }
  return (
    <>
      <div>
        <div className="history-compare-toolbar">
          <button
            aria-disabled={defaultPair === null}
            className="text-button"
            disabled={defaultPair === null}
            onClick={() => {
              if (defaultPair) {
                openPair(defaultPair);
              }
            }}
            type="button"
          >
            {tShell("history.compareTwo", {
              defaultValue: "Compare two versions",
            })}
          </button>
        </div>
        {restoreError ? (
          <StatusBanner tone="warning">{restoreError}</StatusBanner>
        ) : null}
        <HistoryGraphList
          accent="agent"
          graph={historyGraph}
          renderCard={renderCard}
          rowView={(row) => {
            const selected = selectedVersionId === row.node.id;
            return {
              ariaCurrent: selected ? "true" : undefined,
              className: selected ? "is-selected" : undefined,
              tone: versionTone(row.entry.version_status),
            };
          }}
        />
      </div>
      {pairedVersion && pair ? (
        <HistoryDiffDialog
          actionError={restoreError}
          diff={diff}
          error={diffError}
          loading={loadingVersionId === pair.to}
          onClose={() => setPair(null)}
          onPairChange={openPair}
          onRestore={
            canEdit && !pairedVersion.is_current
              ? () => void restoreVersion(pairedVersion)
              : undefined
          }
          pair={pair}
          restoreDisabled={restoring}
          versions={versionNodes}
        />
      ) : null}
    </>
  );
}

function SelectAgentPageHint() {
  const { t } = useTranslation("agent");
  return (
    <p className="select-target-hint">
      {t("empty.selectPrompt", {
        defaultValue:
          "Select an Agent page from the tree or table. Category folders organize pages and do not have reader content.",
      })}
    </p>
  );
}

function AgentDetail({
  detail,
  history,
  workspaceId,
}: {
  detail: AgentPageDetail | null;
  history: AgentChangeHistory | null;
  workspaceId: string;
}) {
  const { t } = useTranslation("agent");
  if (!detail) {
    return (
      <div className="inspector-empty">
        <h2>{t("detail.title", { defaultValue: "Agent detail" })}</h2>
        <p>
          {t("detail.empty", {
            defaultValue:
              "Select an Agent page to inspect policy, versions, and MCP bundle metadata.",
          })}
        </p>
      </div>
    );
  }
  const activeVersion = versionNumberFor(
    detail.current_active_version_id,
    history?.versions ?? [],
    detail.version_info?.version_no ?? null,
  );
  return (
    <div className="inspector-stack">
      <section className="inspector-section">
        <header>
          <span>{t("detail.policy", { defaultValue: "POLICY" })}</span>
        </header>
        <div className="policy-anchor">
          <span
            className={`sensitivity-badge sensitivity-${detail.sensitivity}`}
          >
            {enumLabel(t, "sensitivity", detail.sensitivity)}
          </span>
          <div>
            <strong
              title={t(
                `categories.injectionPolicyHint.${detail.injection_policy}`,
                { defaultValue: "" },
              )}
            >
              {enumLabel(t, "injectionPolicy", detail.injection_policy)}
            </strong>
            <p>
              {t("detail.priorityLine", {
                priority: detail.priority,
                category: enumLabel(t, "category", detail.category),
                defaultValue: "priority {{priority}} - {{category}}",
              })}
            </p>
          </div>
        </div>
      </section>
      <section className="inspector-section">
        <header>
          <span>{t("detail.versions", { defaultValue: "VERSIONS" })}</span>
          <span>{history?.versions.length ?? 0}</span>
        </header>
        <dl>
          <div className="version-row">
            <dt>{t("detail.active", { defaultValue: "Active" })}</dt>
            <dd>
              {activeVersion
                ? `v${activeVersion}`
                : t("detail.none", { defaultValue: "none" })}
            </dd>
          </div>
          <div className="version-row">
            <dt>{t("detail.latestDraft", { defaultValue: "Latest draft" })}</dt>
            <dd>
              {detail.latest_draft_version_id
                ? t("detail.draft", { defaultValue: "draft" })
                : t("detail.none", { defaultValue: "none" })}
            </dd>
          </div>
          <div className="version-row">
            <dt>{t("detail.status", { defaultValue: "Status" })}</dt>
            <dd>{humanizeEnum(detail.lifecycle_status)}</dd>
          </div>
        </dl>
      </section>
      <section className="inspector-section">
        <header>
          <span>{t("detail.actions", { defaultValue: "ACTIONS" })}</span>
        </header>
        <div className="inspector-actions">
          <Link
            className="icon-button text-button"
            to={`${workspacePath(workspaceId, "settings")}?section=agent-injection`}
          >
            {t("detail.openPolicySettings", {
              defaultValue: "Open policy settings",
            })}
          </Link>
        </div>
      </section>
      <ArtifactChatsSection resourceId={detail.id} resourceKind="agent_page" />
    </div>
  );
}

function versionTone(status: string) {
  if (status === "active" || status === "active_snapshot") return "active";
  if (status === "published" || status === "published_snapshot")
    return "published";
  if (status === "alternative") return "alternative";
  if (status === "draft") return "draft";
  return "superseded";
}

function describeAgentVersion(
  version: AgentVersionEntry,
  t: (key: string, options?: Record<string, unknown>) => string,
) {
  if (
    version.version_status === "active" ||
    version.version_status === "active_snapshot"
  ) {
    return t("history.describe.active", {
      defaultValue: "Active agent version",
    });
  }
  if (version.version_status === "draft") {
    return t("history.describe.draft", { defaultValue: "Draft - not active" });
  }
  return t("history.describe.status", {
    status: humanizeEnum(version.version_status),
    defaultValue: "{{status}} version",
  });
}

function normalizeAgentCategory(value: string | null) {
  return value && AGENT_PAGE_CATEGORIES.includes(value) ? value : "persona";
}

function defaultAgentBody(category: string, title: string) {
  const heading = title.trim() || humanizeEnum(category);
  return `# ${heading}\n\n`;
}

function agentDraftNotice(
  result: AgentPageDraftResult,
  t: (key: string, options?: Record<string, unknown>) => string,
) {
  if (result.next_action === "review_required") {
    return result.review_item_id
      ? t("notice.sentToReview", {
          defaultValue: "Draft saved and sent to Review.",
        })
      : t("notice.reviewRequired", {
          defaultValue: "Draft saved. Review is required before activation.",
        });
  }
  return t("notice.ownerActivationRequired", {
    defaultValue:
      "Draft saved. Owner activation is required before it becomes active.",
  });
}

function versionNumberFor(
  versionId: string | null,
  versions: AgentVersionEntry[],
  fallback: number | null,
) {
  if (!versionId) {
    return null;
  }
  return (
    versions.find((version) => version.version_id === versionId)?.version_no ??
    fallback
  );
}

function countByCategory(pages: readonly AgentPageSummary[]) {
  const counts = new Map<string, number>();
  for (const page of pages) {
    counts.set(page.category, (counts.get(page.category) ?? 0) + 1);
  }
  return counts;
}

// Thin shim over the shared domainLabel helper so the call sites below keep
// their existing (t, group, value) shape while the agent.json `labels.<group>`
// maps and acronym-aware humanized fallback are sourced from one place.
function enumLabel(
  t: TFunction,
  group: "category" | "injectionPolicy" | "sensitivity",
  value: string | null | undefined,
) {
  return domainLabel("agent", group, value, t);
}

/**
 * Relabel the seeded system category folders with the same enum label every
 * other Agent surface uses. The backend seed stores Title Case ("Agent Guide")
 * while the cards, table and dialogs render `labels.category.*` ("Agent
 * guide"), which split one concept across two casings on a single screen.
 * Crumb entries mirror the node titles, so they are rewritten by id too.
 */
function withCategoryLabels(
  nodes: TreeNodePayload[],
  t: TFunction,
): TreeNodePayload[] {
  const categorySlugById = new Map(
    nodes
      .filter(
        (node) =>
          node.is_system_node &&
          node.slug !== null &&
          AGENT_PAGE_CATEGORIES.includes(node.slug) &&
          // Only a folder still carrying its seeded name is relabelled. The
          // rename dialog is open on system folders, and overwriting a name the
          // workspace chose would make that rename look like it did nothing.
          node.title.toLowerCase() === node.slug.replace(/_/g, " "),
      )
      .map((node) => [node.id, node.slug as string]),
  );
  if (categorySlugById.size === 0) {
    return nodes;
  }
  return nodes.map((node) => {
    const ownSlug = categorySlugById.get(node.id);
    const renamedCrumbs = node.breadcrumb.some((entry) =>
      categorySlugById.has(entry.id),
    );
    if (!ownSlug && !renamedCrumbs) {
      return node;
    }
    return {
      ...node,
      title: ownSlug ? enumLabel(t, "category", ownSlug) : node.title,
      breadcrumb: node.breadcrumb.map((entry) => {
        const crumbSlug = categorySlugById.get(entry.id);
        return crumbSlug
          ? { ...entry, title: enumLabel(t, "category", crumbSlug) }
          : entry;
      }),
    };
  });
}

function categoryForTreeParent(
  parentNode: TreeNodePayload | null,
  pages: readonly AgentPageSummary[],
) {
  if (!parentNode) {
    return "persona";
  }
  if (parentNode.target_kind === "agent_page" && parentNode.target_id) {
    const parentPage = pages.find((page) => page.id === parentNode.target_id);
    if (parentPage) {
      return parentPage.category;
    }
  }
  const candidateSlugs = [
    parentNode.slug,
    ...[...parentNode.breadcrumb].reverse().map((entry) => entry.slug),
  ];
  for (const slug of candidateSlugs) {
    if (slug && AGENT_PAGE_CATEGORIES.includes(slug)) {
      return slug;
    }
  }
  return "persona";
}

function selectableMoveTargets(
  nodes: TreeNodePayload[],
  movingNode: TreeNodePayload,
) {
  return nodes.filter(
    (node) =>
      node.can_have_children &&
      node.id !== movingNode.id &&
      node.section === movingNode.section &&
      !isTreeDescendant(nodes, node.id, movingNode.id),
  );
}

function collectSubtreeNodeIds(nodes: TreeNodePayload[], rootNodeId: string) {
  const nodeIds = new Set([rootNodeId]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const node of nodes) {
      if (
        node.parent_id &&
        nodeIds.has(node.parent_id) &&
        !nodeIds.has(node.id)
      ) {
        nodeIds.add(node.id);
        changed = true;
      }
    }
  }
  return nodeIds;
}

function isTreeDescendant(
  nodes: TreeNodePayload[],
  candidateNodeId: string,
  ancestorNodeId: string,
) {
  const byId = new Map(nodes.map((node) => [node.id, node]));
  let parentId = byId.get(candidateNodeId)?.parent_id ?? null;
  while (parentId) {
    if (parentId === ancestorNodeId) {
      return true;
    }
    parentId = byId.get(parentId)?.parent_id ?? null;
  }
  return false;
}
