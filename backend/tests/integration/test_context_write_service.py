from uuid import uuid4

import pytest
from pydantic import TypeAdapter
from sqlalchemy import select

from backend.context_media.adapters.sqlalchemy import (
    SqlAlchemyContextMediaRepository,
)
from backend.context_media.application import RegisterMediaAsset
from backend.context_media.domain import ActorIdentity
from backend.domain.input_policy import InputPolicyError
from backend.models.audit import AuditEvent
from backend.models.change import ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextClaim,
    ContextPage,
    ContextPageVersion,
    EdgeProjection,
    PageLink,
)
from backend.models.context_media import (
    ContextMediaUsage,
)
from backend.models.review import ReviewItem
from backend.models.workspace import Workspace
from backend.schemas.context_edit import EditOperation
from backend.schemas.context_write import (
    CitationInput,
    PublishContextPageRequest,
    ReviewDecisionRequest,
    WriteDraftRequest,
)
from backend.schemas.page import BODY_MD_MAX_LENGTH
from backend.services.context.page_service import PageConflictError, PageService
from backend.services.context.write_service import ContextWriteService
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.services.read_errors import (
    RejectedByPolicyError,
)
from backend.services.review.service import ReviewService
from backend.tests.integration import test_context_media_repository as media_fixtures
from backend.utils.content_hash import content_hash as calculate_content_hash
from backend.utils.page_frontmatter import parse_page_frontmatter

ACTOR_ID = "00000000-0000-0000-0000-000000000010"


def _workspace(session):
    return session.scalar(select(Workspace).where(Workspace.slug == "default"))


def _write(session, title, body, **fields):
    return ContextWriteService().write_draft(
        session=session,
        workspace_id=_workspace(session).id,
        request=WriteDraftRequest(
            title=title,
            page_type="overview",
            body_markdown=body,
            reason="create draft",
            **fields,
        ),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_role="owner",
    )


def _decide(session, workspace_id, review_item_id, decision, *, service=None):
    return (service or ReviewService()).apply_decision(
        session=session,
        workspace_id=workspace_id,
        review_item_id=review_item_id,
        request=ReviewDecisionRequest(decision_type=decision),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_role="owner",
        actor_provenance="browser_session",
    )


def _library_item_ref(session, workspace_id, media_installer_factory):
    registration = LibraryService().register_library_item(
        session=session,
        workspace_id=workspace_id,
        canonical_uri="https://example.com/context-write-source",
        title="Context Write Source",
        format_hint="markdown",
        raw_text="# Evidence\n\nVerified source text.",
    )
    ExtractionService(
        media_installer_factory=media_installer_factory
    ).extract_library_item_version(
        session=session,
        library_item_version_id=registration.version.id,
    )
    return registration.version


def _media_page_service(session_factory):
    return PageService(
        session_factory,
        context_media_repository_factory=SqlAlchemyContextMediaRepository,
    )


def _new_draft_page(page_service, title, body_md):
    return page_service.create_page_first(
        workspace_slug="default",
        title=title,
        body_md=body_md,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )


def _published_page(page_service, slug, title, body_md):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=body_md,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        page_type="overview",
    )


def _begin(page_service, page):
    """Read the basis for a shared edit of the published page."""
    return page_service.begin_context_edit(
        page_id=page.id,
        workspace_id=page.workspace_id,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        idempotency_key=str(uuid4()),
    )


def _save(page_service, draft, body_md, *, title=None, **metadata):
    """Browser save of the named shared draft at its current revision."""
    return page_service.autosave_page(
        page_id=draft.id,
        workspace_id=draft.workspace_id,
        title=title,
        body_md=body_md,
        actor_kind="human",
        actor_id=ACTOR_ID,
        base_version_id=draft.version_id,
        base_content_hash=draft.content_hash,
        actor_provenance="browser_session",
        idempotency_key=str(uuid4()),
        expected_editing_revision=draft.editing_revision,
        version_id=draft.version_id,
        **metadata,
    )


def _submit(page_service, draft):
    return page_service.submit_context_edit_for_review(
        page_id=draft.id,
        version_id=draft.version_id,
        workspace_id=draft.workspace_id,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        expected_editing_revision=draft.editing_revision,
        idempotency_key=str(uuid4()),
    )


