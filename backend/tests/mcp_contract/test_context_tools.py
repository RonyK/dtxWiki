from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.mcp.router import dispatch
from backend.models.audit import AuditEvent
from backend.models.context import ContextPageVersion
from backend.models.feedback import FeedbackItem
from backend.models.review import ReviewItem
from backend.models.workspace import Workspace
from backend.schemas.context_write import WriteDraftRequest
from backend.services.context.write_service import ContextWriteService
from backend.services.read_errors import RejectedByPolicyError


@pytest.fixture
def actor(mcp_default_actor):
    return mcp_default_actor(scopes=("cite", "draft-write", "feedback-write"))


def _workspace(page_service):
    with page_service.session_factory() as session:
        return session.scalar(select(Workspace).where(Workspace.slug == "default")).id


def _create(page_service, actor, workspace_id, title, body_md):
    created = dispatch(
        "create_context_page",
        {
            "workspace_id": str(workspace_id),
            "title": title,
            "body_md": body_md,
            "idempotency_key": str(uuid4()),
        },
        actor=actor,
        page_service=page_service,
    )
    assert created.envelope.result_status == "succeeded", created.envelope
    return created.data


def _patch(page_service, actor, workspace_id, draft, operations):
    patched = dispatch(
        "patch_context_edit",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(draft.id),
            "version_id": str(draft.version_id),
            "expected_editing_revision": draft.editing_revision,
            "operations": operations,
            "idempotency_key": str(uuid4()),
        },
        actor=actor,
        page_service=page_service,
    )
    assert patched.envelope.result_status == "succeeded", patched.envelope
    return patched.data


@pytest.mark.parametrize(
    "body_markdown",
    (
        '<img alt="inline" src="data:image/png;base64,aGVsbG8=">',
        "![diagram][asset]\n\n[asset]: data:image/png;base64,aGVsbG8=\n",
    ),
)
def test_mcp_write_draft_refuses_embedded_data_images(
    page_service, actor, body_markdown
):
    workspace_id = _workspace(page_service)
    with page_service.session_factory.begin() as session:
        with pytest.raises(RejectedByPolicyError) as exc_info:
            ContextWriteService().write_draft(
                session=session,
                workspace_id=workspace_id,
                request=WriteDraftRequest(
                    title="No Embedded Images",
                    page_type="overview",
                    body_markdown=body_markdown,
                    reason="exercise image upload boundary",
                ),
                actor_kind=actor.actor_kind,
                actor_id=actor.actor_id,
                actor_role=actor.workspace_role,
            )
        assert exc_info.value.error_code == "media_markdown_policy_invalid"


def test_mcp_patch_edits_a_known_section_without_a_pre_read(page_service, actor):
    workspace_id = _workspace(page_service)
    created = _create(
        page_service,
        actor,
        workspace_id,
        "Patch Without Read",
        "# Patch Without Read\n\n## Known section\n\nBefore.",
    )

    result = _patch(
        page_service,
        actor,
        workspace_id,
        created,
        [
            {
                "op": "replace_text",
                "old_text": "Before.",
                "new_text": "After.",
                "at": {
                    "by": "heading_path",
                    "heading_path": ["Patch Without Read", "Known section"],
                },
            }
        ],
    )

    operation = result.edit_receipt.operations[0]
    assert operation.op == "replace_text"
    assert operation.heading_path == ["Patch Without Read", "Known section"]
    # "Before." itself is on line 9 after four frontmatter lines -- the
    # scope `at` resolved to (lines 7-9, the whole "## Known section"
    # subtree) is not the answer here; "After." is one char shorter.
    assert operation.line_range == (9, 9)
    assert operation.chars_removed - operation.chars_added == 1
    with page_service.session_factory() as session:
        version = session.get(ContextPageVersion, created.version_id)
        assert version is not None
        assert "After." in version.body_md
        assert "Before." not in version.body_md


def test_mcp_patch_accepts_the_section_hash_read_context_outline_returned(
    page_service, mcp_default_actor
):
    actor = mcp_default_actor(scopes=("read", "draft-write"))
    workspace_id = _workspace(page_service)
    created = _create(
        page_service,
        actor,
        workspace_id,
        "Outline Hash Round Trip",
        "# Outline Hash Round Trip\n\nbody\n",
    )

    outline = dispatch(
        "read_context_outline",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(created.id),
            "version_id": str(created.version_id),
        },
        actor=actor,
        page_service=page_service,
    )
    assert outline.envelope.result_status == "succeeded", outline.envelope
    (section,) = outline.outline

    _patch(
        page_service,
        actor,
        workspace_id,
        created,
        [
            {
                "op": "replace_section",
                "at": {"by": "section_id", "section_id": section.section_id},
                "content": "# Outline Hash Round Trip\n\nreplaced\n",
                "expected_section_hash": section.section_hash,
            }
        ],
    )

    with page_service.session_factory() as session:
        version = session.get(ContextPageVersion, created.version_id)
        assert version is not None
        assert "replaced" in version.body_md


