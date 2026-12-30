import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.models.audit import AuditEvent
from backend.models.job import Job
from backend.models.library import (
    LibraryArtifact,
    LibraryAttempt,
    LibraryItem,
    LibraryItemVersion,
    LibraryRun,
)
from backend.models.tree import WorkspaceTreeNode
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.library.extraction_service import (
    ExtractionError,
    ExtractionService,
)
from backend.services.library.service import LibraryService


@pytest.fixture
def extraction_service(media_installer_factory):
    return ExtractionService(media_installer_factory=media_installer_factory)


def _register(session, workspace, text):
    return LibraryService().register_library_item(
        session=session,
        workspace_id=workspace.id,
        canonical_uri="https://example.com/extract",
        raw_text=text,
    )


def test_untitled_long_uri_survives_registration_and_worker_tree_recreation(
    session_factory, extraction_service,
):
    long_uri = "https://example.com/" + "a" * 300
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        result = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri=long_uri,
            title=None,
            format_hint="markdown",
            raw_text="Body",
        )
        node = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.target_kind == "library_item",
                WorkspaceTreeNode.target_id == result.library_item.id,
            )
        )
        assert node.title == long_uri[:256]
        # A legacy source may have no placement; the worker has its own
        # recreation path and cannot rely on registration already fixing it.
        session.delete(node)
        session.flush()
        extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=result.version.id,
        )
        session.flush()
        recreated = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.target_id == result.library_item.id,
            )
        )
        assert 1 <= len(recreated.title) <= 256
        assert result.library_item.title is None
        assert result.library_item.uri == long_uri


def test_extraction_creates_text_artifact_and_completes_job(
    session_factory, extraction_service,
):
    queue = extraction_service.job_queue
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/extract",
            title="Extract",
            format_hint="markdown",
            raw_text="# Extract\n\nBody",
        )
        claimed = queue.claim_next(session=session, workspace_id=workspace.id)
        artifact = extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
            job=claimed,
        )
        second = extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        assert artifact.id == second.id

    with session_factory.begin() as session:
        stored_artifact = session.get(LibraryArtifact, artifact.id)
        job = session.get(Job, registration.extraction_job.id)
        assert len(session.scalars(select(LibraryArtifact)).all()) == 1
        assert stored_artifact.conversion_detail.index_text == "# Extract\n\nBody"

    assert (
        stored_artifact.content_sha256
        == hashlib.sha256(b"# Extract\n\nBody").hexdigest()
    )
    assert job.status == "completed"


def test_mark_version_failed_skips_completed_version(
    session_factory, extraction_service,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = _register(session, workspace, "completed body")
        extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        extraction_service.mark_version_failed(
            session=session,
            library_item_version_id=registration.version.id,
            error="stale failure",
        )

    with session_factory.begin() as session:
        version = session.get(LibraryItemVersion, registration.version.id)
        source = session.get(LibraryItem, registration.library_item.id)
        failed_audit = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "library.extraction.failed")
        )

    assert version.processing_status == "completed"
    assert source.lifecycle_status == "ready"
    assert failed_audit is None


def test_extraction_failure_marks_claimed_job_failed(
    session_factory, extraction_service,
):
    queue = extraction_service.job_queue
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/missing",
            title="Missing",
            raw_storage_ref="missing://raw",
        )
        claimed = queue.claim_next(session=session, workspace_id=workspace.id)
        with pytest.raises(ExtractionError):
            extraction_service.extract_library_item_version(
                session=session,
                library_item_version_id=registration.version.id,
                job=claimed,
            )

    with session_factory.begin() as session:
        job = session.get(Job, registration.extraction_job.id)
    assert job.status == "failed"
    assert job.retry_count == 1


def test_failed_newer_version_preserves_previous_ready_version(
    session_factory, extraction_service,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        first = _register(session, workspace, "first ready body")
        extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=first.version.id,
        )
        second = _register(session, workspace, "new pending body")
        extraction_service.mark_version_failed(
            session=session,
            library_item_version_id=second.version.id,
            error="new source failed",
        )

    with session_factory.begin() as session:
        source = session.get(LibraryItem, first.library_item.id)
        first_version = session.get(LibraryItemVersion, first.version.id)
        second_version = session.get(LibraryItemVersion, second.version.id)

    assert source.current_ready_version_id == first_version.id
    assert source.lifecycle_status == "ready"
    assert first_version.processing_status == "completed"
    assert second_version.processing_status == "failed"


