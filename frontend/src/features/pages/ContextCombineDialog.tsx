import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../../shared/api/client";
import {
  ContextMergePreviewChanged,
  mergePreviewMatches,
  previewPageMerge,
  readPageCombineDiff,
  type ContextCombineDiff,
  type ContextMergeChoiceValue,
  type ContextMergeMetadataInput,
  type ContextMergePreview,
} from "../../shared/api/pages";
import { Dialog } from "../../shared/components/Dialog";
import { StatusBanner } from "../../shared/components/StatusBanner";
import { ContextCombineSummary } from "./ContextCombineSummary";
import { formatContextMergeReferenceLimit } from "./contextMergeReferenceLimit";

export type CombineSelection = {
  onConflict: ContextMergeChoiceValue;
  bodyMd?: string;
  pageMetadata?: ContextMergeMetadataInput;
};

type DiffPage = { diff: ContextCombineDiff; cursor: string | null; previous: Array<string | null> };

export function ContextCombineDialog({
  preview, selection, workspaceId, pageId, busy, onCancel, onConfirm, onResolve, onChanged,
}: {
  preview: ContextMergePreview;
  selection?: CombineSelection;
  workspaceId: string;
  pageId: string;
  busy: boolean;
  onCancel: () => void;
  onConfirm: (preview: ContextMergePreview, selection?: CombineSelection) => void;
  onResolve: (preview: ContextMergePreview) => void;
  onChanged: (error: unknown) => void;
}) {
  const { t } = useTranslation("context");
  const { t: tShell } = useTranslation("shell");
  const titleId = useId();
  const [chosen, setChosen] = useState({ preview, selection });
  const [page, setPage] = useState<DiffPage | null>(() => preview.combine_diff
    ? { diff: preview.combine_diff, cursor: null, previous: [] } : null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const requestRef = useRef<AbortController | null>(null);
  const selectingPreset = preview.kind === "conflict" && (selection == null || preview.reference_limit != null);

  useEffect(() => () => {
    requestRef.current?.abort();
    requestRef.current = null;
  }, []);

  async function load(run: (signal: AbortSignal, isCurrent: () => boolean) => Promise<void>) {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;
    const isCurrent = () => requestRef.current === controller && !controller.signal.aborted;
    setLoadError(false);
    setLoading(true);
    try {
      await run(controller.signal, isCurrent);
    } catch (error) {
      if (!isCurrent()) return;
      if (error instanceof ContextMergePreviewChanged || (error instanceof ApiError && error.status === 409)) {
        onChanged(error);
      } else {
        setLoadError(true);
      }
    } finally {
      if (isCurrent()) {
        requestRef.current = null;
        setLoading(false);
      }
    }
  }

  function choose(onConflict: ContextMergeChoiceValue) {
    void load(async (signal, isCurrent) => {
      const choice = { onConflict };
      const next = await previewPageMerge(workspaceId, pageId, preview.version_id, {
        forBringIn: true,
        commitVersionId: preview.bring_in?.target_version_id,
        combineDiff: { confirmation_hash: preview.bring_in?.confirmation_hash },
        ...choice,
        signal,
      });
      if (!mergePreviewMatches(preview, next) || (!next.combine_diff?.result_hash && !next.reference_limit)) {
        throw new ContextMergePreviewChanged();
      }
      if (!isCurrent()) return;
      setChosen({ preview: next, selection: choice });
      setPage(next.combine_diff?.result_hash ? { diff: next.combine_diff, cursor: null, previous: [] } : null);
    });
  }

  function resolveIndividually() {
    void load(async (signal, isCurrent) => {
      const next = await previewPageMerge(workspaceId, pageId, preview.version_id, {
        forBringIn: true,
        commitVersionId: preview.bring_in?.target_version_id,
        signal,
      });
      if (!mergePreviewMatches(preview, next) || !next.keep_both || !next.latest) throw new ContextMergePreviewChanged();
      if (isCurrent()) onResolve(next);
    });
  }

  function navigate(cursor: string | null, previous: DiffPage["previous"]) {
    void load(async (signal, isCurrent) => {
      const diff = await readPageCombineDiff(workspaceId, pageId, chosen.preview, { cursor, ...chosen.selection, signal });
      if (isCurrent()) setPage({ diff, cursor, previous });
    });
  }

  const diff = page?.diff;
  const referenceLimit = chosen.preview.reference_limit;
  const ready = Boolean(diff?.result_hash && chosen.preview.bring_in?.confirmation_hash
    && !referenceLimit && (!selectingPreset || chosen.selection));
  return (
    <Dialog
      className="context-combine-dialog"
      dismissible={!busy}
      labelledBy={titleId}
      onClose={onCancel}
      title={t("merge.combineTitle")}
      footer={(
        <div className="dialog-actions">
          <button className="icon-button text-button" type="button" disabled={busy} onClick={onCancel}>{tShell("actions.cancel")}</button>
          <button className="icon-button primary" type="button" disabled={busy || loading || !ready}
            onClick={() => { if (!requestRef.current && ready) onConfirm(chosen.preview, chosen.selection); }}>
            {t(busy ? "merge.confirming.combine" : "merge.confirm.combine")}
          </button>
        </div>
      )}
    >
      <ContextCombineSummary preview={preview} />
      {selectingPreset ? (
        <>
          <p>{t("merge.combineSummaryConflict")}</p>
          <div className="context-combine-controls" aria-label={t("merge.combineMethodLabel")} role="group">
            <button aria-pressed={chosen.selection?.onConflict === "keep_both"} className="icon-button text-button"
              disabled={busy} onClick={() => choose("keep_both")} type="button">{t("merge.keepCombined")}</button>
            <button aria-pressed={chosen.selection?.onConflict === "latest"} className="icon-button text-button"
              disabled={busy} onClick={() => choose("latest")} type="button">{t("merge.latest")}</button>
            <button className="icon-button text-button" disabled={busy} onClick={resolveIndividually} type="button">
              {t("merge.combineResolveIndividually")}
            </button>
          </div>
        </>
      ) : null}
      {referenceLimit ? <StatusBanner tone="warning">{formatContextMergeReferenceLimit(t, referenceLimit)}</StatusBanner> : null}
      {loadError ? <StatusBanner tone="warning">{t("merge.combineDiffLoadError")}</StatusBanner> : null}
      {loading ? <p role="status">{t("merge.combineDiffLoading")}</p> : null}
      {page && diff && ready ? (
        <>
          <CombineDiffView key={`${diff.result_hash}:${page.cursor ?? ""}`} diff={diff} />
          {page.previous.length || diff.next_cursor ? (
            <nav className="context-combine-controls" aria-label={t("merge.combineDiffLabel")}>
              <button className="icon-button text-button" disabled={busy || loading || !page.previous.length} type="button"
                onClick={() => navigate(page.previous.at(-1) ?? null, page.previous.slice(0, -1))}>{t("merge.previous")}</button>
              <span aria-live="polite">{t("merge.combineDiffPage", { page: page.previous.length + 1 })}</span>
              <button className="icon-button text-button" disabled={busy || loading || !diff.next_cursor} type="button"
                onClick={() => { if (diff.next_cursor) navigate(diff.next_cursor, [...page.previous, page.cursor]); }}>{t("merge.next")}</button>
            </nav>
          ) : null}
        </>
      ) : null}
    </Dialog>
  );
}

function CombineDiffView({ diff }: { diff: ContextCombineDiff }) {
  const { t } = useTranslation("context");
  const fields: Record<string, string> = {
    title: t("merge.combineMetadata.title"),
    page_type: t("merge.combineMetadata.pageType"),
    tags: t("merge.combineMetadata.tags"),
    aliases: t("merge.combineMetadata.aliases"),
    placement: t("merge.combineMetadata.placement"),
    placement_parent_node_id: t("merge.combineMetadata.placement"),
  };

  return (
    <section className="context-combine-diff" aria-label={t("merge.combineDiffLabel")}>
      <h3>{t("merge.combineDiffLabel")}</h3>
      {diff.metadata_changes.length ? (
        <p>{t("merge.combineMetadataChanges", {
          fields: diff.metadata_changes.map((key) => fields[key] ?? key).join(", "),
        })}</p>
      ) : null}
      {diff.references_changed ? <p>{t("merge.combineReferencesChanged")}</p> : null}
      {!diff.body_changed ? <p>{t("merge.combineBodyUnchanged")}</p> : null}
      {diff.granularity === "range" ? <p>{t("merge.combineDiffRange")}</p> : null}
      {diff.lines.length ? (
        <div className="context-combine-diff-scroll" role="region" aria-label={t("merge.combineDiffLines")}
          tabIndex={0 /* eslint-disable-line jsx-a11y/no-noninteractive-tabindex -- Keyboard access to scrollable source text. */}>
          <ul className="context-combine-lines">
            {diff.lines.map(({ side, line, column, text }) => (
              <li className={diff.granularity === "range" ? undefined : side === "before" ? "diff-viewer-cell-del" : "diff-viewer-cell-add"}
                key={`${side}:${line}:${column}`}>
                <span>{t(diff.granularity === "range"
                  ? side === "before" ? "merge.combineDiffBefore" : "merge.combineDiffAfter"
                  : side === "before" ? "merge.combineDiffRemoved" : "merge.combineDiffAdded", { line, column })}</span>
                <code>{text || " "}</code>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  );
}
