from dataclasses import replace
from uuid import uuid4

from sqlalchemy.exc import OperationalError

from backend.app.container import DatabaseProvider
from backend.mcp.router import (
    PolicyRejection,
    resolve_target_actor,
    resolve_workspace_id_for_tool,
)
from backend.policy.auth import ActorContext
from backend.policy.rbac import grant_workspace_membership
from backend.scripts.seed_dev import seed_default_workspace


def _test_db(session_factory) -> DatabaseProvider:
    return DatabaseProvider(None, session_factory=session_factory)


def test_resolve_target_actor_rescopes_workspace_role(
    session_factory, mcp_default_actor
):
    viewer = mcp_default_actor(scopes=("mcp:read",), role="viewer")
    workspace_id = viewer.workspace_id
    actor = replace(viewer, role="owner", workspace_role="owner")

    scoped_actor = resolve_target_actor(
        tool_name="search",
        payload={"workspace_id": str(workspace_id), "query": "needle"},
        actor=actor,
        session_factory=session_factory,
        db=_test_db(session_factory),
    )

    assert scoped_actor.workspace_role == "viewer"
    assert scoped_actor.role == "viewer"


def test_resolve_target_actor_preserves_policy_denial_code(session_factory):
    user_id = uuid4()
    allowed_workspace_id = uuid4()
    with session_factory.begin() as session:
        denied_workspace = seed_default_workspace(session)
        grant_workspace_membership(
            session,
            user_id=user_id,
            workspace_id=denied_workspace.id,
            role="viewer",
        )
        denied_workspace_id = denied_workspace.id

    actor = ActorContext(
        actor_kind="human",
        actor_id=str(user_id),
        user_id=user_id,
        role="owner",
        workspace_role="owner",
        workspace_id=allowed_workspace_id,
        token_kind="api_token",
        token_workspace_ids=(allowed_workspace_id,),
        scopes=("mcp:read",),
    )

    result = resolve_target_actor(
        tool_name="search",
        payload={"workspace_id": str(denied_workspace_id), "query": "needle"},
        actor=actor,
        session_factory=session_factory,
        db=_test_db(session_factory),
    )

    assert result.error_code == "token_workspace_denied"


def test_resolve_target_actor_preserves_workspace_membership_missing(
    session_factory,
):
    user_id = uuid4()
    with session_factory() as session:
        target_workspace_id = seed_default_workspace(session).id

    actor = ActorContext(
        actor_kind="human",
        actor_id=str(user_id),
        user_id=user_id,
        role="owner",
        workspace_role="owner",
        workspace_id=None,
        token_kind="session_cookie",
        token_workspace_ids=(),
        scopes=("mcp:read",),
    )

    result = resolve_target_actor(
        tool_name="search",
        payload={"workspace_id": str(target_workspace_id), "query": "needle"},
        actor=actor,
        session_factory=session_factory,
        db=_test_db(session_factory),
    )

    assert isinstance(result, PolicyRejection)
    assert result.error_code == "workspace_membership_missing"


def _seed_page(page_service):
    return page_service.write_page(
        workspace_slug="default",
        slug="page-on-default",
        title="Page on default",
        body_md="# Page on default",
        actor_kind="system",
        actor_id="fix6-test",
        actor_provenance="browser_session",
    )


def test_resolve_workspace_requires_explicit_workspace_when_page_slug_match(
    session_factory,
    page_service,
):
    """Matching page/slug identifiers still cannot replace workspace_id."""
    page_a = _seed_page(page_service)

    result = resolve_workspace_id_for_tool(
        tool_name="upload_image",
        payload={
            "page_id": str(page_a.id),
            "workspace_slug": "default",
        },
        session_factory=session_factory,
    )

    assert isinstance(result, PolicyRejection)
    assert result.error_code == "validation_failed"


def test_resolve_workspace_id_for_tool_keeps_explicit_workspace_for_raw_page_uuid(
    session_factory,
    page_service,
):
    """Raw page UUID ownership is checked later inside the explicit workspace."""
    with session_factory.begin() as session:
        workspace_a_id = seed_default_workspace(session, slug="other", title="Other").id
    page_b = _seed_page(page_service)

    result = resolve_workspace_id_for_tool(
        tool_name="upload_image",
        payload={
            "workspace_id": str(workspace_a_id),
            "page_id": str(page_b.id),
        },
        session_factory=session_factory,
    )

    assert result == workspace_a_id


def test_resolve_target_actor_denies_missing_tool_scope_before_identifier_parsing(
    session_factory,
    mcp_default_actor,
):
    """Scope denial takes precedence over missing workspace/page validation."""
    actor = mcp_default_actor(scopes=("mcp:read",))

    result = resolve_target_actor(
        tool_name="upload_image",
        payload={"page_id": str(uuid4())},
        actor=actor,
        session_factory=session_factory,
        db=_test_db(session_factory),
    )

    assert isinstance(result, PolicyRejection)
    assert result.error_code == "scope_denied"


class _FailingWorkspacePlaneProvider(DatabaseProvider):
    def __init__(self, session_factory, *, unavailable_workspace_id):
        super().__init__(None, session_factory=session_factory)
        self._unavailable_workspace_id = unavailable_workspace_id

    def session_for(self, workspace_id):
        if workspace_id == self._unavailable_workspace_id:
            return _raise_workspace_plane_unreachable
        return super().session_for(workspace_id)


def _raise_workspace_plane_unreachable():
    raise OperationalError(
        "SELECT 1", {}, Exception("could not connect to workspace database")
    )


def test_resolve_target_actor_maps_workspace_plane_failure_to_policy_rejection(
    session_factory,
):
    user_id = uuid4()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        grant_workspace_membership(
            session,
            user_id=user_id,
            workspace_id=workspace.id,
            role="viewer",
        )
        workspace_id = workspace.id

    actor = ActorContext(
        actor_kind="human",
        actor_id=str(user_id),
        user_id=user_id,
        role="owner",
        workspace_role="owner",
        workspace_id=None,
        token_kind="session_cookie",
        token_workspace_ids=(),
        scopes=("mcp:read",),
    )

    result = resolve_target_actor(
        tool_name="search",
        payload={"workspace_id": str(workspace_id), "query": "needle"},
        actor=actor,
        session_factory=session_factory,
        db=_FailingWorkspacePlaneProvider(
            session_factory, unavailable_workspace_id=workspace_id
        ),
    )

    assert isinstance(result, PolicyRejection)
    assert result.error_code == "workspace_plane_unavailable"
