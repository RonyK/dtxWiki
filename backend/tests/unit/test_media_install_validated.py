from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import pytest

from backend.media.application import InstallValidatedBlob
from backend.media.application.install_validated import MediaSourceIntegrityError
from backend.media.domain import (
    AvailableBlobRecord,
    BlobEpoch,
    BlobReference,
    Sha256Digest,
)
from backend.media.ports.contracts import StorageKey
from backend.media.ports.install import (
    PendingBlobInstall,
    PreparedBlobInstall,
    PreparedMediaOperation,
)
from backend.services.library_blob_storage import FilesystemLibraryBlobStore


class _Journal:
    def __init__(self) -> None:
        self.available = {}
        self.staging_admissions = 0
        self.recorded = []
        self.fail_prepare = False

    def find_available(self, workspace_id, digest):
        return self.available.get((workspace_id, digest.value))

    def resolve_install_blob(self, *, workspace_id, sha256, proposed_blob_id):
        existing = self.find_available(workspace_id, sha256)
        return (
            existing.reference
            if existing is not None
            else BlobReference(workspace_id, proposed_blob_id, BlobEpoch(1))
        )

    def prepare_operation(self, **kwargs) -> PreparedMediaOperation:
        candidate = kwargs["candidate"]
        existing = self.find_available(candidate.workspace_id, candidate.sha256)
        if existing is not None:
            return PreparedMediaOperation(reused=existing)
        self.staging_admissions += 1
        return PreparedMediaOperation(
            owns_staging=True,
            claim_fence=kwargs["now"],
        )

    def record_staged(self, staged, *, charge_id, operation_claim) -> None:
        self.recorded.append(staged)

    def prepare_install(
        self,
        *,
        candidate,
        proposed_blob_id,
        proposed_blob_epoch,
        operation_claim,
        **facts,
    ) -> PreparedBlobInstall:
        if self.fail_prepare:
            raise RuntimeError("simulated crash after staging was accounted")
        self.candidate = candidate
        pending = PendingBlobInstall(
            **facts,
            blob=BlobReference(
                candidate.workspace_id,
                proposed_blob_id,
                BlobEpoch(proposed_blob_epoch),
            ),
            inspection_id=uuid4(),
            sha256=candidate.sha256,
            byte_size=candidate.byte_size,
        )
        return PreparedBlobInstall(pending=pending)

    def complete_install(
        self,
        pending: PendingBlobInstall,
        *,
        publish,
        staging_deletion,
    ) -> AvailableBlobRecord:
        available = AvailableBlobRecord(
            reference=pending.blob,
            sha256=pending.sha256,
            byte_size=pending.byte_size,
            storage_key=pending.destination.value,
            canonical_media_type=self.candidate.canonical_media_type,
            inspection_id=pending.inspection_id,
        )
        self.available[(pending.blob.workspace_id, pending.sha256.value)] = available
        return available


class _BoundedReadStream(BytesIO):
    def read(self, size: int = -1) -> bytes:
        if size <= 0 or size > 64 * 1024:
            raise AssertionError("stream installer used an unbounded read")
        return super().read(size)


class _FailingReadStream(_BoundedReadStream):
    def read(self, size: int = -1) -> bytes:
        raise OSError("simulated staged-source read failure")


def _installer(tmp_path):
    store = FilesystemLibraryBlobStore(tmp_path / "media")
    journal = _Journal()
    installer = InstallValidatedBlob(
        stager=store,
        publisher=store,
        deleter=store,
        layout=store,
        journal=journal,
    )
    return installer, store, journal


def _execute_stream(
    installer,
    stream,
    *,
    workspace_id,
    expected_content: bytes,
    idempotency_key: str = "library:stream",
):
    return installer.execute_stream(
        workspace_id=workspace_id,
        actor_id=uuid4(),
        session_key="library:test-session",
        idempotency_key=idempotency_key,
        stream=stream,
        expected_sha256=sha256(expected_content).hexdigest(),
        expected_byte_size=len(expected_content),
        max_bytes=len(expected_content) + 100,
        canonical_media_type="text/plain",
        format_id="text",
        detector_id="test-detector",
        detector_version="1",
        registry_version="test-registry-v1",
        validation_schema_version="test-schema-v1",
    )


