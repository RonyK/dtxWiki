from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.job import Job
from backend.models.library import (
    LibraryArtifact,
    LibraryAttempt,
    LibraryItem,
    LibraryItemVersion,
    LibraryLogicalCharge,
    LibraryLogicalQuotaUsage,
    LibraryProjectionOutbox,
    LibraryRun,
)
from backend.models.media import (
    BlobIncarnationRow,
    MediaInstallRequest,
    MediaOutboxRow,
    MediaPhysicalCharge,
    MediaStagingLease,
    StoredBlobInspectionRow,
    StoredBlobRow,
)
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.services.conversion.orchestrator import LIBRARY_CONVERSION_JOB_TYPE
from backend.services.library.ingest import LibraryUploadAdmissionService
from backend.tests.conftest import authenticate_test_client_in_workspace
from backend.tests.fixtures.library_binary_samples import (
    VALID_PARQUET_ZERO_ROWS_EMPTY_ROW_GROUP,
)
from backend.worker.runtime import OneShotWorker


@dataclass(frozen=True, slots=True)
class LibraryApiFixture:
    client: TestClient
    workspace_id: UUID
    session_factory: object
    blob_root: Path


def _malformed_empty_parquet_attack() -> bytes:
    payload = bytearray(VALID_PARQUET_ZERO_ROWS_EMPTY_ROW_GROUP)
    assert payload[57:59] == b"\x16\x00"
    payload[58] = 0x02
    return bytes(payload)


@pytest.fixture
def library_api(page_service, tmp_path: Path) -> Iterator[LibraryApiFixture]:
    blob_root = tmp_path / "library-blobs"
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="test-session-secret",
        library_blob_root=str(blob_root),
        library_upload_hard_cap_bytes=10_000_000,
    )
    with TestClient(create_app(settings=settings, page_service=page_service)) as client:
        workspace_id = UUID(
            authenticate_test_client_in_workspace(
                client,
                page_service.session_factory,
                email="library-api-owner@example.com",
                workspace_slug="default",
            )
        )
        yield LibraryApiFixture(
            client=client,
            workspace_id=workspace_id,
            session_factory=page_service.session_factory,
            blob_root=blob_root,
        )


def _library_url(fixture: LibraryApiFixture, suffix: str = "") -> str:
    return f"/api/v1/workspaces/{fixture.workspace_id}/library{suffix}"


def _library_items_url(fixture: LibraryApiFixture) -> str:
    """P4.2: POST library/items -- always creates a new item, distinct from
    the item-scoped GET/DELETE routes _library_url still models."""

    return f"/api/v1/workspaces/{fixture.workspace_id}/library/items"


def _replace_library_policy(
    fixture: LibraryApiFixture,
    **updates,
) -> None:
    with fixture.session_factory.begin() as session:
        workspace = session.get(Workspace, fixture.workspace_id)
        assert workspace is not None
        workspace.library_policy = {**workspace.library_policy, **updates}


def _valid_pdf(*, minimum_bytes: int = 0) -> bytes:
    prefix = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    trailer_template = (
        b"xref\n0 1\n0000000000 65535 f \n"
        b"trailer\n<< /Root 1 0 R >>\nstartxref\n{offset}\n%%EOF"
    )
    # Padding is a legal PDF comment and is placed before xref so the validator
    # can still seek directly to the declared cross-reference offset.
    provisional = trailer_template.replace(b"{offset}", str(len(prefix)).encode())
    padding_size = max(0, minimum_bytes - len(prefix) - len(provisional) + 16)
    padding = b"%" + (b"x" * max(0, padding_size - 2)) + b"\n" if padding_size else b""
    xref_offset = len(prefix) + len(padding)
    trailer = trailer_template.replace(b"{offset}", str(xref_offset).encode())
    payload = prefix + padding + trailer
    assert len(payload) >= minimum_bytes
    return payload


def _signature_only_ole_document() -> bytes:
    return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + (b"\x00" * 504)


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + box_type + payload


