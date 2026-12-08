import { useCallback, useRef, useState } from "react";

import {
  listContextChanges,
  listContextPages,
  readContextPage,
  type ContextChangeHistory,
  type ContextPageDetail,
  type ContextPageSummary,
  type VersionEntry,
} from "../../shared/api/context";
import { listLibraryTombstones, type LibraryItemTombstone } from "../../shared/api/library";
import { TREE_VERSION_PARAM } from "../../shared/components/treeRouteState";
import { validateSectionEntity } from "../../shared/components/treeScreenRoute";
import { readListWindow } from "../../shared/components/useTreeScreenResources";
import { useTreeSection, type TreeSectionInput } from "../../shared/components/useTreeSection";
import { readContextPublishNotice } from "../../shared/lib/contextPublishNavigation";
import { contextPageHref, withWorkspaceQuery, workspacePath, workspaceTargetHref } from "../../shared/lib/workspaceRoutes";

export const CONTEXT_FOLDER_CHILD_PAGE_PARAM = "childrenPage";
export const CONTEXT_CHILD_TAB_PAGE_PARAM = "page";
export const EMPTY_BASELINE_COMPARE_PARAM = "empty";

type ContextExtras = { tombstones: LibraryItemTombstone[] };
type ContextSectionInput = TreeSectionInput<
  ContextPageSummary, ContextPageDetail, ContextPageDetail, ContextChangeHistory, ContextExtras
>;

export type ContextDraftFilter = "all" | "with" | "without";

export function contextVersionSearch(search: URLSearchParams, versionId: string | null) {
  const params = new URLSearchParams(search);
  if (versionId === null) params.delete(TREE_VERSION_PARAM);
  else params.set(TREE_VERSION_PARAM, versionId);
  params.delete("tab");
  params.delete("compareFrom");
  params.delete("compareTo");
  return params;
}

function selectionSearch(search: URLSearchParams) {
  const params = new URLSearchParams(search);
  params.delete("tab");
  params.delete(CONTEXT_FOLDER_CHILD_PAGE_PARAM);
  params.delete(CONTEXT_CHILD_TAB_PAGE_PARAM);
  return params;
}

function pageDetail(page: ContextPageDetail) {
  return { targetId: page.id, versionId: page.version_info?.version_id, detail: page, view: page };
}

