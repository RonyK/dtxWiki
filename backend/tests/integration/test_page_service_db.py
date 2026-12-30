from datetime import timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.models.audit import AuditEvent
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextPage,
    ContextPageVersion,
    EdgeProjection,
    PageLink,
    PageNameIndex,
)
from backend.models.document_reference import ContextCitationPublication
from backend.models.job import Job
from backend.models.review import ReviewItem
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.repositories import context_page_repo
from backend.schemas.context_write import ReviewDecisionRequest
from backend.schemas.tree import TreeNodeUpdate
from backend.services.context.page_service import (
    PageConflictError,
    PageNotFoundError,
    PageService,
)
from backend.services.read.domain_read import DomainReadService
from backend.services.review.service import ReviewService
from backend.services.search.service import SearchService
from backend.services.workspace.tree_service import TreeService
from backend.tests.utils.context_git import save_then_publish
from backend.utils.page_frontmatter import parse_page_frontmatter


def _create(page_service, slug="hello", title="Hello", body="# Hello"):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=body,
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
    )


def _publish_revision(page_service, previous, title, body):
    return save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug=previous.slug,
        title=title,
        body_md=body,
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=previous.version_id,
        base_content_hash=previous.content_hash,
        actor_provenance="browser_session",
    )


def _page_service_audit_rows(session: Session) -> list[AuditEvent]:
    """Exclude only the audit created before PageService exercises begin."""

    return session.scalars(
        select(AuditEvent)
        .where(AuditEvent.action != "context_media.legacy_cutover.completed")
        .order_by(AuditEvent.created_at, AuditEvent.id)
    ).all()


def test_page_service_first_touch_race_converges_on_existing_slug(
    page_service,
    monkeypatch,
):
    winner = _create(
        page_service, "raced-page", "Raced Page", "# Raced Page\n\nFirst writer."
    )
    shared = page_service.write_page(
        workspace_slug="default",
        slug="raced-page",
        title="Raced Page",
        body_md="# Raced Page\n\nFirst writer.\n\nShared draft.",
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
    )
    original_lookup = context_page_repo.get_page_by_slug_for_update
    lookups = 0

    def stale_first_lookup(session, workspace_id, slug):
        nonlocal lookups
        lookups += 1
        return None if lookups == 1 else original_lookup(session, workspace_id, slug)

    monkeypatch.setattr(
        context_page_repo, "get_page_by_slug_for_update", stale_first_lookup
    )
    updated = page_service.write_page(
        workspace_slug="default",
        slug="raced-page",
        title="Raced Page",
        body_md="# Second title\n\nFirst writer.",
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=winner.version_id,
        base_content_hash=winner.content_hash,
        actor_provenance="browser_session",
    )

    assert updated.version_id == shared.version_id
    assert updated.current_published_version_id == winner.version_id
    assert "Second title" in updated.body_md
    assert "Shared draft." in updated.body_md


def test_legacy_page_publish_enqueues_embed_for_created_version(page_service):
    created = _create(page_service)
    with page_service.session_factory() as session:
        jobs = session.scalars(select(Job)).all()

    assert len(jobs) == 1
    assert jobs[0].job_type == "embed"
    assert jobs[0].trigger_type == "context_published"
    assert jobs[0].target_ref == {"kind": "context_page", "id": str(created.id)}


