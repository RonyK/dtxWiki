from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from backend.media.domain import (
    AvailableBlobRecord,
    BlobEpoch,
    BlobReference,
    Sha256Digest,
)
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.media import MediaStagingLease, WorkspaceMediaWriteIntent
from backend.models.workspace import Workspace
from backend.services.context.image_validation import ValidatedContextImage
from backend.services.context.media_upload import (
    ContextMediaUploadService,
    _lock_workspace_media_uploads,
)


def _session():
    session = Mock()
    session.get_bind.return_value.dialect = postgresql.dialect()
    return session


def test_context_upload_locks_media_intent_before_plain_workspace_lookup() -> None:
    workspace_id = uuid4()
    session = _session()

    def read_intent(statement):
        session.get.assert_not_called()
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "FROM workspace_media_write_intent" in sql
        assert sql.rstrip().endswith("FOR SHARE")
        return SimpleNamespace(state="open")

    session.scalar.side_effect = read_intent
    _lock_workspace_media_uploads(session, workspace_id)
    session.scalar.assert_called_once()
    session.get.assert_called_once_with(Workspace, workspace_id)


def test_context_upload_missing_intent_fails_before_workspace_lookup() -> None:
    session = _session()
    session.scalar.return_value = None

    with pytest.raises(ValueError):
        _lock_workspace_media_uploads(session, uuid4())

    session.get.assert_not_called()


def test_upload_locks_quota_before_binding_reads_then_page_before_version() -> None:
    session_factory = MagicMock()
    transaction = _session()
    session_factory.begin.return_value.__enter__.return_value = transaction
    quota = Mock()
    repository = Mock()
    installer = Mock()
    locks = []

    def read(statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is WorkspaceMediaWriteIntent:
            return SimpleNamespace(state="open")
        if entity is MediaStagingLease:
            return None
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert sql.rstrip().endswith("FOR UPDATE") == installer.execute.called
        if installer.execute.called:
            locks.append(entity)
        if entity is ContextPage:
            return SimpleNamespace(lifecycle_status="active")
        return SimpleNamespace(
            id=uuid4(),
            version_status="draft",
            editing_revision=1,
            content_hash="0" * 64,
        )

    def read_binding(entity, identity):
        if entity is Workspace:
            return object()
        if installer.execute.called:
            assert quota.lock_workspace.called

    transaction.scalar.side_effect = read
    transaction.get.side_effect = read_binding
    repository.get_asset.side_effect = read_binding
    repository.add_asset.side_effect = lambda asset: asset
    workspace_id = uuid4()
    asset_id = uuid4()
    page_id = uuid4()
    content = b"validated-content"
    digest = sha256(content).hexdigest()
    available = AvailableBlobRecord(
        reference=BlobReference(workspace_id, uuid4(), BlobEpoch(1)),
        sha256=Sha256Digest(digest),
        byte_size=len(content),
        storage_key="blobs/validated-content",
        canonical_media_type="image/png",
        inspection_id=uuid4(),
    )

    installer.execute.return_value = available
    service = ContextMediaUploadService(
        media_installer_factory=lambda _factory, _workspace_id: installer,
        logical_quota_factory=lambda _transaction: quota,
        context_media_repository_factory=lambda _transaction: repository,
    )

    service.register(
        session_factory=session_factory,
        workspace_id=workspace_id,
        asset_id=asset_id,
        original_filename="ordered.png",
        canonical_media_type="image/png",
        content=content,
        sha256=digest,
        page_id=page_id,
        editing_version_id=uuid4(),
        actor_kind="human",
        actor_id="ordered-actor",
        max_bytes=1024,
        validated_image=ValidatedContextImage("image/png", 1, 1, 1, 1),
    )

    assert locks == [ContextPage, ContextPageVersion]
