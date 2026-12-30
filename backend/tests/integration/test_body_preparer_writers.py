"""Golden persisted bytes at the body preparation writer boundaries."""

from unicodedata import normalize

from sqlalchemy import func, select

from backend.models.ask import ContextIngressProposal
from backend.models.context import ContextPageVersion
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.schemas.context_edit import ReplaceTextOperation
from backend.schemas.context_ingress import ContextIngressAcceptRequest
from backend.services.context.ingress_service import ContextIngressService
from backend.tests.utils.context_git import save_then_publish
from backend.utils.page_frontmatter import parse_page_frontmatter

ACTOR_ID = "00000000-0000-0000-0000-000000000010"
RAW = "# Golden\n\n* item\n\n\n\nend   \n"
FIXED = "# Golden\n\n- item\n\nend\n"
BASE = "# Golden\n\nbase\n"


def _assert_stored(session_factory, version_id, expected, label):
    with session_factory() as session:
        version = session.get(ContextPageVersion, version_id)
        authored = parse_page_frontmatter(version.body_md).body
        assert authored == expected, label


def _published(page_service, slug, body=BASE):
    return page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title="Golden",
        body_md=body,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )


def test_all_body_writers_preserve_golden_persisted_bytes(
    page_service, session_factory
):
    browser = dict(
        title="Golden",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )
    with session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        workspace.auto_fix_enabled = False
        workspace_id = workspace.id

    written = _published(page_service, "w2-off", RAW)
    _assert_stored(session_factory, written.version_id, RAW, "write")
    assert written.lint_report["fixes"] == []

    initial = _published(page_service, "hard-break", "café\nb\n")
    save_args = dict(
        **browser,
        page_id=initial.id,
        base_version_id=initial.version_id,
        base_content_hash=initial.content_hash,
    )
    unchanged = page_service.update_page(
        **save_args, body_md=normalize("NFD", "café\r\nb")
    )
    assert unchanged.version_id == initial.version_id
    with session_factory() as session:
        version_count = session.scalar(
            select(func.count(ContextPageVersion.id)).where(
                ContextPageVersion.page_id == initial.id
            )
        )
        assert version_count == 1
    changed = page_service.update_page(**save_args, body_md="café  \nb\n")
    assert changed.version_id != initial.version_id
    assert changed.content_hash == initial.content_hash
    _assert_stored(session_factory, changed.version_id, "café  \nb\n", "hard break")
    repeated = page_service.update_page(
        **browser,
        page_id=initial.id,
        body_md="café  \nb\n",
        base_version_id=changed.version_id,
        base_content_hash=changed.content_hash,
        expected_editing_revision=changed.editing_revision,
    )
    assert repeated.version_id == changed.version_id

    editing = page_service.create_page_first(
        workspace_slug="default", body_md=BASE, **browser
    )
    patched = page_service.patch_context_edit(
        page_id=editing.id,
        version_id=editing.version_id,
        workspace_id=workspace_id,
        operations=[
            ReplaceTextOperation(
                op="replace_text", old_text="base", new_text="* item\n\n\n\nend   "
            )
        ],
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="mcp_client",
        expected_editing_revision=1,
        idempotency_key="w6-off",
    )
    _assert_stored(session_factory, patched.version_id, RAW, "patch")
    assert patched.lint_report["fixes"] == []

    for enabled in (False, True):
        suffix = "on" if enabled else "off"
        expected = FIXED if enabled else RAW
        with session_factory.begin() as session:
            session.get(Workspace, workspace_id).auto_fix_enabled = enabled

        first = page_service.create_page_first(
            workspace_slug="default",
            body_md=RAW,
            **browser,
        )
        _assert_stored(session_factory, first.version_id, expected, f"W1 {suffix}")
        expected_fixes = [{"module_id": "format", "count": 1}] if enabled else []
        assert first.lint_report["fixes"] == expected_fixes

        editing = page_service.create_page_first(
            workspace_slug="default", body_md=BASE, **browser
        )
        autosave_args = dict(
            page_id=editing.id,
            workspace_id=workspace_id,
            title="Golden",
            body_md=RAW,
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor_provenance="mcp_client" if enabled else "browser_session",
            base_version_id=editing.version_id,
            expected_editing_revision=editing.editing_revision,
            base_content_hash=editing.content_hash,
            idempotency_key=f"w4-{suffix}",
            with_edit_receipt=True,
        )
        saved = page_service.autosave_page(**autosave_args)
        assert saved.lint_report["fixes"] == expected_fixes
        _assert_stored(session_factory, saved.version_id, expected, f"W4 {suffix}")
        if enabled:
            replay = page_service.autosave_page(**autosave_args)
            assert replay._edit_receipt.model_dump() == saved._edit_receipt.model_dump()
            assert replay.lint_report == saved.lint_report

        # W11: ingress acceptance follows workspace Auto-fix.
        with session_factory.begin() as session:
            parent = session.scalar(
                select(WorkspaceTreeNode).where(
                    WorkspaceTreeNode.workspace_id == workspace_id,
                    WorkspaceTreeNode.slug == "context",
                )
            )
            proposal = ContextIngressProposal(
                workspace_id=workspace_id,
                source_kind="library_item",
                proposed_context_page_type="overview",
                proposed_parent_tree_node_id=parent.id,
                proposed_title=f"W11 {suffix}",
                proposed_save_mode="create_page",
                placement_confidence="high",
            )
            session.add(proposal)
            session.flush()
            accepted = ContextIngressService().accept_proposal(
                session=session,
                workspace_id=workspace_id,
                proposal_id=proposal.id,
                request=ContextIngressAcceptRequest(
                    final_save_mode="create_page",
                    final_parent_node_id=parent.id,
                    final_title=f"W11 {suffix}",
                    body_markdown=RAW,
                    review_required=True,
                ),
                actor_kind="human",
                actor_id=ACTOR_ID,
            )
        _assert_stored(
            session_factory,
            accepted.context_page_version_id,
            expected,
            f"W11 {suffix}",
        )

    base = _published(page_service, "w3-on")
    updated = page_service.update_page(
        **browser,
        page_id=base.id,
        body_md=RAW,
        base_version_id=base.version_id,
        base_content_hash=base.content_hash,
    )
    _assert_stored(session_factory, updated.version_id, FIXED, "update")
    assert updated.lint_report["fixes"] == [{"module_id": "format", "count": 1}]

    save_then_publish(
        page_service.update_page,
        **browser,
        page_id=written.id,
        body_md="# Golden\n\nhead\n",
        base_version_id=written.version_id,
        base_content_hash=written.content_hash,
    )
    restored = page_service.restore_version(
        page_id=written.id,
        version_id=written.version_id,
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="mcp_client",
    )
    _assert_stored(session_factory, restored.version_id, RAW, "restore")
    assert restored.lint_report["fixes"] == []
