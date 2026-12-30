from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.models.agent import AgentPage, AgentPageVersion
from backend.models.base import Base
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextClaim,
    ContextPage,
    ContextPageVersion,
)
from backend.models.feedback import FeedbackItem
from backend.models.library import LibraryItem, LibraryItemTombstone
from backend.models.tree import WorkspaceTreeNode
from backend.models.user import User
from backend.policy.auth import ActorContext
from backend.schemas.read import WorkspaceCreateRequest
from backend.schemas.tree import TreeFolderCreateRequest
from backend.scripts.seed_dev import (
    DEFAULT_AGENT_PAGE_SLUG,
    seed_default_workspace,
)
from backend.services.context.page_service import PageService
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.services.read.domain_read import DomainReadService
from backend.services.read.okf_index import IndexCursorError, build_index_nodes
from backend.services.read_errors import (
    ReadNotFoundError,
    RejectedByPolicyError,
    ScopeDeniedError,
)
from backend.services.workspace.read import WorkspaceReadService
from backend.services.workspace.tree_read import TreeReadService
from backend.services.workspace.tree_service import (
    TreeService,
    create_tree_node,
    ensure_primary_tree_placement,
)
from backend.services.workspace.write import WorkspaceWriteService
from backend.tests.utils.context_git import configure_test_context_storage


def make_session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return configure_test_context_storage(
        sessionmaker(bind=engine, expire_on_commit=False)
    )


def _system_actor(workspace_id):
    return ActorContext(
        actor_kind="system",
        actor_id="test-system",
        scopes=("*",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def _viewer_actor(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="viewer-user",
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="viewer",
        role="viewer",
    )


def test_restricted_library_tombstones_follow_actor_visibility():
    session_factory = make_session_factory()
    library_service = LibraryService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        session.add_all(
            [
                LibraryItemTombstone(
                    workspace_id=workspace.id,
                    library_item_id=uuid4(),
                    uri="https://example.com/trusted-deleted",
                    title="Trusted deleted source",
                    trust_level_snapshot="trusted",
                ),
                LibraryItemTombstone(
                    workspace_id=workspace.id,
                    library_item_id=uuid4(),
                    uri="https://example.com/restricted-deleted",
                    title="Restricted deleted source",
                    trust_level_snapshot="restricted",
                ),
            ]
        )
        workspace_id = workspace.id

    with session_factory() as session:
        viewer_rows = library_service.list_tombstones(
            session,
            workspace_id,
            actor=_viewer_actor(workspace_id),
        )
        owner_rows = library_service.list_tombstones(
            session,
            workspace_id,
            actor=_system_actor(workspace_id),
        )

    assert {row["title"] for row in viewer_rows} == {"Trusted deleted source"}
    assert {row["title"] for row in owner_rows} == {
        "Trusted deleted source",
        "Restricted deleted source",
    }


def _editor_actor(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="editor-user",
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="editor",
        role="editor",
    )


def test_restricted_library_item_direct_id_mutation_hidden_from_editor():
    # H-03: an editor cannot read a restricted Library item, so its references
    # lookup and delete must 404 for the editor exactly like GET, while an
    # owner/system actor still operates on it.
    session_factory = make_session_factory()
    library_service = LibraryService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        [item] = _seed_library_items(session, workspace.id, 1, trust_level="restricted")
        workspace_id = workspace.id
        item_id = item.id

    editor = _editor_actor(workspace_id)
    with session_factory.begin() as session:
        with pytest.raises(ReadNotFoundError):
            library_service.list_item_references(
                session, workspace_id, item_id, actor=editor
            )
        with pytest.raises(ReadNotFoundError):
            library_service.delete_library_item(
                session,
                workspace_id,
                item_id,
                actor_kind="human",
                actor_id="editor-user",
                actor=editor,
            )

    # An owner-level actor still resolves the references (no accidental lockout).
    with session_factory() as session:
        refs = library_service.list_item_references(
            session, workspace_id, item_id, actor=_system_actor(workspace_id)
        )
        assert refs == []


def _active_persona(session, workspace_id, title, sensitivity):
    agent = AgentPage(
        workspace_id=workspace_id,
        category="persona",
        title=title,
        slug=title.lower().replace(" ", "-"),
        sensitivity=sensitivity,
        lifecycle_status="active",
    )
    session.add(agent)
    session.flush()
    version = AgentPageVersion(
        workspace_id=agent.workspace_id,
        agent_page_id=agent.id,
        version_no=1,
        body_markdown=f"# {title}",
        frontmatter={},
        actor_type="human",
        version_status="active_snapshot",
    )
    session.add(version)
    session.flush()
    agent.current_active_version_id = version.id
    return agent


def _private_agent_node(session, workspace_id, parent_id=None):
    agent = _active_persona(session, workspace_id, "Sensitive Persona", "private")
    return ensure_primary_tree_placement(
        session=session,
        workspace_id=workspace_id,
        target_kind="agent_page",
        target_id=agent.id,
        title=agent.title,
        section="agent",
        parent_id=parent_id,
        default_parent_slug="agent",
        actor_kind="human",
        actor_id="owner",
    )


def test_sensitive_agent_tree_node_archive_hidden_from_editor():
    session_factory = make_session_factory()
    tree_service = TreeService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        workspace_id = workspace.id
        node_id = _private_agent_node(session, workspace_id).id

    with session_factory.begin() as session:
        with pytest.raises(ReadNotFoundError):
            tree_service.archive_node(
                session,
                workspace_id,
                node_id,
                actor_kind="human",
                actor_id="editor-user",
                actor=_editor_actor(workspace_id),
            )

    # An owner-level actor can still archive it.
    with session_factory.begin() as session:
        tree_service.archive_node(
            session,
            workspace_id,
            node_id,
            actor_kind="human",
            actor_id="owner",
            actor=_system_actor(workspace_id),
        )


def test_folder_archive_refused_when_subtree_has_hidden_node():
    session_factory = make_session_factory()
    tree_service = TreeService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        agent_root = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace.id,
                WorkspaceTreeNode.section == "agent",
                WorkspaceTreeNode.slug == "agent",
            )
        )
        folder = create_tree_node(
            session,
            workspace_id=workspace.id,
            section="agent",
            node_kind="folder",
            parent_id=agent_root.id,
            title="Mixed Folder",
            slug="mixed-folder",
            actor_kind="human",
            actor_id="owner",
        )
        _private_agent_node(session, workspace.id, folder.id)
        workspace_id = workspace.id
        folder_id = folder.id

    with session_factory.begin() as session:
        with pytest.raises(RejectedByPolicyError):
            tree_service.archive_node(
                session,
                workspace_id,
                folder_id,
                actor_kind="human",
                actor_id="editor-user",
                actor=_editor_actor(workspace_id),
            )

    # An owner can archive the whole subtree.
    with session_factory.begin() as session:
        tree_service.archive_node(
            session,
            workspace_id,
            folder_id,
            actor_kind="human",
            actor_id="owner",
            actor=_system_actor(workspace_id),
        )


