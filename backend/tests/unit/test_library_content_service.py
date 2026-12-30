import hashlib
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from backend.library_media import LibraryBlobCandidate, RegisterLibraryBlob
from backend.library_media.adapters.sqlalchemy import SqlAlchemyLibraryBlobRepository
from backend.library_media.domain import LibraryBlobRecord
from backend.media.adapters.sqlalchemy import SqlAlchemyMediaInstallJournal
from backend.media.adapters.sqlalchemy.quota import SqlAlchemyPhysicalQuota
from backend.media.adapters.sqlalchemy.repository import SqlAlchemyMediaRepository
from backend.media.application import InstallValidatedBlob
from backend.media.domain import (
    BlobEpoch,
    BlobReference,
    Sha256Digest,
    WorkspaceBlobIdentity,
)
from backend.models.library import (
    LibraryArtifact,
    LibraryArtifactConversionDetail,
    LibraryAttempt,
    LibraryAttemptConversionDetail,
    LibraryItem,
    LibraryItemVersion,
    LibraryRun,
    LibraryRunConversionDetail,
)
from backend.models.media import SecurityBlockedBlobRow
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.services.library.blob_storage import FilesystemLibraryBlobStore
from backend.services.library.content_service import (
    LibraryByteRangeError,
    LibraryContentIntegrityError,
    LibraryContentService,
    LibraryOriginalUnavailableError,
    _opaque_library_etag,
    parse_http_byte_range,
    safe_download_filename,
    safe_media_type,
)
from backend.services.read_errors import ReadNotFoundError, RejectedByPolicyError
from backend.tests.utils.library_blobs import put_library_bytes


def _system_actor() -> ActorContext:
    return ActorContext(actor_kind="system", actor_id="library-content-test")


def _workspace_id(session) -> UUID:
    workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
    assert workspace is not None
    return workspace.id


def _blob_repository(session) -> SqlAlchemyLibraryBlobRepository:
    return SqlAlchemyLibraryBlobRepository(
        session,
        media_repository=SqlAlchemyMediaRepository(session),
        physical_quota=SqlAlchemyPhysicalQuota(session),
    )


@pytest.fixture
def store(tmp_path):
    return FilesystemLibraryBlobStore(tmp_path / "library")


@pytest.fixture
def service(store):
    return LibraryContentService(
        store_for=lambda _workspace_id: store,
        blob_repository_factory=_blob_repository,
    )


def _block_blob(session, reference: BlobReference) -> None:
    session.add(
        SecurityBlockedBlobRow(
            workspace_id=reference.workspace_id,
            blob_id=reference.blob_id,
            blob_epoch=reference.epoch.value,
            generation=1,
            state="quarantined",
            reason_code="unit_test_block",
        )
    )
    session.flush()


def _seed_source(
    session,
    store: FilesystemLibraryBlobStore,
    *,
    workspace_id: UUID,
    content: bytes = b"0123456789",
    filename: str = "report.pdf",
    media_type: str = "application/pdf",
    trust_level: str = "trusted",
    lifecycle_status: str = "ready",
) -> tuple[LibraryItem, LibraryItemVersion, LibraryBlobRecord]:
    stored = put_library_bytes(store, content, workspace_id=workspace_id)
    blob = RegisterLibraryBlob().execute(
        _blob_repository(session),
        LibraryBlobCandidate(
            workspace_id=workspace_id,
            sha256=Sha256Digest(stored.sha256),
            byte_size=stored.byte_size,
            storage_key=stored.storage_key,
            media_type=media_type,
            format_id="pdf",
            detector_id="test",
            metadata={},
        ),
    )
    item = LibraryItem(
        workspace_id=workspace_id,
        connector_type="manual_upload",
        format_hint="pdf",
        uri=f"upload://{workspace_id}/{uuid4()}",
        title=filename,
        metadata_json={},
        trust_level=trust_level,
        lifecycle_status=lifecycle_status,
    )
    session.add(item)
    session.flush()
    version = LibraryItemVersion(
        workspace_id=workspace_id,
        library_item_id=item.id,
        version_no=1,
        content_hash=stored.sha256,
        raw_storage_ref=None,
        source_blob_workspace_id=blob.reference.workspace_id,
        source_blob_id=blob.reference.blob_id,
        source_blob_epoch=blob.reference.epoch.value,
        original_filename=filename,
        declared_media_type="application/octet-stream",
        detected_media_type=media_type,
        format_id="pdf",
        byte_size=stored.byte_size,
        detection_json={"source": "test"},
        processing_status="ready",
    )
    session.add(version)
    session.flush()
    item.current_version_id = version.id
    item.current_ready_version_id = version.id
    session.flush()
    return item, version, blob


