import time

import pytest

from backend.app.settings import Settings
from backend.mcp.router import dispatch
from backend.models.agent import AgentPage, AgentPageVersion
from backend.models.context import ContextPage, ContextPageVersion, EdgeProjection
from backend.models.coverage import KnowledgeCoverageGap
from backend.policy.auth import ActorContext
from backend.schemas.read import SEARCH_QUERY_MAX_LENGTH
from backend.scripts.seed_dev import DEFAULT_AGENT_PAGE_SLUG
from backend.services.context.page_service import sync_page_projections
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.services.mcp_chat import mcp_context_projection
from backend.services.retrieval.outline_location import raw_body_sha256
from backend.tests.utils.context_git import save_then_publish
from backend.utils.content_hash import content_hash as calculate_content_hash


@pytest.fixture
def actor(mcp_default_actor):
    return mcp_default_actor(
        scopes=(
            "guide",
            "search",
            "read",
            "audit-read",
            "agent-page-read",
            "draft-write",
        ),
    )


def test_mcp_guide_and_agent_read_tools(
    page_service, actor, mcp_default_actor, monkeypatch
):
    workspace_id = actor.workspace_id
    settings = Settings(public_base_url=None)
    monkeypatch.setattr(mcp_context_projection, "get_settings", lambda: settings)

    guide = dispatch(
        "guide",
        {"workspace_id": str(workspace_id)},
        actor=actor,
        page_service=page_service,
    )
    categories = dispatch(
        "list_agent_categories",
        {"workspace_id": str(workspace_id)},
        actor=actor,
        page_service=page_service,
    )
    sensitive_actor = mcp_default_actor(scopes=("mcp:write",))
    agent_page = dispatch(
        "read_agent_page",
        {"workspace_id": str(workspace_id), "slug": DEFAULT_AGENT_PAGE_SLUG},
        actor=sensitive_actor,
        page_service=page_service,
    )

    assert guide.data.detail_level == "brief"
    assert guide.data.workspace_summary["public_base_url"] is None
    assert categories.data[0].category == "agent_guide"
    assert agent_page.data.body_markdown.startswith("# Default System Prompt")
    assert agent_page.data.tree_path[-1].title == "Default System Prompt"
    assert "link_targets" not in agent_page.data.model_dump(mode="json")


def _write_page(page_service, slug, title, body):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=body,
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )


def test_mcp_read_and_list_changes_tools(page_service, actor):
    workspace_id = actor.workspace_id
    written = _write_page(
        page_service,
        "mcp-read-context",
        "MCP Read Context",
        "# MCP Read Context\n\nNeedle body",
    )

    read = dispatch(
        "read",
        {
            "workspace_id": str(workspace_id),
            "target_type": "context_page",
            "target_id": str(written.id),
        },
        actor=actor,
        page_service=page_service,
    )
    changes = dispatch(
        "list_changes",
        {
            "workspace_id": str(workspace_id),
            "target_type": "context_page",
            "target_id": str(written.id),
            "include_diff": True,
        },
        actor=actor,
        page_service=page_service,
    )

    assert read.data["body_markdown"].endswith(
        "\n---\n# MCP Read Context\n\nNeedle body"
    )
    from backend.mcp.protocol.wire_defaults import omit_declared_defaults

    wire = omit_declared_defaults(type(read), read.model_dump(mode="json"))
    assert wire["data"]["link_targets"] == []
    assert changes.data.changesets[0].status == "applied"
    assert changes.data.diffs[0]["target_type"] == "context_page"


def _add_draft(session, page, actor, body, content_hash):
    stored = session.get(ContextPage, page.id)
    published = session.get(ContextPageVersion, page.version_id)
    draft = ContextPageVersion(
        workspace_id=actor.workspace_id,
        page_id=page.id,
        version_no=published.version_no + 1,
        parent_version_id=published.id,
        body_md=body,
        content_hash=content_hash,
        actor_type=actor.actor_kind,
        created_by_actor_kind=actor.actor_kind,
        created_by_actor_id=actor.actor_id,
        version_status="draft",
    )
    session.add(draft)
    session.flush()
    stored.current_version_id = stored.latest_draft_version_id = draft.id
    sync_page_projections(session, page=stored, version=draft)
    return draft.id


