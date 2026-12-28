import {
  BookOpen,
  Download,
  FileArchive,
  FileText,
  Pencil,
  RefreshCw,
  Trash2,
  Upload,
} from "lucide-react";
import type { TFunction } from "i18next";
import {
  type ChangeEvent,
  type DragEvent,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";

import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";

import { ApiError, apiErrorMessage } from "../../shared/api/client";
import { translate } from "../../shared/i18n";
import {
  addLibraryItemVersion,
  deleteLibraryItem,
  fetchLibraryOriginal,
  isProtectedLibraryOriginalUrl,
  libraryOriginalRequiresWarning,
  UNAVAILABLE_LIBRARY_CAPABILITIES,
  libraryUploadAccept,
  listLibraryItemReferences,
  LibraryUploadApiError,
  matchingLibraryFormat,
  retryLibraryConversion,
  uploadLibraryFile,
} from "../../shared/api/library";
import type {
  LibraryCapabilities,
  LibraryArtifactPayload,
  LibraryItemDetail,
  LibraryItemReference,
  LibraryItemSummary,
  LibraryItemVersionPayload,
} from "../../shared/api/library";
import { fetchTreeNodeIndexPreview, type TreeNodePayload } from "../../shared/api/workspace";
import { Breadcrumbs } from "../../shared/components/Breadcrumbs";
import { ConfirmDialog } from "../../shared/components/ConfirmDialog";
import { WorkspaceFirstUseChecklist } from "../../shared/components/FirstUseChecklist";
import {
  NewItemDialog,
  type NewItemType,
} from "../../shared/components/NewItemDialog";
import { TreeSectionDialogs, TreeSectionRail, TreeSectionRetry, TreeSectionRouteContent } from "../../shared/components/TreeSection";
import { HistoryCard } from "../../shared/components/HistoryCard";
import { HistoryGraphList } from "../../shared/components/HistoryGraphList";
import { ListPanelHeader } from "../../shared/components/ListPanelHeader";
import { ReaderTabs } from "../../shared/components/ReaderTabs";
import { RecentItemsList } from "../../shared/components/RecentItemsList";
import { RouteLoading } from "../../shared/components/RouteLoading";
import { StatusBanner } from "../../shared/components/StatusBanner";
import { StatusPill } from "../../shared/components/StatusPill";
import { TreeIndexPreview } from "../../shared/components/TreeIndexPreview";
import { isSemanticSectionRoot } from "../../shared/components/treeSectionRoot";
import { WorkspaceLayout } from "../../shared/components/WorkspaceLayout";
import { targetBreadcrumbs } from "../../shared/components/treeBreadcrumbs";
import { useDocumentTitle } from "../../shared/hooks/useDocumentTitle";
import { formatVersionTimestamp } from "../../shared/lib/datetime";
import { domainLabel } from "../../shared/lib/domainLabel";
import { buildHistoryGraph } from "../../shared/lib/historyGraph";
import { isAbortError } from "../../shared/lib/abortError";
import { createUuidV4 } from "../../shared/lib/uuidV4";
import {
  contextPageHref,
  useRouteWorkspaceId,
  useWorkspaceRoute,
  workspacePath,
} from "../../shared/lib/workspaceRoutes";
import { libraryHistoryNodes } from "./libraryHistory";
import {
  UploadQueue,
  type ResilientUploadQueueStatus,
} from "../../shared/media/uploadQueue";
import { isEditorRole } from "../../shared/workspace/permissions";
import { useOptionalAuth } from "../../shared/auth/AuthContext";
import { useOptionalWorkspaceContext } from "../../shared/workspace/WorkspaceContext";
import { ArtifactChatsSection } from "../mcp-chats/ArtifactChatsSection";
import { LibrarySemanticMarkdownEditor } from "./LibrarySemanticMarkdownEditor";
import {
  currentVersionStatusKey,
  previewVersionId,
  PreviewPane,
} from "./preview/PreviewPane";

import { useLibraryScreenResources } from "./useLibraryScreenResources";

type WriteLibraryItem = (request: () => Promise<LibraryItemDetail | undefined>) => Promise<void>;

type UploadStatus = ResilientUploadQueueStatus;

type UploadEntry = {
  id: string;
  file: File;
  operationId: string;
  parentNodeId: string | null;
  status: UploadStatus;
  message?: string;
  retryable?: boolean;
  retryAfterSeconds?: number | null;
  retryAvailableAt?: number | null;
};

const EMPTY_TREE: TreeNodePayload[] = [];

const LIBRARY_NEW_ITEM_TYPE_ORDER: readonly NewItemType[] = [
  "upload",
  "folder",
];

export function LibraryScreen() {
  const { t } = useTranslation("library");
  const workspaceId = useRouteWorkspaceId();
  const route = useWorkspaceRoute();
  const location = useLocation();
  const navigate = useNavigate();
  // Codex #25: hide write affordances from viewers (the backend re-enforces).
  const auth = useOptionalAuth();
  const workspaceContext = useOptionalWorkspaceContext();
  const routeWorkspace = (workspaceContext?.workspaces ?? []).find(
    (workspace) => workspace.id === workspaceId,
  ) ?? (workspaceContext?.selectedWorkspace?.id === workspaceId
    ? workspaceContext.selectedWorkspace
    : null);
  const canEdit = isEditorRole(routeWorkspace?.role);
  const [isUploading, setIsUploading] = useState(false);
  const [uploadEntries, setUploadEntries] = useState<UploadEntry[]>([]);
  const [deleteItem, setDeleteItem] = useState<{
    detail: LibraryItemDetail;
    visit: string;
    workspaceId: string;
  } | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const uploadQueueRef = useRef<UploadQueue<UploadEntry, true> | null>(null);
  const uploadRunGenerationRef = useRef(0);
  const uploadWorkspaceIdRef = useRef<string | null>(workspaceId);
  const uploadParentNodeIdRef = useRef<string | null>(null);
  const uploadSequenceRef = useRef(0);
  useLayoutEffect(() => {
    uploadWorkspaceIdRef.current = workspaceId;
    return () => {
      uploadWorkspaceIdRef.current = null;
      uploadRunGenerationRef.current += 1;
    };
  }, [workspaceId]);
  useEffect(() => {
    uploadRunGenerationRef.current += 1;
    uploadQueueRef.current = null;
    setIsUploading(false);
    setUploadEntries([]);
  }, [workspaceId]);
  const [uploadNotice, setUploadNotice] = useState<string | null>(null);
  const [uploadNoticeActionLink, setUploadNoticeActionLink] = useState<string | null>(null);
  useEffect(() => {
    setUploadNotice(null);
    setUploadNoticeActionLink(null);
  }, [workspaceId]);
  const [searchParams] = useSearchParams();
  const requestedTargetId = route?.targetId ?? null;
  const createItemRoute = Boolean(route?.create && route.section === "library" && route.suffix.endsWith("items/new"));
  const createFolderRoute = Boolean(route?.create && route.section === "library" && route.suffix.endsWith("folders/new"));
  const createParentId = searchParams.get("parent");
  const {
    records, target, activeFolder, activeNodeId, breadcrumbNodes, createFolder, folderParent, eligibleParentNodes,
    destinations, confirmItem, captureOrigin, confirmedChange, revealCreatedTarget, runTargetWrite, settling,
    read, readInBackground, loadMore, append, rail, dialogs, routeContent, selectTarget: selectLibraryItem,
  } = useLibraryScreenResources({
    workspaceId,
    actorId: auth?.user?.user_id ?? null,
    role: routeWorkspace?.role ?? null,
    canEdit,
    visitKey: location.key,
    route: requestedTargetId &&
      (route?.targetKind === "item" || route?.targetKind === "artifact" || route?.targetKind === "folder")
      ? { kind: route.targetKind, id: requestedTargetId }
      : createItemRoute || createFolderRoute ? { kind: "create", parentId: createParentId } : { kind: "home" },
    search: searchParams,
    treeEditMessages: {
      dropReason: "Drag-and-drop move in Library explorer",
      failureMessages: { move: t("errors.moveTreeNode"), reorder: t("errors.reorderTreeNode") },
      folderParentUnavailable: t("errors.folderParentUnavailable"),
    },
  });
  const { capabilities: capabilitiesRecord, list } = records;
  const capabilities = capabilitiesRecord.value ?? UNAVAILABLE_LIBRARY_CAPABILITIES;
  const tree = records.tree.value?.nodes ?? EMPTY_TREE;
  const libraryPolicy = records.tree.value?.policies.library;
  const canUpload = canEdit && capabilitiesRecord.status === "ready" &&
    capabilities.formats.some((format) => format.upload);
  const uploadAccept = libraryUploadAccept(capabilities);
  const canCreateLibraryFolder = canEdit && (libraryPolicy?.allow_user_folder_create ?? false);
  const { node: createDialogParent, valid: createParentValid } = folderParent(createParentId);
  const selectedDetail = target?.detail ?? null;
  const pinnedArtifact = target?.view?.artifact;
  const pinnedVersion = target?.view?.version;
  const readerDetail = useMemo(
    () => selectedDetail && pinnedVersion && pinnedArtifact
      ? libraryDetailAtArtifactVersion(selectedDetail, pinnedVersion, pinnedArtifact)
      : selectedDetail,
    [selectedDetail, pinnedVersion, pinnedArtifact],
  );
  const detailFormatCapability = readerDetail ? findLibraryFormatCapability(readerDetail, capabilities) : null;
  const indexPreviewNode = activeFolder ?? (!requestedTargetId
    ? tree.find((node) => node.section === "library" && isSemanticSectionRoot(node, "Library"))
    : null);
  const overviewItems = list.value?.rows ?? [];
  const overviewTotal = list.value?.total ?? null;

  const selectedProcessingStatus = selectedDetail ? libraryProcessingStatus(selectedDetail) : null;
  const polledItemId = route?.targetKind === "item" ? target?.targetId : undefined;
  const polledVersionId = target?.versionId;
  useEffect(() => {
    if (!polledItemId || !isPollingStatus(selectedProcessingStatus)) return;
    const origin = captureOrigin();
    let cancelled = false;
    let timeoutId: ReturnType<typeof setTimeout> | null = null;
    let delayMs = 1_000;

    const schedule = (delay: number) => {
      if (cancelled || document.visibilityState === "hidden") return;
      if (timeoutId) clearTimeout(timeoutId);
      timeoutId = setTimeout(() => void poll(), delay);
    };
    const poll = async () => {
      if (cancelled || document.visibilityState === "hidden") return;
      const result = await readInBackground(origin, "detail", polledItemId, polledVersionId);
      if (cancelled) return;
      if (result?.kind === "ready") {
        const status = libraryProcessingStatus(result.value.detail);
        if (status !== selectedProcessingStatus) void read(["list"]);
        if (!isPollingStatus(status)) return;
      } else if (result) {
        return;
      }
      delayMs = Math.min(delayMs * 2, 10_000);
      schedule(delayMs);
    };
    const handleVisibilityChange = () => {
      if (document.visibilityState === "hidden") {
        if (timeoutId) clearTimeout(timeoutId);
        timeoutId = null;
      } else {
        schedule(0);
      }
    };

    document.addEventListener("visibilitychange", handleVisibilityChange);
    schedule(delayMs);
    return () => {
      cancelled = true;
      if (timeoutId) clearTimeout(timeoutId);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [captureOrigin, location.key, polledItemId, polledVersionId, read, readInBackground, selectedProcessingStatus]);

  async function handleFileInputChange(event: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.currentTarget.files ?? []);
    event.currentTarget.value = "";
    const parentNodeId = uploadParentNodeIdRef.current;
    uploadParentNodeIdRef.current = null;
    await uploadFiles(files, parentNodeId);
  }

  async function uploadFiles(files: File[], parentNodeId?: string | null) {
    if (!canUpload || uploadQueueRef.current || files.length === 0) {
      return;
    }
    let entries: UploadEntry[];
    try {
      entries = files.map((file) => ({
        id: `${Date.now()}-${uploadSequenceRef.current++}`,
        file,
        operationId: createUuidV4(),
        parentNodeId: parentNodeId ?? null,
        status: "queued" as const,
      }));
    } catch {
      setUploadNotice(t("errors.upload"));
      return;
    }
    setUploadEntries(entries);
    await runUploadEntries(entries);
  }

  async function retryUpload(id: string, retryClock: number) {
    if (!canUpload || uploadQueueRef.current) {
      return;
    }
    const entry = uploadEntries.find((candidate) => candidate.id === id);
    if (
      !entry ||
      !["failed", "cancelled", "outcome-unknown"].includes(entry.status) ||
      (entry.status === "failed" && entry.retryable !== true)
    ) {
      return;
    }
    if (
      entry.retryAvailableAt !== null &&
      entry.retryAvailableAt !== undefined &&
      retryClock < entry.retryAvailableAt
    ) {
      return;
    }
    const retryEntry: UploadEntry = {
      ...entry,
      status: "queued",
      message: undefined,
      retryable: undefined,
      retryAfterSeconds: null,
      retryAvailableAt: null,
    };
    setUploadEntries((current) =>
      current.map((candidate) => (candidate.id === id ? retryEntry : candidate)),
    );
    await runUploadEntries([retryEntry]);
  }

  async function runUploadEntries(entries: UploadEntry[]) {
    if (!canUpload || uploadQueueRef.current || entries.length === 0) {
      return;
    }
    const origin = captureOrigin();
    const runGeneration = ++uploadRunGenerationRef.current;
    // A role change during an upload releases the queue and can leave a row as Uploading.
    const isCurrentRun = () =>
      uploadRunGenerationRef.current === runGeneration &&
      uploadWorkspaceIdRef.current === workspaceId && origin.sameScope();
    setIsUploading(true);
    setUploadNotice(null);
    setUploadNoticeActionLink(null);
    const failures: { file: File; error: unknown }[] = [];
    const uploadedById = new Map<string, LibraryItemDetail>();
    const errorsById = new Map<string, unknown>();
    try {
      const batchLimit = capabilities.max_files_per_batch;
      const queue = new UploadQueue<UploadEntry, true>({
        async upload(entry, signal) {
          const index = entries.findIndex((candidate) => candidate.id === entry.id);
          const validationError = validateLibraryUploadFile(entry.file, capabilities, t);
          if (validationError) {
            const error = new LibraryUploadValidationError(validationError);
            errorsById.set(entry.id, error);
            throw error;
          }
          if (index >= batchLimit) {
            const error = new LibraryUploadValidationError(t("upload.errors.batchLimit", {
              count: batchLimit,
              defaultValue: "Select no more than {{count}} files at once.",
            }));
            errorsById.set(entry.id, error);
            throw error;
          }
          try {
            const uploaded = await uploadLibraryFile(
              workspaceId,
              entry.file,
              {
                operationId: entry.operationId,
                parentNodeId: entry.parentNodeId,
                signal,
                onConfirmed(item, created) {
                  if (item?.id && isCurrentRun()) {
                    // A replay may return an item that has since been moved.
                    revealCreatedTarget(origin, item.id, created ? entry.parentNodeId ?? undefined : undefined);
                  }
                },
              },
            );
            if (uploaded?.id) uploadedById.set(entry.id, uploaded);
          } catch (error) {
            errorsById.set(entry.id, error);
            throw error;
          }
        },
        errorMessage: (error) =>
          libraryUploadError(error, t("errors.upload"), workspaceId).message,
        onChange: (entry) => {
          if (!isCurrentRun()) return;
          const failure = entry.status === "failed"
            ? libraryUploadRetryMetadata(errorsById.get(entry.id))
            : null;
          updateUploadEntry(
            entry.id,
            entry.status,
            entry.message,
            failure?.retryable,
            failure?.retryAfterSeconds,
            failure?.retryAvailableAt,
          );
        },
      }, { activeCancelOutcomeUnknown: true });
      uploadQueueRef.current = queue;
      await Promise.all(entries.map((entry) => queue.enqueue(entry.id, entry)));
      for (const entry of queue.snapshot()) {
        if (entry.status === "failed") {
          failures.push({
            file: entry.value.file,
            error: errorsById.get(entry.id) ?? new Error(entry.message ?? "Upload failed."),
          });
        }
      }
      if (!isCurrentRun()) return;
      const lastUploaded = Array.from(uploadedById.values()).at(-1) ?? null;
      if (lastUploaded) {
        const open = origin.sameVisit();
        confirmItem(origin, lastUploaded.id, lastUploaded, { open });
        if (open) navigate(destinations.target(lastUploaded.id, searchParams), { replace: true });
      } else if (queue.snapshot().some((entry) => entry.status === "succeeded")) {
        confirmedChange(origin, { invalidate: ["tree", "list"] });
      }
      if (failures.length > 0) {
        reportUploadFailures(entries.length, failures);
      }
    } catch (exc) {
      if (!isCurrentRun()) return;
      const uploadError = libraryUploadError(exc, t("errors.upload"), workspaceId);
      setUploadNoticeActionLink(uploadError.settingsLink);
      setUploadNotice(uploadError.message);
    } finally {
      if (uploadRunGenerationRef.current === runGeneration) {
        uploadQueueRef.current = null;
        setIsUploading(false);
      }
    }
  }

  function updateUploadEntry(
    id: string,
    status: UploadStatus,
    message?: string,
    retryable?: boolean,
    retryAfterSeconds?: number | null,
    retryAvailableAt?: number | null,
  ) {
    setUploadEntries((current) =>
      current.map((entry) =>
        entry.id === id
          ? {
              ...entry,
              status,
              message,
              retryable,
              retryAfterSeconds,
              retryAvailableAt,
            }
          : entry,
      ),
    );
  }

  function cancelUpload(id: string) {
    uploadQueueRef.current?.cancel(id);
  }

  function reportUploadFailures(
    totalCount: number,
    failures: { file: File; error: unknown }[],
  ) {
    const uploadErrors = failures.map(({ error }) =>
      libraryUploadError(error, t("errors.upload"), workspaceId),
    );
    setUploadNoticeActionLink(
      uploadErrors.find((entry) => entry.settingsLink)?.settingsLink ?? null,
    );
    if (totalCount === 1) {
      setUploadNotice(uploadErrors[0].message);
      return;
    }
    setUploadNotice(
      t("upload.partialFailure", {
        defaultValue:
          "Failed to upload {{failedCount}} of {{totalCount}} files. {{details}}",
        failedCount: failures.length,
        totalCount,
        details: failures
          .map(
            ({ file }, index) => `${file.name}: ${uploadErrors[index].message}`,
          )
          .join("; "),
      }),
    );
  }

  function handleDragOver(event: DragEvent<HTMLElement>) {
    if (!canUpload || !event.dataTransfer.types.includes("Files")) {
      return;
    }
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    setIsDragOver(true);
  }

  function handleDragLeave(event: DragEvent<HTMLElement>) {
    const nextTarget = event.relatedTarget;
    if (
      nextTarget instanceof Node &&
      event.currentTarget.contains(nextTarget)
    ) {
      return;
    }
    setIsDragOver(false);
  }

  function handleDrop(event: DragEvent<HTMLElement>) {
    if (!canUpload) {
      return;
    }
    event.preventDefault();
    setIsDragOver(false);
    const files = Array.from(event.dataTransfer.files ?? []);
    void uploadFiles(files);
  }

  useDocumentTitle(selectedDetail ? libraryItemDisplayTitle(selectedDetail) : null, " - ");

  function pickFiles(parentNodeId: string | null = null) {
    if (!canUpload) return;
    uploadParentNodeIdRef.current = parentNodeId;
    fileInputRef.current?.click();
  }

  return (
    <>
      <WorkspaceLayout
        defaultInspectorOpen={false}
        inspectorLabel={t("layout.details")}
        layoutKey="library"
        leftLabel={t("layout.explorer")}
        left={({
          expandWidthLabel,
          expandWidthAtMax,
          onClose,
          onCloseDrawer,
          onExpandWidth,
        }) => (
          <TreeSectionRail
            rail={rail}
            treeRefreshError={t("errors.load")}
            title={t("libraryName")}
            emptyLabel={t("treeEmpty")}
            expandWidthLabel={expandWidthLabel}
            expandWidthAtMax={expandWidthAtMax}
            creation={canEdit ? {
              folder: canCreateLibraryFolder ? createFolder : undefined,
              // The upload queue is on the page behind the mobile drawer.
              upload: canUpload
                ? (files, parentNodeId) => {
                    onCloseDrawer();
                    return uploadFiles(files, parentNodeId);
                  }
                : undefined,
              uploadAccept,
              typeOrder: LIBRARY_NEW_ITEM_TYPE_ORDER,
            } : undefined}
            onClose={onClose}
            onExpandWidth={onExpandWidth}
          />
        )}
        main={
          <section
            className={`feature-main feature-main--reader library-main ${canUpload && isDragOver ? "feature-main--drag-over" : ""}`}
            onDragLeave={handleDragLeave}
            onDragOver={handleDragOver}
            onDrop={handleDrop}
          >
            {canUpload ? (
              <input
                ref={fileInputRef}
                aria-label={t("upload.title")}
                hidden
                tabIndex={-1}
                type="file"
                accept={uploadAccept}
                multiple
                onChange={handleFileInputChange}
              />
            ) : null}
            {canUpload && isDragOver ? (
              <div className="upload-drop-overlay" aria-hidden="true">
                <Upload size={32} />
                <span>{t("upload.drop")}</span>
              </div>
            ) : null}
            <Breadcrumbs
              items={targetBreadcrumbs({
                basePath: workspacePath(workspaceId, "library"),
                workspaceId,
                rootLabel: t("libraryName"),
                nodes: breadcrumbNodes,
                targetId: selectedDetail?.id,
                targetNodeId: activeNodeId ?? undefined,
                fallbackLabel: selectedDetail
                  ? libraryItemDisplayTitle(selectedDetail)
                  : undefined,
              })}
            />
            {!requestedTargetId || activeFolder ? (
              <div className="feature-header">
                <div>
                  <p className="eyebrow">
                    {t("overview.eyebrow", { defaultValue: "Reference store" })}
                  </p>
                  <h1>{t("overview.title", { defaultValue: "Library" })}</h1>
                </div>
                <div className="feature-header-actions">
                  {canUpload && overviewItems.length > 0 ? (
                      <button
                        className="icon-button primary"
                        disabled={isUploading}
                        type="button"
                        onClick={() => pickFiles()}
                      >
                        <Upload size={16} aria-hidden="true" />
                        <span>
                          {isUploading
                            ? t("upload.uploading")
                            : t("upload.action")}
                        </span>
                      </button>
                  ) : null}
                </div>
              </div>
            ) : null}
            {canEdit && !capabilitiesRecord.value && capabilitiesRecord.status === "pending" ? (
              <RouteLoading label={t("loading")} />
            ) : null}
            {capabilitiesRecord.status === "error" ? (
              <TreeSectionRetry
                message={capabilitiesRecord.value
                  ? apiErrorMessage(capabilitiesRecord.error, t("errors.load"))
                  : t("upload.errors.capabilitiesUnavailable")}
                onRetry={() => void read(["capabilities"])}
              />
            ) : null}
            {uploadNotice ? (
              <StatusBanner
                tone="warning"
                action={uploadNoticeActionLink ? (
                  <Link className="icon-button text-button" to={uploadNoticeActionLink}>
                    {t("upload.openPolicySettings")}
                  </Link>
                ) : undefined}
              >
                {uploadNotice}
              </StatusBanner>
            ) : null}
            <UploadStatusRegion
              entries={uploadEntries}
              retryDisabled={isUploading || !canUpload}
              onCancel={cancelUpload}
              onRetry={retryUpload}
            />
            {list.status === "error" ? (
              <TreeSectionRetry message={apiErrorMessage(list.error, t("errors.load"))} onRetry={() => void read(["list"])} />
            ) : null}
            <TreeSectionRouteContent
              route={routeContent}
              messages={{
                loadingTarget: t("loading"),
                loadError: t("errors.loadDetail"),
                unavailable: t("errors.itemUnavailable"),
              }}
            >
              {indexPreviewNode ? (
                <TreeIndexPreview
                  key={`${workspaceId}:${indexPreviewNode.id}`}
                  loadIndexPreview={() =>
                    fetchTreeNodeIndexPreview(workspaceId, indexPreviewNode.id)
                  }
                  nodeId={indexPreviewNode.id}
                  nodes={tree}
                  workspaceId={workspaceId}
                />
              ) : null}
              {!selectedDetail ? (
                !list.value ? (list.status === "pending" ? <RouteLoading label={t("loading")} /> : null)
                : overviewItems.length === 0 ? (
                  <LibraryList
                    activeId={null}
                    onSelect={selectLibraryItem}
                    workspaceId={workspaceId}
                    onUpload={
                      canUpload ? () => pickFiles() : undefined
                    }
                    items={[]}
                  />
                ) : (
                  <RecentItemsList
                    kind="library"
                    items={overviewItems.map((item) => ({
                      ...item,
                      // RecentItem.title is non-null; Library items can lack a
                      // title, so fall back to the uri (also shown as subtitle).
                      title: libraryItemDisplayTitle(item),
                      lifecycle_status:
                        libraryProcessingStatus(item) ?? item.lifecycle_status,
                    }))}
                    total={overviewTotal}
                    hasMore={list.value.hasMore}
                    loading={append.pending || list.status === "pending"}
                    onLoadMore={loadMore}
                    onSelect={selectLibraryItem}
                    activeId={null}
                    headingLabel={t("panel.recentHeading", {
                      defaultValue: "Recent updates",
                    })}
                    emptyHeading={t("overview.empty", {
                      defaultValue: "No Library items yet",
                    })}
                    loadMoreLabel={t("overview.loadMore", {
                      defaultValue: "Load more",
                    })}
                    loadingMoreLabel={t("overview.loadingMore", {
                      defaultValue: "Loading…",
                    })}
                    noun={t("panel.items", {
                      count: overviewTotal ?? overviewItems.length,
                      defaultValue_one: "item",
                      defaultValue_other: "items",
                    })}
                    renderRow={(item, isActive) => (
                      <button
                        aria-pressed={isActive}
                        className={`entity-row selectable-row ${
                          isActive ? "active" : ""
                        }`}
                        key={item.id}
                        type="button"
                        onClick={() => selectLibraryItem(item.id)}
                      >
                        <BookOpen size={16} aria-hidden="true" />
                        <div>
                          <strong>{libraryItemDisplayTitle(item)}</strong>
                          {sourceSubtitle(item) ? <p>{sourceSubtitle(item)}</p> : null}
                        </div>
                        <span>{domainLabel("library", "connectorType", item.connector_type)}</span>
                        <StatusPill
                          status={libraryProcessingStatus(item) ?? item.lifecycle_status}
                          tone={libraryStatusTone(
                            libraryProcessingStatus(item) ?? item.lifecycle_status,
                          )}
                          label={domainLabel(
                            "library",
                            "processingStatus",
                            libraryProcessingStatus(item) ?? item.lifecycle_status,
                          )}
                          compact
                        />
                      </button>
                    )}
                  />
                )
              ) : null}
              {append.error ? (
                <TreeSectionRetry message={apiErrorMessage(append.error, t("errors.load"))} onRetry={loadMore} />
              ) : null}
              {readerDetail ? (
                <LibraryReader
                  canEdit={canEdit}
                  canUpload={canUpload}
                  capabilities={capabilities}
                  detail={readerDetail}
                  key={`${workspaceId}:${readerDetail.id}:${readerDetail.current_version?.id ?? "none"}`}
                  workspaceId={workspaceId}
                  previewKind={detailFormatCapability?.preview_kind ?? null}
                  writeSettling={settling(readerDetail.id)}
                  onDelete={() => setDeleteItem({ detail: readerDetail, visit: location.key, workspaceId })}
                  writeItem={(request) => {
                    const origin = captureOrigin();
                    return runTargetWrite(origin, readerDetail.id, undefined, request, (updated) =>
                      confirmItem(origin, readerDetail.id, updated, {
                        expectedVersion: target?.versionId ?? null,
                      }),
                    );
                  }}
                />
              ) : null}
            </TreeSectionRouteContent>
          </section>
        }
        inspector={
          readerDetail ? <LibraryInspector detail={readerDetail} /> : undefined
        }
      />
      {(createItemRoute || createFolderRoute) && canEdit && createParentValid ? (
        <NewItemDialog
          key={`${location.pathname}?${searchParams.toString()}`}
          canCreateFolder={canCreateLibraryFolder}
          canCreatePage={false}
          canUpload={canUpload}
          typeOrder={LIBRARY_NEW_ITEM_TYPE_ORDER}
          uploadAccept={uploadAccept}
          initialItemType={createFolderRoute ? "folder" : "upload"}
          initialItemTypePending={createFolderRoute
            ? records.tree.value === null
            : capabilitiesRecord.status === "idle" || capabilitiesRecord.status === "pending"}
          initialParentId={createParentId ?? ""}
          parentLabel={createDialogParent?.title ?? t("libraryName")}
          parentNodes={eligibleParentNodes}
          rootLabel={t("libraryName")}
          onClose={(reason) => {
            if (reason === "cancel") {
              navigate(destinations.home(searchParams), { replace: true });
            }
          }}
          onPickFiles={(files, parentNodeId) => {
            const upload = uploadFiles(files, parentNodeId);
            if (createItemRoute) navigate(destinations.home(searchParams), { replace: true });
            return upload;
          }}
          onSubmit={(input) =>
            createFolder({
              parentNodeId: input.parentNodeId,
              slug: input.slug,
              title: input.title,
            })
          }
        />
      ) : null}
      <TreeSectionDialogs dialogs={dialogs} />
      {canEdit && deleteItem?.visit === location.key && deleteItem.workspaceId === workspaceId ? (
        <LibraryDeleteDialog
          workspaceId={workspaceId}
          item={deleteItem.detail}
          onClose={() => setDeleteItem(null)}
          writeSettling={settling(deleteItem.detail.id)}
          deleteItem={() => {
            const origin = captureOrigin();
            const id = deleteItem.detail.id;
            return runTargetWrite(origin, id, undefined, () => deleteLibraryItem(workspaceId, id), () =>
              confirmedChange(origin, { invalidate: ["tree", "list"], removedTargets: [id] }),
            );
          }}
        />
      ) : null}
    </>
  );
}

// An upload:// handle is internal plumbing — a workspace UUID plus the file
// name already shown as the title. A web source keeps its URL, which tells the
// reader where the material came from. Uploads fall back to the format so the
// row keeps its second line (a one-line row broke the list's rhythm) without
// repeating the "Manual upload" connector already shown on the right.
function UploadStatusRegion({
  entries,
  retryDisabled,
  onCancel,
  onRetry,
}: {
  entries: UploadEntry[];
  retryDisabled: boolean;
  onCancel: (id: string) => void;
  onRetry: (id: string, retryClock: number) => void;
}) {
  const { t } = useTranslation("library");
  // An object, so every tick starts the next one: a timer can fire so early
  // that the clock still reads the same millisecond.
  const [clock, setClock] = useState(() => ({ now: Date.now() }));
  const { now } = clock;
  useEffect(() => {
    const nextAvailableAt = entries
      .map((entry) => entry.retryAvailableAt)
      .filter((value): value is number => typeof value === "number" && value > clock.now)
      .sort((left, right) => left - right)[0];
    if (nextAvailableAt === undefined) return;
    const timer = window.setTimeout(
      () => setClock({ now: Date.now() }),
      Math.min(1_000, Math.max(1, nextAvailableAt - Date.now())),
    );
    return () => window.clearTimeout(timer);
  }, [clock, entries]);
  if (entries.length === 0) return null;
  return (
    <section
      aria-label={t("upload.queue", { defaultValue: "Upload queue" })}
      aria-live="polite"
      aria-relevant="additions text"
      className="feature-section library-upload-queue"
    >
      <p className="library-upload-queue-title">
        {t("upload.queue", { defaultValue: "Upload queue" })}
      </p>
      <ul>
        {entries.map((entry) => (
          <li className="library-upload-row" key={entry.id}>
            <span className="library-upload-name">{entry.file.name}</span>{" "}
            <StatusPill
              compact
              status={entry.status}
              tone={libraryStatusTone(entry.status)}
              label={t(`upload.status.${entry.status}`, {
                defaultValue: entry.status,
              })}
            />
            <span className="library-upload-row-actions">
            {entry.status === "queued" || entry.status === "uploading" ? (
              <button
                className="text-button compact-button"
                type="button"
                onClick={() => onCancel(entry.id)}
              >
                {t("upload.cancel", { defaultValue: "Cancel" })}
              </button>
            ) : null}
            {((entry.status === "failed" && entry.retryable === true) ||
            entry.status === "cancelled" ||
            entry.status === "outcome-unknown") ? (
              <button
                aria-label={t("upload.retryAriaLabel", {
                  defaultValue: "Retry upload for {{name}}",
                  name: entry.file.name,
                })}
                aria-describedby={libraryUploadRetryDelaySeconds(entry, now) > 0
                  ? `library-upload-retry-${entry.id}`
                  : undefined}
                className="text-button compact-button"
                type="button"
                disabled={
                  retryDisabled || libraryUploadRetryDelaySeconds(entry, now) > 0
                }
                onClick={() => onRetry(entry.id, now)}
              >
                {t("shell:actions.retry")}
              </button>
            ) : null}
            {entry.status === "failed" &&
            entry.retryable === true &&
            libraryUploadRetryDelaySeconds(entry, now) > 0 ? (
              <span
                className="library-upload-retry-after"
                id={`library-upload-retry-${entry.id}`}
              >
                {t("upload.retryAfter", {
                  seconds: libraryUploadRetryDelaySeconds(entry, now),
                  defaultValue: "Try again in {{seconds}} seconds.",
                })}
              </span>
            ) : null}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

function sourceSubtitle(item: {
  title?: string | null;
  uri: string;
  format_hint: string;
}) {
  if (item.uri.startsWith("upload://")) {
    return domainLabel("library", "format", item.format_hint);
  }
  return item.uri;
}

function libraryItemDisplayTitle(item: {
  title?: string | null;
  uri: string;
  format_hint: string;
}) {
  if (item.title) return item.title;
  if (!item.uri.startsWith("upload://")) return item.uri;
  return domainLabel("library", "format", item.format_hint);
}

function LibraryDeleteDialog({
  workspaceId,
  item,
  onClose,
  deleteItem,
  writeSettling,
}: {
  workspaceId: string;
  item: LibraryItemDetail;
  onClose: () => void;
  deleteItem: () => Promise<void>;
  writeSettling: boolean;
}) {
  const [references, setReferences] = useState<LibraryItemReference[] | null>(
    null,
  );
  const { t } = useTranslation("library");
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    let cancelled = false;
    listLibraryItemReferences(workspaceId, item.id)
      .then((refs) => {
        if (!cancelled) {
          setReferences(refs);
        }
      })
      .catch((exc) => {
        if (!cancelled) {
          setError(libraryErrorMessage(
            exc,
            t("deleteDialog.errors.loadReferences"),
          ));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [item.id, t, workspaceId]);

  const referenced = (references?.length ?? 0) > 0;
  const title = libraryItemDisplayTitle(item);

  function requestClose() {
    if (!deleting) {
      onClose();
    }
  }

  async function confirmDelete() {
    setDeleting(true);
    setError(null);
    try {
      await deleteItem();
    } catch (exc) {
      setError(libraryErrorMessage(exc, t("deleteDialog.errors.delete")));
    } finally {
      setDeleting(false);
    }
  }

  return (
    <ConfirmDialog
      busy={deleting}
      busyLabel={t("deleteDialog.deleting", { defaultValue: "Deleting" })}
      closeLabel={t("deleteDialog.closeDialog", {
        defaultValue: "Close delete dialog",
      })}
      confirmDisabled={references === null || writeSettling}
      confirmLabel={t("shell:actions.delete")}
      error={error}
      labelledBy="delete-item-title"
      onCancel={requestClose}
      onConfirm={() => void confirmDelete()}
      title={t("deleteDialog.title", {
        defaultValue: "Delete {{title}}",
        title,
      })}
      tone="danger"
    >
      {references === null && !error ? (
        <p className="feature-subtitle">
          {t("deleteDialog.checking", {
            defaultValue: "Checking references…",
          })}
        </p>
      ) : referenced ? (
        <>
          <StatusBanner tone="warning">
            {references!.length === 1
              ? t("deleteDialog.referenced_one", {
                  defaultValue:
                    "1 page cites this item. Deleting it leaves a deleted-item marker on that page and notifies reviewers.",
                })
              : t("deleteDialog.referenced_other", {
                  count: references!.length,
                  defaultValue:
                    "{{count}} pages cite this item. Deleting it leaves deleted-item markers on those pages and notifies reviewers.",
                })}
          </StatusBanner>
          <ul className="library-reference-list">
            {references!.map((reference) => (
              <li key={reference.id}>
                <Link to={contextPageHref(workspaceId, reference.id)}>
                  {reference.title ?? reference.slug}
                </Link>
              </li>
            ))}
          </ul>
        </>
      ) : (
        <p className="feature-subtitle">
          {t("deleteDialog.unreferenced", {
            defaultValue:
              "This permanently deletes the item and all its versions. This cannot be undone.",
          })}
        </p>
      )}
    </ConfirmDialog>
  );
}

function libraryErrorMessage(exc: unknown, fallback: string) {
  return exc instanceof ApiError || exc instanceof LibraryUploadValidationError
    ? exc.message
    : fallback;
}

class LibraryUploadValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "LibraryUploadValidationError";
  }
}

function libraryUploadError(exc: unknown, fallback: string, workspaceId: string) {
  if (
    exc instanceof ApiError &&
    (exc.body.error_code === "library_upload_too_large" ||
      exc.body.error_code === "too_large")
  ) {
    return {
      message: exc.message,
      settingsLink: exc.body.settings_link ?? `${workspacePath(workspaceId, "settings")}?section=library`,
    };
  }
  return {
    message: libraryErrorMessage(exc, fallback),
    settingsLink: null,
  };
}

function LibraryList({
  items,
  activeId,
  onSelect,
  onUpload,
  workspaceId,
}: {
  items: LibraryItemSummary[];
  activeId: string | null;
  onSelect: (libraryItemId: string) => void;
  onUpload?: () => void;
  workspaceId: string;
}) {
  const { t } = useTranslation("library");
  if (items.length === 0) {
    return (
      <div className="empty-state empty-state-rich">
        <BookOpen size={22} aria-hidden="true" />
        <h2>{t("overview.empty", { defaultValue: "No Library items yet" })}</h2>
        <p>
          {t("overview.emptyDescription", {
            defaultValue:
              "Library stores trusted source material that Context pages and Ask answers should cite.",
          })}
        </p>
        <WorkspaceFirstUseChecklist nextStep="library" />
        <div className="empty-state-actions">
          {onUpload ? (
            <button
              className="icon-button primary"
              type="button"
              onClick={onUpload}
            >
              {t("overview.addFirst", {
                defaultValue: "Add first Library item",
              })}
            </button>
          ) : null}
          <Link className="icon-button text-button" to={workspacePath(workspaceId, "context")}>
            {t("overview.openContext", { defaultValue: "Open Context" })}
          </Link>
        </div>
      </div>
    );
  }
  const countLabel = t("panel.items", {
    count: items.length,
    defaultValue_one: "item",
    defaultValue_other: "items",
  });
  return (
    <section className="feature-section">
      <ListPanelHeader
        title={t("panel.itemsHeading", { defaultValue: "Items" })}
        count={items.length}
        unit={countLabel}
      />
      <div className="entity-list">
        {items.map((item) => (
          <button
            aria-pressed={item.id === activeId}
            className={`entity-row selectable-row ${
              item.id === activeId ? "active" : ""
            }`}
            key={item.id}
            type="button"
            onClick={() => onSelect(item.id)}
          >
            <BookOpen size={16} aria-hidden="true" />
            <div>
              <strong>{libraryItemDisplayTitle(item)}</strong>
              {sourceSubtitle(item) ? <p>{sourceSubtitle(item)}</p> : null}
            </div>
            <span>{domainLabel("library", "connectorType", item.connector_type)}</span>
            <StatusPill
              status={libraryProcessingStatus(item) ?? item.lifecycle_status}
              tone={libraryStatusTone(
                libraryProcessingStatus(item) ?? item.lifecycle_status,
              )}
              label={domainLabel(
                "library",
                "processingStatus",
                libraryProcessingStatus(item) ?? item.lifecycle_status,
              )}
              compact
            />
          </button>
        ))}
      </div>
    </section>
  );
}

function LibraryReader({
  canEdit,
  canUpload,
  capabilities,
  detail,
  onDelete,
  writeItem,
  writeSettling,
  previewKind,
  workspaceId,
}: {
  canEdit: boolean;
  canUpload: boolean;
  capabilities: LibraryCapabilities;
  detail: LibraryItemDetail | null;
  onDelete: () => void;
  writeItem: WriteLibraryItem;
  writeSettling: boolean;
  previewKind: string | null;
  workspaceId: string;
}) {
  const { t } = useTranslation("library");
  const [tab, setTab] = useState<"view" | "history" | "activity">("view");
  const [editingMarkdown, setEditingMarkdown] = useState(false);
  const [previewRefresh, setPreviewRefresh] = useState(0);
  const [conversionRetryStatus, setConversionRetryStatus] = useState<
    "idle" | "retrying" | "failed"
  >("idle");
  const [conversionRetryError, setConversionRetryError] = useState<string | null>(null);
  const editableVersionId = editableLibraryMarkdownVersionId(detail);
  // D-9/§3-H: the editable version is only ever the item's actual latest
  // version now (doc §3-D removed History's past-version preview, so there
  // is no other version screen to diverge from).
  const currentVersionId = detail
    ? (detail.current_version?.id ?? detail.current_version_id ?? null)
    : null;
  const canEditCurrentVersion =
    editableVersionId !== null && editableVersionId === currentVersionId;
  const originalUrl = detail ? libraryOriginalUrl(detail) : null;
  useEffect(() => {
    setTab("view");
    setEditingMarkdown(false);
    setPreviewRefresh(0);
  }, [detail?.id]);
  useEffect(() => {
    setConversionRetryStatus("idle");
    setConversionRetryError(null);
  }, [detail?.current_version?.id, detail?.id]);
  useEffect(() => {
    setEditingMarkdown(false);
  }, [editableVersionId]);
  if (!detail) {
    return null;
  }
  const retryableConversionVersion =
    canEdit && detail.current_version?.conversion?.retryable
      ? detail.current_version
      : null;
  // §3-D: Library always displays the latest version, so this is simply the
  // current version's own conversion-lifecycle status -- no more "only when
  // the displayed version happens to be current" gate.
  const displayedConversionStatusKey = currentVersionStatusKey(detail);
  async function retryConversion() {
    if (!retryableConversionVersion || writeSettling) {
      return;
    }
    setConversionRetryStatus("retrying");
    setConversionRetryError(null);
    try {
      await writeItem(() => retryLibraryConversion(workspaceId, retryableConversionVersion.id));
      setConversionRetryStatus("idle");
    } catch (caught) {
      setConversionRetryStatus("failed");
      setConversionRetryError(
        caught instanceof ApiError
          ? caught.displayMessage
          : t("reader.retryConversionFailed", {
              defaultValue: "Document conversion could not be retried.",
            }),
      );
    }
  }
  const hasTrailingActions =
    Boolean(originalUrl) || canEdit || Boolean(canEdit && editableVersionId);
  // Retry lives in the conversion banner inside the view panel (merge of
  // fix/Epic-1/Lint-Library), not here: the banner already states the
  // conversion status it belongs to, and a second copy in the heading row
  // rendered the same button twice whenever a conversion was retryable.
  const readerActions = hasTrailingActions ? (
    <div className="library-reader-actions">
      {canEdit && canEditCurrentVersion && !editingMarkdown ? (
        <button
          className="icon-button text-button library-reader-edit-action"
          type="button"
          onClick={() => {
            setTab("view");
            setEditingMarkdown(true);
          }}
        >
          <Pencil size={16} aria-hidden="true" />
          <span>{t("reader.edit", { defaultValue: "Edit Markdown" })}</span>
        </button>
      ) : null}
      {canUpload ? (
        <LibraryAddVersionAction
          capabilities={capabilities}
          detail={detail}
          workspaceId={workspaceId}
          writeItem={writeItem}
          writeSettling={writeSettling}
        />
      ) : null}
      {originalUrl ? (
        <LibraryOriginalDownloadAction
          detail={detail}
          originalUrl={originalUrl}
        />
      ) : null}
      {canEdit ? (
        <button
          aria-label={t("shell:actions.delete")}
          className="icon-button danger library-delete-action library-reader-delete-action"
          type="button"
          disabled={writeSettling}
          onClick={onDelete}
        >
          <Trash2 size={16} aria-hidden="true" />
          <span>{t("shell:actions.delete")}</span>
        </button>
      ) : null}
    </div>
  ) : null;
  return (
    <section className="feature-section detail-section library-reader-detail">
      <div className="detail-heading">
        <div>
          <h2>{libraryItemDisplayTitle(detail)}</h2>
        </div>
        {readerActions ? (
          <div className="detail-heading-actions">{readerActions}</div>
        ) : null}
      </div>
      <div className="reader-meta-row">
        <span className="reader-chip">
          {domainLabel("library", "connectorType", detail.connector_type)}
        </span>
        <span className="reader-chip">
          {domainLabel("library", "format", detail.format_hint)}
        </span>
        <span>v{detail.current_version?.version_no ?? "none"}</span>
        <StatusPill
          status={libraryProcessingStatus(detail) ?? detail.lifecycle_status}
          tone={libraryStatusTone(
            libraryProcessingStatus(detail) ?? detail.lifecycle_status,
          )}
          label={domainLabel(
            "library",
            "processingStatus",
            libraryProcessingStatus(detail) ?? detail.lifecycle_status,
          )}
          compact
        />
        <time
          className="reader-meta-date"
          dateTime={detail.updated_at}
          title={formatVersionTimestamp(detail.updated_at, "long")}
        >
          {t("reader.updated", {
            value: formatVersionTimestamp(detail.updated_at),
          })}
        </time>
      </div>
      <ReaderTabs
        accent="library"
        active={tab}
        ariaLabel={t("reader.ariaLabel")}
        idBase="library-reader"
        onChange={setTab}
        tabs={[
          { key: "view", label: t("reader.tabs.view") },
          {
            key: "history",
            label: t("reader.tabs.history"),
            count: detail.versions.length,
          },
          { key: "activity", label: t("reader.tabs.activity") },
        ]}
      />
      {tab === "view" ? (
        <div
          id="library-reader-panel-view"
          role="tabpanel"
          aria-labelledby="library-reader-tab-view"
          tabIndex={0}
        >
          {editingMarkdown && editableVersionId ? (
            <LibrarySemanticMarkdownEditor
              onCancel={() => setEditingMarkdown(false)}
              onSaved={() => setPreviewRefresh((current) => current + 1)}
              versionId={editableVersionId}
              workspaceId={workspaceId}
            />
          ) : (
            <>
              {displayedConversionStatusKey ? (
                <div
                  className="library-preview-notice library-preview-conversion-banner"
                  role="status"
                >
                  <p>{t(displayedConversionStatusKey)}</p>
                  {retryableConversionVersion ? (
                    <div className="library-preview-state-actions">
                      <button aria-label={t("reader.retryConversion", {
                                defaultValue: "Retry conversion",
                              })}
                        aria-busy={conversionRetryStatus === "retrying"}
                        className="icon-button text-button"
                        disabled={writeSettling}
                        type="button"
                        onClick={() => void retryConversion()}
                      >
                        <RefreshCw size={16} aria-hidden="true" />
                        <span>
                          {conversionRetryStatus === "retrying"
                            ? t("reader.retryingConversion", {
                                defaultValue: "Retrying conversion…",
                              })
                            : t("shell:actions.retry")}
                        </span>
                      </button>
                      {conversionRetryError ? (
                        <span
                          className="library-reader-conversion-retry-error"
                          role="alert"
                        >
                          {conversionRetryError}
                        </span>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}
              <PreviewPane
                key={`${detail.id}:${previewRefresh}`}
                detail={detail}
                legacyPreviewKind={previewKind}
                workspaceId={workspaceId}
              />
            </>
          )}
        </div>
      ) : null}
      {tab === "history" ? (
        <div
          id="library-reader-panel-history"
          role="tabpanel"
          aria-labelledby="library-reader-tab-history"
          tabIndex={0}
        >
          <LibraryHistory detail={detail} />
        </div>
      ) : null}
      {/* No in-app reader for this one yet. The tab stays reachable and says
          where the data lives instead of rendering dimmed -- a native
          `disabled` button leaves the tab ring, so its `title` was unreachable
          by keyboard and unrendered by browsers. */}
      {tab === "activity" ? (
        <div
          className="wiki-empty"
          id="library-reader-panel-activity"
          role="tabpanel"
          aria-labelledby="library-reader-tab-activity"
          tabIndex={0}
        >
          {t("reader.noActivity", {
            defaultValue:
              "No per-source activity stream yet. Uploads and revisions are under History, and the workspace feed lives on the Activity page.",
          })}
        </div>
      ) : null}
    </section>
  );
}

function isBrowserReadableSourceUrl(value: string) {
  const trimmed = value.trim();
  return (
    !trimmed.startsWith("upload://") &&
    (/^https?:\/\//i.test(trimmed) ||
      trimmed.startsWith("/") ||
      trimmed.startsWith("blob:"))
  );
}

/**
 * P10.2: uploads a new version onto the CURRENT item via the explicit
 * add-a-version command (never the create-new-item upload) -- see
 * `addLibraryItemVersion` in shared/api/library.ts. The server always makes
 * the accepted version the item's new current_version, so the caller only
 * needs to swap in the returned detail.
 */
function LibraryAddVersionAction({
  capabilities,
  detail,
  workspaceId,
  writeItem,
  writeSettling,
}: {
  capabilities: LibraryCapabilities;
  detail: LibraryItemDetail;
  workspaceId: string;
  writeItem: WriteLibraryItem;
  writeSettling: boolean;
}) {
  const { t } = useTranslation("library");
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [status, setStatus] = useState<"idle" | "uploading" | "failed">("idle");
  const [error, setError] = useState<string | null>(null);
  const [errorActionLink, setErrorActionLink] = useState<string | null>(null);
  const uploadAccept = libraryUploadAccept(capabilities);

  useEffect(() => {
    setStatus("idle");
    setError(null);
    setErrorActionLink(null);
  }, [detail.id]);

  async function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0] ?? null;
    event.currentTarget.value = "";
    if (!file || writeSettling) {
      return;
    }
    const validationError = validateLibraryUploadFile(file, capabilities, t);
    if (validationError) {
      setStatus("failed");
      setError(validationError);
      setErrorActionLink(null);
      return;
    }
    setStatus("uploading");
    setError(null);
    setErrorActionLink(null);
    try {
      await writeItem(() => addLibraryItemVersion(workspaceId, detail.id, file, {
        operationId: createUuidV4(),
      }));
      setStatus("idle");
    } catch (exc) {
      const uploadError = libraryUploadError(exc, t("errors.upload"), workspaceId);
      setStatus("failed");
      setError(uploadError.message);
      setErrorActionLink(uploadError.settingsLink);
    }
  }

  const label = status === "uploading"
    ? t("reader.addingVersion", { defaultValue: "Uploading new version…" })
    : t("reader.addVersion", { defaultValue: "Upload new version" });

  return (
    <div className="library-reader-add-version-action">
      <input
        ref={fileInputRef}
        aria-label={label}
        hidden
        tabIndex={-1}
        type="file"
        accept={uploadAccept}
        onChange={(event) => void handleFileChange(event)}
      />
      <button
        aria-busy={status === "uploading"}
        className="icon-button text-button"
        disabled={writeSettling}
        type="button"
        onClick={() => fileInputRef.current?.click()}
      >
        <Upload size={16} aria-hidden="true" />
        <span>{label}</span>
      </button>
      {error ? (
        <span className="library-reader-add-version-error" role="alert">
          {error}{" "}
          {errorActionLink ? (
            <Link to={errorActionLink}>
              {t("upload.openPolicySettings")}
            </Link>
          ) : null}
        </span>
      ) : null}
    </div>
  );
}

function LibraryOriginalDownloadAction({
  compactLabel,
  detail,
  downloadingLabel,
  label,
  originalUrl,
}: {
  /** History rows: the short visible label, shown like every other History
   * action (icon alone on narrow screens). The accessible name stays `label`. */
  compactLabel?: string;
  detail: LibraryItemDetail;
  /** Overrides the default "Download original file" / "Downloading…" pair --
   * e.g. History's per-row action names the specific version instead. */
  downloadingLabel?: string;
  label?: string;
  originalUrl: string;
}) {
  const { t } = useTranslation("library");
  const downloadControllerRef = useRef<AbortController | null>(null);
  const [status, setStatus] = useState<"idle" | "downloading" | "failed">("idle");
  const [error, setError] = useState<string | null>(null);
  const protectedOriginalUrl = isProtectedLibraryOriginalUrl(originalUrl)
    ? originalUrl
    : null;
  const requiresOriginalWarning = libraryOriginalRequiresWarning(detail.format_hint);

  function confirmOriginalDownload() {
    return !requiresOriginalWarning || window.confirm(
      t("reader.potentiallyActiveOriginalDownloadWarning", {
        defaultValue:
          "dtxWiki does not execute this file during preview, but the original may contain active content that another application can run after download. Download only if you trust the file.",
      }),
    );
  }

  useEffect(() => {
    setStatus("idle");
    setError(null);
    return () => downloadControllerRef.current?.abort();
  }, [detail.id, originalUrl]);

  async function downloadOriginal() {
    if (!protectedOriginalUrl || status === "downloading") return;
    if (!confirmOriginalDownload()) return;
    downloadControllerRef.current?.abort();
    const controller = new AbortController();
    downloadControllerRef.current = controller;
    setStatus("downloading");
    setError(null);
    try {
      const download = await fetchLibraryOriginal(
        protectedOriginalUrl,
        controller.signal,
      );
      if (controller.signal.aborted) return;
      const objectUrl = URL.createObjectURL(download.blob);
      const anchor = document.createElement("a");
      try {
        anchor.href = objectUrl;
        anchor.download = download.filename ?? "library-original";
        anchor.hidden = true;
        document.body.append(anchor);
        anchor.click();
      } finally {
        anchor.remove();
        URL.revokeObjectURL(objectUrl);
      }
      setStatus("idle");
    } catch (caught) {
      if (controller.signal.aborted || isAbortError(caught)) return;
      setStatus("failed");
      setError(
        caught instanceof ApiError
          ? caught.displayMessage
          : t("reader.downloadFailed", {
              defaultValue: "The original file could not be downloaded. Please try again.",
            }),
      );
    } finally {
      if (downloadControllerRef.current === controller) {
        downloadControllerRef.current = null;
      }
    }
  }

  const resolvedLabel = status === "downloading"
    ? downloadingLabel ?? t("reader.downloadingOriginal", { defaultValue: "Downloading original file…" })
    : label ?? t("reader.downloadOriginal", { defaultValue: "Download original file" });
  // The History-row form takes exactly HistoryActionButton's classes, so it
  // sizes and collapses like every other History action rather than like the
  // reader toolbar's 44px download button.
  const triggerClassName = compactLabel
    ? "text-button compact-button history-action"
    : "icon-button text-button";
  const triggerContent = (
    <>
      <Download
        aria-hidden="true"
        className={compactLabel ? "history-action-icon" : undefined}
        size={16}
      />
      <span className={compactLabel ? "history-action-label" : undefined}>
        {compactLabel && status !== "downloading" ? compactLabel : resolvedLabel}
      </span>
    </>
  );

  return (
    <div className="library-reader-download-action">
      {protectedOriginalUrl ? (
        <button
          aria-busy={status === "downloading"}
          aria-label={resolvedLabel}
          className={triggerClassName}
          disabled={status === "downloading"}
          onClick={() => void downloadOriginal()}
          title={compactLabel ? resolvedLabel : undefined}
          type="button"
        >
          {triggerContent}
        </button>
      ) : (
        <a
          aria-label={resolvedLabel}
          className={triggerClassName}
          download
          href={originalUrl}
          onClick={(event) => {
            if (!confirmOriginalDownload()) event.preventDefault();
          }}
          rel="noreferrer"
          title={compactLabel ? resolvedLabel : undefined}
        >
          {triggerContent}
        </a>
      )}
      {error ? (
        <span className="library-reader-download-error" role="alert">
          {error}
        </span>
      ) : null}
    </div>
  );
}

function libraryUploadRetryDelaySeconds(entry: UploadEntry, now: number) {
  if (!entry.retryAvailableAt) return 0;
  const remaining = Math.max(
    0,
    Math.ceil((entry.retryAvailableAt - now) / 1_000),
  );
  return entry.retryAfterSeconds === null || entry.retryAfterSeconds === undefined
    ? remaining
    : Math.min(entry.retryAfterSeconds, remaining);
}

function libraryUploadRetryMetadata(exc: unknown) {
  if (exc instanceof LibraryUploadApiError) {
    return {
      retryable: exc.retryable,
      retryAfterSeconds: exc.retryAfterSeconds,
      retryAvailableAt: exc.retryAfterSeconds === null
        ? null
        : Date.now() + exc.retryAfterSeconds * 1_000,
    };
  }
  return {
    retryable: exc instanceof TypeError,
    retryAfterSeconds: null,
    retryAvailableAt: null,
  };
}

// Doc §3-D: History rows show metadata only -- no whole-row "preview this
// version" click, and no History-driven version selection anywhere in the
// reader. A row is a plain container (never itself interactive) so it can
// hold its own independent download button without nesting one interactive
// control inside another. Library has no version diff, so unlike Context and
// Agent a row offers no Changes action; the lane graph and card are the same.
function LibraryHistory({ detail }: { detail: LibraryItemDetail }) {
  const { t } = useTranslation("library");
  const historyGraph = useMemo(
    () =>
      buildHistoryGraph(libraryHistoryNodes(detail.versions), {
        headCandidateIds: [detail.current_version?.id],
        complete: true,
      }),
    [detail.current_version?.id, detail.versions],
  );
  if (detail.versions.length === 0) {
    return (
      <div className="wiki-empty">
        {translate("context:inspector.noVersionHistory", "No history yet.")}
      </div>
    );
  }
  return (
    <HistoryGraphList
      accent="library"
      graph={historyGraph}
      renderCard={(row) => {
        const version = row.entry;
        return (
          <HistoryCard
            actions={
              version.original_download_available && version.original_url ? (
                <LibraryOriginalDownloadAction
                  compactLabel={t("reader.history.downloadShort", {
                    defaultValue: "Download",
                  })}
                  detail={detail}
                  downloadingLabel={t("reader.history.downloadingVersion", {
                    defaultValue: "Downloading this version…",
                  })}
                  label={t("reader.history.downloadVersion", {
                    defaultValue: "Download this version",
                  })}
                  originalUrl={version.original_url}
                />
              ) : (
                <span className="history-card-unavailable">
                  {t("reader.history.sourceUnavailable", {
                    defaultValue: "The original file is no longer retained.",
                  })}
                </span>
              )
            }
            author={
              <span className="history-card-meta">
                <span title={version.content_hash}>
                  {version.content_hash.slice(0, 12)}
                </span>
                <time
                  dateTime={version.created_at}
                  title={formatVersionTimestamp(version.created_at, "long")}
                >
                  {formatVersionTimestamp(version.created_at)}
                </time>
              </span>
            }
            description={libraryVersionHistorySummary(version, t)}
            row={row}
            status={
              <StatusPill
                status={version.processing_status}
                tone={libraryStatusTone(version.processing_status)}
                label={domainLabel(
                  "library",
                  "processingStatus",
                  version.processing_status,
                )}
                compact
              />
            }
          />
        );
      }}
      rowView={(row) => ({
        ariaCurrent:
          detail.current_version?.id === row.node.id ? "page" : undefined,
        tone: row.entry.processing_status === "ready" ? "published" : "draft",
      })}
    />
  );
}

function libraryVersionHistorySummary(
  version: LibraryItemDetail["versions"][number],
  t: TFunction,
) {
  const reason = version.conversion?.reason;
  if (reason === "document_conversion_failed" || version.processing_status === "failed") {
    return t("reader.history.conversionFailed");
  }
  if (reason === "document_conversion_timed_out" || version.processing_status === "timed_out") {
    return t("reader.history.conversionTimedOut");
  }
  if (
    reason === "document_conversion_unavailable" ||
    version.processing_status === "stored_unconverted"
  ) {
    return t("reader.history.originalStored");
  }
  if (["pending", "queued", "converting", "projecting"].includes(
    version.processing_status,
  )) {
    return t("reader.history.conversionInProgress");
  }
  if (version.processing_status === "ready_partial") {
    return t("reader.history.conversionReadyPartial");
  }
  if (
    version.processing_status === "ready" ||
    version.processing_status === "completed"
  ) {
    return t("reader.history.conversionReady");
  }
  return t("reader.history.sourceVersion");
}

function LibraryInspector({ detail }: { detail: LibraryItemDetail | null }) {
  const { t } = useTranslation("library");
  if (!detail) {
    return (
      <div className="inspector-empty">
        <h2>{t("inspector.emptyTitle")}</h2>
        <p>{t("inspector.emptyBody")}</p>
      </div>
    );
  }
  const artifacts = readyLibraryArtifacts(detail);

  return (
    <div className="inspector-stack">
      <section className="inspector-section">
        <header>
          <span>{t("inspector.trust")}</span>
        </header>
        <div className="trust-anchor">
          <span className={`trust-badge trust-${detail.trust_level}`}>
            {domainLabel("library", "trustLevel", detail.trust_level)}
          </span>
          <div>
            <strong>{libraryItemDisplayTitle(detail)}</strong>
            <p>{domainLabel("library", "lifecycleStatus", detail.lifecycle_status)}</p>
          </div>
        </div>
      </section>
      <section className="inspector-section">
        <header>
          <span>{t("inspector.versions")}</span>
          <span>{detail.versions.length}</span>
        </header>
        <dl>
          <div className="version-row">
            <dt>{t("inspector.current")}</dt>
            <dd>
              {detail.current_version
                ? `v${detail.current_version.version_no}`
                : t("inspector.none")}
            </dd>
          </div>
          <div className="version-row">
            <dt>{t("inspector.status")}</dt>
            <dd>
              {domainLabel(
                "library",
                "processingStatus",
                detail.current_version?.processing_status ??
                  detail.lifecycle_status,
              )}
            </dd>
          </div>
          <div className="version-row">
            <dt>{t("inspector.updated")}</dt>
            <dd>{formatVersionTimestamp(detail.updated_at)}</dd>
          </div>
        </dl>
      </section>
      <section className="inspector-section">
        <header>
          <span>{t("inspector.artifacts")}</span>
          <span>{artifacts.length}</span>
        </header>
        <div className="artifact-list">
          {artifacts.length === 0 ? (
            <div className="wiki-empty">{t("inspector.noArtifacts")}</div>
          ) : (
            artifacts.map((artifact) => (
              <div className="artifact-row" key={artifact.id}>
                <FileArchive size={16} aria-hidden="true" />
                <div>
                  <strong>{domainLabel("library", "artifactType", artifact.artifact_type)}</strong>
                  <p>
                    {artifact.extraction_method
                      ? domainLabel(
                          "library",
                          "extractionMethod",
                          artifact.extraction_method,
                        )
                      : formatVersionTimestamp(artifact.created_at)}
                  </p>
                </div>
                <FileText size={15} aria-hidden="true" />
              </div>
            ))
          )}
        </div>
      </section>
      <ArtifactChatsSection
        resourceId={detail.id}
        resourceKind="library_item"
      />
    </div>
  );
}

function readyLibraryArtifacts(detail: LibraryItemDetail) {
  const readyVersion = readyLibraryVersion(detail);
  if (!readyVersion) return [];
  return detail.artifacts.filter(
    (artifact) => artifact.library_item_version_id === readyVersion.id,
  );
}

function editableLibraryMarkdownVersionId(detail: LibraryItemDetail | null) {
  if (!detail) return null;
  const version = readyLibraryVersion(detail);
  if (!version?.selected_conversion_attempt_id) return null;
  const hasCanonicalMarkdown = readyLibraryArtifacts(detail).some(
    (artifact) =>
      artifact.role === "markdown" &&
      artifact.media_type === "text/markdown" &&
      artifact.is_complete !== false &&
      artifact.index_text !== null &&
      artifact.index_text !== undefined,
  );
  return hasCanonicalMarkdown ? version.id : null;
}

function readyLibraryVersion(detail: LibraryItemDetail) {
  if (detail.current_ready_version) return detail.current_ready_version;
  if (detail.current_ready_version_id !== undefined) {
    return detail.current_ready_version_id
      ? detail.versions.find(
          (version) => version.id === detail.current_ready_version_id,
        ) ?? null
      : null;
  }
  return detail.current_version;
}

/**
 * P4.4: the download action must target the exact version the Preview pane
 * is displaying -- never a separately-guessed candidate (a stale
 * `readyLibraryVersion`, the item-level `original_url`, or the raw
 * connector `uri`) that could silently point at a different version than
 * what's on screen. §3-D: that's always the latest version now -- History's
 * past-version preview and its `selectedVersionId` are gone (a version's
 * *own* download button lives on its History row instead, gated on the
 * server-authoritative `original_download_available`, not this function).
 */
function libraryOriginalUrl(detail: LibraryItemDetail) {
  const versionId = previewVersionId(detail);
  if (!versionId) {
    return null;
  }
  const version =
    detail.current_version?.id === versionId
      ? detail.current_version
      : (detail.versions.find((candidate) => candidate.id === versionId) ??
        null);
  const originalUrl = version?.original_url;
  return originalUrl && isBrowserReadableSourceUrl(originalUrl)
    ? originalUrl
    : null;
}

function libraryProcessingStatus(
  item: LibraryItemSummary | LibraryItemDetail,
) {
  if ("current_version" in item) {
    const detailStatus = item.current_version?.processing_status;
    if (detailStatus) return detailStatus;
  }
  if (item.processing_status) return item.processing_status;
  if (typeof item.processing === "string") return item.processing;
  if (item.processing && typeof item.processing.status === "string") {
    return item.processing.status;
  }
  return null;
}

function isPollingStatus(status: string | null) {
  return status === "queued" || status === "converting" || status === "projecting";
}

function libraryStatusTone(status: string) {
  if (status === "ready" || status === "succeeded") return "ok";
  if (
    status === "queued" ||
    status === "uploading" ||
    status === "converting" ||
    status === "projecting" ||
    status === "ready_partial"
  ) {
    return "warn";
  }
  if (status === "failed" || status === "timed_out") return "danger";
  if (status === "cancelled") return "muted";
  return "info";
}

function findLibraryFormatCapability(
  item: Pick<LibraryItemDetail, "format_hint" | "uri">,
  capabilities: LibraryCapabilities,
) {
  const byId = capabilities.formats.find(
    (format) => format.format_id.toLowerCase() === item.format_hint.toLowerCase(),
  );
  if (byId) return byId;
  return matchingLibraryFormat(
    { name: item.uri, type: item.format_hint },
    capabilities,
  );
}

function validateLibraryUploadFile(
  file: File,
  capabilities: LibraryCapabilities,
  t: TFunction,
) {
  const format = matchingLibraryFormat(file, capabilities);
  if (!format) {
    return t("upload.errors.unsupportedFormat", {
      defaultValue: "This file format is not enabled for this workspace.",
    });
  }
  if (Number.isFinite(format.max_bytes) && file.size > format.max_bytes) {
    return t("upload.errors.tooLarge", {
      maxSize: formatBytes(format.max_bytes),
      defaultValue: "This file exceeds the {{maxSize}} limit for its format.",
    });
  }
  return null;
}

function formatBytes(bytes: number) {
  if (bytes < 1_000_000) return `${Math.max(1, Math.round(bytes / 1_000))} KB`;
  return `${Math.max(1, Math.round(bytes / 1_000_000))} MB`;
}

function libraryDetailAtArtifactVersion(
  detail: LibraryItemDetail,
  version: LibraryItemVersionPayload,
  artifact: LibraryArtifactPayload | null,
): LibraryItemDetail {
  return {
    ...detail,
    current_version: version,
    current_version_id: version.id,
    current_ready_version: null,
    current_ready_version_id: null,
    current_preview_version_id: version.id,
    versions: [...detail.versions.filter((item) => item.id !== version.id), version],
    artifacts: artifact
      ? [...detail.artifacts.filter((item) => item.id !== artifact.id), artifact]
      : detail.artifacts,
  };
}
