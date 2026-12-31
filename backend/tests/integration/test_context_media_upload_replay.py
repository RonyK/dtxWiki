from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from backend.app.container import assemble
from backend.app.db import make_engine, make_session_factory
from backend.app.settings import Settings
from backend.context_media.domain import (
    CONTEXT_MEDIA_POLICY_REVISION,
    ContextMediaNotFoundError,
)
from backend.media.ports.contracts import IdempotencyConflictError
from backend.models import Base
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.context_media import (
    ContextMediaAsset,
    ContextMediaLogicalCharge,
    ContextMediaLogicalQuotaUsage,
    ContextMediaUploadRequest,
)
from backend.models.media import (
    BlobIncarnationRow,
    MediaInstallRequest,
    MediaPhysicalCharge,
    MediaStagingLease,
    StoredBlobInspectionRow,
    StoredBlobRow,
    WorkspaceMediaQuotaUsage,
)
from backend.models.workspace import Workspace
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context.image_ingest import (
    ContextImageIngestCommand,
    ContextImageIngestService,
)
from backend.services.context.image_validation import validate_context_image
from backend.services.context.media_upload import ContextMediaUploadService
from backend.services.context.page_service import PageService
from backend.tests.integration.test_context_media_api import PNG_BYTES

ACTOR_ID = "00000000-0000-0000-0000-000000000010"
MAX_BYTES = 1_000_000

LEDGER_MODELS = (
    ContextPage,
    ContextPageVersion,
    ContextMediaAsset,
    ContextMediaUploadRequest,
    ContextMediaLogicalCharge,
    ContextMediaLogicalQuotaUsage,
    StoredBlobRow,
    BlobIncarnationRow,
    StoredBlobInspectionRow,
    MediaPhysicalCharge,
    MediaStagingLease,
    MediaInstallRequest,
    WorkspaceMediaQuotaUsage,
)


def _build_service(session_factory, tmp_path):
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="context-media-replay-secret",
        library_blob_root=str(tmp_path / "library"),
    )
    container = assemble(settings, session_factory=session_factory)
    return container.get_services()


def _draft_upload(session_factory, tmp_path):
    services = _build_service(session_factory, tmp_path)
    service = services.context_media_upload
    with session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        assert workspace_id is not None
        page = ContextPage(
            workspace_id=workspace_id,
            slug=f"replay-{uuid4().hex}",
            title="Replay",
            page_type="overview",
        )
        session.add(page)
        session.flush()
        version = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=1,
            body_md="",
            content_hash="0" * 64,
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="draft",
        )
        session.add(version)
        session.flush()
    return service, _upload_arguments(
        session_factory=session_factory,
        workspace_id=workspace_id,
        page_id=page.id,
        editing_version_id=version.id,
        marker_uuid=uuid4(),
    )


def _upload_arguments(
    *,
    session_factory,
    workspace_id: UUID,
    page_id: UUID,
    editing_version_id: UUID,
    marker_uuid: UUID,
) -> dict:
    return {
        "session_factory": session_factory,
        "workspace_id": workspace_id,
        "asset_id": marker_uuid,
        "original_filename": "canonical.png",
        "canonical_media_type": "image/png",
        "content": PNG_BYTES,
        "sha256": sha256(PNG_BYTES).hexdigest(),
        "page_id": page_id,
        "editing_version_id": editing_version_id,
        "actor_kind": "human",
        "actor_id": ACTOR_ID,
        "max_bytes": MAX_BYTES,
        "validated_image": validate_context_image(
            PNG_BYTES,
            declared_media_type="image/png",
        ),
        "policy_revision": CONTEXT_MEDIA_POLICY_REVISION,
    }


def _ledger_counts(session_factory) -> dict[type, int]:
    with session_factory() as session:
        return {
            model: session.scalar(select(func.count()).select_from(model))
            for model in LEDGER_MODELS
        }


