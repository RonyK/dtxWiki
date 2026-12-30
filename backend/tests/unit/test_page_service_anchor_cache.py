import hashlib
from uuid import UUID

from backend.schemas.page import PageInlineCommentAnchor
from backend.services.context import page_service as page_service_module
from backend.services.context.anchor_resolver import AnchorStatus, ResolvedAnchor
from backend.utils.content_hash import content_hash


def test_anchor_resolve_cache_evicts_least_recent_entry() -> None:
    anchor = PageInlineCommentAnchor(
        anchor_text="Claim",
        context_before="",
        context_after="",
        version_id=UUID("11111111-1111-1111-1111-111111111111"),
        char_offset_hint=0,
    )

    body_digest = hashlib.sha256(b"Claim").hexdigest()
    for index in range(page_service_module.ANCHOR_RESOLVE_CACHE_SIZE + 1):
        page_service_module._cached_resolve_anchor(
            current_body="Claim",
            current_content_hash=f"hash-{index}",
            current_body_digest=body_digest,
            anchor=anchor,
        )

    assert len(page_service_module._anchor_resolve_cache) == (
        page_service_module.ANCHOR_RESOLVE_CACHE_SIZE
    )
    assert next(iter(page_service_module._anchor_resolve_cache))[0] == "hash-1"


def test_anchor_resolve_cache_distinguishes_raw_bodies_with_same_content_hash(
    monkeypatch,
) -> None:
    body_a = "# Title\n\nHello world\n\n## Sec\n\nbody\n"
    body_b = "# Title  \r\n\r\nHello world   \r\n\r\n## Sec\r\n\r\nbody\r\n\r\n\r\n"
    shared_content_hash = content_hash(body_a)

    def fake_resolve_anchor(current_body: str, **kwargs) -> ResolvedAnchor:
        offset = current_body.index("## Sec")
        return ResolvedAnchor(
            char_offset=offset,
            end_offset=offset + len("## Sec"),
            status=AnchorStatus.FUZZY,
            resolved_text="## Sec",
        )

    monkeypatch.setattr(page_service_module, "resolve_anchor", fake_resolve_anchor)
    anchor = PageInlineCommentAnchor(
        anchor_text="## Sec",
        context_before="Hello world",
        context_after="body",
        version_id=UUID("11111111-1111-1111-1111-111111111111"),
        char_offset_hint=22,
    )

    resolved_a = page_service_module._cached_resolve_anchor(
        current_body=body_a,
        current_content_hash=shared_content_hash,
        current_body_digest=hashlib.sha256(body_a.encode("utf-8")).hexdigest(),
        anchor=anchor,
    )
    assert content_hash(body_b) == shared_content_hash
    resolved_b = page_service_module._cached_resolve_anchor(
        current_body=body_b,
        current_content_hash=shared_content_hash,
        current_body_digest=hashlib.sha256(body_b.encode("utf-8")).hexdigest(),
        anchor=anchor,
    )

    assert resolved_a.char_offset == 22
    assert resolved_b.char_offset == 31