def _patch(page_service, draft, operations):
    return page_service.patch_context_edit(
        page_id=draft.id,
        version_id=draft.version_id,
        workspace_id=draft.workspace_id,
        operations=TypeAdapter(list[EditOperation]).validate_python(operations),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        expected_editing_revision=draft.editing_revision,
        idempotency_key=str(uuid4()),
    )


def _register_image(session_factory, draft):
    with session_factory.begin() as session:
        blob, inspection_id = media_fixtures._seed_shared_image(
            session, draft.workspace_id
        )
        return RegisterMediaAsset().execute(
            SqlAlchemyContextMediaRepository(session),
            media_fixtures._candidate(
                draft.workspace_id,
                draft.id,
                draft.version_id,
                blob,
                inspection_id,
                ActorIdentity("human", ACTOR_ID),
            ),
            now=media_fixtures.NOW,
        )


def _usage(session_factory, draft, version_id, asset):
    with session_factory() as session:
        return session.scalar(
            select(ContextMediaUsage).where(
                ContextMediaUsage.workspace_id == draft.workspace_id,
                ContextMediaUsage.page_id == draft.id,
                ContextMediaUsage.page_version_id == version_id,
                ContextMediaUsage.asset_id == asset.asset_id,
            )
        )


def test_write_draft_rejects_unsafe_media_before_page_or_version_rows(session_factory):
    with session_factory.begin() as session:
        with pytest.raises(RejectedByPolicyError) as captured:
            _write(
                session,
                "Unsafe Context media",
                "![inline](data:image/png;base64,aGVsbG8=)",
            )

        assert captured.value.error_code == "media_markdown_policy_invalid"
        assert session.scalar(select(ContextPage.id)) is None
        assert session.scalar(select(ContextPageVersion.id)) is None


def test_draft_save_allows_duplicate_logical_media_refs_and_counts_occurrences(
    session_factory,
):
    page_service = _media_page_service(session_factory)
    draft = _new_draft_page(
        page_service,
        "Duplicate logical media",
        "# Duplicate logical media\n\nSafe base.",
    )
    asset = _register_image(session_factory, draft)
    logical_ref = asset.logical_reference
    duplicate_body = (
        "# Duplicate logical media\n\n"
        f"![first]({logical_ref})\n\n![second]({logical_ref})"
    )

    saved = _save(page_service, draft, duplicate_body)

    usage = _usage(session_factory, draft, saved.version_id, asset)
    with session_factory() as session:
        stored = session.get(ContextPageVersion, saved.version_id)
    assert stored is not None
    assert parse_page_frontmatter(stored.body_md).body == duplicate_body
    assert usage is not None
    assert usage.reference_count == 2

    submitted = _submit(page_service, saved)

    with session_factory.begin() as session:
        decision = _decide(
            session,
            draft.workspace_id,
            submitted.review_item_id,
            "approve",
            service=ReviewService(
                context_media_repository_factory=SqlAlchemyContextMediaRepository
            ),
        )
    usage = _usage(session_factory, draft, decision.published_version_id, asset)

    assert decision.published_version_id == draft.version_id
    assert usage is not None
    assert usage.reference_count == 2


def test_write_draft_creates_reviewable_context_rows(session_factory, page_service):
    target = _published_page(
        page_service, "linked-target", "Linked Target", "# Linked Target"
    )
    with session_factory.begin() as session:
        result = _write(
            session, "Context Draft", "# Context Draft\n\nSee [[linked-target]]."
        )
        page = session.get(ContextPage, result.page_id)
        claim = session.scalar(
            select(ContextClaim).where(
                ContextClaim.page_version_id == result.draft_version_id
            )
        )
        review = session.get(ReviewItem, result.review_item_id)
        audit = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "context_page.draft.create")
        )
        link = session.scalar(
            select(PageLink).where(PageLink.source_page_id == result.page_id)
        )

        assert result.next_action == "more_citation_needed"
        assert result.citation_warnings == ["citation_missing"]
        assert claim.is_core is True
        assert page.current_version_id is None
        assert page.current_published_version_id is None
        assert review.status == "pending"
        assert audit.target_id == page.id
        assert link.source_version_id == result.draft_version_id
        assert link.target_page_id == target.id


