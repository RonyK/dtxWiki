from uuid import UUID, uuid4

from sqlalchemy import select

from backend.models.base import utc_now
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import ContextPageVersion
from backend.models.review import ReviewDecision, ReviewItem
from backend.models.workspace import Workspace
from backend.schemas.context_write import WriteDraftRequest
from backend.services.context.draft_workflow import ContextTransactionFactory
from backend.services.context.page_service import PageService
from backend.services.context.write_service import ContextWriteService

ACTOR = "00000000-0000-0000-0000-000000000010"
CLAIMANT = UUID("00000000-0000-0000-0000-000000000099")


def _add_page_review(session, workspace_id, page_id, review_type, status):
    change_set = ChangeSet(
        workspace_id=workspace_id,
        reason=f"seed {review_type}",
        trigger_type="test_seed",
        actor_type="human",
        actor_id=CLAIMANT,
        status="needs_changes" if status == "changes_requested" else "draft_created",
    )
    session.add(change_set)
    session.flush()
    session.add(
        ChangeOperation(
            workspace_id=workspace_id,
            change_set_id=change_set.id,
            target_type="context_page",
            target_id=page_id,
            operation="test_seed",
        )
    )
    review = ReviewItem(
        workspace_id=workspace_id,
        change_set_id=change_set.id,
        review_type=review_type,
        status=status,
    )
    if status == "changes_requested":
        review.claimed_by = CLAIMANT
        review.claimed_at = utc_now()
    session.add(review)
    session.flush()
    return review, change_set


def test_shared_draft_edits_reuse_its_request_and_preserve_other_reviews(
    session_factory,
):
    with session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        created = ContextWriteService().write_draft(
            session=session,
            workspace_id=workspace.id,
            request=WriteDraftRequest(
                title="Supersession Page",
                page_type="overview",
                body_markdown="# V1\n\nInitial body.",
                citations=[],
                reason="v1",
            ),
            actor_kind="human",
            actor_id=ACTOR,
            actor_role="owner",
        )
        inline, inline_change_set = _add_page_review(
            session, workspace.id, created.page_id, "page_inline_comment", "pending"
        )
        requested, requested_change_set = _add_page_review(
            session,
            workspace.id,
            created.page_id,
            "context_update",
            "changes_requested",
        )
        decision = ReviewDecision(
            workspace_id=requested.workspace_id,
            review_item_id=requested.id,
            decision_type="request_changes",
            actor_type="human",
            actor_id=CLAIMANT,
            decision_reason="keep collaborating",
            audience_kind="requester",
            audience_user_id=CLAIMANT,
            resulting_review_status="changes_requested",
            resulting_change_set_status="needs_changes",
        )
        session.add(decision)
        session.flush()

        draft = session.get(ContextPageVersion, created.draft_version_id)
        pages = PageService(ContextTransactionFactory(session))
        actor = {
            "actor_kind": "human",
            "actor_id": ACTOR,
            "actor_provenance": "browser_session",
        }
        saved = pages.autosave_page(
            page_id=created.page_id,
            workspace_id=workspace.id,
            title=None,
            body_md="# V2\n\nSecond body.",
            base_version_id=draft.id,
            base_content_hash=draft.content_hash,
            idempotency_key=str(uuid4()),
            expected_editing_revision=draft.editing_revision,
            version_id=draft.id,
            **actor,
        )
        submitted = pages.submit_context_edit_for_review(
            created.page_id,
            saved.version_id,
            workspace.id,
            expected_editing_revision=saved.editing_revision,
            idempotency_key=str(uuid4()),
            reason="v2",
            **actor,
        )

        assert submitted.version_id == created.draft_version_id
        assert submitted.review_item_id == created.review_item_id
        assert (
            session.scalars(
                select(ReviewItem.id).where(
                    ReviewItem.review_type == "context_update",
                    ReviewItem.status == "pending",
                )
            ).one()
            == created.review_item_id
        )
        assert inline.status == "pending"
        assert inline_change_set.status == "draft_created"
        assert requested.status == "changes_requested"
        assert requested.claimed_by == CLAIMANT
        assert requested_change_set.status == "needs_changes"
        assert session.execute(
            select(ReviewDecision.id, ReviewDecision.review_item_id)
        ).one() == (decision.id, requested.id)