@pytest.fixture
def artifact(session_factory, store):
    with session_factory() as session:
        workspace_id = _workspace_id(session)
    content = b"derived text"
    installed = InstallValidatedBlob(
        stager=store,
        publisher=store,
        deleter=store,
        layout=store,
        journal=SqlAlchemyMediaInstallJournal(session_factory),
    ).execute(
        workspace_id=workspace_id,
        actor_id=uuid4(),
        session_key="library:test-artifact",
        idempotency_key=f"library:test-artifact:{uuid4()}",
        content=content,
        max_bytes=1024,
        canonical_media_type="text/plain",
        format_id="derived-preview",
        detector_id="library-conversion-output",
        detector_version="1",
        registry_version="test-registry-v1",
        validation_schema_version="test-schema-v1",
    )
    with session_factory.begin() as session:
        _item, version, _source_blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            content=b"source",
            filename="source.txt",
            media_type="text/plain",
        )
        run = LibraryRun(
            workspace_id=version.workspace_id,
            library_item_version_id=version.id,
            stage="conversion",
            run_seq=1,
            reason="initial",
            status="completed",
            requested_by_actor_type="user",
            requested_by_actor_id=uuid4(),
            provider_chain_json=[],
            policy_revision="test-policy",
            output_schema_version="test-output-v1",
            idempotency_key=f"initial:{version.id}",
        )
        run.conversion_detail = LibraryRunConversionDetail(
            error_fallback_matrix_json={},
            per_provider_budget_json={},
            total_budget_json={},
        )
        session.add(run)
        session.flush()
        attempt = LibraryAttempt(
            workspace_id=version.workspace_id,
            run_id=run.id,
            library_item_version_id=version.id,
            stage="conversion",
            provider_id="test.converter",
            provider_version="1",
            provider_spi_version="1",
            config_hash="a" * 64,
            input_sha256=version.content_hash,
            output_schema_version="test-output-v1",
            status="completed",
            chain_index=0,
            transport_retry_count=0,
            execution_generation=1,
            provenance_json={},
            metrics_json={},
            warnings_json=[],
        )
        attempt.conversion_detail = LibraryAttemptConversionDetail(
            manual_retry_disposition=None,
            disposition_reason=None,
        )
        session.add(attempt)
        session.flush()
        artifact = LibraryArtifact(
            workspace_id=version.workspace_id,
            library_item_version_id=version.id,
            attempt_id=attempt.id,
            stage="conversion",
            blob_workspace_id=installed.reference.workspace_id,
            blob_id=installed.reference.blob_id,
            blob_epoch=installed.reference.epoch.value,
            role="preview",
            kind="text",
            media_type="text/plain",
            content_sha256=installed.sha256.value,
            byte_size=installed.byte_size,
            ordinal=0,
        )
        artifact.conversion_detail = LibraryArtifactConversionDetail(
            is_complete=True,
            sanitizer_version="test",
            extraction_method="test.converter",
            index_text=content.decode(),
            location_model={"filename": "preview.txt"},
        )
        session.add(artifact)
        session.flush()
        version.selected_conversion_attempt_id = attempt.id
        return artifact


def _resolve(service, session, version, actor=None):
    return service.resolve_original(
        session=session,
        workspace_id=version.workspace_id,
        library_item_id=version.library_item_id,
        version_id=version.id,
        actor=actor or _system_actor(),
    )


def test_resolve_original_sanitizes_download_metadata(
    session_factory,
    store,
    service,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, _blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            filename='folder\\quarterly; "report".PDF',
            media_type="Application/PDF; reflected=parameter",
        )

        result = _resolve(service, session, version)

        assert result.filename == "quarterly_ _report_.PDF"
        assert result.media_type == "application/pdf"


def test_library_etag_changes_with_authorization_association_and_incarnation(
    session_factory,
    store,
    service,
):
    shared_content = b"same immutable content"

    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        first_item, first_version, blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            content=shared_content,
        )
        _second_item, second_version, _same_blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            content=shared_content,
        )
        first = _resolve(service, session, first_version)
        other_actor = _resolve(
            service,
            session,
            first_version,
            ActorContext(actor_kind="system", actor_id="other-system"),
        )
        other_association = _resolve(service, session, second_version)
        next_incarnation = _opaque_library_etag(
            content_kind="original",
            actor=_system_actor(),
            membership_role=None,
            workspace_id=workspace_id,
            library_item_id=first_item.id,
            version_id=first_version.id,
            artifact_id=None,
            lifecycle_status=first_item.lifecycle_status,
            trust_level=first_item.trust_level,
            blob=BlobReference(
                workspace_id=blob.reference.workspace_id,
                blob_id=blob.reference.blob_id,
                epoch=BlobEpoch(blob.reference.epoch.value + 1),
            ),
        )

    assert first.etag != other_actor.etag
    assert first.etag != other_association.etag
    assert first.etag != next_incarnation
    assert hashlib.sha256(shared_content).hexdigest() not in first.etag


def test_resolve_artifact_hides_foreign_workspace_artifact(
    session_factory,
    service,
    artifact,
):
    with session_factory.begin() as session:
        foreign_workspace = Workspace(
            slug="library-content-foreign",
            title="Library content foreign",
            name="Library content foreign",
        )
        session.add(foreign_workspace)
        session.flush()

        with pytest.raises(ReadNotFoundError) as denied:
            service.resolve_artifact(
                session=session,
                workspace_id=foreign_workspace.id,
                artifact_id=artifact.id,
                actor=_system_actor(),
            )

        assert denied.value.error_code == "not_found"


