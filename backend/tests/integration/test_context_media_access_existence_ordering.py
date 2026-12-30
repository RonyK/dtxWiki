"""Session denials hide archived pages. PAT authorization precedes lookup."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import delete

from backend.app.container import DatabaseProvider, WorkspaceDirectory
from backend.models.api_token import ApiTokenWorkspace
from backend.models.context import ContextPage
from backend.models.workspace_credential_grant import WorkspaceCredentialGrant
from backend.policy.auth import ActorContext
from backend.policy.rbac import grant_workspace_membership
from backend.services.context.media_access import (
    ContextMediaAccessError,
    ContextMediaAccessPolicy,
)


@pytest.fixture
def policy(session_factory) -> ContextMediaAccessPolicy:
    return ContextMediaAccessPolicy(
        db=DatabaseProvider(None, session_factory=session_factory),
        directory=WorkspaceDirectory(),
    )


@pytest.fixture
def page(page_service):
    return page_service.write_page(
        workspace_slug="default",
        slug="existence-ordering",
        title="Existence ordering",
        body_md="# Active",
        actor_kind="system",
        actor_id="existence-ordering-test",
        actor_provenance="internal",
    )


@pytest.fixture
def viewer(session_factory, page):
    user_id = uuid4()
    with session_factory.begin() as session:
        grant_workspace_membership(
            session, user_id=user_id, workspace_id=page.workspace_id, role="viewer"
        )
    return ActorContext(
        actor_kind="human",
        actor_id=str(user_id),
        user_id=user_id,
        workspace_id=page.workspace_id,
        workspace_role="viewer",
        role="viewer",
        token_kind="session_cookie",
    )


@pytest.fixture
def pending_pat(session_factory, mcp_default_actor, page):
    actor = mcp_default_actor(scopes=("mcp:read", "mcp:write"))
    with session_factory.begin() as session:
        session.execute(
            delete(WorkspaceCredentialGrant).where(
                WorkspaceCredentialGrant.credential_id == actor.token_id
            )
        )
        grant = session.get(ApiTokenWorkspace, (actor.token_id, page.workspace_id))
        grant.sync_state = "pending"
    return replace(
        actor, actor_id=str(actor.user_id),
        workspace_id=None, workspace_role="none", role=None
    )


def test_require_page_archived_and_missing_give_same_denial_to_underprivileged_member(
    policy, page, viewer, session_factory
):
    with session_factory.begin() as session:
        session.get(ContextPage, page.id).lifecycle_status = "archived"

    for page_id in (page.id, uuid4()):
        with pytest.raises(ContextMediaAccessError) as error:
            policy.require_page(
                viewer, page_id, expected_workspace_id=page.workspace_id, role="editor"
            )
        assert (error.value.error_code, error.value.status_code) == ("not_found", 404)


def test_require_page_hides_active_page_from_non_member(
    policy, page
):
    user_id = uuid4()
    stranger = ActorContext(
        actor_kind="human",
        actor_id=str(user_id),
        user_id=user_id,
        workspace_role="viewer",
        role="viewer",
        token_kind="session_cookie",
    )
    with pytest.raises(ContextMediaAccessError) as error:
        policy.require_page(
            stranger, page.id, expected_workspace_id=page.workspace_id, role="viewer"
        )
    assert (error.value.error_code, error.value.status_code) == ("not_found", 404)


def test_require_page_role_insufficient_on_an_active_page_still_403s(
    policy, page, viewer
):
    with pytest.raises(ContextMediaAccessError) as error:
        policy.require_page(
            viewer, page.id, expected_workspace_id=page.workspace_id, role="editor"
        )
    assert error.value.error_code == "workspace_role_insufficient"
    assert error.value.status_code == 403


def test_require_page_version_archived_page_gives_the_same_denial_as_missing(
    policy, page, viewer, session_factory
):
    with session_factory.begin() as session:
        session.get(ContextPage, page.id).lifecycle_status = "archived"

    for page_id, version_id in ((page.id, page.version_id), (uuid4(), uuid4())):
        with pytest.raises(ContextMediaAccessError) as error:
            policy.require_page_version(
                viewer, page_id, version_id,
                expected_workspace_id=page.workspace_id, role="editor",
            )
        assert (error.value.error_code, error.value.status_code) == ("not_found", 404)


def test_require_page_missing_replica_is_identical_for_existing_and_absent_page(
    policy, page, pending_pat
):
    for page_id in (page.id, uuid4()):
        with pytest.raises(ContextMediaAccessError) as error:
            policy.require_page(
                pending_pat, page_id,
                expected_workspace_id=page.workspace_id, role="viewer"
            )
        assert error.value.error_code == "grant_replica_missing"
        assert error.value.status_code == 503


def test_require_page_version_missing_replica_is_identical_for_existing_and_absent(
    policy, page, pending_pat
):
    for page_id, version_id in ((page.id, page.version_id), (uuid4(), uuid4())):
        with pytest.raises(ContextMediaAccessError) as error:
            policy.require_page_version(
                pending_pat, page_id, version_id,
                expected_workspace_id=page.workspace_id, role="viewer",
            )
        assert error.value.error_code == "grant_replica_missing"
        assert error.value.status_code == 503