def test_page_service_emits_change_review_audit_bundle_for_writes(page_service):
    created = _create(page_service)
    with page_service.session_factory() as session:
        created_audits = _page_service_audit_rows(session)
        page = session.get(ContextPage, created.id)
        version = session.get(ContextPageVersion, created.version_id)
        assert version.version_status == "published_snapshot"
        assert page.current_published_version_id == version.id

    assert sorted(row.action for row in created_audits) == [
        "context_page.draft.publish",
        "page.create",
    ]
    assert all(row.actor_kind == "human" for row in created_audits)
    assert all(
        row.payload["version_id"] == str(created.version_id) for row in created_audits
    )
    created_audit_ids = {audit.id for audit in created_audits}

    updated = _publish_revision(page_service, created, "Hello v2", "# Hello v2")
    assert updated.parent_version_id == created.version_id
    assert updated.content_hash != created.content_hash

    with page_service.session_factory() as session:
        change_sets = session.scalars(select(ChangeSet)).all()
        operations = session.scalars(select(ChangeOperation)).all()
        reviews = session.scalars(select(ReviewItem)).all()
        audits = _page_service_audit_rows(session)

    # The draft save and explicit publication each record their own operation.
    assert len(change_sets) == 4
    assert all(change.status == "applied" for change in change_sets)
    assert {(operation.operation, operation.diff_ref) for operation in operations} == {
        ("create", f"context_page_version:{created.version_id}"),
        ("publish", f"context_page_version:{created.version_id}"),
        ("save_draft", f"context_page_version:{updated.version_id}"),
        ("publish", f"context_page_version:{updated.version_id}"),
    }
    assert [review.status for review in reviews] == ["approved"]
    audits_by_id = {audit.id: audit for audit in audits}
    assert len(audits) == 4
    assert all(
        audits_by_id[audit.id].action == audit.action for audit in created_audits
    )
    update_audits = {
        audit.action: audit for audit in audits if audit.id not in created_audit_ids
    }
    assert set(update_audits) == {
        "context_page.draft.save",
        "context_page.draft.publish",
    }
    saved = update_audits["context_page.draft.save"]
    assert saved.payload["base_version_id"] == str(created.version_id)


class FailingRecorder:
    def record_context_page_write(self, session, workspace_id, actor_kind, **_):
        session.add(
            ChangeSet(
                workspace_id=workspace_id,
                trigger_type="manual_edit",
                actor_type=actor_kind,
                status="applied",
            )
        )
        session.flush()
        raise RuntimeError("forced recorder failure")


def test_page_service_rolls_back_write_when_change_audit_recorder_fails(
    session_factory,
):
    page_service = PageService(session_factory, change_audit_recorder=FailingRecorder())

    with pytest.raises(RuntimeError, match="forced recorder failure"):
        _create(page_service, "rollback", "Rollback", "# Rollback")

    with page_service.session_factory() as session:
        assert (
            session.scalar(select(ContextPage).where(ContextPage.slug == "rollback"))
            is None
        )
        assert session.scalars(select(ContextPageVersion)).all() == []
        assert session.scalars(select(ChangeSet)).all() == []
        assert _page_service_audit_rows(session) == []


def test_page_service_rejects_stale_update_without_overwriting(page_service):
    created = _create(page_service)
    _publish_revision(page_service, created, "Hello v2", "# Hello v2")

    with pytest.raises(PageConflictError) as conflict:
        page_service.write_page(
            workspace_slug="default",
            slug="hello",
            title="Stale write",
            body_md="# Stale",
            actor_kind="human",
            actor_id="dev-local-user",
            base_version_id=created.version_id,
            base_content_hash=created.content_hash,
            actor_provenance="browser_session",
        )
    assert conflict.value.error_code == "context_merge_conflict"
    assert (
        parse_page_frontmatter(page_service.read_page(page_id=created.id).body_md).body
        == "# Hello v2"
    )