def test_audit_tree_node_target_gated_for_editor():
    from backend.models.audit import AuditEvent
    from backend.services.activity.service import _audit_target_visible

    session_factory = make_session_factory()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        node = _private_agent_node(session, workspace.id)
        event = AuditEvent(
            workspace_id=workspace.id,
            actor_kind="human",
            actor_id="owner",
            action="tree.rename",
            target_kind="workspace_tree_node",
            target_id=node.id,
            payload={"target_title": "Renamed Secret"},
        )
        session.add(event)
        session.flush()
        workspace_id = workspace.id

        assert (
            _audit_target_visible(session, event, _editor_actor(workspace_id)) is False
        )
        assert (
            _audit_target_visible(session, event, _system_actor(workspace_id)) is True
        )


def test_audit_dangling_sensitive_target_fails_closed():
    # M-01 (Codex round-2): a deleted sensitivity-bearing target must fail CLOSED
    # — the stored event_summary/payload title still holds its snapshot name.
    from backend.models.audit import AuditEvent
    from backend.services.activity.service import _audit_target_visible

    session_factory = make_session_factory()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        missing_page_id = uuid4()
        event = AuditEvent(
            workspace_id=workspace.id,
            actor_kind="human",
            actor_id="owner",
            action="context_page.updated",
            target_kind="context_page",
            target_id=missing_page_id,
            payload={"target_title": "Deleted Secret Page"},
        )
        session.add(event)
        session.flush()
        # Even an owner does not get a name we cannot re-authorize.
        assert (
            _audit_target_visible(session, event, _system_actor(workspace.id)) is False
        )


def test_guide_full_alias_includes_explanations_omitted_by_normal():
    session_factory = make_session_factory()
    workspace_service = WorkspaceReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        normal = workspace_service.guide(
            session=session, workspace_id=workspace.id, detail_level="normal"
        )
        detailed = workspace_service.guide(
            session=session, workspace_id=workspace.id, detail_level="full"
        )

    assert normal.context_page_taxonomy
    assert normal.field_explanations == {}
    assert detailed.detail_level == "detailed"
    assert detailed.field_explanations


def test_workspace_provisioning_creates_one_canonical_context_inbox():
    session_factory = make_session_factory()

    with session_factory.begin() as session:
        user = User(
            email="inbox-owner@example.com",
            password_hash="not-used",
            display_name="Inbox Owner",
        )
        session.add(user)
        session.flush()
        actor = ActorContext(
            actor_kind="human",
            actor_id=str(user.id),
            user_id=user.id,
            token_kind="session",
            provenance="browser_session",
            scopes=("*",),
            workspace_role="owner",
            role="owner",
        )
        created = WorkspaceWriteService().create_workspace(
            session=session,
            request=WorkspaceCreateRequest(
                title="Provisioned Inbox",
                slug="provisioned-inbox",
            ),
            actor=actor,
        )
        inbox_nodes = session.scalars(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == created.id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.slug == "inbox",
                WorkspaceTreeNode.visibility_status == "visible",
            )
        ).all()
        context_root = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == created.id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.slug == "context",
                WorkspaceTreeNode.visibility_status == "visible",
            )
        )

    assert context_root is not None
    assert len(inbox_nodes) == 1
    assert inbox_nodes[0].parent_id == context_root.id
    assert inbox_nodes[0].is_system_node is True
    assert inbox_nodes[0].can_have_children is True