def test_late_older_success_cannot_replace_newer_ready_with_stale_identity(
    session_factory, extraction_service,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        first = _register(session, workspace, "older body")
        second = _register(session, workspace, "newer body")
        item_id = first.library_item.id
        first_version_id = first.version.id
        second_version_id = second.version.id

    with session_factory() as stale_session:
        stale_item = stale_session.get(LibraryItem, item_id)
        assert stale_item.current_ready_version_id is None
        stale_session.commit()

        with session_factory.begin() as winner_session:
            extraction_service.extract_library_item_version(
                session=winner_session,
                library_item_version_id=second_version_id,
            )

        with stale_session.begin():
            extraction_service.extract_library_item_version(
                session=stale_session,
                library_item_version_id=first_version_id,
            )
    with session_factory() as session:
        source = session.get(LibraryItem, item_id)
        first_version = session.get(LibraryItemVersion, first_version_id)
        assert source.current_ready_version_id == second_version_id
        assert first_version.processing_status == "completed"


def test_success_does_not_resurrect_excluded_lifecycle(
    session_factory, extraction_service,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = _register(session, workspace, "body")
        registration.library_item.lifecycle_status = "archived"
        extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )

    with session_factory.begin() as session:
        source = session.get(LibraryItem, registration.library_item.id)
        version = session.get(LibraryItemVersion, registration.version.id)
        embed_job = session.scalar(select(Job).where(Job.job_type == "embed"))

    assert source.lifecycle_status == "archived"
    assert source.current_ready_version_id == version.id
    assert version.processing_status == "completed"
    assert embed_job is None


def test_idempotent_legacy_retry_does_not_overwrite_selected_conversion_state(
    session_factory, extraction_service,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = _register(session, workspace, "legacy body")
        legacy_artifact = extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        run = LibraryRun(
            workspace_id=workspace.id,
            library_item_version_id=registration.version.id,
            stage="conversion",
            run_seq=2,
            reason="initial",
            status="completed",
            provider_chain_json=[],
            policy_revision="test-policy",
            output_schema_version="1",
            idempotency_key=f"selected:{registration.version.id}",
        )
        session.add(run)
        session.flush()
        attempt = LibraryAttempt(
            workspace_id=workspace.id,
            run_id=run.id,
            library_item_version_id=registration.version.id,
            stage="conversion",
            provider_id="test.converter",
            provider_version="1.0.0",
            provider_spi_version="1",
            config_hash="test-config",
            input_sha256=registration.version.content_hash,
            output_schema_version="1",
            status="completed",
            chain_index=0,
        )
        session.add(attempt)
        session.flush()
        selected_artifact = LibraryArtifact(
            workspace_id=workspace.id,
            library_item_version_id=registration.version.id,
            attempt_id=attempt.id,
            stage="conversion",
            blob_workspace_id=workspace.id,
            blob_id=uuid4(),
            blob_epoch=1,
            role="markdown",
            kind="markdown",
            media_type="text/markdown",
            content_sha256="a" * 64,
            byte_size=15,
            ordinal=0,
        )
        session.add(selected_artifact)
        session.flush()
        registration.version.selected_conversion_attempt_id = attempt.id
        registration.version.processing_status = "ready"
        registration.version.extraction_summary = "owned by conversion"
        session.flush()

        retried = extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        assert retried.id == selected_artifact.id

    with session_factory.begin() as session:
        version = session.get(LibraryItemVersion, registration.version.id)
        assert set(session.scalars(select(LibraryArtifact.id))) == {
            legacy_artifact.id, selected_artifact.id,
        }
    assert version.selected_conversion_attempt_id == attempt.id
    assert version.processing_status == "ready"
    assert version.extraction_summary == "owned by conversion"