def test_page_update_finishes_every_writer_and_preserves_stale_bytes(page_service):
    created = _create(page_service)
    with page_service.session_factory() as session:
        review_ids = set(session.scalars(select(ReviewItem.id)))
    staged = page_service.update_page(
        page_id=created.id,
        title="Hello",
        body_md="# Hello\n\nFrom a token.",
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=created.version_id,
        base_content_hash=created.content_hash,
        actor_provenance="personal_access_token",
    )
    assert staged.review_item_id is None
    assert staged.draft_placement.outcome == "started"
    assert staged.current_published_version_id == created.version_id
    with pytest.raises(PageConflictError) as conflict:
        page_service.update_page(
            page_id=created.id,
            title="Hello",
            body_md="# Hello\n\nMy stale edit.",
            actor_kind="human",
            actor_id="dev-local-user",
            base_version_id=staged.version_id,
            base_content_hash=staged.content_hash,
            expected_editing_revision=staged.editing_revision - 1,
            actor_provenance="browser_session",
        )
    assert conflict.value.server_editing_revision == staged.editing_revision
    assert conflict.value.server_content_hash == staged.content_hash
    with page_service.session_factory() as session:
        assert set(session.scalars(select(ReviewItem.id))) == review_ids
        saved = session.get(ContextPageVersion, staged.version_id)
        assert saved.body_md == staged.body_md
    assert (
        parse_page_frontmatter(page_service.read_page(page_id=created.id).body_md).body
        == "# Hello"
    )

    preview = page_service.preview_context_merge(created.id, staged.version_id)
    published = page_service.publish_draft(
        page_id=created.id,
        version_id=staged.version_id,
        reason="Explicit publication after PATCH",
        publish_despite_findings=False,
        expected_editing_revision=preview["editing_revision"],
        expected_published_version_id=created.version_id,
        result_hash=preview["result"]["result_hash"],
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
    )
    assert published.page.current_published_version_id == staged.version_id


def test_page_service_rejects_base_version_id_belonging_to_another_page(page_service):
    page_a = _create(page_service, "page-a", "Page A", "# A")
    page_b = _create(page_service, "page-b", "Page B", "# B")

    with pytest.raises(PageNotFoundError):
        page_service.read_page(page_id=page_a.id, version_id=page_b.version_id)

    with pytest.raises(PageNotFoundError):
        page_service.update_page(
            page_id=page_a.id,
            title="Page A v2",
            body_md="# A v2",
            actor_kind="human",
            actor_id="dev-local-user",
            base_version_id=page_b.version_id,
            base_content_hash=page_b.content_hash,
            actor_provenance="browser_session",
        )

    assert (
        parse_page_frontmatter(page_service.read_page(page_id=page_a.id).body_md).body
        == "# A"
    )