def _valid_mp4() -> bytes:
    ftyp = _mp4_box(b"ftyp", b"isom" + b"\0" * 4 + b"isom")
    handler = _mp4_box(b"hdlr", b"\0" * 8 + b"vide" + b"\0" * 4)
    sample = (16).to_bytes(4, "big") + b"avc1" + b"\0" * 8
    sample_table = _mp4_box(b"stsd", b"\0" * 4 + (1).to_bytes(4, "big") + sample)
    track = _mp4_box(
        b"trak",
        _mp4_box(
            b"mdia",
            handler + _mp4_box(b"minf", _mp4_box(b"stbl", sample_table)),
        ),
    )
    return ftyp + _mp4_box(b"moov", track) + _mp4_box(b"mdat", b"\0")


def _upload(
    fixture: LibraryApiFixture,
    *,
    filename: str,
    content: bytes,
    media_type: str,
    operation_id: UUID | None = None,
):
    headers = (
        {"X-DTX-Library-Upload-Operation-Id": str(operation_id)}
        if operation_id is not None
        else None
    )
    return fixture.client.post(
        _library_items_url(fixture),
        files={"file": (filename, content, media_type)},
        headers=headers,
    )


def _add_version(
    fixture: LibraryApiFixture,
    *,
    item_id: UUID,
    filename: str,
    content: bytes,
    media_type: str,
):
    """P4.2: POST library/items/{item_id}/versions -- the explicit
    add-a-version-to-this-exact-item command. Never a filename lookup."""

    return fixture.client.post(
        _library_url(fixture, f"/items/{item_id}/versions"),
        files={"file": (filename, content, media_type)},
    )