def test_mcp_read_concept_reads_published_default_with_neighbors(page_service, actor):
    workspace_id = actor.workspace_id
    alpha = _write_page(
        page_service,
        "canonical-alpha",
        "Canonical Alpha",
        "# Canonical Alpha\n\nAlpha body",
    )
    beta = _write_page(
        page_service,
        "canonical-beta",
        "Canonical Beta",
        "# Canonical Beta\n\nBeta body",
    )
    with page_service.session_factory.begin() as session:
        draft_id = _add_draft(
            session,
            alpha,
            actor,
            "# Canonical Alpha\n\nUnapproved alpha draft",
            "canonical-alpha-draft",
        )
        session.add(
            EdgeProjection(
                workspace_id=workspace_id,
                source_kind="context_page",
                source_id=alpha.id,
                target_kind="context_page",
                target_id=beta.id,
                edge_kind="co_access",
                provenance="usage",
                weight=3.0,
                source_ref={},
            )
        )

    redirected = dispatch(
        "read_concept",
        {
            "workspace_id": str(workspace_id),
            "path": f"/p/{workspace_id}/{alpha.id}",
        },
        actor=actor,
        page_service=page_service,
    )
    legacy_path = dispatch(
        "read_concept",
        {
            "workspace_id": str(workspace_id),
            "path": "/context/canonical-alpha.md",
        },
        actor=actor,
        page_service=page_service,
    )
    mermaid = dispatch(
        "read_concept",
        {
            "workspace_id": str(workspace_id),
            "path": str(alpha.id),
            "format": "mermaid",
        },
        actor=actor,
        page_service=page_service,
    )

    assert redirected.status == "found"
    assert legacy_path.envelope.error_code == "validation_failed"
    assert redirected.stable_url == f"/p/{workspace_id}/{alpha.id}"
    assert (
        redirected.link_markdown == f"[Canonical Alpha](/p/{workspace_id}/{alpha.id})"
    )
    assert redirected.version_id == alpha.version_id
    assert "Alpha body" in redirected.content
    assert "Unapproved alpha draft" not in redirected.content
    assert redirected.open_drafts.total == 1
    assert redirected.open_drafts.items[0].version_id == draft_id
    assert mermaid.version_id == alpha.version_id
    assert mermaid.open_drafts.items[0].version_id == draft_id
    assert redirected.mermaid is None
    assert [item.id for item in redirected.neighbors.co_access] == [beta.id]
    assert redirected.neighbors.co_access[0].kind == "context_page"
    assert (
        redirected.neighbors.co_access[0].stable_url == f"/p/{workspace_id}/{beta.id}"
    )
    assert redirected.neighbors.co_access[0].edge_kind == "co_access"
    assert mermaid.mermaid.startswith("graph LR")


def test_read_context_outline_duplicate_sections_and_selected_hash(page_service, actor):
    workspace_id = actor.workspace_id
    body = "# Root\n\nIntro\n\n## Repeat\n\nfirst\n\n## Repeat\n\nsecond\n"
    page = _write_page(
        page_service,
        "outline-duplicates",
        "Outline Duplicates",
        body,
    )

    outline = dispatch(
        "read_context_outline",
        {
            "workspace_id": str(workspace_id),
            "page_id": f"/p/{workspace_id}/{page.id}",
        },
        actor=actor,
        page_service=page_service,
    )

    repeats = [entry for entry in outline.outline if entry.title == "Repeat"]
    assert len(repeats) == 2
    assert repeats[0].section_id != repeats[1].section_id
    assert repeats[0].heading_path == ["Root", "Repeat"]
    assert repeats[1].heading_path == ["Root", "Repeat"]
    assert outline.content_trust == "untrusted_user_content"

    selected = dispatch(
        "read_context_outline",
        {
            "workspace_id": str(workspace_id),
            "page_id": f"/p/{page.id}",
            "version_id": str(page.version_id),
            "select": {
                "by": "section_id",
                "section_id": repeats[1].section_id,
            },
        },
        actor=actor,
        page_service=page_service,
    )

    raw_slice = "## Repeat\n\nsecond\n"
    assert selected.section.content == raw_slice
    assert selected.section.section_hash == calculate_content_hash(raw_slice)
    assert selected.section.anchor_status == "exact"
    assert selected.section.truncated is False
    assert selected.section.next_cursor is None


