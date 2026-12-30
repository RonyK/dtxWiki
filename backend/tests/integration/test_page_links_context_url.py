from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import select

from backend.models.context import ContextPage, EdgeProjection, PageLink
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.indexing.edge_registry import _wikilink_rows
from backend.tests.utils.context_git import save_then_publish


def _write_page(
    page_service,
    *,
    slug: str,
    body_md: str,
    workspace_slug: str = "default",
    base_version_id: UUID | None = None,
    base_content_hash: str | None = None,
):
    return save_then_publish(
        page_service.write_page,
        workspace_slug=workspace_slug,
        slug=slug,
        title=slug.replace("-", " ").title(),
        body_md=body_md,
        actor_kind="human",
        actor_id="context-url-link-test",
        actor_provenance="browser_session",
        base_version_id=base_version_id,
        base_content_hash=base_content_hash,
    )


def _stage_link_draft(page_service, source, workspace_id, *, actor_id, idempotency_key):
    # Start a draft with a real metadata edit so the link text stays the same.
    return page_service.autosave_page(
        page_id=source.id,
        workspace_id=workspace_id,
        title=source.title,
        body_md=source.body_md,
        tags=[*source.tags, "link-draft-fixture"],
        actor_kind="human",
        actor_id=actor_id,
        actor_provenance="browser_session",
        base_version_id=source.version_id,
        base_content_hash=source.content_hash,
        expected_editing_revision=source.editing_revision,
        session_version_id=source.version_id,
        idempotency_key=idempotency_key,
    )


def _links_for_source(page_service, source_page_id: UUID) -> list[PageLink]:
    with page_service.session_factory() as session:
        return list(
            session.scalars(
                select(PageLink)
                .where(PageLink.source_page_id == source_page_id)
                .order_by(PageLink.link_syntax, PageLink.target_slug)
            )
        )


def _links_for_version(
    page_service,
    source_page_id: UUID,
    source_version_id: UUID,
) -> list[PageLink]:
    with page_service.session_factory() as session:
        return list(
            session.scalars(
                select(PageLink)
                .where(
                    PageLink.source_page_id == source_page_id,
                    PageLink.source_version_id == source_version_id,
                )
                .order_by(PageLink.link_syntax, PageLink.target_slug)
            )
        )


def _workspace_id(page_service, slug: str = "default") -> UUID:
    with page_service.session_factory() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == slug)
        )
    assert workspace_id is not None
    return workspace_id


def _workspace_edge_version(page_service, workspace_id: UUID) -> int:
    with page_service.session_factory() as session:
        version = session.scalar(
            select(Workspace.edge_projection_version).where(
                Workspace.id == workspace_id
            )
        )
    assert version is not None
    return version


def _tree_node_id_for_page(page_service, page_id: UUID) -> UUID:
    with page_service.session_factory() as session:
        node_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == page_id,
                WorkspaceTreeNode.primary_placement.is_(True),
            )
        )
    assert node_id is not None
    return node_id


def test_context_url_links_are_resolved_and_aggregated(page_service):
    target = _write_page(
        page_service,
        slug="target-page",
        body_md="# Target",
    )
    workspace_id = _workspace_id(page_service)
    target_id_upper = str(target.id).upper()
    source = _write_page(
        page_service,
        slug="source-page",
        body_md=(
            "# Source\n\n"
            f"[relative](/context?target={target.id})\n\n"
            "[absolute](http://testserver/context?view=history&target="
            f"{target_id_upper}&tab=graph)\n\n"
            f"<http://testserver/context?target={target.id}#history>\n\n"
            # Reuse this positive URL to prove the ordinary indexer includes
            # a browser-valid permalink with harmless presentation state.
            f"[canonical](/p/{workspace_id}/{target.id}///?view=source#details)"
        ),
    )

    links = _links_for_source(page_service, source.id)

    assert len(links) == 1
    assert links[0].link_syntax == "context_url"
    assert links[0].target_page_id == target.id
    assert links[0].target_slug is None
    assert links[0].occurrence_count == 4
    assert "[relative]" in (links[0].first_snippet or "")


