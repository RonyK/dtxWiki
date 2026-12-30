import hashlib
from uuid import UUID

from backend.services.library.blob_storage import (
    FilesystemLibraryBlobStore,
    StoredLibraryBlob,
)


def put_library_bytes(
    store: FilesystemLibraryBlobStore, content: bytes, *, workspace_id: UUID
) -> StoredLibraryBlob:
    sha256 = hashlib.sha256(content).hexdigest()
    storage_key = store.storage_key_for_hash(workspace_id, sha256)
    path = store.path_for_key(storage_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return StoredLibraryBlob(
        workspace_id=workspace_id,
        sha256=sha256,
        byte_size=len(content),
        storage_key=storage_key,
    )
