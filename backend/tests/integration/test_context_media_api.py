import os
import sys
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.app.container import assemble
from backend.app.main import create_app
from backend.app.settings import Settings
from backend.context_media.domain import CONTEXT_MEDIA_UPLOAD_POLICY
from backend.converters.external_protocol import ExternalProcessConverter
from backend.media.domain import (
    MediaStagingBytesExceededError,
    MediaStagingLimitExceededError,
)
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.context_media import (
    ContextMediaAsset,
    ContextMediaLogicalCharge,
    ContextMediaLogicalQuotaUsage,
    ContextMediaUploadRequest,
    ContextMediaUsage,
)
from backend.models.library import (
    LibraryItemVersion,
    LibraryLogicalQuotaUsage,
)
from backend.models.mcp_chat import McpChatSession, McpChatToolCallArtifact
from backend.models.media import (
    BlobIncarnationRow,
    MediaPhysicalCharge,
    MediaStagingLease,
    SecurityBlockedBlobRow,
    StoredBlobRow,
    WorkspaceMediaQuotaUsage,
)
from backend.models.workspace import Workspace
from backend.services.context.media_upload import ContextMediaUploadService
from backend.services.context.public_page_exposure import grant_public_page_exposure
from backend.services.library.ingest import LibraryUploadAdmissionService
from backend.tests.conftest import authenticate_test_client_in_workspace
from backend.tests.utils.context_commands import merge_binding

# 1x1 transparent PNG accepted by both Library and Context validators.
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c"
    "020000000b4944415478da6364f80f00010501012718e3660000000049454e44"
    "ae426082"
)
SECOND_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000d49444154789c63f8cfc0f01f00050001ff89993d1d000000004945"
    "4e44ae426082"
)

_CONVERTER_HEALTH_READY: set = set()
# Mirrors the inherited-environment allowlist in ``_run_bounded``.
_CONVERTER_ENV_NAMES = ("LANG", "LC_ALL", "SYSTEMROOT", "WINDIR")


def _is_bundled_host(command) -> bool:
    return (
        len(command) == 5
        and command[0] == sys.executable
        and command[1:4] == ("-m", "backend.worker.converter_host", "--converter")
    )


@pytest.fixture
def cached_converter_health(monkeypatch):
    """Run each bundled converter's health handshake once per module and worker.

    Every per-test container builds a fresh ``ConverterRegistry`` whose first
    readiness check spawns the converter subprocess (~0.26 s). Tests that only
    consume the readiness result opt in; handshake, mismatch and failure
    behavior stays covered, uncached, by ``test_converter_adapters.py``. Only
    the first-party bundled host (``<python> -m backend.worker.converter_host
    --converter <id>``) is cached, and only a ready result is remembered, keyed
    by command, descriptor, timeout and the environment values the subprocess
    inherits. Every other provider runs the real healthcheck unchanged.
    """

    real = ExternalProcessConverter.healthcheck

    def _healthcheck(self, *, timeout_seconds=5.0):
        if not _is_bundled_host(self._command):
            return real(self, timeout_seconds=timeout_seconds)
        key = (
            self._command,
            self._descriptor,
            timeout_seconds,
            tuple(os.environ.get(name) for name in _CONVERTER_ENV_NAMES),
        )
        if key in _CONVERTER_HEALTH_READY:
            return True, None
        result = real(self, timeout_seconds=timeout_seconds)
        if result == (True, None):
            _CONVERTER_HEALTH_READY.add(key)
        return result

    monkeypatch.setattr(ExternalProcessConverter, "healthcheck", _healthcheck)


def _make_client(session_factory) -> TestClient:
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="context-media-test-secret",
    )
    container = assemble(settings, session_factory=session_factory)
    client = TestClient(create_app(settings=settings, container=container))
    authenticate_test_client_in_workspace(
        client,
        session_factory,
        email="context-media-owner@example.com",
        workspace_slug="default",
    )
    return client


def _make_signup_client(session_factory) -> TestClient:
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="context-media-signup-test-secret",
    )
    container = assemble(settings, session_factory=session_factory)
    return TestClient(create_app(settings=settings, container=container))


def _workspace_id(client: TestClient) -> UUID:
    response = client.get("/api/v1/workspaces")
    assert response.status_code == 200, response.text
    return UUID(response.json()["data"]["current_workspace_id"])


def _pages_url(client: TestClient) -> str:
    """P9.1: the canonical, workspace-scoped pages collection URL."""

    return f"/api/v1/workspaces/{_workspace_id(client)}/context/pages"