def test_context_navigation_targets_match_the_page_a_reader_opens(page_service):
    routed = _write_page(
        page_service,
        slug="routed-page",
        body_md="# Routed",
    )
    query_target = _write_page(
        page_service,
        slug="query-target-page",
        body_md="# Query target",
    )
    workspace_id = _workspace_id(page_service)
    query_target_node_id = _tree_node_id_for_page(page_service, query_target.id)
    source = _write_page(
        page_service,
        slug="navigation-source",
        body_md=(
            f"[page id](/context?target={query_target.id})\n"
            f"[tree node](/context?target={query_target_node_id})\n"
            f"[canonical](/workspaces/{workspace_id}/context/pages/{query_target.id})\n"
            "[query wins](/workspaces/"
            f"{workspace_id}/context/pages/{routed.id}?target={query_target_node_id})\n"
            "[edit keeps route](/workspaces/"
            f"{workspace_id}/context/pages/{query_target.id}/edit?target={routed.id})\n"
            "[blank does not fall back](/workspaces/"
            f"{workspace_id}/context/pages/{routed.id}?target=)"
        ),
    )

    links = _links_for_source(page_service, source.id)
    assert len(links) == 1
    assert links[0].target_page_id == query_target.id
    # Canonical document routes have no target-query override contract.
    assert links[0].occurrence_count == 3


def test_context_url_links_filter_invalid_and_foreign_targets(page_service):
    target = _write_page(
        page_service,
        slug="visible-target",
        body_md="# Visible target",
    )
    with page_service.session_factory.begin() as session:
        other_workspace = seed_default_workspace(session, slug="other", title="Other")
        other_workspace_id = other_workspace.id
    foreign = _write_page(
        page_service,
        workspace_slug="other",
        slug="foreign-target",
        body_md="# Foreign target",
    )
    foreign_node_id = _tree_node_id_for_page(page_service, foreign.id)
    missing_id = uuid4()
    source = _write_page(
        page_service,
        slug="filtered-source",
        body_md=(
            f"[foreign](/context?target={foreign.id})\n\n"
            f"[foreign node](/context?target={foreign_node_id})\n\n"
            f"[missing](/context?target={missing_id})\n\n"
            f"[non-canonical uuid](/context?target={target.id.hex})\n\n"
            f"[escaped]\\(/context?target={target.id})\n\n"
            f"[wrong-case](/CONTEXT?TARGET={target.id})\n\n"
            f"[malformed](http://[broken/context?target={target.id})\n\n"
            f"[network path](//context?target={target.id})\n\n"
            f"http://testserver/context\\?target={target.id}\n\n"
            f"http://testserver/con&#116;ext?target={target.id}\n\n"
            f"http://testserver/context?tar&#103;et={target.id}\n\n"
            f"http://wiki\\evil/context?target={target.id}\n\n"
            "[wrong workspace](/workspaces/"
            f"{other_workspace_id}/context/pages/{target.id})\n\n"
            f"[valid](/context?target={target.id})"
        ),
    )

    links = _links_for_source(page_service, source.id)

    # Same-workspace-shaped missing locators remain diagnosable, but never
    # pin a foreign identity or produce a graph relation.
    assert len(links) == 4
    assert {link.link_syntax for link in links} == {"context_url"}
    resolved = [link for link in links if link.target_page_id is not None]
    assert [(link.target_page_id, link.occurrence_count) for link in resolved] == [
        (target.id, 1)
    ]


def test_context_url_projection_matches_rendered_markdown_links(page_service):
    target = _write_page(
        page_service,
        slug="rendered-link-target",
        body_md="# Rendered link target",
    )
    absolute = f"http://testserver/context?target={target.id}"
    source = _write_page(
        page_service,
        slug="rendered-link-source",
        body_md="\n\n".join(
            (
                absolute,
                f"Wrapped ({absolute}):",
                f"_{absolute}_",
                f"~~{absolute}~~",
            )
        ),
    )

    links = _links_for_source(page_service, source.id)

    assert len(links) == 1
    assert links[0].link_syntax == "context_url"
    assert links[0].target_page_id == target.id
    # Save-time canonicalization turns four recognized bare URLs into
    # explicit Markdown links before the graph projection sees the body.
    assert links[0].occurrence_count == 4


