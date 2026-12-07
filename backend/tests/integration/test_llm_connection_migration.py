import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from backend.app.bootstrap import resolve_alembic_ini, resolve_migrations_dir
from backend.models import User, UserLLMConnection, Workspace, WorkspaceLLMConnection
from backend.tests.utils.migration_paths import configure_test_repositories
from backend.tests.utils.postgres import drop_reflected_postgres_metadata

_PARENT = "002398e0fcdc"
_REVISION = "dafc5339b3b1"
_SCOPED_HEAD = "916a6162b789"
_UNSCOPED_HEAD = "4e7b7717f77a"
_PERSONAL = UserLLMConnection.__tablename__
_WORKSPACE = WorkspaceLLMConnection.__tablename__


@pytest.mark.release_migration
@pytest.mark.parametrize(
    "dialect",
    ["sqlite", pytest.param("postgresql", marks=pytest.mark.xdist_group("postgres"))],
)
def test_llm_connection_migration_traversal(tmp_path, dialect):
    url = (
        f"sqlite+pysqlite:///{tmp_path / 'llm-connections.sqlite'}"
        if dialect == "sqlite"
        else os.getenv("DTXWIKI_POSTGRES_MIGRATION_TEST_DATABASE_URL")
    )
    if not url or not url.startswith(dialect):
        pytest.skip("requires a dedicated PostgreSQL migration test database")
    engine = sa.create_engine(url)
    assert not sa.inspect(engine).get_table_names()
    config = Config(str(resolve_alembic_ini()))
    config.set_main_option("script_location", str(resolve_migrations_dir()))
    config.set_main_option("sqlalchemy.url", url)
    configure_test_repositories(config)

    try:
        command.upgrade(config, _PARENT)
        parent_tables = set(sa.inspect(engine).get_table_names())
        with Session(engine) as session, session.begin():
            user = User(display_name="Existing account")
            session.add(user)
            session.flush()
            user_id = user.id
        # Plain SQL: the ORM model already has the column this revision adds.
        workspace_id = uuid4()
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO workspace (id, slug, title, name, goal, "
                    "default_language, library_policy, write_policy, "
                    "citation_policy, agent_injection_policy, review_policy, "
                    "lint_policy, auto_fix_enabled, visibility, join_policy, "
                    "created_by_actor_id, owner_actor_id, updated_at, created_at, "
                    "directory_title_key) VALUES (:id, 'existing', 'Existing Wiki', "
                    "'Existing Wiki', 'fixture', 'en', '{}', '{}', '{}', '{}', "
                    "'{}', '{}', false, 'private', 'invite_only', :actor, :actor, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'existing wiki')"
                ).bindparams(
                    sa.bindparam("id", workspace_id, type_=sa.Uuid()),
                    sa.bindparam("actor", uuid4(), type_=sa.Uuid()),
                )
            )

        command.upgrade(config, _REVISION)
        inspector = sa.inspect(engine)
        assert set(inspector.get_table_names()) == parent_tables | {
            _PERSONAL,
            _WORKSPACE,
        }
        assert inspector.get_foreign_keys(_PERSONAL)[0]["referred_table"] == "users"
        assert inspector.get_foreign_keys(_WORKSPACE) == []
        personal_columns = {
            column["name"]: column for column in inspector.get_columns(_PERSONAL)
        }
        assert personal_columns["workspace_ids"]["nullable"] is False
        assert personal_columns["workspace_ids"]["default"] is None
        assert {
            tuple(item["column_names"])
            for item in inspector.get_unique_constraints(_WORKSPACE)
        } == {("workspace_id", "id")}

        personal_id, second_personal_id, workspace_connection_id = (
            uuid4() for _ in range(3)
        )
        with engine.begin() as connection:
            metadata = sa.MetaData()
            # Supply UUID types explicitly because SQLite reflects them as CHAR.
            personal_table = sa.Table(
                _PERSONAL,
                metadata,
                sa.Column("id", sa.Uuid(), primary_key=True),
                sa.Column("user_id", sa.Uuid()),
                autoload_with=connection,
                resolve_fks=False,
            )
            workspace_table = sa.Table(
                _WORKSPACE,
                metadata,
                sa.Column("id", sa.Uuid(), primary_key=True),
                sa.Column("workspace_id", sa.Uuid()),
                autoload_with=connection,
            )
            common_fields = {
                "name": "Example",
                "adapter_id": "builtin.openai",
                "adapter_implementation_version": "1",
                "config_schema_version": 1,
                "endpoint_profile": {},
                "created_at": sa.func.now(),
                "updated_at": sa.func.now(),
            }
            connection.execute(
                personal_table.insert().values(
                    user_id=user_id, workspace_ids=[str(workspace_id)], **common_fields
                ),
                [{"id": personal_id}, {"id": second_personal_id}],
            )
            connection.execute(
                workspace_table.insert().values(
                    id=workspace_connection_id,
                    workspace_id=workspace_id,
                    **common_fields,
                )
            )

        # A database already stamped before the scope removal must still upgrade.
        command.upgrade(config, _SCOPED_HEAD)
        command.upgrade(config, _UNSCOPED_HEAD)
        assert "workspace_ids" not in {
            column["name"] for column in sa.inspect(engine).get_columns(_PERSONAL)
        }

        with Session(engine) as session:
            # An existing Workspace allows entered endpoint URLs.
            assert session.get(Workspace, workspace_id).llm_custom_endpoints_enabled
            common = session.get(WorkspaceLLMConnection, workspace_connection_id)
            assert (common.status, common.verification_status) == (
                "disabled",
                "unverified",
            )
            assert (common.revision, common.secret_revision) == (1, 0)
            assert common.active_credential is None
            assert (
                common.provider_options,
                common.model_profiles,
                common.allowed_roles,
            ) == ({}, [], [])
            personal = session.get(UserLLMConnection, personal_id)
            assert {
                row.id: (row.user_id, row.name)
                for row in session.scalars(sa.select(UserLLMConnection))
            } == {
                personal_id: (user_id, "Example"),
                second_personal_id: (user_id, "Example"),
            }
            personal.active_credential = {"ciphertext": "fixture"}
            personal.status = "deleted"
            with pytest.raises(sa.exc.DBAPIError, match="deleted_credentials"):
                session.flush()

        with Session(engine) as session, session.begin():
            created = UserLLMConnection(
                user_id=user_id,
                name="New connection",
                adapter_id="builtin.openai",
                adapter_implementation_version="1",
                config_schema_version=1,
                endpoint_profile={},
            )
            session.add(created)
            session.flush()
            created_id = created.id

        command.downgrade(config, _SCOPED_HEAD)
        assert sa.inspect(engine).get_foreign_keys(_PERSONAL)[0]["referred_table"] == (
            "users"
        )
        with engine.connect() as connection:
            restored = sa.Table(
                _PERSONAL,
                sa.MetaData(),
                sa.Column("id", sa.Uuid(), primary_key=True),
                autoload_with=connection,
                resolve_fks=False,
            )
            assert restored.c.workspace_ids.nullable is False
            assert restored.c.workspace_ids.server_default is None
            rows = connection.execute(
                sa.select(restored.c.id, restored.c.name, restored.c.workspace_ids)
            ).all()
            restored_connections = {
                identifier: (name, scopes) for identifier, name, scopes in rows
            }
            assert restored_connections == {
                personal_id: ("Example", []),
                second_personal_id: ("Example", []),
                created_id: ("New connection", []),
            }

        command.downgrade(config, _PARENT)
        assert set(sa.inspect(engine).get_table_names()) == parent_tables
        assert "llm_custom_endpoints_enabled" not in {
            column["name"] for column in sa.inspect(engine).get_columns("workspace")
        }
        command.upgrade(config, _UNSCOPED_HEAD)
        with Session(engine) as session:
            assert session.get(User, user_id).display_name == "Existing account"
            assert session.get(Workspace, workspace_id).title == "Existing Wiki"
            assert (
                session.scalar(
                    sa.select(sa.func.count()).select_from(UserLLMConnection)
                )
                == 0
            )
            assert (
                session.scalar(
                    sa.select(sa.func.count()).select_from(WorkspaceLLMConnection)
                )
                == 0
            )
    finally:
        if dialect == "postgresql":
            drop_reflected_postgres_metadata(engine)
        engine.dispose()