def _all_mapping_keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(_all_mapping_keys(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(_all_mapping_keys(child) for child in value))
    return set()


def test_capabilities_intersect_policy_with_installed_converters(
    library_api: LibraryApiFixture,
) -> None:
    _replace_library_policy(
        library_api,
        allow_store_without_converter=False,
        max_upload_bytes=9_000_000,
        format_overrides={"md": 4_000_000},
    )

    response = library_api.client.get(_library_url(library_api, "/capabilities"))

    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    formats = {entry["format_id"]: entry for entry in payload["formats"]}
    assert formats["markdown"]["upload"] is True
    assert formats["markdown"]["conversion"] == "available"
    assert formats["markdown"]["max_bytes"] == 4_000_000
    assert formats["pdf"]["upload"] is False
    assert formats["pdf"]["conversion"] == "denied"


def test_builtin_alias_override_projects_and_governs_upload_admission(
    library_api: LibraryApiFixture,
) -> None:
    _replace_library_policy(
        library_api,
        builtin_format_overrides={"pdf": {"extensions": [".paper"]}},
        allow_store_without_converter=True,
    )

    capabilities = library_api.client.get(_library_url(library_api, "/capabilities"))

    assert capabilities.status_code == 200, capabilities.text
    payload = capabilities.json()["data"]
    pdf = next(item for item in payload["formats"] if item["format_id"] == "pdf")
    assert pdf["extensions"] == [".paper"]
    assert pdf["default_extensions"] == [".pdf"]
    assert pdf["extensions_overridden"] is True

    renamed = _upload(
        library_api,
        filename="renamed.paper",
        content=_valid_pdf(),
        media_type="application/pdf",
    )
    assert renamed.status_code == 201, renamed.text
    assert renamed.json()["data"]["current_version"]["format_id"] == "pdf"

    removed_default = _upload(
        library_api,
        filename="removed.pdf",
        content=_valid_pdf(),
        media_type="application/pdf",
    )
    assert removed_default.status_code == 422, removed_default.text
    assert removed_default.json()["error_code"] == "unsupported_library_upload"


def test_active_source_download_is_an_attachment(
    library_api: LibraryApiFixture,
) -> None:
    uploaded = _upload(
        library_api,
        filename="inert-source.html",
        content=b"<script>window.html_source_marker = true</script>\n",
        media_type="text/html",
    )
    assert uploaded.status_code == 201, uploaded.text
    original_url = uploaded.json()["data"]["current_version"]["original_url"]
    original = library_api.client.get(original_url)
    assert original.status_code == 200, original.text
    assert original.headers["content-disposition"].startswith("attachment")
    assert original.headers["x-content-type-options"] == "nosniff"


def test_active_source_revision_downgrades_stale_trust_but_preserves_restriction(
    library_api: LibraryApiFixture,
) -> None:
    first = _upload(
        library_api,
        filename="reused.html",
        content=b"<p>first</p>",
        media_type="text/html",
    )
    assert first.status_code == 201, first.text
    item_id = UUID(first.json()["data"]["id"])
    assert first.json()["data"]["trust_level"] == "unknown"

    with library_api.session_factory.begin() as session:
        item = session.get(LibraryItem, item_id)
        assert item is not None
        item.trust_level = "trusted"

    second = _add_version(
        library_api,
        item_id=item_id,
        filename="reused.html",
        content=b"<p>second</p>",
        media_type="text/html",
    )
    assert second.status_code == 201, second.text
    assert second.json()["data"]["id"] == str(item_id)
    assert second.json()["data"]["trust_level"] == "unknown"

    with library_api.session_factory.begin() as session:
        item = session.get(LibraryItem, item_id)
        assert item is not None
        item.trust_level = "restricted"

    third = _add_version(
        library_api,
        item_id=item_id,
        filename="reused.html",
        content=b"<p>third</p>",
        media_type="text/html",
    )
    assert third.status_code == 201, third.text
    assert third.json()["data"]["trust_level"] == "restricted"


def test_custom_format_is_store_only_and_existing_version_survives_catalog_change(
    library_api: LibraryApiFixture,
) -> None:
    _replace_library_policy(
        library_api,
        custom_formats=[
            {
                "format_id": "custom-drawing-v1",
                "display_name": "Drawing",
                "extensions": [".foo", ".bar"],
            }
        ],
        format_families=[],
        format_overrides={},
        allow_store_without_converter=True,
    )

    capabilities = library_api.client.get(_library_url(library_api, "/capabilities"))
    custom = next(
        item for item in capabilities.json()["data"]["formats"]
        if item["format_id"] == "custom-drawing-v1"
    )
    assert custom["conversion_state"] == "stored_unconverted"
    assert custom["preview_kind"] == "metadata"

    first_source = b"opaque passive drawing revision one"
    first = _upload(
        library_api,
        filename="drawing.foo",
        content=first_source,
        media_type="application/x-example-drawing",
    )
    assert first.status_code == 201, first.text
    first_version = first.json()["data"]["current_version"]
    first_item_id = first.json()["data"]["id"]
    assert first_version["format_id"] == "custom-drawing-v1"
    assert first_version["processing_status"] == "stored_unconverted"
    original_url = first_version["original_url"]

    _replace_library_policy(
        library_api,
        custom_formats=[],
        format_families=[],
        format_overrides={},
    )

    downloaded = library_api.client.get(original_url)
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == first_source
    existing_item = library_api.client.get(
        _library_url(library_api, f"/items/{first_item_id}")
    )
    assert existing_item.status_code == 200, existing_item.text
    assert (
        existing_item.json()["data"]["current_version"]["format_id"]
        == "custom-drawing-v1"
    )

    # A later catalog entry may reuse the alias, but it applies only to new
    # admissions. Persisted versions keep the exact format id captured at
    # upload time and are never reinterpreted through the current catalog.
    _replace_library_policy(
        library_api,
        custom_formats=[
            {
                "format_id": "custom-drawing-v2",
                "display_name": "Drawing v2",
                "extensions": [".foo"],
            }
        ],
    )
    second = _upload(
        library_api,
        filename="drawing-v2.foo",
        content=b"opaque passive drawing revision two",
        media_type="application/octet-stream",
    )
    assert second.status_code == 201, second.text
    assert second.json()["data"]["current_version"]["format_id"] == "custom-drawing-v2"
    with library_api.session_factory() as session:
        persisted_first = session.get(
            LibraryItemVersion,
            UUID(first_version["id"]),
        )
        assert persisted_first is not None
        assert persisted_first.format_id == "custom-drawing-v1"


def test_signature_only_ole_upload_is_disabled(library_api: LibraryApiFixture) -> None:
    uploaded = _upload(
        library_api,
        filename="legacy.doc",
        content=_signature_only_ole_document(),
        media_type="application/msword",
    )

    assert uploaded.status_code == 422, uploaded.text
    assert uploaded.json()["error_code"] == "library_format_disabled"


def test_m4v_upload_accepts_common_declared_mime_alias(
    library_api: LibraryApiFixture,
) -> None:
    _replace_library_policy(
        library_api,
        allow_store_without_converter=True,
    )

    uploaded = _upload(
        library_api,
        filename="browser-export.m4v",
        content=_valid_mp4(),
        media_type="video/x-m4v",
    )

    assert uploaded.status_code == 201, uploaded.text
    version = uploaded.json()["data"]["current_version"]
    assert version["format_id"] == "mp4"
    assert version["declared_media_type"] == "video/x-m4v"
    assert version["detected_media_type"] == "video/mp4"
    assert version["processing_status"] == "stored_unconverted"


def test_invalid_binary_container_attacks_create_no_library_item_or_blob(
    library_api: LibraryApiFixture,
) -> None:
    uploaded = _upload(
        library_api,
        filename="malformed-empty.parquet",
        content=_malformed_empty_parquet_attack(),
        media_type="application/vnd.apache.parquet",
    )

    assert uploaded.status_code == 422, uploaded.text
    assert uploaded.json()["error_code"] == "library_container_invalid"
    with library_api.session_factory() as session:
        assert session.scalar(select(LibraryItem.id)) is None
        assert session.scalar(select(StoredBlobRow.id)) is None


def test_upload_rejects_declared_media_type_conflict(
    library_api: LibraryApiFixture,
) -> None:
    declared_as_text = _upload(
        library_api,
        filename="actual-report.pdf",
        content=_valid_pdf(),
        media_type="text/plain",
    )

    assert declared_as_text.status_code == 422, declared_as_text.text
    assert declared_as_text.json()["error_code"] == "library_format_mismatch"


def test_invalid_new_item_parent_is_rejected_before_blob_publication(
    library_api: LibraryApiFixture,
) -> None:
    with library_api.session_factory() as session:
        wrong_section_parent_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.workspace_id == library_api.workspace_id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.parent_id.is_(None),
            )
        )
    assert wrong_section_parent_id is not None

    cases = (
        (wrong_section_parent_id, 403, "rejected_by_policy"),
        (uuid4(), 404, "not_found"),
    )
    for parent_node_id, status_code, error_code in cases:
        response = library_api.client.post(
            _library_items_url(library_api),
            data={"parent_node_id": str(parent_node_id)},
            files={"file": ("orphan.md", b"# Must not publish", "text/markdown")},
        )
        assert response.status_code == status_code, response.text
        assert response.json()["error_code"] == error_code

    with library_api.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(StoredBlobRow)) == 0
        assert (
            session.scalar(
                select(func.count())
                .select_from(LibraryItem)
                .where(LibraryItem.title == "orphan.md")
            )
            == 0
        )
    assert not library_api.blob_root.exists() or not any(
        path.is_file() for path in library_api.blob_root.rglob("*")
    )


