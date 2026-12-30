from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.domain.input_policy import validate_text
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.review import ReviewItem
from backend.repositories.context_review_disposition import (
    OPEN_CONTEXT_REVIEW_STATUSES,
    select_context_version_reviews,
)
from backend.repositories.db_write_intent import acquire_write_intent
from backend.services.audit_service import AuditService
from backend.services.context.visibility import editable_context_version_id
from backend.services.read_errors import (
    ReadValidationError,
)
from backend.utils.context_version_refs import context_version_ref


def discard_reconciliation_branch(
    session: Session,
    *,
    page: ContextPage,
    branch: ContextPageVersion,
    reason: str,
    actor_kind: str,
    actor_id: str,
    audit_service: AuditService,
) -> list[UUID]:
    """Explicitly retire one active branch and its review workflow."""
    if reason is not None:
        validate_text(reason, field="reason", max_length=2000)

    normalized_reason = reason.strip()
    if not normalized_reason:
        raise ReadValidationError(
            "discard reason must not be blank",
            error_code="validation_error",
        )
    workspace_id = page.workspace_id
    page_id = page.id
    branch_id = branch.id
    # Reconciliation already holds locks in page -> branch order.  Discard must
    # use the identical order and refresh both rows under those locks; otherwise
    # a stale ORM object can overwrite a concurrently reconciled terminal state.
    acquire_write_intent(session)
    locked_page = session.scalar(
        select(ContextPage)
        .where(
            ContextPage.workspace_id == workspace_id,
            ContextPage.id == page_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    locked_branch = session.scalar(
        select(ContextPageVersion)
        .where(
            ContextPageVersion.workspace_id == workspace_id,
            ContextPageVersion.page_id == page_id,
            ContextPageVersion.id == branch_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if locked_page is None or locked_branch is None:
        raise ReadValidationError(
            "only an active reconciliation branch can be discarded",
            error_code="reconcile_target_invalid",
        )
    page = locked_page
    branch = locked_branch
    if (
        branch.workspace_id != page.workspace_id
        or branch.page_id != page.id
        or branch.graph_status != "branched"
        or branch.version_status != "draft"
        or branch.id == editable_context_version_id(page)
    ):
        raise ReadValidationError(
            "only an active reconciliation branch can be discarded",
            error_code="reconcile_target_invalid",
        )
    branch.graph_status = "discarded"
    session.add(branch)
    reconciliation_rows = (
        session.execute(
            select_context_version_reviews(
                page.workspace_id,
                {page.id},
                review_type="context_reconciliation",
                conditions=(
                    ReviewItem.status.in_(OPEN_CONTEXT_REVIEW_STATUSES),
                    ChangeOperation.diff_ref == context_version_ref(branch.id),
                ),
            ).with_only_columns(ReviewItem, ChangeSet)
        )
        .unique()
        .all()
    )
    for review, change_set in reconciliation_rows:
        review.status = "superseded"
        review.claimed_by = None
        review.claimed_at = None
        change_set.status = "superseded"
    audit_service.emit(
        session=session,
        workspace_id=page.workspace_id,
        actor_kind=actor_kind,
        actor_id=actor_id,
        action="context_page.draft.diverged_discarded",
        target_kind="context_page_version",
        target_id=branch.id,
        payload={
            "page_id": str(page.id),
            "version_id": str(branch.id),
            "review_item_ids": [
                str(review.id) for review, _change_set in reconciliation_rows
            ],
            "change_set_ids": [
                str(change_set.id) for _review, change_set in reconciliation_rows
            ],
            "resolution": "explicit_discard",
            "reason": normalized_reason,
        },
    )
    return [review.id for review, _change_set in reconciliation_rows]
