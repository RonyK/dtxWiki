"""B-8: revive-upsert + archive lifecycle cascade (Sprint-3 C1-T4, fixes A-3)."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.app.db import make_engine, make_session_factory
from backend.llm.embedding import DeterministicEmbedding
from backend.mcp.router import dispatch
from backend.models.base import Base
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.chunk import ContentChunk
from backend.models.context import ContextPage, PageNameIndex
from backend.models.review import ReviewDecision, ReviewItem
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.schemas.context_write import (
    ReviewDecisionRequest,
    WriteDraftRequest,
)
from backend.schemas.tree import TreeFolderCreateRequest
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context.page_service import PageService
from backend.services.context.write_service import ContextWriteService
from backend.services.indexing import DbNativeIndexer
from backend.services.read.okf import build_workspace_index
from backend.services.read_errors import ReadValidationError
from backend.services.review.service import ReviewService
from backend.services.vector_store import BruteForceVectorStore
from backend.services.workspace.tree_service import TreeService
from backend.tests.integration._cross_transport_helpers import make_client
from backend.tests.utils.context_git import save_then_publish

pytestmark = pytest.mark.integration

REVIEWER_ID = "00000000-0000-0000-0000-000000000010"


def _workspace_id(session):
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _owner_actor(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id=REVIEWER_ID,
        scopes=(),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
        token_kind="session",
    )


def _primary_node(session, page_id):
    return session.scalar(
        select(WorkspaceTreeNode).where(
            WorkspaceTreeNode.target_kind == "context_page",
            WorkspaceTreeNode.target_id == page_id,
            WorkspaceTreeNode.primary_placement.is_(True),
        )
    )


def _write(page_service: PageService, slug: str, title: str, base=None):
    kwargs = {}
    if base is not None:
        kwargs = {
            "base_version_id": base.version_id,
            "base_content_hash": base.content_hash,
        }
    return save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug=slug,
        title=title,
        body_md=f"# {title}\n\nBody paragraph.",
        actor_kind="human",
        actor_id="tester",
        **kwargs,
        actor_provenance="browser_session",
    )


def _place_in_folder(session, workspace_id, page_id):
    root = session.scalar(
        select(WorkspaceTreeNode).where(
            WorkspaceTreeNode.workspace_id == workspace_id,
            WorkspaceTreeNode.section == "context",
            WorkspaceTreeNode.slug == "context",
        )
    )
    folder = TreeService().create_folder(
        session=session,
        workspace_id=workspace_id,
        request=TreeFolderCreateRequest(
            parent_id=root.id, section="context", title="Doomed"
        ),
        actor_kind="human",
        actor_id="tester",
    )
    node = _primary_node(session, page_id)
    node.parent_id = folder.id
    session.flush()
    return folder.id


def _index_page(session, page_id):
    DbNativeIndexer(
        embedder=DeterministicEmbedding(dim=128),
        vector_store=BruteForceVectorStore(),
    ).index(session=session, source_kind="context_page", source_id=page_id)


def _chunk_id(session, page_id):
    return session.scalar(
        select(ContentChunk.id).where(ContentChunk.document_id == page_id).limit(1)
    )


def _archive(session, workspace_id, node_id):
    TreeService().archive_node(
        session=session,
        workspace_id=workspace_id,
        node_id=node_id,
        actor_kind="human",
        actor_id=REVIEWER_ID,
    )


def _create_review(session, workspace_id):
    return ContextWriteService().write_draft(
        session=session,
        workspace_id=workspace_id,
        request=WriteDraftRequest(
            title="Archived Review",
            page_type="overview",
            body_markdown="# Archived Review\n\nReadable while archived.",
            citations=[],
            reason="pending draft before archive",
        ),
        actor_kind="human",
        actor_id=REVIEWER_ID,
        actor_role="owner",
    )


def _decide(session, workspace_id, review_id, decision):
    return ReviewService().apply_decision(
        session=session,
        workspace_id=workspace_id,
        review_item_id=review_id,
        request=ReviewDecisionRequest(decision_type=decision),
        actor_kind="human",
        actor_id=REVIEWER_ID,
        actor_role="owner",
        actor_provenance="browser_session",
    )


@pytest.fixture
def race_factory(tmp_path):
    engine = make_engine(f"sqlite+pysqlite:///{tmp_path / 'race.sqlite'}")
    try:
        Base.metadata.create_all(engine)
        factory = make_session_factory(engine)
        with factory.begin() as session:
            workspace_id = seed_default_workspace(session).id
        yield factory, workspace_id
    finally:
        engine.dispose()


def _submitted_draft(page_service, workspace_id, page_id):
    """Open a draft from the published version, save it and request review."""
    draft = page_service.begin_context_edit(
        page_id, workspace_id, "human", REVIEWER_ID, "browser_session", str(uuid4())
    )
    saved = page_service.autosave_page(
        page_id=page_id,
        workspace_id=workspace_id,
        title=None,
        body_md="# Candidate\n\nDraft body.",
        actor_kind="human",
        actor_id=REVIEWER_ID,
        base_version_id=draft.version_id,
        base_content_hash=draft.content_hash,
        actor_provenance="browser_session",
        idempotency_key=str(uuid4()),
        expected_editing_revision=draft.editing_revision,
        version_id=draft.version_id,
    )
    return page_service.submit_context_edit_for_review(
        page_id=page_id,
        version_id=saved.version_id,
        workspace_id=workspace_id,
        actor_kind="human",
        actor_id=REVIEWER_ID,
        actor_provenance="browser_session",
        expected_editing_revision=saved.editing_revision,
        idempotency_key=str(uuid4()),
        reason="candidate before archive",
    )


def test_folder_archive_cascades_to_descendant_pages(
    session_factory, page_service: PageService
):
    payload = _write(page_service, "cascade-page", "Cascade Page")
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        folder_id = _place_in_folder(session, workspace_id, payload.id)
        _index_page(session, payload.id)
        assert _chunk_id(session, payload.id) is not None
        _archive(session, workspace_id, folder_id)

    with session_factory() as session:
        workspace_id = _workspace_id(session)
        page = session.get(ContextPage, payload.id)
        assert page.lifecycle_status == "archived"
        assert _chunk_id(session, page.id) is None
        # gone from the name index -> the search entity lane stops finding it
        rows = session.scalars(
            select(PageNameIndex).where(PageNameIndex.page_id == page.id)
        ).all()
        assert rows == []
        index = build_workspace_index(
            session, workspace_id, actor=None, workspace_slug="default"
        )
        assert "Cascade Page" not in index
        # archive delta is recorded for what_changed (C2)
        ops = session.scalars(
            select(ChangeOperation).where(
                ChangeOperation.target_type == "context_page",
                ChangeOperation.target_id == page.id,
                ChangeOperation.operation == "archive",
            )
        ).all()
        assert len(ops) == 1
        assert ops[0].diff_ref.startswith("context_page_version:")


def test_archive_keeps_pending_context_review_readable_and_actionable(
    session_factory, page_service: PageService, mcp_default_actor
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        actor = _owner_actor(workspace_id)
        created = _create_review(session, workspace_id)
        review = session.get(ReviewItem, created.review_item_id)
        change_set = session.get(ChangeSet, review.change_set_id)
        page = session.get(ContextPage, created.page_id)
        page_slug = page.slug

        _archive(session, workspace_id, _primary_node(session, page.id).id)
        session.refresh(review)
        session.refresh(change_set)
        session.refresh(page)

        assert page.lifecycle_status == "archived"
        assert _primary_node(session, page.id).visibility_status == "archived"
        assert review.status == "pending"
        assert change_set.status == "draft_created"

        detail = ReviewService().get_review(
            session=session,
            workspace_id=workspace_id,
            review_item_id=review.id,
            actor_role="owner",
            actor=actor,
        )
        target = next(
            operation
            for operation in detail.evidence.operations
            if operation.target_type == "context_page"
        )
        assert detail.can_decide is True
        assert target.target_title == "Archived Review"
        assert target.target_slug == page_slug

        review_id = review.id
        page_id = page.id
        draft_version_id = created.draft_version_id
        original_change_set_id = change_set.id

    readable = page_service.read_page(
        workspace_slug="default",
        slug=page_slug,
        actor=actor,
    )
    assert "Readable while archived." in readable.body_md
    assert "draft" not in readable.model_dump()
    assert "open_drafts" not in readable.model_dump()

    # Existing explicit review-evidence reads remain usable. Discovery is
    # empty for archived pages and must never prevent returning their body.
    client = make_client(page_service)
    endpoint = f"/api/v1/workspaces/{workspace_id}/context/pages/{page_id}"
    archived_read = client.get(endpoint, params={"version_id": str(draft_version_id)})
    assert archived_read.status_code == 200, archived_read.text
    archived_data = archived_read.json()["data"]
    assert "Readable while archived." in archived_data["body_md"]
    assert archived_data["draft"]["review"]["id"] == str(review_id)
    assert archived_data["open_drafts"] == {
        "total": 0,
        "items": [],
        "next_cursor": None,
    }
    assert client.get(f"{endpoint}/drafts").status_code == 404

    mcp_actor = mcp_default_actor(scopes=("read",))
    for tool in ("read_context_outline", "read_structure_map"):
        result = dispatch(
            tool,
            {
                "workspace_id": str(workspace_id),
                "page_id": str(page_id),
                "version_id": str(draft_version_id),
            },
            actor=mcp_actor,
            page_service=page_service,
        )
        assert result.envelope.result_status == "succeeded", result.envelope
        assert result.document.version_id == draft_version_id
        assert result.document.open_drafts.total == 0

    with session_factory.begin() as session:
        approved = _decide(session, workspace_id, review_id, "approve")
        page = session.get(ContextPage, page_id)
        node = _primary_node(session, page_id)

        assert approved.status == "approved"
        assert approved.published_version_id == draft_version_id
        assert session.get(ChangeSet, original_change_set_id).status == "applied"
        assert page.lifecycle_status == "published"
        assert page.current_published_version_id == draft_version_id
        assert node.visibility_status == "visible"


def test_rejecting_archived_page_draft_keeps_page_archived_and_unindexed(
    session_factory,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        created = _create_review(session, workspace_id)
        _decide(session, workspace_id, created.review_item_id, "approve")
        page_id = created.page_id
        published_version_id = session.get(ContextPage, page_id).current_version_id
    draft = _submitted_draft(PageService(session_factory), workspace_id, page_id)
    with session_factory.begin() as session:
        _index_page(session, page_id)
        _archive(session, workspace_id, _primary_node(session, page_id).id)

    with session_factory.begin() as session:
        _decide(session, workspace_id, draft.review_item_id, "reject")
        page = session.get(ContextPage, page_id)
        node = _primary_node(session, page_id)

        assert page.lifecycle_status == "archived"
        assert page.current_version_id == published_version_id
        assert page.current_published_version_id == published_version_id
        assert node.visibility_status == "archived"
        assert (
            session.scalars(
                select(PageNameIndex).where(PageNameIndex.page_id == page_id)
            ).all()
            == []
        )
        assert _chunk_id(session, page_id) is None


def test_review_approval_refreshes_page_archived_after_stale_identity_load(
    race_factory,
):
    session_factory, workspace_id = race_factory
    with session_factory.begin() as session:
        created = _create_review(session, workspace_id)
        _decide(session, workspace_id, created.review_item_id, "approve")
        page_id = created.page_id
    draft = _submitted_draft(PageService(session_factory), workspace_id, page_id)

    with session_factory() as stale_session:
        stale_page = stale_session.get(ContextPage, page_id)
        with session_factory.begin() as session:
            _archive(session, workspace_id, _primary_node(session, page_id).id)

        assert stale_page.lifecycle_status == "published"
        _decide(stale_session, workspace_id, draft.review_item_id, "approve")
        stale_session.commit()

    with session_factory() as session:
        page = session.get(ContextPage, page_id)
        assert page.lifecycle_status == "published"
        assert page.current_published_version_id == draft.version_id
        assert _primary_node(session, page_id).visibility_status == "visible"


def test_review_decision_revalidates_stale_review_before_second_terminal_write(
    race_factory,
):
    session_factory, workspace_id = race_factory
    with session_factory.begin() as session:
        review_id = _create_review(session, workspace_id).review_item_id

    with session_factory() as stale_session:
        stale_review = stale_session.get(ReviewItem, review_id)
        with session_factory.begin() as session:
            _decide(session, workspace_id, review_id, "reject")

        assert stale_review.status == "pending"
        with pytest.raises(ReadValidationError):
            _decide(stale_session, workspace_id, review_id, "approve")

    with session_factory() as session:
        assert session.get(ReviewItem, review_id).status == "rejected"
        assert (
            len(
                session.scalars(
                    select(ReviewDecision).where(
                        ReviewDecision.review_item_id == review_id
                    )
                ).all()
            )
            == 1
        )


def test_rewrite_after_folder_archive_lands_under_default_parent(
    session_factory, page_service: PageService
):
    """Reviving under an archived ancestor chain must reparent to the section
    default parent, not mass-revive the deliberately archived folder."""

    payload = _write(page_service, "orphan-revive", "Orphan Revive")
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        folder_id = _place_in_folder(session, workspace_id, payload.id)
        _archive(session, workspace_id, folder_id)

    revived = _write(page_service, "orphan-revive", "Orphan Revive Again", base=payload)

    with session_factory() as session:
        page = session.get(ContextPage, revived.id)
        assert page.lifecycle_status == "published"
        node = _primary_node(session, revived.id)
        assert node.visibility_status == "visible"
        # reparented away from the archived folder
        assert node.parent_id != folder_id
        parent = session.get(WorkspaceTreeNode, node.parent_id)
        assert parent.visibility_status == "visible"
        # the archived folder itself stays archived
        folder = session.get(WorkspaceTreeNode, folder_id)
        assert folder.visibility_status == "archived"