def test_index_nodes_walk_from_context_to_a_placement_parent():
    session_factory = make_session_factory()
    tree_service = TreeService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        inbox = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace.id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.slug == "inbox",
                WorkspaceTreeNode.visibility_status == "visible",
            )
        )
        assert inbox is not None

        def folder(parent_id, title):
            return tree_service.create_folder(
                session=session,
                workspace_id=workspace.id,
                request=TreeFolderCreateRequest(
                    parent_id=parent_id,
                    section="context",
                    title=title,
                    slug=title.lower(),
                ),
                actor_kind="human",
                actor_id="00000000-0000-0000-0000-000000000010",
            )

        research = folder(inbox.id, "Research")
        notes = folder(research.id, "Notes")
        drafts = folder(research.id, "Drafts")
        root = build_index_nodes(
            session, workspace.id, actor=None, node=None, limit=20, cursor=None
        )
        # Paging: a cursor resumes the same node and cannot be replayed on another.
        first = build_index_nodes(
            session,
            workspace.id,
            actor=None,
            node=str(research.id),
            limit=1,
            cursor=None,
        )
        second = build_index_nodes(
            session,
            workspace.id,
            actor=None,
            node=str(research.id),
            limit=1,
            cursor=first["next_cursor"],
        )
        with pytest.raises(IndexCursorError):
            build_index_nodes(
                session,
                workspace.id,
                actor=None,
                node=str(inbox.id),
                limit=1,
                cursor=first["next_cursor"],
            )

    assert root["node"]["path"] == "/context"
    inbox_entry = next(c for c in root["children"] if c["node_id"] == inbox.id)
    assert inbox_entry["path"] == "/context/inbox"
    assert inbox_entry["can_have_children"] is True
    assert inbox_entry["has_children"] is True
    assert first["node"]["path"] == "/context/inbox/research"
    assert {first["children"][0]["node_id"], second["children"][0]["node_id"]} == {
        notes.id,
        drafts.id,
    }
    assert first["children_total"] == 2 and first["next_cursor"] is not None
    assert second["next_cursor"] is None


def test_tree_read_folder_only_branch_has_no_count_but_remains_expandable():
    session_factory = make_session_factory()
    tree_service = TreeReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        # Inbox starts with just the Ask Captures folder.
        inbox = session.scalar(
            select(WorkspaceTreeNode).where(WorkspaceTreeNode.slug == "inbox")
        )
        payload = tree_service.get_node(session, workspace.id, inbox.id)
        assert payload.children_count == 0
        assert payload.has_children is True

        [page] = _seed_context_pages(session, workspace.id, 1)
        ensure_primary_tree_placement(
            session=session,
            workspace_id=workspace.id,
            target_kind="context_page",
            target_id=page.id,
            title=page.title,
            section="context",
            parent_id=inbox.id,
            default_parent_slug="inbox",
            actor_kind="human",
            actor_id="owner",
        )
        assert tree_service.children_count(session, workspace.id, inbox.id) == 1


def test_library_detail_projects_markdown_artifact_type(
    media_installer_factory,
):
    session_factory = make_session_factory()
    library_service = LibraryService()
    extraction_service = ExtractionService(
        media_installer_factory=media_installer_factory
    )
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/read-source",
            title="Read Source",
            format_hint="markdown",
            raw_text="# Source\n\nBody",
        )
        extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        detail = read_service.get_library_item(
            session=session,
            workspace_id=workspace.id,
            library_item_id=registration.library_item.id,
        )

    assert detail.artifacts[0].artifact_type == "markdown"


def test_domain_read_library_hidden_when_archived(media_installer_factory):
    # Codex round-11/12: a direct GET of an archived/hidden library item (or its
    # version/artifact) must 404 like every other read lane, not re-serve the
    # stored content on a trust-only check.
    session_factory = make_session_factory()
    library_service = LibraryService()
    extraction_service = ExtractionService(
        media_installer_factory=media_installer_factory
    )
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/archived-read-source",
            title="Archived Read Source",
            format_hint="markdown",
            raw_text="# Source\n\nSensitive body",
        )
        artifact = extraction_service.extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        registration.library_item.lifecycle_status = "archived"
        session.flush()

        reads = (
            lambda: read_service.get_library_item(
                session=session,
                workspace_id=workspace.id,
                library_item_id=registration.library_item.id,
            ),
            lambda: read_service.get_library_item_version(
                session=session,
                workspace_id=workspace.id,
                version_id=registration.version.id,
            ),
            lambda: read_service.get_library_artifact(
                session=session,
                workspace_id=workspace.id,
                artifact_id=artifact.id,
            ),
        )
        for read in reads:
            with pytest.raises(ReadNotFoundError):
                read()


