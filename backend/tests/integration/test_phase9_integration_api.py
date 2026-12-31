from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.audit import AuditEvent
from backend.models.change import ChangeSet
from backend.models.context import ContextPage, ContextPageVersion, PageLink
from backend.models.review import ReviewItem
from backend.models.workspace import Workspace
from backend.services.context import ingress_service as context_ingress_module
from backend.services.review.risk_policy import default_review_policy
from backend.tests.conftest import authenticate_test_client_in_workspace


def make_client(page_service) -> TestClient:
    client = TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
            ),
            page_service=page_service,
        )
    )
    workspace_id = authenticate_test_client_in_workspace(
        client,
        page_service.session_factory,
        workspace_slug="default",
    )
    with page_service.session_factory.begin() as session:
        session.get(Workspace, UUID(workspace_id)).labs_policy = {
            "ask_enabled": True,
            "agent_enabled": True,
        }
    return client


def test_tree_mutation_routes_record_visible_state(page_service):
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_root = tree_node_by_slug(client, workspace_id, "ask")

    session_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/ask/sessions",
        json={"title": "Movable Ask"},
    )
    ask_session_id = session_response.json()["data"]["id"]
    session_node = tree_node_by_target(
        client,
        workspace_id,
        "ask_session",
        ask_session_id,
    )

    renamed = client.patch(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{session_node['id']}",
        json={"display_name": "Renamed Ask"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["data"]["title"] == "Renamed Ask"

    with page_service.session_factory() as session:
        before_move_ids = set(session.scalars(select(ChangeSet.id)))

    moved = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/move",
        json={
            "node_id": session_node["id"],
            "new_parent_id": ask_root["id"],
        },
    )
    assert moved.status_code == 200
    assert moved.json()["data"]["parent_id"] == ask_root["id"]
    with page_service.session_factory() as session:
        move_changes = session.scalars(
            select(ChangeSet).where(ChangeSet.id.not_in(before_move_ids))
        ).all()
        assert len(move_changes) == 1
        assert move_changes[0].workspace_id == UUID(workspace_id)

    root_move = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/move",
        json={
            "node_id": ask_root["id"],
            "new_parent_id": ask_root["id"],
            "reason": "invalid root move",
        },
    )
    assert root_move.status_code == 403


def test_ask_turn_promote_and_accept_creates_context_draft(page_service):
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_captures = tree_node_by_slug(client, workspace_id, "ask_captures")
    title = "Saved Phase 9 Answer"
    body = "# Saved Phase 9 Answer\n\nSee [[phase9-evidence]]."
    _, proposal = _promote_ingress_proposal(
        client, workspace_id, ask_captures, title=title, body_markdown=body
    )
    assert proposal["status"] == "proposed"
    assert proposal["proposed_parent_tree_node_id"] == ask_captures["id"]

    accepted = _accept_ingress_proposal(
        client,
        workspace_id,
        ask_captures,
        proposal["id"],
        title=title,
        body_markdown=body,
    )
    assert accepted.status_code == 200
    result = accepted.json()["data"]
    assert result["tree_node_id"]

    with page_service.session_factory() as session:
        link = session.scalar(
            select(PageLink).where(
                PageLink.source_page_id == UUID(result["context_page_id"])
            )
        )
    assert link is not None
    assert link.source_version_id == UUID(result["context_page_version_id"])
    assert link.target_slug == "phase9-evidence"


def test_context_ingress_accept_rejects_unsafe_media_before_any_write(page_service):
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_captures = tree_node_by_slug(client, workspace_id, "ask_captures")
    title = "Unsafe media proposal"
    _, proposal = _promote_ingress_proposal(
        client, workspace_id, ask_captures, title=title
    )

    with page_service.session_factory() as session:
        before = tuple(
            session.scalar(select(func.count()).select_from(model))
            for model in (ContextPage, ContextPageVersion, ChangeSet)
        )

    accepted = _accept_ingress_proposal(
        client,
        workspace_id,
        ask_captures,
        proposal["id"],
        title=title,
        body_markdown="![embedded](data:image/png;base64,AA==)",
    )

    assert accepted.status_code == 422
    assert accepted.json()["error_code"] == "media_markdown_policy_invalid"
    with page_service.session_factory() as session:
        after = tuple(
            session.scalar(select(func.count()).select_from(model))
            for model in (ContextPage, ContextPageVersion, ChangeSet)
        )
    assert after == before
    detail = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/ingress-proposals/{proposal['id']}"
    )
    assert detail.status_code == 200
    assert detail.json()["data"]["status"] == "proposed"


