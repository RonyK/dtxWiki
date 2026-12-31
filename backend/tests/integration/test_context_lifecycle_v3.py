from importlib import import_module
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from backend.models.context import ContextPage, ContextPageVersion
from backend.policy.auth import ActorContext
from backend.services.read.domain_read import DomainReadService
from backend.tests.utils.context_git import save_then_publish, seed_published_snapshot

ACTOR_ID = "00000000-0000-0000-0000-000000000010"


def _actor(workspace_id: UUID, role: str) -> ActorContext:
    return ActorContext(
        actor_kind="human",
        actor_id=f"{role}-user",
        token_kind="session",
        scopes=("read", "audit-read"),
        workspace_id=workspace_id,
        workspace_role=role,
        role=role,
    )


def _published_page(page_service, *, slug: str):
    title = slug.replace("-", " ").title()
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=f"# {title}\n\nv1",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )


def _draft_from_published(page_service, published):
    draft = page_service.begin_context_edit(
        page_id=published.id,
        workspace_id=published.workspace_id,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        idempotency_key=f"begin-{uuid4()}",
        from_version_id=published.version_id,
    )
    return page_service.autosave_page(
        page_id=published.id,
        workspace_id=published.workspace_id,
        title=published.title,
        body_md=f"{published.body_md}\n\ndraft",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        base_version_id=draft.version_id,
        base_content_hash=draft.content_hash,
        expected_editing_revision=draft.editing_revision,
        session_version_id=draft.version_id,
        idempotency_key=f"save-{uuid4()}",
    )


def test_core_schema_migration_normalizes_only_same_page_published_pointer_lineage(
    page_service,
):
    first = _published_page(page_service, slug="migration-lifecycle")
    current = save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug="migration-lifecycle",
        title="Migration Lifecycle",
        body_md="# Migration Lifecycle\n\ncurrent",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        base_version_id=first.version_id,
        base_content_hash=first.content_hash,
    )
    orphan = _published_page(page_service, slug="migration-orphan")
    migration = import_module(
        "backend.migrations.revision_modules.v0_1.efcbcf724889_core_schema.workspace_schema"
    )

    with page_service.session_factory.begin() as session:
        old_row = session.get(ContextPageVersion, first.version_id)
        current_row = session.get(ContextPageVersion, current.version_id)
        orphan_page = session.get(ContextPage, orphan.id)
        orphan_row = session.get(ContextPageVersion, orphan.version_id)
        assert old_row and current_row and orphan_page and orphan_row
        session.execute(text("DROP INDEX uq_cpv_current_published_per_page"))
        old_row.version_status = "published_snapshot"
        old_row.graph_status = "branched"
        current_row.version_status = "superseded_snapshot"
        current_row.graph_status = "branched"
        current_page = session.get(ContextPage, current.id)
        assert current_page is not None
        current_page.latest_draft_version_id = current_row.id
        orphan_page.current_published_version_id = None
        orphan_page.current_version_id = None
        orphan_row.version_status = "published_snapshot"
        session.flush()

        counts = migration._context_history_preflight_counts(session.connection())
        assert counts["published_without_head"] == 1
        with pytest.raises(RuntimeError):
            migration._assert_context_history_preflight(session.connection())

        migration._normalize_context_history(session.connection())
        session.expire_all()

        assert old_row.version_status == "superseded_snapshot"
        assert old_row.graph_status == "linear"
        assert current_row.version_status == "published_snapshot"
        assert current_row.graph_status == "linear"
        assert current_page.latest_draft_version_id is None


def _changes(session, published, actor):
    return DomainReadService().list_changes(
        session=session,
        workspace_id=published.workspace_id,
        target_type="context_page",
        target_id=published.id,
        actor=actor,
    )