def _create_editing_page(
    client: TestClient,
    workspace_id: UUID,
) -> dict:
    """Create a private editing page and use the returned page identity."""
    response = client.post(f"/api/v1/workspaces/{workspace_id}/context/pages", json={})
    assert response.status_code == 201, response.text
    page = response.json()["data"]
    assert page["workspace_id"] == str(workspace_id)
    assert page["version_status"] == "draft"
    return page


def test_context_media_capabilities_publish_central_upload_policy(
    session_factory,
) -> None:
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)

    response = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/media/capabilities"
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["exact_draft_upload"] is True
    assert data["max_upload_bytes"] == CONTEXT_MEDIA_UPLOAD_POLICY.max_upload_bytes


@pytest.mark.usefixtures("cached_converter_health")
def test_new_signup_personal_workspace_accepts_first_context_upload(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_signup_client(session_factory)

    signup = client.post(
        "/api/v1/auth/signup",
        json={
            "email": "first-context-upload@example.com",
            "password": "correct-password",
        },
    )
    assert signup.status_code == 201, signup.text
    workspace_id = _workspace_id(client)
    editing_page = _create_editing_page(client, workspace_id)
    uploaded = _upload_editing_png(client, page=editing_page, marker_uuid=uuid4())
    assert uploaded.status_code == 200, uploaded.text


def _upload_png(
    client: TestClient,
    *,
    page: dict,
    filename: str,
) -> dict:
    response = client.post(
        f"{_pages_url(client)}/{page['id']}/media",
        data={"marker_uuid": str(uuid4()), "editing_version_id": page["version_id"]},
        files={"file": (filename, PNG_BYTES, "image/png")},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _upload_editing_png(
    client: TestClient,
    *,
    page: dict,
    marker_uuid: UUID,
    content: bytes = PNG_BYTES,
    media_type: str = "image/png",
) -> object:
    return client.post(
        f"{_pages_url(client)}/{page['id']}/media",
        data={
            "marker_uuid": str(marker_uuid),
            "editing_version_id": page["version_id"],
        },
        files={"file": ("canonical.png", content, media_type)},
    )


def _issue_upload_ticket(owner, workspace_id, page, marker):
    issued = owner.post(
        "/api/v1/auth/tokens",
        json={
            "workspace_grants": [{"workspace_id": str(workspace_id)}],
            "name": "Context image upload",
            "scopes": ["mcp:write"],
        },
    )
    assert issued.status_code == 201, issued.text
    pat = issued.json()["data"]["plain_token"]
    client = TestClient(owner.app)
    response = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {pat}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "upload_image",
                "arguments": {
                    "workspace_id": str(workspace_id),
                    "page_id": page["id"],
                    "version_id": page["version_id"],
                    "marker_uuid": str(marker),
                    "filename": "bound.png",
                    "mime_type": "image/png",
                    "sha256": sha256(PNG_BYTES).hexdigest(),
                    "conversation_token": "new",
                },
            },
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]["structuredContent"]
    assert result["envelope"]["result_status"] == "succeeded", result["envelope"]
    upload = result["data"]["upload"]
    assert upload["exact_draft_upload"] is True
    assert upload["url"] == (
        f"{client.base_url}/api/v1/workspaces/{workspace_id}/context/pages/{page['id']}/media"
    )
    return client, upload, result["envelope"]["conversation_token"]


def _redeem_upload_ticket(client, upload, *, page, marker, content):
    return client.post(
        upload["url"],
        headers={"Authorization": upload["authorization"]},
        data={"marker_uuid": str(marker), "editing_version_id": page["version_id"]},
        files={"file": ("multipart.png", content, "image/png")},
    )


