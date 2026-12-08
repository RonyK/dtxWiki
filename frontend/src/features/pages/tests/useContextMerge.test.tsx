import { act, renderHook } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import type { ContextMergePreview, PreparedPageBringIn } from "../../../shared/api/pages";
import { reviewDraftKey } from "../../../shared/lib/reviewDraftStorage";
import { useContextMerge } from "../useContextMerge";

it("resends an unanswered bring-in with its own key, only for the requested commit on the same draft", async () => {
  const target = { actorId: "actor", workspaceId: "workspace", pageId: "page", versionId: "draft" };
  const legacyKey = `${reviewDraftKey(target.actorId, target.workspaceId, "context:page:draft")}.bring-in`;
  const pendingKey = `${legacyKey}.commit-b`;
  const prior: PreparedPageBringIn = {
    version_id: target.versionId,
    commit_version_id: "commit-a",
    expected_editing_revision: 1,
    idempotency_key: "pending-a",
    confirmation_hash: "a".repeat(64),
    result_hash: "b".repeat(64),
  };
  const shown: ContextMergePreview = {
    page_id: target.pageId,
    version_id: target.versionId,
    content_hash: "c".repeat(64),
    references_hash: "d".repeat(64),
    editing_revision: 2,
    published_version_id: "commit-b",
    target_version_id: "commit-b",
    parent_version_ids: [],
    kind: "automatic_merge",
    keep_both: null,
    latest: null,
    metadata_conflicts: [],
    base_conflicted: false,
    latest_side: "ours",
    offset_unit: "unicode_code_points",
    sides: null,
    bring_in: {
      mode: "bring_in",
      target_version_id: "commit-b",
      confirmation_hash: "e".repeat(64),
      source_open_review_count: 0,
      destination_open_review_count: 0,
      matches_target: false,
    },
    result: {
      body_md: "# Current draft",
      page_metadata: {
        title: "Current draft", page_type: "guide", aliases: [], tags: [], placement_parent_node_id: null,
      },
      block_map: [],
      result_hash: "f".repeat(64),
      conflicts: [],
      offset_unit: "unicode_code_points",
    },
  };
  const receipt = (versionId: string) => new Response(JSON.stringify({
    data: { version_id: versionId },
  }), { headers: { "Content-Type": "application/json" } });
  const networkError = new TypeError("Response lost");
  const fetch = vi.spyOn(globalThis, "fetch")
    .mockRejectedValueOnce(networkError)
    .mockResolvedValueOnce(receipt("result-a"))
    .mockResolvedValueOnce(receipt("result-b"));
  const request = (index: number) => JSON.parse(String(fetch.mock.calls[index][1]?.body));
  const loadPreview = vi.fn(async () => { throw new Error("The source draft closed after saving."); });
  sessionStorage.setItem(legacyKey, JSON.stringify(prior));
  try {
    const first = renderHook(() => useContextMerge());
    await act(async () => {
      await expect(first.result.current.runBringIn({ ...target, commitVersionId: "commit-b", preview: shown }))
        .rejects.toBe(networkError);
    });
    const pending = request(0);
    expect(pending).toMatchObject({
      commit_version_id: "commit-b", expected_editing_revision: 2, confirmation_hash: "e".repeat(64),
    });
    expect(pending).not.toHaveProperty("retry_only");
    expect(pending.idempotency_key).not.toBe(prior.idempotency_key);
    first.unmount();

    const { result } = renderHook(() => useContextMerge());
    await act(async () => {
      await expect(result.current.runBringIn({ ...target, commitVersionId: "commit-a", loadPreview }))
        .resolves.toMatchObject({ version_id: "result-a" });
    });
    // A lookup-only resend would 404 when the first send never reached the server.
    expect(request(1)).toEqual(prior);
    expect(sessionStorage.getItem(legacyKey)).toBeNull();
    expect(JSON.parse(sessionStorage.getItem(pendingKey) ?? "null")).toEqual(pending);

    await act(async () => {
      await expect(result.current.runBringIn({ ...target, commitVersionId: "commit-b", loadPreview }))
        .resolves.toMatchObject({ version_id: "result-b" });
    });
    expect(request(2)).toEqual(pending);
    expect(loadPreview).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(pendingKey)).toBeNull();
  } finally {
    fetch.mockRestore();
    sessionStorage.removeItem(legacyKey);
    sessionStorage.removeItem(pendingKey);
  }
});
