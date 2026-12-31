from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event, func, select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models import (
    AuditEvent,
    ChangeOperation,
    ContextPage,
    ContextPageVersion,
    PageLink,
    PageNameIndex,
    ReviewItem,
    Workspace,
    WorkspaceMembership,
    WorkspaceTreeNode,
)
from backend.models.library import LibraryItemTombstone
from backend.policy.auth import ActorContext
from backend.repositories import context_page_repo
from backend.services.auth.request_actor import get_rest_actor
from backend.tests.conftest import (
    authenticate_test_client,
    authenticate_test_client_in_workspace,
)
from backend.tests.utils.context_git import (
    merge_preview_binding,
    review_preview_binding,
    save_then_publish,
)
from backend.utils.frontmatter_header import edit_header
from backend.utils.page_frontmatter import (
    parse_page_frontmatter,
)

UNSAFE_MEDIA_MARKDOWN = "![inline](data:image/png;base64,aGVsbG8=)"


def assert_media_markdown_policy_error(response) -> None:
    assert response.status_code == 422
    payload = response.json()
    assert payload["error_code"] == "media_markdown_policy_invalid"
    assert payload["envelope"]["error_code"] == "media_markdown_policy_invalid"


def page_version_and_pointer_snapshot(page_service, page_id: UUID):
    with page_service.session_factory() as session:
        page = session.get(ContextPage, page_id)
        assert page is not None
        pointers = (
            page.current_version_id,
            page.current_published_version_id,
            page.latest_draft_version_id,
        )
        versions = tuple(
            tuple(row)
            for row in session.execute(
                select(*ContextPageVersion.__table__.columns)
                .where(ContextPageVersion.page_id == page_id)
                .order_by(ContextPageVersion.version_no)
            )
        )
    return pointers, versions


def test_pages_api_preserves_foreign_media_reference_error_code(page_service):
    client = make_client(page_service)
    missing_asset_id = uuid4()

    response = client.post(
        pages_url(page_service),
        json={
            "title": "Foreign media reference",
            "body_md": f"![foreign](dtx-media://asset/{missing_asset_id})",
        },
    )

    assert response.status_code == 422
    payload = response.json()
    assert payload["error_code"] == "media_owner_mismatch"
    assert payload["envelope"]["error_code"] == "media_owner_mismatch"


def default_workspace_id(page_service) -> str:
    """P9.1: the new context/pages routes are workspace_id-first. Every test
    in this file authenticates into the seeded "default" workspace (via
    ``make_client``/``authenticate_test_client_in_workspace``), so this looks
    that one id up rather than threading a return value through every call
    site."""

    with page_service.session_factory() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        assert workspace is not None, "default workspace must be seeded"
        return str(workspace.id)


def pages_url(page_service) -> str:
    """P9.1: shorthand for this file's canonical, workspace-scoped pages
    collection URL -- every test authenticates into the same seeded
    "default" workspace (see ``default_workspace_id``)."""

    return f"/api/v1/workspaces/{default_workspace_id(page_service)}/context/pages"


def create_published_page(
    client: TestClient,
    page_service,
    *,
    title: str,
    body_md: str,
    page_type: str | None = None,
    tags: list[str] | None = None,
    aliases: list[str] | None = None,
    slug: str | None = None,
) -> dict:
    """Create a fixture and explicitly publish it so its links and search are live.

    A human-readable slug is assigned after publication when a test needs one.
    """

    created = client.post(pages_url(page_service), json={"title": title}).json()["data"]
    patch_body: dict = {
        "title": title,
        "body_md": body_md,
        "base_version_id": created["version_id"],
        "base_content_hash": created["content_hash"],
    }
    patch_body["expected_editing_revision"] = created["editing_revision"]
    if page_type is not None:
        patch_body["page_type"] = page_type
    if tags is not None:
        patch_body["tags"] = tags
    if aliases is not None:
        patch_body["aliases"] = aliases
    response = save_then_publish(
        client.patch, f"{pages_url(page_service)}/{created['id']}", json=patch_body
    )
    assert response.status_code == 200, response.text
    page = response.json()["data"]
    if slug is not None:
        with page_service.session_factory() as session:
            row = session.get(ContextPage, UUID(page["id"]))
            row.slug = slug
            session.commit()
        page["slug"] = slug
    return page


def make_client(page_service, authenticated: bool = True) -> TestClient:
    client = TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
            ),
            page_service=page_service,
        )
    )
    if authenticated:
        authenticate_test_client_in_workspace(client, page_service.session_factory)
    return client


def _publish_created_version(client, page_service, created, **payload_overrides):
    payload = {
        **merge_preview_binding(
            client,
            f"{pages_url(page_service)}/{created['id']}/versions/{created['version_id']}/publish",
        ),
        "reason": "publish page-first editing version",
        "publish_despite_findings": False,
        "expected_content_hash": created["content_hash"],
        "expected_references_hash": created["references_hash"],
        **payload_overrides,
    }
    return client.post(
        f"{pages_url(page_service)}/{created['id']}/versions/"
        f"{created['version_id']}/publish",
        json=payload,
    )


def _publish_copy(client, page_service, page):
    page_url = f"{pages_url(page_service)}/{page['id']}"
    saved = _browser_save(
        client,
        page_url,
        page,
        str(uuid4()),
        page["body_md"] + "\n\nPublication checkpoint.\n",
    )
    assert saved.status_code == 200, saved.text
    published = _publish_created_version(client, page_service, saved.json()["data"])
    assert published.status_code == 200, published.text
    return published.json()["data"]


