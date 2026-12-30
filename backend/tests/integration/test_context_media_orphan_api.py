"""Workspace and server administrator access to orphaned Context media."""

from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.models.user import User
from backend.models.workspace import WorkspaceMembership
from backend.services.admin import server_admin_service
from backend.tests.conftest import authenticate_test_client
from backend.tests.integration.test_context_media_attachments_api import (
    _seed_asset,
    _workspace_id,
    make_client,
)


def make_server_admin_client(page_service, email: str) -> TestClient:
    client = make_client(page_service, email=email)
    with page_service.session_factory.begin() as session:
        user = session.scalar(select(User).where(User.email == email))
        server_admin_service.grant_server_admin(session, user.id, granted_by="test")
    return client


def _seed_page_bound_orphan(page_service, workspace_id):
    _seed_asset(
        page_service,
        UUID(workspace_id),
        created_by_actor_id=str(uuid4()),
        filename="orphan.png",
    )


def test_workspace_orphan_listing_requires_admin_role(page_service):
    editor = make_client(page_service, "orphans-editor@example.com", role="editor")
    workspace_id = _workspace_id(editor)

    response = editor.get(f"/api/v1/workspaces/{workspace_id}/context/media/orphans")
    assert response.status_code == 403, response.text


def test_workspace_orphan_listing_hides_from_outsider(page_service):
    owner = make_client(page_service, "orphans-owner@example.com")
    owner_workspace = _workspace_id(owner)
    _seed_page_bound_orphan(page_service, owner_workspace)

    outsider = TestClient(owner.app)
    authenticate_test_client(outsider, email="orphans-outsider@example.com")
    assert _workspace_id(outsider) != owner_workspace

    response = outsider.get(
        f"/api/v1/workspaces/{owner_workspace}/context/media/orphans"
    )
    assert response.status_code in {403, 404}, response.text
    assert "orphan.png" not in response.text


def test_workspace_orphan_listing_returns_page_title_and_uploader_display_name(
    page_service,
):
    owner = make_client(page_service, "orphans-titled@example.com")
    workspace_id = _workspace_id(owner)
    with page_service.session_factory.begin() as session:
        uploader = session.scalar(
            select(User).where(User.email == "orphans-titled@example.com")
        )
        uploader_id = str(uploader.id)
        uploader_display_name = uploader.display_name

    _seed_asset(
        page_service,
        UUID(workspace_id),
        created_by_actor_id=uploader_id,
        title="Release Notes Draft",
    )

    response = owner.get(f"/api/v1/workspaces/{workspace_id}/context/media/orphans")
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["page_title"] == "Release Notes Draft"
    assert items[0]["uploaded_by_display_name"] == uploader_display_name
    assert items[0]["uploaded_by_display_name"] != ""


def test_admin_orphan_listing_requires_server_admin(page_service):
    member = make_client(page_service, "orphans-nonadmin@example.com")
    workspace_id = _workspace_id(member)

    response = member.get(
        "/api/v1/admin/context-media/orphans", params={"workspace_id": workspace_id}
    )
    assert response.status_code in {401, 403}, response.text


def test_admin_orphan_listing_returns_the_seeded_orphan(page_service):
    admin_client = make_server_admin_client(page_service, "orphans-admin@example.com")
    workspace_id = _workspace_id(admin_client)
    _seed_page_bound_orphan(page_service, workspace_id)

    response = admin_client.get(
        "/api/v1/admin/context-media/orphans", params={"workspace_id": workspace_id}
    )
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert len(items) == 1

    assert items[0]["original_filename"] == "orphan.png"
    assert items[0]["workspace_id"] == workspace_id
    assert items[0]["page_id"] is not None
    # An unknown uploader must not expose a raw actor ID.
    assert items[0]["uploaded_by_display_name"] == "Human editor"


def test_nonmember_server_admin_cannot_read_orphan_metadata(page_service):
    owner = make_client(page_service, "orphan-owner-boundary@example.com")
    workspace_id = _workspace_id(owner)
    _seed_page_bound_orphan(page_service, workspace_id)
    admin = make_server_admin_client(page_service, "orphan-admin-boundary@example.com")

    with page_service.session_factory.begin() as session:
        user = session.scalar(
            select(User).where(User.email == "orphan-admin-boundary@example.com")
        )
        membership = session.scalar(
            select(WorkspaceMembership).where(
                WorkspaceMembership.workspace_id == UUID(workspace_id),
                WorkspaceMembership.user_id == user.id,
            )
        )
        session.delete(membership)
    response = admin.get(
        "/api/v1/admin/context-media/orphans", params={"workspace_id": workspace_id}
    )
    assert response.status_code in (403, 404)
    assert "orphan.png" not in response.text
