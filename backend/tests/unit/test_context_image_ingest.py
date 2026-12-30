from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

import pytest
from PIL import Image

from backend.context_media.domain import (
    CONTEXT_MEDIA_POLICY_REVISION,
    CONTEXT_MEDIA_UPLOAD_POLICY,
    ContextMediaEditingNotOpenError,
    ContextMediaUnavailableError,
)
from backend.media.ports.contracts import IdempotencyConflictError
from backend.media.ports.install import MediaInstallInProgressError
from backend.services.context.image_ingest import (
    ContextImageIngestCommand,
    ContextImageIngestError,
    ContextImageIngestService,
)
from backend.services.library_blob_storage import LibraryBlobStorageError


def _png() -> bytes:
    output = BytesIO()
    Image.new("RGBA", (2, 3), (15, 31, 63)).save(output, format="PNG")
    return output.getvalue()


PNG = _png()


def _command(content: bytes = PNG) -> ContextImageIngestCommand:
    return ContextImageIngestCommand(
        workspace_id=uuid4(),
        marker_uuid=uuid4(),
        filename="canonical-image",
        declared_media_type="image/png",
        content=content,
        page_id=uuid4(),
        editing_version_id=uuid4(),
        actor_kind="mcp_client",
        actor_id="canonical-ingest-test",
        policy_revision=CONTEXT_MEDIA_POLICY_REVISION,
    )


@pytest.mark.parametrize(
    ("command", "error_code", "reason_code"),
    (
        (_command(content=b""), "media_content_mismatch", "content_empty"),
        (
            _command(content=b"x" * (CONTEXT_MEDIA_UPLOAD_POLICY.max_upload_bytes + 1)),
            "media_too_large",
            "byte_limit_exceeded",
        ),
        (
            _command(content=PNG[:-1]),
            "media_content_mismatch",
            "container_boundary_invalid",
        ),
    ),
)
def test_ingest_rejects_before_registration(command, error_code, reason_code) -> None:
    upload = Mock()

    with pytest.raises(ContextImageIngestError) as captured:
        ContextImageIngestService(upload).ingest(
            session_factory=object(), command=command
        )

    assert captured.value.error_code == error_code
    assert captured.value.reason_code == reason_code
    upload.register.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "error_code"),
    (
        (
            ContextMediaEditingNotOpenError("not open"),
            "media_editing_not_open",
        ),
        (ContextMediaUnavailableError("unavailable"), "media_unavailable"),
        (MediaInstallInProgressError(), "media_install_in_progress"),
        (
            LibraryBlobStorageError("private_storage_code", "private detail"),
            "media_install_unavailable",
        ),
        (IdempotencyConflictError("private fingerprint"), "media_state_changed"),
        (ValueError("media_policy_changed"), "media_policy_changed"),
        (ValueError("media_quota_exceeded"), "media_quota_exceeded"),
        (ValueError("private marker detail"), "media_state_changed"),
    ),
)
def test_ingest_normalizes_registration_failures(
    failure, error_code
) -> None:
    upload = Mock()
    upload.register.side_effect = failure

    with pytest.raises(ContextImageIngestError) as captured:
        ContextImageIngestService(upload).ingest(
            session_factory=object(), command=_command()
        )

    assert captured.value.error_code == error_code
    assert captured.value.reason_code == error_code
    if "private" in str(failure):
        assert "private" not in str(captured.value)