@pytest.mark.parametrize(
    "target_kind",
    ("context_claim", "context_page_section"),
)
def test_published_citation_projection_uses_writer_target_shapes(
    session_factory, target_kind, media_installer_factory
):
    with session_factory.begin() as session:
        workspace = _workspace(session)
        library_version = _library_item_ref(
            session, workspace.id, media_installer_factory
        )
        created = _write(
            session,
            f"Citation owner {target_kind}",
            "# Citation owner\n\nPublished evidence.",
            citations=[
                CitationInput(
                    target_kind=target_kind,
                    citation_type="raw_source",
                    library_item_version_id=library_version.id,
                    snippet="Verified source text.",
                )
            ],
        )
        citation = session.scalar(select(ContextCitation))
        claim = session.scalar(select(ContextClaim))
        assert citation.target_id == (
            claim.id if target_kind == "context_claim" else created.draft_version_id
        )
        projection = select(EdgeProjection).where(
            EdgeProjection.edge_kind == "citation_source",
            EdgeProjection.source_id == created.page_id,
        )
        assert session.scalar(projection) is None

        result = _decide(session, workspace.id, created.review_item_id, "approve")
        assert result.published_version_id == created.draft_version_id
        page = session.get(ContextPage, created.page_id)
        assert page.current_published_version_id == created.draft_version_id
        assert session.get(ReviewItem, created.review_item_id).status == "approved"
        assert session.get(ChangeSet, created.change_set_id).status == "applied"
        edge = session.scalar(projection)

    assert edge is not None
    assert edge.target_kind == "library_item"
    assert edge.target_id == library_version.library_item_id


def test_write_draft_strict_policy_rejects_without_rows(session_factory):
    with session_factory.begin() as session:
        _workspace(session).citation_policy = {"strictness": "strict"}
        with pytest.raises(RejectedByPolicyError):
            _write(
                session,
                "Strict Missing Citation",
                "# Strict Missing Citation\n\nNeeds evidence.",
            )
        assert session.scalar(select(ContextPage.id)) is None
        assert session.scalar(select(ChangeSet.id)) is None


def test_metadata_only_save_conflicts_on_stale_editing_revision(page_service):
    draft = _new_draft_page(page_service, "Original Title", "# Original Title\n\nBody.")
    stale_revision = draft.editing_revision

    first_write = _save(page_service, draft, draft.body_md, title="Patched By Browser")
    assert first_write.version_id == draft.version_id
    assert (
        parse_page_frontmatter(first_write.body_md).body
        == parse_page_frontmatter(draft.body_md).body
    )
    assert first_write.editing_revision == stale_revision + 1

    with pytest.raises(PageConflictError):
        _save(page_service, draft, draft.body_md, title="Clobbered By Stale Write")
    with page_service.session_factory() as session:
        stored = session.get(ContextPageVersion, draft.version_id)
        assert stored.page_metadata["title"] == "Patched By Browser"


def test_insert_operations_always_apply_and_never_report_a_no_op(
    session_factory, page_service
):
    with session_factory.begin() as session:
        _workspace(session).auto_fix_enabled = False
    draft = _new_draft_page(page_service, "Always-applies insert", "# Doc\n")
    operation = {"op": "append_document", "content": "* item"}

    first = _patch(page_service, draft, [operation])
    second = _patch(page_service, first, [operation])

    assert second.version_id == first.version_id == draft.version_id
    assert second.editing_revision == first.editing_revision + 1
    assert second.body_md.count("* item") == 2


def test_draft_update_preserves_published_pagelinks_until_publish(
    session_factory, page_service
):
    _published_page(
        page_service, "published-target", "Published Target", "# Published Target"
    )
    new_target = _published_page(
        page_service, "draft-target", "Draft Target", "# Draft Target"
    )
    published = _published_page(
        page_service,
        "published-link-source",
        "Published Link Source",
        "# Published Link Source\n\nLive [[published-target]].",
    )

    def published_link(version_id):
        with session_factory() as session:
            return session.scalar(
                select(PageLink).where(
                    PageLink.source_page_id == published.id,
                    PageLink.source_version_id == version_id,
                )
            )

    draft = _begin(page_service, published)
    saved = _save(
        page_service, draft, "# Published Link Source\n\nDraft [[draft-target]]."
    )
    during_draft = published_link(published.version_id)
    republished = page_service.publish_draft(
        page_id=published.id,
        version_id=saved.version_id,
        reason="publish changed links",
        publish_despite_findings=False,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        workspace_id=published.workspace_id,
    )
    after_publish = published_link(republished.page.version_id)

    assert during_draft.target_slug == "published-target"
    assert republished.page.version_id == saved.version_id
    assert after_publish.target_slug == "draft-target"
    assert after_publish.target_page_id == new_target.id