def test_browser_reference_draft_stays_shared_through_save_review_and_publish(
    page_service,
):
    # One DB/transport lifecycle: visibility, review evidence and publication
    # pointers must agree after a reference-only edit and its retries.
    owner = make_client(page_service)
    base = pages_url(page_service)
    target = create_published_page(
        owner, page_service, title="Reference source", body_md="# Reference source"
    )
    created = owner.post(
        base,
        json={
            "title": "Shared references",
            "body_md": "# Shared references",
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()["data"]
    page_url = f"{base}/{draft['id']}"
    editor = _editor_client(page_service, "shared-reference-editor@example.com")
    viewer = make_client(page_service, authenticated=False)
    authenticate_test_client_in_workspace(
        viewer,
        page_service.session_factory,
        email="shared-reference-viewer@example.com",
        role="viewer",
    )
    assert viewer.get(page_url).status_code == 404

    reference = {"target_kind": "context_page", "target_id": target["id"]}
    added = owner.post(
        f"{page_url}/references",
        json={
            "version_id": draft["version_id"],
            "expected_editing_revision": draft["editing_revision"],
            "idempotency_key": "shared-reference-add",
            "retry_only": False,
            "add": [reference],
        },
    )
    assert added.status_code == 200, added.text
    assert added.json()["data"]["publication_state"] == "draft"
    draft = editor.get(page_url, params={"version_id": draft["version_id"]}).json()[
        "data"
    ]
    assert draft["references"][0]["target_id"] == target["id"]
    assert _publish_created_version(owner, page_service, draft).status_code == 200
    published = viewer.get(page_url).json()["data"]

    # The reference removal is itself the first write on the published basis.
    removal = {
        "version_id": published["version_id"],
        "expected_editing_revision": published["editing_revision"],
        "idempotency_key": "shared-reference-remove",
        "remove": [reference],
    }
    removed = owner.post(f"{page_url}/references", json=removal)
    assert removed.status_code == 200, removed.text
    draft_id = removed.json()["data"]["version_id"]
    assert draft_id != published["version_id"]
    replay = owner.post(f"{page_url}/references", json={**removal, "retry_only": True})
    assert replay.status_code == 200 and replay.json()["data"]["replayed"]
    assert replay.json()["data"]["receipt_id"] == removed.json()["data"]["receipt_id"]
    assert (
        replay.json()["data"]["editing_revision"]
        == removed.json()["data"]["editing_revision"]
    )
    draft = editor.get(page_url, params={"version_id": draft_id}).json()["data"]
    assert not draft["references"]

    # This valid add would mutate the shared draft if REST lost the flag on
    # its way to the ledger. A missing receipt must only answer unknown.
    before_lookup = page_version_and_pointer_snapshot(page_service, UUID(draft["id"]))
    missing = owner.post(
        f"{page_url}/references",
        json={
            "version_id": draft["version_id"],
            "expected_editing_revision": draft["editing_revision"],
            "idempotency_key": "never-sent-reference",
            "retry_only": True,
            "add": [reference],
        },
    )
    assert missing.status_code == 404, missing.text
    assert missing.json()["error_code"] == "operation_outcome_unknown"
    assert (
        page_version_and_pointer_snapshot(page_service, UUID(draft["id"]))
        == before_lookup
    )
    assert not editor.get(page_url, params={"version_id": draft["version_id"]}).json()[
        "data"
    ]["references"]
    assert viewer.get(page_url).json()["data"]["version_id"] == published["version_id"]
    assert viewer.get(page_url).json()["data"]["references"]

    submitted = owner.post(
        f"{page_url}/submit-for-review",
        json={
            "version_id": draft["version_id"],
            "expected_editing_revision": draft["editing_revision"],
            "idempotency_key": "shared-reference-review",
            "reason": "Check references",
        },
    )
    assert submitted.status_code == 200, submitted.text
    reviewed = submitted.json()["data"]
    assert reviewed["review_item_id"] is not None
    blocked = owner.post(
        f"{page_url}/references",
        json={
            "version_id": reviewed["version_id"],
            "expected_editing_revision": reviewed["editing_revision"],
            "idempotency_key": "review-evidence-is-immutable",
            "add": [reference],
        },
    )
    assert blocked.status_code == 200, blocked.text
    current = editor.get(
        page_url, params={"version_id": reviewed["version_id"]}
    ).json()["data"]
    assert current["references"][0]["target_id"] == target["id"]
    saved = _browser_save(
        owner,
        page_url,
        current,
        "body-after-reference-change",
        "# Shared references\n\nSaved after references.",
    )
    assert saved.status_code == 200, saved.text
    current = saved.json()["data"]
    assert (
        editor.get(page_url, params={"version_id": current["version_id"]}).json()[
            "data"
        ]["body_md"]
        == current["body_md"]
    )
    assert current["version_id"] == reviewed["version_id"]
    assert current["version_status"] == "draft"
    stale = _publish_created_version(
        owner,
        page_service,
        current,
        expected_references_hash=draft["references_hash"],
    )
    assert stale.status_code == 409, stale.text
    publish_url = f"{page_url}/versions/{current['version_id']}/publish"
    binding = merge_preview_binding(owner, publish_url)
    del binding["result_hash"]
    missing_hash = owner.post(
        publish_url,
        json={
            **binding,
            "reason": "Missing merge result fingerprint",
            "expected_content_hash": current["content_hash"],
        },
    )
    assert missing_hash.status_code == 422, missing_hash.text
    assert _publish_created_version(owner, page_service, current).status_code == 200
    assert (
        viewer.get(page_url).json()["data"]["references"][0]["target_id"]
        == target["id"]
    )


def _editor_client(page_service, email):
    client = make_client(page_service, authenticated=False)
    authenticate_test_client_in_workspace(
        client, page_service.session_factory, email=email, role="editor"
    )
    return client


def _browser_save(client, page_url, value, key, body):
    response = client.post(
        f"{page_url}/autosave",
        json={
            "version_id": value["version_id"],
            "body_md": body,
            "base_version_id": value["version_id"],
            "base_content_hash": value["content_hash"],
            "expected_editing_revision": value["editing_revision"],
            "session_version_id": value["version_id"],
            "idempotency_key": key,
            "start_from_version_id": value.get("start_from_version_id"),
        },
    )
    return response


def canonical_token_workspace_denied_bytes(response) -> bytes:
    """Mask the unique request ID when comparing workspace denials."""

    assert response.status_code == 403
    payload = response.json()
    assert payload["error_code"] == "token_workspace_denied"
    assert payload["request_id"]
    return response.content.replace(payload["request_id"].encode(), b"<request-id>")


def test_pages_api_create_rejects_unsafe_media_before_rows(page_service):
    client = make_client(page_service)
    with page_service.session_factory() as session:
        page_count_before = session.scalar(
            select(func.count()).select_from(ContextPage)
        )
        version_count_before = session.scalar(
            select(func.count()).select_from(ContextPageVersion)
        )

    response = client.post(
        pages_url(page_service),
        json={
            "title": "Unsafe media create",
            "body_md": UNSAFE_MEDIA_MARKDOWN,
        },
    )

    assert_media_markdown_policy_error(response)
    with page_service.session_factory() as session:
        assert (
            session.scalar(select(func.count()).select_from(ContextPage))
            == page_count_before
        )
        assert (
            session.scalar(select(func.count()).select_from(ContextPageVersion))
            == version_count_before
        )


def test_pages_api_update_and_autosave_reject_unsafe_media_without_mutation(
    page_service,
):
    client = make_client(page_service)
    draft = client.post(
        pages_url(page_service),
        json={"title": "Unsafe media existing", "body_md": "# Safe draft body"},
    ).json()["data"]
    page_id = UUID(draft["id"])
    page_url = f"{pages_url(page_service)}/{page_id}"
    before = page_version_and_pointer_snapshot(page_service, page_id)

    update_response = client.patch(
        page_url,
        json={
            "title": draft["title"],
            "body_md": UNSAFE_MEDIA_MARKDOWN,
            "base_version_id": draft["version_id"],
            "base_content_hash": draft["content_hash"],
            "expected_editing_revision": draft["editing_revision"],
        },
    )
    assert_media_markdown_policy_error(update_response)
    assert page_version_and_pointer_snapshot(page_service, page_id) == before

    autosave_response = _browser_save(
        client, page_url, draft, "t-13", UNSAFE_MEDIA_MARKDOWN
    )
    assert_media_markdown_policy_error(autosave_response)
    assert page_version_and_pointer_snapshot(page_service, page_id) == before


def test_autosave_resumes_the_same_row_instead_of_duplicating(page_service):
    """Autosaves and durable receipt retries preserve the selected shared row."""

    client = make_client(page_service)
    created = client.post(
        pages_url(page_service),
        json={},
    ).json()["data"]
    page_id = created["id"]

    autosave_url = f"{pages_url(page_service)}/{page_id}/autosave"
    first_request = {
        "version_id": created["version_id"],
        "idempotency_key": "t-15",
        "title": created["title"],
        "body_md": "# First autosave\n",
        "base_version_id": created["version_id"],
        "base_content_hash": created["content_hash"],
        "expected_editing_revision": created["editing_revision"],
    }
    first = client.post(autosave_url, json=first_request)
    assert first.status_code == 200, first.text
    first_data = first.json()["data"]
    assert first_data["version_status"] == "draft"

    second = client.post(
        autosave_url,
        json={
            "version_id": first_data["version_id"],
            "idempotency_key": "t-16",
            "title": created["title"],
            "body_md": "# Second autosave\n",
            "base_version_id": first_data["version_id"],
            "base_content_hash": first_data["content_hash"],
            "expected_editing_revision": first_data["editing_revision"],
        },
    )
    assert second.status_code == 200, second.text
    second_data = second.json()["data"]
    assert second_data["version_id"] == first_data["version_id"]

    # REST receipt lookups replay the original outcome even after another
    # save, and neither a conflicting payload nor an unknown key may write.
    before_retry = page_version_and_pointer_snapshot(page_service, UUID(page_id))
    replay = client.post(autosave_url, json={**first_request, "retry_only": True})
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == first_data

    changed_retry = client.post(
        autosave_url,
        json={
            **first_request,
            "body_md": "# Different intent\n",
            "retry_only": True,
        },
    )
    assert changed_retry.status_code == 409, changed_retry.text
    assert changed_retry.json()["error_code"] == "idempotency_key_conflict"

    missing_retry = client.post(
        autosave_url,
        json={
            **first_request,
            "idempotency_key": "never-sent-autosave",
            "body_md": "# Must not autosave\n",
            "base_version_id": second_data["version_id"],
            "base_content_hash": second_data["content_hash"],
            "expected_editing_revision": second_data["editing_revision"],
            "retry_only": True,
        },
    )
    assert missing_retry.status_code == 404, missing_retry.text
    assert missing_retry.json()["error_code"] == "operation_outcome_unknown"
    assert (
        page_version_and_pointer_snapshot(page_service, UUID(page_id)) == before_retry
    )

    with page_service.session_factory() as session:
        page_versions = session.scalars(
            select(ContextPageVersion).where(
                ContextPageVersion.page_id == UUID(page_id),
            )
        ).all()
    assert len(page_versions) == 1
    assert page_versions[0].id == UUID(first_data["version_id"])
    assert (
        parse_page_frontmatter(page_versions[0].body_md).body == "# Second autosave\n"
    )


def test_begin_context_edit_gives_each_author_the_same_readable_row(
    page_service,
):
    """Begin reads the published version; the first save opens the draft others join."""

    owner_client = make_client(page_service)
    created = create_published_page(
        owner_client,
        page_service,
        title="Shared Editing Target",
        body_md="# Shared Editing Target\n\nPublished body.",
    )
    page_id = created["id"]

    owner_editing = owner_client.post(
        f"{pages_url(page_service)}/{page_id}/begin-edit",
        json={"idempotency_key": "t-17"},
    ).json()["data"]
    assert owner_editing["version_id"] == created["version_id"]
    assert owner_editing["draft_placement"]["outcome"] == "unchanged"

    other_client = _editor_client(page_service, "second-author@example.com")
    page_url = f"{pages_url(page_service)}/{page_id}"
    edited_body = owner_editing["body_md"] + "\n\nOwner edit."
    # The first REST write forwards the basis begin returned, as documented.
    saved = owner_client.patch(
        page_url,
        json={
            "body_md": edited_body,
            "base_version_id": owner_editing["version_id"],
            "base_content_hash": owner_editing["content_hash"],
            "expected_editing_revision": owner_editing["editing_revision"],
            "start_from_version_id": owner_editing["start_from_version_id"],
        },
    )
    assert saved.status_code == 200, saved.text
    owner_editing = saved.json()["data"]
    owner_version_id = owner_editing["version_id"]
    assert owner_version_id != created["version_id"]
    other_editing = other_client.post(
        f"{page_url}/begin-edit",
        json={"idempotency_key": "t-18-after-save"},
    ).json()["data"]
    assert other_editing["version_id"] == owner_version_id
    assert other_editing["draft_placement"]["outcome"] == "joined"

    with page_service.session_factory() as session:
        editing_rows = session.scalars(
            select(ContextPageVersion).where(
                ContextPageVersion.page_id == UUID(page_id),
                ContextPageVersion.version_status == "draft",
            )
        ).all()
    assert len(editing_rows) == 1

    # Either editor can request review of the shared draft.
    submitted = other_client.post(
        f"{pages_url(page_service)}/{page_id}/submit-for-review",
        json={
            "idempotency_key": "t-19",
            "version_id": owner_version_id,
            "expected_editing_revision": owner_editing["editing_revision"],
        },
    )
    assert submitted.status_code == 200, submitted.text
    with page_service.session_factory() as session:
        reviewed = session.get(ContextPageVersion, UUID(owner_version_id))
        assert reviewed.version_status == "draft"
        assert reviewed.body_md == edited_body


def _publish_and_replay_after_approval(page_service):
    client = make_client(page_service)
    workspace_id = default_workspace_id(page_service)
    other_client = _editor_client(page_service, "viewer@example.com")
    created = client.post(
        pages_url(page_service),
        json={
            "title": "Full Flow Target",
            "body_md": "# Full Flow Target\n\nPublished body.",
        },
    ).json()["data"]
    page_id = created["id"]
    page_url = f"{pages_url(page_service)}/{page_id}"

    assert created["version_status"] == "draft"
    before = page_version_and_pointer_snapshot(page_service, UUID(created["id"]))
    assert before[0] == (UUID(created["version_id"]), None, None)

    response = _publish_created_version(client, page_service, created)

    assert response.status_code == 200, response.text
    published = response.json()["data"]
    assert published["version_id"] == created["version_id"]
    assert published["version_status"] == "published_snapshot"
    assert published["current_published_version_id"] == created["version_id"]
    with page_service.session_factory() as session:
        page = session.get(ContextPage, UUID(created["id"]))
        version = session.get(ContextPageVersion, UUID(created["version_id"]))
        assert page is not None and version is not None
        assert page.current_version_id == version.id
        assert page.current_published_version_id == version.id
        assert page.latest_draft_version_id is None
        assert version.version_status == "published_snapshot"

    begun = client.post(
        f"{page_url}/begin-edit",
        json={"idempotency_key": "t-28"},
    ).json()["data"]
    editing_basis_id = begun["version_id"]

    saved = client.post(
        f"{page_url}/autosave",
        json={
            "version_id": editing_basis_id,
            "idempotency_key": "t-29",
            "body_md": "# Full Flow Target\n\nEdited body.",
            "base_version_id": editing_basis_id,
            "base_content_hash": begun["content_hash"],
            "expected_editing_revision": begun["editing_revision"],
        },
    )
    assert saved.status_code == 200, saved.text
    saved_data = saved.json()["data"]
    editing_version_id = saved_data["version_id"]
    assert editing_version_id != editing_basis_id
    assert saved_data["version_status"] == "draft"

    # A stale expected_editing_revision must conflict, not silently apply.
    stale = client.post(
        f"{page_url}/autosave",
        json={
            "version_id": editing_version_id,
            "idempotency_key": "t-30",
            "body_md": "# Full Flow Target\n\nShould not land.",
            "base_version_id": editing_version_id,
            "base_content_hash": saved_data["content_hash"],
            "expected_editing_revision": begun["editing_revision"],
        },
    )
    assert stale.status_code == 409

    with page_service.session_factory() as session:
        editing_row = session.get(ContextPageVersion, UUID(editing_version_id))
        current_revision = editing_row.editing_revision
        assert (
            parse_page_frontmatter(editing_row.body_md).body
            == "# Full Flow Target\n\nEdited body."
        )
        assert editing_row.version_status == "draft"

    # Default reads still select the published body.
    still_hidden = other_client.get(page_url).json()["data"]
    assert (
        parse_page_frontmatter(still_hidden["body_md"]).body
        == "# Full Flow Target\n\nPublished body."
    )

    submitted = client.post(
        f"{page_url}/submit-for-review",
        json={
            "idempotency_key": "t-31",
            "version_id": editing_version_id,
            "expected_editing_revision": current_revision,
        },
    )
    assert submitted.status_code == 200, submitted.text
    review_item_id = submitted.json()["data"]["review_item_id"]
    reviewer_view = other_client.get(
        page_url,
        params={"version_id": editing_version_id},
    )
    assert reviewer_view.status_code == 200
    assert (
        parse_page_frontmatter(reviewer_view.json()["data"]["body_md"]).body
        == "# Full Flow Target\n\nEdited body."
    )

    decision = other_client.post(
        f"/api/v1/workspaces/{workspace_id}/reviews/{review_item_id}/decision",
        json={
            "decision_type": "approve",
            **review_preview_binding(
                other_client,
                f"{page_url}/versions/{editing_version_id}/publish",
            ),
        },
    )
    assert decision.status_code == 200, decision.text

    # Approval has already published this exact version. A failed earlier
    # transaction may leave the derived Git ref behind; the replay branch
    # must still align it before returning its existing audit result.
    store = page_service.session_factory.kw["info"]["context_snapshot_store"]
    with page_service.session_factory() as session:
        baseline_oid = session.get(
            ContextPageVersion, UUID(created["version_id"])
        ).commit_oid
        selected_oid = session.get(
            ContextPageVersion, UUID(editing_version_id)
        ).commit_oid
    store.set_head(UUID(workspace_id), UUID(page_id), baseline_oid)

    published = _publish_created_version(client, page_service, saved_data)
    assert published.status_code == 200, published.text
    assert store.list_heads(UUID(workspace_id))[UUID(page_id)] == selected_oid

    everyone_now_sees_it = other_client.get(page_url).json()["data"]
    assert (
        parse_page_frontmatter(everyone_now_sees_it["body_md"]).body
        == "# Full Flow Target\n\nEdited body."
    )


def test_publish_replay_ignores_backward_audit_timestamps(page_service):
    """Replay the approved head after the clock steps back between publishes."""

    origin = datetime(2026, 1, 1, tzinfo=UTC)
    emitted = []

    def stamp_publish(_mapper, _connection, row):
        if row.action != "context_page.draft.publish":
            return
        row.created_at = origin - timedelta(seconds=len(emitted))
        emitted.append((row.workspace_id, row.target_id, row.payload["version_id"]))

    event.listen(AuditEvent, "before_insert", stamp_publish)
    try:
        _publish_and_replay_after_approval(page_service)
    finally:
        event.remove(AuditEvent, "before_insert", stamp_publish)
    assert len(emitted) == 2
    assert emitted[0][:2] == emitted[1][:2]
    assert emitted[0][2] != emitted[1][2]


def test_page_first_creation_defaults_title_slug_and_allows_empty_body(page_service):
    from backend.app.container import assemble
    from backend.services.lint import LintModule, LintStage

    checked_bodies = []

    class SaveObserver:
        rule_id = "test.injected_save"
        layer = "format"
        default_enabled = True
        applies_to = frozenset({"context_page"})
        stages = frozenset({LintStage.SAVE})

        def check_body(self, body, ctx):
            checked_bodies.append((body, ctx.workspace_id))
            return []

    settings = Settings(
        database_url="sqlite+pysqlite:///:memory:",
        session_secret="test-session-secret",
    )
    container = assemble(
        settings,
        session_factory=page_service.session_factory,
        lint_modules=(LintModule("save_observer", 1000, (SaveObserver(),)),),
    )
    client = TestClient(create_app(container=container))
    authenticate_test_client_in_workspace(client, page_service.session_factory)

    first = client.post(
        pages_url(page_service),
        json={},
    )
    assert first.status_code == 201, first.text
    first_data = first.json()["data"]
    assert first_data["title"] == "제목 없음"
    assert first_data["slug"] == f"p-{first_data['id']}"
    stored = parse_page_frontmatter(first_data["body_md"])
    assert (stored.body, stored.page_type) == ("", "document")
    assert first_data["version_status"] == "draft"
    # The workspace-scoped REST service must use the container's extra module.
    assert (first_data["body_md"], UUID(first_data["workspace_id"])) in checked_bodies

    reread = client.get(f"{pages_url(page_service)}/{first_data['id']}")
    assert reread.status_code == 200, reread.text
    assert reread.json()["data"]["current_version_id"] == first_data["version_id"]

    # A second page-first call with no title collides with nothing: it is
    # a distinct page, not an upsert into the first "제목 없음" page.
    second = client.post(
        pages_url(page_service),
        json={},
    )
    assert second.status_code == 201, second.text
    second_data = second.json()["data"]
    assert second_data["id"] != first_data["id"]
    assert second_data["slug"] != first_data["slug"]

    explicit_title = client.post(
        pages_url(page_service),
        json={"title": "Explicit Title Only"},
    )
    assert explicit_title.status_code == 201, explicit_title.text
    explicit_data = explicit_title.json()["data"]
    assert explicit_data["title"] == "Explicit Title Only"
    assert explicit_data["slug"] == f"p-{explicit_data['id']}"

    assert parse_page_frontmatter(explicit_data["body_md"]).body == ""


def test_second_editing_session_does_not_contaminate_an_already_submitted_draft(
    page_service,
):
    """An explicit fork and a submitted shared draft keep their own
    metadata: a later draft E renaming the page must not change what the
    already-submitted draft D reads, and the name index records E's title
    against E only."""

    client = make_client(page_service)
    older = create_published_page(
        client,
        page_service,
        title="Legit Public Title",
        body_md="# Legit Public Title\n\nPublished.",
    )
    published = _publish_copy(client, page_service, older)
    page_id = published["id"]
    begun_d = client.post(
        f"{pages_url(page_service)}/{page_id}/begin-edit",
        json={"idempotency_key": "t-37", "from": published["version_id"]},
    ).json()["data"]
    saved_d = _browser_save(
        client,
        f"{pages_url(page_service)}/{page_id}",
        begun_d,
        "t-37-first-save",
        begun_d["body_md"] + "\n\nD's submitted edit.",
    )
    assert saved_d.status_code == 200, saved_d.text
    saved_d = saved_d.json()["data"]
    d_version_id = saved_d["version_id"]

    submitted = client.post(
        f"{pages_url(page_service)}/{page_id}/submit-for-review",
        json={
            "idempotency_key": "t-38",
            "version_id": d_version_id,
            "expected_editing_revision": saved_d["editing_revision"],
        },
    )
    assert submitted.status_code == 200, submitted.text

    begun_e = client.post(
        f"{pages_url(page_service)}/{page_id}/begin-edit",
        json={"idempotency_key": "t-39", "from": older["version_id"]},
    ).json()["data"]
    e_version_id = begun_e["version_id"]
    assert e_version_id != d_version_id

    saved_e = client.post(
        f"{pages_url(page_service)}/{page_id}/autosave",
        json={
            "version_id": e_version_id,
            "idempotency_key": "t-40",
            "title": "Confidential Second Session Title",
            "body_md": "# Confidential Second Session Title\n\nNot shared yet.",
            "base_version_id": e_version_id,
            "base_content_hash": begun_e["content_hash"],
            "expected_editing_revision": begun_e["editing_revision"],
            "start_from_version_id": begun_e["start_from_version_id"],
        },
    )
    assert saved_e.status_code == 200, saved_e.text
    e_version_id = saved_e.json()["data"]["version_id"]
    assert e_version_id != d_version_id

    other_client = _editor_client(page_service, "second-session-viewer@example.com")
    draft_read = other_client.get(
        f"{pages_url(page_service)}/{page_id}", params={"version_id": d_version_id}
    )
    assert draft_read.status_code == 200, draft_read.text
    assert draft_read.json()["data"]["title"] == "Legit Public Title"

    with page_service.session_factory() as session:
        index_rows = session.scalars(
            select(PageNameIndex).where(PageNameIndex.page_id == UUID(page_id))
        ).all()
    assert any(
        row.name == "Confidential Second Session Title"
        and row.source_version_id == UUID(e_version_id)
        for row in index_rows
    ), [(r.name, r.visibility_scope) for r in index_rows]


def test_pages_api_create_list_read_update(page_service):
    client = make_client(page_service)

    created_response = client.post(
        pages_url(page_service),
        json={
            "title": "Hello",
            "body_md": "# Hello",
            "page_type": "decision",
            "tags": ["release", "decision"],
            "aliases": ["Launch Plan", "Release Brief"],
        },
    )
    assert created_response.status_code == 201
    created_body = created_response.json()
    assert created_body["envelope"]["result_status"] == "partial"
    assert created_body["envelope"]["request_id"]
    created = created_body["data"]
    with page_service.session_factory() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        inbox = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace.id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.slug == "inbox",
            )
        )
        placement = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace.id,
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == UUID(created["id"]),
                WorkspaceTreeNode.primary_placement.is_(True),
            )
        )
    assert placement is not None
    assert placement.parent_id == inbox.id

    assert "type: decision" in created["body_md"]
    assert "tags:\n  - release\n  - decision" in created["body_md"]
    assert "aliases:\n  - Launch Plan\n  - Release Brief" in created["body_md"]
    assert created["body_md"].endswith("# Hello")

    list_response = client.get(pages_url(page_service))
    assert list_response.json()["data"][0]["aliases"] == [
        "Launch Plan",
        "Release Brief",
    ]

    tags_response = client.get(f"{pages_url(page_service)}/tags?q=rel")
    assert tags_response.json()["data"] == ["release"]

    read_response = client.get(f"{pages_url(page_service)}/{created['id']}")
    assert read_response.json()["data"]["workspace_id"] == str(workspace.id)
    assert read_response.json()["data"]["body_md"] == created["body_md"]
    assert read_response.json()["data"]["tags"] == ["release", "decision"]
    assert read_response.json()["data"]["aliases"] == ["Launch Plan", "Release Brief"]

    with page_service.session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        context_root = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace.id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.slug == "context",
            )
        )
        destination = WorkspaceTreeNode(
            workspace_id=workspace.id,
            section="context",
            node_kind="folder",
            parent_id=context_root.id,
            sort_key="9999",
            title="Specs",
            slug="specs",
            primary_placement=False,
        )
        session.add(destination)
        session.flush()
        destination_id = destination.id

    published = _publish_created_version(client, page_service, created)
    assert published.status_code == 200, published.text
    created = published.json()["data"]
    page_url = f"{pages_url(page_service)}/{created['id']}"
    staged = client.patch(
        page_url,
        json={
            "title": "Hello v2",
            "body_md": "# Hello v2",
            "page_type": "guide",
            "tags": [],
            "aliases": ["Updated Alias"],
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
            "destination_node_id": str(destination_id),
        },
    )
    assert staged.status_code == 200, staged.text
    staged_page = staged.json()["data"]
    assert staged_page["draft_destination_node_id"] == str(destination_id)
    detail = client.get(page_url, params={"version_id": staged_page["version_id"]})
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["draft_destination_node_id"] == str(destination_id)
    assert detail.json()["data"]["parent_node_id"] == str(inbox.id)
    update_response = _publish_created_version(client, page_service, staged_page)
    assert update_response.status_code == 200
    updated = update_response.json()["data"]
    assert updated["draft_destination_node_id"] is None
    assert "type: guide" in updated["body_md"]
    assert "tags:" not in updated["body_md"]
    assert "aliases:\n  - Updated Alias" in updated["body_md"]
    assert updated["page_type"] == "guide"
    assert updated["tags"] == []
    assert updated["aliases"] == ["Updated Alias"]
    assert updated["parent_version_id"] == created["version_id"]
    with page_service.session_factory() as session:
        moved_placement = session.get(WorkspaceTreeNode, placement.id)
    assert moved_placement.parent_id == destination_id
    # Explorer can move the live node without changing the published version's
    # metadata. A text save must leave it there; explicitly choosing Specs
    # again must stage an intent the next publication can apply.
    external_move = client.post(
        f"/api/v1/workspaces/{workspace.id}/tree/move",
        json={"node_id": str(moved_placement.id), "new_parent_id": str(inbox.id)},
    )
    assert external_move.status_code == 200, external_move.text

    begun = client.post(
        f"{page_url}/begin-edit",
        json={"from": updated["version_id"], "idempotency_key": "t-42-begin"},
    )
    assert begun.status_code == 200, begun.text
    editing = begun.json()["data"]
    autosave_response = client.post(
        f"{page_url}/autosave",
        json={
            "version_id": editing["version_id"],
            "idempotency_key": "t-42",
            "title": "Hello v3",
            "body_md": "# Hello v3",
            "page_type": "guide",
            "tags": ["autosaved"],
            "aliases": ["Autosaved Alias"],
            "base_version_id": editing["version_id"],
            "base_content_hash": editing["content_hash"],
            "expected_editing_revision": editing["editing_revision"],
        },
    )
    assert autosave_response.status_code == 200
    autosaved = autosave_response.json()["data"]
    assert autosaved["page_metadata"]["placement_parent_node_id"] == str(destination_id)
    assert autosaved["draft_destination_node_id"] is None
    assert autosaved["tags"] == ["autosaved"]
    assert autosaved["aliases"] == ["Autosaved Alias"]
    assert autosaved["parent_version_id"] == updated["version_id"]

    request = {
        "version_id": autosaved["version_id"],
        "idempotency_key": "t-43",
        "title": "Hello v4",
        "body_md": "# Hello v4",
        "page_type": "guide",
        "tags": ["autosaved"],
        "aliases": ["Autosaved Alias"],
        "base_version_id": autosaved["version_id"],
        "base_content_hash": autosaved["content_hash"],
        "expected_editing_revision": autosaved["editing_revision"],
        "session_version_id": autosaved["version_id"],
        "destination_node_id": str(destination_id),
    }
    session_autosave_response = client.post(f"{page_url}/autosave", json=request)
    assert session_autosave_response.status_code == 200
    session_autosaved = session_autosave_response.json()["data"]
    assert session_autosaved["version_id"] == autosaved["version_id"]
    assert session_autosaved["draft_destination_node_id"] == str(destination_id)
    final = _publish_created_version(client, page_service, session_autosaved)
    assert final.status_code == 200, final.text
    assert client.get(page_url).json()["data"]["parent_node_id"] == str(destination_id)
    retry = client.post(f"{page_url}/autosave", json={**request, "retry_only": True})
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"] == session_autosaved

    historical = client.get(
        page_url,
        params={"version_id": created["version_id"]},
    )
    assert historical.status_code == 200
    assert historical.json()["data"]["page_type"] == "decision"
    assert historical.json()["data"]["tags"] == ["release", "decision"]
    assert historical.json()["data"]["aliases"] == ["Launch Plan", "Release Brief"]