export function useContextScreenResources({
  draftFilter, ...input
}: Omit<ContextSectionInput, "adapter" | "readArrivalNotice"> & {
  draftFilter: ContextDraftFilter;
}) {
  const { workspaceId } = input;
  const pageId = input.route.kind === "page" ? input.route.id : null;
  const historyKey = JSON.stringify([workspaceId, input.actorId, input.role, pageId]);
  const appendRequest = useRef<{ key: string; targets: readonly string[] } | null>(null);
  const [appendErrorKey, setAppendErrorKey] = useState<string | null>(null);
  const compareTargets = [input.search.get("compareFrom"), input.search.get("compareTo")]
    .filter((id): id is string => Boolean(id) && id !== EMPTY_BASELINE_COMPARE_PARAM);
  const section = useTreeSection<ContextPageSummary, ContextPageDetail, ContextPageDetail, ContextChangeHistory, ContextExtras>({
    ...input,
    readArrivalNotice: readContextPublishNotice,
    adapter: {
      section: "context",
      destinations: {
        home: (search) => withWorkspaceQuery(workspacePath(workspaceId, "context"), selectionSearch(search)),
        folder: (id, search) => withWorkspaceQuery(workspaceTargetHref(workspaceId, "context", id, "folder"), selectionSearch(search)),
        target: (id, search) => withWorkspaceQuery(contextPageHref(workspaceId, id), selectionSearch(search)),
      },
      list: {
        filterKey: draftFilter,
        pageSize: 10,
        rowId: (row) => row.id,
        async load(id, cursor, limit) {
          const hasDraft = draftFilter === "all" ? undefined : draftFilter === "with";
          const result = await listContextPages(id, { has_draft: hasDraft, limit, cursor });
          return { rows: result.data, nextCursor: result.next_cursor, hasMore: result.has_more, total: result.total };
        },
      },
      async readPrimary({ workspaceId }, id) {
        return pageDetail(await readContextPage(workspaceId, id));
      },
      async readSelected({ workspaceId }, route) {
        if (route.kind !== "page" || !route.versionId) return null;
        const page = await readContextPage(workspaceId, route.id, route.versionId);
        validateSectionEntity(page, workspaceId, route.id);
        if (page.version_info?.version_id !== route.versionId) {
          throw new Error("The response does not match the selected version");
        }
        return pageDetail(page);
      },
      async readHistory(id, targetId, { previous, isCurrent, append }) {
        const request = appendRequest.current;
        if (append && request?.key === historyKey && previous?.next_cursor) {
          try {
            return await readHistoryWindow(id, targetId, 0, request.targets, isCurrent, previous);
          } catch (error) {
            if (isCurrent()) setAppendErrorKey(historyKey);
            throw error;
          }
        }
        appendRequest.current = null;
        setAppendErrorKey(null);
        return readHistoryWindow(id, targetId, previous?.versions.length ?? 0, previous ? compareTargets : [], isCurrent);
      },
      extraReads: {
        tombstones: { key: "tombstones", load: () => listLibraryTombstones(workspaceId) },
      },
    },
  });
  const { read, records: { history } } = section;
  const loaded = history.value;
  const loadOlder = useCallback(async (targets: readonly string[] = []) => {
    if (!loaded?.next_cursor || history.status === "pending" || appendRequest.current ||
      (targets.length > 0 && !hasMissingVersions(loaded.versions, targets))) return;
    const request = { key: historyKey, targets };
    appendRequest.current = request;
    setAppendErrorKey(null);
    await read(["history"], { append: "history" });
    if (appendRequest.current === request) appendRequest.current = null;
  }, [history.status, historyKey, loaded, read, setAppendErrorKey]);
  return {
    ...section,
    history: { loaded, loadOlder, loadingOlder: history.status === "pending", olderFailed: appendErrorKey === historyKey },
  };
}

export function mergeByKey<T>(current: readonly T[], next: readonly T[], keyFor: (entry: T) => string) {
  const seen = new Set(current.map(keyFor));
  return [
    ...current,
    ...next.filter((entry) => {
      const key = keyFor(entry);
      if (seen.has(key)) {
        return false;
      }
      seen.add(key);
      return true;
    }),
  ];
}

function hasMissingVersions(versions: readonly VersionEntry[], targets: readonly string[]) {
  return targets.some((id) => !versions.some((entry) => entry.version_id === id));
}

async function readHistoryWindow(
  workspaceId: string,
  pageId: string,
  depth: number,
  targets: readonly string[],
  isCurrent: () => boolean,
  previous?: ContextChangeHistory,
) {
  const existingVersions = previous?.versions ?? [];
  const missingTargets = targets.filter((id) => hasMissingVersions(existingVersions, [id]));
  let changesets = previous?.changesets ?? [];
  let decisions = previous?.review_decisions ?? [];
  let diffs = previous?.diffs ?? null;
  // History groups its metadata by server pages, so use the server's page
  // size and keep the cursor after the last complete page.
  const window = await readListWindow(async (cursor) => {
    const page = await listContextChanges(workspaceId, pageId, { cursor });
    changesets = mergeByKey(changesets, page.changesets, (entry) => entry.change_set_id);
    decisions = mergeByKey(decisions, page.review_decisions, (entry) => entry.decision_id);
    diffs ??= page.diffs;
    return { rows: page.versions, nextCursor: page.next_cursor, hasMore: Boolean(page.next_cursor), total: null };
  }, {
    depth,
    rowId: (entry) => entry.version_id,
    isCurrent,
    cursor: previous?.next_cursor ?? undefined,
    needsMore: (rows) => hasMissingVersions(rows, missingTargets),
  });
  return {
    versions: mergeByKey(existingVersions, window.rows, (entry) => entry.version_id),
    changesets,
    review_decisions: decisions,
    diffs,
    next_cursor: window.nextCursor,
  };
}
