from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from backend.context_media.adapters.sqlalchemy import (
    SqlAlchemyContextMediaRepository,
)
from backend.context_media.application import (
    DeleteUnusedMedia,
    RegisterMediaAsset,
    SyncVersionUsage,
)
from backend.context_media.domain import (
    ActorIdentity,
    ContextMediaEditingNotOpenError,
    ContextMediaNotFoundError,
    ContextMediaUnavailableError,
    RegisterContextMediaAsset,
    StaleUsageTokenError,
    UsageState,
)
from backend.media.domain import BlobEpoch, BlobReference
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.context_media import (
    ContextMediaAsset,
    ContextMediaGcCandidate,
    ContextMediaLogicalCharge,
    ContextMediaLogicalQuotaUsage,
    ContextMediaUsage,
)
from backend.models.media import (
    BlobIncarnationRow,
    SecurityBlockedBlobRow,
    StoredBlobInspectionRow,
    StoredBlobRow,
    WorkspaceMediaWriteIntent,
)
from backend.models.upload import UploadAsset
from backend.models.workspace import Workspace

NOW = datetime(2026, 8, 6, 2, 0, tzinfo=UTC)


def _seed_page(session, workspace_id: UUID, actor: ActorIdentity):
    page = ContextPage(
        id=uuid4(),
        workspace_id=workspace_id,
        slug=f"context-media-{uuid4().hex[:8]}",
        title="Context media",
        current_version_id=None,
        page_type="overview",
        tags=[],
        aliases=[],
        lifecycle_status="draft",
    )
    session.add(page)
    session.flush()
    version = ContextPageVersion(
        id=uuid4(),
        workspace_id=workspace_id,
        page_id=page.id,
        version_no=1,
        body_md="",
        content_hash="0" * 64,
        actor_type="human",
        actor_id=None,
        version_status="draft",
        created_by_actor_kind=actor.kind,
        created_by_actor_id=actor.id,
    )
    session.add(version)
    session.flush()
    page.current_version_id = version.id
    session.flush()
    return page, version


def _seed_shared_image(session, workspace_id: UUID):
    if session.get(WorkspaceMediaWriteIntent, workspace_id) is None:
        session.add(
            WorkspaceMediaWriteIntent(
                workspace_id=workspace_id,
                state="open",
                delete_generation=0,
                updated_at=NOW,
            )
        )
        session.flush()
    blob_id = uuid4()
    inspection_id = uuid4()
    session.add(
        StoredBlobRow(
            workspace_id=workspace_id,
            id=blob_id,
            sha256="a" * 64,
            next_epoch=2,
        )
    )
    session.flush()
    session.add(
        BlobIncarnationRow(
            workspace_id=workspace_id,
            blob_id=blob_id,
            blob_epoch=1,
            byte_size=68,
            storage_key=f"w/{workspace_id.hex}/a/{blob_id.hex}",
            state="available",
            publish_generation=1,
            security_generation=0,
            gc_generation=0,
            available_at=NOW,
        )
    )
    session.flush()
    session.add(
        StoredBlobInspectionRow(
            workspace_id=workspace_id,
            id=inspection_id,
            blob_id=blob_id,
            blob_epoch=1,
            registry_version="registry-v1",
            detector_id="png-magic",
            detector_version="1",
            format_id="png",
            canonical_media_type="image/png",
            validation_schema_version="png-v1",
            metadata_json={},
            scanner_verdict="not_configured",
            scanner_provider=None,
            scanner_version=None,
            ordinary_available=True,
            created_at=NOW,
        )
    )
    session.flush()
    return BlobReference(workspace_id, blob_id, BlobEpoch(1)), inspection_id


def _candidate(
    workspace_id: UUID,
    page_id: UUID,
    created_for_version_id: UUID,
    blob: BlobReference,
    inspection_id: UUID,
    actor: ActorIdentity,
) -> RegisterContextMediaAsset:
    return RegisterContextMediaAsset(
        workspace_id=workspace_id,
        asset_id=uuid4(),
        page_id=page_id,
        created_for_version_id=created_for_version_id,
        blob=blob,
        inspection_id=inspection_id,
        original_filename="pixel.png",
        canonical_media_type="image/png",
        logical_bytes=68,
        policy_revision="context-mvp-v1",
        actor=actor,
    )


