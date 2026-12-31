"""Read, tree and projection regressions."""

import importlib.util
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.base import Base
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextPage,
    ContextPageVersion,
    EdgeProjection,
)
from backend.models.delegated_task import ClientDelegatedTask
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.schemas.tree import TreeFolderCreateRequest, TreeMoveRequest
from backend.services.agent.delegated_tasks import produce_folder_summary_tasks
from backend.services.context.public_page_exposure import grant_public_page_exposure
from backend.services.entity_ref import EntityKind
from backend.services.graph.service import GraphService
from backend.services.indexing.edge_registry import (
    rebuild_edge_projection,
    refresh_page_edge_projection,
)
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.services.read.temporal_read import (
    publish_timeline,
    resolve_version_as_of,
    what_changed,
)
from backend.services.read_errors import (
    DuplicateSlugError,
    RejectedByPolicyError,
)
from backend.services.workspace.tree_read import TreeReadService
from backend.services.workspace.tree_service import (
    TreeService,
    create_tree_node,
    ensure_primary_tree_placement,
)
from backend.tests.conftest import (
    authenticate_test_client,
    authenticate_test_client_in_workspace,
)
from backend.tests.utils.context_git import save_then_publish

pytestmark = pytest.mark.integration

KST = timezone(timedelta(hours=9))


def _workspace_id(session):
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _actor(role):
    return ActorContext(
        actor_kind="human",
        actor_id=str(uuid4()),
        token_kind="session",
        scopes=(),
        workspace_role=role,
    )


def _seed_library_artifact(
    session, workspace_id, media_installer_factory, *, trust_level="normal"
):
    registration = LibraryService().register_library_item(
        session=session,
        workspace_id=workspace_id,
        canonical_uri="https://example.com/cited-source",
        title="Cited Source",
        format_hint="markdown",
        trust_level=trust_level,
        raw_text="Source text.",
    )
    artifact = ExtractionService(
        media_installer_factory=media_installer_factory
    ).extract_library_item_version(
        session=session, library_item_version_id=registration.version.id
    )
    return registration.library_item, artifact


def _cite_artifact(session, page, artifact):
    assert page.current_published_version_id is not None
    from backend.models.document_reference import ContextCitationPublication

    # These legacy-evidence regressions model a pre-migration published head.
    # A v1 publication would register its complete immutable citation set.
    marker = session.get(ContextCitationPublication, page.current_published_version_id)
    if marker is not None:
        session.delete(marker)
        session.flush()
    citation = ContextCitation(
        workspace_id=page.workspace_id,
        target_kind="context_page_whole",
        target_id=page.current_published_version_id,
        citation_type="derived_artifact",
        library_artifact_id=artifact.id,
        snippet="Source text.",
    )
    session.add(citation)
    session.flush()


def _context_root(session, workspace_id):
    return session.scalar(
        select(WorkspaceTreeNode).where(
            WorkspaceTreeNode.workspace_id == workspace_id,
            WorkspaceTreeNode.section == "context",
            WorkspaceTreeNode.slug == "context",
            WorkspaceTreeNode.parent_id.is_(None),
        )
    )


def _folder(tree, session, workspace_id, parent_id, title):
    return tree.create_folder(
        session=session,
        workspace_id=workspace_id,
        request=TreeFolderCreateRequest(
            parent_id=parent_id, section="context", title=title
        ),
        actor_kind="human",
        actor_id="tester",
    )


def _primary_node(session, page_id):
    return session.scalar(
        select(WorkspaceTreeNode).where(
            WorkspaceTreeNode.target_kind == "context_page",
            WorkspaceTreeNode.target_id == page_id,
        )
    )


_TEMPORAL_EPOCH = datetime(2020, 1, 1, tzinfo=UTC)


def _at(seconds):
    return _TEMPORAL_EPOCH + timedelta(seconds=seconds)