def test_wikilink_pin_survives_rename_rescan_and_restore(session_factory):
    from backend.app.container import assemble
    from backend.app.settings import Settings

    self_origin = "https://pin-origin-fixture.invalid:54443"
    configured = assemble(
        Settings(
            database_url="sqlite+pysqlite:///:memory:",
            session_secret="test-session-secret",
            public_base_url=self_origin,
        ),
        session_factory=session_factory,
    )
    page_service = configured.get_page_service()
    reader = configured.get_services().domain_read
    with page_service.session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        # This fixture exercises stored legacy locators, not the save fixer.
        workspace.lint_policy = {"link_fix_mode": "suggest"}
    target = _create(page_service, "한글-문서", "한글 문서", "# 한글 문서")
    # One persisted-link lifecycle: several authored locators must bind the
    # same page, coalesce UUID forms, and keep their pins after slug reuse.
    # A pure parser test cannot verify persisted uniqueness or restore/reindex.
    linked_body = (
        "# Link Source\n\nSee [[한글 문서]]. "
        "[Legacy](/context/한글-문서.md) "
        f"[Configured]({self_origin}/context/한글-문서.md) "
        f"[Short](/p/{target.id}) [Full](/p/{target.workspace_id}/{target.id}) "
        f"[Navigation](/context?target={target.id}) "
        "[Opaque](node:/leave/authored) [Custom](s://leave/authored)"
    )
    linked = _create(page_service, "link-source", "Link Source", linked_body)
    with page_service.session_factory.begin() as session:
        keyed = {
            row.locator_key: row
            for row in session.scalars(
                select(PageLink).where(PageLink.source_version_id == linked.version_id)
            )
        }
        link = keyed["wikilink:한글-문서"]
        assert link.target_slug == "한글-문서"
        assert link.target_page_id == target.id
        assert set(keyed) == {
            "wikilink:한글-문서",
            f"page_id:{target.id}",
        }
        assert keyed[f"page_id:{target.id}"].target_slug is None
        assert keyed[f"page_id:{target.id}"].occurrence_count == 3
        session.get(ContextPage, target.id).slug = "renamed-korean-page"
    replacement = _create(page_service, "한글-문서", "Replacement", "# Replacement")
    assert replacement.id != target.id

    # One additional DB regression traversal reuses these legacy destinations
    # and pages: reads must hide an old cached-only relation, then remove its
    # retired occurrences from a mixed cached relation before any rescan.
    # A parser/unit check cannot expose stale persisted PageLink/edge reads.
    from backend.services.graph.service import GraphService

    def check_neighbors(session):
        neighbors = GraphService().neighbors(
            session,
            target.workspace_id,
            kind="context_page",
            entity_id=linked.id,
            actor=None,
            edge_kinds=("wikilink",),
            direction="out",
        )
        assert [(entry.id, entry.weight) for entry in neighbors] == [(target.id, 4.0)]

    with page_service.session_factory.begin() as session:
        retired = PageLink(
            workspace_id=target.workspace_id,
            source_page_id=linked.id,
            source_version_id=linked.version_id,
            link_syntax="context_url",
            locator_key="concept_path:한글-문서",
            target_slug="한글-문서",
            target_page_id=replacement.id,
            occurrence_count=2,
        )
        cached = EdgeProjection(
            workspace_id=target.workspace_id,
            source_kind="context_page",
            source_id=linked.id,
            target_kind="context_page",
            target_id=replacement.id,
            edge_kind="wikilink",
            provenance="curated",
            weight=2.0,
            source_ref={"table": "page_links"},
        )
        session.add_all((retired, cached))
        session.flush()
        retired_id, cached_id = retired.id, cached.id
    assert page_service.list_backlinks(page_id=replacement.id) == []
    with page_service.session_factory.begin() as session:
        check_neighbors(session)
        session.delete(session.get(EdgeProjection, cached_id))
        session.get(PageLink, retired_id).target_page_id = target.id
        active_cached = session.scalar(
            select(EdgeProjection).where(
                EdgeProjection.workspace_id == target.workspace_id,
                EdgeProjection.source_id == linked.id,
                EdgeProjection.target_id == target.id,
                EdgeProjection.edge_kind == "wikilink",
            )
        )
        active_cached.weight = 6.0
    assert page_service.list_backlinks(page_id=target.id)[0].occurrence_count == 4
    with page_service.session_factory() as session:
        check_neighbors(session)

    _publish_revision(page_service, linked, "Link Source", linked_body + "\n\nChanged.")
    restored = page_service.restore_version(
        page_id=linked.id,
        version_id=linked.version_id,
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
    )
    with page_service.session_factory.begin() as session:
        pins = session.scalars(
            select(PageLink).where(PageLink.source_page_id == linked.id)
        ).all()
        source_page = session.get(ContextPage, linked.id)
        live_version_ids = {
            source_page.current_published_version_id,
            source_page.latest_draft_version_id,
            source_page.current_version_id,
        } - {None}
        assert {pin.source_version_id for pin in pins} <= live_version_ids
        assert restored.version_id in {pin.source_version_id for pin in pins}
        assert all(pin.target_page_id == target.id for pin in pins)
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        detail = reader.read_context_page(
            session=session,
            workspace_id=workspace.id,
            page_id=linked.id,
            version_id=restored.version_id,
            actor=ActorContext(
                actor_kind="human",
                actor_id="editor",
                workspace_role="editor",
                role="editor",
                workspace_id=workspace.id,
            ),
            include_warnings=False,
        )
    assert detail.wikilink_targets[0].target_slug == "한글-문서"
    assert detail.wikilink_targets[0].target_page_id == target.id
    assert detail.wikilink_targets[0].current_slug == "renamed-korean-page"

    assert len(detail.link_targets) == 5
    assert [entry.state for entry in detail.link_targets].count("unavailable") == 2
    supported_targets = [entry for entry in detail.link_targets if entry.state == "ok"]
    assert all(entry.target_page_id == target.id for entry in supported_targets)
    assert restored.body_md == linked.body_md
    backlinks = page_service.list_backlinks(page_id=target.id)
    assert [entry.id for entry in backlinks] == [linked.id]
    assert backlinks[0].occurrence_count == 4

    with page_service.session_factory.begin() as session:
        workspace = session.get(Workspace, target.workspace_id)
        workspace.lint_policy = {"link_fix_mode": "auto"}
    updated = page_service.update_page(
        page_id=linked.id,
        title="Link Source",
        body_md=linked_body,
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
        base_version_id=restored.version_id,
        base_content_hash=restored.content_hash,
    )
    assert "[Legacy](/context/한글-문서.md)" in updated.body_md
    assert f"[Full](/p/{target.workspace_id}/{target.id})" in updated.body_md
    assert f"/p/{target.workspace_id}/{replacement.id}" not in updated.body_md