def test_upload_enforces_detected_family_cap(library_api: LibraryApiFixture) -> None:
    _replace_library_policy(
        library_api,
        max_upload_bytes=10_000,
        format_families=[
            {
                "family_id": "documents",
                "name": "Documents",
                "extensions": [".pdf"],
                "max_upload_bytes": 1_000,
            }
        ],
    )

    response = _upload(
        library_api,
        filename="family-limit.pdf",
        content=_valid_pdf(minimum_bytes=1_001),
        media_type="application/pdf",
    )

    assert response.status_code == 413, response.text
    body = response.json()
    assert body["error_code"] == "library_upload_too_large"
    assert body["limit_bytes"] == 1_000
    assert body["settings_link"] == (
        f"/workspaces/{library_api.workspace_id}/settings?section=library"
    )


def test_original_download_supports_full_range_etag_and_invalid_range(
    library_api: LibraryApiFixture,
) -> None:
    source = b"0123456789abcdefghijklmnopqrstuvwxyz"
    uploaded = _upload(
        library_api,
        filename="range-source.txt",
        content=source,
        media_type="application/octet-stream",
    )
    assert uploaded.status_code == 201, uploaded.text
    original_url = uploaded.json()["data"]["current_version"]["original_url"]

    full = library_api.client.get(original_url)
    assert full.status_code == 200, full.text
    assert full.content == source
    assert full.headers["content-type"].startswith("text/plain")
    assert full.headers["content-length"] == str(len(source))
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["cache-control"] == "private, no-store"
    assert full.headers["x-content-type-options"] == "nosniff"
    assert "range-source.txt" in full.headers["content-disposition"]
    etag = full.headers["etag"]

    partial = library_api.client.get(original_url, headers={"Range": "bytes=2-5"})
    assert partial.status_code == 206, partial.text
    assert partial.content == source[2:6]
    assert partial.headers["content-range"] == f"bytes 2-5/{len(source)}"
    assert partial.headers["content-length"] == "4"
    partial_head = library_api.client.head(
        original_url,
        headers={"Range": "bytes=-3"},
    )
    assert partial_head.status_code == 206
    assert partial_head.content == b""
    assert partial_head.headers["content-range"] == (
        f"bytes {len(source) - 3}-{len(source) - 1}/{len(source)}"
    )
    matching_if_range = library_api.client.get(
        original_url,
        headers={"Range": "bytes=0-1", "If-Range": etag},
    )
    assert matching_if_range.status_code == 206
    assert matching_if_range.content == source[:2]
    stale_if_range = library_api.client.get(
        original_url,
        headers={"Range": "bytes=0-1", "If-Range": '"stale"'},
    )
    assert stale_if_range.status_code == 200
    assert stale_if_range.content == source

    unchanged = library_api.client.get(
        original_url,
        headers={"If-None-Match": etag},
    )
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    assert unchanged.headers["etag"] == etag

    invalid = library_api.client.get(
        original_url,
        headers={"Range": "bytes=0-1,3-4"},
    )
    assert invalid.status_code == 416, invalid.text
    assert invalid.json()["error_code"] == "library_range_not_satisfiable"
    assert invalid.headers["content-range"] == f"bytes */{len(source)}"
    assert invalid.headers["accept-ranges"] == "bytes"