def test_pat_upload_ticket_rejects_different_image(
    session_factory, monkeypatch, tmp_path
):
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    monkeypatch.setenv("DTXWIKI_MCP_HTTP_MODE", "json_stateless")
    owner = _make_client(session_factory)
    workspace_id = _workspace_id(owner)
    page = _create_editing_page(owner, workspace_id)
    marker = uuid4()
    client, upload, conversation_token = _issue_upload_ticket(
        owner, workspace_id, page, marker
    )

    def chat_write_count(session):
        return session.scalar(
            select(McpChatSession.write_count).where(
                McpChatSession.workspace_id == workspace_id,
                McpChatSession.mcp_session_id == conversation_token,
            )
        )

    creation_edges = (
        select(func.count())
        .select_from(McpChatToolCallArtifact)
        .where(
            McpChatToolCallArtifact.workspace_id == workspace_id,
            McpChatToolCallArtifact.resource_id == marker,
            McpChatToolCallArtifact.verb == "created",
        )
    )

    def unexpected_image_decode(*_args, **_kwargs):
        pytest.fail("ticket digest mismatch reached the image decoder")

    with monkeypatch.context() as patch:
        patch.setattr(
            "backend.services.context.image_ingest.validate_context_image",
            unexpected_image_decode,
        )
        rejected = _redeem_upload_ticket(
            client, upload, page=page, marker=marker, content=SECOND_PNG_BYTES
        )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error_code"] == "media_content_mismatch"
    with session_factory() as session:
        assert session.get(ContextMediaAsset, (workspace_id, marker)) is None
        assert session.scalar(creation_edges) == 0
        assert chat_write_count(session) == 0

    accepted = _redeem_upload_ticket(
        client, upload, page=page, marker=marker, content=PNG_BYTES
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()["data"]
    assert result["version_id"] == page["version_id"]
    assert result["logical_ref"] == f"dtx-media://asset/{marker}"
    assert result["sha256"] == sha256(PNG_BYTES).hexdigest()
    retry = _redeem_upload_ticket(
        client, upload, page=page, marker=marker, content=PNG_BYTES
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"] == result
    with session_factory() as session:
        assert session.scalar(creation_edges) == 1
        assert chat_write_count(session) == 1


def test_ticket_does_not_create_another_draft_when_published_during_upload(
    session_factory, monkeypatch, tmp_path
):
    from backend.media.application import InstallValidatedBlob

    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    monkeypatch.setenv("DTXWIKI_MCP_HTTP_MODE", "json_stateless")
    owner = _make_client(session_factory)
    workspace_id = _workspace_id(owner)
    page = _create_editing_page(owner, workspace_id)
    marker = uuid4()
    client, upload, _ = _issue_upload_ticket(owner, workspace_id, page, marker)

    execute = InstallValidatedBlob.execute

    def publish_after_install(installer, **kwargs):
        result = execute(installer, **kwargs)
        _publish_editing(owner, page, body_md="# Published during upload")
        return result

    monkeypatch.setattr(InstallValidatedBlob, "execute", publish_after_install)
    rejected = _redeem_upload_ticket(
        client, upload, page=page, marker=marker, content=PNG_BYTES
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error_code"] == "context_draft_closed"
    with session_factory() as session:
        assert session.get(ContextMediaAsset, (workspace_id, marker)) is None
        assert session.get(ContextMediaUploadRequest, (workspace_id, marker)) is None
        assert (
            session.scalar(
                select(func.count())
                .select_from(ContextPageVersion)
                .where(
                    ContextPageVersion.page_id == UUID(page["id"]),
                    ContextPageVersion.version_status == "draft",
                )
            )
            == 0
        )


@pytest.mark.parametrize(
    ("error_type", "status_code", "retry_after"),
    (
        (MediaStagingLimitExceededError, 429, "60"),
        (MediaStagingBytesExceededError, 413, None),
    ),
)
def test_staging_failures_share_one_contract_across_canonical_upload_surfaces(
    session_factory,
    tmp_path,
    monkeypatch,
    error_type,
    status_code,
    retry_after,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    editing_page = _create_editing_page(client, workspace_id)

    def reject_context_upload(*_args, **_kwargs):
        raise error_type

    async def reject_library_upload(*_args, **_kwargs):
        raise error_type

    monkeypatch.setattr(ContextMediaUploadService, "register", reject_context_upload)
    monkeypatch.setattr(LibraryUploadAdmissionService, "admit", reject_library_upload)

    canonical = _upload_editing_png(client, page=editing_page, marker_uuid=uuid4())
    library = client.post(
        f"/api/v1/workspaces/{workspace_id}/library/items",
        files={"file": ("library.png", PNG_BYTES, "image/png")},
    )

    for response in (canonical, library):
        assert response.status_code == status_code, response.text
        assert response.json()["error_code"] == error_type.error_code
        assert response.headers.get("Retry-After") == retry_after


def test_canonical_context_media_editing_upload_contract(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    editing_page = _create_editing_page(client, workspace_id)
    marker = uuid4()

    first = _upload_editing_png(client, page=editing_page, marker_uuid=marker)
    assert first.status_code == 200, first.text
    payload = first.json()["data"]
    assert payload["asset_id"] == str(marker)
    assert payload["editing_revision"] == editing_page["editing_revision"]
    assert payload["content_hash"] == editing_page["content_hash"]
    assert payload["content_url"] == _version_content_url(client, editing_page, payload)

    unsupported = _upload_editing_png(
        client,
        page=editing_page,
        marker_uuid=uuid4(),
        content=b"II*\x00-not-enabled",
        media_type="image/tiff",
    )
    assert unsupported.status_code == 415
    assert unsupported.json()["envelope"]["error_code"] == ("media_type_unsupported")


def test_context_logical_quota_rejection_keeps_installed_orphan_accounted(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    editing_page = _create_editing_page(client, workspace_id)
    first_marker = uuid4()

    first = _upload_editing_png(client, page=editing_page, marker_uuid=first_marker)
    assert first.status_code == 200, first.text
    with session_factory.begin() as session:
        usage = session.get(ContextMediaLogicalQuotaUsage, workspace_id)
        assert usage is not None and usage.charged_bytes == len(PNG_BYTES)
        usage.limit_bytes = usage.charged_bytes

    retry = _upload_editing_png(client, page=editing_page, marker_uuid=first_marker)
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"] == first.json()["data"]

    blob_root = tmp_path / "library"
    files_before = {path for path in blob_root.rglob("*") if path.is_file()}
    rejected = _upload_editing_png(
        client,
        page=editing_page,
        marker_uuid=uuid4(),
        content=SECOND_PNG_BYTES,
    )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error_code"] == "media_quota_exceeded"

    with session_factory() as session:
        usage = session.get(ContextMediaLogicalQuotaUsage, workspace_id)
        assert usage is not None and usage.charged_bytes == len(PNG_BYTES)
        physical_usage = session.get(WorkspaceMediaQuotaUsage, workspace_id)
        assert physical_usage is not None
        assert physical_usage.charged_bytes == len(PNG_BYTES) + len(SECOND_PNG_BYTES)
        for model, expected in (
            (ContextMediaAsset, 1),
            (ContextMediaLogicalCharge, 1),
            (StoredBlobRow, 2),
            (BlobIncarnationRow, 2),
        ):
            assert session.scalar(select(func.count()).select_from(model)) == expected
        charged = select(func.sum(MediaPhysicalCharge.byte_size)).where(
            MediaPhysicalCharge.state == "charged"
        )
        assert session.scalar(charged) == physical_usage.charged_bytes
    files_after = {path for path in blob_root.rglob("*") if path.is_file()}
    assert len(files_after - files_before) == 1


def _publish_editing(client: TestClient, page: dict, *, body_md: str) -> dict:
    """Save, submit, (approve,) and publish a page-first "editing" page.

    P8.1: an "editing" row now stays "editing" through any number of
    autosaves (author-private, per P2.2/P2.6) -- only an explicit
    submit-for-review call flips it to "draft", so that step is required
    here before publish is reachable at all.
    """
    saved = _autosave(client, page, body_md=body_md)
    submitted_response = client.post(
        f"{_pages_url(client)}/{page['id']}/submit-for-review",
        json={
            "idempotency_key": f"submit-{uuid4()}",
            "version_id": saved["version_id"],
            "expected_editing_revision": saved["editing_revision"],
        },
    )
    assert submitted_response.status_code == 200, submitted_response.text
    saved = submitted_response.json()["data"]
    preview_response = client.post(
        f"{_pages_url(client)}/{page['id']}/merge-preview",
        json={"version_id": saved["version_id"]},
    )
    assert preview_response.status_code == 200, preview_response.text
    preview = preview_response.json()["data"]
    response = client.post(
        f"{_pages_url(client)}/{page['id']}/versions/{saved['version_id']}/publish",
        json={
            "reason": "media integration fixture",
            "idempotency_key": f"publish-{uuid4()}",
            "expected_editing_revision": preview["editing_revision"],
            "expected_published_version_id": preview["published_version_id"],
            "result_hash": preview["result"]["result_hash"],
            "publish_despite_findings": False,
            "expected_content_hash": saved["content_hash"],
            "expected_references_hash": saved["references_hash"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _submit_editing(client: TestClient, page: dict) -> dict:
    """Explicitly close ``page``'s own open "editing" row for review (P8.1)."""

    response = client.post(
        f"{_pages_url(client)}/{page['id']}/submit-for-review",
        json={
            "idempotency_key": f"submit-{uuid4()}",
            "version_id": page["version_id"],
            "expected_editing_revision": page["editing_revision"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _autosave(client: TestClient, page: dict, *, body_md: str) -> dict:
    if page["version_status"] != "draft":
        opened = client.post(
            f"{_pages_url(client)}/{page['id']}/begin-edit",
            json={"from": page["version_id"], "idempotency_key": f"begin-{uuid4()}"},
        )
        assert opened.status_code == 200, opened.text
        page = opened.json()["data"]
    response = client.post(
        f"{_pages_url(client)}/{page['id']}/autosave",
        json={
            "idempotency_key": f"autosave-{uuid4()}",
            "title": "Context Media",
            "body_md": body_md,
            "version_id": page["version_id"],
            "base_version_id": page["version_id"],
            "base_content_hash": page["content_hash"],
            "expected_editing_revision": page["editing_revision"],
            "base_snapshot": {
                "body_md": page["body_md"],
                "page_metadata": page.get("page_metadata", {}),
            },
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _version_content_url(client: TestClient, page: dict, asset: dict) -> str:
    return (
        f"{_pages_url(client)}/{page['id']}/versions/{page['version_id']}"
        f"/media/{asset['asset_id']}/content"
    )


def _expose_media_page(session_factory, workspace_id, page, visibility, scope):
    with session_factory.begin() as session:
        session.get(Workspace, workspace_id).visibility = visibility
        context_page = session.get(ContextPage, UUID(page["id"]))
        grant_public_page_exposure(
            context_page,
            scope=scope,
            version_id=context_page.current_published_version_id,
        )


@pytest.mark.usefixtures("cached_converter_health")
def test_context_media_http_vertical_editing_preview_public_and_delete(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    library_upload = client.post(
        f"/api/v1/workspaces/{workspace_id}/library/items",
        files={"file": ("library.png", PNG_BYTES, "image/png")},
    )
    assert library_upload.status_code == 201, library_upload.text
    library_version_id = UUID(library_upload.json()["data"]["current_version"]["id"])
    editing_page = _create_editing_page(client, workspace_id)
    used = _upload_png(client, page=editing_page, filename="used.png")
    unused = _upload_png(client, page=editing_page, filename="unused.png")

    with session_factory() as session:
        leases = session.scalars(select(MediaStagingLease)).all()
        quota = session.get(WorkspaceMediaQuotaUsage, workspace_id)
        assets = session.scalars(select(ContextMediaAsset)).all()
        library_version = session.get(LibraryItemVersion, library_version_id)
        context_logical_usage = session.get(ContextMediaLogicalQuotaUsage, workspace_id)
        library_source_usage = session.get(
            LibraryLogicalQuotaUsage,
            {"workspace_id": workspace_id, "quota_kind": "source"},
        )
    assert len(leases) == 3
    assert {lease.state for lease in leases} == {"deleted"}
    assert quota is not None and quota.charged_bytes == len(PNG_BYTES)
    assert len(assets) == 2
    assert (
        context_logical_usage is not None
        and context_logical_usage.charged_bytes == 2 * len(PNG_BYTES)
    )
    assert (
        library_source_usage is not None
        and library_source_usage.charged_bytes == len(PNG_BYTES)
    )
    assert {(asset.blob_id, asset.blob_epoch) for asset in assets} == {
        (library_version.source_blob_id, library_version.source_blob_epoch)
    }

    editing_read = client.get(used["content_url"])
    assert editing_read.status_code == 200
    assert editing_read.content == PNG_BYTES
    assert editing_read.headers["cache-control"] == "no-store"
    assert used["sha256"] not in editing_read.headers["etag"]

    page = _publish_editing(
        client,
        body_md=f"![diagram]({used['logical_ref']})",
        page=editing_page,
    )
    assert client.get(used["content_url"]).status_code == 200
    assert client.get(unused["content_url"]).status_code == 200

    exact_url = _version_content_url(client, page, used)
    exact = client.get(exact_url)
    assert exact.status_code == 200
    assert exact.content == PNG_BYTES
    assert exact.headers["accept-ranges"] == "bytes"
    exact_etag = exact.headers["etag"]
    partial = client.get(exact_url, headers={"Range": "bytes=1-3"})
    assert partial.status_code == 206
    assert partial.content == PNG_BYTES[1:4]
    assert partial.headers["content-range"] == f"bytes 1-3/{len(PNG_BYTES)}"
    assert partial.headers["content-length"] == "3"
    partial_head = client.head(exact_url, headers={"Range": "bytes=-2"})
    assert partial_head.status_code == 206
    assert partial_head.content == b""
    assert partial_head.headers["content-range"] == (
        f"bytes {len(PNG_BYTES) - 2}-{len(PNG_BYTES) - 1}/{len(PNG_BYTES)}"
    )
    matching_if_range = client.get(
        exact_url,
        headers={"Range": "bytes=0-1", "If-Range": exact_etag},
    )
    assert matching_if_range.status_code == 206
    assert matching_if_range.content == PNG_BYTES[:2]
    stale_if_range = client.get(
        exact_url,
        headers={"Range": "bytes=0-1", "If-Range": '"stale"'},
    )
    assert stale_if_range.status_code == 200
    assert stale_if_range.content == PNG_BYTES
    unchanged = client.get(exact_url, headers={"If-None-Match": exact_etag})
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    invalid_range = client.get(exact_url, headers={"Range": "bytes=4-2"})
    assert invalid_range.status_code == 416
    assert invalid_range.json()["error_code"] == "media_range_invalid"
    assert invalid_range.headers["content-range"] == f"bytes */{len(PNG_BYTES)}"

    viewer = TestClient(client.app)
    authenticate_test_client_in_workspace(
        viewer,
        session_factory,
        email="context-media-viewer@example.com",
        workspace_slug="default",
        role="viewer",
    )
    assert viewer.get(exact_url).status_code == 200

    draft = _autosave(
        client,
        page,
        body_md=f"![diagram]({used['logical_ref']})\n\nDraft only.",
    )
    draft_url = _version_content_url(client, draft, used)
    assert client.get(draft_url).status_code == 200
    assert viewer.get(draft_url).status_code == 404
    assert viewer.get(draft_url, headers={"Range": "bytes=4-2"}).status_code == 404

    unused_list = client.get(f"{_pages_url(client)}/{page['id']}/media?usage=unused")
    assert unused_list.status_code == 200, unused_list.text
    unused_assets = unused_list.json()["data"]
    assert [item["id"] for item in unused_assets] == [unused["asset_id"]]
    preview_url = unused_assets[0]["content_url"]
    assert client.get(preview_url).status_code == 200
    assert viewer.get(preview_url).status_code == 200

    _expose_media_page(session_factory, workspace_id, page, "public", "indexed_web")

    public_url = (
        f"/api/v1/public/w/default/pages/{page['slug']}/media/{used['asset_id']}"
    )
    public_read = client.get(public_url)
    assert public_read.status_code == 200
    assert public_read.content == PNG_BYTES
    assert "X-Robots-Tag" not in public_read.headers
    public_etag = public_read.headers["etag"]
    _expose_media_page(session_factory, workspace_id, page, "team", "unlisted_web")
    unlisted_read = client.get(public_url)
    assert unlisted_read.status_code == 200
    assert unlisted_read.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert unlisted_read.headers["Cache-Control"] == "no-store"

    _expose_media_page(session_factory, workspace_id, page, "public", "indexed_web")

    published = client.post(
        f"{_pages_url(client)}/{page['id']}/versions/{draft['version_id']}/publish",
        json={
            **merge_binding(
                client, _pages_url(client), page["id"], draft["version_id"]
            ),
            "reason": "publish retained media",
            "publish_despite_findings": False,
            "expected_content_hash": draft["content_hash"],
            "expected_references_hash": draft["references_hash"],
        },
    )
    assert published.status_code == 200, published.text
    republished_read = client.get(public_url)
    assert republished_read.status_code == 200
    assert republished_read.content == PNG_BYTES
    assert republished_read.headers["etag"] != public_etag
    assert viewer.get(exact_url).status_code == 404
    assert client.get(exact_url).status_code == 200

    unused_public = public_url.replace(used["asset_id"], unused["asset_id"])
    unused_public_read = client.get(unused_public)
    assert unused_public_read.status_code == 404
    assert unused_public_read.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert unused_public_read.headers["Cache-Control"] == "no-store"

    refreshed_unused = client.get(
        f"{_pages_url(client)}/{page['id']}/media?usage=unused"
    ).json()["data"]
    deleted = client.delete(
        f"/api/v1/workspaces/{workspace_id}/context/media/assets/{unused['asset_id']}",
        headers={"If-Match": refreshed_unused[0]["usage_token"]},
    )
    assert deleted.status_code == 200, deleted.text
    assert client.get(preview_url).status_code == 404


def test_context_media_in_place_autosave_replaces_exact_version_usage(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    editing_page = _create_editing_page(client, workspace_id)
    asset_a = _upload_png(client, page=editing_page, filename="asset-a.png")
    asset_b = _upload_png(client, page=editing_page, filename="asset-b.png")
    created = _publish_editing(
        client,
        body_md=f"![a]({asset_a['logical_ref']})",
        page=editing_page,
    )

    first = _autosave(client, created, body_md=f"![b]({asset_b['logical_ref']})")
    second = _autosave(client, first, body_md=f"![a]({asset_a['logical_ref']})")
    assert second["version_id"] == first["version_id"]

    assert client.get(_version_content_url(client, second, asset_a)).status_code == 200
    assert client.get(_version_content_url(client, second, asset_b)).status_code == 404


def test_withdrawn_draft_upload_can_be_reused_from_its_retained_commit(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    editing_page = _create_editing_page(client, workspace_id)
    orphaned_asset = _upload_png(client, page=editing_page, filename="orphaned.png")

    discard = client.post(
        f"{_pages_url(client)}/{editing_page['id']}/discard-edit",
        json={
            "idempotency_key": f"discard-{uuid4()}",
            "version_id": editing_page["version_id"],
        },
    )
    assert discard.status_code == 204, discard.text

    reopened = client.post(
        f"{_pages_url(client)}/{editing_page['id']}/begin-edit",
        json={
            "idempotency_key": f"begin-{uuid4()}",
            "from": editing_page["version_id"],
        },
    )
    assert reopened.status_code == 200, reopened.text
    reopened_page = reopened.json()["data"]
    assert reopened_page["version_id"] == editing_page["version_id"]

    late_association = client.post(
        f"{_pages_url(client)}/{reopened_page['id']}/autosave",
        json={
            "idempotency_key": f"autosave-{uuid4()}",
            "title": "Late association",
            "body_md": f"![orphan]({orphaned_asset['logical_ref']})",
            "base_version_id": reopened_page["version_id"],
            "base_content_hash": reopened_page["content_hash"],
            "expected_editing_revision": reopened_page["editing_revision"],
            "version_id": reopened_page["version_id"],
            "start_from_version_id": reopened_page["start_from_version_id"],
        },
    )
    assert late_association.status_code == 200, late_association.text
    assert late_association.json()["data"]["version_id"] != reopened_page["version_id"]


def test_security_blocker_hides_context_private_public_and_editing_content(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)

    page_editing = _create_editing_page(client, workspace_id)
    page_asset = _upload_png(client, page=page_editing, filename="page-blocked.png")
    page = _publish_editing(
        client,
        body_md=f"![blocked]({page_asset['logical_ref']})",
        page=page_editing,
    )
    _expose_media_page(session_factory, workspace_id, page, "public", "indexed_web")

    version_url = _version_content_url(client, page, page_asset)
    private_page = _create_editing_page(client, workspace_id)
    private_asset = _upload_png(client, page=private_page, filename="private.png")
    public_url = (
        f"/api/v1/public/w/default/pages/{page['slug']}/media/{page_asset['asset_id']}"
    )
    authorized_etags = {}
    for url in (version_url, public_url, private_asset["content_url"]):
        authorized = client.get(url)
        assert authorized.status_code == 200, url
        authorized_etags[url] = authorized.headers["etag"]

    with session_factory.begin() as session:
        asset = session.get(
            ContextMediaAsset, (workspace_id, UUID(page_asset["asset_id"]))
        )
        session.add(
            SecurityBlockedBlobRow(
                workspace_id=workspace_id,
                blob_id=asset.blob_id,
                blob_epoch=asset.blob_epoch,
                generation=1,
                state="quarantined",
                reason_code="integration_test_block",
            )
        )

    for url, etag in authorized_etags.items():
        assert client.get(url, headers={"If-None-Match": etag}).status_code == 404, url


def test_context_media_save_rolls_back_on_foreign_reference(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    page = _create_editing_page(client, workspace_id)
    rejected = client.post(
        f"{_pages_url(client)}/{page['id']}/autosave",
        json={
            "idempotency_key": "t-6",
            "title": "Context Media",
            "body_md": f"![foreign](dtx-media://asset/{uuid4()})",
            "version_id": page["version_id"],
            "base_version_id": page["version_id"],
            "base_content_hash": page["content_hash"],
            "expected_editing_revision": 1,
        },
    )
    assert rejected.status_code == 422, rejected.text
    with session_factory() as session:
        version = session.get(ContextPageVersion, UUID(page["version_id"]))
        assert session.scalar(select(ContextMediaUsage)) is None
    assert version is not None and version.version_status == "draft"
    assert version.body_md == page["body_md"]
    assert version.editing_revision == 1


def test_upload_rejects_closed_foreign_and_wrong_page_editing_versions(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    client = _make_client(session_factory)
    workspace_id = _workspace_id(client)
    page = _create_editing_page(client, workspace_id)
    other_page = _create_editing_page(client, workspace_id)
    other_editor = TestClient(client.app)
    authenticate_test_client_in_workspace(
        other_editor,
        session_factory,
        email="foreign-upload-editor@example.com",
        workspace_slug="default",
        role="editor",
    )
    foreign = _upload_editing_png(other_editor, page=page, marker_uuid=uuid4())
    assert foreign.status_code == 200, foreign.text
    wrong_page = _upload_editing_png(
        client,
        page={**page, "version_id": other_page["version_id"]},
        marker_uuid=uuid4(),
    )
    assert wrong_page.status_code == 404, wrong_page.text
    assert wrong_page.json()["error_code"] == "not_found"
    saved = _autosave(client, page, body_md="# closed\n")
    _submit_editing(client, saved)
    withdrawn = client.post(
        f"{_pages_url(client)}/{page['id']}/discard-edit",
        json={"version_id": page["version_id"], "idempotency_key": "close-upload"},
    )
    assert withdrawn.status_code == 204, withdrawn.text
    closed = _upload_editing_png(client, page=page, marker_uuid=uuid4())
    assert closed.status_code == 409, closed.text
    assert closed.json()["error_code"] == "context_draft_closed"
    with session_factory() as session:
        assert session.scalar(select(func.count()).select_from(ContextMediaAsset)) == 1
        untouched = session.get(ContextPageVersion, UUID(other_page["version_id"]))
        assert untouched.version_status == "draft"

    shared = client.post(
        _pages_url(client),
        json={"title": "Shared upload", "body_md": "# Shared upload"},
    ).json()["data"]
    _submit_editing(client, shared)
    locked = _upload_editing_png(client, page=shared, marker_uuid=uuid4())
    assert locked.status_code == 200, locked.text


def test_asset_delete_checks_usage_token_for_other_editor(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    owner = _make_client(session_factory)
    workspace_id = _workspace_id(owner)
    page = _create_editing_page(owner, workspace_id)
    asset = _upload_png(owner, page=page, filename="private.png")
    editor = TestClient(owner.app)
    authenticate_test_client_in_workspace(
        editor,
        session_factory,
        email="delete-other-editor@example.com",
        workspace_slug="default",
        role="editor",
    )
    url = f"/api/v1/workspaces/{workspace_id}/context/media/assets/{asset['asset_id']}"
    denied = editor.delete(url, headers={"If-Match": "stale"})
    assert denied.status_code == 412, denied.text
    assert denied.json()["error_code"] == "media_usage_token_stale"
    assert owner.get(asset["content_url"]).status_code == 200
    listing = owner.get(f"{_pages_url(owner)}/{page['id']}/media?usage=unused")
    assert listing.status_code == 200, listing.text
    assert [item["id"] for item in listing.json()["data"]] == [asset["asset_id"]]
    token = listing.json()["data"][0]["usage_token"]
    deleted = editor.delete(url, headers={"If-Match": token})
    assert deleted.status_code == 200, deleted.text
    assert owner.get(asset["content_url"]).status_code == 404


def test_page_media_listing_shares_another_authors_editing_uploads(
    session_factory,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("DTXWIKI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DTXWIKI_LIBRARY_BLOB_ROOT", str(tmp_path / "library"))
    owner = _make_client(session_factory)
    workspace_id = _workspace_id(owner)
    page = _create_editing_page(owner, workspace_id)
    published = _publish_editing(owner, page, body_md="# Shared Media Target")
    media_url = f"{_pages_url(owner)}/{published['id']}/media"
    asset = _upload_png(owner, page=published, filename="owner-private-secret.png")
    assert asset["version_id"] != published["version_id"]

    editor = TestClient(owner.app)
    authenticate_test_client_in_workspace(
        editor,
        session_factory,
        email="media-listing-other-editor@example.com",
        workspace_slug="default",
        role="editor",
    )

    foreign_listing = editor.get(f"{media_url}?usage=unused")
    assert foreign_listing.status_code == 200, foreign_listing.text
    foreign_items = foreign_listing.json()["data"]
    assert [item["id"] for item in foreign_items] == [asset["asset_id"]]
    assert foreign_items[0]["can_delete"] is True
    assert foreign_items[0]["original_filename"] == "owner-private-secret.png"
    assert asset["version_id"] in foreign_items[0]["content_url"]

    used_listing = editor.get(f"{media_url}?usage=used")
    assert used_listing.status_code == 200, used_listing.text
    assert used_listing.json()["data"] == []

    # Uninserted previews follow the creating version's visibility.
    assert editor.get(asset["content_url"]).status_code == 200