def _pin_version_times(
    session_factory,
    page_id,
    version_id,
    created_at,
):
    # Production history uses wall-clock ChangeSet timestamps; clock steps
    # can reorder or omit events. These tests supply an explicit chronology,
    # not a guarantee of production clock-step safety.
    with session_factory.begin() as session:
        version = session.get(ContextPageVersion, version_id)
        assert version is not None and version.page_id == page_id
        rows = session.execute(
            select(ChangeOperation, ChangeSet)
            .join(ChangeSet, ChangeOperation.change_set_id == ChangeSet.id)
            .where(
                ChangeOperation.target_type == "context_page",
                ChangeOperation.target_id == page_id,
                ChangeOperation.diff_ref == f"context_page_version:{version_id}",
                ChangeOperation.operation.in_(
                    ("create_draft", "create", "update", "publish")
                ),
            )
        ).all()
        assert rows
        version.created_at = created_at
        for operation, change_set in rows:
            change_set.created_at = created_at
            operation.created_at = created_at


def _pin_archive_time(session_factory, page_id, archived_at):
    with session_factory.begin() as session:
        operation, change_set = session.execute(
            select(ChangeOperation, ChangeSet)
            .join(ChangeSet, ChangeOperation.change_set_id == ChangeSet.id)
            .where(
                ChangeOperation.target_type == "context_page",
                ChangeOperation.target_id == page_id,
                ChangeOperation.operation == "archive",
            )
        ).one()
        change_set.created_at = archived_at
        operation.created_at = archived_at


def _write_page(page_service, slug, title, *, parent_id=None):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=f"# {title}\n\nBody.",
        actor_kind="human",
        actor_id="tester",
        placement_parent_node_id=parent_id,
        actor_provenance="browser_session",
    )


def test_duplicate_citations_aggregate_into_one_weighted_edge(
    session_factory, page_service, media_installer_factory
):
    payload = _write_page(page_service, "cite-dup", "Cite Dup")
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        page = session.get(ContextPage, payload.id)
        item, artifact = _seed_library_artifact(
            session, workspace_id, media_installer_factory
        )
        _cite_artifact(session, page, artifact)
        _cite_artifact(session, page, artifact)
        refresh_page_edge_projection(session, workspace_id, page.id)
        edges = session.scalars(
            select(EdgeProjection).where(
                EdgeProjection.edge_kind == "citation_source",
                EdgeProjection.source_id == page.id,
            )
        ).all()
        assert len(edges) == 1
        assert edges[0].weight == 2.0
        neighbors = GraphService().neighbors(
            session,
            workspace_id,
            kind=EntityKind.CONTEXT_PAGE.value,
            entity_id=page.id,
            actor=_actor("viewer"),
            edge_kinds=("citation_source",),
            direction="out",
        )
        assert [n.title for n in neighbors] == ["Cited Source"]
        assert (
            neighbors[0].stable_url
            == f"/workspaces/{workspace_id}/library/items/{item.id}"
        )
        counts = rebuild_edge_projection(
            session, workspace_id, usage_signals_enabled=True
        )
        assert counts["citation_source"] == 1


def test_restricted_citation_source_hidden_from_viewer(
    session_factory, page_service, media_installer_factory
):
    payload = _write_page(page_service, "cite-restricted", "Cite Restricted")
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        page = session.get(ContextPage, payload.id)
        _item, artifact = _seed_library_artifact(
            session, workspace_id, media_installer_factory, trust_level="restricted"
        )
        _cite_artifact(session, page, artifact)
        refresh_page_edge_projection(session, workspace_id, page.id)
        neighbors = GraphService().neighbors(
            session,
            workspace_id,
            kind=EntityKind.CONTEXT_PAGE.value,
            entity_id=page.id,
            actor=_actor("viewer"),
            edge_kinds=("citation_source",),
        )
        assert neighbors == []


def test_as_of_and_since_convert_timezone_aware_inputs(session_factory, page_service):
    # Explicit chronology; production clock-step semantics remain unresolved.
    before = _at(10)
    payload = _write_page(page_service, "tz-page", "TZ Page")
    _pin_version_times(session_factory, payload.id, payload.version_id, _at(20))
    after = _at(30)
    with session_factory() as session:
        page = session.get(ContextPage, payload.id)
        # same instants expressed in +09:00 must resolve identically; the
        # old offset-strip made `before` look 9h later and resolve the page
        assert resolve_version_as_of(session, page, before.astimezone(KST)) is None
        resolved = resolve_version_as_of(session, page, after.astimezone(KST))
        assert resolved is not None
        entries, _ = what_changed(
            session,
            page.workspace_id,
            since=before.astimezone(KST),
            actor=None,
        )
        assert any(entry.page_id == page.id for entry in entries)
        entries_after, _ = what_changed(
            session,
            page.workspace_id,
            since=after.astimezone(KST),
            actor=None,
        )
        assert not any(entry.page_id == page.id for entry in entries_after)