def test_missing_agent_draft_does_not_return_active_content():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        draft_detail = read_service.read_agent_page(
            session=session,
            workspace_id=workspace.id,
            slug=DEFAULT_AGENT_PAGE_SLUG,
            version_selector="draft",
            actor=_system_actor(workspace.id),
        )

    assert draft_detail.body_markdown is None
    assert draft_detail.version_info is None


def test_change_history_fills_missing_actor_display_name():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
    page = PageService(session_factory).write_page(
        workspace_slug="default",
        slug="read-context",
        title="Read Context",
        body_md="# Read Context\n\nBody",
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )

    with session_factory.begin() as session:
        legacy_version = session.get(ContextPageVersion, page.version_id)
        legacy_version.actor_display_name = None

        changes = read_service.list_changes(
            session=session,
            workspace_id=workspace.id,
            target_type="context_page",
            target_id=page.id,
            actor=_system_actor(workspace.id),
        )

    assert changes.versions[0].actor_display_name


def test_change_set_read_lane_hides_autosave_on_a_draft_version():
    # The viewer can read the page, but diff_ref names a private draft.
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        [page] = _seed_context_pages(session, workspace.id, 1)
        draft_version = ContextPageVersion(
            workspace_id=page.workspace_id,
            page_id=page.id,
            version_no=2,
            body_md="# Draft\n\nSecret upcoming body.",
            content_hash="leak02-draft",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="editor-user",
            version_status="draft",
            parent_version_id=page.current_published_version_id,
        )
        session.add(draft_version)
        session.flush()
        page.latest_draft_version_id = draft_version.id
        page.current_version_id = draft_version.id

        change_set = ChangeSet(
            workspace_id=workspace.id,
            reason="page.autosave.draft",
            trigger_type="page_autosave",
            actor_type="human",
            status="applied",
            risk_level="low",
        )
        session.add(change_set)
        session.flush()
        session.add(
            ChangeOperation(
                workspace_id=change_set.workspace_id,
                change_set_id=change_set.id,
                target_type="context_page",
                target_id=page.id,
                operation="metadata_patch",
                diff_summary="title -> Confidential Northwind Draft Title",
                diff_ref=f"context_page_version:{draft_version.id}",
            )
        )
        workspace_id = workspace.id
        change_set_id = change_set.id
        page_id = page.id

    viewer = _viewer_actor(workspace_id)
    owner = _system_actor(workspace_id)

    with session_factory() as session:
        # A viewer 404s -- not 403 -- so existence is not disclosed either.
        with pytest.raises(ReadNotFoundError):
            read_service.read_target(
                session=session,
                workspace_id=workspace_id,
                target_type="change_set",
                target_id=change_set_id,
                actor=viewer,
            )
        with pytest.raises(ReadNotFoundError):
            read_service.fetch_target(
                session=session,
                workspace_id=workspace_id,
                entity_id=change_set_id,
                entity_type="change_set",
                actor=viewer,
            )

        # The page itself IS visible to the viewer (has a published head) --
        # proves this isn't just an existing page-visibility gate re-firing.
        read_service.read_context_page(
            session=session,
            workspace_id=workspace_id,
            page_id=page_id,
            actor=viewer,
        )

        owner_detail = read_service.read_target(
            session=session,
            workspace_id=workspace_id,
            target_type="change_set",
            target_id=change_set_id,
            actor=owner,
        )
        assert owner_detail["reason"] == "page.autosave.draft"
        owner_fetch = read_service.fetch_target(
            session=session,
            workspace_id=workspace_id,
            entity_id=change_set_id,
            entity_type="change_set",
            actor=owner,
        )
        assert owner_fetch is not None
        assert "Confidential Northwind Draft Title" in owner_fetch["text"]


