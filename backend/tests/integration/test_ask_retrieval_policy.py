"""A workspace can pick the retrieval mode Ask starts from.

`auto` is the historical hybrid > semantic > keyword ladder, so nothing changes
until someone chooses otherwise. The interesting case is a stored choice this
deployment cannot serve: `SearchService` rejects an unknown mode outright,
which is right for a caller who asked for it and wrong for a setting an
operator changed months ago -- Ask would 500 for everyone until someone found
the row.
"""

from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.models.workspace import Workspace
from backend.schemas.ask import AskSessionCreate, AskTurnCreate
from backend.services.ask.service import AskService
from backend.services.ask.types import UNSUPPORTED_RETRIEVAL_MODE_FALLBACK_WARNING
from backend.tests.utils.ask import create_turn_in_session

pytestmark = pytest.mark.integration


class _HybridSearch:
    def supported_modes(self):
        return {"keyword", "semantic", "hybrid"}


def test_explicit_keyword_overrides_auto_hybrid():
    service = AskService(search_service=_HybridSearch())

    assert service.retriever._best_retrieval_mode("auto") == ("hybrid", True)
    assert service.retriever._best_retrieval_mode("keyword") == ("keyword", True)


def test_the_fallback_reaches_the_turn_as_a_warning(session_factory, page_service):
    page_service.write_page(
        workspace_slug="default",
        slug="retrieval-policy-evidence",
        title="Retrieval Policy Evidence",
        body_md="# Retrieval Policy Evidence\n\nKeyword still finds this.",
        actor_kind="human",
        actor_id=str(uuid4()),
        actor_provenance="browser_session",
    )
    service = AskService()
    with session_factory.begin() as session:
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        workspace.ask_retrieval_mode = "semantic"
        session.flush()
        workspace_id = workspace.id
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace_id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=str(uuid4()),
        )
        _detail, warnings = create_turn_in_session(
            service,
            session=session,
            workspace_id=workspace_id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(user_message="what does the retrieval policy say"),
            actor_kind="human",
            actor_id=str(uuid4()),
        )

    assert UNSUPPORTED_RETRIEVAL_MODE_FALLBACK_WARNING in warnings