def test_highlight_update_removes_current_page_link_edge_and_backlink(page_service):
    target = _write_page(page_service, slug="highlight-target", body_md="# Target")
    source = _write_page(
        page_service,
        slug="highlight-source",
        body_md="Read [[highlight-target]] first",
    )
    edge = select(EdgeProjection.id).where(
        EdgeProjection.source_id == source.id,
        EdgeProjection.target_id == target.id,
        EdgeProjection.edge_kind == "wikilink",
    )
    assert [item.id for item in page_service.list_backlinks(target.id)] == [source.id]
    with page_service.session_factory() as session:
        assert session.scalar(edge) is not None

    updated = _write_page(
        page_service,
        slug=source.slug,
        body_md="==Read [[highlight-target]] first==",
        base_version_id=source.version_id,
        base_content_hash=source.content_hash,
    )

    assert _links_for_version(page_service, source.id, updated.version_id) == []
    assert page_service.list_backlinks(target.id) == []
    with page_service.session_factory() as session:
        assert session.scalar(edge) is None


def test_wikilink_projection_uses_decoded_single_text_nodes(page_service):
    target = _write_page(
        page_service,
        slug="decoded-wikilink-target",
        body_md="# Decoded wikilink target",
    )
    source = _write_page(
        page_service,
        slug="decoded-wikilink-source",
        body_md=(
            "&#91;&#91;decoded-wikilink-target]]\n\n"
            "[[decoded-wikilink-target#|alias]]"
        ),
    )

    links = _links_for_source(page_service, source.id)
    assert len(links) == 1
    assert links[0].target_page_id == target.id
    assert links[0].occurrence_count == 2


def test_context_url_projection_accepts_configured_browser_host_forms(
    page_service, monkeypatch
):
    monkeypatch.setattr(
        page_service.body_preparer,
        "self_origins",
        frozenset({"testserver", "wiki_host", "wiki.example"}),
    )
    target = _write_page(
        page_service,
        slug="browser-authority-target",
        body_md="# Browser authority target",
    )
    source = _write_page(
        page_service,
        slug="browser-authority-source",
        body_md=(
            f"[underscore](http://wiki_host/context?target={target.id})\n\n"
            f"[port zero](http://wiki.example:0/context?target={target.id})"
        ),
    )

    links = _links_for_source(page_service, source.id)

    assert len(links) == 1
    assert links[0].link_syntax == "context_url"
    assert links[0].target_page_id == target.id
    assert links[0].occurrence_count == 2


def test_context_url_projection_ignores_bare_gfm_autolinks(page_service):
    target = _write_page(
        page_service,
        slug="decoded-autolink-target",
        body_md="# Decoded autolink target",
    )
    source = _write_page(
        page_service,
        slug="decoded-autolink-source",
        body_md=(
            f"https://bad_host|http://testserver/context?target={target.id}\n\n"
            f"https://bad_host,http://testserver/context?target={target.id}"
        ),
    )

    links = _links_for_source(page_service, source.id)

    assert links == []


def test_page_links_follow_referenced_footnote_body(page_service):
    target = _write_page(
        page_service,
        slug="footnote-target",
        body_md="# Footnote target",
    )
    source = _write_page(
        page_service,
        slug="footnote-source",
        body_md=(
            "A referenced note.[^source]\n\n"
            "[^source]: [[footnote-target]] and "
            f"[the target](/context?target={target.id})"
        ),
    )

    links = _links_for_source(page_service, source.id)

    assert [(link.link_syntax, link.occurrence_count) for link in links] == [
        ("context_url", 1),
        ("wikilink", 1),
    ]
    assert {link.target_page_id for link in links} == {target.id}