def _residue_snapshot(session_factory, tmp_path: Path) -> tuple:
    with session_factory() as session:
        bindings = session.execute(select(ContextMediaUploadRequest.__table__)).all()
        assets = session.execute(select(ContextMediaAsset.__table__)).all()
        logical = session.execute(select(ContextMediaLogicalQuotaUsage.__table__)).all()
        physical = session.execute(select(WorkspaceMediaQuotaUsage.__table__)).all()
    return (
        bindings,
        assets,
        logical,
        physical,
        _ledger_counts(session_factory),
        _stored_files(tmp_path / "library"),
    )


def _stored_files(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    }


def test_exact_context_upload_replay_returns_same_asset_without_new_residue(
    session_factory,
    tmp_path,
) -> None:
    service, arguments = _draft_upload(session_factory, tmp_path)
    first = service.register(**arguments)
    before = _residue_snapshot(session_factory, tmp_path)

    replay = service.register(**arguments)

    assert first.reused is False
    assert replay.reused is True
    assert replay.asset == first.asset
    assert _residue_snapshot(session_factory, tmp_path) == before


def test_concurrent_identical_marker_has_one_first_success_and_one_reuse(
    tmp_path,
) -> None:
    database_url = (
        f"sqlite+pysqlite:///{(tmp_path / 'context-upload-race.sqlite').as_posix()}"
    )
    engine = make_engine(database_url)
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with session_factory.begin() as session:
        seed_default_workspace(session)
    service, arguments = _draft_upload(session_factory, tmp_path)
    workspace_id = arguments["workspace_id"]
    marker_uuid = arguments["asset_id"]
    start = Barrier(2, timeout=10)

    def upload():
        start.wait()
        return service.register(**arguments)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(upload) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]

        assert sorted(result.reused for result in results) == [False, True]
        assert results[0].asset == results[1].asset
        with session_factory() as session:
            assert session.get(ContextMediaUploadRequest, (workspace_id, marker_uuid))
            charge = session.scalar(
                select(ContextMediaLogicalCharge).where(
                    ContextMediaLogicalCharge.workspace_id == workspace_id,
                    ContextMediaLogicalCharge.asset_id == marker_uuid,
                )
            )
            assert charge.state == "charged"
            assert charge.byte_size == len(PNG_BYTES)
            usage = session.get(ContextMediaLogicalQuotaUsage, workspace_id)
            assert usage.charged_bytes == len(PNG_BYTES)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("original_filename", "different.png"),
        ("editing_version_id", UUID(int=1)),
        ("page_id", UUID(int=2)),
        ("policy_revision", "context-media-v2"),
        ("sha256", sha256(PNG_BYTES[:-1]).hexdigest()),
    ],
)
def test_context_upload_replay_fingerprint_mismatch_rejects_without_residue(
    session_factory,
    tmp_path,
    field,
    value,
) -> None:
    service, arguments = _draft_upload(session_factory, tmp_path)
    service.register(**arguments)
    before = _residue_snapshot(session_factory, tmp_path)

    with pytest.raises(ValueError):
        service.register(**{**arguments, field: value})

    assert _residue_snapshot(session_factory, tmp_path) == before


def test_upload_rejects_another_pages_starting_commit_before_install(
    session_factory,
    tmp_path,
) -> None:
    service, arguments = _draft_upload(session_factory, tmp_path)
    page_service = PageService(session_factory)
    other_page = _publish_upload_draft(page_service, _create_upload_draft(page_service))
    before = _residue_snapshot(session_factory, tmp_path)

    with pytest.raises(ContextMediaNotFoundError):
        service.register(
            **{
                **arguments,
                "editing_version_id": other_page.version_id,
                "start_from_version_id": other_page.version_id,
            }
        )

    assert _residue_snapshot(session_factory, tmp_path) == before


def _create_upload_draft(page_service):
    return page_service.create_page_first(
        "default",
        "human",
        ACTOR_ID,
        "browser_session",
        title="Image Upload",
        body_md=(
            "# Image Upload\n\nA page for an attachment.\n\n"
            "The body stays readable.\n\nAn image can go here.\n"
        ),
    )


