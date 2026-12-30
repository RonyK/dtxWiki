"""The attachment listing's seam: cursor codec and wire projection."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from backend.context_media.domain import (
    ActorIdentity,
    AssetUsageSnapshot,
    AssociationState,
    ContextMediaAssetRecord,
    ContextMediaAttachmentProjection,
    ContextMediaAttachmentSnapshot,
)
from backend.media.domain import BlobEpoch, BlobReference
from backend.services.context.media_attachments import (
    attachment_read_projection,
    decode_attachment_cursor,
)

WORKSPACE_ID = uuid4()
UPLOADER = str(uuid4())


def _snapshot(draft_count=0):
    asset = ContextMediaAssetRecord(
        workspace_id=WORKSPACE_ID,
        asset_id=uuid4(),
        page_id=uuid4(),
        created_for_version_id=uuid4(),
        blob=BlobReference(WORKSPACE_ID, uuid4(), BlobEpoch(1)),
        inspection_id=uuid4(),
        original_filename="diagram.png",
        canonical_media_type="image/png",
        logical_bytes=1234,
        policy_revision="context-mvp-v1",
        created_by=ActorIdentity("human", UPLOADER),
        association_state=AssociationState.ACTIVE,
        revision=1,
    )
    return AssetUsageSnapshot(asset, None, None, draft_count, 0, 0)


def _row(usage, viewer=UPLOADER):
    snapshot = ContextMediaAttachmentSnapshot(
        usage=usage,
        page_title="Release notes",
        kind="image",
        created_at=datetime.now(UTC),
        is_orphan=not usage.latest_draft_reference_count,
        preview_version_id=usage.asset.created_for_version_id,
    )
    return attachment_read_projection(
        ContextMediaAttachmentProjection.from_snapshot(snapshot),
        workspace_id=WORKSPACE_ID,
        uploaded_by_display_name="Ada",
        viewer_actor_kind="human",
        viewer_actor_id=viewer,
        caller_may_delete=True,
    )


@pytest.mark.parametrize(
    "cursor",
    ["not-base64!!", "b3RoZXItcHJlZml4OjE=", "YXR0YWNoMTpub3QtYS1kYXRl"],
)
def test_an_unusable_cursor_restarts_rather_than_raising(cursor):
    assert decode_attachment_cursor(cursor) is None


def test_unreadable_usage_is_reported_without_changing_state_or_token():
    readable = _snapshot(draft_count=2)
    hidden = replace(readable, has_unreadable_usage=True)
    assert hidden.usage_token == readable.usage_token

    row = _row(hidden)
    assert row["usage_state"] == "active"
    assert row["has_unreadable_usage"] is True
    assert row["can_delete"] is False
    assert not {key for key in row if key.endswith("_reference_count")}


def test_projection_marks_only_the_callers_own_uploads():
    unused = _snapshot()
    assert _row(unused)["is_mine"] is True
    assert _row(unused, viewer=str(uuid4()))["is_mine"] is False