def test_accept_denied_when_source_ask_turn_deleted(page_service):
    from backend.models.ask import AskTurn

    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_captures = tree_node_by_slug(client, workspace_id, "ask_captures")
    title = "H01 Saved Answer"
    turn_id, proposal = _promote_ingress_proposal(
        client, workspace_id, ask_captures, title=title
    )
    proposal_id = proposal["id"]

    # Delete the source turn: the FK sets source_ask_turn_id = NULL.
    with page_service.session_factory.begin() as session:
        turn = session.get(AskTurn, UUID(turn_id))
        session.delete(turn)

    # The cloned answer is dropped from the proposal read.
    detail = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/ingress-proposals/{proposal_id}"
    )
    assert detail.status_code == 200
    assert not any(
        isinstance(alt, dict) and alt.get("source") == "ask_turn"
        for alt in detail.json()["data"]["alternatives"]
    )
    # Accept fails closed (no body_markdown => would materialize the stored clone).
    accepted = _accept_ingress_proposal(
        client, workspace_id, ask_captures, proposal_id, title=title
    )
    assert accepted.status_code == 404
    # It can still be rejected, so it does not stay pending forever.
    rejected = client.post(
        f"/api/v1/workspaces/{workspace_id}/context/ingress-proposals/{proposal_id}/reject",
        json={"reason": "not needed"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["data"]["status"] == "rejected"


def test_context_ingress_update_locks_target_page(page_service, monkeypatch):
    locked_pages = []
    original_lock = context_ingress_module.require_context_page_for_update

    def track_page_lock(session, workspace_id, page_id):
        locked_pages.append(page_id)
        return original_lock(session, workspace_id, page_id)

    monkeypatch.setattr(
        context_ingress_module, "require_context_page_for_update", track_page_lock
    )
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_captures = tree_node_by_slug(client, workspace_id, "ask_captures")
    title = "Ingress Target"
    target = client.post(
        f"/api/v1/workspaces/{workspace_id}/context/pages", json={"title": title}
    ).json()["data"]
    update = {"title": title, "body_markdown": "# Ingress Target\n\nUpdated."}
    _, proposal = _promote_ingress_proposal(
        client, workspace_id, ask_captures, save_mode="update_draft", **update
    )
    accepted = _accept_ingress_proposal(
        client,
        workspace_id,
        ask_captures,
        proposal["id"],
        final_save_mode="update_draft",
        target_page_id=target["id"],
        **update,
    )

    assert accepted.status_code == 200
    assert UUID(target["id"]) in locked_pages


def test_context_ingress_slug_race_retries_with_next_suffix(
    page_service,
    monkeypatch,
):
    original_slug = context_ingress_module.unique_context_slug
    calls = 0

    def stale_first_slug(session, workspace_id, title):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "collision"
        return original_slug(session, workspace_id, title)

    monkeypatch.setattr(
        context_ingress_module,
        "unique_context_slug",
        stale_first_slug,
    )
    with page_service.session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        parent = session.scalar(
            select(context_ingress_module.WorkspaceTreeNode).where(
                context_ingress_module.WorkspaceTreeNode.workspace_id == workspace.id,
                context_ingress_module.WorkspaceTreeNode.slug == "ask_captures",
            )
        )
        session.add(
            context_ingress_module.ContextPage(
                workspace_id=workspace.id,
                slug="collision",
                title="Existing collision",
                page_type="guide",
            )
        )
        session.flush()

        created = context_ingress_module.insert_ingress_page_with_unique_slug(
            session=session,
            workspace_id=workspace.id,
            title="Collision",
            page_type="guide",
            parent_id=parent.id,
            placement_reason=None,
            placement_confidence="medium",
            actor_kind="human",
            actor_id="dev-local-user",
        )

    assert created.slug == "collision-2"


def _promote_ingress_proposal(client, workspace_id, ask_captures, *, title, **extra):
    session_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/ask/sessions",
        json={"title": title},
    )
    assert session_response.status_code == 201
    turn_response = client.post(
        f"/api/v1/workspaces/{workspace_id}/ask/sessions/"
        f"{session_response.json()['data']['id']}/turns",
        json={"user_message": f"Draft {title}"},
    )
    assert turn_response.status_code == 200
    turn_id = turn_response.json()["data"]["id"]
    promoted = client.post(
        f"/api/v1/workspaces/{workspace_id}/ask/turns/{turn_id}/promote",
        json={
            "save_mode": "create_page",
            "parent_node_id": ask_captures["id"],
            "page_type": "guide",
            "title": title,
            **extra,
        },
    )
    assert promoted.status_code == 201
    return turn_id, promoted.json()["data"]


def _accept_ingress_proposal(
    client, workspace_id, ask_captures, proposal_id, *, title, **extra
):
    return client.post(
        f"/api/v1/workspaces/{workspace_id}/context/ingress-proposals/"
        f"{proposal_id}/accept",
        json={
            "final_save_mode": "create_page",
            "final_parent_node_id": ask_captures["id"],
            "final_page_type": "guide",
            "final_title": title,
            **extra,
        },
    )


def test_ingress_accept_opens_a_review_when_asked_and_follows_policy_otherwise(
    page_service,
):
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_captures = tree_node_by_slug(client, workspace_id, "ask_captures")

    # Default policy: the caller asking for review opens a pending ReviewItem.
    _, explicit = _promote_ingress_proposal(
        client, workspace_id, ask_captures, title="Explicit Review Page"
    )
    accepted = _accept_ingress_proposal(
        client,
        workspace_id,
        ask_captures,
        explicit["id"],
        title="Explicit Review Page",
        review_required=True,
    )

    assert accepted.status_code == 200
    review_id = accepted.json()["data"]["review_item_id"]
    assert review_id is not None
    with page_service.session_factory() as session:
        review = session.get(ReviewItem, UUID(review_id))
        assert review is not None
        assert review.status == "pending"
        assert review.risk_signals["caller_needs_review"] is True

    # With context_ingress_auto=high and no flag from the caller, the policy
    # decides: no review, and the accept audit records review_required False.
    policy = default_review_policy()
    policy["defaults"]["context_ingress_auto"] = "high"
    with page_service.session_factory.begin() as session:
        workspace = session.get(Workspace, UUID(workspace_id))
        assert workspace is not None
        workspace.review_policy = policy
    _, gated = _promote_ingress_proposal(
        client, workspace_id, ask_captures, title="Policy Gated Page"
    )
    accepted = _accept_ingress_proposal(
        client,
        workspace_id,
        ask_captures,
        gated["id"],
        title="Policy Gated Page",
    )
    assert accepted.status_code == 200
    assert accepted.json()["data"]["review_item_id"] is None

    with page_service.session_factory() as session:
        audit = (
            session.query(AuditEvent)
            .filter(
                AuditEvent.action == "context_ingress.proposal.accept",
                AuditEvent.target_id == UUID(gated["id"]),
            )
            .one()
        )
        assert audit.payload["review_required"] is False


def test_ask_turn_feedback_only_accept_creates_feedback_without_context_page(
    page_service,
):
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_captures = tree_node_by_slug(client, workspace_id, "ask_captures")
    before_pages = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages",
    ).json()["data"]

    title = "Feedback Only Note"
    _, proposal = _promote_ingress_proposal(
        client, workspace_id, ask_captures, title=title, save_mode="feedback_only"
    )
    accepted = _accept_ingress_proposal(
        client,
        workspace_id,
        ask_captures,
        proposal["id"],
        title=title,
        final_save_mode="feedback_only",
        review_required=True,
    )

    assert accepted.status_code == 200
    result = accepted.json()["data"]
    detail = client.get(
        f"/api/v1/workspaces/{workspace_id}/reviews/{result['review_item_id']}"
    ).json()["data"]
    # The coded placement reason stays a risk signal, not the review's title.
    assert detail["decision_summary_code"] == "context_ingress_requires_review"
    assert result["context_page_id"] is None
    assert result["context_page_version_id"] is None
    assert result["tree_node_id"] is None
    after_pages = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages",
    ).json()["data"]
    feedback = client.get(
        f"/api/v1/workspaces/{workspace_id}/feedback?target_type=ask_turn",
    )

    assert [page["id"] for page in after_pages] == [page["id"] for page in before_pages]
    assert feedback.status_code == 200
    assert any(
        item["id"] == result["feedback_item_id"] for item in feedback.json()["data"]
    )


