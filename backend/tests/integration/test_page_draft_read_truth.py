from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.workspace import Workspace
from backend.repositories.context_page_repo import insert_version
from backend.tests.integration._cross_transport_helpers import make_client
from backend.tests.utils.context_git import save_then_publish
from backend.tests.utils.prepared_body import prepare_context_body


def _pages_url(client) -> str:
    workspace_id = client.get("/api/v1/workspaces").json()["data"][
        "current_workspace_id"
    ]
    return f"/api/v1/workspaces/{workspace_id}/context/pages"


def _create_published(client, *, title: str, body_md: str) -> dict:
    pages_url = _pages_url(client)
    created = client.post(pages_url, json={"title": title, "body_md": ""})
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    published = save_then_publish(
        client.patch,
        f"{pages_url}/{data['id']}",
        json={
            "title": title,
            "body_md": body_md,
            "base_version_id": data["version_id"],
            "base_content_hash": data["content_hash"],
            "expected_editing_revision": data["editing_revision"],
        },
    )
    assert published.status_code == 200, published.text
    return published.json()["data"]


def _stage_draft(client, page):
    response = client.post(
        f"{_pages_url(client)}/{page['id']}/begin-edit",
        json={"idempotency_key": "read-truth-begin", "from": page["version_id"]},
    )
    assert response.status_code == 200, response.text
    editing = response.json()["data"]
    autosave_response = client.post(
        f"{_pages_url(client)}/{page['id']}/autosave",
        json={
            "idempotency_key": "t-49",
            "version_id": editing["version_id"],
            "title": page["title"],
            "body_md": "# Published\n\nUnpublished editor body.\n",
            "base_version_id": editing["version_id"],
            "base_content_hash": editing["content_hash"],
            "expected_editing_revision": editing["editing_revision"],
            "session_version_id": None,
        },
    )
    assert autosave_response.status_code == 200, autosave_response.text
    return autosave_response.json()["data"]


@pytest.mark.parametrize(
    "trigger_type, reason, expected_code",
    [
        ("manual_edit", "page.autosave.draft", "draft.autosave"),
        ("mcp_patch_draft_diverged", "conflict", "draft.alternative"),
        ("mcp_write_draft", "create draft", "draft.mcp_write"),
        (None, None, "draft.never_published"),
    ],
)
def test_draft_reason_from_graph_change_set_operation_or_fallback(
    page_service, trigger_type, reason, expected_code
):
    client = make_client(page_service)
    url = _pages_url(client)
    branched = trigger_type == "mcp_patch_draft_diverged"
    base = None
    if branched:
        base = _create_published(client, title="Draft reason", body_md="# Base")
    with page_service.session_factory.begin() as session:
        if base:
            page = session.get(ContextPage, UUID(base["id"]))
        else:
            workspace = session.scalar(
                select(Workspace).where(Workspace.slug == "default")
            )
            page = ContextPage(
                workspace_id=workspace.id,
                slug=f"draft-reason-{uuid4().hex}",
                title="Draft reason",
                lifecycle_status="draft",
            )
            session.add(page)
            session.flush()
        change_set = None
        if trigger_type:
            change_set = ChangeSet(
                workspace_id=page.workspace_id,
                reason=reason,
                trigger_type=trigger_type,
                actor_type="user",
                actor_id=uuid4(),
                status="applied",
                risk_level="low",
            )
            session.add(change_set)
            session.flush()
        direct_change_set = trigger_type != "manual_edit"
        body = "# Draft\n\nNot published yet.\n"
        fixture_actor_id = str(uuid4())
        version = insert_version(
            session,
            page_id=page.id,
            parent_version_id=page.current_published_version_id,
            body=prepare_context_body(
                session,
                page_id=page.id,
                body_md=body,
                actor_kind="user",
                actor_id=fixture_actor_id,
            ),
            actor_kind="user",
            actor_id=fixture_actor_id,
            version_status="draft",
            graph_status="branched" if branched else "linear",
            change_set_id=change_set.id if change_set and direct_change_set else None,
        )
        if not branched:
            page.current_version_id = version.id
            page.latest_draft_version_id = version.id
        if change_set and not direct_change_set:
            session.add(
                ChangeOperation(
                    workspace_id=page.workspace_id,
                    change_set_id=change_set.id,
                    target_type="context_page",
                    target_id=page.id,
                    operation="save_draft",
                    diff_summary=reason,
                    diff_ref=f"context_page_version:{version.id}",
                )
            )
        page_id = page.id
        params = {"version_id": str(version.id)} if branched else {}

    response = client.get(f"{url}/{page_id}", params=params)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    codes = {item["code"] for item in data["publish_blocked_reasons"]}
    assert expected_code in codes