def _create_draft(client, url, title, body_md, **metadata):
    return client.post(
        url, json={"title": title, "body_md": body_md, **metadata}
    ).json()["data"]


def test_hidden_page_and_workspace_identifiers_collapse_to_not_found(page_service):
    owner = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(owner, url, "Hidden Target", "# Hidden Target")

    outsider = TestClient(owner.app)
    authenticate_test_client(outsider, email="page-outsider@example.com")
    responses = [
        outsider.get(f"{url}/{created['id']}"),
        outsider.get(f"{url}/by-slug/hidden-target"),
        outsider.post(
            f"{url}/{created['id']}/versions/{created['version_id']}/discard",
            json={"reason": "not visible"},
        ),
        outsider.get(f"{url}/{UUID(int=0)}"),
    ]
    assert {response.status_code for response in responses} == {404}
    assert {response.json()["error_code"] for response in responses} == {"not_found"}

    anonymous = TestClient(owner.app)
    anonymous_responses = [
        anonymous.get(f"{url}/{created['id']}"),
        anonymous.get(f"{url}/{UUID(int=0)}"),
    ]
    assert {response.status_code for response in anonymous_responses} == {401}
    assert len({response.json()["error_code"] for response in anonymous_responses}) == 1


def test_oauth_foreign_workspace_page_id_and_slug_match_missing(page_service):
    # A member whose OAuth token excludes this workspace gets a transparent 403.
    owner = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(owner, url, "OAuth Hidden Target", "# OAuth Hidden Target")
    owner_id = UUID(owner.get("/api/v1/auth/me").json()["data"]["user_id"])
    seeded_workspace_id = UUID(default_workspace_id(page_service))
    with page_service.session_factory() as session:
        starter_workspace_id = session.scalars(
            select(WorkspaceMembership.workspace_id).where(
                WorkspaceMembership.user_id == owner_id,
                WorkspaceMembership.workspace_id != seeded_workspace_id,
            )
        ).one()

    owner.app.dependency_overrides[get_rest_actor] = lambda: ActorContext(
        actor_kind="human",
        actor_id=str(owner_id),
        user_id=owner_id,
        workspace_id=starter_workspace_id,
        workspace_role="owner",
        role="owner",
        scopes=("mcp:read",),
        token_kind="oauth_jwt",
        token_workspace_ids=(starter_workspace_id,),
        provenance="oauth_client",
    )
    try:
        hidden_id = owner.get(f"{url}/{created['id']}")
        missing_id = owner.get(f"{url}/{uuid4()}")
        hidden_slug = owner.get(f"{url}/by-slug/{created['slug']}")
        missing_slug = owner.get(f"{url}/by-slug/oauth-missing-target")
    finally:
        owner.app.dependency_overrides.pop(get_rest_actor, None)

    assert canonical_token_workspace_denied_bytes(
        hidden_id
    ) == canonical_token_workspace_denied_bytes(missing_id)
    assert canonical_token_workspace_denied_bytes(
        hidden_slug
    ) == canonical_token_workspace_denied_bytes(missing_slug)


