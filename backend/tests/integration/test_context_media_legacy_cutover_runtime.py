from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from backend.api.deps import status_code_for_read_error
from backend.app.container import DatabaseProvider
from backend.mcp.envelope import error_envelope
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.services.context.lifecycle import repair_context_history
from backend.services.context.media_legacy_cutover import (
    LegacyMediaCutoverConflictError,
)
from backend.services.read.llms_txt import render_scoped_llms_txt
from backend.services.workspace.tree_service import (
    TreeService,
    ensure_primary_tree_placement,
)

ACTOR_ID = "00000000-0000-0000-0000-000000000010"
LEGACY_FILENAME = f"{'a' * 64}.png"


def _workspace(session) -> Workspace:
    workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
    assert workspace is not None
    return workspace


def _owner(workspace_id: UUID) -> ActorContext:
    return ActorContext(
        actor_kind="human",
        actor_id=ACTOR_ID,
        token_kind="session",
        scopes=(),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def _published(page_service, *, slug: str):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=slug.replace("-", " ").title(),
        body_md=f"# {slug}\n\nClean body.",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )


def _inject_legacy(session, workspace_id, version_id):
    version = session.get(ContextPageVersion, version_id)
    version.body_md = f"![legacy](/api/v1/uploads/{workspace_id}/{LEGACY_FILENAME})"


def test_publish_conflict_is_409_and_rolls_back_every_publication_pointer(
    page_service,
):
    published = _published(page_service, slug="cutover-publish")
    editing = page_service.begin_context_edit(
        page_id=published.id,
        workspace_id=published.workspace_id,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        from_version_id=published.version_id,
        idempotency_key="fixture-begin:test_context_media_legacy_cutover_runtime.py:64",
    )
    draft = page_service.autosave_page(
        version_id=editing.version_id,
        expected_editing_revision=editing.editing_revision,
        page_id=published.id,
        workspace_id=published.workspace_id,
        title=published.title,
        body_md=f"{published.body_md}\n\nDraft.",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
        base_version_id=editing.version_id,
        base_content_hash=editing.content_hash,
        session_version_id=editing.version_id,
        idempotency_key="cutover-publish-draft",
    )
    with page_service.session_factory.begin() as session:
        _inject_legacy(session, published.workspace_id, draft.version_id)

    with pytest.raises(LegacyMediaCutoverConflictError) as excinfo:
        page_service.publish_draft(
            page_id=published.id,
            version_id=draft.version_id,
            reason="must remain blocked after cutover",
            publish_despite_findings=False,
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor_provenance="browser_session",
            expected_references_hash=draft.references_hash,
        )

    assert excinfo.value.error_code == "legacy_media_cutover_conflict"
    assert status_code_for_read_error(excinfo.value) == 409
    with page_service.session_factory() as session:
        page = session.get(ContextPage, published.id)
        old = session.get(ContextPageVersion, published.version_id)
        rejected = session.get(ContextPageVersion, draft.version_id)
        assert page is not None and old is not None and rejected is not None
        assert page.current_published_version_id == old.id
        assert page.current_version_id == old.id
        assert page.latest_draft_version_id is None
        assert old.version_status == "published_snapshot"
        assert rejected.version_status == "draft"


def test_review_approval_keeps_the_cutover_conflict(page_service):
    from backend.models.change import ChangeOperation
    from backend.models.review import ReviewItem
    from backend.schemas.context_write import ReviewDecisionRequest
    from backend.services.review.service import ReviewService
    from backend.tests.integration.test_review_dry_run_and_detail import (
        _seed_pending_review,
    )

    with page_service.session_factory() as session:
        workspace_id = _workspace(session).id
    review_id = UUID(_seed_pending_review(page_service, str(workspace_id)))
    with page_service.session_factory.begin() as session:
        change_set_id = session.get(ReviewItem, review_id).change_set_id
        operation = session.scalar(
            select(ChangeOperation).where(
                ChangeOperation.change_set_id == change_set_id
            )
        )
        version_id = UUID(operation.diff_ref.split(":")[1])
        _inject_legacy(session, workspace_id, version_id)

    with pytest.raises(LegacyMediaCutoverConflictError):
        with page_service.session_factory.begin() as session:
            ReviewService().apply_decision(
                session=session,
                workspace_id=workspace_id,
                review_item_id=review_id,
                request=ReviewDecisionRequest(decision_type="approve"),
                actor_kind="human",
                actor_id=ACTOR_ID,
                actor_role="owner",
                actor_provenance="browser_session",
            )


