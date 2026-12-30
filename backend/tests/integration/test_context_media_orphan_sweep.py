"""Context media orphan discovery, retention, and garbage collection."""

from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from backend.context_media.adapters.sqlalchemy import SqlAlchemyContextMediaRepository
from backend.context_media.application import RegisterMediaAsset, SyncVersionUsage
from backend.context_media.domain import ActorIdentity
from backend.models.context import ContextPageVersion
from backend.models.context_media import (
    ContextMediaAsset,
    ContextMediaGcCandidate,
    ContextMediaLogicalCharge,
    ContextMediaUploadRequest,
)
from backend.models.workspace import Workspace
from backend.services.context.media_orphan_sweep import (
    ContextMediaOrphanSweepService,
    list_orphans,
)
from backend.spi.types import ActorContext
from backend.tests.integration.test_context_media_repository import (
    NOW,
    _candidate,
    _seed_page,
    _seed_shared_image,
)


def _seed_upload(session, *, close=True):
    actor = ActorIdentity("human", str(uuid4()))
    workspace_id = session.scalar(select(Workspace.id).limit(1))
    page, version = _seed_page(session, workspace_id, actor)
    blob, inspection_id = _seed_shared_image(session, workspace_id)
    asset = RegisterMediaAsset().execute(
        SqlAlchemyContextMediaRepository(session),
        _candidate(workspace_id, page.id, version.id, blob, inspection_id, actor),
        now=NOW,
    )
    # The adapter defaults created_at to wall time, independent of registration time.
    _asset_row(session, workspace_id, asset.asset_id).created_at = NOW
    if close:
        version.version_status = "closed"
    session.flush()
    return page, version, asset


def _orphans(session, workspace_id):
    return list_orphans(
        session, actor=ActorContext("system", "sweep-test"), workspace_id=workspace_id
    )


def _sweep(session, workspace_id, hours, now):
    return ContextMediaOrphanSweepService(SqlAlchemyContextMediaRepository).sweep(
        session, workspace_id=workspace_id, retention_hours=hours, now=now
    )


def _gc_candidate(session, workspace_id, asset_id):
    return session.scalar(
        select(ContextMediaGcCandidate).where(
            ContextMediaGcCandidate.workspace_id == workspace_id,
            ContextMediaGcCandidate.asset_id == asset_id,
        )
    )


def _asset_row(session, workspace_id, asset_id):
    return session.get(
        ContextMediaAsset, {"workspace_id": workspace_id, "id": asset_id}
    )


def _assert_fully_drained(session, workspace_id, asset_id) -> None:
    assert _asset_row(session, workspace_id, asset_id) is None
    assert _gc_candidate(session, workspace_id, asset_id) is None


def test_page_bound_asset_with_no_surviving_usage_is_reclaimed(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        page, version, asset = _seed_upload(session)
        workspace_id = asset.workspace_id
        repository = SqlAlchemyContextMediaRepository(session)
        page.latest_draft_version_id = version.id
        session.flush()
        SyncVersionUsage().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=version.id,
            body_markdown=f"![pixel]({asset.logical_reference})",
        )
        assert not _orphans(session, workspace_id)

        # The user edits the draft again and removes the image.
        SyncVersionUsage().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=version.id,
            body_markdown="no image here",
        )
        assert [item.asset_id for item in _orphans(session, workspace_id)] == [
            asset.asset_id
        ]
        result = _sweep(session, workspace_id, 1, NOW + timedelta(hours=2))
        assert result.reclaimed_count == result.drained_count == 1


def test_page_bound_asset_referenced_by_a_superseded_version_is_not_reclaimed(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        page, version, asset = _seed_upload(session)
        workspace_id = asset.workspace_id
        repository = SqlAlchemyContextMediaRepository(session)
        SyncVersionUsage().execute(
            repository,
            workspace_id=workspace_id,
            page_id=page.id,
            page_version_id=version.id,
            body_markdown=f"![pixel]({asset.logical_reference})",
        )
        # A newer draft version supersedes version and drops the image --
        # version's usage row is untouched, so it becomes purely
        # historical rather than disappearing.
        version_2 = ContextPageVersion(
            id=uuid4(),
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=2,
            body_md="",
            content_hash="1" * 64,
            actor_type="human",
            actor_id=None,
            version_status="draft",
            created_by_actor_kind="human",
            created_by_actor_id=str(uuid4()),
        )
        session.add(version_2)
        session.flush()
        page.latest_draft_version_id = version_2.id
        session.flush()
        usage = repository.get_page_asset_usage(workspace_id, page.id, asset.asset_id)
        assert usage.latest_draft_reference_count == 0
        assert usage.historical_reference_count == 1
        assert not _orphans(session, workspace_id)
        _sweep(session, workspace_id, 1, NOW + timedelta(hours=2))

    with session_factory.begin() as session:
        row = _asset_row(session, workspace_id, asset.asset_id)
        assert row is not None and row.association_state == "active"


def test_open_editing_upload_is_protected_without_age_limit(session_factory) -> None:
    with session_factory.begin() as session:
        page, version, asset = _seed_upload(session, close=False)
        workspace_id = asset.workspace_id
        # A separate visible head does not remove protection of the upload's
        # own shared draft (the page-first pointer shape).
        visible = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=2,
            body_md="visible",
            content_hash="1" * 64,
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="other",
            version_status="draft",
        )
        session.add(visible)
        session.flush()
        page.latest_draft_version_id = visible.id
        session.flush()
        future = NOW + timedelta(days=3650)
        assert not _orphans(session, workspace_id)
        result = _sweep(session, workspace_id, 1, future)
        assert result.inspected_count == 0
        row = _asset_row(session, workspace_id, asset.asset_id)
        assert row.association_state == "active"

        version.version_status = "closed"
        session.flush()
        orphans = _orphans(session, workspace_id)
        assert [(item.asset_id, item.page_id) for item in orphans] == [
            (asset.asset_id, page.id)
        ]
        assert orphans[0].orphaned_since == NOW
        first = _sweep(session, workspace_id, 1, future)
        assert first.reclaimed_count == first.drained_count == 1
        second = _sweep(session, workspace_id, 1, future)
        assert second.reclaimed_count == second.drained_count == 0
        _assert_fully_drained(session, workspace_id, asset.asset_id)


