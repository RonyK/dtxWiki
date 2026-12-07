import { ShieldAlert } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { NotFoundScreen } from "../../features/errors/NotFoundScreen";
import { apiErrorMessage } from "../api/client";
import { RouteLoading } from "./RouteLoading";
import { StatusBanner } from "./StatusBanner";
import { DeleteTreeNodeDialog, MoveTreeNodeDialog, RenameTreeNodeDialog } from "./TreeNodeActionDialogs";
import { TreeRail, type TreeRailStatus } from "./TreeRail";
import type { TreeSectionController } from "./useTreeSection";

type SectionUI = TreeSectionController<unknown, { id: string }, unknown, unknown, object>;
type RailProps = ComponentProps<typeof TreeRail>;

export function TreeSectionRail({
  rail, treeRefreshError, onDropNode = rail.onDropNode, creation, ...props
}: Pick<RailProps, "title" | "emptyLabel" | "onClose" | "onExpandWidth" | "expandWidthLabel" |
  "expandWidthAtMax" | "creation" | "uploadAction" | "headerSlot" | "onDropNode"> & {
  rail: SectionUI["rail"];
  treeRefreshError: string;
}) {
  const { t } = useTranslation("tree");
  const { section, tree, retryTree, error, canEdit, ...railProps } = rail;
  const treeStatus: TreeRailStatus | undefined = tree.status === "error"
    ? {
        kind: "error",
        message: rail.refreshRun || tree.value ? treeRefreshError : t("loadFailed"),
        onRetry: retryTree,
        retained: tree.value !== null,
      }
    : !tree.value ? { kind: "loading" } : undefined;
  return (
    <>
      {error ? <StatusBanner tone="warning">{error}</StatusBanner> : null}
      <TreeRail
        {...railProps}
        {...props}
        accent={section}
        creation={canEdit ? creation : undefined}
        hideSystemRootNodes
        onDropNode={canEdit ? onDropNode : undefined}
        treeStatus={treeStatus}
      />
    </>
  );
}

export function TreeSectionDialogs({ dialogs }: { dialogs: SectionUI["dialogs"] }) {
  const { dialog, closeDialog, treeEdits, deleteNode, moveTargets } = dialogs;
  if (!dialog) return null;
  const { node } = dialog;
  switch (dialog.kind) {
    case "rename":
      return <RenameTreeNodeDialog node={node} onClose={closeDialog}
        onSubmit={(name) => treeEdits.rename(node, name).then(closeDialog)} />;
    case "move":
      return <MoveTreeNodeDialog node={node} onClose={closeDialog} targets={moveTargets}
        onSubmit={(parent, reason) => treeEdits.moveToParent(node, parent, reason).then(closeDialog)} />;
    case "delete":
      return <DeleteTreeNodeDialog node={node} onClose={closeDialog}
        onSubmit={() => deleteNode(node).then(closeDialog)} />;
  }
}

export function TreeSectionRetry({ message, onRetry, children }: {
  message: string;
  onRetry(): void;
  children?: ReactNode;
}) {
  const { t } = useTranslation("shell");
  return (
    <StatusBanner tone="warning" action={
      <button className="icon-button text-button" type="button" onClick={onRetry}>
        {t("actions.retry")}
      </button>
    }>
      {message}
      {children}
    </StatusBanner>
  );
}

export function TreeSectionRouteContent({ route, messages, children }: {
  route: SectionUI["routeContent"];
  messages: {
    loadError: string;
    loadingTarget: string;
    restricted?: string;
    unavailable: string;
    selectionUnavailable: string;
  };
  children?: ReactNode;
}) {
  const { t } = useTranslation("tree");
  const { record, isFolder, notFound, unavailableArrival, defaultTargetHref, retry } = route;
  if (notFound) return <NotFoundScreen />;
  const resolution = record?.value?.kind;
  return (
    <>
      {unavailableArrival ? <StatusBanner tone="info">{messages.unavailable}</StatusBanner> : null}
      {record?.status === "error" ? (
        <TreeSectionRetry message={apiErrorMessage(record.error, messages.loadError)} onRetry={retry}>
          {defaultTargetHref ? <> <Link to={defaultTargetHref}>{t("defaultReader")}</Link></> : null}
        </TreeSectionRetry>
      ) : null}
      {resolution === "restricted" ? (
        <section className="feature-section detail-section">
          <div className="empty-state">
            <ShieldAlert size={18} aria-hidden="true" />
            <p>{messages.restricted ?? t("restricted")}</p>
          </div>
        </section>
      ) : resolution === "selectionUnavailable" && record?.status !== "error" ? (
        <TreeSectionRetry message={messages.selectionUnavailable} onRetry={retry}>
          {defaultTargetHref ? <> <Link to={defaultTargetHref}>{t("defaultReader")}</Link></> : null}
        </TreeSectionRetry>
      ) : !record || resolution === "folder" || resolution === "ready" ? children
        : !resolution && record.status === "pending" ? (
          <RouteLoading label={isFolder ? t("loading") : messages.loadingTarget} />
        ) : null}
    </>
  );
}