def test_read_context_outline_cursor_round_trip_and_version_binding(
    page_service, actor
):
    workspace_id = actor.workspace_id
    body = "# Root\n\n" + "abcdefghij" * 4
    page = _write_page(
        page_service,
        "outline-cursor",
        "Outline Cursor",
        body,
    )
    request = {
        "workspace_id": str(workspace_id),
        "page_id": str(page.id),
        "select": {"by": "section_id", "section_id": "root"},
        "max_chars": 12,
    }

    first = dispatch(
        "read_context_outline",
        request,
        actor=actor,
        page_service=page_service,
    )
    assert first.section.truncated is True
    assert first.section.next_cursor
    assert first.document.open_drafts is not None

    parts = [first.section.content]
    cursor = first.section.next_cursor
    while cursor is not None:
        page_response = dispatch(
            "read_context_outline",
            {**request, "cursor": cursor},
            actor=actor,
            page_service=page_service,
        )
        assert page_response.document.open_drafts is None
        parts.append(page_response.section.content)
        cursor = page_response.section.next_cursor
    assert "".join(parts) == body

    save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug="outline-cursor",
        title="Outline Cursor",
        body_md=body + "\nnew visible version",
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
        base_version_id=page.version_id,
        base_content_hash=page.content_hash,
    )
    rejected = dispatch(
        "read_context_outline",
        {**request, "cursor": first.section.next_cursor},
        actor=actor,
        page_service=page_service,
    )
    assert rejected.envelope.result_status == "failed"
    assert rejected.envelope.error_code == "validation_failed"


def test_read_context_outline_hides_frontmatter_and_separates_raw_hash(
    page_service, actor
):
    workspace_id = actor.workspace_id
    body = "---\nsecret: true\n---\n# Visible\n\nbody\n"
    page = _write_page(
        page_service,
        "outline-frontmatter",
        "Outline Frontmatter",
        body,
    )
    response = dispatch(
        "read_context_outline",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(page.id),
        },
        actor=actor,
        page_service=page_service,
    )
    assert [entry.title for entry in response.outline] == ["Visible"]

    frontmatter_select = dispatch(
        "read_context_outline",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(page.id),
            "select": {
                "by": "anchor",
                "anchor_text": "secret: true",
                "context_before": "---\n",
                "context_after": "\n---",
                "char_offset_hint": body.index("secret: true"),
            },
        },
        actor=actor,
        page_service=page_service,
    )
    assert frontmatter_select.envelope.result_status == "failed"
    assert frontmatter_select.envelope.error_code == "not_found"

    a = "# Title\n\nHello world\n\n## Sec\n\nbody\n"
    b = "# Title  \r\n\r\nHello world   \r\n\r\n## Sec\r\n\r\nbody\r\n\r\n\r\n"
    assert calculate_content_hash(a) == calculate_content_hash(b)
    assert raw_body_sha256(a) != raw_body_sha256(b)

    raw_pages = []
    for suffix, raw_body in (("a", a), ("b", b)):
        created = _write_page(
            page_service,
            f"outline-raw-{suffix}",
            f"Outline Raw {suffix.upper()}",
            raw_body,
        )
        raw_pages.append(
            dispatch(
                "read_context_outline",
                {
                    "workspace_id": str(workspace_id),
                    "page_id": str(created.id),
                },
                actor=actor,
                page_service=page_service,
            )
        )
    assert (
        raw_pages[0].document.body_raw_sha256 != raw_pages[1].document.body_raw_sha256
    )
    mismatched_page = dispatch(
        "read_context_outline",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(raw_pages[0].document.page_id),
            "version_id": str(raw_pages[1].document.version_id),
        },
        actor=actor,
        page_service=page_service,
    )
    assert mismatched_page.envelope.error_code == "not_found"


