from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.models.context import ContextPage, ContextPageVersion
from backend.models.library import LibraryItem
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.services.read.okf import (
    build_workspace_index,
    project_context_frontmatter,
    render_frontmatter,
)
from backend.utils.frontmatter_header import edit_header
from backend.utils.page_frontmatter import (
    derive_nav_description,
)

pytestmark = pytest.mark.unit


def _actor(role):
    return ActorContext(
        actor_kind="human",
        actor_id=str(uuid4()),
        token_kind="session",
        scopes=(),
        workspace_role=role,
    )


def _workspace_id(session):
    return session.scalar(select(Workspace).where(Workspace.slug == "default")).id


def _add_library_item(session, workspace_id, *, uri, title, trust_level="unknown"):
    item = LibraryItem(
        workspace_id=workspace_id,
        connector_type="manual_upload",
        uri=uri,
        title=title,
        trust_level=trust_level,
        lifecycle_status="ready",
    )
    session.add(item)
    session.flush()


def test_derive_nav_description_skips_headings_and_truncates():
    assert (
        derive_nav_description(
            "# Title\n\n![구조도](/api/media/1)\n\nFirst para.\n\nSecond."
        )
        == "First para."
    )
    out = derive_nav_description("word " * 100, max_length=20)
    assert len(out) <= 20 and out.endswith("…")
    assert (
        derive_nav_description(
            "# Title\n\n- 상태: draft\n  wrapped metadata\n- 담당자: owner\n\n"
            "1. checklist\n2) another item\n\n"
            "**Status**: approved\nUpdated: today\n\n"
            "Actual subject paragraph.\n\nLater prose."
        )
        == "Actual subject paragraph."
    )
    assert derive_nav_description("# Title\n\n- list only\n- no prose") == ""


def test_derive_nav_description_is_frontmatter_aware():
    single = edit_header("Only one paragraph.", {"title": "T", "type": "concept"})
    assert derive_nav_description(single) == "Only one paragraph."


def test_render_frontmatter_quotes_yaml_special_values():
    """I9 (Codex F6): values with colons/commas/brackets/hashes must produce
    valid YAML, not a scanner error in downstream consumers."""
    import yaml

    block = render_frontmatter(
        {
            "title": "Incident: Alpha",
            "description": "see #ref, and [bracket]",
            "tags": ["one,two", "[bracket]", "key: value"],
            "resource": "/w/x/context/y",
        }
    )
    # The whole frontmatter (minus the --- fences) must parse as valid YAML.
    inner = block.split("---\n", 1)[1].rsplit("\n---", 1)[0]
    parsed = yaml.safe_load(inner)
    assert parsed["title"] == "Incident: Alpha"
    assert parsed["tags"] == ["one,two", "[bracket]", "key: value"]
    assert parsed["resource"] == "/w/x/context/y"


def test_context_frontmatter_uses_canonical_resource():
    page = ContextPage(id=uuid4(), workspace_id=uuid4(), slug="api", title="API")
    version = ContextPageVersion(body_md="# API\n\nThe body.")
    fm = project_context_frontmatter(page, version, workspace_slug="default")
    assert fm["resource"] == f"/p/{page.workspace_id}/{page.id}"


def test_index_restricted_library_filtered_by_actor(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _add_library_item(session, workspace_id, uri="https://x/open", title="Open Doc")
        _add_library_item(
            session,
            workspace_id,
            uri="https://x/secret",
            title="Secret Doc",
            trust_level="restricted",
        )

    with session_factory() as session:
        editor_index = build_workspace_index(
            session, workspace_id, actor=_actor("editor"), workspace_slug="default"
        )
        owner_index = build_workspace_index(
            session, workspace_id, actor=_actor("owner"), workspace_slug="default"
        )

    assert "Open Doc" in editor_index
    assert "Secret Doc" not in editor_index  # editor cannot read restricted
    assert "Secret Doc" in owner_index  # owner can
