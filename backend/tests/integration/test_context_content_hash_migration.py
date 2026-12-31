"""Version hashes and their chunk copies in the efcbcf724889 data phase."""

from datetime import UTC, datetime
from importlib import import_module
from uuid import uuid4

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from backend.services.library.storage import inline_text_ref
from backend.tests.utils.migrated_sqlite_templates import shared_templates
from backend.utils.content_hash import content_hash as calculate_content_hash

content_hash_phase = import_module(
    "backend.migrations.revision_modules.v0_1.efcbcf724889_core_schema.context_data"
)

ACTOR_ID = "00000000-0000-0000-0000-000000000010"

# What content_hash("---\ntitle: T\nlast_modified_at: 2026-05-04T00:00:00Z\n
# ---\nbody") produced under the OLD (stripping) algorithm -- the exact
# stale value a pre-fix server would have stored for this body. Frozen here,
# not recomputed, so a regression in the migration's own hash logic can't
# silently make this fixture agree with it by accident.
_AFFECTED_BODY = "---\ntitle: T\nlast_modified_at: 2026-05-04T00:00:00Z\n---\nbody"
_STALE_HASH_FOR_AFFECTED_BODY = (
    "2f4f2c68d3fa526cbf68ff8b4fb26a2cba020778e6f5f721cf257b606083d87c"
)


def _insert_workspace(connection, workspaces, *, workspace_id, now):
    actor_id = uuid4()
    values = {
        "id": workspace_id.hex,
        "slug": "content-hash",
        "title": "Content Hash Migration Workspace",
        "name": "Content Hash Migration Workspace",
        "directory_title_key": "content hash migration workspace",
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
        "created_by_actor_id": actor_id.hex,
        "owner_actor_id": actor_id.hex,
        "owner_user_id": None,
        "updated_at": now,
        "created_at": now,
    }
    connection.execute(workspaces.insert().values(**values))


def _context_version(connection, workspace_id, body, stored_hash, now):
    metadata = sa.MetaData()
    pages = sa.Table("context_page", metadata, autoload_with=connection)
    versions = sa.Table("context_page_version", metadata, autoload_with=connection)
    page_id, version_id = uuid4(), uuid4()
    connection.execute(
        pages.insert().values(
            id=page_id.hex,
            workspace_id=workspace_id.hex,
            slug=page_id.hex,
            title="Content Hash Migration",
            page_type="overview",
            tags=[],
            aliases=[],
            lifecycle_status="published",
            updated_at=now,
            created_at=now,
        )
    )
    connection.execute(
        versions.insert().values(
            id=version_id.hex,
            page_id=page_id.hex,
            workspace_id=workspace_id.hex,
            parent_version_id=None,
            version_no=1,
            body_md=body,
            rendering_profile="gfm_mermaid",
            content_hash=stored_hash,
            graph_status="linear",
            actor_type="human",
            version_status="draft",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            created_at=now,
        )
    )
    return page_id, version_id


def _library_version(connection, workspace_id, ref, stored_hash, now):
    metadata = sa.MetaData()
    items = sa.Table("library_item", metadata, autoload_with=connection)
    versions = sa.Table("library_item_version", metadata, autoload_with=connection)
    item_id, version_id = uuid4(), uuid4()
    connection.execute(
        items.insert().values(
            id=item_id.hex,
            workspace_id=workspace_id.hex,
            connector_type="manual",
            format_hint="unknown",
            uri=f"https://example.test/{item_id}",
            metadata={},
            trust_level="unknown",
            lifecycle_status="registered",
            created_at=now,
            updated_at=now,
        )
    )
    connection.execute(
        versions.insert().values(
            id=version_id.hex,
            library_item_id=item_id.hex,
            version_no=1,
            content_hash=stored_hash,
            raw_storage_ref=ref,
            fetched_at=now,
            processing_status="completed",
            preview_status="unavailable",
            created_at=now,
            updated_at=now,
        )
    )
    return item_id, version_id


def test_migration_keeps_chunk_source_content_hash_a_faithful_copy(
    tmp_path, tmp_path_factory
):
    # context_data changes only data, so the empty pre-tenancy template
    # has exactly the schema on which the backfill runs.
    url = shared_templates(tmp_path_factory).clone(
        "boundary_pre_tenancy", tmp_path / "content-hash.db"
    )
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            _check_backfill(connection)
    finally:
        engine.dispose()


def _check_backfill(connection):
    now = datetime.now(UTC)
    workspace_id = uuid4()
    workspaces = sa.Table("workspace", sa.MetaData(), autoload_with=connection)
    _insert_workspace(connection, workspaces, workspace_id=workspace_id, now=now)
    stale = _STALE_HASH_FOR_AFFECTED_BODY
    fresh = calculate_content_hash(_AFFECTED_BODY)
    clean_body = "# Clean\n\nnothing special here.\n"
    clean_hash = calculate_content_hash(clean_body)
    page, context_version = _context_version(
        connection, workspace_id, _AFFECTED_BODY, stale, now
    )
    _, clean_context = _context_version(
        connection, workspace_id, clean_body, clean_hash, now
    )
    item, library_version = _library_version(
        connection, workspace_id, inline_text_ref(_AFFECTED_BODY), stale, now
    )
    clean_text = "# Clean library text\n\nnothing special here.\n"
    library_hash = calculate_content_hash(clean_text)
    _, clean_library = _library_version(
        connection, workspace_id, inline_text_ref(clean_text), library_hash, now
    )
    _, external = _library_version(
        connection, workspace_id, "file:///not/actually/read.md", "f" * 64, now
    )

    chunks = sa.Table("content_chunk", sa.MetaData(), autoload_with=connection)

    def chunk(kind, document, version, stored_hash, ordinal=0):
        chunk_id = uuid4().hex
        connection.execute(
            chunks.insert().values(
                id=chunk_id,
                workspace_id=workspace_id.hex,
                document_kind=kind,
                document_id=document.hex,
                content_scope="published",
                source_version_id=version.hex,
                ordinal=ordinal,
                char_start=0,
                char_end=len("chunk text"),
                chunk_text="chunk text",
                chunk_text_hash="0" * 64,
                token_count=2,
                source_content_hash=stored_hash,
                created_at=now,
            )
        )
        return chunk_id

    context_copy = chunk("context_page", page, context_version, stale)
    library_copy = chunk("library_item", item, library_version, stale)
    # A semantic overlay has its own hash, independent of the version.
    overlay = chunk("library_item", item, library_version, "a" * 64, ordinal=1)

    with Operations.context(MigrationContext.configure(connection)):
        content_hash_phase.upgrade()

    def hashes(table, column="content_hash"):
        query = sa.text(f"SELECT id, {column} FROM {table}")
        return dict(connection.execute(query).all())

    assert fresh != stale
    assert hashes("context_page_version") == {
        context_version.hex: fresh,
        clean_context.hex: clean_hash,
    }
    assert hashes("library_item_version") == {
        library_version.hex: fresh,
        clean_library.hex: library_hash,
        external.hex: "f" * 64,
    }
    assert hashes("content_chunk", "source_content_hash") == {
        context_copy: fresh,
        library_copy: fresh,
        overlay: "a" * 64,
    }
