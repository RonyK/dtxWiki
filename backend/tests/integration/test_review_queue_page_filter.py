from datetime import timedelta
from uuid import uuid4

from backend.models.base import utc_now
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.review import ReviewItem
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.review.service import ReviewService
from backend.tests.utils.context_git import seed_published_snapshot
from backend.utils.content_hash import content_hash

ACTOR = "00000000-0000-0000-0000-000000000010"


def _open_review(page_service, workspace_id, page_id, body, reason):
    # Seed a separate draft for each review in the queue.
    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, page_id)
        source = session.get(ContextPageVersion, page.current_published_version_id)
        draft = page_service._start_draft_from_commit(
            session, page, source, actor_kind="ai_agent", actor_id=ACTOR
        )
    saved = page_service.autosave_page(
        page_id=page_id,
        workspace_id=workspace_id,
        title=None,
        body_md=body,
        actor_kind="ai_agent",
        actor_id=ACTOR,
        base_version_id=None,
        base_content_hash=None,
        actor_provenance="mcp_client",
        idempotency_key=str(uuid4()),
        expected_editing_revision=draft.editing_revision,
        version_id=draft.id,
    )
    return page_service.submit_context_edit_for_review(
        page_id=page_id,
        version_id=saved.version_id,
        workspace_id=workspace_id,
        actor_kind="ai_agent",
        actor_id=ACTOR,
        actor_provenance="mcp_client",
        expected_editing_revision=saved.editing_revision,
        idempotency_key=str(uuid4()),
        reason=reason,
    )


def _write_draft(page_service, workspace_id, title):
    # Seed one published baseline, then each review owns an independent draft.
    with page_service.session_factory.begin() as session:
        page = ContextPage(
            workspace_id=workspace_id,
            slug=title.lower().replace(" ", "-"),
            title=title,
            page_type="overview",
        )
        session.add(page)
        session.flush()
        body = "# " + title + "\n\nPublished baseline."
        published = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            version_no=1,
            body_md=body,
            content_hash=content_hash(body),
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR,
            version_status="published_snapshot",
        )
        session.add(published)
        session.flush()
        page.current_published_version_id = published.id
        seed_published_snapshot(session, published)
        page_id = page.id
    result = _open_review(
        page_service,
        workspace_id,
        page_id,
        "# " + title + "\n\nInitial body.",
        "seed " + title,
    )
    return page_id, result.review_item_id


def test_page_filter_survives_paging_and_matches_the_stated_total(page_service):
    factory = page_service.session_factory
    review_service = ReviewService()
    with factory.begin() as session:
        workspace_id = seed_default_workspace(session).id

    page_id, first = _write_draft(page_service, workspace_id, "Busy Page")
    second = _open_review(
        page_service, workspace_id, page_id, "# Busy Page\n\nRevision 2.", "revision"
    )
    _write_draft(page_service, workspace_id, "Other Page")

    with factory() as session:

        def reviews(**filters):
            return review_service.list_reviews(
                session=session,
                workspace_id=workspace_id,
                actor_role="owner",
                **filters,
            )

        assert reviews().total is None
        page = reviews(target_page_id=page_id, limit=1)
        assert page.next_cursor is not None
        tail = reviews(target_page_id=page_id, limit=1, cursor=page.next_cursor)
        assert page.total == tail.total == 2
        assert tail.next_cursor is None
        assert {item.id for item in page.items + tail.items} == {
            first,
            second.review_item_id,
        }


def test_old_unresolved_reconciliations_are_collapsed_but_remain_recoverable(
    page_service,
):
    factory = page_service.session_factory
    review_service = ReviewService()

    with factory.begin() as session:
        workspace = seed_default_workspace(session)
        workspace_id = workspace.id
        policy = dict(workspace.review_policy)
        policy["reconciliation"] = {
            "reminder_after_hours": 24,
            "attention_after_days": 3,
        }
        workspace.review_policy = policy

    review_ids = {
        title: _write_draft(page_service, workspace_id, title)[1]
        for title in ("Old branch", "Recent branch", "Ordinary", "Resolved branch")
    }
    with factory.begin() as session:
        rows = {
            title: session.get(ReviewItem, review_id)
            for title, review_id in review_ids.items()
        }
        old_at = utc_now() - timedelta(days=4)
        rows["Old branch"].review_type = "context_reconciliation"
        rows["Old branch"].created_at = old_at
        rows["Recent branch"].review_type = "context_reconciliation"
        rows["Ordinary"].created_at = old_at
        rows["Resolved branch"].review_type = "context_reconciliation"
        rows["Resolved branch"].status = "approved"
        rows["Resolved branch"].created_at = old_at
        expected_deferred_id = rows["Old branch"].id

    with factory() as session:
        default_page = review_service.list_reviews(
            session=session,
            workspace_id=workspace_id,
            actor_role="owner",
        )
        expanded_page = review_service.list_reviews(
            session=session,
            workspace_id=workspace_id,
            actor_role="owner",
            include_deferred_reconciliations=True,
        )

    assert default_page.deferred_reconciliation_count == 1
    assert expected_deferred_id not in {item.id for item in default_page.items}
    assert len(default_page.items) == 3
    assert expanded_page.deferred_reconciliation_count == 1
    assert expected_deferred_id in {item.id for item in expanded_page.items}
    assert len(expanded_page.items) == 4
