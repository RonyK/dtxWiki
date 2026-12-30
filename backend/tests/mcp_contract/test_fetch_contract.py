"""MCP fetch identifiers, visibility and response contracts."""

from uuid import uuid4

import pytest

from backend.mcp.router import dispatch
from backend.models.context import ContextPage
from backend.policy.auth import ActorContext
from backend.services.library.service import LibraryService
from backend.services.read.actor_visible_read import (
    actor_can_read_audit_records,
)
from backend.services.read.domain_read import DomainReadService
from backend.services.read_errors import ReadNotFoundError


def _page(page_service, slug, title, body, *, as_draft=False):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=body,
        actor_kind="human",
        actor_id="fetch-contract-author",
        actor_provenance="browser_session",
        as_draft=as_draft,
    )


def test_read_only_search_cannot_turn_audit_pairs_into_a_visibility_grant():
    actor = ActorContext(
        actor_kind="mcp_client",
        actor_id="fetch-contract-mcp-reader",
        scopes=("mcp:read",),
        workspace_role="viewer",
        role="viewer",
        token_kind="oauth_jwt",
    )
    assert actor_can_read_audit_records(actor) is False


def test_fetch_returns_not_found_for_hidden_targets(
    page_service,
    mcp_default_actor,
):
    viewer = mcp_default_actor(scopes=("mcp:read",), role="viewer")
    workspace_id = viewer.workspace_id
    hidden_draft = _page(
        page_service,
        "fetch-hidden-draft",
        "Fetch hidden draft",
        "# Fetch hidden draft\n\nSecret draft.",
        as_draft=True,
    )
    archived_page = _page(
        page_service,
        "fetch-archived-page",
        "Fetch archived page",
        "# Fetch archived page\n\nOld content.",
    )
    with page_service.session_factory.begin() as session:
        session.get(ContextPage, archived_page.id).lifecycle_status = "archived"
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace_id,
            canonical_uri="https://example.test/fetch-restricted",
            title="Fetch restricted item",
            raw_text="# Restricted\n\nSecret source.",
        )
        registration.library_item.trust_level = "restricted"
        restricted_item_id = registration.library_item.id

    hidden_pairs = (
        (hidden_draft.id, "context_page"),
        (archived_page.id, "context_page"),
        (restricted_item_id, "library_item"),
    )
    with page_service.session_factory() as session:
        for entity_id, entity_type in hidden_pairs:
            with pytest.raises(ReadNotFoundError):
                DomainReadService().fetch_target(
                    session=session,
                    workspace_id=workspace_id,
                    entity_id=entity_id,
                    entity_type=entity_type,
                    actor=viewer,
                )


def test_fetch_returns_visible_page_through_dispatch(page_service, mcp_default_actor):
    actor = mcp_default_actor(scopes=("mcp:read",), role="viewer")
    workspace_id = actor.workspace_id
    page = _page(
        page_service,
        "fetch-dispatch-success",
        "Fetch dispatch success",
        "# Fetch dispatch success\n\nVisible needle body.",
    )
    response = dispatch(
        "fetch",
        {
            "workspace_id": str(workspace_id),
            "id": str(page.id),
            "type": "context_page",
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "succeeded"
    assert response.id == page.id
    assert response.title == "Fetch dispatch success"
    assert "Visible needle body." in response.text
    assert response.url == f"/p/{workspace_id}/{page.id}"
    assert response.metadata["type"] == "context_page"
    assert response.metadata["stable_url"] == f"/p/{workspace_id}/{page.id}"
    assert response.metadata["link_markdown"] == (
        f"[Fetch dispatch success](/p/{workspace_id}/{page.id})"
    )
    assert response.metadata["version_id"] == str(page.current_published_version_id)


def test_fetch_refuses_excluded_and_missing_pairs(page_service, mcp_default_actor):
    actor = mcp_default_actor(scopes=("mcp:read",))

    def fetch(kind):
        return dispatch(
            "fetch",
            {"workspace_id": str(actor.workspace_id), "id": str(uuid4()), "type": kind},
            actor=actor,
            page_service=page_service,
        )

    assert fetch("source").envelope.error_code == "validation_failed"
    assert fetch("context_page").envelope.error_code == "not_found"
