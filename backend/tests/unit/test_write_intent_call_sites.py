import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from backend.app.db import make_engine, make_session_factory
from backend.models.base import Base
from backend.models.library import LibraryItem
from backend.repositories import context_page_repo
from backend.schemas.agent import AgentPageDraftRequest
from backend.schemas.ask import AskTurnCreate
from backend.schemas.context_ingress import (
    ContextIngressAcceptRequest,
    ContextIngressRejectRequest,
)
from backend.schemas.context_write import (
    PublishContextPageRequest,
    WriteDraftRequest,
)
from backend.scripts.seed_dev import DEFAULT_WORKSPACE_SLUG, seed_default_workspace
from backend.services.agent.page_service import AgentPageService
from backend.services.ask.service import AskService
from backend.services.ask.turn_store import AskTurnStore
from backend.services.context import ingress_service as context_ingress_service
from backend.services.context import write_service as context_write_service
from backend.services.context.page_service import PageService
from backend.services.context.write_service import ContextWriteService
from backend.services.library.service import LibraryService

ANY_ID = UUID("00000000-0000-0000-0000-0000000000ff")


class _ReachedGuardedRead(Exception):
    pass


@pytest.fixture
def db(tmp_path):
    database_path = tmp_path / "write-intent-call-sites.sqlite"
    engine = make_engine(f"sqlite+pysqlite:///{database_path.as_posix()}")
    Base.metadata.create_all(engine)
    session_factory = make_session_factory(engine)
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        workspace_id = workspace.id
    try:
        yield SimpleNamespace(
            path=database_path,
            factory=session_factory,
            workspace_id=workspace_id,
        )
    finally:
        engine.dispose()


