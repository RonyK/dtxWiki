import {
  listAgentCategories,
  listAgentChanges,
  listAgentPages,
  readAgentPage,
  type AgentCategoryEntry,
  type AgentChangeHistory,
  type AgentPageDetail,
  type AgentPageSummary,
} from "../../shared/api/agent";
import { ApiError } from "../../shared/api/client";
import { entityRouteKey, validateSectionEntity } from "../../shared/components/treeScreenRoute";
import { useTreeSection, type TreeSectionInput } from "../../shared/components/useTreeSection";
import { withWorkspaceQuery, workspacePath, workspaceTargetHref } from "../../shared/lib/workspaceRoutes";

type AgentExtras = {
  categories: AgentCategoryEntry[];
  editDraft: AgentPageDetail;
};

type AgentSectionInput = TreeSectionInput<
  AgentPageSummary, AgentPageDetail, AgentPageDetail, AgentChangeHistory, AgentExtras
>;

function needsDraft(page: AgentPageDetail | undefined) {
  return Boolean(page?.latest_draft_version_id && page.version_info?.version_id !== page.latest_draft_version_id);
}

function pageDetail(page: AgentPageDetail) {
  return { targetId: page.id, detail: page, view: page };
}

export function agentActivationValue(page: AgentPageDetail) {
  return {
    slot: "detail" as const,
    key: entityRouteKey({ kind: "page", id: page.id, versionId: null }),
    value: { kind: "ready" as const, value: pageDetail(page) },
  };
}

export function useAgentScreenResources({
  editPageId, projectNodes, ...input
}: Omit<AgentSectionInput, "adapter"> & {
  editPageId: string | null;
  projectNodes: AgentSectionInput["adapter"]["projectNodes"];
}) {
  const { workspaceId } = input;
  const section = useTreeSection<AgentPageSummary, AgentPageDetail, AgentPageDetail, AgentChangeHistory, AgentExtras>({
    ...input,
    adapter: {
      section: "agent",
      projectNodes,
      destinations: {
        home: (search) => withWorkspaceQuery(workspacePath(workspaceId, "agent"), search),
        folder: (id, search) => withWorkspaceQuery(workspaceTargetHref(workspaceId, "agent", id, "folder"), search),
        target: (id, search) => withWorkspaceQuery(workspaceTargetHref(workspaceId, "agent", id, "page"), search),
      },
      list: {
        filterKey: "pages",
        pageSize: 50,
        rowId: (row) => row.id,
        async load(id, cursor, limit) {
          const result = await listAgentPages(id, { limit, cursor });
          return { rows: result.data, nextCursor: result.next_cursor, hasMore: result.has_more, total: result.total };
        },
      },
      async readPrimary({ workspaceId, isCurrent }, id) {
        const active = await readAgentPage(workspaceId, id, "active");
        validateSectionEntity(active, workspaceId, id);
        if (!active.version_info && active.latest_draft_version_id && isCurrent()) {
          try {
            return pageDetail(await readAgentPage(workspaceId, id, "draft"));
          } catch (error) {
            // The primary read succeeded. The draft can disappear between reads.
            if (!(error instanceof ApiError && error.status === 404)) throw error;
          }
        }
        return pageDetail(active);
      },
      async readSelected({ workspaceId, needHistory }, route) {
        if (route.kind !== "page" || !route.versionId) return null;
        const history = await needHistory();
        const version = history.versions.find((item) => item.version_id === route.versionId);
        if (!version) return null;
        const page = await readAgentPage(workspaceId, route.id, String(version.version_no));
        validateSectionEntity(page, workspaceId, route.id);
        return page.version_info?.version_id === route.versionId ? pageDetail(page) : null;
      },
      readHistory: listAgentChanges,
      extraReads: {
        categories: { key: "categories", load: () => listAgentCategories(workspaceId) },
        editDraft: {
          key: editPageId,
          target: editPageId,
          enabled: (value) => {
            const detail = value("detail");
            return detail?.kind === "ready" && needsDraft(detail.value.detail);
          },
          async load() {
            if (!editPageId) throw new Error("No Agent draft to read");
            const page = await readAgentPage(workspaceId, editPageId, "draft");
            validateSectionEntity(page, workspaceId, editPageId);
            return page;
          },
        },
      },
    },
  });
  return { ...section, editNeedsDraftDetail: Boolean(editPageId && needsDraft(section.target?.detail)) };
}