def test_original_download_requires_auth_and_serves_each_versions_own_content(
    library_api: LibraryApiFixture,
) -> None:
    first = _upload(
        library_api,
        filename="first.txt",
        content=b"first source",
        media_type="text/plain",
    )
    second = _upload(
        library_api,
        filename="second.txt",
        content=b"second source",
        media_type="text/plain",
    )
    assert first.status_code == second.status_code == 201
    first_data = first.json()["data"]
    second_data = second.json()["data"]
    # P9.2: versions/{version_id}/content is flat -- no item in the URL --
    # so the second item's own version is simply its own legitimate target.
    second_version_id = second_data["current_version"]["id"]
    second_own = library_api.client.get(
        _library_url(library_api, f"/versions/{second_version_id}/content")
    )
    assert second_own.status_code == 200, second_own.text
    assert second_own.content == b"second source"

    viewer = TestClient(library_api.client.app)
    authenticate_test_client_in_workspace(
        viewer,
        library_api.session_factory,
        email="library-api-viewer@example.com",
        workspace_slug="default",
        role="viewer",
    )
    original_url = first_data["current_version"]["original_url"]
    assert viewer.get(original_url).content == b"first source"
    viewer.close()

    anonymous = TestClient(library_api.client.app)
    denied = anonymous.get(original_url)
    anonymous.close()
    assert denied.status_code == 401


def _convert_upload(library_api: LibraryApiFixture) -> None:
    conversion = library_api.client.app.state.container.services.library_conversion
    worker = OneShotWorker(job_queue=conversion.job_queue)
    worker.library_conversion_service = conversion
    with library_api.session_factory.begin() as session:
        dispatched = worker.dispatch_once(
            session,
            workspace_id=library_api.workspace_id,
            job_types={LIBRARY_CONVERSION_JOB_TYPE},
        )
        assert dispatched is not None
        assert dispatched.status == "completed"