@pytest.fixture
def probe(db, monkeypatch):
    @contextmanager
    def _install(target, attribute):
        def _probe(*_args, **_kwargs):
            contender = sqlite3.connect(db.path, timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    contender.execute("BEGIN IMMEDIATE")
            finally:
                contender.close()
            raise _ReachedGuardedRead

        monkeypatch.setattr(target, attribute, _probe)
        with pytest.raises(_ReachedGuardedRead):
            yield

    return _install


def test_publish_draft_holds_write_intent(db, probe, monkeypatch):
    # The command first resolves immutable routing for its idempotency scope.
    # Probe the guarded mutable read after that lookup, without seeding a body.
    monkeypatch.setattr(
        context_page_repo,
        "get_page_by_id",
        lambda *_args: SimpleNamespace(id=ANY_ID, workspace_id=db.workspace_id),
    )
    with probe(context_page_repo, "get_page_by_id_for_update"):
        PageService(db.factory).publish_draft(
            page_id=ANY_ID,
            version_id=ANY_ID,
            reason="publish",
            publish_despite_findings=False,
            actor_kind="human",
            actor_id=str(uuid4()),
            actor_provenance="browser_session",
            expected_content_hash="deadbeef",
        )


def test_restore_version_holds_write_intent(db, probe):
    with probe(context_page_repo, "get_page_by_id_for_update"):
        PageService(db.factory).restore_version(
            page_id=ANY_ID,
            version_id=ANY_ID,
            actor_kind="human",
            actor_id=str(uuid4()),
            actor_provenance="browser_session",
        )


def test_update_page_holds_write_intent(db, probe):
    with probe(context_page_repo, "get_page_by_id_for_update"):
        PageService(db.factory).update_page(
            page_id=ANY_ID,
            title="Title",
            body_md="# Title\n\nbody\n",
            actor_kind="human",
            actor_id=str(uuid4()),
            base_version_id=ANY_ID,
            base_content_hash="deadbeef",
            actor_provenance="browser_session",
        )


def test_autosave_page_holds_write_intent(db, probe):
    """The in-place draft rewrite that a concurrent publish is hash-checking."""

    with probe(context_page_repo, "get_page_by_id_for_update"):
        PageService(db.factory).autosave_page(
            page_id=ANY_ID,
            workspace_id=db.workspace_id,
            title="Title",
            body_md="# Title\n\nbody\n",
            actor_kind="human",
            actor_id=str(uuid4()),
            base_version_id=ANY_ID,
            base_content_hash="deadbeef",
            actor_provenance="browser_session",
            idempotency_key="write-intent-autosave",
        )


def test_write_page_holds_write_intent(db, probe):
    with probe(context_page_repo, "get_page_by_slug_for_update"):
        PageService(db.factory).write_page(
            workspace_slug=DEFAULT_WORKSPACE_SLUG,
            slug="write-intent",
            title="Write intent",
            body_md="# Write intent\n\nbody\n",
            actor_kind="human",
            actor_id=str(uuid4()),
            actor_provenance="browser_session",
        )


def test_context_write_write_draft_holds_write_intent(db, probe):
    with (
        probe(ContextWriteService, "_require_workspace"),
        db.factory.begin() as session,
    ):
        ContextWriteService().write_draft(
            session=session,
            workspace_id=db.workspace_id,
            request=WriteDraftRequest(
                title="Write intent",
                page_type="overview",
                body_markdown="# Write intent\n\nbody\n",
                reason="write",
            ),
            actor_kind="mcp_client",
            actor_id=str(uuid4()),
            actor_role="editor",
        )


def test_context_write_publish_draft_holds_write_intent(db, probe):
    with (
        probe(context_write_service, "get_page_by_id_for_update"),
        db.factory.begin() as session,
    ):
        ContextWriteService().publish_draft(
            session=session,
            workspace_id=db.workspace_id,
            page_id=ANY_ID,
            request=PublishContextPageRequest(
                version_id=ANY_ID,
                reason="publish",
            ),
            actor_kind="human",
            actor_id=str(uuid4()),
        )


def test_accept_proposal_holds_write_intent(db, probe):
    with (
        probe(context_ingress_service, "require_proposal_for_update"),
        db.factory.begin() as session,
    ):
        context_ingress_service.ContextIngressService().accept_proposal(
            session=session,
            workspace_id=db.workspace_id,
            proposal_id=ANY_ID,
            request=ContextIngressAcceptRequest(
                final_title="Accepted",
                final_parent_node_id=ANY_ID,
                final_save_mode="create_page",
            ),
            actor_kind="human",
            actor_id=str(uuid4()),
        )


def test_reject_proposal_holds_write_intent(db, probe):
    with (
        probe(context_ingress_service, "require_proposal_for_update"),
        db.factory.begin() as session,
    ):
        context_ingress_service.ContextIngressService().reject_proposal(
            session=session,
            workspace_id=db.workspace_id,
            proposal_id=ANY_ID,
            request=ContextIngressRejectRequest(reason="not useful"),
            actor_kind="human",
            actor_id=str(uuid4()),
        )


def test_submit_turn_holds_write_intent(db, probe):
    with (
        probe(AskTurnStore, "_lock_session_for_turn_insert"),
        db.factory.begin() as session,
    ):
        AskService().store.submit_turn(
            session,
            workspace_id=db.workspace_id,
            ask_session_id=ANY_ID,
            request=AskTurnCreate(user_message="what is write intent?"),
            actor_kind="human",
            actor_id=str(uuid4()),
        )


def test_register_library_item_holds_write_intent(db, probe):
    """Pinned on the already-exists path, which is the contended one.

    The create path inserts the LibraryItem first, and that INSERT takes the
    writer lock on its own -- a test that took it would report "locked" even
    with the fix reverted.  Seeding the item forces the path that reaches the
    guarded read with no DML emitted.
    """

    uri = "https://example.invalid/write-intent"
    with db.factory.begin() as session:
        session.add(
            LibraryItem(
                workspace_id=db.workspace_id,
                connector_type="web",
                format_hint="unknown",
                uri=uri,
                title="Seeded",
                metadata_json={},
                trust_level="unknown",
                lifecycle_status="extract_pending",
                created_by_actor_type="system",
            )
        )

    with (
        probe(LibraryService, "_lock_library_item_for_version_insert"),
        db.factory.begin() as session,
    ):
        LibraryService().register_library_item(
            session=session,
            workspace_id=db.workspace_id,
            canonical_uri=uri,
            title="Write intent",
            raw_text="body",
        )


def test_agent_page_activate_holds_write_intent(db, probe):
    """Without this lock two activations both land as ``active_snapshot``.

    Nothing in the schema catches that, so this is the one site in the sweep
    whose failure mode is durable corruption rather than an IntegrityError.
    """

    with (
        probe(AgentPageService, "_lock_page_by_id"),
        db.factory.begin() as session,
    ):
        AgentPageService().activate(
            session=session,
            workspace_id=db.workspace_id,
            agent_page_id=ANY_ID,
            version_id=ANY_ID,
            reason="activate",
            actor_kind="human",
            actor_id=str(uuid4()),
            actor_role="admin",
        )


def test_agent_page_write_draft_holds_write_intent(db, probe):
    with (
        probe(AgentPageService, "_resolve_or_create_page"),
        db.factory.begin() as session,
    ):
        AgentPageService().write_draft(
            session=session,
            workspace_id=db.workspace_id,
            request=AgentPageDraftRequest(
                category="skill",
                title="Write intent",
                slug="write-intent",
                body_markdown="# Write intent\n\nbody\n",
                reason="draft",
            ),
            actor_kind="human",
            actor_id=str(uuid4()),
            actor_provenance="browser_session",
        )