def test_stream_install_reads_bounded_chunks_and_reserves_exact_length(tmp_path):
    installer, store, journal = _installer(tmp_path)
    workspace_id = uuid4()
    content = b"bounded-media" * 10_001
    stream = _BoundedReadStream(content)

    available = _execute_stream(
        installer,
        stream,
        workspace_id=workspace_id,
        expected_content=content,
    )

    assert journal.recorded[0].byte_size == len(content)
    assert available.sha256 == Sha256Digest(sha256(content).hexdigest())
    assert available.byte_size == len(content)
    handle = store.open(StorageKey(available.storage_key))
    try:
        assert handle.read(len(content) + 1) == content
    finally:
        handle.close()
    assert not list(store.staging_root.rglob("*.stage"))


@pytest.mark.parametrize(
    "actual_content",
    [
        b"tampered-content",
        b"expected-conten",
        b"expected-content!",
    ],
)
def test_stream_install_rejects_tampered_facts_before_reservation(
    tmp_path,
    actual_content,
):
    installer, store, journal = _installer(tmp_path)
    expected_content = b"expected-content"

    with pytest.raises(MediaSourceIntegrityError):
        _execute_stream(
            installer,
            _BoundedReadStream(actual_content),
            workspace_id=uuid4(),
            expected_content=expected_content,
        )

    assert not journal.staging_admissions
    assert not journal.available
    assert not list(store.staging_root.rglob("*.stage"))
    assert not any(path.is_file() for path in store.blob_root.rglob("*"))


def test_stream_read_failure_happens_before_reservation(tmp_path):
    installer, store, journal = _installer(tmp_path)
    expected_content = b"expected-content"

    with pytest.raises(MediaSourceIntegrityError):
        _execute_stream(
            installer,
            _FailingReadStream(expected_content),
            workspace_id=uuid4(),
            expected_content=expected_content,
        )

    assert not journal.staging_admissions
    assert not list(store.staging_root.rglob("*.stage"))


def test_bad_retry_preserves_preexisting_accounted_staging(tmp_path):
    installer, store, journal = _installer(tmp_path)
    workspace_id = uuid4()
    content = b"retryable-content"
    journal.fail_prepare = True

    with pytest.raises(RuntimeError, match="simulated crash"):
        _execute_stream(
            installer,
            _BoundedReadStream(content),
            workspace_id=workspace_id,
            expected_content=content,
        )
    stage_path = next(store.staging_root.rglob("*.stage"))
    staged_before = stage_path.read_bytes()

    with pytest.raises(MediaSourceIntegrityError):
        _execute_stream(
            installer,
            _BoundedReadStream(b"x" * len(content)),
            workspace_id=workspace_id,
            expected_content=content,
        )

    assert stage_path.read_bytes() == staged_before == content
    assert journal.staging_admissions == 1
    assert len(journal.recorded) == 1


def test_stream_install_reuse_validates_source_without_new_staging(tmp_path):
    installer, _store, journal = _installer(tmp_path)
    workspace_id = uuid4()
    content = b"idempotent-content"
    first = _execute_stream(
        installer,
        _BoundedReadStream(content),
        workspace_id=workspace_id,
        expected_content=content,
    )

    with pytest.raises(MediaSourceIntegrityError):
        _execute_stream(
            installer,
            _BoundedReadStream(b"x" * len(content)),
            workspace_id=workspace_id,
            expected_content=content,
            idempotency_key="library:tampered-replay",
        )
    replay_stream = _BoundedReadStream(content)
    replay = _execute_stream(
        installer,
        replay_stream,
        workspace_id=workspace_id,
        expected_content=content,
    )

    assert replay == first
    assert replay_stream.tell() == len(content)
    assert journal.staging_admissions == 1