def test_selected_artifact_content_supports_full_range_head_and_etag(
    library_api: LibraryApiFixture,
) -> None:
    uploaded = _upload(
        library_api,
        filename="artifact-content.md",
        content=b"# Artifact content\n\nConverted body\n",
        media_type="text/markdown",
    )
    assert uploaded.status_code == 201, uploaded.text
    item_id = uploaded.json()["data"]["id"]

    _convert_upload(library_api)

    fetched = library_api.client.get(_library_url(library_api, f"/items/{item_id}"))
    assert fetched.status_code == 200, fetched.text
    artifacts = fetched.json()["data"]["artifacts"]
    markdown = next(
        artifact for artifact in artifacts if artifact["role"] == "markdown"
    )
    content_url = markdown["content_url"]

    full = library_api.client.get(content_url)
    assert full.status_code == 200, full.text
    assert b"Artifact content" in full.content
    assert full.headers["content-type"].startswith("text/markdown")
    assert full.headers["content-disposition"].startswith("inline")
    assert full.headers["cache-control"] == "private, no-store"
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["x-content-type-options"] == "nosniff"
    etag = full.headers["etag"]

    partial = library_api.client.get(
        content_url,
        headers={"Range": "bytes=2-7", "If-Range": etag},
    )
    assert partial.status_code == 206, partial.text
    assert partial.content == full.content[2:8]
    assert partial.headers["content-range"] == f"bytes 2-7/{len(full.content)}"

    head = library_api.client.head(content_url, headers={"Range": "bytes=-4"})
    assert head.status_code == 206
    assert head.content == b""
    assert head.headers["content-length"] == "4"

    unchanged = library_api.client.get(
        content_url,
        headers={"If-None-Match": etag},
    )
    assert unchanged.status_code == 304
    assert unchanged.content == b""


def test_reuploaded_bytes_are_a_new_item_but_dedupe_at_the_blob_layer(
    library_api: LibraryApiFixture,
) -> None:
    content = b"# Same source\n\nSame bytes\n"
    first = _upload(
        library_api,
        filename="same.md",
        content=content,
        media_type="text/markdown",
    )
    second = _upload(
        library_api,
        filename="same.md",
        content=content,
        media_type="application/octet-stream",
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    first_data = first.json()["data"]
    second_data = second.json()["data"]
    assert second_data["id"] != first_data["id"]
    assert second_data["current_version"]["id"] != first_data["current_version"]["id"]
    assert (
        second_data["current_version"]["content_hash"]
        == first_data["current_version"]["content_hash"]
    )

    with library_api.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(StoredBlobRow)) == 1
        assert (
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.job_type == "library_conversion")
            )
            == 2
        )

    fetched = library_api.client.get(
        _library_url(library_api, f"/items/{first_data['id']}")
    )
    assert fetched.status_code == 200, fetched.text
    for response in (first, fetched):
        payload = response.json()
        assert _all_mapping_keys(payload).isdisjoint(
            {
                "storage_key",
                "storage_ref",
                "raw_storage_ref",
                "source_blob_workspace_id",
                "source_blob_id",
                "source_blob_epoch",
            }
        )
        serialized = json.dumps(payload, sort_keys=True)
        assert str(library_api.blob_root) not in serialized
        assert "library-blobs" not in serialized


def _upload_state(library_api: LibraryApiFixture, models: tuple) -> tuple:
    with library_api.session_factory() as session:
        counts = {
            model.__tablename__: session.scalar(select(func.count()).select_from(model))
            for model in models
        }
    return counts, {path for path in library_api.blob_root.rglob("*") if path.is_file()}


def test_source_logical_quota_rejects_new_digest_without_partial_install(
    library_api: LibraryApiFixture,
) -> None:
    content = b"# Reused quota source\n"
    operation_id = uuid4()
    first = _upload(
        library_api,
        filename="quota-first.md",
        content=content,
        media_type="text/markdown",
        operation_id=operation_id,
    )
    assert first.status_code == 201, first.text

    with library_api.session_factory.begin() as session:
        usage = session.get(
            LibraryLogicalQuotaUsage,
            {"workspace_id": library_api.workspace_id, "quota_kind": "source"},
        )
        assert usage is not None and usage.charged_bytes > 0
        usage.limit_bytes = usage.charged_bytes
        charged_before = usage.charged_bytes

    replay = _upload(
        library_api,
        filename="quota-first.md",
        content=content,
        media_type="text/markdown",
        operation_id=operation_id,
    )
    assert replay.status_code == 200, replay.text

    residue_models = (
        StoredBlobRow,
        BlobIncarnationRow,
        StoredBlobInspectionRow,
        MediaPhysicalCharge,
        MediaStagingLease,
        MediaInstallRequest,
        MediaOutboxRow,
        LibraryLogicalCharge,
        LibraryItem,
        LibraryItemVersion,
    )
    before = _upload_state(library_api, residue_models)

    rejected = _upload(
        library_api,
        filename="quota-second.md",
        content=b"# A distinct quota source\n",
        media_type="text/markdown",
    )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error_code"] == "media_quota_exceeded"

    with library_api.session_factory() as session:
        usage = session.get(
            LibraryLogicalQuotaUsage,
            {"workspace_id": library_api.workspace_id, "quota_kind": "source"},
        )
        assert usage is not None and usage.charged_bytes == charged_before
    assert _upload_state(library_api, residue_models) == before