def test_pages_api_rejects_tree_cycle_destinations(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(client, url, "Cycle Guard", "# Cycle Guard")
    published = _publish_created_version(client, page_service, created)
    assert published.status_code == 200, published.text
    created = published.json()["data"]
    page_url = f"{url}/{created['id']}"

    with page_service.session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        placement = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace.id,
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == UUID(created["id"]),
                WorkspaceTreeNode.primary_placement.is_(True),
            )
        )
        child = WorkspaceTreeNode(
            workspace_id=workspace.id,
            section="context",
            node_kind="folder",
            parent_id=placement.id,
            sort_key="9999",
            title="Nested child",
            slug="nested-child",
            primary_placement=False,
        )
        session.add(child)
        session.flush()
        self_destination_id = placement.id
        child_destination_id = child.id

    def stage_move(destination_id):
        return client.patch(
            page_url,
            json={
                "title": "Cycle Guard v2",
                "body_md": "# Cycle Guard v2",
                "base_version_id": created["version_id"],
                "base_content_hash": created["content_hash"],
                "destination_node_id": str(destination_id),
            },
        )

    for destination_id in (self_destination_id, child_destination_id, uuid4()):
        update_response = stage_move(destination_id)
        assert update_response.status_code == 422
        assert update_response.json()["error_code"] == "validation_failed"

    with page_service.session_factory.begin() as session:
        child = session.get(WorkspaceTreeNode, child_destination_id)
        placement = session.get(WorkspaceTreeNode, self_destination_id)
        child.parent_id = placement.parent_id

    staged = stage_move(child_destination_id)
    assert staged.status_code == 200, staged.text
    staged = staged.json()["data"]
    with page_service.session_factory.begin() as session:
        session.get(
            WorkspaceTreeNode, child_destination_id
        ).parent_id = self_destination_id

    refused = _publish_created_version(client, page_service, staged)
    assert refused.status_code == 422, refused.text
    with page_service.session_factory() as session:
        stored = session.get(ContextPage, UUID(created["id"]))
        assert str(stored.current_published_version_id) == created["version_id"]


