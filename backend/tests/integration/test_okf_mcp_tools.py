from uuid import uuid4

import pytest

from backend.app.container import DatabaseProvider, ServiceRegistry, ToolCallContext
from backend.app.settings import Settings
from backend.mcp.read_tools import get_index, read_concept
from backend.policy.auth import ActorContext
from backend.services.read.index_refs import format_index_ref

pytestmark = pytest.mark.integration


def _ctx(actor, session_factory) -> ToolCallContext:
    return ToolCallContext(
        actor=actor,
        db=DatabaseProvider(None, session_factory=session_factory),
        page_service=None,
        services=ServiceRegistry(),
        workspace_id=actor.workspace_id,
    )


@pytest.fixture
def pages(page_service):
    def write(slug, title, body, draft=False):
        return page_service.write_page(
            workspace_slug="default",
            slug=slug,
            title=title,
            page_type="concept",
            body_md=body,
            actor_kind="human",
            actor_id="t",
            actor_provenance="browser_session",
            as_draft=draft,
        )

    pub = write("pub", "Pub", "Published body.")
    draft = write("wip", "Wip", "Draft body.", draft=True)
    return pub.workspace_id, {"pub": pub.id, "wip": draft.id}


def _actor(workspace_id, role):
    return ActorContext(
        actor_kind="mcp_client",
        actor_id="agent",
        token_kind="mcp_client",
        scopes=("mcp:read",),
        workspace_id=workspace_id,
        workspace_role=role,
    )


def test_get_index_tool_filters_drafts_by_role(session_factory, pages):
    wsid, page_ids = pages
    payload = {"workspace_id": str(wsid)}
    editor_context = _ctx(_actor(wsid, "editor"), session_factory)
    origin = "https://wiki.example.test"
    editor_context.services.settings = Settings(public_base_url=origin)
    editor = get_index(payload, editor_context)
    viewer = get_index(payload, _ctx(_actor(wsid, "viewer"), session_factory))

    assert editor.envelope.result_status == "succeeded"
    assert "public_base_url" not in editor.model_dump(mode="json")
    assert origin not in editor.index
    assert format_index_ref("context", page_ids["pub"]) in editor.index
    draft_ref = format_index_ref("context", page_ids["wip"])
    assert f"- [Wip]({draft_ref}) (draft)" in editor.index
    assert format_index_ref("context", page_ids["pub"]) in viewer.index
    assert draft_ref not in viewer.index


def test_read_concept_tool_returns_frontmatter_and_body(session_factory, pages):
    wsid, page_ids = pages
    viewer = _ctx(_actor(wsid, "viewer"), session_factory)
    published = format_index_ref("context", page_ids["pub"])
    wip = format_index_ref("context", page_ids["wip"])
    ok = read_concept({"workspace_id": str(wsid), "path": published}, viewer)
    assert ok.envelope.result_status == "succeeded"
    assert "Published body." in ok.content
    assert ok.frontmatter["type"] == "concept"
    assert ok.version_status == "published_snapshot"
    # The header is the author's; dtxWiki's own facts are the fields beside it.
    assert "version_status" not in ok.frontmatter

    payload = {"workspace_id": str(wsid), "path": wip}
    draft = read_concept(payload, _ctx(_actor(wsid, "editor"), session_factory))
    assert draft.version_status == "draft"
    assert read_concept(payload, viewer).envelope.error_code == "not_found"

    lib = read_concept(
        {
            "workspace_id": str(wsid),
            "path": f"/workspaces/{wsid}/library/items/{uuid4()}",
        },
        viewer,
    )
    assert lib.envelope.error_code == "not_found"


def test_get_index_validation_failed_on_bad_payload(session_factory):
    out = get_index(
        {"unexpected": "x"}, _ctx(_actor(uuid4(), "viewer"), session_factory)
    )
    assert out.envelope.error_code == "validation_failed"
