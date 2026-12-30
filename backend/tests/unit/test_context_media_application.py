from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend.context_media.application import DeleteUnusedMedia
from backend.context_media.domain import AssetUsageSnapshot, MediaInUseError
from backend.tests.unit.test_context_media_domain import _asset


def test_delete_requires_current_unused_projection_token() -> None:
    asset = _asset()
    active = AssetUsageSnapshot(asset, uuid4(), uuid4(), 1, 0, 0)
    repository = Mock()
    repository.get_page_asset_usage.return_value = active

    with pytest.raises(MediaInUseError):
        DeleteUnusedMedia().execute(
            repository,
            workspace_id=asset.workspace_id,
            page_id=asset.page_id,
            asset_id=asset.asset_id,
            usage_token=active.usage_token,
            actor=asset.created_by,
        )
    repository.tombstone_and_enqueue_gc.assert_not_called()