def test_context_read_resolves_wikilink_target_created_after_source(page_service):
    linked = _create(
        page_service,
        "written-first",
        "Written First",
        "# Written First\n\nSee [[written-second]].",
    )

    def read_target():
        with page_service.session_factory() as session:
            detail = DomainReadService().read_context_page(
                session=session,
                workspace_id=linked.workspace_id,
                page_id=linked.id,
                include_warnings=False,
            )
            return detail.wikilink_targets[0]

    unresolved = read_target()
    assert unresolved.target_slug == "written-second"
    assert unresolved.target_page_id is None
    assert unresolved.current_slug is None

    target = _create(
        page_service, "written-second", "Written Second", "# Written Second"
    )

    resolved = read_target()
    assert resolved.target_slug == "written-second"
    assert resolved.target_page_id == target.id
    assert resolved.current_slug == "written-second"


def test_page_service_copies_legacy_self_citation_once(page_service):
    created = _create(page_service)

    # A pre-manifest page-owned citation is copied once into the first new
    # version. Subsequent ordinary writes must not import the original again.
    with page_service.session_factory.begin() as session:
        marker = session.get(ContextCitationPublication, created.version_id)
        session.delete(marker)
        session.add(
            ContextCitation(
                workspace_id=created.workspace_id,
                target_kind="context_page",
                target_id=created.id,
                citation_type="context_page",
                cited_context_page_version_id=created.version_id,
            )
        )

    def revise(previous, body):
        saved = _publish_revision(page_service, previous, "Hello", body)
        with page_service.session_factory() as session:
            citations = session.scalars(
                select(ContextCitation).where(
                    ContextCitation.target_id == saved.version_id,
                )
            ).all()
            assert len(citations) == 1
            # Keep the authored self-reference readable without a Graph loop.
            assert not session.scalar(
                select(EdgeProjection.id).where(
                    EdgeProjection.source_id == saved.id,
                    EdgeProjection.edge_kind == "citation_page",
                )
            )
        return saved

    revised = revise(created, "# Hello\n\nFirst revision.")
    revise(revised, "# Hello\n\nSecond revision.")


def _seed_restored_draft(page_service):
    created = _create(
        page_service, "restore-meta", "Restore Meta", "# Restore Meta\n\nv1"
    )
    updated = _publish_revision(
        page_service, created, "Restore Meta", "# Restore Meta\n\nv2"
    )
    restored = page_service.restore_version(
        page_id=created.id,
        version_id=created.version_id,
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="personal_access_token",
    )
    return created, updated, restored