def test_actor_visible_reads_keep_drafts_and_private_agent_content_from_viewers():
    session_factory = make_session_factory()
    read_service = DomainReadService()
    page_service = PageService(session_factory)

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        published_page = ContextPage(
            workspace_id=workspace.id,
            slug="visibility-published",
            title="Visibility Published",
            page_type="overview",
            lifecycle_status="published",
        )
        draft_only_page = ContextPage(
            workspace_id=workspace.id,
            slug="visibility-draft-only",
            title="Visibility Draft Only",
            page_type="overview",
            lifecycle_status="draft",
        )
        session.add_all([published_page, draft_only_page])
        session.flush()
        published_version = ContextPageVersion(
            workspace_id=published_page.workspace_id,
            page_id=published_page.id,
            version_no=1,
            body_md="# Published\n\nViewer-visible body.",
            content_hash="a" * 64,
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="editor-user",
            version_status="published_snapshot",
        )
        pending_version = ContextPageVersion(
            workspace_id=published_page.workspace_id,
            page_id=published_page.id,
            version_no=2,
            body_md="# Pending\n\nPrivate pending body.",
            content_hash="b" * 64,
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="editor-user",
            version_status="draft",
        )
        draft_only_version = ContextPageVersion(
            workspace_id=draft_only_page.workspace_id,
            page_id=draft_only_page.id,
            version_no=1,
            body_md="# Draft only\n\nNever published.",
            content_hash="c" * 64,
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="editor-user",
            version_status="draft",
        )
        session.add_all([published_version, pending_version, draft_only_version])
        session.flush()
        published_page.current_version_id = pending_version.id
        published_page.current_published_version_id = published_version.id
        published_page.latest_draft_version_id = pending_version.id
        draft_only_page.current_version_id = draft_only_version.id
        draft_only_page.latest_draft_version_id = draft_only_version.id

        claim = ContextClaim(
            workspace_id=pending_version.workspace_id,
            page_version_id=pending_version.id,
            claim_text="Pending private claim",
            location_in_page={},
            claim_type="fact",
            confidence="high",
        )
        citation = ContextCitation(
            workspace_id=published_version.workspace_id,
            target_kind="context_page_version",
            target_id=pending_version.id,
            target_location={},
            cited_context_page_version_id=published_version.id,
            location={},
            snippet="Pending private citation",
            citation_type="context_page",
        )
        session.add_all([claim, citation])

        _active_persona(session, workspace.id, "Private Persona", "private")
        public_agent = _active_persona(
            session, workspace.id, "Public Persona With Draft", "workspace"
        )
        public_draft = AgentPageVersion(
            workspace_id=public_agent.workspace_id,
            agent_page_id=public_agent.id,
            version_no=2,
            body_markdown="# Private pending persona",
            frontmatter={},
            actor_type="human",
            version_status="draft",
        )
        session.add(public_draft)
        session.flush()
        public_agent.latest_draft_version_id = public_draft.id
        workspace_id = workspace.id
        published_page_id = published_page.id
        draft_only_page_id = draft_only_page.id
        pending_version_id = pending_version.id
        claim_id = claim.id
        citation_id = citation.id
        public_agent_id = public_agent.id

    viewer = _viewer_actor(workspace_id)
    with session_factory() as session:
        context_rows = read_service.list_context_pages(
            session=session,
            workspace_id=workspace_id,
            actor=viewer,
        ).items
        assert {row.id for row in context_rows} == {published_page_id}
        detail = read_service.read_context_page(
            session=session,
            workspace_id=workspace_id,
            page_id=published_page_id,
            actor=viewer,
        )
        assert detail.body_markdown == "# Published\n\nViewer-visible body."
        for target_type, target_id in (
            ("context_page_version", pending_version_id),
            ("context_claim", claim_id),
            ("context_citation", citation_id),
        ):
            with pytest.raises(ReadNotFoundError):
                read_service.read_target(
                    session=session,
                    workspace_id=workspace_id,
                    target_type=target_type,
                    target_id=target_id,
                    actor=viewer,
                )
        with pytest.raises(ReadNotFoundError):
            read_service.read_context_page(
                session=session,
                workspace_id=workspace_id,
                page_id=draft_only_page_id,
                actor=viewer,
            )
        agent_rows = read_service.list_agent_pages(
            session=session,
            workspace_id=workspace_id,
            actor=viewer,
        ).items
        assert {row.title for row in agent_rows} == {"Public Persona With Draft"}
        with pytest.raises(ReadNotFoundError):
            read_service.read_agent_page(
                session=session,
                workspace_id=workspace_id,
                agent_page_id=public_agent_id,
                version_selector="draft",
                actor=viewer,
            )

    assert page_service.read_page(page_id=published_page_id, actor=viewer).body_md == (
        "# Published\n\nViewer-visible body."
    )


