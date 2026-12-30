from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.mcp.router import dispatch
from backend.models.mcp_chat import McpChatSession
from backend.models.review import ReviewItem
from backend.models.user import User
from backend.models.workspace import MCPClient, Workspace
from backend.policy.rbac import grant_workspace_membership
from backend.schemas.context_write import ReviewDecisionRequest, WriteDraftRequest
from backend.services.context.write_service import ContextWriteService
from backend.services.review.service import ReviewService


@pytest.fixture
def editor_actor(mcp_default_actor):
    return mcp_default_actor(scopes=("review-read", "draft-write", "review-write"))


def _workspace_id(page_service):
    with page_service.session_factory() as session:
        return session.scalar(select(Workspace).where(Workspace.slug == "default")).id


def _make_user(session, email: str, workspace_id) -> User:
    user = User(
        email=email,
        password_hash="x",
        display_name=email.split("@", 1)[0],
    )
    session.add(user)
    session.flush()
    grant_workspace_membership(
        session, user_id=user.id, workspace_id=workspace_id, role="editor"
    )
    return user


def _seed_chat_session(session, workspace_id, token: str, owner_id):
    client = session.scalar(
        select(MCPClient).where(MCPClient.workspace_id == workspace_id)
    )
    chat = McpChatSession(
        workspace_id=workspace_id,
        client_id=client.id,
        mcp_session_id=token,
        owner_user_id=owner_id,
    )
    session.add(chat)
    session.flush()


def _seed_requested_change(
    session,
    workspace_id,
    title: str,
    *,
    reviewer_id,
    audience_kind="requester",
):
    draft = ContextWriteService().write_draft(
        session=session,
        workspace_id=workspace_id,
        request=WriteDraftRequest(
            title=title,
            page_type="overview",
            body_markdown=f"# {title}\n\nBody.",
            reason="seed requested change",
        ),
        actor_kind="human",
        actor_id=str(reviewer_id),
        actor_role="owner",
    )
    review = session.get(ReviewItem, draft.review_item_id)
    ReviewService().apply_decision(
        session=session,
        workspace_id=workspace_id,
        review_item_id=review.id,
        request=ReviewDecisionRequest(
            decision_type="request_changes",
            decision_reason="Add a citation.",
            audience_kind=audience_kind,
        ),
        actor_kind="human",
        actor_id=str(reviewer_id),
        actor_role="owner",
        actor_provenance="browser_session",
    )
    return review


def _list_changes(page_service, actor, workspace_id, token=None, **params):
    return dispatch(
        "list_requested_changes",
        {"workspace_id": str(workspace_id), **params},
        actor=actor,
        page_service=page_service,
        session_factory=page_service.session_factory,
        conversation_token=token,
    )


def test_list_requested_changes_shows_request_to_owner_principal(
    page_service, editor_actor
):
    workspace_id = _workspace_id(page_service)
    token = f"conv-{uuid4()}"
    with page_service.session_factory.begin() as session:
        owner = _make_user(session, "rt-owner@example.com", workspace_id)
        _seed_chat_session(session, workspace_id, token, owner.id)
        reviewer = _make_user(session, "rt-reviewer@example.com", workspace_id)
        _seed_requested_change(
            session, workspace_id, "Reviewer Routed Page", reviewer_id=reviewer.id
        )
        review_self = _seed_requested_change(
            session,
            workspace_id,
            "Self Routed Page",
            reviewer_id=owner.id,
        )
        self_review_id = review_self.id

    response = _list_changes(page_service, editor_actor, workspace_id, token)
    assert response.envelope.result_status == "succeeded"
    [item] = response.data.items
    assert item.review_item_id == self_review_id
    assert item.reason == "Add a citation."
    assert item.audience_kind == "requester"
    assert item.target.stable_url == f"/p/{workspace_id}/{item.target.target_id}"
    assert item.target.link_markdown == (
        f"[Self Routed Page]({item.target.stable_url})"
    )
    assert item.evidence.operations[0].document.reader_href == (
        f"/workspaces/{workspace_id}/context/pages/{item.target.target_id}"
    )


def test_list_requested_changes_owner_less_caller_is_empty(page_service, editor_actor):
    workspace_id = _workspace_id(page_service)
    token = f"conv-{uuid4()}"
    with page_service.session_factory.begin() as session:
        reviewer = _make_user(session, "rt-ownerless@example.com", workspace_id)
        # Chat session with NO owner → no audience principal.
        _seed_chat_session(session, workspace_id, token, None)
        _seed_requested_change(
            session,
            workspace_id,
            "Broadcast Page",
            reviewer_id=reviewer.id,
            audience_kind="workspace_editors",
        )

    response = _list_changes(page_service, editor_actor, workspace_id, token)
    assert response.envelope.result_status == "succeeded"
    assert response.data.items == []


def test_list_requested_changes_requires_review_read_scope(
    page_service, mcp_default_actor
):
    workspace_id = _workspace_id(page_service)
    no_scope_actor = mcp_default_actor(scopes=("guide", "search", "read"))
    response = _list_changes(page_service, no_scope_actor, workspace_id)
    assert response.envelope.result_status == "rejected_by_policy"
    assert response.envelope.error_code == "scope_denied"


def test_list_requested_changes_resolves_principal_on_first_call(
    page_service, mcp_default_actor
):
    workspace_id = _workspace_id(page_service)
    token = f"conv-first-{uuid4()}"  # deliberately NOT seeded
    with page_service.session_factory.begin() as session:
        owner = _make_user(session, "fc-owner@example.com", workspace_id)
        review = _seed_requested_change(
            session,
            workspace_id,
            "First Call Page",
            reviewer_id=owner.id,
        )
        owner_id = owner.id
        review_id = review.id

    actor = mcp_default_actor(
        scopes=("review-read", "draft-write", "review-write"), user_id=owner_id
    )
    response = _list_changes(page_service, actor, workspace_id, token)
    assert response.envelope.result_status == "succeeded"
    assert review_id in {item.review_item_id for item in response.data.items}


def test_list_requested_changes_advances_past_fully_filtered_page(
    page_service, editor_actor
):
    from backend.models.change import ChangeOperation

    workspace_id = _workspace_id(page_service)
    token = f"conv-{uuid4()}"
    with page_service.session_factory.begin() as session:
        owner = _make_user(session, "rf-owner@example.com", workspace_id)
        _seed_chat_session(session, workspace_id, token, owner.id)
        supported = _seed_requested_change(
            session,
            workspace_id,
            "Refill Supported",
            reviewer_id=owner.id,
        )
        supported_id = supported.id
        unsupported = _seed_requested_change(
            session, workspace_id, "Refill Unsupported", reviewer_id=owner.id
        )
        unsupported.created_at = supported.created_at + timedelta(hours=1)
        for op in session.scalars(
            select(ChangeOperation).where(
                ChangeOperation.change_set_id == unsupported.change_set_id
            )
        ):
            op.target_type = "agent_page"

    response = _list_changes(page_service, editor_actor, workspace_id, token, limit=1)
    assert response.envelope.result_status == "succeeded"
    assert [item.review_item_id for item in response.data.items] == [supported_id]