def test_pages_api_returns_401_404_and_409(page_service):
    client = make_client(page_service, authenticated=False)

    unauthorized = client.get(pages_url(page_service))
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error_code"] == "unauthorized"
    assert unauthorized.json()["envelope"]["result_status"] == "failed"
    assert unauthorized.json()["envelope"]["error_code"] == "unauthorized"
    assert (
        unauthorized.json()["envelope"]["request_id"]
        == (unauthorized.json()["request_id"])
    )
    authenticate_test_client_in_workspace(client, page_service.session_factory)

    missing = client.get(
        f"{pages_url(page_service)}/00000000-0000-0000-0000-000000000001",
    )
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "not_found"

    created = _create_draft(client, pages_url(page_service), "Hello", "# Hello")
    page_url = f"{pages_url(page_service)}/{created['id']}"
    edit = {
        "title": "Hello v2",
        "body_md": "# Hello v2",
        "base_version_id": created["version_id"],
        "base_content_hash": created["content_hash"],
    }
    assert client.patch(page_url, json=edit).status_code == 422
    edit["expected_editing_revision"] = created["editing_revision"]
    saved = client.patch(page_url, json=edit)
    assert saved.status_code == 200, saved.text
    current = saved.json()["data"]
    stale = client.patch(page_url, json={**edit, "body_md": "# Stale"})
    assert stale.status_code == 409, stale.text
    assert stale.json()["error_code"] == "editing_revision_conflict"
    assert stale.json()["envelope"]["result_status"] == "conflict"
    assert stale.json()["server_version_id"] == current["version_id"]
    assert stale.json()["server_editing_revision"] == current["editing_revision"]

    discarded = client.post(
        f"{page_url}/discard-edit",
        json={"version_id": current["version_id"], "idempotency_key": str(uuid4())},
    )
    assert discarded.status_code == 204, discarded.text
    edit.pop("expected_editing_revision")
    closed = client.patch(page_url, json=edit)
    assert closed.status_code == 409, closed.text
    assert closed.json()["error_code"] == "context_draft_closed"
    assert closed.json()["closed_reason"] == "discarded"


def _retitle_draft(client, page_url, created, key, title, body):
    return client.post(
        f"{page_url}/autosave",
        json={
            "version_id": created["version_id"],
            "idempotency_key": key,
            "title": title,
            "body_md": body,
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
            "expected_editing_revision": created["editing_revision"],
        },
    ).json()["data"]