def _two_versions(page_service, slug, title):
    v1 = _write_page(page_service, slug, title)
    v2 = save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md="# RT\n\nVersion two.",
        actor_kind="human",
        actor_id="tester",
        base_version_id=v1.version_id,
        base_content_hash=v1.content_hash,
        actor_provenance="browser_session",
    )
    return v1, v2


def test_restore_version_does_not_poison_the_publish_timeline(
    session_factory, page_service
):
    v1, v2 = _two_versions(page_service, "restore-timeline", "Restore Timeline")
    _pin_version_times(session_factory, v1.id, v1.version_id, _at(10))
    _pin_version_times(session_factory, v2.id, v2.version_id, _at(20))
    since = _at(30)
    restored = page_service.restore_version(
        page_id=v2.id,
        version_id=v1.version_id,
        actor_kind="human",
        actor_id="tester",
        actor_provenance="browser_session",
    )
    _pin_version_times(session_factory, restored.id, restored.version_id, _at(40))
    with session_factory() as session:
        page = session.get(ContextPage, v2.id)
        # Restoring creates a new published commit from the selected snapshot.
        resolved = resolve_version_as_of(session, page, _at(50))
        assert resolved is not None
        assert resolved.id == page.current_published_version_id
        entries, _ = what_changed(session, page.workspace_id, since=since, actor=None)
        assert any(entry.page_id == page.id for entry in entries)
        # the timeline itself carries only real publish instants
        timeline = publish_timeline(session, page.id)
        assert [e.version_id for e in timeline] == [
            v1.version_id,
            v2.version_id,
            restored.version_id,
        ]


def test_what_changed_hides_archived_never_published_page(
    session_factory,
):
    from backend.schemas.context_write import WriteDraftRequest
    from backend.services.context.write_service import ContextWriteService

    since = _at(0)
    tree = TreeService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        created = ContextWriteService().write_draft(
            session=session,
            workspace_id=workspace_id,
            request=WriteDraftRequest(
                title="Secret Draft",
                page_type="concept",
                body_markdown="# Secret\n\nNever published.",
                reason="draft only",
            ),
            actor_kind="human",
            actor_id="tester",
            actor_role="owner",
        )
        node = _primary_node(session, created.page_id)
        tree.archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=node.id,
            actor_kind="human",
            actor_id="tester",
        )
        page_id = created.page_id
    _pin_version_times(session_factory, page_id, created.draft_version_id, _at(10))
    _pin_archive_time(session_factory, page_id, _at(20))

    with session_factory() as session:
        workspace_id = _workspace_id(session)
        viewer_entries, _ = what_changed(
            session, workspace_id, since=since, actor=_actor("viewer")
        )
        editor_entries, _ = what_changed(
            session, workspace_id, since=since, actor=_actor("editor")
        )
    assert not any(entry.page_id == page_id for entry in viewer_entries)
    archived = [e for e in editor_entries if e.page_id == page_id]
    assert [e.change_kind for e in archived] == ["archived"]


def test_page_move_refreshes_tree_edges_without_reindex(session_factory, page_service):
    payload = _write_page(page_service, "edge-move", "Edge Move")
    tree = TreeService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        folder = _folder(tree, session, workspace_id, root.id, "Edge Dest")
        ensure_primary_tree_placement(
            session=session,
            workspace_id=workspace_id,
            target_kind="context_page",
            target_id=payload.id,
            title="Edge Move",
            slug="edge-move",
            section="context",
            parent_id=folder.id,
            default_parent_slug="inbox",
            actor_kind="human",
            actor_id="tester",
            move_existing=True,
        )
        parents = GraphService().neighbors(
            session,
            workspace_id,
            kind=EntityKind.CONTEXT_PAGE.value,
            entity_id=payload.id,
            actor=None,
            edge_kinds=("tree",),
            direction="in",
        )
        assert [p.id for p in parents] == [folder.id]