def test_library_original_and_dedupe_fail_closed_for_security_blocker(
    session_factory,
    store,
    service,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
        )
        _block_blob(session, blob.reference)

        repository = _blob_repository(session)
        assert repository.get(blob.reference) is None
        with pytest.raises(ValueError):
            repository.find(WorkspaceBlobIdentity(workspace_id, blob.sha256))
        with pytest.raises(ReadNotFoundError):
            _resolve(service, session, version)


def test_library_artifact_read_fails_closed_for_security_blocker(
    session_factory,
    service,
    artifact,
):
    with session_factory.begin() as session:
        reference = BlobReference(
            workspace_id=artifact.blob_workspace_id,
            blob_id=artifact.blob_id,
            epoch=BlobEpoch(artifact.blob_epoch),
        )
        _block_blob(session, reference)

        with pytest.raises(ReadNotFoundError):
            service.resolve_artifact(
                session=session,
                workspace_id=artifact.workspace_id,
                artifact_id=artifact.id,
                actor=_system_actor(),
            )


def test_resolve_original_distinguishes_no_preserved_original_from_not_found(
    session_factory,
    store,
    service,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, _blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
        )
        version.raw_storage_ref = "legacy://unused"
        version.source_blob_workspace_id = None
        version.source_blob_id = None
        version.source_blob_epoch = None
        session.flush()

        with pytest.raises(LibraryOriginalUnavailableError) as excinfo:
            _resolve(service, session, version)
        assert excinfo.value.error_code == "library_original_unavailable"


def test_resolve_original_rechecks_workspace_access(
    session_factory,
    store,
    service,
    mcp_default_actor,
):
    actor = mcp_default_actor(
        actor_id="library-cross-workspace-pat",
        scopes=("mcp:read",),
    )
    with session_factory.begin() as session:
        workspace = Workspace(
            slug="library-content-other",
            title="Library content other",
            name="Library content other",
        )
        session.add(workspace)
        session.flush()
        workspace_id = workspace.id
        _item, version, _blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
        )

        with pytest.raises(PermissionError):
            _resolve(service, session, version, actor)


def test_resolve_original_hides_archived_item(session_factory, store, service):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, _blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            lifecycle_status="archived",
        )

        with pytest.raises(ReadNotFoundError):
            _resolve(service, session, version)


def test_resolve_original_enforces_restricted_trust_policy(
    session_factory,
    store,
    service,
    mcp_default_actor,
):
    viewer_pat = mcp_default_actor(
        actor_id="restricted-library-viewer-pat",
        scopes=("mcp:read",),
        role="viewer",
    )
    owner_pat = mcp_default_actor(
        actor_id="restricted-library-owner-pat",
        scopes=("mcp:read",),
    )
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, _blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            trust_level="restricted",
        )

        with pytest.raises(RejectedByPolicyError) as denied:
            _resolve(service, session, version, viewer_pat)
        assert denied.value.error_code == "restricted_library_denied"

        permitted = _resolve(service, session, version, owner_pat)
        assert permitted.version_id == version.id


@pytest.mark.parametrize("corruption", ["hash", "size"])
def test_resolve_original_rejects_persisted_blob_identity_conflicts(
    session_factory,
    store,
    service,
    corruption,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
        )
        if corruption == "hash":
            version.content_hash = "f" * 64
        else:
            version.byte_size = blob.byte_size + 1
        with pytest.raises(LibraryContentIntegrityError):
            _resolve(service, session, version)


def test_resolve_original_detects_corrupted_bytes_before_return(
    session_factory,
    store,
    service,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _item, version, blob = _seed_source(
            session,
            store,
            workspace_id=workspace_id,
            content=b"good",
        )
        store.path_for_key(blob.storage_key).write_bytes(b"evil")

        with pytest.raises(LibraryContentIntegrityError):
            _resolve(service, session, version)


def test_parse_http_byte_range_clamps_explicit_end():
    result = parse_http_byte_range("BYTES=1-999", complete_length=10)

    assert result is not None
    assert (result.start, result.end) == (1, 9)


@pytest.mark.parametrize("header", ["bytes=-", "bytes=0 -1"])
def test_parse_http_byte_range_rejects_invalid_ranges(header):
    with pytest.raises(LibraryByteRangeError) as error:
        parse_http_byte_range(header, complete_length=10)

    assert error.value.complete_length == 10


def test_parse_http_byte_range_rejects_empty_resource():
    with pytest.raises(LibraryByteRangeError) as empty_error:
        parse_http_byte_range("bytes=0-0", complete_length=0)
    assert empty_error.value.complete_length == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("CON.txt", "library-aaaaaaaaaaaa.bin"),
        ("line\r\nbreak.txt", "line_break.txt"),
    ],
)
def test_safe_download_filename_never_reflects_path_or_header_characters(
    value,
    expected,
):
    assert safe_download_filename(value, sha256="a" * 64) == expected


def test_safe_media_type_rejects_header_injection():
    assert safe_media_type("text/plain\r\nX-Evil: yes") == "application/octet-stream"
