"""Draft normalization in the released efcbcf724889 workspace phase."""

from datetime import UTC, datetime
from importlib import import_module
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from backend.tests.utils.migrated_sqlite_templates import shared_templates

ACTOR_ID = "00000000-0000-0000-0000-000000000010"
workspace_phase = import_module(
    "backend.migrations.revision_modules.v0_1.efcbcf724889_core_schema.workspace_schema"
)


@pytest.fixture
def history(tmp_path, tmp_path_factory):
    url = shared_templates(tmp_path_factory).clone(
        "boundary_workspace_member", tmp_path / "history.db"
    )
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            yield connection
    finally:
        engine.dispose()


def _upgrade(connection):
    with Operations.context(MigrationContext.configure(connection)):
        workspace_phase.upgrade()


def _workspace(connection):
    workspaces = sa.Table("workspace", sa.MetaData(), autoload_with=connection)
    workspace_id, actor_id = uuid4().hex, uuid4().hex
    now = datetime.now(UTC)
    values = {
        "id": workspace_id,
        "slug": "history",
        "title": "Migration Normalization Workspace",
        "name": "Migration Normalization Workspace",
        "description": None,
        "goal": "Migration coverage",
        "default_language": "en",
        "library_policy": {},
        "write_policy": {},
        "citation_policy": {},
        "agent_injection_policy": {},
        "review_policy": {},
        "lint_policy": {},
        "auto_fix_enabled": False,
        "visibility": "private",
        "created_by_actor_id": actor_id,
        "owner_actor_id": actor_id,
        "owner_user_id": None,
        "updated_at": now,
        "created_at": now,
    }
    connection.execute(workspaces.insert().values(**values))
    return workspace_id, actor_id


def _page(connection, workspace_id, head, history_rows):
    metadata = sa.MetaData()
    pages = sa.Table("context_page", metadata, autoload_with=connection)
    versions = sa.Table("context_page_version", metadata, autoload_with=connection)
    page_id = uuid4().hex
    now = datetime.now(UTC)
    connection.execute(
        pages.insert().values(
            id=page_id,
            workspace_id=workspace_id,
            slug=page_id,
            title="Migration Normalization",
            page_type="overview",
            tags=[],
            aliases=[],
            created_from_ask_turn_ids=[],
            lifecycle_status="published",
            updated_at=now,
            created_at=now,
        )
    )
    for number, (version, parent, status) in enumerate(history_rows, 1):
        connection.execute(
            versions.insert().values(
                id=version.hex,
                page_id=page_id,
                parent_version_id=parent.hex if parent else None,
                version_no=number,
                body_md=f"# Migration Normalization\n\nv{number}",
                rendering_profile="gfm_mermaid",
                content_hash=str(number) * 64,
                graph_status="linear",
                actor_type="human",
                version_status=status,
                created_by_actor_kind="human",
                created_by_actor_id=ACTOR_ID,
                created_at=now,
            )
        )
    connection.execute(
        pages.update()
        .where(pages.c.id == page_id)
        .values(current_version_id=head.hex, current_published_version_id=head.hex)
    )
    return page_id


def test_migration_demotes_pre_publish_orphan_stranded_behind_a_second_publish(history):
    connection = history
    workspace_id, actor_id = _workspace(connection)
    orphan, superseded, head = uuid4(), uuid4(), uuid4()
    _page(
        connection,
        workspace_id,
        head,
        [
            (orphan, None, "draft"),
            (superseded, orphan, "superseded_snapshot"),
            (head, superseded, "published_snapshot"),
        ],
    )

    # Rejection clears the draft pointer but leaves the draft restartable.
    old, rejected, published = uuid4(), uuid4(), uuid4()
    rejected_page = _page(
        connection,
        workspace_id,
        published,
        [
            (old, None, "superseded_snapshot"),
            (rejected, old, "draft"),
            (published, old, "published_snapshot"),
        ],
    )
    metadata = sa.MetaData()
    change_sets = sa.Table("change_set", metadata, autoload_with=connection)
    change_operations = sa.Table("change_operation", metadata, autoload_with=connection)
    review_items = sa.Table("review_item", metadata, autoload_with=connection)
    change_set_id = uuid4()
    now = datetime.now(UTC)
    connection.execute(
        change_sets.insert().values(
            id=change_set_id.hex,
            workspace_id=workspace_id,
            reason="initial MCP draft",
            trigger_type="mcp_write_draft",
            actor_type="mcp_client",
            actor_id=actor_id,
            status="rejected",
            risk_level="low",
            cite_call_skipped=False,
            updated_at=now,
            created_at=now,
        )
    )
    connection.execute(
        change_operations.insert().values(
            id=uuid4().hex,
            change_set_id=change_set_id.hex,
            target_type="context_page",
            target_id=rejected_page,
            operation="update",
            # Review references use hyphenated UUIDs, SQLite stores hex.
            diff_ref=f"context_page_version:{rejected}",
            created_at=now,
        )
    )
    connection.execute(
        review_items.insert().values(
            id=uuid4().hex,
            workspace_id=workspace_id,
            change_set_id=change_set_id.hex,
            review_type="context_update",
            status="rejected",
            risk_level="low",
            decision_summary="not ready",
            updated_at=now,
            created_at=now,
        )
    )

    _upgrade(connection)

    def status(version):
        return connection.execute(
            sa.text(
                "SELECT version_status, graph_status FROM context_page_version "
                "WHERE id = :id"
            ),
            {"id": version.hex},
        ).one()

    assert status(orphan) == ("draft", "discarded")
    assert status(superseded) == ("superseded_snapshot", "linear")
    assert status(rejected) == ("draft", "linear")


def test_migration_preflight_still_blocks_live_unset_drafts_newer_than_head(history):
    workspace_id, _ = _workspace(history)
    head = uuid4()
    _page(
        history,
        workspace_id,
        head,
        [
            (head, None, "published_snapshot"),
            (uuid4(), head, "draft"),
            (uuid4(), head, "draft"),
        ],
    )

    with pytest.raises(RuntimeError, match="latest_draft_unset_with_live_draft"):
        _upgrade(history)