def test_get_draft_returns_unpublished_warning(page_service):
    client = make_client(page_service)
    pages_url = _pages_url(client)
    created = client.post(
        pages_url,
        json={"title": "Draft", "body_md": "# Draft\n"},
    )
    assert created.status_code == 201, created.text
    page = created.json()["data"]
    page_id = page["id"]

    submitted = client.post(
        f"{pages_url}/{page_id}/submit-for-review",
        json={
            "idempotency_key": "draft-get-warning-submit",
            "version_id": page["version_id"],
            "expected_editing_revision": page["editing_revision"],
        },
    )
    assert submitted.status_code == 200, submitted.text

    response = client.get(f"{pages_url}/{page_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["envelope"]["result_status"] == "succeeded"
    assert {warning["code"] for warning in body["envelope"]["warnings"]} == {
        "draft_unpublished"
    }


def test_reader_modified_time_stays_at_published_head_when_draft_is_staged(
    page_service,
):
    client = make_client(page_service)
    pages_url = _pages_url(client)
    published = _create_published(
        client, title="Published", body_md="# Published\n\nReader body.\n"
    )
    newer = _create_published(
        client, title="Newer published", body_md="# Newer published\n"
    )
    published_at = datetime(2000, 1, 1, 12, 34, 56, 123456, tzinfo=UTC)
    with page_service.session_factory.begin() as session:
        for data, instant in (
            (published, published_at),
            (newer, published_at + timedelta(days=1)),
        ):
            version = session.get(ContextPageVersion, UUID(data["version_id"]))
            page = session.get(ContextPage, UUID(data["id"]))
            version.created_at = instant
            page.updated_at = instant

    draft = _stage_draft(client, published)
    assert datetime.fromisoformat(draft["updated_at"]) == published_at

    # Stamp the draft and the page after both publications, the two wrong
    # candidates for a "modified" time, so ranking by either one is caught.
    with page_service.session_factory.begin() as session:
        version = session.get(ContextPageVersion, UUID(draft["version_id"]))
        page = session.get(ContextPage, UUID(published["id"]))
        version.created_at = published_at + timedelta(days=2)
        page.updated_at = published_at + timedelta(days=2)

    read = client.get(f"{pages_url}/{published['id']}")
    assert read.status_code == 200
    assert datetime.fromisoformat(read.json()["data"]["updated_at"]) == published_at

    page_list = client.get(pages_url)
    assert page_list.status_code == 200
    listed = next(
        page for page in page_list.json()["data"] if page["id"] == published["id"]
    )
    assert datetime.fromisoformat(listed["updated_at"]) == published_at
    # Editors see the open draft badge without changing published read ordering.
    assert listed["latest_draft_version_id"] == draft["version_id"]
    page_ids = [page["id"] for page in page_list.json()["data"]]
    assert page_ids.index(newer["id"]) < page_ids.index(published["id"])


def test_viewer_cannot_infer_a_draft_from_the_editable_head(page_service):
    from backend.policy.auth import ActorContext

    client = make_client(page_service)
    page = _create_published(
        client, title="Page", body_md="# Page\n\nPublished body.\n"
    )
    published_version_id = UUID(page["version_id"])

    draft_version_id = UUID(_stage_draft(client, page)["version_id"])

    editor = ActorContext(
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        provenance="browser_session",
        workspace_role="editor",
    )
    viewer = ActorContext(
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000011",
        provenance="browser_session",
        workspace_role="viewer",
    )

    seen_by_editor = page_service.read_page(page_id=UUID(page["id"]), actor=editor)
    assert seen_by_editor.current_version_id == published_version_id
    assert (
        page_service.read_page(
            page_id=UUID(page["id"]), version_id=draft_version_id, actor=editor
        ).version_id
        == draft_version_id
    )

    seen_by_viewer = page_service.read_page(page_id=UUID(page["id"]), actor=viewer)
    assert seen_by_viewer.version_id == published_version_id
    assert seen_by_viewer.current_version_id == published_version_id
    assert seen_by_viewer.current_published_version_id == published_version_id