def test_history_limits_apply_after_visibility():
    session_factory = make_session_factory()
    read_service = DomainReadService()
    base_time = datetime(2026, 7, 1, tzinfo=UTC)

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        [page] = _seed_context_pages(session, workspace.id, 1)
        published = session.get(ContextPageVersion, page.current_published_version_id)
        published.content_hash = "1" * 64
        agent = _active_persona(session, workspace.id, "Agent History", "workspace")
        # Two hidden rows fill the limit plus the pagination lookahead.
        drafts = [
            ContextPageVersion(
                workspace_id=page.workspace_id,
                page_id=page.id,
                version_no=version_no,
                body_md=f"# Draft {version_no}",
                content_hash=str(version_no) * 64,
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id="editor-user",
                version_status="draft",
            )
            for version_no in (2, 3)
        ]
        agent_drafts = [
            AgentPageVersion(
                workspace_id=agent.workspace_id,
                agent_page_id=agent.id,
                version_no=version_no,
                body_markdown=f"# Agent draft {version_no}",
                frontmatter={},
                actor_type="human",
                version_status="draft",
            )
            for version_no in (2, 3)
        ]
        session.add_all([*drafts, *agent_drafts])
        session.flush()
        agent.latest_draft_version_id = agent_drafts[-1].id

        applied = ChangeSet(
            workspace_id=workspace.id,
            reason="Visible applied change",
            trigger_type="manual",
            actor_type="human",
            status="applied",
            risk_level="low",
            created_at=base_time,
        )
        pending = ChangeSet(
            workspace_id=workspace.id,
            reason="Hidden pending change",
            trigger_type="manual",
            actor_type="human",
            status="pending_review",
            risk_level="low",
            created_at=base_time + timedelta(minutes=1),
        )
        session.add_all([applied, pending])
        session.flush()
        for change_set in (applied, pending):
            session.add(
                ChangeOperation(
                    workspace_id=workspace.id,
                    change_set_id=change_set.id,
                    target_type="context_page",
                    target_id=page.id,
                    operation="update",
                )
            )
        workspace_id = workspace.id
        page_id = page.id
        agent_id = agent.id
        published_id = page.current_published_version_id
        active_agent_id = agent.current_active_version_id
        applied_id = applied.id

    viewer = _viewer_actor(workspace_id)
    page_versions = PageService(session_factory).list_versions(
        page_id,
        limit=1,
        actor=viewer,
    )
    with session_factory() as session:
        page_history = read_service.list_changes(
            session=session,
            workspace_id=workspace_id,
            target_type="context_page",
            target_id=page_id,
            limit=1,
            actor=viewer,
        )
        agent_history = read_service.list_changes(
            session=session,
            workspace_id=workspace_id,
            target_type="agent_page",
            target_id=agent_id,
            limit=1,
            actor=viewer,
        )

    assert [entry.version_id for entry in page_versions] == [published_id]
    assert [entry.version_id for entry in page_history.versions] == [published_id]
    assert [entry.change_set_id for entry in page_history.changesets] == [applied_id]
    assert [entry.version_id for entry in agent_history.versions] == [active_agent_id]


def test_actor_visible_read_rejects_restricted_library_artifact(
    media_installer_factory,
):
    session_factory = make_session_factory()
    read_service = DomainReadService()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/restricted-read",
            title="Restricted Read",
            raw_text="# Restricted\n\nPrivate source body.",
            trust_level="restricted",
        )
        artifact = ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        workspace_id = workspace.id
        artifact_id = artifact.id

    with session_factory() as session:
        with pytest.raises(RejectedByPolicyError):
            read_service.read_target(
                session=session,
                workspace_id=workspace_id,
                target_type="library_artifact",
                target_id=artifact_id,
                actor=_viewer_actor(workspace_id),
            )


def test_restricted_library_citation_is_uniform_not_found_for_viewer():
    session_factory = make_session_factory()
    read_service = DomainReadService()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/restricted-citation",
            title="Restricted Citation",
            raw_text="# Restricted citation source",
            trust_level="restricted",
        )
        [page] = _seed_context_pages(session, workspace.id, 1)
        citation = ContextCitation(
            workspace_id=workspace.id,
            target_kind="context_page_version",
            target_id=page.current_published_version_id,
            target_location={},
            library_item_version_id=registration.version.id,
            location={},
            snippet="Restricted source",
            citation_type="raw_source",
        )
        session.add(citation)
        session.flush()
        workspace_id = workspace.id
        citation_id = citation.id

    with session_factory() as session:
        with pytest.raises(ReadNotFoundError):
            read_service.read_target(
                session=session,
                workspace_id=workspace_id,
                target_type="context_citation",
                target_id=citation_id,
                actor=_viewer_actor(workspace_id),
            )


def test_domain_read_service_rejects_missing_explicit_context_version():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        [page] = _seed_context_pages(session, workspace.id, 1)
        with pytest.raises(ReadNotFoundError):
            read_service.read_context_page(
                session=session,
                workspace_id=workspace.id,
                page_id=page.id,
                version_id=uuid4(),
            )