def test_autosave_updates_title_on_never_published_page(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(client, url, "Original title", "# Draft body")
    page_url = f"{url}/{created['id']}"
    autosaved = _retitle_draft(
        client, page_url, created, "t-47", "Retitled draft", "# Draft body v2"
    )
    assert autosaved["title"] == "Retitled draft"

    reread = client.get(page_url).json()["data"]
    assert reread["title"] == "Retitled draft"

    by_slug = client.get(f"{url}/by-slug/{created['slug']}").json()["data"]
    assert by_slug["title"] == "Retitled draft"


def test_autosave_title_change_on_published_page_stays_staged_not_published(
    page_service,
):
    client = make_client(page_service)
    created = create_published_page(
        client,
        page_service,
        title="Published title",
        body_md="# Published body",
    )
    published_version_id = created["version_id"]
    page_url = f"{pages_url(page_service)}/{created['id']}"
    created = client.post(
        f"{page_url}/begin-edit",
        json={"from": published_version_id, "idempotency_key": "t-48-begin"},
    ).json()["data"]

    autosaved = _retitle_draft(
        client, page_url, created, "t-48", "Staged title", "# Staged body"
    )
    assert autosaved["title"] == "Staged title"

    default_read = client.get(page_url).json()["data"]
    assert default_read["title"] == "Published title"
    draft_read = client.get(
        page_url,
        params={"version_id": autosaved["version_id"]},
    ).json()["data"]
    assert draft_read["title"] == "Staged title"

    published_read = client.get(
        page_url, params={"version_id": published_version_id}
    ).json()["data"]
    assert published_read["title"] == "Published title"


def _patch_draft(client, url, created, body_md, **metadata):
    updated = client.patch(
        f"{url}/{created['id']}",
        json={
            "title": created["title"],
            "body_md": body_md,
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
            "expected_editing_revision": created["editing_revision"],
            **metadata,
        },
    )
    assert updated.status_code == 200
    return updated.json()["data"]


def test_pages_api_metadata_only_update_writes_frontmatter_version(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(client, url, "Metadata only", "# Metadata only")
    data = _patch_draft(
        client,
        url,
        created,
        created["body_md"],
        page_type="decision",
        tags=["policy", "release"],
    )
    assert data["version_id"] == created["version_id"]
    assert data["editing_revision"] == created["editing_revision"] + 1
    assert data["parent_version_id"] is None
    assert data["content_hash"] != created["content_hash"]
    assert data["page_type"] == "decision"
    assert data["tags"] == ["policy", "release"]
    assert "type: decision" in data["body_md"]
    assert "tags:\n  - policy\n  - release" in data["body_md"]


def test_pages_api_update_without_metadata_syncs_existing_non_default_frontmatter(
    page_service,
):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(
        client,
        url,
        "Fallback metadata",
        "# Fallback metadata",
        page_type="decision",
        tags=["release"],
    )
    data = _patch_draft(client, url, created, "# Rewritten without frontmatter")
    assert data["page_type"] == "decision"
    assert data["tags"] == ["release"]
    assert "type: decision" in data["body_md"]
    assert "tags:\n  - release" in data["body_md"]
    assert "# Rewritten without frontmatter" in data["body_md"]


def test_read_page_with_cross_page_version_id_returns_404(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    page_a = _create_draft(client, url, "Page A", "# A")
    page_b = _create_draft(client, url, "Page B", "# B")
    response = client.get(f"{url}/{page_a['id']}?version_id={page_b['version_id']}")

    assert response.status_code == 404
    assert response.json()["error_code"] == "not_found"


def test_pages_api_lists_wikilink_backlinks(page_service):
    client = make_client(page_service)
    target = create_published_page(
        client,
        page_service,
        title="Target Page",
        body_md="# Target Page",
        slug="target-page",
    )
    source = create_published_page(
        client,
        page_service,
        title="Source Page",
        body_md=(
            "# Source\n\n"
            "This mentions [[target-page|Target Page]] and again "
            "[[target-page#section]]. It also uses a title heading link "
            "[[Target Page#Decision Log]]. A local heading [[#Local]] "
            "does not create a page backlink."
        ),
        page_type="concept",
        tags=["links"],
        slug="source-page",
    )
    create_published_page(
        client,
        page_service,
        title="Unrelated Page",
        body_md="# Unrelated\n\n[[other-page]]",
    )

    response = client.get(f"{pages_url(page_service)}/{target['id']}/backlinks")

    assert response.status_code == 200
    data = response.json()["data"]
    assert [item["slug"] for item in data] == ["source-page"]
    assert data[0]["id"] == source["id"]
    assert data[0]["title"] == "Source Page"
    assert data[0]["occurrence_count"] == 3
    assert "[[target-page|Target Page]]" in data[0]["snippet"]
    assert "type:" not in data[0]["snippet"]


def _backlink_actor(workspace_id, role):
    return ActorContext(
        actor_kind="human",
        actor_id=role,
        workspace_role=role,
        role=role,
        workspace_id=workspace_id,
    )


def test_backlinks_hide_draft_only_source_from_viewers(page_service):
    from backend.schemas.context_write import WriteDraftRequest
    from backend.services.context.write_service import ContextWriteService

    with page_service.session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        workspace_id = workspace.id
        target = ContextPage(
            workspace_id=workspace_id,
            slug="draft-backlink-target",
            title="Draft Backlink Target",
            page_type="overview",
        )
        session.add(target)
        session.flush()
        draft = ContextWriteService().write_draft(
            session=session,
            workspace_id=workspace_id,
            request=WriteDraftRequest(
                title="Draft Backlink Source",
                page_type="overview",
                body_markdown=(
                    "# Draft Backlink Source\n\n"
                    "Unpublished sensitive note near [[draft-backlink-target]]."
                ),
                reason="create draft-only backlink source",
            ),
            actor_kind="human",
            actor_id="00000000-0000-0000-0000-000000000010",
            actor_role="owner",
        )
        target_id = target.id

    viewer = _backlink_actor(workspace_id, "viewer")
    editor = _backlink_actor(workspace_id, "editor")

    assert page_service.list_backlinks(page_id=target_id, actor=viewer) == []
    editor_backlinks = page_service.list_backlinks(page_id=target_id, actor=editor)

    assert [item.slug for item in editor_backlinks] == ["draft-backlink-source"]
    assert editor_backlinks[0].id == draft.page_id
    assert "Unpublished sensitive note" in (editor_backlinks[0].snippet or "")


def test_backlinks_use_published_projection_for_draft_actor(page_service):
    actor = dict(
        actor_kind="human", actor_id="tester", actor_provenance="browser_session"
    )
    target = page_service.write_page(
        workspace_slug="default",
        slug="link-target",
        title="Target",
        body_md="# Target",
        **actor,
    )
    source = page_service.write_page(
        workspace_slug="default",
        slug="link-source",
        title="Source",
        body_md="# Published body",
        **actor,
    )
    page_service.update_page(
        page_id=source.id,
        title="Source",
        body_md="Draft [[link-target]].",
        base_version_id=source.version_id,
        base_content_hash=source.content_hash,
        **actor,
    )
    editor = _backlink_actor(source.workspace_id, "editor")
    assert page_service.list_backlinks(page_id=target.id, actor=editor) == []


def test_pages_api_diffs_published_versions(page_service):
    client = make_client(page_service)
    created = create_published_page(
        client,
        page_service,
        title="History Page",
        body_md="# History\n\nOriginal line",
        page_type="concept",
        tags=["history"],
    )
    updated = save_then_publish(
        client.patch,
        f"{pages_url(page_service)}/{created['id']}",
        json={
            "title": "History Page",
            "body_md": "# History\n\nUpdated line\n\nNew line",
            "page_type": "concept",
            "tags": ["history"],
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
        },
    ).json()["data"]

    diff_response = client.get(
        f"{pages_url(page_service)}/{created['id']}/diff",
        params={
            "from_version_id": created["version_id"],
            "to_version_id": updated["version_id"],
        },
    )

    assert diff_response.status_code == 200
    diff = diff_response.json()["data"]
    assert diff["from_version_no"] == 1
    assert diff["to_version_no"] == 2
    assert diff["additions"] == 3
    assert diff["deletions"] == 1
    assert "-Original line" in diff["lines"]
    assert "+Updated line" in diff["lines"]


def test_pages_api_diffs_first_version_against_explicit_empty_baseline(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(
        client, url, "First version", "# First version\n\nEvery line is new."
    )
    response = client.get(
        f"{url}/{created['id']}/diff",
        params={"baseline": "empty", "to_version_id": created["version_id"]},
    )
    assert response.status_code == 200
    diff = response.json()["data"]
    assert diff["baseline"] == "empty"
    assert diff["from_version_id"] is None
    assert diff["from_version_no"] == 0
    assert diff["to_version_no"] == 1
    assert diff["deletions"] == 0
    # The header is part of the document: four lines, then the body.
    assert diff["additions"] == 7
    assert "+# First version" in diff["lines"]
    assert "+Every line is new." in diff["lines"]
    assert {"title", "page_type"} <= set(diff["metadata_changes"])


def test_pages_api_version_cursor_is_stable_newest_first(page_service):
    client = make_client(page_service)
    current = create_published_page(
        client, page_service, title="Cursor history", body_md="# Cursor history\n\nv1"
    )
    for _ in range(2):
        current = _publish_copy(client, page_service, current)

    versions_url = f"{pages_url(page_service)}/{current['id']}/versions"
    first = client.get(versions_url, params={"limit": 2}).json()
    assert [(row["version_no"], row["is_current"]) for row in first["data"]] == [
        (3, True),
        (2, False),
    ]
    assert first["next_cursor"]

    current = _publish_copy(client, page_service, current)
    second = client.get(
        versions_url, params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()
    assert [row["version_no"] for row in second["data"]] == [1]
    assert second["next_cursor"] is None

    # The History route opts into save-time order even when the version
    # numbers returned by the /versions endpoint follow a different order.
    with page_service.session_factory.begin() as session:
        older = session.get(ContextPageVersion, UUID(second["data"][0]["version_id"]))
        newest = session.get(ContextPageVersion, UUID(current["version_id"]))
        older.last_saved_at = newest.last_saved_at + timedelta(seconds=1)

    history_url = f"/api/v1/workspaces/{default_workspace_id(page_service)}/changesets"
    params = {"target_type": "context_page", "target_id": current["id"], "limit": 2}
    history_first = client.get(history_url, params=params).json()["data"]
    history_second = client.get(
        history_url, params={**params, "cursor": history_first["next_cursor"]}
    ).json()["data"]
    assert [row["version_no"] for row in history_first["versions"]] == [1, 4]
    assert [row["version_no"] for row in history_second["versions"]] == [3, 2]
    top, next_row = history_first["versions"]
    assert datetime.fromisoformat(top["last_saved_at"]) > datetime.fromisoformat(
        next_row["last_saved_at"]
    )


def test_pages_api_signals_metadata_only_diff(page_service):
    client = make_client(page_service)
    created = create_published_page(
        client, page_service, title="Old title", body_md="# Shared body", tags=["old"]
    )
    page_url = f"{pages_url(page_service)}/{created['id']}"
    body = edit_header(created["body_md"], {"title": "New title", "tags": ["new"]})
    draft = _browser_save(client, page_url, created, "metadata-diff", body).json()[
        "data"
    ]

    response = client.get(
        f"{page_url}/diff",
        params={
            "from_version_id": created["version_id"],
            "to_version_id": draft["version_id"],
        },
    )

    assert response.status_code == 200
    diff = response.json()["data"]
    assert "+title: New title" in diff["lines"]
    assert not any(
        "Shared body" in line[1:] for line in diff["lines"] if line[0] in "+-"
    )
    assert diff["metadata_changes"] == ["title", "tags"]


def test_pages_api_backfills_missing_actor_display_names(page_service):
    client = make_client(page_service)
    created = create_published_page(
        client, page_service, title="Actor History", body_md="# Original"
    )
    _publish_copy(client, page_service, created)

    # Merge publication can create a version without a stored display name.
    with page_service.session_factory.begin() as session:
        version = session.get(ContextPageVersion, UUID(created["version_id"]))
        version.actor_display_name = None

    versions_response = client.get(
        f"{pages_url(page_service)}/{created['id']}/versions"
    )
    assert versions_response.status_code == 200
    versions = versions_response.json()["data"]
    assert [entry["actor_display_name"] for entry in versions] == ["test", "test"]


def test_pages_api_restores_historical_version_and_repairs_its_draft_copy(page_service):
    client = make_client(page_service)
    created = create_published_page(
        client,
        page_service,
        title="Restore Page",
        body_md="# Restore Page\n\nOriginal line\n\n[[restore-target]]",
        page_type="decision",
        tags=["restore"],
    )
    updated = save_then_publish(
        client.patch,
        f"{pages_url(page_service)}/{created['id']}",
        json={
            "title": "Restore Page v2",
            "body_md": "# Restore Page v2\n\nUpdated line",
            "page_type": "guide",
            "tags": ["current"],
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
        },
    ).json()["data"]

    # Extend this restore traversal with legacy map drift: the historical
    # source stays untouched, and the first authored save repairs its copy.
    with page_service.session_factory.begin() as session:
        historical = session.get(ContextPageVersion, UUID(created["version_id"]))
        stale_map = deepcopy(historical.block_map)
        stale_map[-1]["hash"] = "0" * 64
        historical.block_map = stale_map
        historical_oid = historical.commit_oid

    response = client.post(
        f"{pages_url(page_service)}/{created['id']}/restore",
        json={"version_id": created["version_id"]},
    )

    assert response.status_code == 200
    restored = response.json()["data"]
    assert restored["version_id"] not in {created["version_id"], updated["version_id"]}
    assert restored["current_version_id"] == restored["version_id"]
    assert restored["parent_version_id"] == updated["version_id"]
    assert restored["title"] == "Restore Page"
    assert restored["body_md"] == created["body_md"]
    assert restored["content_hash"] == created["content_hash"]
    assert restored["page_type"] == "decision"
    assert restored["tags"] == ["restore"]
    assert restored["block_map_stale"] is True

    page_url = f"{pages_url(page_service)}/{created['id']}"
    read_response = client.get(
        page_url,
        params={"version_id": restored["version_id"]},
    )
    assert read_response.json()["data"]["block_map_stale"] is True

    with page_service.session_factory() as session:
        operation = session.scalar(
            select(ChangeOperation).where(
                ChangeOperation.diff_summary == "page.restore_version"
            )
        )
        page = session.get(ContextPage, UUID(created["id"]))
        links = session.scalars(
            select(PageLink).where(PageLink.source_page_id == UUID(created["id"]))
        ).all()
    assert operation is not None
    assert operation.target_id == UUID(created["id"])
    assert operation.diff_ref == f"context_page_version:{restored['version_id']}"
    assert page.current_published_version_id == UUID(restored["version_id"])
    assert page.latest_draft_version_id is None
    assert page.title == "Restore Page"
    assert page.page_type == "decision"
    assert page.tags == ["restore"]
    assert len(links) == 1
    assert links[0].source_version_id == UUID(restored["version_id"])
    assert links[0].target_slug == "restore-target"

    begun = client.post(
        f"{page_url}/begin-edit",
        json={
            "from": restored["version_id"],
            "idempotency_key": "repair-restore-begin",
        },
    )
    assert begun.status_code == 200, begun.text
    restored = begun.json()["data"]
    saved_response = _browser_save(
        client,
        page_url,
        restored,
        "repair-restored-map",
        restored["body_md"] + "\n\nEdited after restore.",
    )
    assert saved_response.status_code == 200, saved_response.text
    saved = saved_response.json()["data"]
    assert saved["body_md"] == restored["body_md"] + "\n\nEdited after restore."
    assert saved["block_map_stale"] is False
    with page_service.session_factory() as session:
        repaired = session.get(ContextPageVersion, UUID(saved["version_id"]))
        historical = session.get(ContextPageVersion, UUID(created["version_id"]))
        assert repaired.block_map[0]["id"] == stale_map[0]["id"]
        assert repaired.block_map[-2]["id"] != stale_map[-1]["id"]
        assert historical.block_map == stale_map
        assert historical.commit_oid == historical_oid


def test_pages_api_rejects_oversized_version_diff(page_service):
    client = make_client(page_service)
    body_a = "# Large Diff\n\n" + ("a" * 100_001)
    body_b = "# Large Diff\n\n" + ("b" * 100_001)
    created = _create_draft(client, pages_url(page_service), "Large Diff Page", body_a)
    updated = save_then_publish(
        client.patch,
        f"{pages_url(page_service)}/{created['id']}",
        json={
            "title": "Large Diff Page",
            "body_md": body_b,
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
            "expected_editing_revision": created["editing_revision"],
        },
    ).json()["data"]

    response = client.get(
        f"{pages_url(page_service)}/{created['id']}/diff",
        params={
            "from_version_id": created["version_id"],
            "to_version_id": updated["version_id"],
        },
    )

    assert response.status_code == 422
    assert response.json()["error_code"] == "page_diff_too_large"


def _post_comment(client, url, version_id, note, text, offset, before="", after=""):
    return client.post(
        url,
        json={
            "note": note,
            "anchor": {
                "anchor_text": text,
                "context_before": before,
                "context_after": after,
                "version_id": version_id,
                "char_offset_hint": offset,
            },
        },
    )


def test_pages_api_creates_and_lists_inline_comments(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(
        client, url, "Comment Page", "# Comment Page\n\nNeeds a source."
    )
    comments = f"{url}/{created['id']}/comments"
    response = _post_comment(
        client,
        comments,
        created["version_id"],
        "Please cite this claim.",
        "Needs a source.",
        16,
        "# Comment Page\n\n",
    )

    assert response.status_code == 201
    comment = response.json()["data"]
    assert comment["page_id"] == created["id"]
    assert comment["status"] == "approved"
    assert comment["note"] == "Please cite this claim."
    assert comment["anchor"]["anchor_text"] == "Needs a source."
    assert comment["anchor"]["version_id"] == created["version_id"]
    assert comment["resolved"] == {
        "char_offset": 16,
        "end_offset": 31,
        "status": "exact",
        "resolved_text": "Needs a source.",
    }
    assert comment["review_item_id"] == comment["id"]

    listed = client.get(comments)
    assert listed.status_code == 200
    assert listed.json()["data"][0] == comment

    with page_service.session_factory() as session:
        review = session.get(ReviewItem, UUID(comment["review_item_id"]))
        operation = session.get(ChangeOperation, UUID(comment["change_operation_id"]))
    assert review.review_type == "page_inline_comment"
    assert review.status == "approved"
    assert operation.operation == "inline_comment"
    assert operation.target_id == UUID(created["id"])


def test_pages_api_caps_inline_comment_list_by_limit(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(
        client, url, "Comment Limit Page", "Intro\n\nFirst claim.\n\nSecond claim."
    )
    comments = f"{url}/{created['id']}/comments"
    for note, anchor_text, offset in [
        ("First note", "First claim.", 7),
        ("Second note", "Second claim.", 21),
    ]:
        response = _post_comment(
            client, comments, created["version_id"], note, anchor_text, offset
        )
        assert response.status_code == 201

    limited = client.get(f"{comments}?limit=1")
    assert limited.status_code == 200
    assert len(limited.json()["data"]) == 1


def test_pages_api_refreshes_stale_inline_comment_resolution(page_service):
    client = make_client(page_service)
    url = pages_url(page_service)
    created = _create_draft(
        client, url, "Cached Stale Comment Page", "Intro\n\nNeeds a source.\n\nOutro"
    )
    page_url = f"{url}/{created['id']}"
    comments = f"{page_url}/comments"
    _post_comment(
        client,
        comments,
        created["version_id"],
        "Please cite this claim.",
        "Needs a source.",
        7,
        "Intro\n\n",
        "\n\nOutro",
    )
    updated = save_then_publish(
        client.patch,
        page_url,
        json={
            "title": "Cached Stale Comment Page",
            "body_md": "Intro\n\nNeeds one source.\n\nOutro",
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
            "expected_editing_revision": created["editing_revision"],
        },
    ).json()["data"]

    resolved = client.get(comments).json()["data"][0]["resolved"]
    assert resolved == {
        "char_offset": 7,
        "end_offset": 24,
        "status": "fuzzy",
        "resolved_text": "Needs one source.",
    }

    # A body change invalidates the cached resolution.
    save_then_publish(
        client.patch,
        page_url,
        json={
            "title": "Cached Stale Comment Page",
            "body_md": "Intro\n\nNeeds one source!\n\nOutro",
            "base_version_id": updated["version_id"],
            "base_content_hash": updated["content_hash"],
        },
    )
    refreshed = client.get(comments).json()["data"][0]["resolved"]
    assert refreshed["resolved_text"] == "Needs one source"


def test_post_pages_with_invalid_title_returns_validation_envelope(page_service):
    client = make_client(page_service)

    response = client.post(pages_url(page_service), json={"title": ""})

    body = response.json()
    assert response.status_code == 422
    assert body["error_code"] == "validation_failed"
    assert body["envelope"]["schema_version"] == "llmwiki.rest.v1"
    assert body["envelope"]["result_status"] == "failed"
    assert body["envelope"]["error_code"] == "validation_failed"
    assert body["request_id"]
    assert "detail" not in body


def _issue_pat(client: TestClient, scopes: list[str], *, keep_session=False) -> str:
    workspace_id = client.get("/api/v1/workspaces").json()["data"][
        "current_workspace_id"
    ]
    issued = client.post(
        "/api/v1/auth/tokens",
        json={
            "workspace_grants": [{"workspace_id": workspace_id}],
            "name": f"scope-{','.join(scopes)}",
            "scopes": scopes,
        },
    )
    assert issued.status_code in {200, 201}, issued.text
    token = issued.json()["data"]["plain_token"]
    if not keep_session:
        client.cookies.clear()
    return token


def test_rest_read_only_pat_passes_read_routes_and_is_denied_writes(page_service):
    client = make_client(page_service)
    created = _create_draft(client, pages_url(page_service), "Scope Read", "# original")
    token = _issue_pat(client, ["mcp:read"])
    authorization = {"Authorization": f"Bearer {token}"}

    listed = client.get(pages_url(page_service), headers=authorization)
    assert listed.status_code == 200
    # The detail route is registered for `read`: it passes scope, then 404s.
    missing = client.get(
        f"{pages_url(page_service)}/00000000-0000-0000-0000-000000000999",
        headers=authorization,
    )
    assert missing.status_code == 404

    update = client.patch(
        f"{pages_url(page_service)}/{created['id']}",
        headers=authorization,
        json={
            "title": "Patched",
            "body_md": "# patched",
            "base_version_id": created["version_id"],
            "base_content_hash": created["content_hash"],
        },
    )
    assert update.status_code == 403
    assert update.json()["error_code"] == "scope_denied"


def test_rest_prioritizes_bearer_scope_when_session_cookie_is_present(page_service):
    """Explicit bearer credentials must not fall back to session auth."""
    client = make_client(page_service)
    token = _issue_pat(client, ["mcp:read"], keep_session=True)

    response = client.post(
        pages_url(page_service),
        headers={"Authorization": f"Bearer {token}"},
        json={"title": "Should fail", "body_md": "# nope"},
    )

    assert response.status_code == 403
    assert response.json()["error_code"] == "scope_denied"


def test_publish_binds_the_shown_review_and_diffs_the_publish_result(page_service):
    client = make_client(page_service)
    base = "# Steps\n\nalpha\n\nbeta\n"
    page = create_published_page(client, page_service, title="Steps", body_md=base)
    source = create_published_page(
        client, page_service, title="Step source", body_md="# Step source"
    )
    workspace_id = default_workspace_id(page_service)
    missing = f"@cite{{/p/{workspace_id}/{uuid4()}}}"
    available = f"@cite{{/p/{workspace_id}/{source['id']}}}"
    deleted_id = uuid4()
    deleted = f"@cite{{/workspaces/{workspace_id}/library/items/{deleted_id}}}"
    edited_line = f"alpha A {missing} {available} {deleted}"
    page_url = f"{pages_url(page_service)}/{page['id']}"
    head = _publish_copy(client, page_service, page)
    drafts = []
    for key, basis, old_text, new_text in (
        ("a", page, "alpha", edited_line),
        ("b", head, "beta", "beta B"),
    ):
        begun = client.post(
            f"{page_url}/begin-edit",
            json={
                "idempotency_key": f"begin-{key}",
                "from": basis["version_id"],
            },
        ).json()["data"]
        body = begun["body_md"].replace(old_text, new_text)
        saved = _browser_save(client, page_url, begun, f"save-{key}", body)
        assert saved.status_code == 200, saved.text
        drafts.append(saved.json()["data"])
    draft_a, draft_b = drafts
    # This inline-only deletion snapshot belongs to A, not the new merge
    # version that will be allocated at publication.
    with page_service.session_factory.begin() as session:
        session.add(
            LibraryItemTombstone(
                workspace_id=UUID(workspace_id),
                library_item_id=deleted_id,
                uri="upload://deleted-step-source",
                title="Deleted step source",
                citations=[
                    {
                        "citation_type": "document_reference",
                        "target_id": draft_a["version_id"],
                        "registration_origin": "inline",
                        "metadata_present": False,
                    }
                ],
            )
        )
    draft_a = client.get(page_url, params={"version_id": draft_a["version_id"]}).json()[
        "data"
    ]

    def publish(draft, **expected):
        return _publish_created_version(
            client, page_service, draft, idempotency_key=str(uuid4()), **expected
        )

    published_b = publish(draft_b, expected_review_item_id=None)
    assert published_b.status_code == 200, published_b.text

    def preview(**options):
        response = client.post(
            f"{page_url}/merge-preview",
            json={"version_id": draft_a["version_id"], **options},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    publication = preview()
    bring_in = preview(commit_version_id=draft_b["version_id"], purpose="bring_in")
    assert publication["result"]["result_hash"] == bring_in["result"]["result_hash"]
    assert [(ref["number"], ref["state"]) for ref in bring_in["result_references"]] == [
        (1, "unavailable"),
        (2, "available"),
        (3, "deleted"),
    ]
    bibliography = publication["result_references"]
    assert [(ref["number"], ref["target_id"]) for ref in bibliography] == [
        (1, source["id"]),
        (2, None),
    ]
    assert bibliography[1]["title"] == "Deleted step source"
    assert bibliography[1]["state"] == "deleted"
    diff = client.get(
        f"{page_url}/diff",
        params={"to_version_id": draft_a["version_id"], "baseline": "publish_result"},
    )
    assert diff.status_code == 200, diff.text
    shown = diff.json()["data"]
    assert shown["merge_kind"] == "automatic_merge"
    assert shown["from_version_id"] == draft_b["version_id"]
    assert shown["published_version_id"] == draft_b["version_id"]
    # The draft is older than the published version it is compared against.
    assert shown["to_version_no"] < shown["from_version_no"]
    assert shown["references_after"] == bibliography
    changed = [
        line
        for line in shown["lines"]
        if line[:1] in "+-" and line[:3] not in {"+++", "---"}
    ]
    assert changed == ["-alpha", f"+{edited_line}"]

    submitted = client.post(
        f"{page_url}/submit-for-review",
        json={
            "idempotency_key": "submit-a",
            "version_id": draft_a["version_id"],
            "expected_editing_revision": draft_a["editing_revision"],
        },
    )
    assert submitted.status_code == 200, submitted.text
    review_id = submitted.json()["data"]["review_item_id"]
    # The screen showed no review (an explicit null), but one is open now.
    refused = publish(draft_a, expected_review_item_id=None)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error_code"] == "context_review_changed"
    approved = publish(draft_a, expected_review_item_id=review_id)
    assert approved.status_code == 200, approved.text
    live = client.get(page_url).json()["data"]
    assert [{**ref, "metadata_id": None} for ref in live["references"]] == bibliography
    assert missing in live["body_md"]
    with page_service.session_factory() as session:
        assert session.get(ReviewItem, UUID(review_id)).status == "approved"
        body = context_page_repo.get_page_by_id(session, UUID(page["id"]))
        published = session.get(ContextPageVersion, body.current_published_version_id)
    assert published.id not in {
        UUID(draft_a["version_id"]),
        UUID(draft_b["version_id"]),
    }

    history = client.get(
        f"/api/v1/workspaces/{workspace_id}/changesets",
        params={"target_type": "context_page", "target_id": page["id"]},
    ).json()["data"]["versions"]
    reasons = {
        entry["version_id"]: entry.get("closed_reason")
        for entry in history
        if entry["history_status"] == "closed"
    }
    # A was published by a merge: History says why it ended.
    assert reasons == {draft_a["version_id"]: "merged"}
