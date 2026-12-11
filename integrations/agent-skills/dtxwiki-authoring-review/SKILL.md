---
name: dtxwiki-authoring-review
description: Create or update grounded dtxWiki Context pages, upload images safely, handle requested changes, and preview authorized publication under the workspace review policy. Use for every dtxWiki authoring or review-response workflow.
---

# dtxWiki Authoring and Review

Generate and retain an idempotency_key for each write. If its response is lost, call get_operation_status with that key and follow next_action. Keep every original argument on a resend; changed content uses a new key. Successful receipts confirm saving without a read. Use page_id and version_id from the result for subsequent writes. Partial reads use top-level page_id and optional version_id.

Read `dtxwiki-conventions` before writing. Call `guide` for the current write policy, citation policy, and effective capabilities; do not hardcode values it reports.

## Protect the base

Never write against a base you did not read. `update_context_edit` and `patch_context_edit` require the `expected_editing_revision` you last saw (from `create_context_page`, `begin_context_edit`, or the prior `update_context_edit`/`patch_context_edit` response). A stale value always returns a conflict instead of silently overwriting a newer save. On that failure, read the same `version_id` again, reconsider the change, and retry with the fresh `expected_editing_revision`. Never force an overwrite.

## Choose the write shape

1. For a new Context page, call `create_context_page`. Title/body/tags/aliases are all optional; an omitted title defaults to a placeholder. If `placement_parent_node_id` is omitted, the page goes to Inbox -- to choose a location, walk `get_index(format='nodes')` from `/context` (pass a child's `node_id` as `node` to descend) and pass the chosen `node_id` as `placement_parent_node_id`.
2. For an existing page, call `begin_context_edit` for the editing basis. Pass `from` with an open draft version to read that draft or a commit to read its shared slot. Omit `from` to read the current published slot. The first actual write creates a draft if needed. Forward `start_from_version_id` when returned and continue with the version and revision the write saves. Drafts are readable and editable by workspace actors allowed to edit Context pages.
3. Prefer a partial edit over a full rewrite:
   - Call `read_structure_map` for the target page to obtain block ids, row ids, and content hashes. Call `read_context_outline` when you need heading text or one section's body.
   - Call `patch_context_edit` with typed operations addressed by block or row id and hash from the observed `version_id`.
   - Requires the `expected_editing_revision` you last saw as a CAS input; a stale value returns a conflict rather than silently overwriting a newer save.
   - The response does not repeat the body. Take the next `editing_revision` and the new block ids and hashes (`edit_receipt.changed_blocks`) from it, and check the result in `edit_receipt.changes`, which quotes each replaced region as stored. Do not re-read the page after a successful patch; read the necessary range with `page_id` and that exact `version_id` only when text or a target hash needed for your next task is missing from the receipt.
4. Use `update_context_edit` for a full-document autosave -- title/body/tags/aliases/placement together, always sending the complete `body_md`. Changing tags, aliases, or placement requires the unchanged body too. Use `cite` for reference-only additions, note changes, or removals; it does not rewrite the body.
5. Call `submit_context_edit_for_review` once, when the whole task is ready for human review ("Save draft"), not after each change. The requested draft stays editable at that same `version_id`; use its current revision for later saves. An unsubmitted draft remains readable as work in progress. Submission follows the workspace review and automatic-approval policy; inspect returned review/publication state and `data.publish_blocked_reasons`.
6. Call `discard_context_edit` to withdraw the specified shared draft. It becomes a closed commit with its history preserved. A draft-only page follows the existing page lifecycle rules; a published page retains its published head.

## Preview and publish

Publish only when the user asked for publication; saving or requesting review is a separate action.

1. Call `preview_context_merge` with the page and draft `version_id`. Inspect `result` and `result_references` before publishing. When a body conflict returns `keep_both` and `latest`, preview again with the user's choice as `on_conflict`. To edit the result, preview again with `body_md` and/or `page_metadata`.
2. Call `publish_context_edit` with the preview's `editing_revision`, `published_version_id` (omit it when null) and `result.result_hash`, the same `on_conflict` and edits (as `result_body_md` and `result_page_metadata`), a `reason` and a retained `idempotency_key`. The workspace review policy decides whether it publishes or waits for a person's approval.
3. If the preview went stale, preview again and use a new key. Use the returned `version_id`; a merge publication creates a new one.

To bring in a commit, call `preview_context_merge` with `for_bring_in=true`. Omit `commit_version_id` for the current publication. Forward `start_from_version_id` to both requests when begin returns it. Send the preview's revision, `bring_in.confirmation_hash` and `result.result_hash` to `bring_in_context_version`. Confirm a combination with the shared destination shown, then continue with the version and revision returned.

If a publication or bring-in preview returns `reference_limit`, remove the excess references and preview again before confirming.

## Register document references

1. Search for relevant Context, Library or Agent documents and read them before relying on them.
2. Create or select a shared Context draft.
3. Call `cite` with the owning page/version, its latest editing revision, an idempotency key, and explicit `add` or `remove` document references. Targets use document IDs, not target version IDs. The tool records your selection; it does not search or judge support.
4. For inline use, write `@cite{<canonical internal document address>}` in the body. Plain Markdown links are ordinary links. Inline citations and registered references are combined only at final publication.
5. Read back the body and separate `references` metadata, then submit once for review. Readers display numbered citations and References outside the stored body. Do not paste a generated footer into the body. A registration in Chats is an editing action, not proof that the citing document was published.

## Use the safe image flow

Create a new page once with `create_context_page`. For an existing page, call `begin_context_edit` for the editing basis. If it returns `start_from_version_id`, forward that field with the first intended `patch_context_edit` or `update_context_edit` and use the resulting draft. For an image-only change from a published version, the browser can upload the first image and open the draft. Keep the open draft's `workspace_id`, `page_id`, and `version_id` for the whole batch. There is no page-less upload.

With an OAuth access token or PAT available to the local process, run `dtxwiki context upload-images` with the target IDs and local paths. The command sends original files and saves the markers in a local manifest for retry. Pass credentials using `--token-env` or `--token-stdin`.

When only the MCP client has OAuth, check that the connected `upload_image` tool advertises `sha256`. Use `dtxwiki context upload-images --prepare` to compute the arguments, then pass each returned `data.upload` object to the same command with `--tickets-stdin`. Use a host integration that can pass structured results directly when available. On ticket expiry, request a fresh ticket for the same marker and open draft. If the draft closes, report the conflict and stop the batch.

If the execution environment cannot send files, use the browser uploader and continue with the resulting image references. For explicitly selected legacy `content_base64` calls, forward `start_from_version_id` when `begin_context_edit` returned it.

Verify that registration returned the expected `data.logical_ref` for the selected draft before adding an image. Use `patch_context_edit` to insert the image Markdown and use the exact draft's current editing revision. Store only `data.markdown` or `data.logical_ref` (or the image Markdown built from it). Use `data.content_url` and `/api/v1/...` URLs for preview and never persist them in Markdown.

Never fall back to a `data:` URI. The sanitizer strips it, and the Context edit path refuses raw data images outright.

## Follow the review lifecycle

After each write, inspect the envelope plus `data.publish_blocked_reasons`. Fix objective defects instead of treating them as something another reviewer can waive. Apply the `needs_review` rule from `dtxwiki-conventions`.

When a human requests changes:

1. Use `list_requested_changes` to read the request, evidence, target, and claim state routed to the caller.
2. Read the requested draft with its exact `version_id` and current revision.
3. Save the changes to that shared draft with `update_context_edit` or `patch_context_edit`.
4. Keep the existing open review request attached to the draft; inspect the returned review state.

Submitting a revision never approves it. No MCP review-decision action exists. `publish_context_edit` uses the caller's existing publication permissions and review policy. Describe saved, requested, approved, and published states only as the returned result establishes them; never claim a human approved or published the work unless returned human-authored state proves it.