def test_domain_read_direct_targets_are_opaque_across_workspaces(
    media_installer_factory,
):
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        requested = seed_default_workspace(session)
        foreign = seed_default_workspace(
            session,
            slug="direct-target-foreign",
            title="Direct Target Foreign",
        )
        foreign_page = _seed_context_pages(session, foreign.id, 1)[0]
        foreign_claim = ContextClaim(
            workspace_id=foreign.id,
            page_version_id=foreign_page.current_published_version_id,
            claim_text="Foreign claim body must stay opaque",
        )
        session.add(foreign_claim)
        session.flush()
        foreign_citation = ContextCitation(
            workspace_id=foreign.id,
            target_kind="context_page_version",
            target_id=foreign_page.current_published_version_id,
            target_location={},
            cited_context_page_version_id=foreign_page.current_published_version_id,
            location={},
            snippet="Foreign citation snippet",
            citation_type="context_page",
        )
        foreign_feedback = FeedbackItem(
            workspace_id=foreign.id,
            target_type="context_page",
            target_id=foreign_page.id,
            body="Foreign feedback body must stay opaque",
        )
        session.add_all([foreign_citation, foreign_feedback])

        foreign_agent = _seed_agent_pages(session, foreign.id, 1)[0]
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=foreign.id,
            canonical_uri="https://example.com/direct-target-foreign",
            title="Foreign direct target",
            raw_text="# Foreign direct target",
        )
        foreign_artifact = ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        session.flush()

    actor = _system_actor(requested.id)
    with session_factory() as session:
        with pytest.raises(ReadNotFoundError):
            read_service.require_visible_library_item(
                session, requested.id, registration.library_item.id, actor=actor
            )
        with pytest.raises(ReadNotFoundError):
            read_service.get_library_item_version(
                session, requested.id, registration.version.id, actor=actor
            )
        with pytest.raises(ReadNotFoundError):
            read_service.get_library_artifact(
                session, requested.id, foreign_artifact.id, actor=actor
            )
        with pytest.raises(ReadNotFoundError):
            read_service.read_agent_page(
                session=session,
                workspace_id=requested.id,
                agent_page_id=foreign_agent.id,
                actor=actor,
            )
        for target_type, target_id in (
            ("context_page_version", foreign_page.current_published_version_id),
            ("context_claim", foreign_claim.id),
            ("context_citation", foreign_citation.id),
            ("feedback", foreign_feedback.id),
        ):
            with pytest.raises(ReadNotFoundError):
                read_service.read_target(
                    session=session,
                    workspace_id=requested.id,
                    target_type=target_type,
                    target_id=target_id,
                    actor=actor,
                )
        for target_type, target_id in (
            ("context_page", foreign_page.id),
            ("agent_page", foreign_agent.id),
        ):
            with pytest.raises(ReadNotFoundError):
                read_service.list_changes(
                    session=session,
                    workspace_id=requested.id,
                    target_type=target_type,
                    target_id=target_id,
                    actor=actor,
                )


def _seed_context_pages(session, workspace_id, count):
    base = datetime(2026, 1, 1, tzinfo=UTC)
    pages = []
    for index in range(count):
        page = ContextPage(
            workspace_id=workspace_id,
            slug=f"keyset-context-{index:03d}",
            title=f"Keyset Context {index:03d}",
            page_type="overview",
            lifecycle_status="published",
            updated_at=base + timedelta(minutes=index),
        )
        session.add(page)
        session.flush()
        version = ContextPageVersion(
            workspace_id=page.workspace_id,
            page_id=page.id,
            version_no=1,
            created_at=base + timedelta(minutes=index),
            body_md=f"# {page.title}\n\nPublished body.",
            content_hash=f"keyset-context-{index:03d}",
            actor_type="system",
            actor_id=None,
            created_by_actor_kind="system",
            created_by_actor_id="test-system",
            version_status="published_snapshot",
        )
        session.add(version)
        session.flush()
        page.current_version_id = version.id
        page.current_published_version_id = version.id
        pages.append(page)
    session.flush()
    return pages


def _seed_agent_pages(session, workspace_id, count):
    base = datetime(2026, 1, 1, tzinfo=UTC)
    pages = []
    for index in range(count):
        page = AgentPage(
            workspace_id=workspace_id,
            category="skill",
            title=f"Keyset Agent {index:03d}",
            slug=f"keyset-agent-{index:03d}",
            lifecycle_status="active",
            priority=index,
            updated_at=base + timedelta(minutes=index),
        )
        session.add(page)
        session.flush()
        version = AgentPageVersion(
            workspace_id=page.workspace_id,
            agent_page_id=page.id,
            version_no=1,
            body_markdown=f"# {page.title}\n\nActive body.",
            frontmatter={},
            actor_type="system",
            actor_id=None,
            version_status="active",
        )
        session.add(version)
        session.flush()
        page.current_active_version_id = version.id
        pages.append(page)
    session.flush()
    return pages


def _seed_library_items(session, workspace_id, count, *, trust_level="trusted"):
    base = datetime(2026, 1, 1, tzinfo=UTC)
    items = []
    for index in range(count):
        item = LibraryItem(
            workspace_id=workspace_id,
            connector_type="upload",
            format_hint="markdown",
            uri=f"https://example.com/keyset-{trust_level}-{index:03d}",
            title=f"Keyset Library {index:03d}",
            trust_level=trust_level,
            lifecycle_status="registered",
            updated_at=base + timedelta(minutes=index),
        )
        session.add(item)
        items.append(item)
    session.flush()
    return items


def test_list_context_pages_keyset_paginates_recency_without_overlap():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        pages = _seed_context_pages(session, workspace.id, 3)

    with session_factory() as session:
        first = read_service.list_context_pages(
            session=session, workspace_id=workspace.id, limit=2
        )
        second = read_service.list_context_pages(
            session=session,
            workspace_id=workspace.id,
            limit=2,
            cursor=first.next_cursor,
        )

    assert [item.id for item in first.items + second.items] == [
        page.id for page in reversed(pages)
    ]