def test_metadata_only_update_keeps_restore_draft_unpublished(
    page_service,
    monkeypatch,
):
    created, updated, restored = _seed_restored_draft(page_service)
    with page_service.session_factory() as session:
        saved_before = session.get(
            ContextPageVersion, restored.version_id
        ).last_saved_at
    saved_at = saved_before + timedelta(seconds=1)
    monkeypatch.setattr(
        "backend.services.context.page_service.utc_now", lambda: saved_at
    )

    patched = page_service.write_page(
        workspace_slug="default",
        slug=created.slug,
        title="Restore Meta Renamed",
        body_md=restored.body_md,
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=restored.version_id,
        base_content_hash=restored.content_hash,
        actor_provenance="personal_access_token",
    )

    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        draft = session.get(ContextPageVersion, restored.version_id)
        assert draft.last_saved_at == saved_at
        assert page.current_version_id == updated.version_id
        assert page.current_published_version_id == updated.version_id
        assert draft.version_status == "draft"
        assert page.title == "Restore Meta"

    assert patched.title == "Restore Meta Renamed"
    assert patched.version_id == restored.version_id


def test_pending_title_is_editor_only_until_restore_draft_is_published(page_service):
    created, _, restored = _seed_restored_draft(page_service)
    page_service.update_page(
        page_id=created.id,
        title="Pending Restore Name",
        body_md=restored.body_md,
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=restored.version_id,
        base_content_hash=restored.content_hash,
        expected_editing_revision=restored.editing_revision,
        actor_provenance="personal_access_token",
    )

    with page_service.session_factory() as session:
        workspace_id = created.workspace_id
        viewer = ActorContext(
            actor_kind="human",
            actor_id="viewer",
            workspace_role="viewer",
            role="viewer",
            workspace_id=workspace_id,
        )
        editor = ActorContext(
            actor_kind="human",
            actor_id="editor",
            workspace_role="editor",
            role="editor",
            workspace_id=workspace_id,
        )
        viewer_results = SearchService().search(
            session=session,
            workspace_id=workspace_id,
            query="Pending Restore Name",
            scope="context_page",
            actor=viewer,
        )
        editor_results = SearchService().search(
            session=session,
            workspace_id=workspace_id,
            query="Pending Restore Name",
            scope="context_page",
            actor=editor,
        )

    assert viewer_results.ranked_results == []
    [editor_hit] = editor_results.ranked_results
    assert editor_hit.id == created.id
    assert editor_hit.version_id == restored.version_id
    assert editor_hit.matched_name == "Pending Restore Name"
    assert editor_hit.title == "Pending Restore Name"
    assert editor_hit.version_status == "draft"
    assert editor_hit.citation_available is False

    with page_service.session_factory.begin() as session:
        node_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == created.id,
            )
        )
        TreeService().update_node(
            session,
            workspace_id,
            node_id,
            TreeNodeUpdate(display_name="Immediate Published Rename"),
            actor_kind="human",
            actor_id="editor",
        )
    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        renamed_rows = session.scalars(
            select(PageNameIndex).where(PageNameIndex.page_id == created.id)
        ).all()

    assert page.title == "Immediate Published Rename"
    assert {
        row.visibility_scope
        for row in renamed_rows
        if row.name == "Immediate Published Rename"
    } == {"published"}
    assert any(
        row.visibility_scope == "draft" and row.name == "Pending Restore Name"
        for row in renamed_rows
    )
    assert not any(
        row.visibility_scope == "published" and row.name == "Pending Restore Name"
        for row in renamed_rows
    )

    with page_service.session_factory.begin() as session:
        assert restored.review_item_id is not None
        ReviewService().apply_decision(
            session=session,
            workspace_id=workspace_id,
            review_item_id=restored.review_item_id,
            request=ReviewDecisionRequest(
                decision_type="approve",
                decision_reason="publish restored draft",
                on_conflict="latest",
                result_page_metadata={"title": "Pending Restore Name"},
            ),
            actor_kind="human",
            actor_id="00000000-0000-0000-0000-000000000010",
            actor_role="owner",
            actor_provenance="browser_session",
        )

    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        published_rows = session.scalars(
            select(PageNameIndex).where(PageNameIndex.page_id == created.id)
        ).all()
        viewer_results = SearchService().search(
            session=session,
            workspace_id=workspace_id,
            query="Pending Restore Name",
            scope="context_page",
            actor=viewer,
        )

    assert page.title == "Pending Restore Name"
    assert page.current_published_version_id != restored.version_id
    assert {row.visibility_scope for row in published_rows} == {"published"}
    [viewer_hit] = viewer_results.ranked_results
    assert viewer_hit.title == "Pending Restore Name"
    assert viewer_hit.version_id == page.current_published_version_id


