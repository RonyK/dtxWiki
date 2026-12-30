from fastapi import FastAPI
from fastapi.responses import Response

from backend.api.context_media import create_context_media_router
from backend.context_media.domain import CONTEXT_MEDIA_UPLOAD_POLICY
from backend.schemas.context_media import (
    ContextMediaAssetPayload,
    ContextMediaCapabilitiesPayload,
    ContextMediaUploadPayload,
)


def test_context_media_router_builds_openapi_without_concrete_adapters() -> None:
    app = FastAPI()
    app.include_router(
        create_context_media_router(
            lambda: None,
            lambda: None,
            content_responder=lambda capability, request: Response(),
        ),
        prefix="/api/v1",
    )

    paths = app.openapi()["paths"]
    upload_responses = paths[
        "/api/v1/workspaces/{workspace_id}/context/pages/{page_id}/media"
    ]["post"]["responses"]
    assert upload_responses["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/RESTErrorBody"
    }
    assert upload_responses["429"]["headers"]["Retry-After"]["schema"] == {
        "type": "string"
    }

    responses = paths[
        "/api/v1/workspaces/{workspace_id}/context/pages/{page_id}"
        "/versions/{page_version_id}/media/{asset_id}/content"
    ]["get"]["responses"]
    assert {"206", "304", "416"} <= set(responses)
    assert responses["404"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/RESTErrorBody"
    }


def test_context_media_capability_additions_remain_legacy_parse_compatible() -> None:
    legacy = ContextMediaCapabilitiesPayload.model_validate(
        {
            "policy_revision": "context-mvp-v1",
            "uploadable_media_types": ["image/png", "image/jpeg"],
            "max_upload_bytes": 10 * 1024 * 1024,
        }
    )

    assert legacy.max_files_per_batch is None
    assert legacy.max_batch_bytes is None
    assert legacy.max_parallel_uploads is None


def test_context_media_rest_payloads_accept_webp() -> None:
    capabilities = ContextMediaCapabilitiesPayload.model_validate(
        {
            "policy_revision": CONTEXT_MEDIA_UPLOAD_POLICY.policy_revision,
            "uploadable_media_types": (
                CONTEXT_MEDIA_UPLOAD_POLICY.uploadable_media_types
            ),
            "max_upload_bytes": CONTEXT_MEDIA_UPLOAD_POLICY.max_upload_bytes,
        }
    )
    media_type = "image/webp"
    assert media_type in capabilities.uploadable_media_types
    upload = ContextMediaUploadPayload.model_validate(
        {
            "asset_id": "00000000-0000-4000-8000-000000000001",
            "page_id": "00000000-0000-4000-8000-000000000002",
            "version_id": "00000000-0000-4000-8000-000000000003",
            "editing_revision": 1,
            "content_hash": "a" * 64,
            "logical_ref": (
                "dtx-media://asset/00000000-0000-4000-8000-000000000001"
            ),
            "content_url": "/api/v1/media/content",
            "mime": media_type,
            "bytes": 1,
            "sha256": "0" * 64,
        }
    )
    asset = ContextMediaAssetPayload.model_validate(
        {
            "id": "00000000-0000-4000-8000-000000000001",
            "logical_ref": upload.logical_ref,
            "original_filename": "image",
            "media_type": media_type,
            "bytes": 1,
            "association_state": "active",
            "usage_state": "unused",
            "can_delete": True,
            "usage_token": "token",
            "content_url": upload.content_url,
        }
    )
    assert upload.mime == asset.media_type == media_type