def test_context_detail_history_and_mcp_changes_hide_draft_metadata_from_viewer(
    page_service,
):
    published = _published_page(page_service, slug="viewer-history")
    draft = _draft_from_published(page_service, published)
    with page_service.session_factory() as session:
        workspace_id = published.workspace_id
        viewer = _actor(workspace_id, "viewer")
        editor = _actor(workspace_id, "editor")

        viewer_detail = DomainReadService().read_context_page(
            session=session,
            workspace_id=workspace_id,
            page_id=published.id,
            actor=viewer,
        )
        editor_detail = DomainReadService().read_context_page(
            session=session,
            workspace_id=workspace_id,
            page_id=published.id,
            actor=editor,
        )
        viewer_changes = _changes(session, published, viewer)
        editor_changes = _changes(session, published, editor)

    assert viewer_detail.current_version_id == published.version_id
    assert viewer_detail.latest_draft_version_id is None
    assert editor_detail.open_drafts.total == 1
    assert editor_detail.latest_draft_version_id == draft.version_id
    assert [row.version_id for row in viewer_changes.versions] == [published.version_id]
    assert {row.version_id for row in editor_changes.versions} == {
        published.version_id,
        draft.version_id,
    }
    draft_entry = next(
        row for row in editor_changes.versions if row.version_id == draft.version_id
    )
    assert draft_entry.is_visible_head is False
    assert draft_entry.is_draft_head is True
    assert draft_entry.prior_relation == "visible"
    assert draft_entry.prior_version_id == published.version_id

    viewer_versions = page_service.list_versions(published.id, actor=viewer)
    assert [row.version_id for row in viewer_versions] == [published.version_id]
    editor_versions = page_service.list_versions(published.id, actor=editor)
    assert {row.version_id for row in editor_versions} == {
        published.version_id,
        draft.version_id,
    }


def test_context_history_redacts_an_unreadable_parent_id_from_viewer(page_service):
    published = _published_page(page_service, slug="hidden-history-parent")
    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, published.id)
        first = session.get(ContextPageVersion, published.version_id)
        assert page is not None and first is not None
        workspace_id = page.workspace_id

        first.version_status = "superseded_snapshot"
        session.flush()
        hidden_parent = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            parent_version_id=first.id,
            version_no=2,
            body_md="# Hidden History Parent\n\nConfidential draft.",
            content_hash="2" * 64,
            graph_status="linear",
            actor_type="human",
            actor_display_name="Draft editor",
            version_status="closed",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
        )
        session.add(hidden_parent)
        session.flush()
        seed_published_snapshot(session, hidden_parent, parents=(first.commit_oid,))
        hidden_parent.body_md = None
        visible_head = ContextPageVersion(
            workspace_id=workspace_id,
            page_id=page.id,
            parent_version_id=hidden_parent.id,
            version_no=3,
            body_md="# Hidden History Parent\n\nPublished result.",
            content_hash="3" * 64,
            graph_status="linear",
            actor_type="human",
            actor_display_name="Publishing editor",
            version_status="published_snapshot",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
        )
        session.add(visible_head)
        session.flush()
        page.current_version_id = visible_head.id
        page.current_published_version_id = visible_head.id
        page.latest_draft_version_id = None
        hidden_parent_id = hidden_parent.id
        visible_head_id = visible_head.id

    with page_service.session_factory() as session:
        viewer = _actor(workspace_id, "viewer")
        editor = _actor(workspace_id, "editor")
        viewer_detail = DomainReadService().read_context_page(
            session=session,
            workspace_id=workspace_id,
            page_id=published.id,
            actor=viewer,
        )
        viewer_changes = _changes(session, published, viewer)
        editor_changes = _changes(session, published, editor)

    assert viewer_detail.version_info is not None
    assert viewer_detail.version_info.version_id == visible_head_id
    assert viewer_detail.version_info.parent_version_id is None
    viewer_page = page_service.read_page(page_id=published.id, actor=viewer)
    viewer_versions = page_service.list_versions(published.id, actor=viewer)
    assert str(hidden_parent_id) not in viewer_page.model_dump_json()
    assert str(hidden_parent_id) not in viewer_versions[0].model_dump_json()
    editor_page = page_service.read_page(page_id=published.id, actor=editor)
    editor_versions = page_service.list_versions(published.id, actor=editor)
    assert editor_page.parent_version_id == hidden_parent_id
    assert editor_versions[0].parent_version_id == hidden_parent_id
    viewer_head = next(
        row for row in viewer_changes.versions if row.version_id == visible_head_id
    )
    assert viewer_head.prior_relation == "hidden"
    assert viewer_head.prior_version_id is None
    assert str(hidden_parent_id) not in viewer_changes.model_dump_json()

    editor_head = next(
        row for row in editor_changes.versions if row.version_id == visible_head_id
    )
    assert editor_head.prior_relation == "visible"
    assert editor_head.parent_version_id == hidden_parent_id
    assert editor_head.prior_version_id == hidden_parent_id