def _open_review(page_service, slug, title):
    published = _published_page(
        page_service, slug, title, f"# {title}\n\nOriginal body."
    )
    draft = _begin(page_service, published)
    draft = _save(page_service, draft, draft.body_md + "\n\nInitial draft note.")
    return _submit(page_service, draft)


def test_draft_review_measures_whole_document_replace_as_full_rewrite_risk(
    session_factory, page_service
):
    submitted = _open_review(
        page_service, "replace-whole-doc", "Replace Section Whole Doc"
    )
    replacement_body = "# Replace Section Whole Doc\n\n" + (
        "Completely different content. " * 100
    )
    _save(page_service, submitted, replacement_body)

    with session_factory() as session:
        review = session.get(ReviewItem, submitted.review_item_id)
    assert review.risk_level == "medium"


def test_draft_review_small_append_stays_low_risk(session_factory, page_service):
    submitted = _open_review(page_service, "small-append", "Small Append")
    _save(
        page_service, submitted, submitted.body_md + "\n\n## Added\n\nA short addition."
    )

    with session_factory() as session:
        review = session.get(ReviewItem, submitted.review_item_id)
    assert review.risk_level == "low"


def test_draft_review_large_append_over_strict_threshold_becomes_medium(
    session_factory, page_service
):
    submitted = _open_review(page_service, "large-append", "Large Append")
    large_addition = "## Added\n\n" + ("x" * 8300)
    _save(page_service, submitted, submitted.body_md + "\n\n" + large_addition)

    with session_factory() as session:
        review = session.get(ReviewItem, submitted.review_item_id)
    assert review.risk_level == "medium"


def test_patch_rejects_append_that_pushes_merged_body_past_max_length(page_service):
    near_limit_body = "# Near Limit\n\n" + ("a" * (BODY_MD_MAX_LENGTH - 200))
    draft = _new_draft_page(page_service, "Near Limit", near_limit_body)

    with pytest.raises(InputPolicyError):
        _patch(
            page_service,
            draft,
            [{"op": "append_document", "content": "## Added\n\n" + ("b" * 200)}],
        )

    with page_service.session_factory() as session:
        stored = session.get(ContextPageVersion, draft.version_id)
        assert stored.body_md == draft.body_md
        assert stored.editing_revision == draft.editing_revision


def test_write_draft_korean_titles_create_distinct_pages(session_factory):
    with session_factory.begin() as session:
        first = _write(session, "한글 제목 하나", "# 한글 제목 하나\n\n첫 번째 본문.")
        second = _write(session, "한글 제목 둘", "# 한글 제목 둘\n\n두 번째 본문.")
        first_slug = session.get(ContextPage, first.page_id).slug
        second_slug = session.get(ContextPage, second.page_id).slug

    assert first.page_id != second.page_id
    assert first_slug == "한글-제목-하나"
    assert second_slug == "한글-제목-둘"


def test_write_draft_uniquifies_slug_when_titles_collide(session_factory):
    with session_factory.begin() as session:
        first = _write(session, "Hello World", "# Hello World\n\nFirst body.")
        second = _write(session, "Hello, World!", "# Hello, World!\n\nSecond body.")
        assert first.page_id != second.page_id
        assert session.get(ContextPage, first.page_id).slug == "hello-world"
        assert session.get(ContextPage, second.page_id).slug == "hello-world-2"


def test_never_published_draft_metadata_is_version_scoped(
    session_factory, page_service
):
    draft = _new_draft_page(
        page_service,
        "Unpublished Metadata Page",
        "# Unpublished Metadata Page\n\nBody.",
    )

    _save(
        page_service,
        draft,
        draft.body_md,
        title="Immediate Draft Title",
        aliases=["Immediate Alias"],
    )

    with session_factory() as session:
        version = session.get(ContextPageVersion, draft.version_id)
    assert version.page_metadata["title"] == "Immediate Draft Title"
    assert version.page_metadata["aliases"] == ["Immediate Alias"]