def test_write_draft_revives_page_under_archived_folder(session_factory, page_service):
    from backend.schemas.context_write import WriteDraftRequest
    from backend.services.context.write_service import ContextWriteService

    tree = TreeService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        folder = _folder(tree, session, workspace_id, root.id, "Doomed Folder")
        folder_id = folder.id
    payload = _write_page(
        page_service,
        "revive-under-archived",
        "Revive Under Archived",
        parent_id=folder_id,
    )
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        tree.archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=folder_id,
            actor_kind="human",
            actor_id="tester",
        )
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        # the stale placement pointer must not reject the rewrite — the
        # revive lands under the section default instead (A-3 semantics)
        created = ContextWriteService().write_draft(
            session=session,
            workspace_id=workspace_id,
            request=WriteDraftRequest(
                title="Revive Under Archived",
                page_type="concept",
                body_markdown="# RUA\n\nRewritten.",
                reason="rewrite after folder archive",
            ),
            actor_kind="human",
            actor_id="tester",
            actor_role="owner",
        )
        assert created.page_id == payload.id
        node = _primary_node(session, payload.id)
        assert node.visibility_status == "visible"
        assert node.parent_id != folder_id


def test_move_folder_duplicate_slug_conflicts_cleanly(session_factory):
    tree = TreeService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        left = _folder(tree, session, workspace_id, root.id, "Docs Left")
        _folder(tree, session, workspace_id, root.id, "Shared Name")
        docs_b = _folder(tree, session, workspace_id, left.id, "Shared Name")
        with pytest.raises(DuplicateSlugError):
            tree.move_node(
                session=session,
                workspace_id=workspace_id,
                request=TreeMoveRequest(
                    node_id=docs_b.id,
                    new_parent_id=root.id,
                    reason="collide",
                ),
                actor_kind="human",
                actor_id="tester",
            )


def test_move_under_archived_parent_rejected(session_factory):
    tree = TreeService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        dead = _folder(tree, session, workspace_id, root.id, "Dead Parent")
        mover = _folder(tree, session, workspace_id, root.id, "Mover")
        tree.archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=dead.id,
            actor_kind="human",
            actor_id="tester",
        )
        with pytest.raises(RejectedByPolicyError):
            tree.move_node(
                session=session,
                workspace_id=workspace_id,
                request=TreeMoveRequest(
                    node_id=mover.id,
                    new_parent_id=dead.id,
                    reason="into the void",
                ),
                actor_kind="human",
                actor_id="tester",
            )


def test_restricted_artifact_ref_node_invisible_to_viewer(
    session_factory, media_installer_factory
):
    reader = TreeReadService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        item, artifact = _seed_library_artifact(
            session, workspace_id, media_installer_factory, trust_level="restricted"
        )
        item_id, artifact_id = item.id, artifact.id
    with session_factory() as session:
        workspace_id = _workspace_id(session)
        viewer_kinds = {
            (node.target_kind, node.target_id)
            for node in reader.list_tree_data(
                session=session,
                workspace_id=workspace_id,
                actor=_actor("viewer"),
            ).nodes
        }
    # neither the restricted item nor its artifact ref (which would name it
    # via breadcrumb) may surface
    assert ("library_item", item_id) not in viewer_kinds
    assert ("library_artifact", artifact_id) not in viewer_kinds


def test_breadcrumbs_never_name_invisible_ancestors(session_factory):
    """Ancestor closure: a visible node under an invisible parent is dropped
    entirely — no orphan whose breadcrumb walks the hidden ancestor."""
    from backend.tests.integration.test_tree_projection import (
        _seed_draft_only_page,
    )

    reader = TreeReadService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        draft_page = _seed_draft_only_page(session, workspace_id)
        draft_node = _primary_node(session, draft_page.id)
        create_tree_node(
            session,
            workspace_id=workspace_id,
            section="context",
            node_kind="folder",
            parent_id=draft_node.id,
            title="Under Draft",
            slug="under-draft",
            actor_kind="human",
            actor_id="tester",
        )
    with session_factory() as session:
        workspace_id = _workspace_id(session)
        viewer_nodes = reader.list_tree_data(
            session=session, workspace_id=workspace_id, actor=_actor("viewer")
        ).nodes
        editor_nodes = reader.list_tree_data(
            session=session, workspace_id=workspace_id, actor=_actor("editor")
        ).nodes
    viewer_titles = {node.title for node in viewer_nodes}
    assert "Under Draft" not in viewer_titles
    assert "A9 Draft Only" not in viewer_titles
    assert "Under Draft" in {node.title for node in editor_nodes}


