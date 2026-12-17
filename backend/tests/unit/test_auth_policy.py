from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.settings import Settings


def make_client(page_service) -> TestClient:
    return TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
            ),
            page_service=page_service,
        )
    )


def starter_workspace_id(client: TestClient) -> str:
    response = client.get("/api/v1/workspaces")
    assert response.status_code == 200
    workspaces = response.json()["data"]["workspaces"]
    assert len(workspaces) == 1
    return str(workspaces[0]["id"])


def test_rest_auth_rejects_legacy_dev_token_without_session(page_service):
    client = make_client(page_service)

    response = client.get(
        f"/api/v1/workspaces/{uuid4()}/context/pages",
        headers={"Authorization": "Bearer dev-local"},
    )

    assert response.status_code == 401
    assert response.json()["error_code"] == "unauthorized"


def test_personal_api_token_cannot_cross_its_issued_workspace(page_service):
    client = make_client(page_service)
    signup = client.post(
        "/api/v1/auth/signup",
        json={"email": "pat-bound@example.com", "password": "correct-password"},
    )
    assert signup.status_code == 201
    bound_workspace_id = starter_workspace_id(client)
    other = client.post(
        "/api/v1/workspaces",
        json={"title": "Other Workspace", "slug": "pat-other"},
    )
    assert other.status_code == 201, other.text
    other_workspace_id = other.json()["data"]["id"]
    issued = client.post(
        "/api/v1/auth/tokens",
        json={
            "workspace_grants": [{"workspace_id": bound_workspace_id}],
            "name": "bound",
            "scopes": ["mcp:read"],
        },
    )
    assert issued.status_code == 201, issued.text
    token = issued.json()["data"]["plain_token"]
    client.cookies.clear()

    denied = client.get(
        f"/api/v1/workspaces/{other_workspace_id}/context/pages",
        headers={"Authorization": f"Bearer {token}"},
    )

    # P9.1: workspace_id now lives independently in the URL path, so
    # `scope_actor_to_request_workspace` (backend/policy/rest_scopes.py)
    # catches the token/workspace mismatch at the FastAPI dependency layer.
    # `workspace_existence_is_hidden` only masks that as a 404 for an actor
    # with NO relationship to the workspace at all -- this token's owner
    # genuinely is a member of "pat-other" (they created it via session
    # auth), so the mismatch is a transparent 403 now, not a 404. The
    # invariant this test still pins -- the bound PAT cannot reach it even
    # though its owner has a live membership there -- still holds either way.
    assert denied.status_code == 403
    assert denied.json()["error_code"] == "token_workspace_denied"


def test_authentication_channel_sets_honest_actor_provenance():
    from uuid import uuid4

    from backend.services.auth.request_actor import _actor_from_user
    from backend.services.auth.session_service import AuthenticatedUser

    user = AuthenticatedUser(
        user_id=uuid4(),
        email="actor@example.com",
        display_name="Actor",
        status="active",
    )
    expected = {
        "session": "browser_session",
        "oauth_jwt": "oauth_client",
        "api_token": "personal_access_token",
    }
    for token_kind, provenance in expected.items():
        actor = _actor_from_user(
            user=user, workspace_id=None, role=None, token_kind=token_kind
        )
        assert actor.actor_kind == "human"
        assert actor.provenance == provenance


def _pat_actor(*, workspace_id, scopes=("mcp:write",)):
    from uuid import uuid4

    from backend.services.auth.request_actor import ActorContext

    return ActorContext(
        actor_kind="human",
        actor_id=str(uuid4()),
        user_id=uuid4(),
        token_kind="api_token",
        scopes=scopes,
        workspace_id=workspace_id,
        token_workspace_ids=(workspace_id,),
    )


def test_sensitive_agent_page_gate_scopes_to_the_path_workspace():
    """A REST actor is never rebound to the path workspace the way MCP's
    ``resolve_target_actor`` rebinds an MCP one, so this gate takes the path
    workspace explicitly rather than trusting the actor's bound one: passing
    the actor's OWN workspace as the resource succeeds, a different
    ``resource_workspace_id`` is denied regardless of what ``access`` says.
    """
    from uuid import uuid4

    from backend.api.workspace_routes.agent_pages import (
        _require_sensitive_agent_page_access,
    )
    from backend.policy.rbac import WorkspaceAccess
    from backend.services.read_errors import RejectedByPolicyError

    workspace_a, workspace_b = uuid4(), uuid4()
    actor = _pat_actor(workspace_id=workspace_a)

    _require_sensitive_agent_page_access(
        actor,
        WorkspaceAccess(workspace_id=workspace_a, role="owner"),
        resource_workspace_id=workspace_a,
    )
    with pytest.raises(RejectedByPolicyError) as excinfo:
        _require_sensitive_agent_page_access(
            actor,
            WorkspaceAccess(workspace_id=workspace_b, role="owner"),
            resource_workspace_id=workspace_b,
        )
    assert excinfo.value.error_code == "workspace_role_insufficient"