def test_list_context_pages_filters_unpublished_heads_and_hides_archived_by_default():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        published_only, published_with_draft, archived_with_draft = _seed_context_pages(
            session, workspace.id, 3
        )
        archived_with_draft.lifecycle_status = "archived"
        draft_only = ContextPage(
            workspace_id=workspace.id,
            slug="draft-only",
            title="Draft Only",
            page_type="overview",
            lifecycle_status="draft",
        )
        session.add(draft_only)
        session.flush()
        saved_at = datetime(2001, 2, 3, tzinfo=UTC)
        for page in (
            published_only,
            published_with_draft,
            archived_with_draft,
            draft_only,
        ):
            draft = ContextPageVersion(
                workspace_id=workspace.id,
                page_id=page.id,
                version_no=1 if page is draft_only else 2,
                body_md=f"# {page.title}\n\nUnpublished.",
                content_hash=f"{page.slug}-draft",
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id="filter-test",
                version_status="closed" if page is published_only else "draft",
                last_saved_at=saved_at,
            )
            session.add(draft)
            if page is published_only:
                session.flush()
                page.latest_draft_version_id = draft.id
            elif page is draft_only:
                active = draft
        workspace_id = workspace.id

    actor = _system_actor(workspace_id)
    with session_factory() as session:
        with_drafts = read_service.list_context_pages(
            session=session,
            workspace_id=workspace_id,
            has_draft=True,
            actor=actor,
        )
        without_drafts = read_service.list_context_pages(
            session=session,
            workspace_id=workspace_id,
            has_draft=False,
            actor=actor,
        )
        archived = read_service.list_context_pages(
            session=session,
            workspace_id=workspace_id,
            status="archived",
            has_draft=True,
            actor=actor,
        )
        with pytest.raises(ReadNotFoundError):
            read_service.read_context_page(
                session=session,
                workspace_id=workspace_id,
                page_id=archived_with_draft.id,
                actor=actor,
            )
        with pytest.raises(ScopeDeniedError):
            read_service.list_context_pages(
                session=session,
                workspace_id=workspace_id,
                has_draft=False,
                actor=_viewer_actor(workspace_id),
            )

    assert {item.id for item in with_drafts.items} == {
        published_with_draft.id,
        draft_only.id,
    }
    selected = next(item for item in with_drafts.items if item.id == draft_only.id)
    assert selected.updated_at == saved_at
    assert selected.latest_draft_version_id == active.id
    assert {item.id for item in without_drafts.items} == {published_only.id}
    assert without_drafts.items[0].latest_draft_version_id is None
    assert {item.id for item in archived.items} == {archived_with_draft.id}


def test_list_agent_pages_orders_by_recency_keyset():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _seed_agent_pages(session, workspace.id, 2)

    with session_factory() as session:
        first = read_service.list_agent_pages(
            session=session, workspace_id=workspace.id, limit=1
        )
        second = read_service.list_agent_pages(
            session=session,
            workspace_id=workspace.id,
            limit=1,
            cursor=first.next_cursor,
        )

    assert len(second.items) == 1
    assert second.items[0].id != first.items[0].id
    assert second.has_more is False
    assert second.next_cursor is None


def test_list_agent_pages_hides_archived_by_default():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        active, archived = _seed_agent_pages(session, workspace.id, 2)
        archived.lifecycle_status = "archived"
        workspace_id = workspace.id

    actor = _system_actor(workspace_id)
    with session_factory() as session:
        current = read_service.list_agent_pages(
            session=session,
            workspace_id=workspace_id,
            actor=actor,
        )
        archived_only = read_service.list_agent_pages(
            session=session,
            workspace_id=workspace_id,
            lifecycle_status="archived",
            actor=actor,
        )
        with pytest.raises(ReadNotFoundError):
            read_service.read_agent_page(
                session=session,
                workspace_id=workspace_id,
                agent_page_id=archived.id,
                actor=actor,
            )

    current_ids = {item.id for item in current.items}
    assert active.id in current_ids
    assert archived.id not in current_ids
    assert {item.id for item in archived_only.items} == {archived.id}


def test_list_library_items_keyset_total_and_has_more():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _seed_library_items(session, workspace.id, 2)

    with session_factory() as session:
        first = read_service.list_library_items(
            session=session, workspace_id=workspace.id, limit=1
        )
        assert first.total == 2
        assert first.has_more is True
        second = read_service.list_library_items(
            session=session,
            workspace_id=workspace.id,
            limit=1,
            cursor=first.next_cursor,
        )

    assert len(second.items) == 1
    assert second.has_more is False
    assert second.next_cursor is None


def test_list_library_items_restricted_total_excludes_hidden_count():
    session_factory = make_session_factory()
    read_service = DomainReadService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _seed_library_items(session, workspace.id, 1)
        _seed_library_items(session, workspace.id, 1, trust_level="restricted")

    with session_factory() as session:
        filtered = read_service.list_library_items(
            session=session,
            workspace_id=workspace.id,
            exclude_trust_levels={"restricted"},
        )

    assert filtered.total == 1
    assert [item.trust_level for item in filtered.items] == ["trusted"]