def test_viewer_include_archived_degrades_to_visible_tree(page_service):
    tree = TreeService()
    with page_service.session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        folder = _folder(tree, session, workspace_id, root.id, "Archived Secret")
        tree.archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=folder.id,
            actor_kind="human",
            actor_id="tester",
        )
    client = _llms_app(page_service)
    authenticate_test_client_in_workspace(
        client, page_service.session_factory, role="viewer"
    )
    response = client.get(
        f"/api/v1/workspaces/{workspace_id}/tree",
        params={"section": "context", "include_archived": "true"},
    )
    assert response.status_code == 200
    nodes = response.json()["data"]["nodes"]
    assert all(node["visibility_status"] == "visible" for node in nodes)
    assert "Archived Secret" not in {node["title"] for node in nodes}


# --- C1 m6: migration dedupes legacy duplicate folder slugs -------------------


def test_migration_dedupe_renames_duplicate_visible_folder_slugs():
    spec = importlib.util.spec_from_file_location(
        "migration_efcbcf724889",
        Path("backend/migrations/versions/v0_1/efcbcf724889_core_schema.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = create_engine("sqlite+pysqlite:///:memory:")
    table = WorkspaceTreeNode.__table__
    Base.metadata.create_all(engine, tables=[table])
    workspace_id, parent_id = uuid4(), uuid4()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX workspace_tree_node_folder_slug_uniq")
        # Reserve the genuine dup-2 before renaming the second dup.
        connection.execute(
            table.insert().values(
                workspace_id=workspace_id,
                section="context",
                node_kind="folder",
                title="Folder",
                primary_placement=False,
            ),
            [
                dict(slug="dup", sort_key="0001", parent_id=parent_id),
                dict(slug="dup", sort_key="0002", parent_id=parent_id),
                dict(slug="dup-2", sort_key="0003", parent_id=parent_id),
                dict(slug="dup", sort_key="0004", parent_id=None),
            ],
        )
        module._dedupe_visible_folder_slugs(connection)
        by_sort = dict(connection.execute(select(table.c.sort_key, table.c.slug)).all())
    assert by_sort["0003"] == "dup-2"
    assert by_sort["0001"] == "dup"
    assert by_sort["0002"] not in ("dup", "dup-2")
    # NULL-parent group is independent — its 'dup' is untouched
    assert by_sort["0004"] == "dup"


def test_folder_summary_dismissal_expires_when_gap_resolves(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        folder_id = _folder(
            TreeService(), session, workspace_id, root.id, "Recon Folder"
        ).id
        for index in range(10):
            create_tree_node(
                session,
                workspace_id=workspace_id,
                section="context",
                node_kind="folder",
                parent_id=folder_id,
                title=f"Recon Child {index}",
                slug=f"recon-child-{index}",
                actor_kind="human",
                actor_id="tester",
            )

    open_task = select(ClientDelegatedTask).where(
        ClientDelegatedTask.target_id == folder_id,
        ClientDelegatedTask.status.in_(("pending", "dismissed")),
    )
    with session_factory.begin() as session:
        produce_folder_summary_tasks(session, workspace_id)
        session.scalar(open_task).status = "dismissed"
    with session_factory.begin() as session:
        assert produce_folder_summary_tasks(session, workspace_id) == 0
        session.get(WorkspaceTreeNode, folder_id).nav_summary = "Authored summary."
    with session_factory.begin() as session:
        assert produce_folder_summary_tasks(session, workspace_id) == 0
        assert session.scalar(open_task) is None
        session.get(WorkspaceTreeNode, folder_id).nav_summary = None
    with session_factory.begin() as session:
        assert produce_folder_summary_tasks(session, workspace_id) == 1


def test_direct_write_produces_page_meta_refresh(session_factory, page_service):
    payload = _write_page(page_service, "rest-q2", "Rest Q2")
    with session_factory() as session:
        tasks = session.scalars(
            select(ClientDelegatedTask).where(
                ClientDelegatedTask.target_id == payload.id
            )
        ).all()
    assert [task.task_type for task in tasks] == ["page_meta_refresh"]
    assert tasks[0].fingerprint == str(payload.version_id)


def test_bundle_hash_stable_across_draft_only_edits(session_factory, page_service):
    from backend.schemas.context_write import WriteDraftRequest
    from backend.services.context.write_service import ContextWriteService
    from backend.services.read.okf import render_workspace_bundle_markdown

    _write_page(page_service, "hash-stable", "Hash Stable")

    def cache_keys(session):
        return [
            render_workspace_bundle_markdown(
                session, workspace_id, actor=actor, workspace_slug="default"
            )[1:]
            for actor in (None, _actor("editor"))
        ]

    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        before = cache_keys(session)
        ContextWriteService().write_draft(
            session=session,
            workspace_id=workspace_id,
            request=WriteDraftRequest(
                title="Hash Stable",
                page_type="concept",
                body_markdown="# HS\n\nInvisible draft edit.",
                reason="draft edit",
            ),
            actor_kind="human",
            actor_id="tester",
            actor_role="owner",
        )
    with session_factory() as session:
        assert cache_keys(session) == before


def test_tree_payload_carries_heuristic_auto_summary(session_factory, page_service):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        root = _context_root(session, workspace_id)
        folder_id = _folder(
            TreeService(), session, workspace_id, root.id, "Auto Folder"
        ).id
    _write_page(page_service, "auto-child", "Auto Child", parent_id=folder_id)
    with session_factory() as session:
        nodes = (
            TreeReadService()
            .list_tree_data(session, workspace_id, actor=_actor("editor"))
            .nodes
        )
    folder_payload = next(node for node in nodes if node.id == folder_id)
    assert "Auto Child" in folder_payload.nav_summary_auto


def test_ask_section_nodes_do_not_project_tree_edges(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        ask_root = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace_id,
                WorkspaceTreeNode.section == "ask",
                WorkspaceTreeNode.parent_id.is_(None),
            )
        )
        node = create_tree_node(
            session,
            workspace_id=workspace_id,
            section="ask",
            node_kind="folder",
            parent_id=ask_root.id,
            title="What is the secret question?",
            slug="ask-day",
            actor_kind="human",
            actor_id="tester",
        )
        rebuild_edge_projection(session, workspace_id, usage_signals_enabled=True)
        assert (
            session.scalar(
                select(EdgeProjection.id).where(
                    EdgeProjection.edge_kind == "tree",
                    EdgeProjection.target_id == node.id,
                )
            )
            is None
        )


def _llms_app(page_service, **settings_overrides):
    return TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
                **settings_overrides,
            ),
            page_service=page_service,
        )
    )