def test_mcp_patch_anchor_address_usage_is_audited_without_authored_text(
    page_service, actor
):
    workspace_id = _workspace(page_service)
    created = _create(
        page_service,
        actor,
        workspace_id,
        "Anchor deprecation audit",
        "# Audit\n\nprivate-anchor-text\n",
    )
    _patch(
        page_service,
        actor,
        workspace_id,
        created,
        [
            {
                "op": "insert_text",
                "at": {
                    "by": "anchor",
                    "anchor_text": "private-anchor-text",
                    "char_offset_hint": 9,
                },
                "new_text": " inserted",
                "side": "after",
            }
        ],
    )

    with page_service.session_factory() as session:
        events = list(
            session.scalars(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == workspace_id,
                    AuditEvent.action == "mcp.patch_draft.anchor_address_used",
                    AuditEvent.target_id == created.id,
                )
            )
        )
    assert len(events) == 1
    assert events[0].payload["operation_count"] == 1
    assert "private-anchor-text" not in str(events[0].payload)


def test_mcp_feedback_is_linked_by_the_review_request_that_addresses_it(
    page_service, actor
):
    workspace_id = _workspace(page_service)
    created = _create(
        page_service,
        actor,
        workspace_id,
        "MCP Feedback Target",
        "# MCP Feedback Target\n\nBody.",
    )

    response = dispatch(
        "submit_feedback",
        {
            "workspace_id": str(workspace_id),
            "target_type": "context_page",
            "target_id": f"/p/{workspace_id}/{created.id}",
            "body": "Needs better citation.",
            "severity": "major",
        },
        actor=actor,
        page_service=page_service,
    )
    assert response.envelope.result_status == "succeeded"
    assert response.data.next_action == "agent_resolution_queued"

    submitted = dispatch(
        "submit_context_edit_for_review",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(created.id),
            "version_id": str(created.version_id),
            "expected_editing_revision": created.editing_revision,
            "feedback_id": str(response.data.feedback_id),
            "idempotency_key": str(uuid4()),
        },
        actor=actor,
        page_service=page_service,
    )
    assert submitted.envelope.result_status == "succeeded", submitted.envelope

    with page_service.session_factory() as session:
        feedback = session.get(FeedbackItem, response.data.feedback_id)
        review = session.get(ReviewItem, submitted.data.review_item_id)
    assert feedback.target_id == created.id
    assert feedback.status == "draft_created"
    assert feedback.resolved_by_change_set_id == review.change_set_id


def _update(page_service, actor, workspace_id, draft, **fields):
    return dispatch(
        "update_context_edit",
        {
            "workspace_id": str(workspace_id),
            "page_id": str(draft.id),
            "version_id": str(draft.version_id),
            "expected_editing_revision": draft.editing_revision,
            "idempotency_key": str(uuid4()),
            **fields,
        },
        actor=actor,
        page_service=page_service,
    )


def test_update_says_why_the_edit_needs_review(page_service, mcp_default_actor):
    actor = mcp_default_actor(scopes=("draft-write", "read"))
    workspace_id = _workspace(page_service)
    unclosed_fence = "# Title\n\n```python\nprint('never closed')\n"
    created = _create(
        page_service,
        actor,
        workspace_id,
        "Update Review Reasons",
        "# Title\n\nClean body.\n",
    )

    updated = _update(
        page_service, actor, workspace_id, created, body_md=unclosed_fence
    )

    assert updated.envelope.result_status == "succeeded", updated.envelope
    codes = {reason.code for reason in updated.data.publish_blocked_reasons}
    assert "md.code_fence_balance" in codes, updated.data.publish_blocked_reasons


def test_mcp_metadata_patch_rejects_invalid_values_without_writing(page_service, actor):
    workspace_id = _workspace(page_service)
    body = "# Metadata Validation Target"
    created = _create(
        page_service, actor, workspace_id, "Metadata Validation Target", body
    )
    refused = _update(
        page_service, actor, workspace_id, created, body_md=body, page_type="two\nlines"
    )

    assert refused.envelope.error_code == "validation_failed", refused.envelope
    with page_service.session_factory() as session:
        assert (
            session.get(ContextPageVersion, created.version_id).editing_revision
            == created.editing_revision
        )