def test_ask_session_rejects_non_context_default_parent(page_service):
    client = make_client(page_service)
    workspace_id = current_workspace_id(client)
    ask_root = tree_node_by_slug(client, workspace_id, "ask")

    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/ask/sessions",
        json={
            "title": "Invalid Parent Ask",
            "default_context_parent_tree_node_id": ask_root["id"],
        },
    )

    assert response.status_code == 403
    assert response.json()["error_code"] == "rejected_by_policy"


def current_workspace_id(client: TestClient) -> str:
    return client.get("/api/v1/workspaces").json()["data"]["current_workspace_id"]


def tree_node_by_slug(client: TestClient, workspace_id: str, slug: str) -> dict:
    tree = client.get(f"/api/v1/workspaces/{workspace_id}/tree")
    assert tree.status_code == 200
    return next(node for node in tree.json()["data"]["nodes"] if node["slug"] == slug)


def tree_node_by_target(
    client: TestClient,
    workspace_id: str,
    target_kind: str,
    target_id: str,
) -> dict:
    tree = client.get(f"/api/v1/workspaces/{workspace_id}/tree")
    assert tree.status_code == 200
    return next(
        node
        for node in tree.json()["data"]["nodes"]
        if node["target_kind"] == target_kind and node["target_id"] == target_id
    )