def test_mcp_mapping_keeps_cutover_conflict_nonretryable():
    error = LegacyMediaCutoverConflictError()
    envelope = error_envelope(_owner(uuid4()), error.error_code)
    assert envelope.result_status == "conflict"
    assert envelope.retryable is False


def test_pointer_repair_refuses_to_restore_a_legacy_visible_head(page_service):
    published = _published(page_service, slug="cutover-pointer-repair")
    with page_service.session_factory.begin() as session:
        _inject_legacy(session, published.workspace_id, published.version_id)
        page = session.get(ContextPage, published.id)
        page.current_version_id = None
        page.current_published_version_id = None

    with pytest.raises(LegacyMediaCutoverConflictError):
        with page_service.session_factory.begin() as session:
            repair_context_history(session)

    with page_service.session_factory() as session:
        page = session.get(ContextPage, published.id)
        assert page is not None
        assert page.current_version_id is None
        assert page.current_published_version_id is None


def test_archived_revival_refuses_legacy_heads_before_mutating_tree(page_service):
    published = _published(page_service, slug="cutover-revive")
    workspace_id = published.workspace_id
    with page_service.session_factory.begin() as session:
        node = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == workspace_id,
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == published.id,
                WorkspaceTreeNode.primary_placement.is_(True),
            )
        )
        assert node is not None
        TreeService().archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=node.id,
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=_owner(workspace_id),
        )
        node_id = node.id

    with page_service.session_factory.begin() as session:
        _inject_legacy(session, workspace_id, published.version_id)

    with pytest.raises(LegacyMediaCutoverConflictError):
        with page_service.session_factory.begin() as session:
            ensure_primary_tree_placement(
                session=session,
                workspace_id=workspace_id,
                target_kind="context_page",
                target_id=published.id,
                title="Cutover Revive",
                slug="cutover-revive",
                section="context",
                parent_id=None,
                default_parent_slug="inbox",
                actor_kind="human",
                actor_id=ACTOR_ID,
                can_have_children=True,
            )

    with page_service.session_factory() as session:
        node = session.get(WorkspaceTreeNode, node_id)
        page = session.get(ContextPage, published.id)
        assert node is not None and page is not None
        assert node.visibility_status == "archived"
        assert page.lifecycle_status == "archived"


def test_llms_txt_excludes_cutover_legacy_snapshot_without_hiding_clean_pages(
    page_service,
):
    legacy = _published(page_service, slug="cutover-llms-legacy")
    clean = _published(page_service, slug="cutover-llms-clean")
    with page_service.session_factory.begin() as session:
        workspace = _workspace(session)
        workspace.visibility = "public"

    for page in (legacy, clean):
        page_service.set_page_public(
            page.id,
            True,
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor_role="owner",
            actor_provenance="browser_session",
            acknowledge_public_exposure=True,
            expected_published_version_id=page.version_id,
        )

    with page_service.session_factory.begin() as session:
        _inject_legacy(session, legacy.workspace_id, legacy.version_id)

    db = DatabaseProvider(None, session_factory=page_service.session_factory)
    rendered = render_scoped_llms_txt(
        db,
        workspace_slug="default",
        base_url="https://public.example",
    )

    assert rendered is not None
    assert "cutover-llms-clean" in rendered
    assert "cutover-llms-legacy" not in rendered