def _seed_candidate(session):
    workspace_id = session.scalar(select(Workspace.id).limit(1))
    actor = ActorIdentity("human", str(uuid4()))
    page, version = _seed_page(session, workspace_id, actor)
    blob, inspection_id = _seed_shared_image(session, workspace_id)
    return page, version, _candidate(
        workspace_id, page.id, version.id, blob, inspection_id, actor
    )


def _assert_unregistered(session, candidate):
    key = (candidate.workspace_id, candidate.asset_id)
    assert session.get(ContextMediaAsset, key) is None
    assert session.scalar(
        select(ContextMediaLogicalCharge).filter_by(
            workspace_id=candidate.workspace_id, asset_id=candidate.asset_id
        )
    ) is None


def test_unused_tombstone_releases_one_charge_and_enqueues_gc(session_factory) -> None:
    with session_factory.begin() as session:
        page, _, upload = _seed_candidate(session)
        workspace_id = upload.workspace_id
        repository = SqlAlchemyContextMediaRepository(session)
        RegisterMediaAsset().execute(repository, upload, now=NOW)
        unused_asset = RegisterMediaAsset().execute(
            repository, replace(upload, asset_id=uuid4()), now=NOW
        )
        unused = repository.get_page_asset_usage(
            workspace_id, page.id, unused_asset.asset_id
        )
        assert unused is not None and unused.state is UsageState.UNUSED
        DeleteUnusedMedia().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            asset_id=unused_asset.asset_id,
            usage_token=unused.usage_token,
            actor=upload.actor,
        )
        row = session.get(
            ContextMediaAsset,
            {"workspace_id": workspace_id, "id": unused_asset.asset_id},
        )
        candidate = session.scalar(
            select(ContextMediaGcCandidate).where(
                ContextMediaGcCandidate.workspace_id == workspace_id,
                ContextMediaGcCandidate.asset_id == unused_asset.asset_id,
            )
        )
        assert row is not None and row.association_state == "tombstoned"
        assert candidate is not None
        assert candidate.asset_revision == row.revision
        quota = session.get(ContextMediaLogicalQuotaUsage, workspace_id)
        charges = session.scalars(
            select(ContextMediaLogicalCharge)
            .where(ContextMediaLogicalCharge.workspace_id == workspace_id)
        ).all()
        assert quota is not None and quota.charged_bytes == 68
        assert len(charges) == 2
        assert {charge.state for charge in charges} == {"charged", "released"}