def test_autosave_from_reviewed_restore_keeps_one_named_draft_unpublished(page_service):
    # A browser autosave updates the restored draft row in place and never
    # advances the published head.
    created, updated, restored = _seed_restored_draft(page_service)
    with page_service.session_factory.begin() as session:
        session.execute(delete(Job))

    saved = page_service.autosave_page(
        page_id=created.id,
        workspace_id=created.workspace_id,
        title=None,
        body_md="# Restore Meta\n\nv1 autosaved",
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=restored.version_id,
        base_content_hash=restored.content_hash,
        version_id=restored.version_id,
        expected_editing_revision=restored.editing_revision,
        actor_provenance="browser_session",
        idempotency_key="restore-meta-v1-autosaved",
    )

    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        restored_draft = session.get(ContextPageVersion, restored.version_id)
        jobs = session.scalars(select(Job)).all()

    assert len(jobs) == 1 and jobs[0].trigger_type == "context_draft"
    assert saved.version_id == restored.version_id
    assert page.current_published_version_id == updated.version_id
    assert page.latest_draft_version_id is None
    assert restored_draft.version_status == "draft"
    assert restored_draft.body_md == saved.body_md
    assert "v1 autosaved" in restored_draft.body_md


def test_autosave_stages_frontmatter_alias_for_draft_scope_only(page_service):
    created, updated, restored = _seed_restored_draft(page_service)

    saved = page_service.autosave_page(
        page_id=created.id,
        workspace_id=created.workspace_id,
        title=None,
        body_md=restored.body_md,
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=restored.version_id,
        base_content_hash=restored.content_hash,
        version_id=restored.version_id,
        expected_editing_revision=restored.editing_revision,
        aliases=["Pending Restore Alias"],
        actor_provenance="browser_session",
        idempotency_key="pending-restore-alias-autosave",
    )

    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        rows = session.scalars(
            select(PageNameIndex).where(PageNameIndex.page_id == created.id)
        ).all()

    assert saved.version_id == restored.version_id
    assert page.aliases == []
    assert saved.page_metadata["aliases"] == ["Pending Restore Alias"]
    assert any(
        row.visibility_scope == "draft" and row.name == "Pending Restore Alias"
        for row in rows
    )
    assert not any(
        row.visibility_scope == "published" and row.name == "Pending Restore Alias"
        for row in rows
    )
    assert any(
        row.visibility_scope == "published"
        and row.source_version_id == updated.version_id
        for row in rows
    )


def test_agent_authenticated_legacy_write_is_draft_pending_review(page_service):
    created = page_service.write_page(
        workspace_slug="default",
        slug="agent-draft",
        title="Agent draft",
        body_md="# Agent draft",
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="personal_access_token",
    )
    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        version = session.get(ContextPageVersion, created.version_id)
        review = session.scalar(select(ReviewItem))
        assert version.version_status == "draft"
        assert page.current_published_version_id is None
        assert page.latest_draft_version_id is None
        assert review.status == "pending"
