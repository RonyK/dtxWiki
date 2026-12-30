from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.audit import AuditEvent
from backend.models.library import (
    LibraryItem,
    LibraryItemVersion,
)
from backend.models.media import StoredBlobInspectionRow
from backend.services.conversion.orchestrator import LIBRARY_CONVERSION_JOB_TYPE
from backend.tests.conftest import authenticate_test_client_in_workspace
from backend.worker.runtime import OneShotWorker


@dataclass(frozen=True, slots=True)
class _PreviewApi:
    client: TestClient
    workspace_id: UUID
    session_factory: object


@pytest.fixture
def preview_api(page_service, tmp_path: Path) -> Iterator[_PreviewApi]:
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="preview-test-session-secret",
        force_security_headers=True,
        library_blob_root=str(tmp_path / "library-blobs"),
        library_upload_hard_cap_bytes=10_000_000,
    )
    with TestClient(create_app(settings=settings, page_service=page_service)) as client:
        workspace_id = UUID(
            authenticate_test_client_in_workspace(
                client,
                page_service.session_factory,
                email="preview-owner@example.com",
                workspace_slug="default",
            )
        )
        yield _PreviewApi(client, workspace_id, page_service.session_factory)


def _library_url(api: _PreviewApi, suffix: str) -> str:
    return f"/api/v1/workspaces/{api.workspace_id}/library{suffix}"


def _upload(
    api: _PreviewApi,
    *,
    filename: str,
    content: bytes,
    media_type: str,
):
    return api.client.post(
        f"/api/v1/workspaces/{api.workspace_id}/library/items",
        files={"file": (filename, content, media_type)},
    )


def _valid_pdf() -> bytes:
    prefix = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    offset = str(len(prefix)).encode()
    return (
        prefix
        + b"xref\n0 1\n0000000000 65535 f \n"
        + b"trailer\n<< /Root 1 0 R >>\nstartxref\n"
        + offset
        + b"\n%%EOF"
    )


def _valid_image() -> bytes:
    image = Image.new("RGB", (24, 12), (20, 80, 160))
    output = BytesIO()
    try:
        image.save(output, format="JPEG")
        return output.getvalue()
    finally:
        image.close()