def test_llms_txt_excludes_archived_public_pages(page_service, session_factory):
    published = _write_page(page_service, "llms-live", "LLMS Live")
    doomed = _write_page(page_service, "llms-archived", "LLMS Archived")
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        session.get(Workspace, workspace_id).visibility = "public"
        for page_id in (published.id, doomed.id):
            page = session.get(ContextPage, page_id)
            grant_public_page_exposure(
                page,
                scope="indexed_web",
                version_id=page.current_published_version_id,
            )
        node = _primary_node(session, doomed.id)
        TreeService().archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=node.id,
            actor_kind="human",
            actor_id="tester",
        )
    client = _llms_app(page_service, public_base_url="https://wiki.example.com")
    body = client.get("/llms.txt").text
    assert "https://wiki.example.com/api/v1/public/w/default/pages/llms-live" in body
    assert "http://testserver" not in body
    assert "llms-archived" not in body


def test_index_preview_renders_agent_section_folder(page_service, session_factory):
    from backend.models.agent import AgentPage

    client = _llms_app(page_service)
    workspace_id = UUID(
        authenticate_test_client_in_workspace(
            client, session_factory, email="agent-preview@example.com"
        )
    )
    with session_factory.begin() as session:
        session.get(Workspace, workspace_id).labs_policy = {"agent_enabled": True}
        guide_folder_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.workspace_id == workspace_id,
                WorkspaceTreeNode.section == "agent",
                WorkspaceTreeNode.slug == "agent_guide",
            )
        )
        agent_page_id = session.scalar(
            select(AgentPage.id).where(AgentPage.workspace_id == workspace_id)
        )
    response = client.get(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{guide_folder_id}/index-preview"
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    # The UI links the same rows by browser route; refs stay in the text only.
    [entry] = data["entries"]
    assert entry["kind"] == "agent"
    assert entry["id"] == str(agent_page_id)
    assert entry["href"] == f"/workspaces/{workspace_id}/agent/pages/{agent_page_id}"
    assert f"](dtxwiki://index/agent/{agent_page_id})" in data["markdown"]


def _agent_page(session, workspace_id, *, category, title, slug, body, active):
    from backend.models.agent import AgentPage, AgentPageVersion

    page = AgentPage(
        workspace_id=workspace_id,
        category=category,
        title=title,
        slug=slug,
        lifecycle_status="active" if active else "draft",
    )
    session.add(page)
    session.flush()
    version = AgentPageVersion(
        workspace_id=workspace_id,
        agent_page_id=page.id,
        version_no=1,
        body_markdown=body,
        actor_type="human",
        version_status="active_snapshot" if active else "draft",
    )
    session.add(version)
    session.flush()
    if active:
        page.current_active_version_id = version.id
    else:
        page.latest_draft_version_id = version.id
    from backend.services.indexing.fts5 import sync_agent_page_doc_sources

    sync_agent_page_doc_sources(session, page)
    return page


def test_agent_search_lane_gates_drafts_and_sensitive_categories(
    session_factory,
):
    from backend.services.search.service import SearchService

    search_service = SearchService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        _agent_page(
            session,
            workspace_id,
            category="skill",
            title="Draft Skill",
            slug="draft-skill",
            body="zebra-draft-needle secret draft body",
            active=False,
        )
        _agent_page(
            session,
            workspace_id,
            category="memory",
            title="Team Memory",
            slug="team-memory",
            body="zebra-memory-needle remembered fact",
            active=True,
        )

        def titles(query, actor):
            results = search_service.search(
                session=session,
                workspace_id=workspace_id,
                query=query,
                scope="agent_page",
                actor=actor,
            )
            return {result.title for result in results.ranked_results}

        # draft body: invisible to viewers/anonymous, visible to editors
        assert titles("zebra-draft-needle", None) == set()
        assert titles("zebra-draft-needle", _actor("viewer")) == set()
        assert titles("zebra-draft-needle", _actor("editor")) == {"Draft Skill"}
        # sensitive category (memory): owner-only, mirroring resources
        assert titles("zebra-memory-needle", _actor("editor")) == set()
        assert titles("zebra-memory-needle", _actor("owner")) == {"Team Memory"}


def test_get_node_gates_sensitive_targets_for_viewer(session_factory):
    from backend.services.read_errors import ReadNotFoundError

    reader = TreeReadService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        node_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.workspace_id == workspace_id,
                WorkspaceTreeNode.section == "agent",
                WorkspaceTreeNode.target_kind == "agent_page",
            )
        )
        assert reader.get_node(session, workspace_id, node_id, actor=_actor("owner"))
        with pytest.raises(ReadNotFoundError):
            reader.get_node(session, workspace_id, node_id, actor=_actor("viewer"))


