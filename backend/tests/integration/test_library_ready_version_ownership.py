from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.app.bootstrap import resolve_alembic_ini, resolve_migrations_dir
from backend.app.db import make_engine
from backend.models.library import LibraryItem, LibraryItemVersion
from backend.scripts.seed_dev import seed_default_workspace
from backend.tests.utils.migrated_sqlite_templates import shared_templates
from backend.tests.utils.migration_paths import configure_test_repositories


def _seed_owned_ready_version(
    session_factory: sessionmaker,
) -> tuple[UUID, UUID, UUID]:
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        first_item = LibraryItem(
            workspace_id=workspace.id,
            connector_type="web",
            uri="https://example.test/first",
        )
        second_item = LibraryItem(
            workspace_id=workspace.id,
            connector_type="web",
            uri="https://example.test/second",
        )
        session.add_all([first_item, second_item])
        session.flush()
        first_version = LibraryItemVersion(
            workspace_id=workspace.id,
            library_item_id=first_item.id,
            version_no=1,
            content_hash="first-content",
            raw_storage_ref="inline://first",
            processing_status="completed",
        )
        second_version = LibraryItemVersion(
            workspace_id=workspace.id,
            library_item_id=second_item.id,
            version_no=1,
            content_hash="second-content",
            raw_storage_ref="inline://second",
            processing_status="completed",
        )
        session.add_all([first_version, second_version])
        session.flush()
        first_item.current_ready_version_id = first_version.id
        session.flush()
        return first_item.id, first_version.id, second_version.id


def _assert_cross_item_pointer_is_rejected(
    session_factory: sessionmaker,
    *,
    first_item_id: UUID,
    first_version_id: UUID,
    second_version_id: UUID,
) -> None:
    with pytest.raises(IntegrityError):
        with session_factory.begin() as session:
            first_item = session.get(LibraryItem, first_item_id)
            assert first_item is not None
            first_item.current_ready_version_id = second_version_id
            session.flush()

    with session_factory.begin() as session:
        first_item = session.get(LibraryItem, first_item_id)
        assert first_item is not None
        assert first_item.current_ready_version_id == first_version_id


@pytest.fixture(scope="session")
def sqlite_templates(tmp_path_factory):
    return shared_templates(tmp_path_factory)


def test_core_schema_migration_installs_and_removes_ready_version_ownership(
    tmp_path: Path, sqlite_templates
):
    database_url = sqlite_templates.clone(
        "rev_00ba02774c4a", tmp_path / "migration-ready-owner.db"
    )
    config = Config(str(resolve_alembic_ini()))
    config.set_main_option("script_location", str(resolve_migrations_dir()))
    config.set_main_option("sqlalchemy.url", database_url)
    configure_test_repositories(config)

    engine = make_engine(database_url)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        item_id, owned_version_id, foreign_version_id = _seed_owned_ready_version(
            session_factory
        )
        _assert_cross_item_pointer_is_rejected(
            session_factory,
            first_item_id=item_id,
            first_version_id=owned_version_id,
            second_version_id=foreign_version_id,
        )
    finally:
        engine.dispose()

    command.downgrade(config, "bd62193d5cf6")
    downgraded_engine = make_engine(database_url)
    try:
        inspector = inspect(downgraded_engine)
        assert "current_ready_version_id" not in {
            column["name"] for column in inspector.get_columns("library_item")
        }
    finally:
        downgraded_engine.dispose()
