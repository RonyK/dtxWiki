from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from io import BytesIO
from uuid import UUID, uuid4

import anyio
import pytest
from PIL import Image
from sqlalchemy import select

from backend.app.container import DatabaseProvider, ServiceRegistry, ToolCallContext
from backend.context_media.domain.policy import MAX_CONTEXT_IMAGE_UPLOAD_BYTES
from backend.mcp.protocol.runner import call_tool_async
from backend.mcp.router import dispatch, resolve_target_actor
from backend.mcp.upload_tools import upload_image
from backend.models.context import ContextPage
from backend.models.context_media import ContextMediaAsset
from backend.models.mcp_trace import MCPToolCall
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.policy.rbac import grant_workspace_membership
from backend.schemas.mcp.upload_tools import UploadImageInput, decode_image_base64
from backend.services.context.image_ingest import (
    ContextImageIngestError,
    ContextImageIngestService,
)


def _image_bytes(image_format: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", (2, 2), color=(24, 96, 160)).save(output, format=image_format)
    return output.getvalue()


PNG = _image_bytes("PNG")
JPEG = _image_bytes("JPEG")
GIF = _image_bytes("GIF")
WEBP = _image_bytes("WEBP")


@pytest.fixture
def actor(mcp_default_actor):
    return mcp_default_actor(scopes=("draft-write",))


def _workspace_id(page_service) -> UUID:
    with page_service.session_factory() as session:
        return session.scalar(select(Workspace).where(Workspace.slug == "default")).id


@pytest.fixture
def upload_payload(page_service, actor):
    page = page_service.create_page_first(
        workspace_slug="default",
        actor_kind=actor.actor_kind,
        actor_id=actor.actor_id,
        actor_provenance="mcp_client",
    )
    return _payload(actor.workspace_id, page_id=page.id, version_id=page.version_id)


def _payload(
    workspace_id: UUID,
    content: bytes = PNG,
    *,
    page_id,
    version_id,
):
    return {
        "workspace_id": str(workspace_id),
        "filename": "diagram.png",
        "mime_type": "image/png",
        "content_base64": base64.b64encode(content).decode("ascii"),
        "marker_uuid": str(uuid4()),
        "alt_text": "diagram [v1]",
        "page_id": str(page_id),
        "version_id": str(version_id),
    }


def _dispatch_upload(page_service, actor, payload):
    return dispatch(
        "upload_image",
        payload,
        actor=actor,
        page_service=page_service,
        conversation_token="upload-test-chat",
    )


def test_upload_image_accepts_format_matrix(page_service, actor, upload_payload):
    payload = dict(
        upload_payload,
        content_base64=base64.b64encode(WEBP).decode("ascii"),
        mime_type="image/webp",
    )
    response = _dispatch_upload(page_service, actor, payload)
    assert response.envelope.result_status == "succeeded"
    assert response.data.mime_type == "image/webp"
    assert response.data.logical_ref == f"dtx-media://asset/{response.data.asset_id}"
    assert response.data.content_url == (
        f"/api/v1/workspaces/{actor.workspace_id}/context/pages/{payload['page_id']}"
        f"/versions/{payload['version_id']}/media/{response.data.asset_id}/content"
    )
    assert response.data.markdown == (
        f"![diagram \\[v1\\]]({response.data.logical_ref})"
    )
    with page_service.session_factory() as session:
        key = (actor.workspace_id, response.data.asset_id)
        asset = session.get(ContextMediaAsset, key)
        assert asset.page_id == UUID(payload["page_id"])
        assert asset.created_for_version_id == UUID(payload["version_id"])


@pytest.mark.parametrize(
    ("payload_patch", "expected_code"),
    (
        ({"filename": "vector.svg", "mime_type": "image/svg+xml"}, "validation_failed"),
        ({"mime_type": "image/jpeg"}, "media_content_mismatch"),
        ({"content_base64": ""}, "validation_failed"),
    ),
)
def test_upload_image_rejects_svg_mismatch_and_empty(
    page_service, actor, upload_payload, payload_patch, expected_code
):
    response = _dispatch_upload(page_service, actor, upload_payload | payload_patch)
    assert response.envelope.result_status == "failed"
    assert response.envelope.error_code == expected_code


def test_upload_image_decoded_size_boundary():
    def encoded(content):
        payload = _payload(uuid4(), content, page_id=uuid4(), version_id=uuid4())
        payload["conversation_token"] = "new"
        request = UploadImageInput.model_validate(payload)
        return request.content_base64

    at_limit = bytes(MAX_CONTEXT_IMAGE_UPLOAD_BYTES)
    assert len(decode_image_base64(encoded(at_limit))) == MAX_CONTEXT_IMAGE_UPLOAD_BYTES
    over_limit = encoded(at_limit + b"x")
    with pytest.raises(ValueError):
        decode_image_base64(over_limit)


def test_upload_image_uses_workspace_plane_not_control_plane(
    actor, page_service, upload_payload
):
    class WorkspaceOnly:
        def control_session_factory(self):
            raise AssertionError("Upload accessed the control plane")

        def session_for(self, workspace_id):
            assert workspace_id == actor.workspace_id
            return page_service.session_factory

    ctx = ToolCallContext(
        actor=actor,
        db=WorkspaceOnly(),
        page_service=None,
        conversation_token="new",
        services=ServiceRegistry(),
        workspace_id=actor.workspace_id,
    )
    output = upload_image(upload_payload, ctx)
    assert output.envelope.result_status == "succeeded", output.envelope


def test_marker_idempotency_and_different_bytes_rejection(
    page_service, actor, upload_payload
):
    first = _dispatch_upload(page_service, actor, upload_payload)
    replay = _dispatch_upload(page_service, actor, upload_payload)
    conflict = _dispatch_upload(
        page_service,
        actor,
        dict(
            upload_payload,
            content_base64=base64.b64encode(JPEG).decode("ascii"),
            mime_type="image/jpeg",
        ),
    )

    assert first.data.reused is False
    assert replay.data.reused is True
    assert replay.data.asset_id == first.data.asset_id
    assert conflict.envelope.error_code == "media_state_changed"
    assert conflict.envelope.result_status == "conflict"
    assert conflict.envelope.retryable is False


def test_upload_image_rejects_cross_workspace_page(page_service, actor):
    workspace_id = _workspace_id(page_service)
    with page_service.session_factory.begin() as session:
        other = Workspace(slug="upload-other", title="Other", name="Other")
        session.add(other)
        session.flush()
        page = ContextPage(
            workspace_id=other.id,
            slug="other-page",
            title="Other Page",
            page_type="overview",
            lifecycle_status="draft",
        )
        session.add(page)
        session.flush()
        page_id = page.id

    response = _dispatch_upload(
        page_service,
        actor,
        _payload(
            workspace_id,
            page_id=page_id,
            version_id=uuid4(),
        ),
    )
    assert response.envelope.error_code == "not_found"


def test_upload_image_rejects_archived_page_as_not_found(page_service, actor):
    workspace_id = _workspace_id(page_service)
    with page_service.session_factory.begin() as session:
        page = ContextPage(
            workspace_id=workspace_id,
            slug="archived-upload-page",
            title="Archived Upload Page",
            page_type="overview",
            lifecycle_status="archived",
        )
        session.add(page)
        session.flush()
        page_id = page.id

    response = _dispatch_upload(
        page_service,
        actor,
        _payload(
            workspace_id,
            page_id=page_id,
            version_id=uuid4(),
        ),
    )

    assert response.envelope.error_code == "not_found"


def test_upload_image_allows_another_editor_on_shared_draft(
    page_service, actor, upload_payload
):
    foreign_actor = replace(actor, actor_id="foreign-session-editor")
    uploaded = _dispatch_upload(page_service, foreign_actor, upload_payload)
    assert uploaded.envelope.result_status == "succeeded"
    with page_service.session_factory() as session:
        key = (actor.workspace_id, uploaded.data.asset_id)
        assert session.get(ContextMediaAsset, key) is not None


@pytest.mark.parametrize(
    ("error_code", "result_status", "retryable"),
    (
        ("media_unavailable", "failed", True),
        ("media_quota_exceeded", "rejected_by_policy", False),
        ("media_install_in_progress", "conflict", True),
    ),
)
def test_upload_image_preserves_canonical_ingest_error_contract(
    page_service,
    actor,
    monkeypatch,
    upload_payload,
    error_code,
    result_status,
    retryable,
):
    def refuse(_service, *, session_factory, command):
        del session_factory, command
        raise ContextImageIngestError(error_code, f"simulated {error_code}")

    monkeypatch.setattr(ContextImageIngestService, "ingest", refuse)
    response = _dispatch_upload(page_service, actor, upload_payload)
    assert response.envelope.error_code == error_code
    assert response.envelope.result_status == result_status
    assert response.envelope.retryable is retryable


def test_upload_image_scope_role_and_token_refusals(
    page_service, mcp_default_actor, session_factory
):
    workspace_id = _workspace_id(page_service)
    scope_denied = _dispatch_upload(
        page_service,
        mcp_default_actor(scopes=("mcp:read",)),
        _payload(workspace_id, page_id=uuid4(), version_id=uuid4()),
    )
    assert scope_denied.envelope.error_code == "scope_denied"

    viewer_id = uuid4()
    with session_factory.begin() as session:
        grant_workspace_membership(
            session,
            user_id=viewer_id,
            workspace_id=workspace_id,
            role="viewer",
        )
    viewer = ActorContext(
        actor_kind="human",
        actor_id=str(viewer_id),
        user_id=viewer_id,
        scopes=("draft-write",),
        workspace_id=workspace_id,
        workspace_role="viewer",
        role="viewer",
        token_kind="session_cookie",
    )
    role_denied = resolve_target_actor(
        tool_name="upload_image",
        payload={"workspace_id": str(workspace_id)},
        actor=viewer,
        session_factory=session_factory,
        db=DatabaseProvider(None, session_factory=session_factory),
    )
    assert role_denied.error_code == "workspace_role_insufficient"

    async def run_without_token():
        return await call_tool_async(
            "upload_image",
            _payload(workspace_id, page_id=uuid4(), version_id=uuid4()),
            actor=mcp_default_actor(scopes=("draft-write",)),
            page_service=page_service,
        )

    token_denied = anyio.run(run_without_token)
    assert token_denied.structuredContent["envelope"]["error_code"] == (
        "conversation_token_required"
    )


def _call_upload(page_service, actor, payload):
    async def run():
        return await call_tool_async(
            "upload_image",
            {"conversation_token": "new", **payload},
            actor=actor,
            page_service=page_service,
        )

    return anyio.run(run)


def _upload_trace(page_service):
    with page_service.session_factory() as session:
        return session.scalars(
            select(MCPToolCall).where(MCPToolCall.tool_name == "upload_image")
        ).one()


def test_failing_upload_redacts_trace_error_chat_params_and_audit(
    page_service, actor, upload_payload
):
    secret = base64.b64encode(JPEG).decode("ascii")
    failed = _call_upload(
        page_service,
        actor,
        dict(
            upload_payload,
            content_base64=secret,
            mime_type="image/jpeg",
            # Rejected extra fields must not overwrite the computed fingerprint.
            bytes=0,
            sha256="0" * 64,
        ),
    )
    assert failed.isError is True
    assert secret not in json.dumps(failed.structuredContent)
    failure_trace = _upload_trace(page_service)
    assert secret not in json.dumps(failure_trace.input_summary)
    assert secret not in json.dumps(failure_trace.params_summary)
    assert secret not in (failure_trace.result_summary or "")
    expected_sha256 = hashlib.sha256(JPEG).hexdigest()
    assert failure_trace.input_summary.get("bytes") == len(JPEG)
    assert failure_trace.input_summary.get("sha256") == expected_sha256
    assert "content_base64" not in failure_trace.input_summary


def test_upload_redacts_base64_duplicated_into_filename(
    page_service, actor, upload_payload
):
    secret = base64.b64encode(GIF).decode("ascii")
    payload = dict(
        upload_payload,
        content_base64=secret,
        filename=f"prefix-{secret}-suffix",
        mime_type="image/gif",
    )
    result = _call_upload(page_service, actor, payload)
    assert result.isError is False
    trace = _upload_trace(page_service)
    assert secret not in json.dumps(trace.input_summary)


def test_failing_upload_scrubs_base64_even_if_an_exception_mentions_it(
    page_service, actor, upload_payload, monkeypatch
):
    secret = upload_payload["content_base64"]

    def explode(_service, *, session_factory, command):
        del session_factory
        leaked = base64.b64encode(command.content).decode("ascii")
        raise ValueError(f"simulated failure for {leaked}")

    monkeypatch.setattr(ContextImageIngestService, "ingest", explode)

    failed = _call_upload(page_service, actor, upload_payload)
    assert failed.isError is True
    assert secret not in json.dumps(failed.structuredContent)
    trace = _upload_trace(page_service)
    assert secret not in json.dumps(trace.input_summary)
    assert secret not in json.dumps(trace.params_summary)
    assert secret not in (trace.result_summary or "")