def test_context_url_first_snippet_stays_bounded_in_long_paragraph(page_service):
    target = _write_page(
        page_service,
        slug="long-snippet-target",
        body_md="# Long snippet target",
    )
    destination = f"/context?target={target.id}"
    source = _write_page(
        page_service,
        slug="long-snippet-source",
        body_md=(f"`{destination}` {'prefix ' * 1500}[target]({destination})"),
    )

    links = _links_for_source(page_service, source.id)

    assert len(links) == 1
    snippet = links[0].first_snippet or ""
    assert "[target]" in snippet
    assert f"/p/{_workspace_id(page_service)}/{target.id}" in snippet
    assert len(snippet) <= 2 * 90 + 6


def test_explicit_context_url_first_snippet_caps_a_long_destination(page_service):
    target = _write_page(
        page_service,
        slug="long-url-target",
        body_md="# Long URL target",
    )
    destination = f"/p/{_workspace_id(page_service)}/{target.id}#" + "x" * 10_000
    source = _write_page(
        page_service,
        slug="long-url-source",
        body_md=f"[target](<{destination}>)",
    )

    links = _links_for_source(page_service, source.id)

    assert len(links) == 1
    snippet = links[0].first_snippet or ""
    assert f"/p/{_workspace_id(page_service)}/{target.id}" in snippet
    assert len(snippet) <= 2 * 90 + 3


def test_distinct_context_urls_in_table_rows_are_projected(page_service):
    targets = [
        _write_page(
            page_service,
            slug=f"operations-target-{index}",
            body_md=f"# Operations target {index}",
        )
        for index in range(10, 12)
    ]
    source = _write_page(
        page_service,
        slug="operations-source-7",
        body_md=(
            "| Reference | Status |\n"
            "|---|---|\n"
            f"| [Reference 11](/context?target={targets[0].id}) | reviewed |\n"
            f"| [Reference 12](/context?target={targets[1].id}) | reviewed |"
        ),
    )

    links = _links_for_source(page_service, source.id)
    assert {link.target_page_id for link in links} == {target.id for target in targets}


def test_archived_context_target_remains_an_authored_link(page_service):
    target = _write_page(
        page_service,
        slug="archived-target",
        body_md="# Archived target",
    )
    target_node_id = _tree_node_id_for_page(page_service, target.id)
    with page_service.session_factory.begin() as session:
        session.get(ContextPage, target.id).lifecycle_status = "archived"
        session.get(WorkspaceTreeNode, target_node_id).visibility_status = "archived"

    source = _write_page(
        page_service,
        slug="archived-link-source",
        body_md=f"[archived node](/context?target={target_node_id})",
    )

    links = _links_for_source(page_service, source.id)
    assert len(links) == 1
    assert links[0].target_page_id == target.id