def test_sqlalchemy_adapter_persists_and_uniquely_resolves_legacy_anchor(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        page, _, upload = _seed_candidate(session)
        workspace_id = upload.workspace_id
        actor = upload.actor
        legacy_upload = UploadAsset(
            workspace_id=workspace_id,
            filename=f"{'a' * 64}.png",
            mime="image/png",
            byte_count=68,
            sha256="a" * 64,
            marker_uuid=uuid4(),
            page_id_hint=page.id,
            created_by_actor_kind=actor.kind,
            created_by_actor_id=actor.id,
        )
        session.add(legacy_upload)
        session.flush()
        repository = SqlAlchemyContextMediaRepository(session)
        candidate = replace(upload, legacy_upload_asset_id=legacy_upload.id)
        asset = RegisterMediaAsset().execute(repository, candidate, now=NOW)
        anchored = repository.get_asset_by_legacy_upload(workspace_id, legacy_upload.id)
        assert anchored == asset

        duplicate = replace(candidate, asset_id=uuid4())
        with pytest.raises(ValueError):
            RegisterMediaAsset().execute(repository, duplicate, now=NOW)
        _assert_unregistered(session, duplicate)


def test_usage_lock_rejects_missing_or_deleting_intent(session_factory) -> None:
    with session_factory.begin() as session:
        workspace_id = session.scalar(select(Workspace.id).limit(1))
        repository = SqlAlchemyContextMediaRepository(session)
        with pytest.raises(ValueError):
            repository.lock_workspace_for_usage(uuid4())

        intent = session.get(WorkspaceMediaWriteIntent, workspace_id)
        assert intent is not None
        intent.state = "deleting"
        with pytest.raises(ValueError):
            repository.lock_workspace_for_usage(workspace_id)


def test_security_block_closes_registration_and_usage_before_page_mutation(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        page, version, upload = _seed_candidate(session)
        workspace_id = upload.workspace_id
        blob = upload.blob
        repository = SqlAlchemyContextMediaRepository(session)
        page_asset = RegisterMediaAsset().execute(repository, upload, now=NOW)
        session.add(
            SecurityBlockedBlobRow(
                workspace_id=workspace_id,
                blob_id=blob.blob_id,
                blob_epoch=blob.epoch.value,
                generation=1,
                state="quarantined",
                reason_code="test_security_block",
                blocked_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()

        with pytest.raises(ContextMediaUnavailableError):
            with session.begin_nested():
                RegisterMediaAsset().execute(
                    repository,
                    replace(upload, asset_id=uuid4()),
                    now=NOW,
                )
        with pytest.raises(ContextMediaUnavailableError):
            SyncVersionUsage().execute(
                repository,
                workspace_id=workspace_id,
                page_id=page.id,
                page_version_id=version.id,
                body_markdown=f"![blocked]({page_asset.logical_reference})",
            )

        assert session.scalar(
            select(ContextMediaUsage).filter_by(
                workspace_id=workspace_id, page_version_id=version.id
            )
        ) is None


def test_sqlite_usage_replace_fences_stale_unused_tombstone(session_factory) -> None:
    with session_factory.begin() as session:
        page, version, upload = _seed_candidate(session)
        workspace_id = upload.workspace_id
        repository = SqlAlchemyContextMediaRepository(session)
        asset = RegisterMediaAsset().execute(repository, upload, now=NOW)
        stale_unused = repository.get_page_asset_usage(
            workspace_id, page.id, asset.asset_id
        )
        assert stale_unused is not None and stale_unused.state is UsageState.UNUSED
        page_id = page.id
        version_id = version.id
        asset_id = asset.asset_id
        logical_reference = asset.logical_reference

    with session_factory.begin() as session:
        SyncVersionUsage().execute(
            SqlAlchemyContextMediaRepository(session),
            workspace_id=workspace_id,
            page_id=page_id,
            page_version_id=version_id,
            body_markdown=f"![now-used]({logical_reference})",
        )

    with session_factory.begin() as session:
        with pytest.raises(StaleUsageTokenError):
            SqlAlchemyContextMediaRepository(session).tombstone_and_enqueue_gc(
                stale_unused
            )

    with session_factory.begin() as session:
        persisted = session.get(ContextMediaAsset, (workspace_id, asset_id))
        charge = session.scalar(
            select(ContextMediaLogicalCharge).filter_by(
                workspace_id=workspace_id, asset_id=asset_id
            )
        )
        usage = session.get(
            ContextMediaUsage, (workspace_id, page_id, asset_id, version_id)
        )
        gc_candidate = session.scalar(
            select(ContextMediaGcCandidate).filter_by(
                workspace_id=workspace_id, asset_id=asset_id
            )
        )
        assert persisted is not None and persisted.association_state == "active"
        assert charge is not None and charge.state == "charged"
        assert usage is not None and usage.reference_count == 1
        assert gc_candidate is None


def test_sqlite_closed_editing_version_fences_late_asset_association(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        _, version, candidate = _seed_candidate(session)
        version_id = version.id
    with session_factory.begin() as session:
        session.get(ContextPageVersion, version_id).version_status = "closed"
    with session_factory.begin() as session:
        with pytest.raises(ContextMediaEditingNotOpenError):
            RegisterMediaAsset().execute(
                SqlAlchemyContextMediaRepository(session), candidate, now=NOW
            )
    with session_factory() as session:
        _assert_unregistered(session, candidate)


def test_asset_add_rechecks_archived_page_under_final_lock(session_factory) -> None:
    with session_factory.begin() as session:
        page, _, candidate = _seed_candidate(session)
        page.lifecycle_status = "archived"
        with pytest.raises(ContextMediaNotFoundError):
            RegisterMediaAsset().execute(
                SqlAlchemyContextMediaRepository(session), candidate, now=NOW
            )
        _assert_unregistered(session, candidate)


def test_registration_hides_other_pages_editing_version(session_factory) -> None:
    with session_factory.begin() as session:
        _, _, upload = _seed_candidate(session)
        _, other = _seed_page(session, upload.workspace_id, upload.actor)
        candidate = replace(upload, created_for_version_id=other.id)
        with pytest.raises(ContextMediaNotFoundError):
            RegisterMediaAsset().execute(
                SqlAlchemyContextMediaRepository(session), candidate, now=NOW
            )
        _assert_unregistered(session, candidate)


def test_version_content_usage_grant_and_version_bound_uninserted_fallback(
    session_factory,
) -> None:
    stranger = ActorIdentity("human", str(uuid4()))
    with session_factory.begin() as session:
        page, version, upload = _seed_candidate(session)
        workspace_id = upload.workspace_id
        owner = upload.actor
        other_version = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=2,
            body_md="",
            content_hash="1" * 64,
            actor_type="human",
            created_by_actor_kind=stranger.kind,
            created_by_actor_id=stranger.id,
            version_status="draft",
        )
        session.add(other_version)
        session.flush()
        repository = SqlAlchemyContextMediaRepository(session)
        asset = RegisterMediaAsset().execute(repository, upload, now=NOW)
        version.version_status = "closed"
        session.flush()
        for target_workspace, target_version, actor, readable in (
            (workspace_id, version.id, stranger, True),
            (workspace_id, other_version.id, owner, False),
            (uuid4(), version.id, owner, False),
        ):
            capability = repository.resolve_version_content(
                workspace_id=target_workspace,
                page_id=page.id,
                page_version_id=target_version,
                asset_id=asset.asset_id,
                actor=actor,
            )
            assert (capability is not None) is readable
        SyncVersionUsage().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=other_version.id,
            body_markdown=f"![used]({asset.logical_reference})",
        )
        assert repository.resolve_version_content(
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=other_version.id,
            asset_id=asset.asset_id,
            actor=stranger,
        ) is not None


def test_list_page_usage_shares_a_foreign_authors_draft_reference_count(
    session_factory,
) -> None:
    """Another author's draft usage counts in the listing and the deletion CAS."""

    other_author = ActorIdentity("human", str(uuid4()))
    with session_factory.begin() as session:
        page, published, upload = _seed_candidate(session)
        workspace_id = upload.workspace_id
        repository = SqlAlchemyContextMediaRepository(session)
        asset = RegisterMediaAsset().execute(repository, upload, now=NOW)
        published.version_status = "published_snapshot"
        page.current_published_version_id = published.id
        page.current_version_id = published.id
        session.flush()
        SyncVersionUsage().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=published.id,
            body_markdown=f"![pixel]({asset.logical_reference})",
        )

        # A second author can hold a concurrent edit with shared usage counts.
        private_editing = ContextPageVersion(
            id=uuid4(),
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=2,
            parent_version_id=published.id,
            body_md="private draft body",
            content_hash="1" * 64,
            actor_type="human",
            actor_id=None,
            version_status="draft",
            created_by_actor_kind=other_author.kind,
            created_by_actor_id=other_author.id,
        )
        session.add(private_editing)
        page.latest_draft_version_id = private_editing.id
        page.current_version_id = private_editing.id
        session.flush()
        SyncVersionUsage().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=private_editing.id,
            body_markdown=f"![pixel]({asset.logical_reference})" * 3,
        )

        unmasked = repository.get_page_asset_usage(
            workspace_id, page.id, asset.asset_id
        )
        assert unmasked is not None
        assert unmasked.latest_draft_reference_count == 3

        [listed] = repository.list_page_usage(workspace_id, page.id)
        assert listed.latest_draft_reference_count == 3
        assert listed.usage_token == unmasked.usage_token
