from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.context import ContextPage
from backend.models.user import User
from backend.policy.rbac import grant_workspace_membership
from backend.schemas.context_write import WriteDraftRequest
from backend.services.context.write_service import ContextWriteService
from backend.services.read.domain_read import DomainReadService
from backend.services.workspace.tree_read import TreeReadService
from backend.tests.conftest import authenticate_test_client
from backend.tests.utils.context_git import (
    merge_preview_binding,
    review_preview_binding,
)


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
    authenticate_test_client(client)
    return client


def _workspace_id(client: TestClient) -> str:
    return client.get("/api/v1/workspaces").json()["data"]["current_workspace_id"]


def test_context_api_creates_updates_and_publishes_draft(page_service, monkeypatch):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    pages_url = f"/api/v1/workspaces/{workspace_id}/context/pages"

    created = client.post(
        pages_url,
        json={"title": "API Context Draft", "page_type": "overview", "body_md": ""},
    )
    draft = created.json()["data"]

    updated = client.post(
        f"{pages_url}/{draft['id']}/autosave",
        json={
            "version_id": draft["version_id"],
            "idempotency_key": "context-api-append",
            "title": "API Context Draft",
            "page_type": "overview",
            "body_md": (
                "# API Context Draft\n\nOriginal body.\n\n## Added\n\nUpdated body."
            ),
            "base_version_id": draft["version_id"],
            "base_content_hash": draft["content_hash"],
            "expected_editing_revision": draft["editing_revision"],
        },
    )
    assert updated.status_code == 200
    updated_data = updated.json()["data"]
    updated_id = updated_data["version_id"]
    updated_hash = updated_data["content_hash"]

    stale = client.post(
        f"{pages_url}/{draft['id']}/autosave",
        json={
            "version_id": draft["version_id"],
            "idempotency_key": "context-api-stale",
            "title": "API Context Draft",
            "body_md": "# Stale",
            "base_version_id": draft["version_id"],
            "base_content_hash": draft["content_hash"],
            "expected_editing_revision": draft["editing_revision"],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error_code"] == "editing_revision_conflict"

    # App assembly already bound its writer. Transport services must retain
    # that explicit dependency even without the legacy session.info bridge.
    monkeypatch.delitem(
        page_service.session_factory.kw["info"], "context_version_writer"
    )
    published = client.post(
        f"{pages_url}/{draft['id']}/versions/{updated_id}/publish",
        json={
            **merge_preview_binding(
                client, f"{pages_url}/{draft['id']}/versions/{updated_id}/publish"
            ),
            "reason": "publish browser-authored context draft",
            "expected_content_hash": updated_hash,
            "expected_references_hash": updated_data["references_hash"],
        },
    )
    assert published.status_code == 200
    data = published.json()["data"]
    assert data["is_published_head"] is True
    assert data["current_published_version_id"] == updated_id
    assert data["latest_draft_version_id"] is None
    assert "## Added" in data["body_md"]


def test_context_inspector_defers_work_and_checks_the_displayed_version(
    page_service, monkeypatch
):
    owner = make_client(page_service)
    workspace_id = _workspace_id(owner)
    pages_url = f"/api/v1/workspaces/{workspace_id}/context/pages"
    created = owner.post(
        pages_url,
        json={"title": "Lazy inspector", "body_md": "# Title\n\nClean published body."},
    ).json()["data"]
    published_response = owner.post(
        f"{pages_url}/{created['id']}/versions/{created['version_id']}/publish",
        json={
            **merge_preview_binding(
                owner,
                f"{pages_url}/{created['id']}/versions/{created['version_id']}/publish",
            ),
            "reason": "publish inspector baseline",
            "expected_content_hash": created["content_hash"],
            "expected_references_hash": created["references_hash"],
        },
    )
    assert published_response.status_code == 200, published_response.text
    published = published_response.json()["data"]
    begun = owner.post(
        f"{pages_url}/{created['id']}/begin-edit",
        json={"from": published["version_id"], "idempotency_key": "inspector-begin"},
    )
    assert begun.status_code == 200, begun.text
    editing = begun.json()["data"]
    saved = owner.post(
        f"{pages_url}/{created['id']}/autosave",
        json={
            "version_id": editing["version_id"],
            "idempotency_key": "lazy-inspector-save",
            "body_md": "# Title\n\n### Draft heading skips a level\n\nDraft body.",
            "base_version_id": editing["version_id"],
            "base_content_hash": editing["content_hash"],
            "expected_editing_revision": editing["editing_revision"],
        },
    ).json()["data"]
    submitted_response = owner.post(
        f"{pages_url}/{created['id']}/submit-for-review",
        json={
            "idempotency_key": "lazy-inspector-submit",
            "version_id": saved["version_id"],
            "expected_editing_revision": saved["editing_revision"],
        },
    )
    assert submitted_response.status_code == 200, submitted_response.text
    submitted = submitted_response.json()["data"]

    counts = []

    def count_backlinks(self, *args):
        counts.append("backlinks")
        return 3

    def count_children(self, **kwargs):
        counts.append("children")
        return 2

    monkeypatch.setattr(
        DomainReadService, "_context_page_backlink_count", count_backlinks
    )
    monkeypatch.setattr(TreeReadService, "children_count", count_children)
    detail_url = f"{pages_url}/{created['id']}"
    detail_response = owner.get(
        detail_url, params={"version_id": published["version_id"]}
    )
    assert detail_response.status_code == 200, detail_response.text
    detail = detail_response.json()["data"]
    assert detail_response.json()["envelope"]["warnings"] == []
    assert detail["pending_review"] is None
    assert detail["pending_draft_version_id"] is None
    assert detail["backlink_count"] is detail["children_count"] is None
    assert counts == []

    clean = owner.get(
        f"{detail_url}/inspector",
        params={"section": "summary", "version_id": published["version_id"]},
    )
    assert clean.status_code == 200, clean.text
    assert clean.json()["data"]["warnings"] == []
    draft = owner.get(
        f"{detail_url}/inspector",
        params={"section": "summary", "version_id": submitted["version_id"]},
    )
    assert draft.status_code == 200, draft.text
    assert any(
        "heading" in warning.lower() for warning in draft.json()["data"]["warnings"]
    )
    assert draft.json()["data"]["backlink_count"] is None
    assert draft.json()["data"]["children_count"] is None
    assert counts == []

    backlinks = owner.get(
        f"{detail_url}/inspector",
        params={"section": "backlinks", "version_id": published["version_id"]},
    )
    assert backlinks.status_code == 200, backlinks.text
    assert backlinks.json()["data"]["backlink_count"] == 3
    assert backlinks.json()["data"]["children_count"] == 2

    viewer = TestClient(owner.app)
    authenticate_test_client(viewer, email="lazy-inspector-viewer@example.com")
    with page_service.session_factory.begin() as session:
        user = session.scalar(
            select(User).where(User.email == "lazy-inspector-viewer@example.com")
        )
        grant_workspace_membership(
            session, user_id=user.id, workspace_id=UUID(workspace_id), role="viewer"
        )
        other_workspace_id = user.default_workspace_id
    hidden = viewer.get(
        f"{detail_url}/inspector",
        params={"section": "summary", "version_id": submitted["version_id"]},
    )
    assert hidden.status_code == 404, hidden.text
    wrong_workspace = viewer.get(
        f"/api/v1/workspaces/{other_workspace_id}/context/pages/{created['id']}/inspector",
        params={"section": "backlinks", "version_id": published["version_id"]},
    )
    assert wrong_workspace.status_code == 404, wrong_workspace.text


def test_workspace_publish_route_rejects_missing_and_stale_hashes(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    pages_url = f"/api/v1/workspaces/{workspace_id}/context/pages"
    created = client.post(
        pages_url,
        json={
            "title": "Stale Hash Reports Current",
            "body_md": "# Stale Hash Reports Current\n\nOriginal body.",
        },
    ).json()["data"]
    original_hash = created["content_hash"]

    revised = client.post(
        f"{pages_url}/{created['id']}/autosave",
        json={
            "version_id": created["version_id"],
            "idempotency_key": "stale-hash-revise",
            "title": "Stale Hash Reports Current",
            "body_md": "# Stale Hash Reports Current\n\nRevised body.",
            "base_version_id": created["version_id"],
            "base_content_hash": original_hash,
            "expected_editing_revision": created["editing_revision"],
        },
    ).json()["data"]
    revised_hash = revised["content_hash"]
    assert revised_hash != original_hash

    publish_url = (
        f"{pages_url}/{created['id']}/versions/{revised['version_id']}/publish"
    )
    submitted = client.post(
        f"{pages_url}/{created['id']}/submit-for-review",
        json={
            "idempotency_key": "stale-hash-submit",
            "version_id": revised["version_id"],
            "expected_editing_revision": revised["editing_revision"],
        },
    ).json()["data"]
    if submitted.get("review_item_id"):
        client.post(
            f"/api/v1/workspaces/{workspace_id}/reviews/{submitted['review_item_id']}"
            "/decision",
            json={
                "decision_type": "approve",
                **review_preview_binding(client, publish_url),
            },
        )

    binding = merge_preview_binding(client, publish_url)
    omitted = client.post(
        publish_url,
        json={**binding, "reason": "publish without a hash"},
    )
    assert omitted.status_code == 422, omitted.text
    assert "expected_content_hash" in omitted.text

    stale = client.post(
        publish_url,
        json={
            **binding,
            "reason": "publish with a stale hash",
            "expected_content_hash": original_hash,
        },
    )
    assert stale.status_code == 409, stale.text
    body = stale.json()
    assert body["error_code"] == "stale_base_version"
    assert body["server_version_id"] == revised["version_id"]
    assert body["server_content_hash"] == revised_hash


def test_write_draft_savepoint_rolls_back_partial_writes_on_error(page_service):
    from backend.models.change import ChangeOperation, ChangeSet
    from backend.models.context import ContextPageVersion
    from backend.models.workspace import Workspace
    from backend.services.audit_service import AuditService

    class _ExplodingAuditService(AuditService):
        def emit(self, **kwargs):
            raise RuntimeError("simulated audit failure mid-write")

    service = ContextWriteService(audit_service=_ExplodingAuditService())

    request = WriteDraftRequest(
        title="Savepoint Rollback Target",
        page_type="overview",
        body_markdown="# Savepoint Rollback Target\n\norphan body",
        reason="trigger mid-write rollback",
    )

    with page_service.session_factory.begin() as session:
        workspace_id = session.query(Workspace).filter_by(slug="default").one().id
        with pytest.raises(RuntimeError, match="simulated audit failure"):
            service.write_draft(
                session=session,
                workspace_id=workspace_id,
                request=request,
                actor_kind="human",
                actor_id="00000000-0000-0000-0000-000000000001",
                actor_role="owner",
            )

    with page_service.session_factory() as session:
        assert (
            session.scalar(
                select(ContextPage.id).where(
                    ContextPage.slug == "savepoint-rollback-target",
                    ContextPage.workspace_id == workspace_id,
                )
            )
            is None
        )
        assert (
            session.scalar(
                select(ContextPageVersion.id).where(
                    ContextPageVersion.body_md.contains("orphan body")
                )
            )
            is None
        )
        assert (
            session.scalar(
                select(ChangeSet.id).where(ChangeSet.reason == request.reason)
            )
            is None
        )
        assert (
            session.scalar(
                select(ChangeOperation.id).where(
                    ChangeOperation.diff_summary == request.reason
                )
            )
            is None
        )