def test_sensitive_agent_page_body_is_owner_gated_on_rest(page_service):
    """Labs Agent metadata and bodies require workspace administration on REST."""
    from backend.models.user import User
    from backend.policy.rbac import grant_workspace_membership

    owner_client = _llms_app(page_service)
    ws_id = authenticate_test_client_in_workspace(
        owner_client,
        page_service.session_factory,
    )
    with page_service.session_factory.begin() as session:
        session.get(Workspace, UUID(ws_id)).labs_policy = {"agent_enabled": True}
        persona_id = _agent_page(
            session,
            UUID(ws_id),
            category="persona",
            title="Public Persona",
            slug="public-persona",
            body="# Public Persona\n\nBody.",
            active=True,
        ).id
    pages = f"/api/v1/workspaces/{ws_id}/agent/pages"
    guide_id = owner_client.get(f"{pages}?category=agent_guide").json()["data"][0]["id"]
    assert owner_client.get(f"{pages}/{guide_id}").status_code == 200

    viewer_client = TestClient(owner_client.app)
    authenticate_test_client(viewer_client, email="s3-body-viewer@example.com")
    with page_service.session_factory.begin() as session:
        viewer_user = session.scalar(
            select(User).where(User.email == "s3-body-viewer@example.com")
        )
        grant_workspace_membership(
            session=session,
            user_id=viewer_user.id,
            workspace_id=UUID(ws_id),
            role="viewer",
        )
    # Labs Agent is administrator-only, including ordinary personas.
    assert viewer_client.get(pages).status_code == 403
    assert viewer_client.get(f"{pages}/{persona_id}").status_code == 403