def test_private_edit_link_rows_follow_create_begin_and_discard(page_service):
    target = _write_page(
        page_service,
        slug="private-edit-target",
        body_md="# Target",
    )
    link_body = f"# Private edit\n\n[target](/context?target={target.id})"
    workspace_id = _workspace_id(page_service)
    created = page_service.create_page_first(
        workspace_slug="default",
        title="Private create",
        body_md=link_body,
        actor_kind="human",
        actor_id="private-create-owner",
        actor_provenance="browser_session",
    )
    created_links = _links_for_source(page_service, created.id)
    assert [(link.source_version_id, link.link_syntax) for link in created_links] == [
        (created.version_id, "context_url")
    ]
    with page_service.session_factory() as session:
        assert (
            session.scalar(
                select(EdgeProjection.id).where(EdgeProjection.source_id == created.id)
            )
            is None
        )

    published = _write_page(
        page_service,
        slug="private-edit-source",
        body_md=link_body,
    )
    edge_version_before_edits = _workspace_edge_version(page_service, workspace_id)
    first_edit = _stage_link_draft(
        page_service,
        published,
        workspace_id,
        actor_id="private-editor-a",
        idempotency_key="private-first-save-a",
    )
    second_edit = page_service.begin_context_edit(
        page_id=published.id,
        workspace_id=workspace_id,
        actor_kind="human",
        actor_id="private-editor-b",
        actor_provenance="browser_session",
        idempotency_key="private-edit-b",
    )
    assert second_edit.version_id == first_edit.version_id

    links = _links_for_source(page_service, published.id)
    assert {link.source_version_id for link in links} == {
        published.version_id,
        first_edit.version_id,
    }
    with page_service.session_factory() as session:
        edges = _wikilink_rows(session, workspace_id, published.id)
    assert len(edges) == 1
    assert edges[0]["weight"] == 1.0
    assert (
        _workspace_edge_version(page_service, workspace_id) == edge_version_before_edits
    )

    saved_first_edit = page_service.autosave_page(
        page_id=published.id,
        workspace_id=workspace_id,
        title=published.title,
        body_md=f"{link_body}\n\n[target again](/context?target={target.id})",
        actor_kind="human",
        actor_id="private-editor-a",
        base_version_id=first_edit.version_id,
        base_content_hash=first_edit.content_hash,
        actor_provenance="browser_session",
        idempotency_key="autosave-private-edit-a",
        expected_editing_revision=first_edit.editing_revision,
        session_version_id=first_edit.version_id,
    )
    assert saved_first_edit.version_id == first_edit.version_id
    links = _links_for_version(page_service, published.id, first_edit.version_id)
    assert len(links) == 1
    assert links[0].occurrence_count == 2
    assert (
        _workspace_edge_version(page_service, workspace_id) == edge_version_before_edits
    )

    page_service.discard_context_edit(
        page_id=published.id,
        version_id=first_edit.version_id,
        workspace_id=workspace_id,
        actor_kind="human",
        actor_id="private-editor-a",
        idempotency_key="discard-private-edit-a",
    )

    remaining_links = _links_for_source(page_service, published.id)
    assert {link.source_version_id for link in remaining_links} == {
        published.version_id
    }
    assert (
        _workspace_edge_version(page_service, workspace_id) == edge_version_before_edits
    )


def test_editing_link_sync_reconciles_rows_in_place(page_service):
    alpha = _write_page(
        page_service,
        slug="sync-alpha",
        body_md="# Alpha",
    )
    beta = _write_page(
        page_service,
        slug="sync-beta",
        body_md="# Beta",
    )
    gamma = _write_page(
        page_service,
        slug="sync-gamma",
        body_md="# Gamma",
    )
    source = _write_page(
        page_service,
        slug="sync-source",
        body_md=(
            "# Source\n\nOriginal lead [[sync-alpha]]\n\nRemove later [[sync-beta]]"
        ),
    )
    workspace_id = _workspace_id(page_service)
    editing = _stage_link_draft(
        page_service,
        source,
        workspace_id,
        actor_id="page-link-reconcile-editor",
        idempotency_key="page-link-reconcile-first-save",
    )
    before = {
        link.target_page_id: link
        for link in _links_for_version(page_service, source.id, editing.version_id)
    }
    assert set(before) == {alpha.id, beta.id}
    revision_before = _workspace_edge_version(page_service, workspace_id)

    saved = page_service.autosave_page(
        page_id=source.id,
        workspace_id=workspace_id,
        title=source.title,
        body_md=(
            "# Source\n\n"
            "Changed lead [[sync-alpha]] and [[sync-alpha|again]]\n\n"
            "New link [[sync-gamma]]"
        ),
        actor_kind="human",
        actor_id="page-link-reconcile-editor",
        base_version_id=editing.version_id,
        base_content_hash=editing.content_hash,
        actor_provenance="browser_session",
        idempotency_key="page-link-reconcile-autosave",
        expected_editing_revision=editing.editing_revision,
        session_version_id=editing.version_id,
    )

    assert saved.version_id == editing.version_id
    after = {
        link.target_page_id: link
        for link in _links_for_version(page_service, source.id, editing.version_id)
    }
    assert set(after) == {alpha.id, gamma.id}
    assert after[alpha.id].id == before[alpha.id].id
    assert after[alpha.id].created_at == before[alpha.id].created_at
    assert after[alpha.id].occurrence_count == 2
    assert "Changed lead" in (after[alpha.id].first_snippet or "")
    assert _workspace_edge_version(page_service, workspace_id) == revision_before