def _valid_wav(*, sample_bytes: int = 160) -> bytes:
    assert sample_bytes > 0 and sample_bytes % 2 == 0
    samples = b"\0" * sample_bytes
    pcm_format = (
        (1).to_bytes(2, "little")
        + (1).to_bytes(2, "little")
        + (8_000).to_bytes(4, "little")
        + (16_000).to_bytes(4, "little")
        + (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
    )
    body = b"fmt " + len(pcm_format).to_bytes(4, "little") + pcm_format
    body += b"data" + len(samples).to_bytes(4, "little") + samples
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WAVE" + body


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


def _preview_url(api: _PreviewApi, _item_id: str, version_id: str) -> str:
    # P9.2: flat -- the item is no longer part of the URL.
    return _library_url(api, f"/versions/{version_id}/preview")


def _preview_source_url(api: _PreviewApi, item_id: str, version_id: str) -> str:
    return _preview_url(api, item_id, version_id) + "/source"


def test_pdf_manifest_and_source_transport_support_get_head_etag_and_range(
    preview_api: _PreviewApi,
) -> None:
    source = _valid_pdf()
    uploaded = _upload(
        preview_api,
        filename="report (final).pdf",
        content=source,
        media_type="application/pdf",
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["data"]
    version = item["current_version"]
    source_url = _preview_source_url(preview_api, item["id"], version["id"])

    response = preview_api.client.get(
        _preview_url(preview_api, item["id"], version["id"])
    )
    assert response.status_code == 200, response.text
    manifest = response.json()["data"]
    assert manifest["status"] == "ready"
    assert manifest["download_url"] == version["original_url"]
    variant = manifest["variants"][0]
    assert variant["renderer_contract"] == "core.pdf.v1"
    assert variant["delivery"] == "range"
    assert variant["content_url"] == source_url
    serialized = json.dumps(manifest, sort_keys=True)
    assert all(
        forbidden not in serialized
        for forbidden in ("storage_key", "blob_id", "sha256", "token=")
    )
    unchanged_manifest = preview_api.client.get(
        _preview_url(preview_api, item["id"], version["id"]),
        headers={"If-None-Match": response.headers["etag"]},
    )
    assert unchanged_manifest.status_code == 304
    assert unchanged_manifest.headers["cache-control"] == "private, no-store"

    full = preview_api.client.get(source_url)
    assert full.status_code == 200, full.text
    assert full.content == source
    assert full.headers["content-type"] == "application/pdf"
    assert full.headers["content-length"] == str(len(source))
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["cache-control"] == "private, no-store"
    assert full.headers["x-content-type-options"] == "nosniff"
    assert full.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert full.headers["cross-origin-resource-policy"] == "same-origin"
    assert full.headers["content-disposition"].startswith(
        'inline; filename="report (final).pdf";'
    )
    etag = full.headers["etag"]
    assert hashlib.sha256(source).hexdigest() not in etag

    partial = preview_api.client.get(
        source_url,
        headers={"Range": "bytes=1-7", "If-Range": etag},
    )
    assert partial.status_code == 206
    assert partial.content == source[1:8]
    assert partial.headers["content-range"] == f"bytes 1-7/{len(source)}"
    ranged_head = preview_api.client.head(
        source_url,
        headers={"Range": "bytes=1-7", "If-Range": etag},
    )
    assert ranged_head.status_code == 206
    assert ranged_head.headers["content-length"] == "7"
    assert ranged_head.headers["content-range"] == f"bytes 1-7/{len(source)}"

    unchanged = preview_api.client.get(
        source_url,
        headers={"If-None-Match": etag},
    )
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == "private, no-store"
    assert unchanged.headers["content-security-policy"] == (
        "default-src 'none'; sandbox"
    )
    assert unchanged.headers["cross-origin-resource-policy"] == "same-origin"

    stale_range = preview_api.client.get(
        source_url,
        headers={"Range": "bytes=1-7", "If-Range": '"different"'},
    )
    assert stale_range.status_code == 200
    assert stale_range.content == source
    invalid_range = preview_api.client.get(
        source_url,
        headers={"Range": "bytes=0-1,4-5"},
    )
    assert invalid_range.status_code == 416
    assert invalid_range.headers["content-range"] == f"bytes */{len(source)}"
    assert invalid_range.headers["cache-control"] == "private, no-store"
    assert invalid_range.headers["content-security-policy"] == (
        "default-src 'none'; sandbox"
    )
    assert invalid_range.headers["cross-origin-resource-policy"] == "same-origin"

    attachment = preview_api.client.get(version["original_url"])
    assert attachment.status_code == 200
    assert attachment.headers["content-disposition"].startswith("attachment;")
    assert attachment.headers["etag"] != etag


def test_pdf_range_read_is_audited(
    preview_api: _PreviewApi,
) -> None:
    uploaded = _upload(
        preview_api,
        filename="range-audit.pdf",
        content=_valid_pdf(),
        media_type="application/pdf",
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["data"]
    version_id = UUID(item["current_version"]["id"])
    source_url = _preview_source_url(preview_api, item["id"], str(version_id))

    response = preview_api.client.get(source_url, headers={"Range": "bytes=0-7"})
    assert response.status_code == 206, response.text

    with preview_api.session_factory() as session:
        preview_read_count = session.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(
                AuditEvent.workspace_id == preview_api.workspace_id,
                AuditEvent.action == "library.preview.source.read",
                AuditEvent.target_id == version_id,
            )
        )
    assert preview_read_count == 1


def test_admitted_source_image_manifest_has_exact_dimensions_and_inline_transport(
    preview_api: _PreviewApi,
) -> None:
    source = _valid_image()
    uploaded = _upload(
        preview_api,
        filename="photo.jpg",
        content=source,
        media_type="image/jpeg",
    )
    item = uploaded.json()["data"]
    version = item["current_version"]
    manifest_response = preview_api.client.get(
        _preview_url(preview_api, item["id"], version["id"])
    )
    assert manifest_response.status_code == 200, manifest_response.text
    manifest = manifest_response.json()["data"]
    variant = manifest["variants"][0]
    assert variant["delivery"] == "inline"
    assert (variant["width"], variant["height"]) == (24, 12)
    content = preview_api.client.get(variant["content_url"])
    assert content.content == source
    assert content.headers["content-type"] == "image/jpeg"


def test_preview_source_rejects_stale_mismatched_and_non_presented_sources(
    preview_api: _PreviewApi,
) -> None:
    first = _upload(
        preview_api,
        filename="first.pdf",
        content=_valid_pdf(),
        media_type="application/pdf",
    ).json()["data"]
    second_source = _valid_pdf().replace(b"%PDF-1.4", b"%PDF-1.5", 1)
    second_response = _upload(
        preview_api,
        filename="second.pdf",
        content=second_source,
        media_type="application/pdf",
    )
    assert second_response.status_code == 201, second_response.text
    second = second_response.json()["data"]
    first_item_id = UUID(first["id"])
    with preview_api.session_factory.begin() as session:
        item = session.get(LibraryItem, first_item_id)
        assert item is not None
        item.current_version_id = None
        item.current_ready_version_id = None
        item.current_preview_version_id = None
    stale_url = _preview_source_url(
        preview_api,
        first["id"],
        first["current_version"]["id"],
    )
    assert preview_api.client.get(stale_url).status_code == 404

    second_version_id = UUID(second["current_version"]["id"])
    second_url = _preview_source_url(
        preview_api,
        second["id"],
        second["current_version"]["id"],
    )
    with preview_api.session_factory.begin() as session:
        version = session.get(LibraryItemVersion, second_version_id)
        assert version is not None
        inspection = session.scalar(
            select(StoredBlobInspectionRow).where(
                StoredBlobInspectionRow.workspace_id == preview_api.workspace_id,
                StoredBlobInspectionRow.blob_id == version.source_blob_id,
                StoredBlobInspectionRow.blob_epoch == version.source_blob_epoch,
            )
        )
        assert inspection is not None
        inspection.canonical_media_type = "image/png"
    assert preview_api.client.get(second_url).status_code == 404

    markdown = _upload(
        preview_api,
        filename="raw.md",
        content=b"# Not an inline source\n",
        media_type="text/markdown",
    ).json()["data"]
    markdown_source_url = _preview_source_url(
        preview_api,
        markdown["id"],
        markdown["current_version"]["id"],
    )
    assert preview_api.client.get(markdown_source_url).status_code == 404


@pytest.mark.parametrize(
    ("filename", "source", "media_type", "kind", "codecs", "duration_ms"),
    [
        ("raw.wav", _valid_wav(), "audio/wav", "audio", [], 10),
        ("raw.mp4", _valid_mp4(), "video/mp4", "video", ["avc1"], None),
    ],
)
def test_validated_media_manifest_exposes_codecs_and_duration(
    preview_api: _PreviewApi,
    filename: str,
    source: bytes,
    media_type: str,
    kind: str,
    codecs: list[str],
    duration_ms: int | None,
) -> None:
    uploaded = _upload(
        preview_api,
        filename=filename,
        content=source,
        media_type=media_type,
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["data"]
    version = item["current_version"]
    source_url = _preview_source_url(preview_api, item["id"], version["id"])

    manifest_response = preview_api.client.get(
        _preview_url(preview_api, item["id"], version["id"])
    )
    assert manifest_response.status_code == 200, manifest_response.text
    manifest = manifest_response.json()["data"]
    variant = next(entry for entry in manifest["variants"] if entry["kind"] == kind)
    assert variant["delivery"] == "range"
    assert variant["content_url"] == source_url
    assert variant["duration_ms"] == duration_ms
    assert variant["codecs"] == codecs


def test_media_open_ended_range_remains_seekable_above_document_chunk_limit(
    preview_api: _PreviewApi,
) -> None:
    source = _valid_wav(sample_bytes=8 * 1024 * 1024 + 4096)
    uploaded = _upload(
        preview_api,
        filename="large.wav",
        content=source,
        media_type="audio/wav",
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["data"]
    source_url = _preview_source_url(
        preview_api,
        item["id"],
        item["current_version"]["id"],
    )

    response = preview_api.client.head(
        source_url,
        headers={"Range": "bytes=0-"},
    )

    assert response.status_code == 206
    assert response.content == b""
    assert response.headers["content-length"] == str(len(source))
    assert response.headers["content-range"] == (
        f"bytes 0-{len(source) - 1}/{len(source)}"
    )


def test_selected_canonical_markdown_is_exposed_as_semantic_preview(
    preview_api: _PreviewApi,
) -> None:
    uploaded = _upload(
        preview_api,
        filename="semantic.md",
        content=b"# Semantic Preview\n\nBody\n",
        media_type="text/markdown",
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["data"]
    version = item["current_version"]

    conversion = preview_api.client.app.state.container.services.library_conversion
    worker = OneShotWorker(job_queue=conversion.job_queue)
    worker.library_conversion_service = conversion
    with preview_api.session_factory.begin() as session:
        result = worker.dispatch_once(
            session,
            workspace_id=preview_api.workspace_id,
            job_types={LIBRARY_CONVERSION_JOB_TYPE},
        )
        assert result is not None and result.status == "completed"

    response = preview_api.client.get(
        _preview_url(preview_api, item["id"], version["id"])
    )

    assert response.status_code == 200, response.text
    manifest = response.json()["data"]
    markdown = next(
        variant
        for variant in manifest["variants"]
        if variant["renderer_contract"] == "core.markdown.v1"
    )
    assert markdown["source"] == "semantic"
    assert markdown["delivery"] == "text"
    assert markdown["content_url"].startswith(_library_url(preview_api, "/artifacts/"))
    content = preview_api.client.get(markdown["content_url"])
    assert content.status_code == 200, content.text
    assert b"Semantic Preview" in content.content

    with preview_api.session_factory.begin() as session:
        stale_version = session.get(LibraryItemVersion, UUID(version["id"]))
        assert stale_version is not None
        stale_version.selected_conversion_attempt_id = None
    assert preview_api.client.get(markdown["content_url"]).status_code == 404


def test_table_semantic_variant_has_markdown_fallback(
    preview_api: _PreviewApi,
) -> None:
    uploaded = _upload(
        preview_api,
        filename="rows.csv",
        content=b"name,value\nalpha,1\n",
        media_type="text/csv",
    )
    assert uploaded.status_code == 201, uploaded.text
    item = uploaded.json()["data"]
    conversion = preview_api.client.app.state.container.services.library_conversion
    worker = OneShotWorker(job_queue=conversion.job_queue)
    worker.library_conversion_service = conversion
    with preview_api.session_factory.begin() as session:
        result = worker.dispatch_once(
            session,
            workspace_id=preview_api.workspace_id,
            job_types={LIBRARY_CONVERSION_JOB_TYPE},
        )
        assert result is not None and result.status == "completed"

    manifest = preview_api.client.get(
        _preview_url(
            preview_api,
            item["id"],
            item["current_version"]["id"],
        )
    ).json()["data"]
    semantic = [
        variant for variant in manifest["variants"] if variant["source"] == "semantic"
    ]
    assert [variant["renderer_contract"] for variant in semantic[:2]] == [
        "core.table.v1",
        "core.markdown.v1",
    ]
    assert semantic[0]["content_url"] == semantic[1]["content_url"]