def test_draft_metadata_reject_leaves_page_untouched(session_factory, page_service):
    published = _published_page(
        page_service,
        "reject-patch-target",
        "Reject Patch Target",
        "# Reject Patch Target\n\nBody.",
    )
    draft = _begin(page_service, published)
    saved = _save(
        page_service,
        draft,
        draft.body_md,
        title="Rejected Title",
        page_type="concept",
        tags=["rejected"],
    )
    submitted = _submit(page_service, saved)

    with session_factory.begin() as session:
        _decide(session, published.workspace_id, submitted.review_item_id, "reject")
    with session_factory() as session:
        page = session.get(ContextPage, published.id)
        draft_version = session.get(ContextPageVersion, saved.version_id)
        assert draft_version.version_status == "closed"
        assert draft_version.page_metadata["title"] == "Rejected Title"
        assert page.title == "Reject Patch Target"
        assert page.page_type == "overview"
        assert not page.tags
        assert page.current_published_version_id == published.version_id


def test_publish_draft_refuses_pending_review(session_factory):
    with session_factory.begin() as session:
        workspace = _workspace(session)
        created = _write(
            session, "Pending Publish Target", "# Pending Publish Target\n\nBody."
        )
        with pytest.raises(RejectedByPolicyError):
            ContextWriteService().publish_draft(
                session=session,
                workspace_id=workspace.id,
                page_id=created.page_id,
                request=PublishContextPageRequest(
                    version_id=created.draft_version_id,
                    reason="publish before review decision",
                ),
                actor_kind="human",
                actor_id=ACTOR_ID,
            )
        page = session.get(ContextPage, created.page_id)
        version = session.get(ContextPageVersion, created.draft_version_id)
        review = session.get(ReviewItem, created.review_item_id)
        assert page.current_published_version_id is None
        assert version.version_status == "draft"
        assert review.status == "pending"


def test_publish_revalidates_stored_unsafe_body_without_moving_published_pointer(
    session_factory, page_service
):
    published = _published_page(
        page_service,
        "stored-unsafe",
        "Stored unsafe publish target",
        "# Safe published body.",
    )
    draft = _begin(page_service, published)
    saved = _save(page_service, draft, "# Safe staged body.")
    unsafe_body = "![inline](data:image/png;base64,aGVsbG8=)"

    with session_factory.begin() as session:
        page = session.get(ContextPage, published.id)
        published_version = session.get(ContextPageVersion, published.version_id)
        legacy_draft = session.get(ContextPageVersion, saved.version_id)
        # Simulate a legacy/corrupt row that predates the write-ingress gate.
        # The unsafe bytes are deliberately flushed before publish opens its
        # SAVEPOINT so the test exercises publication's fresh stored-body check.
        legacy_draft.body_md = unsafe_body
        legacy_draft.content_hash = calculate_content_hash(unsafe_body)
        session.flush()

        with pytest.raises(RejectedByPolicyError) as captured:
            ContextWriteService().publish_draft(
                session=session,
                workspace_id=published.workspace_id,
                page_id=published.id,
                request=PublishContextPageRequest(
                    version_id=legacy_draft.id,
                    reason="reject stored unsafe body",
                ),
                actor_kind="human",
                actor_id=ACTOR_ID,
            )

        assert captured.value.error_code == "media_markdown_policy_invalid"
        session.refresh(page)
        session.refresh(legacy_draft)
        session.refresh(published_version)
        assert page.current_published_version_id == published.version_id
        assert page.current_version_id == published.version_id
        assert page.lifecycle_status == "published"
        assert published_version.version_status == "published_snapshot"
        assert legacy_draft.version_status == "draft"
        assert legacy_draft.body_md == unsafe_body


def test_write_draft_uniquifies_after_concurrent_insert_with_other_title(
    session_factory, monkeypatch
):
    import backend.services.context.write_service as context_write_module

    with session_factory.begin() as session:
        winner = _write(session, "Race Title", "# Race Title\n\nWinner body.")

    # Force the loser's locking lookup to miss once, so its INSERT collides
    # with the committed winner row on uq_page_ws_slug and must recover.
    real_lookup = context_write_module.get_page_by_slug_for_update
    state = {"missed": False}

    def miss_once(session, workspace_id, slug):
        if not state["missed"]:
            state["missed"] = True
            return None
        return real_lookup(session, workspace_id, slug)

    monkeypatch.setattr(context_write_module, "get_page_by_slug_for_update", miss_once)

    with session_factory.begin() as session:
        loser = _write(session, "Race: Title!", "# Race: Title!\n\nLoser body.")
        loser_page = session.get(ContextPage, loser.page_id)
        assert loser.page_id != winner.page_id
        assert loser_page.slug == "race-title-2"
        assert loser_page.title == "Race: Title!"
