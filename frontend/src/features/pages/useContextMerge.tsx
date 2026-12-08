import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiError } from "../../shared/api/client";
import {
  bringInPageVersion,
  cleanMergeChoice,
  ContextMergePreviewChanged,
  mergePreviewMatches,
  prepareMergeChoice,
  preparePageBringIn,
  previewPageMerge,
  type ContextMergePreview,
  type PreparedMergeChoice,
  type PreparedPageBringIn,
} from "../../shared/api/pages";
import { readReviewDraft, reviewDraftKey, writeReviewDraft } from "../../shared/lib/reviewDraftStorage";
import { ContextCombineDialog, type CombineSelection } from "./ContextCombineDialog";
import { ContextMergeDialog, type ContextMergeDialogKind } from "./ContextMergeDialog";
import type { ContextMergeResolution } from "./contextMerge";
import { ContextMergeReferenceLimitError, localizedContextMergeReferenceLimit } from "./contextMergeReferenceLimit";

type MergeTarget = {
  kind: ContextMergeDialogKind;
  workspaceId: string;
  pageId: string;
  publishedVersionNumber?: number | null;
  /** The person's own text when it is not a stored version (an editor save). */
  oursBody?: string | null;
};

/** The merge in progress, from the click until it is written, failed or closed. */
type Merge = { cancel: () => void };

/** A conflict shown to the person; confirming writes their answer. */
type MergeAsk = MergeTarget & {
  preview: ContextMergePreview;
  refreshed: boolean;
  write: (resolution: ContextMergeResolution) => Promise<void>;
};

type CombineAsk = Pick<MergeTarget, "pageId" | "workspaceId"> & {
  preview: ContextMergePreview;
  selection?: CombineSelection;
  confirm: (preview: ContextMergePreview, selection?: CombineSelection) => Promise<void>;
  resolve: (preview: ContextMergePreview) => void;
  fail: (error: unknown) => void;
};
type MergePreviewSource =
  | { preview: ContextMergePreview; loadPreview?: undefined }
  | { preview?: undefined; loadPreview: () => Promise<ContextMergePreview> };

function mergeClosed() {
  return new DOMException("Merge closed", "AbortError");
}

/**
 * The merge flow every caller shares, with git's rules. A clean merge is
 * written at once; a conflict is resolved by the person, then written. A
 * write the server refuses (the draft or the other side moved) or that fails
 * ends the merge with its error: the caller shows it, and doing it again
 * starts from a fresh preview -- as a rejected push is pulled and pushed
 * again. One merge runs at a time, and a closed one writes nothing.
 */
