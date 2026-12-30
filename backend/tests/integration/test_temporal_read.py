"""Bitemporal reads: publish timeline, as_of, what_changed (C2-T8/T9)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from backend.mcp.router import dispatch
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.schemas.context_write import (
    ReviewDecisionRequest,
    WriteDraftRequest,
)
from backend.services.context_write_service import ContextWriteService
from backend.services.read.temporal_read import resolve_version_as_of, what_changed
from backend.services.review.service import ReviewService
from backend.services.workspace.tree_service import TreeService

pytestmark = pytest.mark.integration


def _workspace_id(session):
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _now():
    return datetime.now(UTC)


_TEMPORAL_EPOCH = datetime(2020, 1, 1, tzinfo=UTC)


def _at(seconds):
    return _TEMPORAL_EPOCH + timedelta(seconds=seconds)


def _pin_version_times(
    session_factory, page_id, version_id, created_at, published_at=None
):
    # Production history uses wall-clock ChangeSet timestamps; clock steps
    # can reorder or omit events. These tests supply an explicit chronology,
    # not a guarantee of production clock-step safety.
    with session_factory.begin() as session:
        version = session.get(ContextPageVersion, version_id)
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
        if published_at is not None:
            assert any(op.operation == "publish" for op, _ in rows)
        version.created_at = created_at
        for operation, change_set in rows:
            instant = created_at
            if operation.operation == "publish" and published_at is not None:
                instant = published_at
            change_set.created_at = operation.created_at = instant


def _archive(session_factory, workspace_id, page_id):
    with session_factory.begin() as session:
        TreeService().archive_node(
            session=session,
            workspace_id=workspace_id,
            node_id=session.scalar(
                select(WorkspaceTreeNode.id).where(
                    WorkspaceTreeNode.target_kind == "context_page",
                    WorkspaceTreeNode.target_id == page_id,
                )
            ),
            actor_kind="human",
            actor_id="tester",
        )


def _write_draft(session, workspace_id, title, body):
    return ContextWriteService().write_draft(
        session=session,
        workspace_id=workspace_id,
        request=WriteDraftRequest(
            title=title,
            page_type="concept",
            body_markdown=body,
            reason=f"seed {title}",
        ),
        actor_kind="human",
        actor_id="tester",
        actor_role="owner",
    )


def _write_and_publish(session, workspace_id, title, body):
    created = _write_draft(session, workspace_id, title, body)
    ReviewService().apply_decision(
        session=session,
        workspace_id=workspace_id,
        review_item_id=created.review_item_id,
        request=ReviewDecisionRequest(decision_type="approve"),
        actor_kind="human",
        actor_id="tester",
        actor_role="owner",
        actor_provenance="browser_session",
    )
    return created.page_id, created.draft_version_id


def _publish_at(session_factory, workspace_id, title, body, seconds):
    with session_factory.begin() as session:
        page_id, version_id = _write_and_publish(session, workspace_id, title, body)
    _pin_version_times(
        session_factory, page_id, version_id, _at(seconds - 10), _at(seconds)
    )
    return page_id, version_id


def test_as_of_resolves_superseded_version(session_factory):
    with session_factory() as session:
        workspace_id = _workspace_id(session)
    page_id, v1 = _publish_at(
        session_factory, workspace_id, "Temporal Page", "# Temporal\n\nVersion one.", 20
    )
    _publish_at(
        session_factory, workspace_id, "Temporal Page", "# Temporal\n\nVersion two.", 50
    )
    with session_factory() as session:
        page = session.get(ContextPage, page_id)
        assert resolve_version_as_of(session, page, _at(30)).id == v1
        head = resolve_version_as_of(session, page, _at(60))
        assert head.id == page.current_published_version_id


def test_as_of_uses_publish_instant_not_version_created_at(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        page_id, version_id = _write_and_publish(
            session, workspace_id, "Late Publish", "# Late\n\nDraft body."
        )
    _pin_version_times(session_factory, page_id, version_id, _at(10), _at(30))
    with session_factory() as session:
        page = session.get(ContextPage, page_id)
        assert resolve_version_as_of(session, page, _at(20)) is None
        assert resolve_version_as_of(session, page, _at(40)) is not None
        entries, _ = what_changed(session, workspace_id, since=_at(20), actor=None)
    assert [(e.page_id, e.change_kind) for e in entries] == [(page_id, "created")]


def test_what_changed_delta_flow(session_factory):
    with session_factory() as session:
        workspace_id = _workspace_id(session)
    page_a, _ = _publish_at(
        session_factory, workspace_id, "Delta A", "# A\n\nInitial.", 20
    )
    page_b, v_b1 = _publish_at(
        session_factory, workspace_id, "Delta B", "# B\n\nNew page.", 40
    )
    _, v_a2 = _publish_at(
        session_factory, workspace_id, "Delta A", "# A\n\nRevised.", 60
    )
    with session_factory() as session:
        entries, _ = what_changed(session, workspace_id, since=_at(20), actor=None)
    assert [(e.page_id, e.version_id, e.change_kind) for e in entries] == [
        (page_b, v_b1, "created"),
        (page_a, v_a2, "updated"),
    ]


def test_what_changed_follows_the_published_version(session_factory, page_service):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        page_id, v1 = _write_and_publish(
            session, workspace_id, "Head Moves", "# H\n\nOne."
        )
    since = _now()
    with session_factory.begin() as session:
        other = _write_draft(session, workspace_id, "Head Moves", "# H\n\nTwo.")
        _, v3 = _write_and_publish(session, workspace_id, "Head Moves", "# H\n\nThree.")
        assert session.get(ContextPageVersion, v3).parent_version_id == v1
        sibling = session.get(ContextPageVersion, other.draft_version_id)
        assert sibling.version_status == "draft"
    _archive(session_factory, workspace_id, page_id)
    restored = page_service.restore_version(
        page_id=page_id,
        version_id=v1,
        actor_kind="human",
        actor_id="tester",
        actor_provenance="browser_session",
    )

    with session_factory() as session:
        entries, _ = what_changed(session, workspace_id, since=since, actor=None)
        page = session.get(ContextPage, page_id)
        assert resolve_version_as_of(session, page, _now()).id == restored.version_id
    assert [(e.change_kind, e.version_id, e.previous_version_id) for e in entries] == [
        ("updated", v3, v1),
        ("archived", v3, v3),
        ("created", restored.version_id, None),
    ]


def test_what_changed_mcp_tool_cursor_roundtrip(
    page_service,
    session_factory,
    mcp_default_actor,
):
    actor = mcp_default_actor(scopes=("mcp:read",))
    workspace_id = actor.workspace_id
    published = [
        _publish_at(
            session_factory,
            workspace_id,
            f"Cursor {i}",
            f"# C{i}\n\nBody.",
            20 * (i + 1),
        )
        for i in range(3)
    ]
    payload = {
        "workspace_id": str(workspace_id),
        "since": _at(0).isoformat(),
        "limit": 2,
    }
    first = dispatch("what_changed", payload, actor=actor, page_service=page_service)
    assert first.has_more and first.next_cursor
    assert [(e.page_id, e.version_id) for e in first.entries] == published[:2]
    assert first.entries[0].stable_url == (f"/p/{workspace_id}/{published[0][0]}")
    assert first.entries[0].link_markdown == (
        f"[Cursor 0](/p/{workspace_id}/{published[0][0]})"
    )
    second = dispatch(
        "what_changed",
        {**payload, "cursor": first.next_cursor},
        actor=actor,
        page_service=page_service,
    )
    assert [(e.page_id, e.version_id) for e in second.entries] == published[2:]
    assert not second.has_more
    assert second.next_cursor is None


def test_what_changed_rejects_negative_cursor(page_service, mcp_default_actor):
    import base64

    actor = mcp_default_actor(scopes=("mcp:read",))
    result = dispatch(
        "what_changed",
        {
            "workspace_id": str(actor.workspace_id),
            "since": _now().isoformat(),
            "cursor": base64.urlsafe_b64encode(b"-1").decode(),
        },
        actor=actor,
        page_service=page_service,
    )

    assert result.envelope.result_status == "failed"
    assert result.envelope.error_code == "validation_failed"


def test_archive_surfaces_as_archived_delta(
    session_factory, page_service, mcp_default_actor
):
    payload = page_service.write_page(
        workspace_slug="default",
        slug="delta-archived",
        title="Delta Archived",
        body_md="# DA\n\nBody.",
        actor_kind="human",
        actor_id="tester",
        actor_provenance="browser_session",
    )
    actor = mcp_default_actor(scopes=("mcp:read",))
    workspace_id = actor.workspace_id
    _pin_version_times(session_factory, payload.id, payload.version_id, _at(10))
    _archive(session_factory, workspace_id, payload.id)
    with session_factory.begin() as session:
        operation, change_set = session.execute(
            select(ChangeOperation, ChangeSet)
            .join(ChangeSet, ChangeOperation.change_set_id == ChangeSet.id)
            .where(
                ChangeOperation.target_type == "context_page",
                ChangeOperation.target_id == payload.id,
                ChangeOperation.operation == "archive",
            )
        ).one()
        change_set.created_at = operation.created_at = _at(30)

    mcp_result = dispatch(
        "what_changed",
        {"workspace_id": str(workspace_id), "since": _at(20).isoformat()},
        actor=actor,
        page_service=page_service,
    )
    (entry,) = [e for e in mcp_result.entries if e.page_id == payload.id]
    assert entry.change_kind == "archived"
    assert entry.stable_url is None
    assert entry.link_markdown is None
