from backend.models.context import ContextPage, ContextPageVersion
from backend.models.review import ReviewItem
from backend.policy.auth import ActorContext
from backend.schemas.context_write import WriteDraftRequest
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context.draft_workflow import ContextTransactionFactory
from backend.services.context.page_service import PageService
from backend.services.context.write_service import ContextWriteService
from backend.services.read.domain_read import DomainReadService

ACTOR = "00000000-0000-0000-0000-000000000010"


def _editor_actor(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id=ACTOR,
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="editor",
        role="editor",
    )


def _write_draft(session, workspace_id, title, body):
    return ContextWriteService().write_draft(
        session=session,
        workspace_id=workspace_id,
        request=WriteDraftRequest(
            title=title,
            page_type="overview",
            body_markdown=body,
            citations=[],
            reason="new draft",
        ),
        actor_kind="human",
        actor_id=ACTOR,
        actor_role="owner",
    )


def test_write_draft_normalizes_body_only_when_auto_fix_enabled(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        body = "# Title  \n\n* item\n\n\n\nend   \n"
        result_off = _write_draft(session, workspace.id, "Auto Fix Page", body)
        body_off = session.get(ContextPageVersion, result_off.draft_version_id).body_md
        assert "* item" in body_off
        assert "- item" not in body_off

        workspace.auto_fix_enabled = True
        result_on = _write_draft(session, workspace.id, "Auto Fix Page Two", body)
        body_on = session.get(ContextPageVersion, result_on.draft_version_id).body_md
        assert "- item" in body_on
        assert "* item" not in body_on
        assert "end   " not in body_on


def test_format_only_save_keeps_the_same_draft_and_pending_request(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        initial = _write_draft(
            session, workspace.id, "Formatting", "# Title\n\n* item\n\nBody.\n"
        )
        workspace.auto_fix_enabled = True
        version = session.get(ContextPageVersion, initial.draft_version_id)
        saved = PageService(ContextTransactionFactory(session)).autosave_page(
            page_id=initial.page_id,
            workspace_id=workspace.id,
            title=None,
            body_md=version.body_md,
            actor_kind="human",
            actor_id=ACTOR,
            base_version_id=version.id,
            base_content_hash=version.content_hash,
            actor_provenance="browser_session",
            idempotency_key="format-the-draft",
            expected_editing_revision=version.editing_revision,
            version_id=version.id,
        )
        assert saved.version_id == initial.draft_version_id
        assert "- item" in version.body_md
        assert session.get(ReviewItem, initial.review_item_id).status == "pending"
        assert (
            session.get(ContextPage, initial.page_id).current_published_version_id
            is None
        )


def test_displayed_draft_keeps_pending_review_without_latest_pointer(session_factory):
    read_service = DomainReadService()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        result = _write_draft(session, workspace.id, "Draft Page", "# Draft\n\nBody.")
        # The displayed draft still owns its review without the legacy pointer.
        session.get(ContextPage, result.page_id).latest_draft_version_id = None
    with session_factory.begin() as session:
        detail = read_service.read_context_page(
            session=session,
            workspace_id=workspace.id,
            page_id=result.page_id,
            actor=_editor_actor(workspace.id),
        )
        assert detail.pending_review.review_item_id == result.review_item_id
        assert detail.pending_draft_version_id == result.draft_version_id