def test_policy_change_during_upload_rejects_without_install_residue(
    library_api: LibraryApiFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    residue_models = (
        StoredBlobRow,
        BlobIncarnationRow,
        StoredBlobInspectionRow,
        MediaPhysicalCharge,
        MediaStagingLease,
        MediaInstallRequest,
        MediaOutboxRow,
        LibraryLogicalQuotaUsage,
        LibraryLogicalCharge,
        LibraryItem,
        LibraryItemVersion,
        LibraryRun,
        LibraryAttempt,
        LibraryArtifact,
        LibraryProjectionOutbox,
        Job,
        WorkspaceTreeNode,
    )
    before = _upload_state(library_api, residue_models)

    original_admit = LibraryUploadAdmissionService.admit

    async def admit_after_policy_change(self, *args, **kwargs):
        _replace_library_policy(library_api, max_upload_bytes=9_000_000)
        return await original_admit(self, *args, **kwargs)

    monkeypatch.setattr(
        LibraryUploadAdmissionService,
        "admit",
        admit_after_policy_change,
    )

    rejected = _upload(
        library_api,
        filename="policy-race.md",
        content=b"# Policy race\n",
        media_type="text/markdown",
    )

    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error_code"] == "library_upload_policy_changed"
    assert _upload_state(library_api, residue_models) == before


def test_delete_ready_item_removes_conversion_lineage_outbox_and_jobs(
    library_api: LibraryApiFixture,
) -> None:
    uploaded = _upload(
        library_api,
        filename="delete-ready.md",
        content=b"# Delete after conversion\n\nBody\n",
        media_type="text/markdown",
    )
    assert uploaded.status_code == 201, uploaded.text
    item_id = UUID(uploaded.json()["data"]["id"])

    _convert_upload(library_api)

    version_id = UUID(uploaded.json()["data"]["current_version"]["id"])
    lineage = (
        LibraryRun,
        LibraryAttempt,
        LibraryArtifact,
        LibraryProjectionOutbox,
    )
    with library_api.session_factory() as session:
        item = session.get(LibraryItem, item_id)
        assert item.current_ready_version_id == version_id
        for model in lineage:
            assert session.scalar(
                select(model.id).where(model.library_item_version_id == version_id)
            ) is not None, model
        job_ids = {
            job.id
            for job in session.scalars(
                select(Job).where(Job.workspace_id == library_api.workspace_id)
            )
            if job.target_ref.get("library_item_version_id") == str(version_id)
            or job.target_ref.get("id") == str(item_id)
        }
        assert len(job_ids) == 2
        for kind in ("source", "derived"):
            usage = session.get(
                LibraryLogicalQuotaUsage,
                {"workspace_id": library_api.workspace_id, "quota_kind": kind},
            )
            assert usage is not None and usage.charged_bytes > 0

    deleted = library_api.client.delete(_library_url(library_api, f"/items/{item_id}"))
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deleted"] is True

    with library_api.session_factory() as session:
        assert session.get(LibraryItem, item_id) is None
        assert session.get(LibraryItemVersion, version_id) is None
        for model in lineage:
            assert session.scalar(
                select(model.id).where(model.library_item_version_id == version_id)
            ) is None, model
        assert all(session.get(Job, value) is None for value in job_ids)
        for kind in ("source", "derived"):
            usage = session.get(
                LibraryLogicalQuotaUsage,
                {"workspace_id": library_api.workspace_id, "quota_kind": kind},
            )
            assert usage is not None and usage.charged_bytes == 0
        charges = session.scalars(
            select(LibraryLogicalCharge).where(
                LibraryLogicalCharge.workspace_id == library_api.workspace_id
            )
        ).all()
        assert charges and {charge.state for charge in charges} == {"released"}