def test_zero_retention_disables_reclamation_but_not_visibility(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        _, _, asset = _seed_upload(session)
        result = _sweep(session, asset.workspace_id, 0, NOW + timedelta(days=3650))
        assert result.inspected_count == result.reclaimed_count == 0
        assert [item.asset_id for item in _orphans(session, asset.workspace_id)] == [
            asset.asset_id
        ]


def test_retention_boundary_is_inclusive(session_factory) -> None:
    with session_factory.begin() as session:
        _, _, asset = _seed_upload(session)
        workspace_id = asset.workspace_id
        boundary = NOW + timedelta(hours=24)
        just_under = _sweep(session, workspace_id, 24, boundary - timedelta(seconds=1))
        assert just_under.reclaimed_count == 0
        row = _asset_row(session, workspace_id, asset.asset_id)
        assert row.association_state == "active"

        at_boundary = _sweep(session, workspace_id, 24, boundary)
        assert at_boundary.reclaimed_count == at_boundary.drained_count == 1

    with session_factory.begin() as session:
        _assert_fully_drained(session, workspace_id, asset.asset_id)


def test_drain_removes_an_upload_request_marker_too(session_factory) -> None:
    with session_factory.begin() as session:
        page, version, asset = _seed_upload(session)
        workspace_id = asset.workspace_id
        asset_id = asset.asset_id
        actor = asset.created_by
        session.add(
            ContextMediaUploadRequest(
                workspace_id=workspace_id,
                marker_uuid=asset_id,
                page_id=page.id,
                editing_version_id=version.id,
                asset_id=asset_id,
                sha256="a" * 64,
                actor_kind=actor.kind,
                actor_id=actor.id,
                created_at=NOW,
            )
        )

    with session_factory.begin() as session:
        _sweep(session, workspace_id, 1, NOW + timedelta(hours=2))

    with session_factory.begin() as session:
        _assert_fully_drained(session, workspace_id, asset_id)
        assert session.get(ContextMediaUploadRequest, (workspace_id, asset_id)) is None


def test_reupload_with_the_same_marker_is_not_bricked_by_a_drained_asset(
    session_factory,
) -> None:
    with session_factory.begin() as session:
        page, _, asset = _seed_upload(session)
        workspace_id = asset.workspace_id
        marker_uuid = asset.asset_id
        actor = asset.created_by

    with session_factory.begin() as session:
        _sweep(session, workspace_id, 1, NOW + timedelta(hours=2))

    charges = select(ContextMediaLogicalCharge).where(
        ContextMediaLogicalCharge.workspace_id == workspace_id,
        ContextMediaLogicalCharge.asset_id == marker_uuid,
    )
    with session_factory.begin() as session:
        _assert_fully_drained(session, workspace_id, marker_uuid)
        assert session.scalar(charges).state == "released"
        # A new upload must target a new, currently open version.
        editing = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=2,
            body_md="",
            content_hash="2" * 64,
            actor_type="human",
            created_by_actor_kind=actor.kind,
            created_by_actor_id=actor.id,
            version_status="draft",
        )
        session.add(editing)
        session.flush()
        upload = _candidate(
            workspace_id, page.id, editing.id, asset.blob, asset.inspection_id, actor
        )
        RegisterMediaAsset().execute(
            SqlAlchemyContextMediaRepository(session),
            replace(upload, asset_id=marker_uuid),
            now=NOW,
        )

    with session_factory.begin() as session:
        row = _asset_row(session, workspace_id, marker_uuid)
        assert row is not None and row.association_state == "active"
        charge = session.scalar(charges)
        assert charge.state == "charged"
        assert charge.released_at is None
