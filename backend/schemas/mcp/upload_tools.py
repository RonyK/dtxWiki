from __future__ import annotations

import base64
import binascii
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from backend.context_media.domain.image_formats import ContextImageMediaType
from backend.context_media.domain.policy import MAX_CONTEXT_IMAGE_UPLOAD_BYTES
from backend.schemas.common import MCPResultEnvelope
from backend.schemas.mcp.page_input import MCPPageInput

ImageMimeType = ContextImageMediaType
MCP_MAX_IMAGE_BYTES = MAX_CONTEXT_IMAGE_UPLOAD_BYTES
MAX_ENCODED_IMAGE_CHARS = ((MCP_MAX_IMAGE_BYTES + 2) // 3) * 4
# Built once at import so the decoder never formats a payload-adjacent message
# dynamically. The rejected field is the image payload, and this message may
# travel to the client and into a trace summary.
_OVERSIZE_MESSAGE = (
    f"content_base64 exceeds the {MCP_MAX_IMAGE_BYTES} decoded-byte limit"
)


class UploadImageInput(BaseModel):
    workspace_id: UUID
    filename: str = Field(min_length=1, max_length=255)
    mime_type: ImageMimeType
    content_base64: (
        Annotated[str, Field(min_length=1, max_length=MAX_ENCODED_IMAGE_CHARS)]
        | SkipJsonSchema[None]
    ) = Field(
        default=None,
        description="Base64 bytes for explicit legacy uploads.",
    )
    sha256: (
        Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
        | SkipJsonSchema[None]
    ) = Field(
        default=None,
        description="Locally computed SHA-256 of the bytes for a signed upload ticket.",
    )
    marker_uuid: UUID
    page_id: MCPPageInput
    version_id: UUID = Field(
        description=(
            "For a signed ticket, the exact open draft to receive the image. "
            "For a legacy base64 upload, the version you read. A published or "
            "merged base continues the shared draft for the current publication."
        ),
    )
    start_from_version_id: UUID | None = Field(
        default=None,
        description=(
            "For legacy base64 uploads, pass the commit basis returned by "
            "begin_context_edit when present. Signed tickets require an open draft."
        ),
    )
    alt_text: str | None = Field(default=None, max_length=1000)
    conversation_token: str = Field(
        min_length=1,
        max_length=160,
        description=(
            "Required opaque MCP conversation token. Echo one from an earlier "
            "envelope or pass the literal 'new'."
        ),
    )

    @field_validator("filename")
    @classmethod
    def _filename_is_plain(cls, value: str) -> str:
        if value != value.strip() or any(char in value for char in ("/", "\\", "\x00")):
            raise ValueError(
                "filename must be a plain filename without path separators"
            )
        return value

    @model_validator(mode="after")
    def _require_one_image_source(self) -> Self:
        provided = self.model_fields_set & {"content_base64", "sha256"}
        if len(provided) != 1 or (self.content_base64 is None and self.sha256 is None):
            raise ValueError("Provide exactly one of content_base64 or sha256")
        if self.sha256 is not None and self.start_from_version_id is not None:
            raise ValueError("Use an open draft version for a signed upload ticket")
        return self

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "oneOf": [
                {"type": "object", "required": ["content_base64"]},
                {"type": "object", "required": ["sha256"]},
            ]
        },
    )


class UploadImageResult(BaseModel):
    asset_id: UUID
    page_id: UUID
    version_id: UUID = Field(description="The version where the image was registered.")
    editing_revision: int = Field(
        ge=1,
        description=(
            "Destination editing revision observed at registration or, on replay, "
            "when the result is read."
        ),
    )
    logical_ref: str = Field(
        pattern=(
            r"^dtx-media://asset/"
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
            r"[0-9a-f]{4}-[0-9a-f]{12}$"
        )
    )
    content_url: str = Field(
        pattern=(
            r"^/api/v1/workspaces/[0-9a-f-]+/context/pages/[0-9a-f-]+"
            r"/versions/[0-9a-f-]+/media/[0-9a-f-]+/content$"
        )
    )
    markdown: str
    mime_type: ImageMimeType
    bytes: int = Field(ge=1, le=MCP_MAX_IMAGE_BYTES)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    marker_uuid: UUID
    reused: bool

    model_config = ConfigDict(extra="forbid")


class UploadImageTicket(BaseModel):
    url: str
    authorization: str
    expires_at: datetime
    exact_draft_upload: Literal[True]

    model_config = ConfigDict(extra="forbid")


class UploadImageTicketResult(BaseModel):
    asset_id: UUID = Field(description="The asset ID planned for this upload.")
    upload: UploadImageTicket

    model_config = ConfigDict(extra="forbid")


class UploadImageToolOutput(BaseModel):
    envelope: MCPResultEnvelope
    data: UploadImageResult | UploadImageTicketResult | None = None

    model_config = ConfigDict(extra="forbid")


def decode_image_base64(value: str) -> bytes:
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("content_base64 must be valid RFC 4648 base64") from exc
    if not decoded:
        raise ValueError("content_base64 must decode to a non-empty image")
    if len(decoded) > MCP_MAX_IMAGE_BYTES:
        raise ValueError(_OVERSIZE_MESSAGE)
    return decoded