def _publish_upload_draft(page_service, draft):
    preview = page_service.preview_context_merge(
        draft.id, draft.version_id, draft.workspace_id, actor_id=ACTOR_ID
    )
    return page_service.publish_draft(
        page_id=draft.id,
        version_id=draft.version_id,
        workspace_id=draft.workspace_id,
        reason="Publish while testing an upload",
        publish_despite_findings=False,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        expected_content_hash=draft.content_hash,
        expected_editing_revision=preview["editing_revision"],
        expected_published_version_id=preview["published_version_id"],
        result_hash=preview["result"]["result_hash"],
    ).page


def test_editing_submitted_during_install_attaches_to_current_slot(
    session_factory,
    tmp_path,
) -> None:
    services = _build_service(session_factory, tmp_path)
    page_service = PageService(
        session_factory,
        context_media_repository_factory=services.context_media_repository_factory,
    )
    original = _publish_upload_draft(page_service, _create_upload_draft(page_service))
    workspace_id = original.workspace_id

    def begin(source=None):
        return page_service.begin_context_edit(
            original.id,
            workspace_id,
            "human",
            ACTOR_ID,
            "browser_session",
            str(uuid4()),
            from_version_id=source,
        )

    def save(draft, body):
        return page_service.autosave_page(
            page_id=draft.id,
            workspace_id=workspace_id,
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor_provenance="browser_session",
            idempotency_key=str(uuid4()),
            version_id=draft.version_id,
            base_version_id=draft.version_id,
            base_content_hash=draft.content_hash,
            expected_editing_revision=draft.editing_revision,
            start_from_version_id=draft.start_from_version_id,
            title=draft.title,
            body_md=body,
        )

    seed = begin()
    head = _publish_upload_draft(
        page_service, save(seed, seed.body_md.replace("stays readable", "is published"))
    )
    draft = begin(original.version_id)
    draft = save(draft, draft.body_md.replace("can go here", "will go here"))
    competing = begin(head.version_id)
    competing = save(competing, competing.body_md.replace("A page", "A note"))
    marker_uuid = uuid4()
    inner_factory = services.durable_media_installer_factory

    class PublishDuringInstall:
        def __init__(self, inner) -> None:
            self._inner = inner

        def execute(self, **kwargs):
            available = self._inner.execute(**kwargs)
            _publish_upload_draft(page_service, competing)
            published = _publish_upload_draft(page_service, draft)
            assert published.version_id != draft.version_id
            return available

    ingest = ContextImageIngestService(
        ContextMediaUploadService(
            media_installer_factory=lambda factory, wid: PublishDuringInstall(
                inner_factory(factory, wid)
            ),
            logical_quota_factory=services.context_logical_quota_factory,
            context_media_repository_factory=services.context_media_repository_factory,
        )
    )
    result = ingest.ingest(
        session_factory=session_factory,
        command=ContextImageIngestCommand(
            workspace_id=workspace_id,
            marker_uuid=marker_uuid,
            filename="canonical.png",
            declared_media_type="image/png",
            content=PNG_BYTES,
            page_id=draft.id,
            editing_version_id=draft.version_id,
            actor_kind="human",
            actor_id=ACTOR_ID,
            policy_revision=CONTEXT_MEDIA_POLICY_REVISION,
        ),
    )
    assert result.asset_id == marker_uuid
    assert result.page_id == draft.id
    assert result.version_id != draft.version_id
    assert str(result.version_id) in result.content_url
    with session_factory() as session:
        asset = session.get(ContextMediaAsset, (workspace_id, marker_uuid))
        request = session.get(ContextMediaUploadRequest, (workspace_id, marker_uuid))
        destination = session.get(ContextPageVersion, result.version_id)
        page = session.get(ContextPage, draft.id)
        baseline = session.get(ContextPageVersion, draft.version_id)
        assert baseline.version_status == "closed"
        published = session.get(ContextPageVersion, page.current_published_version_id)
        assert "A note for an attachment." in published.body_md
        assert "An image will go here." in published.body_md
        assert destination.version_status == "draft"
        assert destination.parent_version_id == page.current_published_version_id
        assert destination.editing_revision == result.editing_revision
        assert destination.content_hash == result.content_hash
        assert asset.created_for_version_id == result.version_id
        assert request.editing_version_id == draft.version_id