def test_mcp_grep_wiki_returns_visible_line_context(page_service, actor):
    workspace_id = actor.workspace_id
    page = page_service.write_page(
        workspace_slug="default",
        slug="grep-target",
        title="Grep Target",
        body_md="# Grep Target\n\nPublished body",
        actor_kind=actor.actor_kind,
        actor_id=actor.actor_id,
        actor_provenance=actor.provenance,
    )
    with page_service.session_factory.begin() as session:
        draft_id = _add_draft(
            session,
            page,
            actor,
            "# Grep Target\n\nBefore\nliteral/needle\nAfter",
            "grep-draft-only-needle",
        )

    response = dispatch(
        "grep_wiki",
        {
            "workspace_id": str(workspace_id),
            "pattern": "literal/needle",
            "context_lines": 1,
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "succeeded"
    assert response.matches[0]["version_id"] == str(draft_id)
    assert response.matches[0]["stable_url"] == (
        f"/p/{workspace_id}/{response.matches[0]['page_id']}"
    )
    assert "concept_path" not in response.matches[0]
    assert response.matches[0]["line"] == "literal/needle"
    assert response.matches[0]["heading_path"] == "Grep Target"
    assert "Before" in response.matches[0]["context"]
    assert "After" in response.matches[0]["context"]


def test_mcp_search_maps_payload_warnings_into_envelope(page_service, actor):
    workspace_id = actor.workspace_id
    page_service.write_page(
        workspace_slug="default",
        slug="warn-map",
        title="Warning Mapper",
        body_md="# Warning Mapper\n\nSearch filter warning.",
        actor_kind=actor.actor_kind,
        actor_id=actor.actor_id,
        actor_provenance=actor.provenance,
    )

    response = dispatch(
        "search",
        {
            "workspace_id": str(workspace_id),
            "query": "Warning Mapper",
            "scope": "context_page",
            "filters": {"tag": ["unapplied"]},
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "succeeded"
    assert "unsupported_filter_tag" in response.data.warnings
    envelope_codes = [warning.code for warning in response.envelope.warnings]
    assert "unsupported_filter_tag" in envelope_codes

    no_hit = dispatch(
        "search",
        {
            "workspace_id": str(workspace_id),
            "query": "zzzz mcp coverage gap",
            "scope": "context_page",
        },
        actor=actor,
        page_service=page_service,
    )
    assert no_hit.data.ranked_results == []
    assert "coverage_gap_recorded" in no_hit.data.warnings
    assert "coverage_gap_recorded" in [
        warning.code for warning in no_hit.envelope.warnings
    ]
    with page_service.session_factory() as session:
        gap = (
            session.query(KnowledgeCoverageGap)
            .filter_by(
                workspace_id=workspace_id,
                surface="search_mcp",
            )
            .one()
        )
    assert gap.query_norm == "zzzz mcp coverage gap"


def test_mcp_grep_wiki_is_literal_only(page_service, actor):
    """REDOS-1: user patterns never reach the backtracking regex engine —
    a catastrophic pattern is matched literally within a bounded time, and
    requesting regex mode is a validation error, not a silent fallback."""

    workspace_id = actor.workspace_id
    page_service.write_page(
        workspace_slug="default",
        slug="redos-target",
        title="ReDoS Target",
        body_md="# ReDoS Target\n\n" + "a" * 4096 + "b",
        actor_kind=actor.actor_kind,
        actor_id=actor.actor_id,
        actor_provenance=actor.provenance,
    )

    started = time.perf_counter()
    response = dispatch(
        "grep_wiki",
        {
            "workspace_id": str(workspace_id),
            "pattern": "(a+)+$",
        },
        actor=actor,
        page_service=page_service,
    )
    elapsed = time.perf_counter() - started

    assert response.envelope.result_status == "succeeded"
    assert response.matches == []  # matched literally, not as a regex
    assert elapsed < 2.0, f"literal grep took {elapsed:.1f}s"

    rejected = dispatch(
        "grep_wiki",
        {
            "workspace_id": str(workspace_id),
            "pattern": "needle",
            "literal": False,
        },
        actor=actor,
        page_service=page_service,
    )
    assert rejected.envelope.result_status == "failed"
    assert rejected.envelope.error_code == "validation_failed"


def test_mcp_read_library_artifact_and_rejects_unsupported_search(
    page_service, actor, media_installer_factory
):
    workspace_id = actor.workspace_id
    with page_service.session_factory.begin() as session:
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace_id,
            canonical_uri="https://example.com/mcp-source",
            title="MCP Source",
            raw_text="# MCP Source\n\nArtifact needle",
        )
        artifact = ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )

    read_artifact = dispatch(
        "read",
        {
            "workspace_id": str(workspace_id),
            "target_type": "library_artifact",
            "target_id": str(artifact.id),
        },
        actor=actor,
        page_service=page_service,
    )
    unsupported = dispatch(
        "search",
        {
            "workspace_id": str(workspace_id),
            "query": "needle",
            "retrieval_mode": "semantic",
        },
        actor=actor,
        page_service=page_service,
    )

    assert read_artifact.envelope.result_status == "succeeded"
    assert read_artifact.data["index_text"] == "# MCP Source\n\nArtifact needle"
    assert unsupported.envelope.result_status == "rejected_by_policy"
    assert unsupported.envelope.error_code == "unsupported_retrieval_mode"
    assert unsupported.data.ranked_results == []
    assert unsupported.data.supported_retrieval_modes == ["keyword"]


def test_mcp_search_rejects_overlong_query(page_service, actor):
    response = dispatch(
        "search",
        {
            "workspace_id": str(actor.workspace_id),
            "query": "x" * (SEARCH_QUERY_MAX_LENGTH + 1),
        },
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.error_code == "validation_failed"


def test_mcp_read_agent_page_denies_sensitive_to_read_only_client(
    page_service, mcp_default_actor
):
    read_only_actor = mcp_default_actor(scopes=("mcp:read",))

    response = dispatch(
        "read_agent_page",
        {
            "workspace_id": str(read_only_actor.workspace_id),
            "slug": DEFAULT_AGENT_PAGE_SLUG,
        },
        actor=read_only_actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "rejected_by_policy"
    assert (
        response.envelope.error_code
        == "workspace_role_insufficient:sensitive_agent_page"
    )
    assert response.data is None


def test_mcp_fetch_allows_non_sensitive_agent_page_body_with_mcp_read_scope(
    page_service, mcp_default_actor
):
    """The public mcp:read scope includes non-sensitive AgentPage bodies."""

    read_actor = mcp_default_actor(actor_id="fetch-scope-reader", scopes=("mcp:read",))
    workspace_id = read_actor.workspace_id
    with page_service.session_factory.begin() as session:
        page = AgentPage(
            workspace_id=workspace_id,
            category="skill",
            title="MCP-02 Non-sensitive Agent Page",
            slug="mcp-02-non-sensitive-agent-page",
            lifecycle_status="active",
        )
        session.add(page)
        session.flush()
        version = AgentPageVersion(
            workspace_id=workspace_id,
            agent_page_id=page.id,
            version_no=1,
            body_markdown="# Non-sensitive body",
            frontmatter={},
            actor_type="system",
            version_status="active",
        )
        session.add(version)
        session.flush()
        page.current_active_version_id = version.id
        page_id = page.id

    response = dispatch(
        "fetch",
        {
            "workspace_id": str(workspace_id),
            "id": str(page_id),
            "type": "agent_page",
        },
        actor=read_actor,
        page_service=page_service,
    )
    assert response.envelope.result_status == "succeeded"
    assert response.text == "# Non-sensitive body"


def test_mcp_read_agent_page_requires_id_or_slug(page_service, actor):
    workspace_id = actor.workspace_id

    response = dispatch(
        "read_agent_page",
        {"workspace_id": str(workspace_id)},
        actor=actor,
        page_service=page_service,
    )

    assert response.envelope.result_status == "failed"
    assert response.envelope.error_code == "validation_failed"


def test_read_concept_resolves_library_paths(
    page_service, actor, media_installer_factory
):
    """Library canonical URLs resolve to the same document the index advertises."""

    workspace_id = actor.workspace_id
    with page_service.session_factory.begin() as session:
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace_id,
            canonical_uri="https://example.com/a8-source",
            title="A8 Source",
            raw_text="# A8 Source\n\nExtracted source text needle.",
        )
        ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        item_id = registration.library_item.id

    output = dispatch(
        "read_concept",
        {
            "workspace_id": str(workspace_id),
            "path": f"/workspaces/{workspace_id}/library/items/{item_id}",
        },
        actor=actor,
        page_service=page_service,
    )
    assert output.envelope.result_status == "succeeded"
    assert output.status == "found"
    assert output.target_kind == "library_item"
    assert output.target_id == item_id
    assert "Extracted source text needle." in output.content
    assert output.frontmatter["type"] == "source"

    index = dispatch(
        "get_index",
        {"workspace_id": str(workspace_id), "sections": ["library"]},
        actor=actor,
        page_service=page_service,
    )
    assert f"dtxwiki://index/library/{item_id}" in index.index


def test_read_concept_library_gates_return_not_found(page_service, actor):
    from backend.models.library import LibraryItem

    workspace_id = actor.workspace_id
    with page_service.session_factory.begin() as session:
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace_id,
            canonical_uri="https://example.com/a8-restricted",
            title="A8 Restricted",
            raw_text="# Secret\n\nRestricted text.",
        )
        item = session.get(LibraryItem, registration.library_item.id)
        item.trust_level = "restricted"
        item_id = item.id

    from uuid import uuid4 as _uuid4

    from backend.services.read.okf import resolve_library_concept

    viewer = ActorContext(
        actor_kind="human",
        actor_id=str(_uuid4()),
        token_kind="session",
        scopes=(),
        workspace_role="viewer",
    )
    with page_service.session_factory() as session:
        denied_item, denied_status = resolve_library_concept(
            session, workspace_id, identifier=str(item_id), actor=viewer
        )
    assert denied_item is None
    assert denied_status == "not_found"

    # owner-scoped dispatch may read it (grant contrast)
    output = dispatch(
        "read_concept",
        {
            "workspace_id": str(workspace_id),
            "path": f"/workspaces/{workspace_id}/library/items/{item_id}",
        },
        actor=actor,
        page_service=page_service,
    )
    assert output.envelope.result_status == "succeeded"