export function useContextMerge() {
  const { t } = useTranslation("context");
  const [ask, setAsk] = useState<MergeAsk | null>(null);
  const [combineAsk, setCombineAsk] = useState<CombineAsk | null>(null);
  const [busy, setBusy] = useState(false);
  const currentRef = useRef<Merge | null>(null);
  const pendingBringIn = useRef(new Map<string, PreparedPageBringIn>());
  const bringInRunning = useRef(false);

  const end = useCallback((merge: Merge) => {
    if (currentRef.current !== merge) return false;
    currentRef.current = null;
    setAsk(null);
    setCombineAsk(null);
    setBusy(false);
    return true;
  }, []);

  const close = useCallback(() => {
    const merge = currentRef.current;
    if (merge && end(merge)) merge.cancel();
  }, [end]);

  const begin = useCallback((merge: Merge) => {
    close();
    currentRef.current = merge;
  }, [close]);

  // Leaving the screen closes its merge: nothing is written after it is gone.
  useEffect(() => close, [close]);

  /**
   * Publish, approve or bring in. Resolves with the write's result; rejects
   * with its error, or with an AbortError when the person closes the dialog.
   * `preview` is the merge the screen already showed: it is written as shown
   * (a clean result at once, a conflict through the dialog) and never
   * re-read at the click, so a draft or published version that moved since
   * is refused by the server instead of published unseen.
   */
  const runMergeWrite = useCallback(<T,>(target: MergeTarget & MergePreviewSource & {
    write: (choice: PreparedMergeChoice) => Promise<T>;
  }) => new Promise<T>((resolve, reject) => {
    const controller = new AbortController();
    const merge: Merge = { cancel: () => { controller.abort(); reject(mergeClosed()); } };
    begin(merge);
    const fail = (error: unknown) => {
      if (end(merge)) reject(error);
    };
    const commit = async (choice: PreparedMergeChoice) => {
      if (currentRef.current !== merge) return;
      try {
        const result = await target.write(choice);
        if (end(merge)) resolve(result);
      } catch (error) {
        fail(error);
      }
    };
    const showCombine = (preview: ContextMergePreview, selection?: CombineSelection) => {
      if ((!preview.combine_diff && !preview.reference_limit) || !preview.bring_in?.confirmation_hash) {
        throw new ContextMergePreviewChanged();
      }
      setAsk(null);
      setBusy(false);
      setCombineAsk({
        ...target,
        preview,
        selection,
        fail,
        async confirm(shown, selected) {
          const resultHash = shown.combine_diff?.result_hash;
          if (!resultHash || !mergePreviewMatches(preview, shown)) return fail(new ContextMergePreviewChanged());
          await commit({
            source: selected ? "chosen" : "clean",
            preview: shown,
            result_hash: resultHash,
            ...(selected ? { on_conflict: selected.onConflict } : {}),
            ...(selected?.bodyMd !== undefined ? { result_body_md: selected.bodyMd } : {}),
            ...(selected?.pageMetadata ? { result_page_metadata: selected.pageMetadata } : {}),
          });
        },
        resolve(full) {
          if (currentRef.current !== merge) return;
          setCombineAsk(null);
          setAsk({
            ...target,
            kind: "combine",
            preview: full,
            refreshed: false,
            async write(resolution) {
              const selected = {
                onConflict: resolution.choice,
                bodyMd: resolution.bodyMd ?? undefined,
                pageMetadata: resolution.pageMetadata ?? undefined,
              };
              try {
                const result = await previewPageMerge(target.workspaceId, target.pageId, full.version_id, {
                  forBringIn: true,
                  commitVersionId: full.bring_in?.target_version_id,
                  combineDiff: { confirmation_hash: full.bring_in?.confirmation_hash },
                  ...selected,
                  signal: controller.signal,
                });
                if (currentRef.current !== merge) return;
                if (!mergePreviewMatches(full, result)
                  || (!result.combine_diff?.result_hash && !result.reference_limit)) {
                  throw new ContextMergePreviewChanged();
                }
                showCombine(result, selected);
              } catch (error) {
                fail(error);
              }
            },
          });
        },
      });
    };

    (target.preview ? Promise.resolve(target.preview) : target.loadPreview()).then(async (preview) => {
      if (currentRef.current !== merge) return;
      if (preview.reference_limit) throw localizedContextMergeReferenceLimit(t, preview.reference_limit);
      if (preview.bring_in?.mode === "combine") {
        const compact = preview.combine_diff ? preview : await previewPageMerge(target.workspaceId, target.pageId, preview.version_id, {
          forBringIn: true,
          commitVersionId: preview.bring_in.target_version_id,
          combineDiff: { confirmation_hash: preview.bring_in.confirmation_hash },
          signal: controller.signal,
        });
        if (currentRef.current !== merge) return;
        if (compact.reference_limit) throw localizedContextMergeReferenceLimit(t, compact.reference_limit);
        if (!mergePreviewMatches(preview, compact)) throw new ContextMergePreviewChanged();
        showCombine(compact);
        return;
      }
      if (preview.kind !== "conflict") return commit(cleanMergeChoice(preview));
      setAsk({
        ...target,
        preview,
        refreshed: false,
        async write(resolution) {
          let choice: PreparedMergeChoice;
          try {
            choice = await prepareMergeChoice(target.workspaceId, target.pageId, preview, {
              onConflict: resolution.choice,
              bodyMd: resolution.bodyMd,
              pageMetadata: resolution.pageMetadata,
            }, { purpose: target.kind === "bring_in" ? "bring_in" : "publish", signal: controller.signal });
          } catch (error) {
            fail(error instanceof ContextMergeReferenceLimitError
              ? localizedContextMergeReferenceLimit(t, error.referenceLimit)
              : error);
            return;
          }
          await commit(choice);
        },
      });
    }).catch(fail);
  }), [begin, end, t]);

  async function runBringIn(target: Omit<MergeTarget, "kind"> & MergePreviewSource & {
    actorId: string;
    versionId: string;
    commitVersionId: string;
    canWrite?: () => boolean;
  }) {
    if (bringInRunning.current) throw mergeClosed();
    const { actorId, workspaceId, pageId, versionId, commitVersionId, canWrite } = target;
    const legacyKey = `${reviewDraftKey(actorId, workspaceId, `context:${pageId}:${versionId}`)}.bring-in`;
    const storageKey = `${legacyKey}.${commitVersionId}`;
    const readPending = (key: string) => {
      try {
        const saved = JSON.parse(readReviewDraft(key) || "null") as PreparedPageBringIn | null;
        return saved?.version_id === versionId && saved.commit_version_id === commitVersionId
          && saved.idempotency_key ? saved : null;
      } catch {
        return null;
      }
    };
    const forget = (command: PreparedPageBringIn) => {
      pendingBringIn.current.delete(storageKey);
      writeReviewDraft(storageKey, "");
      if (readPending(legacyKey)?.idempotency_key === command.idempotency_key) {
        writeReviewDraft(legacyKey, "");
      }
    };
    const send = async (command: PreparedPageBringIn) => {
      if (canWrite && !canWrite()) throw mergeClosed();
      pendingBringIn.current.set(storageKey, command);
      writeReviewDraft(storageKey, JSON.stringify(command));
      try {
        const result = await bringInPageVersion(workspaceId, pageId, command);
        forget(command);
        return result;
      } catch (error) {
        if (error instanceof ApiError && error.status >= 400 && error.status < 500) forget(command);
        throw error;
      }
    };

    bringInRunning.current = true;
    try {
      // Resend an unanswered command with its own key. The server replays the
      // receipt if the first send landed (even if that write closed the source),
      // and otherwise runs it only while its preview pins still hold.
      const pending = pendingBringIn.current.get(storageKey) ?? readPending(storageKey) ?? readPending(legacyKey);
      if (pending) return await send(pending);
      return await runMergeWrite({
        ...target,
        kind: "bring_in",
        write: (choice) => {
          const command = preparePageBringIn(versionId, choice);
          if (command.commit_version_id !== commitVersionId) throw new ContextMergePreviewChanged();
          return send(command);
        },
      });
    } finally {
      bringInRunning.current = false;
    }
  }

  /** The editor's own save overlapped another save: ask, and let the editor apply the answer. */
  const resolveConflict = useCallback((target: MergeTarget & {
    preview: ContextMergePreview;
    refreshed?: boolean;
    apply: (resolution: ContextMergeResolution) => Promise<void>;
  }) => {
    const merge: Merge = { cancel: () => {} };
    begin(merge);
    setAsk({
      ...target,
      refreshed: target.refreshed ?? false,
      async write(resolution) {
        end(merge);
        await target.apply(resolution);
      },
    });
  }, [begin, end]);

  const dialog = combineAsk ? (
    <ContextCombineDialog
      busy={busy}
      workspaceId={combineAsk.workspaceId}
      pageId={combineAsk.pageId}
      preview={combineAsk.preview}
      selection={combineAsk.selection}
      onCancel={close}
      onConfirm={(preview, selection) => { setBusy(true); void combineAsk.confirm(preview, selection); }}
      onResolve={combineAsk.resolve}
      onChanged={combineAsk.fail}
    />
  ) : ask ? (
    <ContextMergeDialog
      busy={busy}
      kind={ask.kind}
      onClose={close}
      oursBody={ask.oursBody}
      onConfirm={(resolution) => {
        setBusy(true);
        void ask.write(resolution);
      }}
      pageId={ask.pageId}
      preview={ask.preview}
      publishedVersionNumber={ask.publishedVersionNumber}
      refreshed={ask.refreshed}
      workspaceId={ask.workspaceId}
    />
  ) : null;
  return { dialog, runMergeWrite, runBringIn, resolveConflict, close };
}
