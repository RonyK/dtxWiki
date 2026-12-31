"""A caller’s own workspace ID must never authorize access to a foreign page."""

from fastapi.testclient import TestClient

from backend.app.container import assemble
from backend.app.main import create_app
from backend.app.settings import Settings
from backend.tests.conftest import (
    authenticate_test_client,
    authenticate_test_client_in_workspace,
)


def _make_app_client(session_factory, *, secret: str) -> TestClient:
    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret=secret,
    )
    container = assemble(settings, session_factory=session_factory)
    return TestClient(create_app(settings=settings, container=container))


def _current_workspace_id(client: TestClient) -> str:
    response = client.get("/api/v1/workspaces")
    assert response.status_code == 200, response.text
    return response.json()["data"]["current_workspace_id"]


def test_foreign_page_id_under_an_unrelated_workspace_id_is_opaque_404(
    session_factory,
) -> None:
    owner = _make_app_client(session_factory, secret="workspace-isolation-owner")
    owner_workspace_id = authenticate_test_client_in_workspace(
        owner, session_factory, email="isolation-owner@example.com"
    )

    created = owner.post(
        f"/api/v1/workspaces/{owner_workspace_id}/context/pages",
        json={"title": "Owner's private page", "body_md": "# Secret\n"},
    )
    assert created.status_code == 201, created.text
    page_id = created.json()["data"]["id"]

    attacker = _make_app_client(session_factory, secret="workspace-isolation-attacker")
    authenticate_test_client(attacker, email="isolation-attacker@example.com")
    attacker_workspace_id = _current_workspace_id(attacker)
    assert attacker_workspace_id != owner_workspace_id
    url = f"/api/v1/workspaces/{attacker_workspace_id}/context/pages/{page_id}"

    read = attacker.get(url)
    assert read.status_code == 404, read.text

    listing = attacker.get(f"{url}/media")
    assert listing.status_code == 404, listing.text

    begin = attacker.post(
        f"{url}/begin-edit",
        json={"idempotency_key": "cross-tenant-begin-edit-1"},
    )
    assert begin.status_code == 404, begin.text

    patch = attacker.patch(
        url,
        json={
            "body_md": "# Overwritten by attacker\n",
            "base_version_id": created.json()["data"]["version_id"],
            "base_content_hash": created.json()["data"]["content_hash"],
        },
    )
    assert patch.status_code == 404, patch.text

    # The page itself must be completely unaffected by any of the above.
    verify = owner.get(
        f"/api/v1/workspaces/{owner_workspace_id}/context/pages/{page_id}"
    )
    assert verify.status_code == 200, verify.text
    assert verify.json()["data"]["body_md"].endswith("\n---\n# Secret\n")