def test_published_title_change_preserves_semantic_graph(page_service):
    target = _write_page(
        page_service,
        slug="published-metadata-target",
        body_md="# Target",
    )
    source = _write_page(
        page_service,
        slug="published-metadata-source",
        body_md=(
            "# Source\n\n"
            "[[published-metadata-target]]\n\n"
            f"[target URL](/context?target={target.id})"
        ),
    )
    workspace_id = _workspace_id(page_service)

    def link_targets(version_id):
        return {
            (link.link_syntax, link.target_page_id, link.target_slug)
            for link in _links_for_version(page_service, source.id, version_id)
        }

    def edge_snapshot():
        with page_service.session_factory() as session:
            return session.execute(
                select(
                    EdgeProjection.id,
                    EdgeProjection.created_at,
                    EdgeProjection.last_seen_at,
                    EdgeProjection.target_id,
                    EdgeProjection.weight,
                ).where(
                    EdgeProjection.source_id == source.id,
                    EdgeProjection.edge_kind == "wikilink",
                )
            ).one()

    before_link_targets = link_targets(source.version_id)
    assert len(before_link_targets) == 2
    before_edges = edge_snapshot()
    revision_before = _workspace_edge_version(page_service, workspace_id)

    title_only = save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug=source.slug,
        title="Published Metadata Source Renamed",
        body_md=source.body_md,
        actor_kind="human",
        actor_id="published-metadata-editor",
        actor_provenance="browser_session",
        base_version_id=source.version_id,
        base_content_hash=source.content_hash,
    )

    assert title_only.title == "Published Metadata Source Renamed"
    assert title_only.version_id != source.version_id
    assert title_only.current_published_version_id == title_only.version_id
    assert link_targets(title_only.version_id) == before_link_targets
    assert edge_snapshot() == before_edges
    assert _workspace_edge_version(page_service, workspace_id) == revision_before


def test_editing_link_sync_creates_relation_when_url_target_changes(page_service):
    original = _write_page(
        page_service,
        slug="sync-reused-target",
        body_md="# Original",
    )
    source = _write_page(
        page_service,
        slug="sync-url-source",
        body_md=f"# Source\n\n[original](/context?target={original.id})",
    )
    workspace_id = _workspace_id(page_service)
    editing = _stage_link_draft(
        page_service,
        source,
        workspace_id,
        actor_id="page-link-retarget-editor",
        idempotency_key="page-link-retarget-first-save",
    )
    before_rows = _links_for_version(page_service, source.id, editing.version_id)
    assert len(before_rows) == 1
    before = before_rows[0]
    assert before.target_page_id == original.id

    original_node_id = _tree_node_id_for_page(page_service, original.id)
    with page_service.session_factory.begin() as session:
        session.get(ContextPage, original.id).slug = "sync-renamed-original"
        session.get(WorkspaceTreeNode, original_node_id).slug = "sync-renamed-original"
    replacement = _write_page(
        page_service,
        slug="sync-reused-target",
        body_md="# Replacement",
    )

    page_service.autosave_page(
        page_id=source.id,
        workspace_id=workspace_id,
        title=source.title,
        body_md=f"# Source\n\n[replacement](/context?target={replacement.id})",
        actor_kind="human",
        actor_id="page-link-retarget-editor",
        base_version_id=editing.version_id,
        base_content_hash=editing.content_hash,
        actor_provenance="browser_session",
        idempotency_key="page-link-retarget-autosave",
        expected_editing_revision=editing.editing_revision,
        session_version_id=editing.version_id,
    )

    after_rows = _links_for_version(page_service, source.id, editing.version_id)
    assert len(after_rows) == 1
    after = after_rows[0]
    assert after.target_page_id == replacement.id
    assert after.id != before.id
    assert after.created_at != before.created_at
