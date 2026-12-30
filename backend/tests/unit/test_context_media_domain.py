from dataclasses import replace
from uuid import uuid4

import pytest

from backend.context_media.domain import (
    CONTEXT_MEDIA_POLICY_REVISION,
    ActorIdentity,
    AssetUsageSnapshot,
    AssociationState,
    ContextMediaAssetProjection,
    ContextMediaAssetRecord,
    InvalidLogicalReferenceError,
    MarkdownMediaPolicyError,
    UsageState,
    context_image_inspection_schema_revision,
    logical_asset_reference,
    parse_logical_asset_reference,
    validate_markdown_media_policy,
)
from backend.media.domain import BlobEpoch, BlobReference


def _asset() -> ContextMediaAssetRecord:
    workspace_id = uuid4()
    return ContextMediaAssetRecord(
        workspace_id=workspace_id,
        asset_id=uuid4(),
        page_id=uuid4(),
        created_for_version_id=uuid4(),
        blob=BlobReference(workspace_id, uuid4(), BlobEpoch(1)),
        inspection_id=uuid4(),
        original_filename="diagram.png",
        canonical_media_type="image/png",
        logical_bytes=42,
        policy_revision=CONTEXT_MEDIA_POLICY_REVISION,
        created_by=ActorIdentity("human", str(uuid4())),
        association_state=AssociationState.ACTIVE,
        revision=1,
    )


def test_logical_reference_parser_accepts_only_the_canonical_exact_uri() -> None:
    asset_id = uuid4()
    value = logical_asset_reference(asset_id)

    for invalid in (value.upper(), f"{value}?download=1"):
        with pytest.raises(InvalidLogicalReferenceError):
            parse_logical_asset_reference(invalid)


def test_logical_reference_extraction_reads_media_nodes_not_code_or_plain_text() -> (
    None
):
    first = uuid4()
    second = uuid4()
    first_ref = logical_asset_reference(first)
    second_ref = logical_asset_reference(second)
    markdown = f"""
plain {first_ref}
[ordinary link]({first_ref})
`![inline code]({first_ref})`
```markdown
![fenced code]({first_ref})
```
<pre><img src="{first_ref}"></pre>
![inline](<{first_ref}>)
![reference][diagram]

[diagram]: {second_ref} "title"
<img alt="raw" src="{first_ref}">
"""

    assert validate_markdown_media_policy(markdown) == (first, second, first)


@pytest.mark.parametrize(
    ("body", "reason_code"),
    [
        ("![inline](data:image/png;base64,AAAA)", "data_destination"),
        ('<video src="blob:https://example.test/id"></video>', "blob_destination"),
        (
            '<img srcset="safe.png 1x, data:image/png;base64,AAAA 2x">',
            "data_destination",
        ),
        (
            "![temporary](/api/v1/media-sessions/session/assets/asset/content)",
            "temporary_media_destination",
        ),
        (
            "![Uploading diagram.png...](\u200b00000000-0000-4000-8000-000000000001)",
            "transient_upload_marker",
        ),
        (
            "<!-- upload cancelled 00000000-0000-4000-8000-000000000001: x.png -->",
            "operational_upload_comment",
        ),
        (
            "![bad](dtx-media://asset/not-a-uuid)",
            "logical_reference_invalid",
        ),
    ],
)
def test_markdown_media_policy_rejects_noncanonical_storage_state(
    body: str, reason_code: str
) -> None:
    with pytest.raises(MarkdownMediaPolicyError) as captured:
        validate_markdown_media_policy(body)

    assert captured.value.error_code == "media_markdown_policy_invalid"
    assert captured.value.reason_code == reason_code


def test_markdown_media_policy_ignores_examples_in_code_and_counts_duplicates() -> None:
    asset_id = uuid4()
    reference = logical_asset_reference(asset_id)
    body = f"""
`data:image/png;base64,AAAA`
```markdown
![example](blob:https://example.test/id)
<!-- upload failed marker: example.png -->
```
![one]({reference})
![two]({reference})
"""

    assert validate_markdown_media_policy(body) == (asset_id, asset_id)


def test_markdown_media_policy_checks_destinations_without_rejecting_prose() -> None:
    body = (
        "The MIME token data:image/png and the example endpoint "
        "/api/v1/uploads/example are prose, not media destinations."
    )

    assert validate_markdown_media_policy(body) == ()


def test_srcset_parser_counts_logical_media_candidates() -> None:
    first = uuid4()
    second = uuid4()

    assert validate_markdown_media_policy(
        '<source srcset="'
        f"{logical_asset_reference(first)} 1x, "
        f'{logical_asset_reference(second)} 2x">'
    ) == (first, second)


def test_raw_html_media_parser_handles_angle_bracket_inside_quoted_alt() -> None:
    asset_id = uuid4()
    reference = logical_asset_reference(asset_id)

    assert validate_markdown_media_policy(f'<img alt=">" src="{reference}">') == (
        asset_id,
    )


def test_raw_video_counts_both_source_and_poster_usage() -> None:
    source_id = uuid4()
    poster_id = uuid4()
    source = logical_asset_reference(source_id)
    poster = logical_asset_reference(poster_id)

    assert validate_markdown_media_policy(
        f'<video controls poster="{poster}" src="{source}"></video>'
    ) == (poster_id, source_id)


def test_asset_rejects_unsupported_media_type() -> None:
    asset = _asset()
    with pytest.raises(ValueError):
        replace(asset, canonical_media_type="image/tiff")


def test_inspection_revision_preserves_legacy_fingerprint() -> None:
    assert context_image_inspection_schema_revision("context-mvp-v1") == (
        "context-media-v1"
    )
    assert context_image_inspection_schema_revision(CONTEXT_MEDIA_POLICY_REVISION) == (
        CONTEXT_MEDIA_POLICY_REVISION
    )


def test_usage_projection_classifies_retained_history_and_token_inputs() -> None:
    asset = _asset()
    draft_id = uuid4()
    published_id = uuid4()
    unused = AssetUsageSnapshot(asset, draft_id, published_id, 0, 0, 0)
    history = replace(unused, historical_reference_count=2)
    active = replace(history, latest_draft_reference_count=1)

    assert unused.state is UsageState.UNUSED
    assert history.state is UsageState.HISTORY_ONLY
    assert active.state is UsageState.ACTIVE
    assert len({unused.usage_token, history.usage_token, active.usage_token}) == 3
    assert ContextMediaAssetProjection.from_snapshot(unused).can_delete is True
    assert ContextMediaAssetProjection.from_snapshot(history).can_delete is False
    assert replace(unused, asset=replace(asset, revision=2)).usage_token != (
        unused.usage_token
    )
