import asyncio
from pathlib import Path
from uuid import uuid4

import pytest

from backend.media.application.install_validated import MediaSourceIntegrityError
from backend.media.domain import (
    AvailableBlobRecord,
    BlobEpoch,
    BlobReference,
    Sha256Digest,
)
from backend.services.library.blob_storage import (
    FilesystemBlobHandle,
    FilesystemLibraryBlobStore,
    LibraryBlobStorageError,
    LibraryBlobTooLargeError,
)
from backend.services.library.formats import FormatRegistry, LibraryFormatError
from backend.services.library.ingest import LibraryUploadAdmissionService
from backend.tests.utils.library_blobs import put_library_bytes


class AsyncUpload:
    def __init__(self, payload: bytes, *, chunk_size: int = 3) -> None:
        self._payload = payload
        self._chunk_size = chunk_size
        self._offset = 0

    async def read(self, size: int) -> bytes:
        del size
        start = self._offset
        self._offset += self._chunk_size
        return self._payload[start : self._offset]


def _admit(
    store,
    *,
    payload=b"hello",
    chunk_size=3,
    max_bytes=100,
    converter_formats=frozenset({"text"}),
    allow_store_without_converter=True,
    media_installer=None,
    **options,
):
    service = LibraryUploadAdmissionService(
        store_for=lambda _workspace_id: store,
        format_registry=FormatRegistry(),
        media_installer=media_installer or _FakeMediaInstaller(store),
    )
    return asyncio.run(
        service.admit(
            AsyncUpload(payload, chunk_size=chunk_size),
            workspace_id=uuid4(),
            filename="notes.txt",
            declared_media_type="text/plain",
            max_bytes=max_bytes,
            enabled_formats=frozenset({"text"}),
            converter_formats=converter_formats,
            allow_store_without_converter=allow_store_without_converter,
            **options,
        )
    )


class _FakeMediaInstaller:
    def __init__(self, store):
        self.store = store

    def execute_stream(self, **kwargs):
        content = b"".join(iter(lambda: kwargs["stream"].read(3), b""))
        workspace_id = kwargs["workspace_id"]
        stored = put_library_bytes(self.store, content, workspace_id=workspace_id)
        return AvailableBlobRecord(
            reference=BlobReference(workspace_id, uuid4(), BlobEpoch(1)),
            sha256=Sha256Digest(stored.sha256),
            byte_size=len(content),
            storage_key=stored.storage_key,
            canonical_media_type=kwargs["canonical_media_type"],
            inspection_id=uuid4(),
        )


class _IntegrityFailureInstaller:
    def execute_stream(self, **kwargs):
        del kwargs
        raise MediaSourceIntegrityError("media source integrity mismatch")


def test_stream_integrity_failure_uses_typed_library_error_and_cleans_source(
    tmp_path,
):
    store = FilesystemLibraryBlobStore(tmp_path / "library")

    with pytest.raises(LibraryBlobStorageError) as raised:
        _admit(store, media_installer=_IntegrityFailureInstaller())

    assert raised.value.code == "library_blob_staging_integrity"
    assert not list(store.staging_root.rglob("*.stage"))


class _RejectUnboundedReads:
    def __init__(self, stream) -> None:
        self._stream = stream

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            raise AssertionError("unbounded staged-file read")
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self._stream.close()


def test_admit_never_uses_read_bytes_or_an_unbounded_file_read(
    tmp_path,
    monkeypatch,
):
    original_open_binary = FilesystemBlobHandle.open_binary

    def guard_staged_file_after_detection(*_args) -> None:
        def fail_read_bytes(_path):
            raise AssertionError("Path.read_bytes materialized the staged upload")

        def guarded_open_binary(handle):
            return _RejectUnboundedReads(original_open_binary(handle))

        monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
        monkeypatch.setattr(FilesystemBlobHandle, "open_binary", guarded_open_binary)

    store = FilesystemLibraryBlobStore(tmp_path / "library")
    _admit(
        store,
        payload=b"bounded handoff",
        before_install=guard_staged_file_after_detection,
    )


def test_admit_preserves_known_format_without_converter(tmp_path):
    store = FilesystemLibraryBlobStore(tmp_path / "library")
    accepted = _admit(store, converter_formats=frozenset())

    assert accepted.processing_disposition == "stored_unconverted"


def test_converter_input_cap_downgrades_to_stored_unconverted(tmp_path):
    store = FilesystemLibraryBlobStore(tmp_path / "library")
    accepted = _admit(store, converter_max_bytes={"text": 4})

    assert accepted.processing_disposition == "stored_unconverted"


def test_converter_input_cap_fails_closed_when_original_storage_is_disabled(
    tmp_path,
):
    store = FilesystemLibraryBlobStore(tmp_path / "library")

    with pytest.raises(LibraryFormatError) as raised:
        _admit(
            store,
            converter_max_bytes={"text": 4},
            allow_store_without_converter=False,
        )

    assert raised.value.code == "library_converter_input_too_large"
    assert not list(store.blob_root.rglob("*"))


def test_missing_converter_can_fail_closed_without_publishing(tmp_path):
    store = FilesystemLibraryBlobStore(tmp_path / "library")

    with pytest.raises(LibraryFormatError) as raised:
        _admit(
            store, converter_formats=frozenset(), allow_store_without_converter=False
        )

    assert raised.value.code == "library_converter_unavailable"
    assert not list(store.blob_root.rglob("*"))


def test_oversized_upload_cleans_staging(tmp_path):
    store = FilesystemLibraryBlobStore(tmp_path / "library")

    with pytest.raises(LibraryBlobTooLargeError):
        _admit(store, payload=b"too large", chunk_size=4, max_bytes=5)

    assert not list(store.staging_root.rglob("*.stage"))