class _FailFirstAssetAssociation:
    def __init__(self, delegate, state: dict[str, bool]) -> None:
        self._delegate = delegate
        self._state = state

    def add_asset(self, asset):
        if self._state["fail"]:
            self._state["fail"] = False
            raise RuntimeError("injected Context asset association failure")
        return self._delegate.add_asset(asset)

    def __getattr__(self, name):
        return getattr(self._delegate, name)


def test_association_failure_keeps_full_context_fingerprint_bound_before_retry(
    session_factory,
    tmp_path,
) -> None:
    services = _build_service(session_factory, tmp_path)
    page_service = PageService(
        session_factory,
        context_media_repository_factory=services.context_media_repository_factory,
    )
    published = _publish_upload_draft(page_service, _create_upload_draft(page_service))
    workspace_id = published.workspace_id
    state = {"fail": True}
    repository_factory = services.context_media_repository_factory

    def failing_repository_factory(transaction):
        return _FailFirstAssetAssociation(repository_factory(transaction), state)

    service = ContextMediaUploadService(
        media_installer_factory=services.durable_media_installer_factory,
        logical_quota_factory=services.context_logical_quota_factory,
        context_media_repository_factory=failing_repository_factory,
    )
    marker_uuid = uuid4()
    arguments = _upload_arguments(
        session_factory=session_factory,
        workspace_id=workspace_id,
        page_id=published.id,
        editing_version_id=published.version_id,
        marker_uuid=marker_uuid,
    )

    before_failure = _ledger_counts(session_factory)
    with pytest.raises(RuntimeError, match="association failure"):
        service.register(**arguments)

    failed = _ledger_counts(session_factory)
    association = (
        ContextMediaAsset,
        ContextMediaUploadRequest,
        ContextMediaLogicalCharge,
    )
    for model in (ContextPageVersion, *association):
        assert failed[model] == before_failure[model]
    assert failed[StoredBlobRow] == before_failure[StoredBlobRow] + 1
    files_after_failure = _stored_files(tmp_path / "library")
    assert len(files_after_failure) == 1
    # A retry after an upgrade must match the facts a released version stored.
    with session_factory() as session:
        facts = session.scalar(select(StoredBlobInspectionRow.metadata_json))
    assert facts["context_image_frame_count"] == 1
    assert facts["context_image_total_pixels"] == 1

    with pytest.raises(IdempotencyConflictError):
        service.register(**{**arguments, "original_filename": "changed.png"})

    assert _ledger_counts(session_factory) == failed
    assert _stored_files(tmp_path / "library") == files_after_failure

    attached = service.register(**arguments)
    assert not attached.reused
    assert attached.asset.created_for_version_id != published.version_id
    recovered = _ledger_counts(session_factory)
    for model in association:
        assert recovered[model] == failed[model] + 1
    for model in (
        StoredBlobRow,
        BlobIncarnationRow,
        StoredBlobInspectionRow,
        MediaPhysicalCharge,
        MediaInstallRequest,
    ):
        assert recovered[model] == failed[model]
    assert _stored_files(tmp_path / "library") == files_after_failure
    assert service.register(**arguments).asset == attached.asset


def test_old_revision_new_marker_rejects_without_any_residue_after_transition(
    session_factory,
    tmp_path,
) -> None:
    service, arguments = _draft_upload(session_factory, tmp_path)
    arguments["policy_revision"] = "context-mvp-v1"
    before = _residue_snapshot(session_factory, tmp_path)

    with pytest.raises(ValueError, match="^media_policy_changed$"):
        service.register(**arguments)

    assert _residue_snapshot(session_factory, tmp_path) == before
