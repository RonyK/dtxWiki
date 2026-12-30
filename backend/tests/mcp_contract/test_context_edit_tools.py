"""The existing Context tools share the browser mutable-draft workflow."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.app.settings import get_settings
from backend.mcp.router import dispatch
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.mcp_trace import MCPWriteIdempotency
from backend.models.review import ReviewItem
from backend.scripts.seed_dev import seed_default_workspace


@pytest.fixture
def actor(mcp_default_actor):
    return mcp_default_actor(
        actor_id="edit-tools-actor-a", scopes=("draft-write", "read")
    )


@pytest.fixture
def other_actor(mcp_default_actor):
    return mcp_default_actor(actor_id="edit-tools-actor-b", scopes=("draft-write",))


@pytest.fixture
def read_only_actor(mcp_default_actor):
    return mcp_default_actor(
        actor_id="edit-tools-read-only", scopes=("guide", "search", "read")
    )


def _stored(page_service, version_id) -> ContextPageVersion:
    with page_service.session_factory() as session:
        version = session.get(ContextPageVersion, version_id)
        assert version is not None
        session.expunge(version)
        return version


def _create_page(page_service, actor, **overrides):
    payload = {
        "workspace_id": str(actor.workspace_id),
        "title": "P8.6 Edit Tools Page",
        "body_md": "# Hello\n\nInitial body.",
        "idempotency_key": str(uuid4()),
    }
    payload.update(overrides)
    response = dispatch(
        "create_context_page", payload, actor=actor, page_service=page_service
    )
    assert response.envelope.result_status == "succeeded", response.envelope
    return response.data


def test_create_context_page_creates_shared_draft(page_service, actor, monkeypatch):
    monkeypatch.setattr(get_settings(), "public_base_url", "https://wiki.example.test/")
    workspace_id = actor.workspace_id
    data = _create_page(page_service, actor, title="Deploy [Ops]")
    assert data.version_status == "draft"
    assert data.editing_revision == 1
    path = f"/p/{workspace_id}/{data.id}"
    assert data.stable_url == f"https://wiki.example.test{path}"
    assert data.link_markdown == rf"[Deploy \[Ops\]]({path})"


def test_read_only_actor_cannot_create_context_page(page_service, read_only_actor):
    workspace_id = read_only_actor.workspace_id
    response = dispatch(
        "create_context_page",
        {
            "workspace_id": str(workspace_id),
            "title": "Denied",
            "idempotency_key": "denied-create",
        },
        actor=read_only_actor,
        page_service=page_service,
    )
    assert response.envelope.result_status == "rejected_by_policy"
    assert response.envelope.error_code == "scope_denied"
    assert not hasattr(response, "data")


def test_begin_context_edit_idempotently_resumes_session_by_stable_url(
    page_service, actor, monkeypatch
):
    monkeypatch.setattr(get_settings(), "public_base_url", None)
    workspace_id = actor.workspace_id
    created = _create_page(page_service, actor)

    response = dispatch(
        "begin_context_edit",
        {
            "workspace_id": str(workspace_id),
            "page_id": f"/p/{workspace_id}/{created.id}",
            "idempotency_key": "begin-resume-1",
            "from": str(created.version_id),
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "succeeded", response.envelope
    assert response.data.version_id == created.version_id
    assert response.data.version_status == "draft"
    assert response.data.stable_url is None
    assert response.data.link_markdown == created.link_markdown


def test_submit_context_edit_cannot_publish_another_workspace(page_service, actor):
    # Independent security path: an A-only PAT can name B's raw UUIDs even
    # when the router has authorized A. Real SQL and Git storage are needed
    # to prove completion leaves B's draft, published ref, and reviews alone.
    workspace_id = actor.workspace_id
    assert actor.token_workspace_ids == (workspace_id,)
    with page_service.session_factory.begin() as session:
        other = seed_default_workspace(session, slug="submit-other", title="Other")
        other_id = other.id
        other.review_policy = {
            **other.review_policy,
            "review_required": {
                **other.review_policy["review_required"],
                "always_for_ai_authored": False,
            },
        }
    draft = page_service.create_page_first(
        workspace_slug="submit-other",
        title="Other workspace draft",
        body_md="# Other workspace\n\nThis draft must stay unpublished.",
        actor_kind="human",
        actor_id="other-author",
        actor_provenance="browser_session",
    )

    def other_state():
        with page_service.session_factory() as session:
            page = session.get(ContextPage, draft.id)
            version = session.get(ContextPageVersion, draft.version_id)
            store = session.info["context_snapshot_store"]
            return (
                page.current_version_id,
                page.current_published_version_id,
                version.version_status,
                version.editing_revision,
                version.body_md,
                version.commit_oid,
                store.list_heads(other_id),
                tuple(
                    session.execute(
                        select(ReviewItem.id, ReviewItem.status)
                        .where(ReviewItem.workspace_id == other_id)
                        .order_by(ReviewItem.id)
                    )
                ),
            )

    before = other_state()
    named = {
        "workspace_id": str(workspace_id),
        "page_id": str(draft.id),
        "version_id": str(draft.version_id),
        "expected_editing_revision": draft.editing_revision,
        "idempotency_key": "submit-foreign-workspace",
    }
    response = dispatch(
        "submit_context_edit_for_review",
        named,
        actor=actor,
        page_service=page_service,
    )
    # Patching took the same unchecked path and rewrote B's draft.
    patched = dispatch(
        "patch_context_edit",
        {
            **named,
            "operations": [
                {
                    "op": "replace_text",
                    "old_text": "This draft must stay unpublished.",
                    "new_text": "Written from another workspace.",
                }
            ],
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.error_code == "not_found", response.envelope
    assert patched.envelope.error_code == "not_found", patched.envelope
    assert other_state() == before
    with page_service.session_factory() as session:
        assert (
            session.scalar(
                select(MCPWriteIdempotency.id).where(
                    MCPWriteIdempotency.workspace_id == workspace_id,
                    MCPWriteIdempotency.idempotency_key == "submit-foreign-workspace",
                )
            )
            is None
        )


def test_cite_changes_references_on_private_edit_and_replays(page_service, actor):
    workspace_id = actor.workspace_id
    target = _create_page(page_service, actor, title="Cite target")
    created = _create_page(page_service, actor)
    payload = {
        "workspace_id": str(workspace_id),
        "page_id": str(created.id),
        "version_id": str(created.version_id),
        "expected_editing_revision": created.editing_revision,
        "idempotency_key": "mcp-cite-happy-1",
        "add": [{"target_kind": "context_page", "target_id": str(target.id)}],
    }

    cited = dispatch("cite", payload, actor=actor, page_service=page_service)
    replayed = dispatch("cite", payload, actor=actor, page_service=page_service)

    assert cited.envelope.result_status == "succeeded", cited.envelope
    assert cited.data.publication_state == "draft"
    assert cited.data.editing_revision == created.editing_revision + 1
    assert [ref.target_id for ref in cited.data.added] == [target.id]
    assert replayed.envelope.result_status == "succeeded", replayed.envelope
    assert replayed.data.replayed is True
    assert replayed.data.editing_revision == cited.data.editing_revision
    assert _stored(page_service, created.version_id).version_status == "draft"


def test_update_context_edit_rejects_stale_revision_then_submits(page_service, actor):
    workspace_id = actor.workspace_id
    created = _create_page(page_service, actor)

    request_body = {
        "workspace_id": str(workspace_id),
        "page_id": str(created.id),
        "title": created.title,
        "body_md": "# Hello\n\nFirst update.",
        "version_id": str(created.version_id),
        "expected_editing_revision": created.editing_revision,
    }
    first = dispatch(
        "update_context_edit",
        {**request_body, "idempotency_key": "update-conflict-a"},
        actor=actor,
        page_service=page_service,
    )
    assert first.envelope.result_status == "succeeded", first.envelope

    stale = dispatch(
        "update_context_edit",
        {**request_body, "idempotency_key": "update-conflict-b"},
        actor=actor,
        page_service=page_service,
    )
    assert stale.envelope.result_status == "conflict"
    assert stale.envelope.error_code == "editing_revision_conflict"
    assert stale.data is None

    submitted = dispatch(
        "submit_context_edit_for_review",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(created.id),
            "version_id": str(first.data.version_id),
            "expected_editing_revision": first.data.editing_revision,
            "idempotency_key": "submit-happy-1",
        },
        actor=actor,
        page_service=page_service,
    )
    assert submitted.envelope.result_status == "succeeded", submitted.envelope
    assert submitted.data.version_status == "draft"
    assert submitted.data.review_item_id is not None


def test_list_my_context_edits_isolates_actors_and_paginates(
    page_service, actor, other_actor
):
    workspace_id = actor.workspace_id
    mine = [_create_page(page_service, actor, title=f"Mine {i}") for i in range(3)]
    theirs = _create_page(page_service, other_actor, title="Theirs")

    first_page = dispatch(
        "list_my_context_edits",
        {"workspace_id": str(workspace_id), "limit": 2},
        actor=actor,
        page_service=page_service,
    )
    assert first_page.envelope.result_status == "succeeded", first_page.envelope
    assert len(first_page.data.items) == 2
    assert first_page.data.next_cursor is not None
    second_page = dispatch(
        "list_my_context_edits",
        {
            "workspace_id": str(workspace_id),
            "limit": 2,
            "cursor": first_page.data.next_cursor,
        },
        actor=actor,
        page_service=page_service,
    )
    assert second_page.envelope.result_status == "succeeded", second_page.envelope
    assert len(second_page.data.items) == 1
    assert second_page.data.next_cursor is None
    items = first_page.data.items + second_page.data.items
    assert {item.page_id for item in items} == {page.id for page in mine}

    other_listing = dispatch(
        "list_my_context_edits",
        {"workspace_id": str(workspace_id)},
        actor=other_actor,
        page_service=page_service,
    )
    [other_item] = other_listing.data.items
    assert other_item.page_id == theirs.id
    assert other_item.version_id == theirs.version_id
    assert other_item.editing_revision == theirs.editing_revision
    assert other_item.content_hash == theirs.content_hash


def test_begin_context_edit_rejects_unknown_page(page_service, actor):
    workspace_id = actor.workspace_id
    response = dispatch(
        "begin_context_edit",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(uuid4()),
            "idempotency_key": "begin-missing-page",
        },
        actor=actor,
        page_service=page_service,
    )
    assert response.envelope.result_status == "failed"
    assert response.envelope.error_code == "not_found"


def test_patch_context_edit_multi_operation_patch(page_service, actor):
    workspace_id = actor.workspace_id
    created = _create_page(
        page_service,
        actor,
        body_md="# Hello\n\nFirst paragraph.\n\nSecond paragraph.",
    )

    before_map = dispatch(
        "read_structure_map",
        {"workspace_id": str(workspace_id), "page_id": str(created.id)},
        actor=actor,
        page_service=page_service,
    )
    first_block = next(b for b in before_map.blocks if b.preview == "First paragraph.")
    second_block = next(
        b for b in before_map.blocks if b.preview == "Second paragraph."
    )

    response = dispatch(
        "patch_context_edit",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(created.id),
            "version_id": str(created.version_id),
            "expected_editing_revision": created.editing_revision,
            "operations": [
                {
                    "op": "replace_block",
                    "block": first_block.id,
                    "expected": first_block.hash,
                    "content": "First, edited.",
                },
                {
                    "op": "replace_block",
                    "block": second_block.id,
                    "expected": second_block.hash,
                    "content": "Second, edited.",
                },
            ],
            "idempotency_key": "patch-multi-1",
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "succeeded", response.envelope
    assert response.data.version_id == created.version_id
    assert response.data.version_status == "draft"
    assert response.data.editing_revision == created.editing_revision + 1
    body = _stored(page_service, created.version_id).body_md
    assert "First, edited." in body
    assert "Second, edited." in body
    assert "First paragraph." not in body
    assert "Second paragraph." not in body


def test_patch_context_edit_replays_same_key_and_rejects_stale_revision(
    page_service, actor
):
    workspace_id = actor.workspace_id
    created = _create_page(page_service, actor)

    request_body = {
        "workspace_id": str(workspace_id),
        "page_id": str(created.id),
        "version_id": str(created.version_id),
        "expected_editing_revision": created.editing_revision,
        "operations": [
            {
                "op": "replace_text",
                "old_text": "Initial body.",
                "new_text": "First edit.",
            }
        ],
        "idempotency_key": "patch-replay-1",
    }

    first = dispatch(
        "patch_context_edit", request_body, actor=actor, page_service=page_service
    )
    assert first.envelope.result_status == "succeeded", first.envelope
    assert first.data.editing_revision == created.editing_revision + 1

    replay = dispatch(
        "patch_context_edit", request_body, actor=actor, page_service=page_service
    )
    assert replay.envelope.result_status == "succeeded", replay.envelope
    assert replay.data.version_id == first.data.version_id
    assert replay.data.editing_revision == first.data.editing_revision
    assert replay.data.content_hash == first.data.content_hash
    assert replay.data.edit_receipt.model_dump() == first.data.edit_receipt.model_dump()

    stale = dispatch(
        "patch_context_edit",
        {
            **request_body,
            "operations": [
                {
                    "op": "replace_text",
                    "old_text": "First edit.",
                    "new_text": "Second edit.",
                }
            ],
            "idempotency_key": "patch-conflict-b",
        },
        actor=actor,
        page_service=page_service,
    )
    assert stale.envelope.result_status == "conflict"
    assert stale.envelope.error_code == "editing_revision_conflict"
    assert stale.data is None
