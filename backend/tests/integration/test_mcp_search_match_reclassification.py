import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from backend.app.bootstrap import resolve_alembic_ini, resolve_migrations_dir
from backend.tests.utils.migrated_sqlite_templates import shared_templates
from backend.tests.utils.migration_paths import configure_test_repositories

NOW = "2026-09-12 03:00:00+00:00"


@pytest.fixture(scope="session")
def sqlite_templates(tmp_path_factory):
    return shared_templates(tmp_path_factory)


def test_core_schema_upgrade_reclassifies_rows_from_the_initial_release(
    tmp_path, sqlite_templates
):
    database_url = sqlite_templates.clone("base_0001", tmp_path / "search-match.db")
    config = Config(str(resolve_alembic_ini()))
    config.set_main_option("script_location", str(resolve_migrations_dir()))
    config.set_main_option("sqlalchemy.url", database_url)
    configure_test_repositories(config)
    engine = create_engine(database_url)
    workspace_id = uuid4()
    client_id = uuid4()
    actor_id = uuid4()
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO workspace (
                    slug, title, name, description, goal, default_language,
                    library_policy, write_policy, citation_policy,
                    agent_injection_policy, review_policy, lint_policy,
                    auto_fix_enabled, visibility, created_by_actor_id,
                    owner_actor_id, owner_user_id, updated_at, id, created_at
                ) VALUES (
                    'search-repair', 'Search repair', 'Search repair', NULL,
                    'Migration test', 'en', '{}', '{}', '{}', '{}', '{}', '{}',
                    0, 'private', :actor_id, :actor_id, NULL,
                    :now, :workspace_id, :now
                )
                """
            ),
            {
                "actor_id": actor_id.hex,
                "now": NOW,
                "workspace_id": workspace_id.hex,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO mcp_client (
                    workspace_id, name, client_type, scopes, status,
                    created_by, issued_to_user_id, brand_hint, last_used_at,
                    token_metadata, updated_at, id, created_at
                ) VALUES (
                    :workspace_id, 'Migration client', 'codex', '[]', 'active',
                    NULL, NULL, 'codex', NULL, '{}', :now, :client_id, :now
                )
                """
            ),
            {
                "workspace_id": workspace_id.hex,
                "now": NOW,
                "client_id": client_id.hex,
            },
        )

        def new_chat(at):
            chat = uuid4().hex
            connection.execute(
                text("""
                    INSERT INTO mcp_chat_session (
                        workspace_id, client_id, mcp_session_id, started_at,
                        last_activity_at, tool_call_count, write_count,
                        error_count, title_user_edited, id
                    ) VALUES (:ws, :client, :chat, :at, :at, 1, 0, 0, 0, :chat)
                """),
                dict(ws=workspace_id.hex, client=client_id.hex, chat=chat, at=at),
            )
            return chat

        def add_call(chat, tool, at, *pages):
            call = uuid4().hex
            connection.execute(
                text("""
                    INSERT INTO mcp_tool_call (
                        client_id, workspace_id, mcp_session_id, request_id,
                        schema_version, tool_name, input_summary, result_status,
                        warnings, provider, model_id, params_summary,
                        client_self_reported, started_at, completed_at, id
                    ) VALUES (
                        :client, :ws, :chat, :request, 'llmwiki.mcp.v1', :tool,
                        '{}', 'succeeded', '[]', 'unknown', 'unknown', '{}',
                        0, :at, :at, :call
                    )
                """),
                dict(
                    client=client_id.hex,
                    ws=workspace_id.hex,
                    chat=chat,
                    request=uuid4().hex,
                    tool=tool,
                    at=at,
                    call=call,
                ),
            )
            connection.execute(
                text("""
                    INSERT INTO mcp_chat_tool_call_artifact (
                        chat_session_id, mcp_tool_call_id, resource_kind,
                        resource_id, verb, occurred_at, id
                    ) VALUES
                        (:chat, :call, 'context_page', :page, 'referenced', :at, :id)
                """),
                [
                    dict(chat=chat, call=call, page=page, at=at, id=uuid4().hex)
                    for page in pages
                ],
            )
            return call

        chat = new_chat(NOW)
        mixed, search_only, repaired, unknown = (uuid4().hex for _ in range(4))
        search = add_call(chat, "search", NOW, mixed, search_only, repaired)
        later = "2026-09-12 03:01:00+00:00"
        read = add_call(chat, "read", later, mixed)
        # The repaired count exceeds the surviving evidence. The unknown
        # rollup has no per-call evidence at all.
        connection.execute(
            text("""
                INSERT INTO mcp_chat_artifact_link (
                    chat_session_id, resource_kind, resource_id, verb,
                    first_occurred_at, last_occurred_at, occurrence_count,
                    last_mcp_tool_call_id, id
                ) VALUES (
                    :chat, 'context_page', :page, 'referenced',
                    :first, :last, :count, :call, :id
                )
            """),
            [
                dict(
                    chat=chat,
                    page=page,
                    first=NOW,
                    last=last,
                    count=count,
                    call=call,
                    id=uuid4().hex,
                )
                for page, count, call, last in (
                    (mixed, 2, read, later),
                    (search_only, 1, search, NOW),
                    (repaired, 5, search, NOW),
                    (unknown, 1, search, NOW),
                )
            ],
        )

        # Five chats are required for each hot-path finding. Only the pair
        # supported by actual reads should survive reclassification.
        valid = sorted((uuid4(), uuid4()))
        invalid = sorted((uuid4(), uuid4()))
        start = datetime.now(UTC) - timedelta(minutes=10)
        for index in range(5):
            first = start + timedelta(minutes=index)
            at = first.isoformat(" ")
            second = (first + timedelta(seconds=1)).isoformat(" ")
            add_call(new_chat(at), "search", at, invalid[0].hex, invalid[1].hex)
            reads = new_chat(at)
            add_call(reads, "read", at, valid[0].hex)
            add_call(reads, "read", second, valid[1].hex)

        run = uuid4().hex
        connection.execute(
            text("""
                INSERT INTO lint_run (
                    workspace_id, lint_scope, trigger_type, status,
                    finding_count_by_severity, id, created_at
                ) VALUES (:ws, 'maintenance', 'trail_tick', 'completed',
                          '{"info": 2}', :run, :at)
            """),
            dict(ws=workspace_id.hex, run=run, at=NOW),
        )
        for source, target in (valid, invalid):
            connection.execute(
                text("""
                    INSERT INTO lint_finding (
                        lint_run_id, workspace_id, target_type, target_id,
                        rule_id, severity, status, suggested_action, fingerprint,
                        id, created_at
                    ) VALUES (
                        :run, :ws, 'context_page', :source,
                        'kb.hot_path_unmaterialized', 'info', 'open',
                        '{"proposal": "add_cross_link"}', :fingerprint, :id, :at
                    )
                """),
                dict(
                    ws=workspace_id.hex,
                    run=run,
                    source=source.hex,
                    fingerprint=f"hot-path:{source}:{target}",
                    id=uuid4().hex,
                    at=NOW,
                ),
            )

    def assert_reclassified(expected_versions, read_verb):
        with engine.connect() as connection:
            assert set(
                connection.execute(
                    text("""
                    SELECT resource_id, verb, occurrence_count, last_mcp_tool_call_id
                    FROM mcp_chat_artifact_link WHERE chat_session_id = :chat
                """),
                    {"chat": chat},
                )
            ) == {
                (mixed, read_verb, 1, read),
                (mixed, "search_match", 1, search),
                (search_only, "search_match", 1, search),
                (repaired, "referenced", 4, search),
                (repaired, "search_match", 1, search),
                (unknown, "referenced", 1, search),
            }
            assert (
                connection.execute(
                    text("""
                    SELECT verb FROM mcp_chat_tool_call_artifact
                    WHERE mcp_tool_call_id = :search AND resource_id = :page
                """),
                    dict(search=search, page=search_only),
                ).scalar_one()
                == "search_match"
            )
            assert connection.execute(
                text("SELECT source_id, target_id FROM edge_projection")
            ).one() == (valid[0].hex, valid[1].hex)
            assert (
                connection.scalar(text("SELECT COUNT(*) FROM knowledge_node_stat")) == 2
            )
            assert (
                connection.execute(
                    text(
                        "SELECT edge_projection_version, authority_projection_version "
                        "FROM workspace"
                    )
                ).one()
                == expected_versions
            )
            findings = {
                row.target_id: row
                for row in connection.execute(
                    text(
                        "SELECT target_id, status, suggested_action, resolved_at "
                        "FROM lint_finding"
                    )
                )
            }
            assert findings[valid[0].hex].status == "open"
            dismissed = findings[invalid[0].hex]
            assert dismissed.status == "dismissed"
            assert dismissed.resolved_at is not None
            assert json.loads(dismissed.suggested_action) == {
                "dismissed_by": "search_match_reclassification",
                "proposal": "add_cross_link",
            }

    command.upgrade(config, "efcbcf724889")
    assert_reclassified((1, 1), "referenced")
    command.upgrade(config, "head")
    assert_reclassified((2, -1), "viewed")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT COUNT(*) FROM graph_observation")) == 0
    engine.dispose()
